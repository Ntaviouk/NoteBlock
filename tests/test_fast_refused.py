"""After the fast YouTube client's URLs were refused, the default clients are used for a while."""

import types
import unittest
from unittest import mock

from noteblock import player, sources
from noteblock.filters import NO_FILTERS
from noteblock.sources import Track


class CircuitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        sources._INFLIGHT.clear()
        patch = mock.patch.object(sources, "_fast_refused_until", 0.0)
        patch.start()
        self.addCleanup(patch.stop)
        strikes = mock.patch.object(sources, "_fast_strikes", 0)
        strikes.start()
        self.addCleanup(strikes.stop)
        self.addCleanup(sources._LOOKUPS.clear)
        fast = mock.patch.object(sources, "uses_fast_clients", return_value=True)
        fast.start()
        self.addCleanup(fast.stop)

    def test_it_opens_for_a_while_and_closes_again(self):
        self.assertFalse(sources.fast_refused())
        with mock.patch.object(sources.time, "monotonic", return_value=1000.0):
            sources.note_fast_refused()
            self.assertTrue(sources.fast_refused())
        with mock.patch.object(sources.time, "monotonic", return_value=1000.0 + 599):
            self.assertTrue(sources.fast_refused())
        with mock.patch.object(sources.time, "monotonic", return_value=1000.0 + 601):
            self.assertFalse(sources.fast_refused())

    def test_it_is_not_used_with_cookies_or_a_token_provider(self):
        with mock.patch.object(sources, "uses_fast_clients", return_value=False):
            sources.note_fast_refused()
        self.assertFalse(sources.fast_refused())

    async def test_youtube_lookups_use_the_default_clients_meanwhile(self):
        seen = []

        async def uncached(query, **kwargs):
            seen.append((query, kwargs["default_clients"]))
            return {"url": "https://x.googlevideo.com/v", "id": "i", "title": "T"}

        link = "https://www.youtube.com/watch?v=abcdefghijk"
        with mock.patch.object(sources, "_extract_uncached", uncached):
            await sources._extract(link, flat=True)
            sources.note_fast_refused()
            sources._LOOKUPS.clear()
            await sources._extract(link, flat=True)
            await sources._extract("https://soundcloud.com/a/b", flat=True)
        self.assertEqual(
            seen,
            [(link, False), (link, True), ("https://soundcloud.com/a/b", False)],
        )

    async def test_a_refused_url_opens_it_but_a_missing_video_does_not(self):
        for status, opens in ((403, True), (401, True), (404, False), (410, False)):
            sources._fast_refused_until = 0.0
            track = Track(title="t", query="https://www.youtube.com/watch?v=abcdefghijk")
            track.info = {"url": "https://x/a", "protocol": "https"}
            refused = types.SimpleNamespace(
                http=types.SimpleNamespace(error=types.SimpleNamespace(status=status)),
                unsupported=False,
                wait=0.0,
                prebuffer=lambda: False,
                cleanup=lambda: None,
            )
            gp = player.GuildPlayer.__new__(player.GuildPlayer)
            gp.filters = NO_FILTERS
            vc = types.SimpleNamespace(channel=types.SimpleNamespace(bitrate=96000))
            track.retry_plain = mock.AsyncMock(side_effect=RuntimeError("stop here"))
            with (
                mock.patch.object(player, "direct_source", return_value=refused),
                mock.patch.object(player, "YTDLPAudio", mock.Mock(last_error="")),
                mock.patch.object(
                    player.GuildPlayer, "_buffered", mock.AsyncMock(return_value=False)
                ),
            ):
                await gp._stream(track, vc, 0.0)
            self.assertEqual(sources.fast_refused(), opens, status)


if __name__ == "__main__":
    unittest.main()
