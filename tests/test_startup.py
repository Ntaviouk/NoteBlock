"""Tests for the track start-up path: lookup cache, direct stream fallback, voice + lookup."""

import asyncio
import types
import unittest
from unittest import mock

from noteblock import player, sources, voice
from noteblock.filters import NO_FILTERS
from noteblock.streaming import StreamError
from noteblock.ttlcache import TTLCache


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class TTLCacheTest(unittest.TestCase):
    def test_hit_expiry_and_lru(self):
        clock = Clock()
        cache = TTLCache(2, clock)
        cache.put("a", 1, 10)
        cache.put("b", 2, 10)
        self.assertEqual(cache.get("a"), 1)  # a is now the most recently used
        cache.put("c", 3, 10)  # evicts b
        self.assertIsNone(cache.get("b"))
        self.assertEqual((cache.get("a"), cache.get("c")), (1, 3))
        clock.now += 11
        self.assertIsNone(cache.get("a"))
        self.assertIsNone(cache.get("c"))
        self.assertEqual(len(cache), 0)

    def test_zero_ttl_is_not_stored(self):
        cache = TTLCache(2, Clock())
        cache.put("a", 1, 0)
        self.assertIsNone(cache.get("a"))


def video_info(video_id="abc", url=None):
    return {
        "id": video_id,
        "title": video_id,
        "url": url or f"https://rr1.googlevideo.com/videoplayback?expire={2**31 - 1}",
        "protocol": "https",
        "extractor_key": "Youtube",
    }


class LookupCacheTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        sources._SEARCH_MAP.clear()
        self.calls = []

        async def fake(query, **kwargs):
            self.calls.append(query)
            if query.startswith("ytsearch"):
                return {"entries": [video_info("vid1")]}
            return video_info(query[-4:])

        patcher = mock.patch.object(sources, "_extract_uncached", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_repeated_query_is_served_from_the_cache(self):
        await sources._extract("https://youtu.be/xxxx", flat=False)
        await sources._extract("https://youtu.be/xxxx", flat=True)  # same video, other flag
        self.assertEqual(len(self.calls), 1)

    async def test_entry_expires(self):
        await sources._extract("https://youtu.be/xxxx", flat=False)
        sources._LOOKUPS.clear()  # what an expired entry looks like
        await sources._extract("https://youtu.be/xxxx", flat=False)
        self.assertEqual(len(self.calls), 2)

    async def test_ttl_follows_the_stream_url_expiry(self):
        soon = video_info(url=f"https://x.googlevideo.com/v?expire={int(sources.time.time()) + 30}")
        self.assertEqual(sources._lookup_ttl(soon), 0)  # inside the safety margin: not reusable
        far = video_info()
        self.assertEqual(sources._lookup_ttl(far), sources.LOOKUP_CACHE_TTL)
        other = video_info(url="https://cdn.example.com/a.mp3")
        self.assertEqual(sources._lookup_ttl(other), sources.LOOKUP_CACHE_SHORT_TTL)

    async def test_playlists_are_not_cached(self):
        async def fake(query, **kwargs):
            self.calls.append(query)
            return {"entries": [{"title": "t", "url": "https://youtu.be/x"}], "_type": "playlist"}

        with mock.patch.object(sources, "_extract_uncached", fake):
            await sources._extract("https://youtube.com/playlist?list=1", flat=True)
            await sources._extract("https://youtube.com/playlist?list=1", flat=True)
        self.assertEqual(len(self.calls), 2)

    async def test_search_result_is_remembered_as_a_video_id(self):
        await sources._extract("ytsearch1:some song", flat=False)
        self.assertEqual(sources._SEARCH_MAP.get("ytsearch1:some song"), "vid1")
        sources._LOOKUPS.clear()  # the stream URL expired, the mapping (1 day) did not
        found = await sources._extract("ytsearch1:some song", flat=False)
        self.assertEqual(self.calls[-1], "https://www.youtube.com/watch?v=vid1")  # no search
        self.assertEqual(found["entries"][0]["id"], "vid1")

    async def test_forget_lookup(self):
        await sources._extract("https://youtu.be/xxxx", flat=False)
        sources.forget_lookup("https://youtu.be/xxxx")
        await sources._extract("https://youtu.be/xxxx", flat=False)
        self.assertEqual(len(self.calls), 2)


class FakeSource:
    def __init__(self, ok=True, error=None):
        self.ok, self.http = ok, types.SimpleNamespace(error=error)
        self.cleaned = False
        self.wait = 0.0

    def prebuffer(self):
        return self.ok

    def cleanup(self):
        self.cleaned = True


class FakeTrack:
    title = "Song"
    query = "ytsearch1:song"
    source_url = "https://www.youtube.com/watch?v=abc"
    acodec = "opus"
    plain = False
    default_clients = False

    def __init__(self):
        self.info = {"url": "https://x/a", "protocol": "https"}
        self.invalidated = self.resolved = self.plain_retries = 0

    def invalidate(self):
        self.invalidated += 1

    async def retry_plain(self):
        self.plain = True
        self.plain_retries += 1

    async def resolve(self):
        self.resolved += 1


class DirectFallbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fake = types.SimpleNamespace(
            filters=NO_FILTERS,
            _bitrate=lambda vc: 96,
            _buffered=player.GuildPlayer._buffered,
        )
        self.ytdlp = []

    def patches(self, direct):
        def yt(*args, **kwargs):
            source = FakeSource()
            self.ytdlp.append(source)
            return source

        return (
            mock.patch.object(player, "direct_source", direct),
            mock.patch.object(player, "YTDLPAudio", yt),
        )

    async def test_direct_success_starts_no_ytdlp(self):
        source = FakeSource()
        a, b = self.patches(lambda *args, **kwargs: source)
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, FakeTrack(), None, 0.0)
        self.assertIs(got, source)
        self.assertEqual(self.ytdlp, [])

    async def test_exception_falls_back_to_ytdlp(self):
        def boom(*args, **kwargs):
            raise OSError("network")

        a, b = self.patches(boom)
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, FakeTrack(), None, 0.0)
        self.assertIs(got, self.ytdlp[0])

    async def test_no_audio_falls_back_to_ytdlp(self):
        bad = FakeSource(ok=False)
        a, b = self.patches(lambda *args, **kwargs: bad)
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, FakeTrack(), None, 0.0)
        self.assertTrue(bad.cleaned)
        self.assertIs(got, self.ytdlp[0])

    async def test_refused_url_is_looked_up_again_before_ytdlp(self):
        sources_made = [FakeSource(False, StreamError("HTTP 403", 403)), FakeSource()]
        track = FakeTrack()
        a, b = self.patches(lambda *args, **kwargs: sources_made.pop(0))
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, track, None, 0.0)
        self.assertEqual((track.invalidated, track.plain_retries), (1, 1))  # default clients
        self.assertEqual(self.ytdlp, [])
        self.assertTrue(got.ok)

    async def test_refusal_raised_before_ffmpeg_is_handled_the_same_way(self):
        outcomes = [StreamError("HTTP 403", 403), FakeSource()]

        def direct(*args, **kwargs):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        track = FakeTrack()
        a, b = self.patches(direct)
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, track, None, 0.0)
        self.assertEqual(track.plain_retries, 1)
        self.assertEqual(self.ytdlp, [])
        self.assertTrue(got.ok)

    async def test_refused_twice_uses_ytdlp_with_its_own_extraction(self):
        def direct(*args, **kwargs):
            raise StreamError("HTTP 403", 403)

        seen = {}

        def yt(*args, **kwargs):
            seen.update(kwargs)
            return FakeSource()

        track = FakeTrack()
        with mock.patch.object(player, "direct_source", direct):
            with mock.patch.object(player, "YTDLPAudio", yt):
                got = await player.GuildPlayer._stream(self.fake, track, None, 0.0)
        self.assertTrue(got.ok)
        self.assertEqual(track.plain_retries, 1)  # only one default-client lookup
        self.assertIsNone(seen["info"])

    async def test_formats_that_need_ytdlp_skip_the_direct_path(self):
        track = FakeTrack()
        track.info = {"url": "u", "protocol": "http_dash_segments"}
        a, b = self.patches(lambda *args, **kwargs: self.fail("direct path used"))
        with a, b:
            got = await player.GuildPlayer._stream(self.fake, track, None, 0.0)
        self.assertIs(got, self.ytdlp[0])


