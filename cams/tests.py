import time
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest import mock

import httpx
from django.contrib.auth.models import User
from django.core import signing
from django.test import TestCase, TransactionTestCase, override_settings
from model_bakery import baker
from potatoq import current_app
from potatoq.testing import drain, due, reset

from cams.tasks import check_cams, is_castable
from cams.models import CAST_TOKEN_SALT, Cam

OFFLINE_SINCE = datetime(2026, 1, 1, tzinfo=UTC)
MASTER_1440P = (
    b"#EXTM3U\n"
    b'#EXT-X-STREAM-INF:BANDWIDTH=1400000,RESOLUTION=2560x1440,CODECS="avc1.4d6033"\n'
    b"chunks.m3u8?nimblesessionid=1\n"
)


# TransactionTestCase: tasks are enqueued on commit, which TestCase never does.
@override_settings(P_REFERER="https://referer.example")
class TestCheckCams(TransactionTestCase):
    def setUp(self):
        # The test database is reused (--reuse-db), and so is the broker in it.
        reset(current_app())
        self.online = baker.make(Cam, url="https://cams.example/online.m3u8")
        self.back_online = baker.make(
            Cam, url="https://cams.example/back.m3u8", offline_since=OFFLINE_SINCE
        )
        self.down = baker.make(Cam, url="https://cams.example/down.m3u8")
        self.still_down = baker.make(
            Cam, url="https://cams.example/down-2.m3u8", offline_since=OFFLINE_SINCE
        )
        self.too_big = baker.make(Cam, url="https://cams.example/1440p.m3u8")
        self.requests = []

    def run_check(self, error=None):
        async def fake_get(client, url, headers, timeout):
            self.requests.append((url, headers))
            request = httpx.Request("GET", url)
            if error is not None:
                raise error
            return httpx.Response(
                404 if "down" in url else 200,
                request=request,
                content=MASTER_1440P if "1440p" in url else b"#EXTM3U\n",
            )

        check_cams.delay()
        with mock.patch.object(httpx.AsyncClient, "get", fake_get):
            [task] = drain(current_app())
        self.assertEqual((task.name, task.state), ("cams.tasks.check_cams", "SUCCESS"))

    def assertOffline(self, cam, since=None):
        cam.refresh_from_db()
        self.assertIsNotNone(cam.offline_since)
        if since is not None:
            self.assertEqual(cam.offline_since, since)

    def assertOnline(self, cam):
        cam.refresh_from_db()
        self.assertIsNone(cam.offline_since)

    def test_check_cams(self):
        self.run_check()

        self.assertOnline(self.online)
        self.assertOnline(self.back_online)
        self.assertOffline(self.down)
        self.assertOffline(self.still_down, since=OFFLINE_SINCE)
        self.online.refresh_from_db()
        self.assertTrue(self.online.castable)
        self.too_big.refresh_from_db()
        self.assertFalse(self.too_big.castable)
        self.assertIn(
            (self.online.url, {"Referer": "https://referer.example"}), self.requests
        )

    def test_check_cams_unreachable(self):
        self.run_check(error=httpx.ConnectError("unreachable"))

        self.assertOffline(self.online)
        self.assertOffline(self.back_online, since=OFFLINE_SINCE)


class TestIsCastable(TestCase):
    def master(self, attributes):
        return (
            f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1400000,{attributes}\nchunks.m3u8\n"
        )

    def test_media_playlists_are_castable(self):
        self.assertTrue(is_castable("#EXTM3U\n#EXTINF:10.0,\nmedia_1.ts\n"))

    def test_h264_up_to_1080p_is_castable(self):
        for attributes in [
            'RESOLUTION=1920x1080,CODECS="avc1.4d6033"',
            'RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"',
            "RESOLUTION=1920x1080",
        ]:
            with self.subTest(attributes):
                self.assertTrue(is_castable(self.master(attributes)))

    def test_above_1080p_or_hevc_is_not_castable(self):
        for attributes in [
            'RESOLUTION=2560x1440,CODECS="avc1.4d6033"',
            'RESOLUTION=1920x1080,CODECS="hvc1.1.2.L180.80"',
        ]:
            with self.subTest(attributes):
                self.assertFalse(is_castable(self.master(attributes)))

    def test_any_castable_rendition_will_do(self):
        playlist = (
            MASTER_1440P.decode()
            + '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720,CODECS="avc1.4d401f"\n'
            + "low.m3u8\n"
        )
        self.assertTrue(is_castable(playlist))


