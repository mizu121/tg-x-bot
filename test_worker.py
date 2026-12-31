"""Exercise the installed Telegram library with an offline HTTP transport."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import Application
from telegram.request import HTTPXRequest

import bot


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for key, value in {
            "DOWNLOAD_ROOT": self.root,
            "MESSAGE_LOG_PATH": self.root / "messages.jsonl",
            "FAILURE_LOG_PATH": self.root / "failures.jsonl",
            "LOADER_STICKER_FILE_ID": "",
            "LOADER_ANIMATION_FILE_ID": "",
            "APIFY_TOKEN": None,
            "download_slots": asyncio.Semaphore(1),
            "active_chat_ids": set(),
            "active_chat_lock": asyncio.Lock(),
        }.items():
            self.enterContext(patch.object(bot, key, value))

        self.upload_started = asyncio.Event()
        self.release = asyncio.Event()
        self.replied = asyncio.Event()
        self.calls = []
        self.reject_video = False
        transport = httpx.MockTransport(self.respond)
        request = HTTPXRequest(httpx_kwargs={"transport": transport})
        self.app = Application.builder().token("123:offline").request(request).updater(None).build()
        bot.register_handlers(self.app)
        await self.enterAsyncContext(self.app)
        self.context = SimpleNamespace(bot=self.app.bot)

    async def respond(self, request):
        method = request.url.path.rsplit("/", 1)[1]
        body = await request.aread()
        self.calls.append((method, body))
        reply = {"message_id": 11, "date": 100, "chat": {"id": 1, "type": "private"}}
        if method == "getMe":
            reply = {"id": 12, "is_bot": True, "first_name": "Test", "username": "offline_bot"}
        elif method == "sendMessage":
            if parse_qs(body.decode())["text"][0].startswith("Send a YouTube"):
                self.replied.set()
        elif method in {"sendVideo", "sendMediaGroup"}:
            if self.reject_video:
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: invalid video"})
            self.upload_started.set()
            await self.release.wait()
            raise httpx.WriteTimeout("simulated stalled upload", request=request)
        elif method == "sendChatAction":
            reply = True
        return httpx.Response(200, json={"ok": True, "result": reply})

    def update(self, text, number):
        msg = {"message_id": number, "date": 100, "chat": {"id": 1, "type": "private"}, "text": text}
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        return Update.de_json({"update_id": number, "message": msg}, self.app.bot)

    @staticmethod
    def fake_download(item, folder):
        folder.mkdir()
        path = folder / "test.mp4"
        path.write_bytes(b"sample-video-bytes")
        return bot.DownloadResult(path, "Test", "video")

    async def test_start_responds_while_upload_is_stalled(self):
        self.enterContext(patch.object(bot, "download_media_item", side_effect=self.fake_download))
        self.enterContext(patch.object(bot, "_video_needs_transcode", return_value=False))
        await self.app.start()
        try:
            await self.app.update_queue.put(self.update("https://www.instagram.com/reel/Example/", 1))
            await asyncio.wait_for(self.upload_started.wait(), timeout=3)
            await self.app.update_queue.put(self.update("/start", 2))
            await asyncio.wait_for(self.replied.wait(), timeout=2)
            self.assertFalse(self.release.is_set())
            self.assertEqual(bot.active_chat_ids, {1})
        finally:
            self.release.set()
            await self.app.stop()

        self.assertFalse(bot.active_chat_ids)
        self.assertFalse(list(self.root.glob("job-*")))
        self.assertEqual([m for m, body in self.calls if b"sample-video-bytes" in body], ["sendVideo"])
        self.assertEqual(bot.read_failures(1)[0]["error_type"], "TimedOut")

    async def test_rejected_format_still_sends_document(self):
        self.reject_video = True
        result = self.fake_download(None, self.root / "media")
        await bot.send_download(self.context, 1, result)
        self.assertEqual([m for m, body in self.calls if b"sample-video-bytes" in body],
                         ["sendVideo", "sendDocument"])

    async def test_ambiguous_instagram_failure_gets_actionable_telegram_reply(self):
        failure = bot.yt_dlp.utils.DownloadError(
            "ERROR: [Instagram] Example: Requested content is not available, rate-limit reached or login required. "
            "Use --cookies-from-browser or --cookies for the authentication."
        )
        with patch.object(bot, "download_media_item", side_effect=failure):
            await bot.handle_url(self.update("https://www.instagram.com/reel/Example/", 1), self.context)
        edits = [parse_qs(body.decode())["text"][0] for method, body in self.calls if method == "editMessageText"]
        self.assertIn("while signed out", edits[-1])
        self.assertNotIn("cookies", edits[-1])
        self.assertNotIn("YouTube", edits[-1])
        self.assertEqual(bot.read_failures(1)[0]["stage"], "instagram_download")
        self.assertFalse(bot.active_chat_ids)

    async def test_album_timeout_does_not_retry_individually(self):
        results = [self.fake_download(None, self.root / str(i)) for i in range(2)]
        self.release.set()
        with self.assertRaises(TimedOut):
            await bot.send_media_group(self.context, 1, results)
        self.assertEqual(self.calls[-1][0], "sendMediaGroup")
        self.assertEqual(self.calls[-1][1].count(b"sample-video-bytes"), 2)
        self.assertEqual(self.calls[-1][1].count(b"attach://"), 2)


if __name__ == "__main__":
    unittest.main()
