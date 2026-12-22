"""A per-video sign-in check must not take YouTube down for everybody."""

import contextlib
import unittest
from unittest import mock

import yt_dlp

from noteblock import sources

BAD = "jNQXAC9IVRw"
BAD2 = "9bZkp7q19f0"
GOOD = "dQw4w9WgXcQ"


def watch(video: str) -> str:
    return f"https://www.youtube.com/watch?v={video}"


class SignInTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.signed_in = {BAD, BAD2}  # videos that answer with the sign-in check
        self.calls: list[tuple[str, bool]] = []
        self.fast = False
        patches = [
            mock.patch.object(sources, "_ydl", self.fake_ydl),
            mock.patch.object(sources, "uses_fast_clients", lambda: self.fast),
            mock.patch.object(sources, "fast_refused", return_value=False),
            mock.patch.object(sources, "check_pot_provider"),
            mock.patch.object(sources, "_youtube_blocked_until", 0.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.reset()
        self.addCleanup(self.reset)

    @staticmethod
    def reset():
        sources.reset_signin_state()
        sources._LOOKUPS.clear()
        sources._INFLIGHT.clear()
        sources._youtube_blocked_until = 0.0

    @contextlib.contextmanager
    def fake_ydl(self, opts):
        test = self

        class Ydl:
            def extract_info(self, query, download=False):
                test.calls.append((query, "extractor_args" in opts))
                video = query.rsplit("=", 1)[-1]
                if video in test.signed_in:
                    raise yt_dlp.utils.DownloadError(
                        f"ERROR: [youtube] {video}: Sign in to confirm you’re not a bot"
                    )
                return {"id": video, "url": "https://x/a.m4a", "title": video}

        yield Ydl()

    async def test_prewarm_sign_in_does_not_open_the_breaker(self):
        with (
            mock.patch.object(sources, "PREWARM_VIDEO", watch(BAD)),
            mock.patch.object(sources.subprocess, "run"),
            mock.patch.object(sources.ytmusic, "find_video", mock.AsyncMock()),
            mock.patch.object(sources.ytmusic, "suggest", mock.AsyncMock()),
        ):
            await sources.prewarm(None)
        self.assertFalse(sources.youtube_blocked())
        self.assertNotIn(BAD, sources.PREWARM_VIDEO)

    async def test_one_video_sign_in_skips_only_that_track(self):
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(BAD), flat=False)
        self.assertFalse(sources.youtube_blocked())
        info = await sources._extract(watch(GOOD), flat=False)
        self.assertEqual(info["id"], GOOD)

    async def test_the_video_is_remembered_and_not_asked_again(self):
        for _ in range(2):
            with self.assertRaises(sources.YouTubeSignInError):
                await sources._extract(watch(BAD), flat=False)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(sources.youtube_blocked())

    async def test_two_different_videos_open_the_breaker(self):
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(BAD), flat=False)
        with self.assertRaises(sources.YouTubeBlockedError):
            await sources._extract(watch(BAD2), flat=False)
        self.assertTrue(sources.youtube_blocked())

    async def test_two_videos_more_than_five_minutes_apart_do_not(self):
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(BAD), flat=False)
        sources._signin_seen[BAD] -= sources.SIGNIN_WINDOW + 1  # it happened long ago
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(BAD2), flat=False)
        self.assertFalse(sources.youtube_blocked())

    async def test_the_same_video_failing_after_the_default_clients_opens_it(self):
        self.fast = True
        with self.assertRaises(sources.YouTubeBlockedError):
            await sources._extract(watch(BAD), flat=False)
        self.assertEqual(len(self.calls), 2)  # the fast client, then the defaults
        self.assertTrue(sources.youtube_blocked())

    async def test_speculative_sign_ins_never_open_the_breaker(self):
        with sources.background_lookups():
            for video in (BAD, BAD2):
                with self.assertRaises(sources.YouTubeSignInError):
                    await sources._extract(watch(video), flat=False)
        self.assertFalse(sources.youtube_blocked())

    async def test_autocomplete_prefetch_sign_ins_never_open_the_breaker(self):
        for video in (BAD, BAD2):
            self.assertFalse(await sources.prefetch(watch(video), mock.Mock(), mock.Mock()))
        self.assertFalse(sources.youtube_blocked())
        self.assertEqual(sources._signin_seen, {})  # not counted towards the breaker either


if __name__ == "__main__":
    unittest.main()
