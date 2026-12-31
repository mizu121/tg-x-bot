"""Offline regression tests for Instagram URL routing and Telegram progress."""

import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import bot


REEL = "https://www.instagram.com/reel/POST/"
SIGNED_VIDEO = (
    "https://instagram.example.fna.fbcdn.net/o1/v/t2/f2/video.mp4"
    "?_nc_cat=101&token=" + "aB%2Fc%3D" * 256 + "&oh=example&oe=1234"
)


class InstagramRoutingTests(unittest.TestCase):
    @patch.object(bot, "_download_with_ydlp")
    @patch.object(bot, "_download_direct_media")
    def test_signed_video_url_reaches_direct_download_unchanged(self, direct, ydlp):
        folder = Path("job")
        bot.download_video(SIGNED_VIDEO, folder, "Caption")
        direct.assert_called_once_with(SIGNED_VIDEO, folder, "Caption", "video")
        ydlp.assert_not_called()

    @patch.object(bot, "_download_with_ydlp")
    @patch.object(bot, "_download_direct_media")
    def test_query_text_does_not_turn_reel_into_direct_media(self, direct, ydlp):
        url = REEL + "?igsh=scontent"
        folder = Path("job")
        bot.download_video(url, folder, "Caption")
        ydlp.assert_called_once_with(url, folder, "Caption")
        direct.assert_not_called()

    def test_canonical_profile(self):
        self.assertEqual(
            bot._normalize_download_url("http://instagram.com/example.user?igsh=abc"),
            "https://www.instagram.com/example.user/",
        )

    def test_reel_without_tracking(self):
        self.assertEqual(bot._normalize_download_url(REEL + "?igsh=abc"), REEL)

    def test_short_share_link_retains_its_redirect_path(self):
        path = "/share/reel/AbC123_-/"
        normalized = bot._normalize_download_url("https://www.instagram.com" + path + "?igsh=abc")
        parsed = urlparse(normalized)
        self.assertEqual(parsed.hostname, "www.instagram.com")
        self.assertEqual(parsed.path, path)

    @patch.object(bot, "APIFY_MAX_CHARGE_USD", "0.05")
    @patch.object(bot, "_apify_client")
    def test_actor_is_bounded_and_keeps_spend_limit(self, factory):
        client = factory.return_value
        actor = client.actor.return_value
        actor.start.return_value = SimpleNamespace(id="run1")
        poll = client.run.return_value.wait_for_finish
        poll.return_value = SimpleNamespace(status="SUCCEEDED", default_dataset_id="data1")
        client.dataset.return_value.iterate_items.return_value = [{"videoUrl": SIGNED_VIDEO}]
        self.assertEqual(bot.fetch_instagram_items([REEL], 1), [{"videoUrl": SIGNED_VIDEO}])
        self.assertEqual(actor.start.call_args.kwargs["max_total_charge_usd"], Decimal("0.05"))
        self.assertEqual(actor.start.call_args.kwargs["run_timeout"], timedelta(seconds=120))
        client.run.assert_called_once_with("run1")
        poll.assert_called_once_with(wait_duration=timedelta(seconds=135), timeout=timedelta(seconds=150))
        client.dataset.assert_called_once_with("data1")


class InstagramHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.update = SimpleNamespace(message=object())
        self.context = object()
        self.progress = AsyncMock()

    @patch.object(bot, "APIFY_TOKEN", "test")
    @patch.object(bot, "process_and_send_url")
    @patch.object(bot, "process_and_send_media_items")
    @patch.object(bot, "fetch_instagram_items")
    async def test_error_row_before_valid_video(self, fetch, send, direct):
        fetch.return_value = [{"error": "unavailable"}, {"videoUrl": SIGNED_VIDEO}]
        await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        send.assert_awaited_once()
        items = send.await_args.args[2]
        self.assertEqual([(m.kind, m.url) for m in items], [("video", SIGNED_VIDEO)])
        direct.assert_not_awaited()
        self.progress.delete.assert_awaited_once()

    @patch.object(bot, "APIFY_TOKEN", None)
    @patch.object(bot, "fetch_instagram_items")
    @patch.object(bot, "process_and_send_url")
    async def test_direct_success_removes_progress(self, direct, fetch):
        await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        fetch.assert_not_called()
        direct.assert_awaited_once_with(self.update, self.context, REEL, self.progress)
        self.progress.delete.assert_awaited_once()

    @patch.object(bot, "APIFY_TOKEN", "test")
    @patch.object(bot, "process_and_send_url")
    @patch.object(bot, "process_and_send_media_items")
    @patch.object(bot, "fetch_instagram_items")
    async def test_reel_fallback_for_unusable_lookup(self, fetch, send, direct):
        fetch.side_effect = [RuntimeError("lookup failed"), [], [{"type": "Video", "displayUrl": "https://example.org/poster.jpg"}]]
        for attempt in range(3):
            with self.subTest(attempt=attempt):
                await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
                direct.assert_awaited_once_with(self.update, self.context, REEL, self.progress)
                direct.reset_mock()
        send.assert_not_awaited()

    @patch.object(bot, "APIFY_TOKEN", "test")
    @patch.object(bot, "process_and_send_url")
    @patch.object(bot, "process_and_send_media_items")
    @patch.object(bot, "fetch_instagram_items", return_value=[{"videoUrl": SIGNED_VIDEO}])
    async def test_retry_cdn_failure_but_never_telegram_timeout(self, fetch, send, direct):
        send.side_effect = bot.requests.ConnectionError("unreachable")
        await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        direct.assert_awaited_once()
        direct.reset_mock()
        send.side_effect = bot.TelegramError("timeout")
        with self.assertRaises(bot.TelegramError):
            await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        direct.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