class TestSchedule(TestCase):
    def test_check_cams_every_two_hours(self):
        app = current_app()
        self.assertIn(check_cams.name, app.tasks)
        start = datetime(2026, 10, 9, 11, 0, tzinfo=UTC)
        self.assertEqual(
            due(app, start, start + timedelta(hours=5)),
            [
                ("check-cams", datetime(2026, 10, 9, 12, 0, tzinfo=UTC)),
                ("check-cams", datetime(2026, 10, 9, 14, 0, tzinfo=UTC)),
                ("check-cams", datetime(2026, 10, 9, 16, 0, tzinfo=UTC)),
            ],
        )


@override_settings(P_REFERER="https://referer.example")
class TestProxy(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = baker.make(User)

    def setUp(self):
        self.async_client.force_login(self.user)
        self.requests = []

    def upstream(self, status, content_type, body):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(
                status, headers={"Content-Type": content_type}, content=body
            )

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
        return mock.patch.object(httpx, "AsyncClient", client)

    async def get(self, path):
        response = await self.async_client.get(path)
        body = b"".join([chunk async for chunk in response.streaming_content])
        return response, body

    async def test_proxies_playlist(self):
        with self.upstream(200, "application/vnd.apple.mpegurl", b"#EXTM3U"):
            response, body = await self.get("/p/cams.example/live/playlist.m3u8")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.apple.mpegurl")
        self.assertEqual(body, b"#EXTM3U")
        [request] = self.requests
        self.assertEqual(str(request.url), "https://cams.example/live/playlist.m3u8")
        self.assertEqual(request.headers["Referer"], "https://referer.example")

    async def test_proxies_segment(self):
        with self.upstream(200, "video/mp2t", b"\x47" * 188):
            response, body = await self.get("/p/cams.example/live/media_1.ts")

        self.assertEqual(response["Content-Type"], "video/mp2t")
        self.assertEqual(body, b"\x47" * 188)

    async def test_passes_through_upstream_errors(self):
        with self.upstream(404, "text/html", b"Not Found"):
            response, body = await self.get("/p/cams.example/live/media_0.ts")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(body, b"Not Found")

    async def test_requires_login(self):
        await self.async_client.alogout()
        with self.upstream(200, "video/mp2t", b""):
            response = await self.async_client.get("/p/cams.example/live/media_1.ts")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.requests, [])


@override_settings(P_REFERER="https://referer.example", HOST="https://surfcams.example")
class TestCastProxy(TestCase):
    """Chromecasts fetch streams without a session, using the cam's signed cast URL."""

    @classmethod
    def setUpTestData(cls):
        cls.cam = baker.make(Cam, url="https://cams.example/live/playlist.m3u8")

    def setUp(self):
        self.requests = []

    def upstream(self, status, content_type, body):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(
                status, headers={"Content-Type": content_type}, content=body
            )

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
        return mock.patch.object(httpx, "AsyncClient", client)

    def cast_path(self):
        url = self.cam.cast_url()
        self.assertTrue(url.startswith("https://surfcams.example/c/"))
        return url.removeprefix("https://surfcams.example")

    async def get(self, path):
        response = await self.async_client.get(path)
        if response.streaming:
            body = b"".join([chunk async for chunk in response.streaming_content])
        else:
            body = response.content
        return response, body

    async def test_proxies_playlist_without_login(self):
        with self.upstream(200, "application/vnd.apple.mpegurl", b"#EXTM3U"):
            response, body = await self.get(self.cast_path())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertEqual(body, b"#EXTM3U")
        [request] = self.requests
        self.assertEqual(str(request.url), "https://cams.example/live/playlist.m3u8")
        self.assertEqual(request.headers["Referer"], "https://referer.example")

    async def test_caps_declared_h264_level_in_playlists(self):
        master = (
            b"#EXTM3U\n"
            b'#EXT-X-STREAM-INF:BANDWIDTH=1395122,RESOLUTION=1920x1080,CODECS="avc1.4d6033"\n'
            b"chunks.m3u8?nimblesessionid=1\n"
            b'#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"\n'
            b"low.m3u8\n"
        )
        with self.upstream(200, "application/vnd.apple.mpegurl", master):
            response, body = await self.get(self.cast_path())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertEqual(
            body,
            master.replace(b"avc1.4d6033", b"avc1.4d6029"),
        )

    async def test_proxies_relative_segments(self):
        segment = self.cast_path().replace("playlist.m3u8", "media_1.ts")
        with self.upstream(200, "video/mp2t", b"\x47" * 188):
            response, body = await self.get(segment)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, b"\x47" * 188)
        [request] = self.requests
        self.assertEqual(str(request.url), "https://cams.example/live/media_1.ts")

    async def test_rejects_other_hosts(self):
        path = self.cast_path().replace("cams.example", "evil.example")
        with self.upstream(200, "video/mp2t", b""):
            response, _ = await self.get(path)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.requests, [])

    async def test_rejects_bad_tokens(self):
        token = signing.dumps("cams.example", salt="something else")
        with self.upstream(200, "video/mp2t", b""):
            response, _ = await self.get(f"/c/{token}/cams.example/live/media_1.ts")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.requests, [])

    async def test_rejects_expired_tokens(self):
        token = signing.dumps("cams.example", salt=CAST_TOKEN_SALT)
        path = f"/c/{token}/cams.example/live/media_1.ts"
        with (
            self.upstream(200, "video/mp2t", b""),
            mock.patch("time.time", return_value=time.time() + 2 * 24 * 60 * 60),
        ):
            response, _ = await self.get(path)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.requests, [])

    async def test_forwards_query_string(self):
        segment = self.cast_path().replace("playlist.m3u8", "media_1.ts?session=42")
        with self.upstream(200, "video/mp2t", b"\x47" * 188):
            response, _ = await self.get(segment)

        self.assertEqual(response.status_code, 200)
        [request] = self.requests
        self.assertEqual(
            str(request.url), "https://cams.example/live/media_1.ts?session=42"
        )

    def test_non_https_cams_cast_their_own_url(self):
        cam = baker.make(Cam, url="http://cdn.example/live.mp4")
        self.assertEqual(cam.cast_url(), "http://cdn.example/live.mp4")


