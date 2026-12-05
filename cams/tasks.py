import asyncio
import re

import httpx
from django.conf import settings
from django.utils import timezone
from potatoq import shared_task

from cams.models import Cam

RESOLUTION = re.compile(r"RESOLUTION=(\d+)x(\d+)")
CODECS = re.compile(r'CODECS="([^"]*)"')


def is_castable(playlist: str) -> bool:
    """Whether a pre-Google TV Chromecast can play some rendition of the stream.

    They decode H.264 up to 1080p, whatever level the stream declares (the cast
    proxy caps that). A media playlist declares nothing, so give it the benefit
    of the doubt.
    """
    variants = [
        line for line in playlist.splitlines() if line.startswith("#EXT-X-STREAM-INF:")
    ]
    if not variants:
        return True
    for variant in variants:
        resolution = RESOLUTION.search(variant)
        if resolution and (int(resolution[1]) > 1920 or int(resolution[2]) > 1080):
            continue
        codecs = CODECS.search(variant)
        video = [
            codec
            for codec in (codecs[1].split(",") if codecs else [])
            if not codec.strip().startswith("mp4a")
        ]
        if all(codec.strip().startswith(("avc1.", "avc3.")) for codec in video):
            return True
    return False


async def check_cam_status(cam):
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                cam.url,
                headers={"Referer": settings.P_REFERER},
                timeout=10.0,
            )
            response.raise_for_status()
            cam.offline_since = None
            cam.castable = is_castable(response.text)
    except (httpx.RequestError, httpx.HTTPStatusError):
        if cam.offline_since is None:
            cam.offline_since = timezone.now()
    return cam


@shared_task
async def check_cams():
    """Scheduled by POTATOQ["beat_schedule"] in surfcamsapi/settings.py."""
    cam_list = [cam async for cam in Cam.objects.all()]
    for i in range(0, len(cam_list), 10):
        batch = cam_list[i : i + 10]
        await asyncio.gather(*(check_cam_status(cam) for cam in batch))
    await Cam.objects.abulk_update(cam_list, ["offline_since", "castable"])