class FakeVoiceClient:
    def __init__(self, guild):
        self.guild = guild

    async def disconnect(self, force=False):
        self.guild.events.append("disconnect")
        self.guild.voice_client = None


class JoinWhileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = types.SimpleNamespace(id=1, voice_client=None, events=[])
        self.bot = types.SimpleNamespace(players={})

    def patch_voice(self, delay, error=None):
        async def fake(bot, guild, channel):
            guild.events.append("voice start")
            await asyncio.sleep(delay)
            guild.voice_client = FakeVoiceClient(guild) if not error else None
            guild.events.append("voice end")
            return error

        return mock.patch.object(voice, "ensure_voice", fake)

    async def work(self, delay, fail=False):
        self.guild.events.append("lookup start")
        await asyncio.sleep(delay)
        self.guild.events.append("lookup end")
        if fail:
            raise sources.SourceError("nothing")
        return ["track"]

    async def test_both_run_at_the_same_time(self):
        with self.patch_voice(0.1):
            result, error = await voice.join_while(self.bot, self.guild, None, self.work(0.05))
        self.assertEqual((result, error), (["track"], None))
        self.assertEqual(
            self.guild.events, ["voice start", "lookup start", "lookup end", "voice end"]
        )

    async def test_voice_error_abandons_the_lookup(self):
        with self.patch_voice(0.01, error="no perms"):
            result, error = await voice.join_while(self.bot, self.guild, None, self.work(5))
        self.assertEqual((result, error), (None, "no perms"))
        self.assertNotIn("lookup end", self.guild.events)

    async def test_failed_lookup_raises_at_once_and_leaves_the_channel_after(self):
        with self.patch_voice(0.1):
            started = asyncio.get_running_loop().time()
            with self.assertRaises(sources.SourceError):
                await voice.join_while(self.bot, self.guild, None, self.work(0.01, fail=True))
            self.assertLess(asyncio.get_running_loop().time() - started, 0.08)  # not held up
            await asyncio.gather(*voice._leaving)
        self.assertEqual(self.guild.events[-1], "disconnect")
        self.assertIsNone(self.guild.voice_client)

    async def test_an_existing_connection_is_not_dropped(self):
        self.guild.voice_client = FakeVoiceClient(self.guild)
        with self.patch_voice(0.01):
            with self.assertRaises(sources.SourceError):
                await voice.join_while(self.bot, self.guild, None, self.work(0.01, fail=True))
            await asyncio.gather(*voice._leaving)
        self.assertNotIn("disconnect", self.guild.events)


if __name__ == "__main__":
    unittest.main()


class PrefetchPlanTest(unittest.IsolatedAsyncioTestCase):
    """Adding a track while another plays starts a background lookup (regression: a dict
    attribute once shadowed the ``_prefetch`` method and every /play during playback crashed)."""

    async def test_add_while_playing_starts_lookup(self):
        import types

        guild = types.SimpleNamespace(id=4242, voice_client=None)
        bot = types.SimpleNamespace(loop=asyncio.get_running_loop(), players={})
        with mock.patch.object(player.GuildPlayer, "_loop", new=lambda self: asyncio.sleep(0)):
            gp = player.GuildPlayer(bot, guild, channel=None)
        self.assertTrue(callable(gp._prefetch))
        gp.current = sources.Track(title="now", query="https://youtu.be/a")
        resolved = []

        async def fake_prefetch(track):
            resolved.append(track)

        gp.cache = mock.Mock(close=mock.AsyncMock())  # file caching is not what this test is about
        with mock.patch.object(gp, "_prefetch", new=fake_prefetch):
            nxt = sources.Track(title="next", query="https://youtu.be/b")
            gp.queue.put_nowait(nxt)
            gp._plan()  # must not raise
            await asyncio.sleep(0)
        self.assertIn(nxt, resolved)
        await gp._stop_background()