class TestCamPage(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = baker.make(User)
        cls.cam = baker.make(
            Cam,
            slug="supertubos",
            title="Supertubos",
            subtitle="Beachcam",
            url="https://cams.example/live/playlist.m3u8",
        )

    def test_renders_cast_button(self):
        self.client.force_login(self.user)
        response = self.client.get(f"/cams/{self.cam.slug}/")

        self.assertContains(response, "<google-cast-launcher")
        self.assertContains(response, "cast_sender.js")
        self.assertContains(response, "setupCast(")
        self.assertContains(response, "/cast-error/")
        self.assertContains(response, "/p/cams.example/live/playlist.m3u8")
        self.assertIn("/c/", response.context["cast_url"])

    def test_hides_cast_button_for_uncastable_cams(self):
        cam = baker.make(Cam, url="https://cams.example/1440p.m3u8", castable=False)
        self.client.force_login(self.user)
        response = self.client.get(f"/cams/{cam.slug}/")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<google-cast-launcher")
        self.assertNotContains(response, "cast_sender.js")
        self.assertNotContains(response, "setupCast(")


class TestCastError(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = baker.make(User)

    def setUp(self):
        self.client.force_login(self.user)

    def post(self, body):
        return self.client.post("/cast-error/", body, content_type="application/json")

    def test_logs_the_report(self):
        report = {"cam": "carcavelos", "stage": "load", "error": "LOAD_FAILED"}
        with self.assertLogs("surfcamsapi.urls", "ERROR") as logs:
            response = self.post(report)

        self.assertEqual(response.status_code, 204)
        [record] = logs.records
        self.assertEqual(
            record.getMessage(), "Cast failed (load) for carcavelos: LOAD_FAILED"
        )

    def test_truncates_long_fields(self):
        with self.assertLogs("surfcamsapi.urls", "ERROR") as logs:
            self.post({"cam": "x", "stage": "load", "error": "e" * 10_000})

        [record] = logs.records
        self.assertEqual(len(record.error), 500)

    def test_rejects_invalid_reports(self):
        self.assertEqual(self.post("not json").status_code, 400)
        self.assertEqual(self.post(["a list"]).status_code, 400)

    def test_requires_login(self):
        self.client.logout()
        with self.assertNoLogs("surfcamsapi.urls", "ERROR"):
            response = self.post({"cam": "x", "stage": "load", "error": "e"})

        self.assertEqual(response.status_code, 302)

    def test_rejects_get(self):
        self.assertEqual(self.client.get("/cast-error/").status_code, 405)
