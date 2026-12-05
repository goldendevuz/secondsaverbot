import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

os.environ["USE_REDIS"] = "False"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import cache  # noqa: E402
import delivery  # noqa: E402
import handlers  # noqa: E402
import web  # noqa: E402

TOKEN = "123456:TEST-token"


def init_data(user_id: int, age: int = 0, token: str = TOKEN) -> str:
    fields = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class FakeBot:
    token = TOKEN

    def __init__(self):
        self.sent = []

    async def send_video(self, **kw):
        self.sent.append(("video", kw))

    async def send_audio(self, **kw):
        self.sent.append(("audio", kw))


def auth(user_id: int, **kw):
    return {"Authorization": f"tma {init_data(user_id, **kw)}"}


class UrlTests(unittest.TestCase):
    def test_only_known_hosts(self):
        self.assertTrue(delivery.is_supported("https://youtu.be/dQw4w9WgXcQ"))
        for bad in ("http://127.0.0.1/", "https://youtube.com.evil.test/", "file:///etc/passwd",
                    "https://youtu.be/a b", "https://youtu.be/" + "a" * 3000):
            self.assertFalse(delivery.is_supported(bad), bad)

    def test_platform(self):
        self.assertEqual(delivery.platform_of("https://youtu.be/x"), "youtube")
        self.assertEqual(delivery.platform_of("https://www.instagram.com/reel/x"), "instagram")
        self.assertEqual(delivery.platform_of("https://x.com/a/status/1"), "x")


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cache._history.clear()
        self.bot = FakeBot()
        self.client = TestClient(TestServer(web.make_app(self.bot)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_requires_valid_fresh_init_data(self):
        for headers in ({}, auth(1, token="999:other"), auth(1, age=2 * 86400)):
            response = await self.client.get("/api/history", headers=headers)
            self.assertEqual(response.status, 401)
        self.assertEqual((await self.client.get("/api/history", headers=auth(1))).status, 200)

    async def test_rejects_bad_input(self):
        yt = "https://youtu.be/dQw4w9WgXcQ"
        cases = [
            {"url": "http://169.254.169.254/", "choice": "video"},
            {"url": "https://www.youtube.com/@channel", "choice": "720"},
            {"url": yt, "choice": "999"},
            {"url": yt, "choice": "720", "clip": [0, 3600]},
            {"url": yt, "choice": "audio", "clip": [0, 10]},
            {"url": "https://x.com/a/status/1", "choice": "audio"},
        ]
        for body in cases:
            response = await self.client.post("/api/download", json=body, headers=auth(1))
            self.assertEqual(response.status, 400, body)

    async def test_history_is_private_and_hides_file_id(self):
        await delivery.remember(1, "https://x.com/a/status/1", "video", "video", "FILE-1", title="Mine")
        mine = (await (await self.client.get("/api/history", headers=auth(1))).json())["items"]
        self.assertEqual([i["title"] for i in mine], ["Mine"])
        self.assertNotIn("file_id", mine[0])
        item = mine[0]["id"]
        self.assertEqual((await (await self.client.get("/api/history", headers=auth(2))).json())["items"], [])
        self.assertEqual((await self.client.post(f"/api/history/{item}/send", headers=auth(2))).status, 404)
        self.assertEqual((await self.client.delete(f"/api/history/{item}", headers=auth(2))).status, 404)
        self.assertEqual((await self.client.post(f"/api/history/{item}/send", headers=auth(1))).status, 200)
        self.assertEqual(self.bot.sent[0][1]["chat_id"], 1)
        self.assertEqual((await self.client.delete(f"/api/history/{item}", headers=auth(1))).status, 200)

    async def test_download_job_delivers_to_the_caller(self):
        cached = {"file_id": "CACHED", "media_type": "video", "width": 1, "height": 1}
        with mock.patch.object(delivery, "get_cached_media", mock.AsyncMock(return_value=cached)):
            response = await self.client.post(
                "/api/download", json={"url": "https://x.com/a/status/1", "choice": "video"}, headers=auth(7))
            self.assertEqual(response.status, 202)
            job = self.client.app[web.JOBS][(await response.json())["id"]]
            await job.task
        self.assertEqual(job.status, "done")
        self.assertEqual(self.bot.sent[0][1]["chat_id"], 7)
        other = await (await self.client.get("/api/jobs", headers=auth(8))).json()
        self.assertEqual(other["items"], [])


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_download_is_sent_remembered_and_cleaned(self):
        cache._history.clear()
        clip_file = Path("fresh-test.mp4")
        clip_file.write_bytes(b"x" * 10)

        async def fake_download(status, url, quality, clip):
            return {"filename": str(clip_file), "thumbnail": None, "duration": 5, "width": 2,
                    "height": 2, "title": "T"}

        bot = FakeBot()

        async def send_video(**kw):
            return SimpleNamespace(video=SimpleNamespace(file_id="NEW"))

        bot.send_video = send_video
        with mock.patch.object(delivery, "download_video", fake_download):
            await delivery.deliver(bot, 3, 3, "https://youtu.be/dQw4w9WgXcQ", "720", None, clip=(1, 6))
        self.assertFalse(clip_file.exists())
        item = (await cache.get_history(3))[0]
        self.assertEqual((item["file_id"], item["clip"], item["size"]), ("NEW", [1, 6], 10))


class CardTests(unittest.TestCase):
    def test_no_button_for_a_quality_telegram_cannot_take(self):
        info = {"title": "T", "sizes": {720: 1000, 2160: delivery.MAX_TELEGRAM_SIZE + 1}, "channel_id": None}
        text, markup = handlers.build_youtube_card(info, "vid")
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("dl:720:vid", data)
        self.assertNotIn("dl:2160:vid", data)
        self.assertIn("2160p", text)


if __name__ == "__main__":
    unittest.main()
