"""Offline checks for Reel URL handling and Apify result selection."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot


INSTAGRAM = "https://www.instagram.com"
REEL = INSTAGRAM + "/reel/CODE/"
VIDEO = "https://scontent.cdninstagram.com/reel.mp4"
OTHER_VIDEO = "https://scontent.cdninstagram.com/other.mp4"
POSTER = "https://scontent.cdninstagram.com/poster.jpg"


class ReelInputTests(unittest.TestCase):
    def test_instagram_replies_distinguish_known_failures_from_ambiguous_responses(self):
        for error, advice in [
            ("Private profile", "followers"),
            ("HTTP Error 429: Too Many Requests", "limiting requests"),
            ("Restricted Video", "restricts access"),
            ("The webpage request was redirected to the login page", "login page"),
            ("There is no video in this post", "couldn't find a video"),
            ("Instagram sent an empty media response", "while signed out"),
            ("Requested content is not available, rate-limit reached or login required", "while signed out"),
        ]:
            with self.subTest(error=error):
                reply = bot._instagram_error_message(error)
                self.assertIn(advice, reply)
                self.assertNotIn("cookies", reply)

    def test_reel_permalink_variants_and_share_redirect(self):
        for path, expected in (
            ("/creator/reel/CODE/", REEL),
            ("/reels/CODE/", REEL),
            ("/share/reel/CODE/", INSTAGRAM + "/share/reel/CODE/"),
        ):
            with self.subTest(path=path):
                self.assertEqual(bot._normalize_download_url(INSTAGRAM + path), expected)

    @patch.object(bot, "_apify_client")
    def test_actor_mode_matches_url(self, factory):
        client = factory.return_value
        start = client.actor.return_value.start
        start.return_value = SimpleNamespace(id="run1")
        client.run.return_value.wait_for_finish.return_value = SimpleNamespace(
            status="SUCCEEDED", default_dataset_id="data1"
        )
        client.dataset.return_value.iterate_items.return_value = [{"videoUrl": VIDEO}]
        for path, mode in (
            ("/reel/CODE/", "reels"),
            ("/share/reel/CODE/", "reels"),
            ("/creator/reels/", "reels"),
            ("/p/CODE/", "posts"),
        ):
            with self.subTest(path=path):
                start.reset_mock()
                bot.fetch_instagram_items([INSTAGRAM + path], 1)
                start.assert_called_once()
                self.assertEqual(start.call_args.kwargs["run_input"]["resultsType"], mode)


class ReelResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.update = SimpleNamespace(message=object())
        self.context = object()
        self.progress = AsyncMock()
        self.enterContext(patch.object(bot, "APIFY_TOKEN", "test"))
        self.fetch = self.enterContext(patch.object(bot, "fetch_instagram_items"))
        self.send = self.enterContext(patch.object(bot, "process_and_send_media_items"))
        self.direct = self.enterContext(patch.object(bot, "process_and_send_url"))

    async def assert_reel_selection(self, rows):
        self.fetch.return_value = rows
        await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        self.send.assert_awaited_once()
        items = self.send.await_args.args[2]
        self.assertEqual([(item.kind, item.url) for item in items], [("video", VIDEO)])
        self.direct.assert_not_awaited()
        self.progress.delete.assert_awaited_once()

    async def test_skips_wrong_shortcode_before_matching_video(self):
        await self.assert_reel_selection([
            {"shortCode": "OTHER", "videoUrl": OTHER_VIDEO},
            {"shortCode": "CODE", "url": INSTAGRAM + "/p/CODE/", "videoUrl": VIDEO},
        ])

    async def test_top_level_video_has_priority_over_thumbnail_children(self):
        await self.assert_reel_selection([{
            "shortCode": "CODE",
            "type": "Video",
            "videoUrl": VIDEO,
            "childPosts": [{"displayUrl": POSTER}],
        }])

    async def test_video_versions_without_main_video_url(self):
        await self.assert_reel_selection([{
            "shortCode": "CODE",
            "type": "Video",
            "displayUrl": POSTER,
            "video_versions": [{"url": VIDEO}],
        }])

    async def test_profile_sends_only_distinct_valid_reels(self):
        self.fetch.return_value = [
            {"error": "no_items", "videoUrl": OTHER_VIDEO},
            {"type": "Image", "displayUrl": POSTER},
            {"shortCode": "CODE", "videoUrl": VIDEO},
            {"shortCode": "CODE", "videoUrl": VIDEO + "?signature=new"},
            {"shortCode": "OTHER", "videoUrl": OTHER_VIDEO},
        ]
        await bot.handle_reels(self.update, self.context, "creator", 2, self.progress)
        sent = [(item.kind, item.url) for call in self.send.await_args_list for item in call.args[2]]
        self.assertEqual(sent, [("video", VIDEO), ("video", OTHER_VIDEO)])
        self.progress.delete.assert_awaited_once()

    async def test_share_token_is_not_used_as_post_id(self):
        self.fetch.return_value = [{"shortCode": "REAL", "type": "Video", "displayUrl": POSTER}]
        await bot.handle_instagram_url(self.update, self.context, INSTAGRAM + "/share/reel/OPAQUE/", self.progress)
        self.direct.assert_awaited_once_with(self.update, self.context, INSTAGRAM + "/p/REAL/", self.progress)

    async def test_private_result_stops_without_retries(self):
        self.fetch.return_value = [{"error": "private_profile"}]
        await bot.handle_instagram_url(self.update, self.context, REEL, self.progress)
        self.send.assert_not_awaited()
        self.direct.assert_not_awaited()
        self.assertIn("followers", self.progress.finish.await_args.args[0])

    async def test_empty_post_lookup_tries_original_post_once(self):
        self.fetch.return_value = [{"error": "no_items"}]
        post = INSTAGRAM + "/p/CODE/"
        await bot.handle_instagram_url(self.update, self.context, post, self.progress)
        self.fetch.assert_called_once_with([post], 1)
        self.direct.assert_awaited_once_with(self.update, self.context, post, self.progress)
        self.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
