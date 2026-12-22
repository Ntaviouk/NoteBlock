"""Account cookies are used only for videos that ask for a sign-in (YTDLP_COOKIES_MODE)."""

import asyncio
import contextlib
import os
import tempfile
import unittest
from unittest import mock

import yt_dlp

from noteblock import sources
from noteblock.streaming import request_headers

AGE = "jNQXAC9IVRw"  # age-restricted: needs the account
AGE2 = "9bZkp7q19f0"
OPEN = "dQw4w9WgXcQ"
DEAD = "aaaaaaaaaaa"  # asks for a sign-in even with the cookies


def watch(video: str) -> str:
    return f"https://www.youtube.com/watch?v={video}"


class CookieFallbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls: list[tuple[str, bool]] = []  # (video id, with a cookiefile)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jar = os.path.join(tmp.name, "shared.txt")
        with open(self.jar, "w") as f:
            f.write("# Netscape HTTP Cookie File\n")
        env = mock.patch.dict(
            os.environ, {"YTDLP_COOKIES_MODE": "", "YTDLP_COOKIES_MAX_PER_HOUR": ""}
        )
        patches = [
            env,
            mock.patch.object(sources, "_ydl", self.fake_ydl),
            mock.patch.object(sources, "_cookie_file", lambda: self.jar),
            mock.patch.object(sources, "uses_fast_clients", lambda: False),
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
                video = query.rsplit("=", 1)[-1]
                cookie = opts.get("cookiefile")
                test.calls.append((video, bool(cookie)))
                if cookie:
                    if os.environ.get("YTDLP_COOKIES_MODE") != "always":
                        test.assertNotEqual(cookie, test.jar)  # a private copy, not the shared file
                    test.assertTrue(os.path.exists(cookie))
                if video in (AGE, AGE2) and not cookie or video == DEAD:
                    raise yt_dlp.utils.DownloadError(
                        f"ERROR: [youtube] {video}: Sign in to confirm your age. "
                        "This video may be inappropriate for some users."
                    )
                return {"id": video, "url": "https://x/a.m4a", "title": video}

        yield Ydl()

    async def test_normal_extraction_has_no_cookies(self):
        info = await sources._extract(watch(OPEN), flat=False)
        self.assertEqual(info["id"], OPEN)
        self.assertEqual(self.calls, [(OPEN, False)])

    async def test_age_gate_retries_with_cookies_and_is_remembered(self):
        info = await sources._extract(watch(AGE), flat=False)
        self.assertEqual(info["id"], AGE)
        self.assertEqual(self.calls, [(AGE, False), (AGE, True)])
        self.assertTrue(sources.needs_cookies(AGE))
        self.assertFalse(sources.youtube_blocked())
        self.assertEqual(sources._signin_seen, {})  # not counted towards the breaker
        self.assertIsNone(sources._SIGNIN_VIDEOS.get(AGE))  # nor the negative cache

    async def test_known_video_goes_straight_to_the_cookies(self):
        await sources._extract(watch(AGE), flat=False)
        sources._LOOKUPS.clear()
        self.calls.clear()
        with self.assertLogs(sources.log, "INFO") as logs:
            await sources._extract(watch(AGE), flat=False)
        self.assertEqual(self.calls, [(AGE, True)])
        self.assertTrue(
            any(f"Used account cookies for age-restricted video {AGE}" in m for m in logs.output)
        )

    async def test_still_failing_keeps_the_per_video_skip(self):
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(DEAD), flat=False)
        self.assertEqual(self.calls, [(DEAD, False), (DEAD, True)])
        self.assertFalse(sources.needs_cookies(DEAD))
        self.assertIsNotNone(sources._SIGNIN_VIDEOS.get(DEAD))
        self.calls.clear()
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(DEAD), flat=False)
        self.assertEqual(self.calls, [])

    async def test_background_lookup_never_uses_cookies(self):
        with sources.background_lookups():
            with self.assertRaises(sources.YouTubeSignInError):
                await sources._extract(watch(AGE), flat=False)
        self.assertEqual(self.calls, [(AGE, False)])
        self.assertFalse(sources.youtube_blocked())
        # the user's own request then gets the cookies, even though the guess recorded the check
        info = await sources._extract(watch(AGE), flat=False)
        self.assertEqual(info["id"], AGE)
        self.assertEqual(self.calls[-1], (AGE, True))

    async def test_background_lookup_of_a_known_video_does_not_use_cookies(self):
        await sources._extract(watch(AGE), flat=False)
        sources._LOOKUPS.clear()
        self.calls.clear()
        with sources.background_lookups():
            with self.assertRaises(sources.YouTubeSignInError):
                await sources._extract(watch(AGE), flat=False)
        self.assertEqual(self.calls, [])
        await sources._extract(watch(AGE), flat=False)  # resolved with the cookies: cached
        self.calls.clear()
        with sources.background_lookups():  # a cookie-resolved result is reused as is
            await sources._extract(watch(AGE), flat=False)
        self.assertEqual(self.calls, [])

    async def start_background(self, video: str) -> asyncio.Future:
        """A speculative (autocomplete) lookup of /play's first step, still running."""
        with sources.background_lookups():
            speculative = asyncio.ensure_future(sources._extract(watch(video), flat=True))
        await asyncio.sleep(0)  # it has started its extraction
        return speculative

    async def test_user_joining_a_background_lookup_gets_the_cookie_retry(self):
        speculative = await self.start_background(AGE)
        info = await sources._extract(watch(AGE), flat=True)  # /play joins the shared extraction
        self.assertEqual(info["id"], AGE)
        with self.assertRaises(sources.YouTubeSignInError):  # the guess itself never uses cookies
            await speculative
        self.assertEqual(self.calls, [(AGE, False), (AGE, True)])
        self.assertTrue(sources.needs_cookies(AGE))
        self.assertFalse(sources.youtube_blocked())
        self.assertEqual(sources._signin_seen, {})
        self.assertIsNone(sources._SIGNIN_VIDEOS.get(AGE))
        self.assertIsNone(sources._SIGNIN_BY_BACKGROUND.get(AGE))
        self.calls.clear()
        self.assertEqual((await sources._extract(watch(AGE), flat=True))["id"], AGE)
        self.assertEqual(self.calls, [])  # remembered

    async def test_user_after_a_failed_prefetch_gets_the_cookie_retry(self):
        self.assertFalse(await sources.prefetch(watch(AGE), None, None))
        self.assertIsNotNone(sources._SIGNIN_VIDEOS.get(AGE))  # the guess left a negative entry
        self.assertEqual(self.calls, [(AGE, False)])
        info = await sources._extract(watch(AGE), flat=True)  # ... which never blocks /play
        self.assertEqual(info["id"], AGE)
        self.assertEqual(self.calls, [(AGE, False), (AGE, True)])
        self.assertIsNone(sources._SIGNIN_VIDEOS.get(AGE))

    async def test_joined_retry_that_fails_too_skips_the_video(self):
        speculative = await self.start_background(DEAD)
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(DEAD), flat=True)
        with self.assertRaises(sources.YouTubeSignInError):
            await speculative
        self.assertEqual(self.calls, [(DEAD, False), (DEAD, True)])  # one cookie try, no more
        self.assertFalse(sources.needs_cookies(DEAD))
        self.assertFalse(sources.youtube_blocked())  # a single video never opens the breaker
        self.assertIsNotNone(sources._SIGNIN_VIDEOS.get(DEAD))

    async def test_joined_retry_respects_the_rate_limit_and_mode(self):
        os.environ["YTDLP_COOKIES_MAX_PER_HOUR"] = "0"
        speculative = await self.start_background(AGE)
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(AGE), flat=True)
        with self.assertRaises(sources.YouTubeSignInError):
            await speculative
        self.assertEqual(self.calls, [(AGE, False)])
        os.environ["YTDLP_COOKIES_MAX_PER_HOUR"] = ""
        os.environ["YTDLP_COOKIES_MODE"] = "off"
        speculative = await self.start_background(AGE2)
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(AGE2), flat=True)
        with self.assertRaises(sources.YouTubeSignInError):
            await speculative
        self.assertEqual(self.calls[1:], [(AGE2, False)])

    async def test_rate_limit(self):
        os.environ["YTDLP_COOKIES_MAX_PER_HOUR"] = "1"
        await sources._extract(watch(AGE), flat=False)
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(AGE2), flat=False)
        self.assertEqual(self.calls[-1], (AGE2, False))  # no second cookie extraction
        self.assertFalse(sources.youtube_blocked())  # skipping for the limit never opens it
        sources._cookie_uses[0] -= 3601  # an hour later (the 30 minute skip has run out too)
        sources._SIGNIN_VIDEOS.clear()
        info = await sources._extract(watch(AGE2), flat=False)
        self.assertEqual(info["id"], AGE2)

    async def test_mode_always_keeps_the_old_behaviour(self):
        os.environ["YTDLP_COOKIES_MODE"] = "always"
        await sources._extract(watch(OPEN), flat=False)
        self.assertEqual(self.calls, [(OPEN, True)])
        self.assertEqual(sources._ydl_opts(flat=False)["cookiefile"], self.jar)
        with self.assertRaises(sources.YouTubeSignInError):  # no extra retry
            await sources._extract(watch(DEAD), flat=False)
        self.assertEqual(self.calls[1:], [(DEAD, True)])

    async def test_mode_off_never_uses_cookies(self):
        os.environ["YTDLP_COOKIES_MODE"] = "off"
        self.assertIsNone(sources.load_cookies())
        with self.assertRaises(sources.YouTubeSignInError):
            await sources._extract(watch(AGE), flat=False)
        self.assertEqual(self.calls, [(AGE, False)])
        self.assertNotIn("cookiefile", sources._ydl_opts(flat=False))
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sources.private_cookie_copy(d))

    async def test_download_process_gets_cookies_only_for_known_videos(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sources.private_cookie_copy(d, page_url=watch(AGE)))
            await sources._extract(watch(AGE), flat=False)
            self.assertIsNotNone(sources.private_cookie_copy(d, page_url=watch(AGE)))
            self.assertIsNone(sources.private_cookie_copy(d, page_url=watch(OPEN)))

    def test_stream_headers_carry_the_session_cookies(self):
        info = {"url": "https://x/a", "http_headers": {"User-Agent": "u"}, "cookies": "a=b"}
        self.assertEqual(request_headers(info)["Cookie"], "a=b")


if __name__ == "__main__":
    unittest.main()
