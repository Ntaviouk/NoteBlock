"""The faster HTTP 403 path: early polls, a head start on the default clients, stale lookups."""

import asyncio
import logging
import time
import types
import unittest
from unittest import mock

from noteblock import cache, panel, player, sources, streaming
from noteblock.filters import NO_FILTERS
from noteblock.sources import Track

FAST = "https://r1.googlevideo.com/videoplayback?c=VISIONOS&id=1"
DEFAULT = "https://r1.googlevideo.com/videoplayback?c=TVHTML5&id=1"
LINK = "https://www.youtube.com/watch?v=abcdefghijk"


def resolved(url=FAST):
    track = Track(title="t", query=LINK)
    track.stream_url = url
    track.info = {"url": url, "protocol": "https"}
    track.resolved_at = time.monotonic()
    track.ttl = 600
    return track


class CircuitPatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        sources._INFLIGHT.clear()
        for patch in (
            mock.patch.object(sources, "_fast_refused_until", 0.0),
            mock.patch.object(sources, "_fast_strikes", 0),
            mock.patch.object(sources, "uses_fast_clients", return_value=True),
            mock.patch.object(player, "uses_fast_clients", return_value=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(sources._LOOKUPS.clear)


class ClientTest(CircuitPatch):
    def test_the_client_is_read_from_the_url(self):
        self.assertTrue(sources.is_fast_url(FAST))
        self.assertFalse(sources.is_fast_url(DEFAULT))
        self.assertFalse(sources.is_fast_url("https://x/a"))
        self.assertFalse(sources.is_fast_url(None))

    def test_only_fast_urls_are_dropped_while_refused(self):
        fast, default = resolved(), resolved(DEFAULT)
        self.assertFalse(fast.drop_refused_url())
        sources.note_fast_refused()
        self.assertTrue(fast.drop_refused_url())
        self.assertFalse(fast.fresh)
        self.assertFalse(default.drop_refused_url())
        self.assertTrue(default.fresh)

    async def test_the_head_start_is_taken_over_not_repeated(self):
        calls = []
        release = asyncio.Event()

        async def uncached(query, **kwargs):
            calls.append(kwargs["default_clients"])
            await release.wait()
            return {"url": DEFAULT, "id": "abcdefghijk", "title": "T", "protocol": "https"}

        track = resolved()
        with mock.patch.object(sources, "_extract_uncached", uncached):
            head = track.start_default_lookup()
            await asyncio.sleep(0)
            again = asyncio.create_task(track.use_default_clients())
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(head, again)
        self.assertEqual(calls, [True])
        self.assertEqual(track.stream_url, DEFAULT)


class StreamRefusedTest(CircuitPatch):
    async def test_a_refused_fast_url_starts_the_default_lookup_before_it_gives_up(self):
        track = resolved()
        order = []

        def start():
            order.append("head start")
            future = asyncio.get_running_loop().create_future()
            future.set_result(None)
            return future

        async def use_default():
            order.append("default clients")
            track.default_clients = True
            track.info = {"url": DEFAULT, "protocol": "https"}

        track.start_default_lookup = start
        track.use_default_clients = use_default
        good = types.SimpleNamespace(wait=0.0, http=None)

        def direct(track_, *, on_refused=None, **kwargs):
            if track_.info["url"] == DEFAULT:
                self.assertIsNone(on_refused)
                return good
            on_refused()
            on_refused()  # once is enough
            time.sleep(0.05)  # still retrying while the head start runs
            order.append("refused")
            raise streaming.StreamError("HTTP 403", 403)

        async def buffered(source):
            return True

        gp = player.GuildPlayer.__new__(player.GuildPlayer)
        gp.filters = NO_FILTERS
        vc = types.SimpleNamespace(channel=types.SimpleNamespace(bitrate=96000))
        with (
            mock.patch.object(player, "direct_source", direct),
            mock.patch.object(player.GuildPlayer, "_buffered", staticmethod(buffered)),
        ):
            self.assertIs(await gp._stream(track, vc, 0.0), good)
        self.assertEqual(order, ["head start", "refused", "default clients"])
        self.assertTrue(sources.fast_refused())


class Response:
    def __init__(self, status):
        self.status = status
        self.body = b"x" * 10 if status == 206 else b""
        self.length = 0

    def getheader(self, name):
        return "bytes 0-9/10" if name == "Content-Range" else None

    def read(self):
        return b""

    def read1(self, size):
        data, self.body = self.body, b""
        return data


class EarlyPollTest(unittest.TestCase):
    def run_stream(self, refusals, ahead):
        statuses = [403] * refusals + [206]
        seen = []
        stream = streaming.HttpStream(
            "https://x/a",
            not_before=time.time() + ahead,
            eager=True,
            on_refused=lambda: seen.append("refused"),
        )
        stream._connect = lambda: None
        stream._send = lambda conn, start, end: Response(statuses.pop(0))
        began = time.monotonic()
        stream.open(timeout=10)
        return stream, time.monotonic() - began, seen

    def test_it_does_not_wait_the_whole_time_the_site_names(self):
        stream, took, seen = self.run_stream(2, 30.0)
        self.assertLess(took, 3.0)
        self.assertAlmostEqual(stream.waited, sum(streaming.EARLY_POLLS[:2]))
        self.assertEqual(seen, ["refused"])
        self.assertIsNone(stream.error)


class CacheRefusedTest(CircuitPatch):
    def test_a_refused_download_opens_the_circuit(self):
        track = resolved()
        with (
            mock.patch.object(cache, "_download_direct", return_value=cache._REFUSED),
            mock.patch.object(cache, "_download_ytdlp") as ytdlp,
        ):
            self.assertIsNone(cache._download_blocking(track, ".", mock.Mock(is_set=bool), None))
        ytdlp.assert_not_called()
        self.assertTrue(sources.fast_refused())


class Message:
    def __init__(self, channel_id=5):
        self.channel = types.SimpleNamespace(id=channel_id)
        self.edits = []
        self.delay = 0.0

    async def edit(self, **kwargs):
        await asyncio.sleep(self.delay)
        self.edits.append(kwargs)


class AdaptivePanelTest(unittest.IsolatedAsyncioTestCase):
    def make(self):
        track = Track(title="Song", query="q", duration=100)
        owner = types.SimpleNamespace(
            current=track,
            upcoming=[],
            position=10.0,
            filters=types.SimpleNamespace(speed=1.0),
            filter_label=None,
            settings=types.SimpleNamespace(style="compact", labels="text"),
            guild=types.SimpleNamespace(id=1),
            is_paused=lambda: False,
        )
        shown = panel.Panel(owner, track, "A")
        shown.message = Message()
        self.addCleanup(panel._backoffs.clear)
        return shown, owner

    async def test_a_slow_edit_halves_the_cadence_for_a_while(self):
        shown, _ = self.make()
        self.assertEqual(shown._gap(), panel.MIN_EDIT_GAP)
        shown.message.delay = 0.05
        with mock.patch.object(panel, "SLOW_EDIT", 0.01):
            await shown.refresh()
        self.assertEqual(shown._gap(), panel.SLOW_GAP)
        shown._backoff().until = time.monotonic() - 1
        self.assertEqual(shown._gap(), panel.MIN_EDIT_GAP)

    async def test_a_logged_rate_limit_of_the_channel_counts_too(self):
        shown, _ = self.make()
        logging.getLogger("discord.http").warning(
            "We are being rate limited. %s %s responded with 429. Retrying in %.2f seconds.",
            "PATCH",
            "https://discord.com/api/v10/channels/5/messages/77",
            5.0,
        )
        self.assertEqual(shown._gap(), panel.SLOW_GAP)

    def test_the_slow_cadence_shows_every_second_second(self):
        first, delay = panel.next_tick(10.0, 1.0, 0.25, 0.0, panel.SLOW_GAP)
        self.assertEqual(first, 13)
        self.assertGreaterEqual(delay, panel.SLOW_GAP)

    async def test_a_redraw_does_not_wait_for_a_stuck_timed_edit(self):
        shown, owner = self.make()
        shown.message.delay = 30.0
        timed = asyncio.create_task(shown.refresh())
        await asyncio.sleep(0.01)
        shown.message.delay = 0.0
        owner.position = 50.0
        with mock.patch.object(panel, "PREEMPT_AFTER", 0.01):
            await asyncio.wait_for(shown.refresh(force=True), 2)
        await timed
        self.assertEqual(len(shown.message.edits), 1)
        self.assertEqual(shown._gap(), panel.SLOW_GAP)


if __name__ == "__main__":
    unittest.main()
