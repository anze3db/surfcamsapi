"""
URL configuration for surfcamsapi project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

import json
import logging
import re

import httpx
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import alogin, authenticate
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db.models import Prefetch
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.urls import include, path
from django.views.decorators.http import require_POST

from api.urls import api
from cams.models import CAST_TOKEN_MAX_AGE, CAST_TOKEN_SALT, Cam, Category
from surfline.urls import get_surfline_data

logger = logging.getLogger(__name__)

# An H.264 codec string ends in the level as hex (avc1.4d6033: Main, level 5.1).
AVC_LEVEL = re.compile(r"\b(avc[13]\.[0-9A-Fa-f]{4})([0-9A-Fa-f]{2})\b")
# Older Chromecasts refuse streams that declare more than level 4.1.
CAST_MAX_AVC_LEVEL = 0x29


def cap_avc_level(playlist: str) -> str:
    """Declare at most level 4.1 for the playlist's H.264 renditions.

    Cameras label 1080p25 streams level 4.2 or 5.1, though a level 4.1 decoder
    handles them; older Chromecasts then refuse them on the label alone.
    """

    def cap(match):
        level = min(int(match[2], 16), CAST_MAX_AVC_LEVEL)
        return f"{match[1]}{level:02x}"

    return AVC_LEVEL.sub(cap, playlist)


@login_required
async def get_full_detail(request, cam_id: str):
    try:
        cam = await Cam.objects.aget(slug=cam_id)
    except Cam.DoesNotExist:
        if cam_id.isdigit():
            try:
                cam = await Cam.objects.aget(id=cam_id)
            except Cam.DoesNotExist:
                return HttpResponse("Cam not found", status=404)
        else:
            return HttpResponse("Cam not found", status=404)
    related_cams = await cam.related_cams()

    return render(
        request,
        "fulldetail.html",
        {
            "cam": cam,
            "cast_url": cam.cast_url(),
            "related_cams": related_cams,
        },
    )


@login_required
async def cams(request):
    categories = [
        cat
        async for cat in Category.objects.all()
        .prefetch_related(
            Prefetch("cam_set", queryset=Cam.objects.order_by("categorycam__order"))
        )
        .order_by("order")
    ]
    return render(request, "cams.html", {"categories": list(categories)})


@login_required
async def proxy(request, url: str):
    return await stream_upstream(request, url)


async def cast_proxy(request, token: str, url: str):
    """The proxy for Chromecasts, which have no session but carry a signed token."""
    try:
        host = signing.loads(token, salt=CAST_TOKEN_SALT, max_age=CAST_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return HttpResponse("Invalid token", status=403)
    if url.split("/", 1)[0] != host:
        return HttpResponse("Invalid token", status=403)
    response = await stream_upstream(request, url)
    if "mpegurl" in response["Content-Type"].lower():
        # Playlists are small, so read them whole to rewrite the codecs.
        body = b"".join([chunk async for chunk in response.streaming_content])
        response = HttpResponse(
            cap_avc_level(body.decode()),
            status=response.status_code,
            content_type=response["Content-Type"],
        )
    # The cast receiver loads HLS with XHR from its own origin.
    response["Access-Control-Allow-Origin"] = "*"
    return response


@login_required
@require_POST
async def cast_error(request):
    """Cast failures happen in the browser and on the receiver, out of our logs.

    The cam page reports them here; logging at error level sends them to the
    journal and to Sentry.
    """
    try:
        report = json.loads(request.body)
    except ValueError:
        return HttpResponse("Invalid JSON", status=400)
    if not isinstance(report, dict):
        return HttpResponse("Invalid report", status=400)
    fields = {key: str(report.get(key, ""))[:500] for key in ("cam", "stage", "error")}
    logger.error(
        "Cast failed (%s) for %s: %s",
        fields["stage"],
        fields["cam"],
        fields["error"],
        extra={**fields, "user_agent": request.headers.get("User-Agent", "")},
    )
    return HttpResponse(status=204)


async def stream_upstream(request, url: str) -> StreamingHttpResponse:
    # Some upstreams tie segments to a session id in the query string.
    if query := request.META.get("QUERY_STRING"):
        url = f"{url}?{query}"
    client = httpx.AsyncClient()
    try:
        upstream = await client.send(
            client.build_request(
                "GET", f"https://{url}", headers={"Referer": settings.P_REFERER}
            ),
            stream=True,
        )
    except BaseException:
        await client.aclose()
        raise

    # Stream segments through instead of buffering them whole, so the player
    # gets its first bytes as soon as the upstream sends them.
    async def body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    # Apple's native HLS player relies on the upstream's status and content
    # type (playlist vs. MPEG-TS segment), so pass both through.
    return StreamingHttpResponse(
        body(),
        status=upstream.status_code,
        content_type=upstream.headers.get("Content-Type", "application/octet-stream"),
    )


async def login_view(request):
    if request.method == "GET":
        return render(request, "login.html")
    elif request.method == "POST":
        username = request.POST["username"]
        password = request.POST["password"]
        user = authenticate(request, username=username, password=password)
        if user is not None:
            await alogin(request, user)
            return redirect(request.GET.get("next", "/"))
        else:
            return render(request, "login.html", {"error": "Invalid credentials"})


urlpatterns = [
    path("", cams, name="cams"),
    path("accounts/", include("django.contrib.auth.urls")),
    path("cams/<str:cam_id>/", get_full_detail, name="cam_full_detail"),
    path("surfline/<int:cam_id>/", get_surfline_data, name="surfline_detail"),
    path("admin/", admin.site.urls),
    path("api/index", cams),  # TODO: remove soon
    path("api/cams/<int:cam_id>/full", get_full_detail),  # TODO: remove soon
    path("api/", api.urls),
    path("p/<path:url>", proxy, name="proxy"),
    path("c/<str:token>/<path:url>", cast_proxy, name="cast_proxy"),
    path("cast-error/", cast_error, name="cast_error"),
]
