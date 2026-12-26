"""A refused fast client is noticed and re-checked in the background, not on a listener's track."""

import unittest
from unittest import mock

from noteblock import sources, streaming

LINK = "https://www.youtube.com/watch?v=abcdefghijk"
FAST = "https://r1.googlevideo.com/videoplayback?c=VISIONOS&id=1"
INFO = {"url": FAST, "protocol": "https", "id": "i", "title": "T"}


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        sources._INFLIGHT.clear()
        self.served = False
        self.lookups: list[tuple[str, bool]] = []

        async def uncached(query, **kwargs):
            self.lookups.append((query, kwargs["default_clients"]))
            return dict(INFO)

        for patch in (
            mock.patch.object(sources, "_fast_refused_until", 0.0),
            mock.patch.object(sources, "_fast_strikes", 0),
            mock.patch.object(sources, "_fast_probe", None),
            mock.patch.object(sources, "uses_fast_clients", return_value=True),
            mock.patch.object(sources, "youtube_blocked", return_value=False),
            mock.patch.object(sources, "_extract_uncached", uncached),
            mock.patch.object(sources, "_url_served", lambda info: self.served),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(sources._LOOKUPS.clear)

    async def expire_and_look_up(self):
        sources._fast_refused_until = 1e-9  # the window is over
        sources._LOOKUPS.clear()
        self.lookups.clear()
        await sources._extract(LINK, flat=False)
        await sources._fast_probe

    async def test_the_lookup_after_the_window_does_not_try_the_fast_client(self):
        sources.note_fast_refused()
        await self.expire_and_look_up()
        self.assertIn((LINK, True), self.lookups)
        self.assertIn((sources.PREWARM_VIDEO, False), self.lookups)  # the check itself does
        self.assertTrue(sources.fast_refused())
        self.assertEqual(sources._fast_strikes, 2)  # twice as long now

    async def test_a_served_url_brings_the_fast_client_back(self):
        sources.note_fast_refused()
        self.served = True
        await self.expire_and_look_up()
        self.assertFalse(sources.fast_refused())
        self.lookups.clear()
        sources._LOOKUPS.clear()
        await sources._extract(LINK, flat=False)
        self.assertEqual(self.lookups, [(LINK, False)])

    async def test_the_window_doubles_up_to_an_hour(self):
        minutes = []
        with mock.patch.object(sources.time, "monotonic", return_value=50.0):
            for _ in range(5):
                sources._fast_refused_until = 1.0
                sources.note_fast_refused()
                minutes.append((sources._fast_refused_until - 50.0) / 60)
        self.assertEqual(minutes, [10, 20, 40, 60, 60])

    async def test_the_warm_up_notices_a_refused_client(self):
        with (
            mock.patch.object(sources.subprocess, "run"),
            mock.patch.object(sources.ytmusic, "find_video", mock.AsyncMock()),
            mock.patch.object(sources.ytmusic, "suggest", mock.AsyncMock()),
        ):
            await sources.prewarm(None)
        self.assertTrue(sources.fast_refused())


class UrlCheckTest(unittest.TestCase):
    def check(self, error):
        with (
            mock.patch.object(streaming.HttpStream, "open", side_effect=error),
            mock.patch.object(streaming.HttpStream, "close"),
        ):
            return sources._url_served(INFO)

    def test_only_a_refusal_counts(self):
        self.assertFalse(self.check(streaming.StreamError("HTTP 403", 403)))
        self.assertTrue(self.check(streaming.StreamError("reset")))
        self.assertTrue(self.check(TimeoutError()))
        self.assertTrue(self.check(None))


if __name__ == "__main__":
    unittest.main()
