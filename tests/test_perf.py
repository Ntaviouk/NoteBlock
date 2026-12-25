"""Tests for the start-up speed work: pooled YoutubeDL instances, warm FFmpeg, priorities,
write-behind panel store, non-blocking panel redraws, warm-up and the text-query lookup."""

import asyncio
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import yt_dlp

from noteblock import player, sources, ytmusic
from noteblock.filters import NO_FILTERS
from noteblock.panel import Panel
from noteblock.panel_store import PanelStore
from noteblock.sources import Track


class FakeYDL:
    made: list = []

    def __init__(self, opts):
        self.opts = opts
        self.closed = False
        FakeYDL.made.append(self)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class YdlPoolTest(unittest.TestCase):
    def setUp(self):
        FakeYDL.made = []
        sources._ydl_pool.clear()
        patcher = mock.patch.object(sources.yt_dlp, "YoutubeDL", FakeYDL)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(sources._ydl_pool.clear)

    def test_sequential_uses_share_one_instance(self):
        opts = {"format": "x", "logger": sources._SILENT}
        with sources._ydl(opts) as a:
            pass
        with sources._ydl(dict(opts)) as b:
            pass
        self.assertIs(a, b)
        self.assertEqual(len(FakeYDL.made), 1)

    def test_other_options_get_their_own_instance(self):
        with sources._ydl({"format": "x"}) as a:
            pass
        with sources._ydl({"format": "y"}) as b:
            pass
        self.assertIsNot(a, b)

    def test_concurrent_uses_never_share_an_instance(self):
        with sources._ydl({"f": 1}) as a, sources._ydl({"f": 1}) as b:
            self.assertIsNot(a, b)
        with sources._ydl({"f": 1}) as c, sources._ydl({"f": 1}) as d:
            self.assertEqual({id(c), id(d)}, {id(a), id(b)})  # both went back to the pool

    def test_surplus_instances_are_closed(self):
        with (
            sources._ydl({"f": 1}) as a,
            sources._ydl({"f": 1}) as b,
            sources._ydl({"f": 1}) as c,
        ):
            pass
        self.assertEqual(sum(y.closed for y in (a, b, c)), 1)

    def test_a_failed_lookup_keeps_the_instance(self):
        with self.assertRaises(yt_dlp.utils.DownloadError):
            with sources._ydl({"f": 1}) as a:
                raise yt_dlp.utils.DownloadError("nope")
        with sources._ydl({"f": 1}) as b:
            pass
        self.assertIs(a, b)
        self.assertFalse(a.closed)

    def test_an_unexpected_error_discards_the_instance(self):
        with self.assertRaises(RuntimeError):
            with sources._ydl({"f": 1}) as a:
                raise RuntimeError("broken")
        self.assertTrue(a.closed)
        with sources._ydl({"f": 1}) as b:
            pass
        self.assertIsNot(a, b)

    def test_old_instances_are_replaced(self):
        with sources._ydl({"f": 1}) as a:
            pass
        key = sources._pool_key({"f": 1})
        ydl, _born, uses = sources._ydl_pool[key][0]
        sources._ydl_pool[key][0] = (ydl, time.monotonic() - sources.YDL_MAX_AGE - 1, uses)
        with sources._ydl({"f": 1}) as b:
            pass
        self.assertIsNot(a, b)
        self.assertTrue(a.closed)

    def test_cookie_users_get_a_fresh_instance_each_time(self):
        opts = {"cookiefile": "c.txt"}
        with sources._ydl(opts) as a:
            pass
        with sources._ydl(opts) as b:
            pass
        self.assertIsNot(a, b)
        self.assertTrue(a.closed and b.closed)  # closing saves the rotated cookies

    def test_real_options_of_the_extraction_make_equal_keys(self):
        a = sources._ydl_opts(flat=False)
        b = sources._ydl_opts(flat=False)
        a["logger"] = b["logger"] = sources._SILENT
        self.assertEqual(sources._pool_key(a), sources._pool_key(b))
        self.assertNotEqual(sources._pool_key(a), sources._pool_key(sources._ydl_opts(flat=True)))


class PanelRedrawTest(unittest.IsolatedAsyncioTestCase):
    async def test_requests_merge_and_do_not_block(self):
        gate = asyncio.Event()
        edits = []

        class Message:
            async def edit(self, **kwargs):
                edits.append(kwargs)
                await gate.wait()

        track = Track(title="Song", query="q", duration=230)
        gp = types.SimpleNamespace(
            current=track,
            position=1.0,
            upcoming=[],
            filters=NO_FILTERS,
            filter_label=None,
            settings=types.SimpleNamespace(style="compact", labels="text"),
            guild=types.SimpleNamespace(id=1),
            is_paused=lambda: False,
        )
        panel = Panel(gp, track, "A")
        panel.message = Message()
        started = time.monotonic()
        panel.request_refresh()
        await asyncio.sleep(0.01)
        self.assertEqual(len(edits), 1)  # in flight
        for _ in range(4):
            panel.request_refresh()
        self.assertLess(time.monotonic() - started, 0.05)  # returned at once
        await asyncio.sleep(0.01)
        self.assertEqual(len(edits), 1)  # the other four wait behind it
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(len(edits), 2)  # ...and are merged into a single further edit
        panel.stop_updates()

    async def test_nothing_after_the_panel_stopped(self):
        track = Track(title="Song", query="q")
        gp = types.SimpleNamespace(
            current=track,
            position=0.0,
            upcoming=[],
            filters=NO_FILTERS,
            filter_label=None,
            settings=types.SimpleNamespace(style="compact", labels="text"),
            guild=types.SimpleNamespace(id=1),
            is_paused=lambda: False,
        )
        panel = Panel(gp, track, "A")
        panel.message = mock.Mock(edit=mock.AsyncMock())
        panel.stop_updates()
        panel.request_refresh()
        await asyncio.sleep(0.01)
        panel.message.edit.assert_not_called()


class PanelStoreWriteBehindTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "panels.json"

    async def settle(self):
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not self.store._writing:
                return

    async def test_set_does_not_wait_for_the_disk_and_writes_are_merged(self):
        self.store = PanelStore(self.path)
        written = []
        real = self.store._write
        gate = threading.Event()

        def slow(gen, text):
            gate.wait(2)
            written.append(gen)
            real(gen, text)

        self.store._write = slow
        started = time.monotonic()
        for i in range(6):
            self.store.set(1, "panel", 10, 100 + i, "track")
        self.assertLess(time.monotonic() - started, 0.1)
        gate.set()
        await self.settle()
        self.assertLessEqual(len(written), 2)  # the first one and one for all the others
        self.assertEqual(PanelStore(self.path).get(1, "panel"), (10, 105, "track"))

    async def test_sync_save_wins_over_an_older_pending_write(self):
        self.store = PanelStore(self.path)
        self.store.set(1, "panel", 10, 1, "track")
        await self.settle()
        old = self.store._stamp()
        self.store.set(1, "panel", 10, 2, "track")
        self.store.save()
        self.store._write(*old)  # a late writer holding an older state
        self.assertEqual(PanelStore(self.path).get(1, "panel"), (10, 2, "track"))

    def test_without_a_loop_it_writes_at_once(self):
        store = PanelStore(self.path)
        store.set(1, "panel", 10, 7, "track")
        self.assertEqual(PanelStore(self.path).get(1, "panel"), (10, 7, "track"))


class FakePopen:
    made: list = []

    def __init__(self, args, **kwargs):
        self.args, self.kwargs = args, kwargs
        FakePopen.made.append(self)
        self.killed = False

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class WarmFFmpegTest(unittest.TestCase):
    def setUp(self):
        FakePopen.made = []
        self.popen = mock.patch.object(player.subprocess, "Popen", FakePopen)
        self.stop = mock.patch.object(player, "stop_process", lambda proc: proc.kill())
        self.popen.start()
        self.stop.start()
        self.addCleanup(self.popen.stop)
        self.addCleanup(self.stop.stop)

    def test_command_is_what_discord_py_would_run(self):
        warm = player.WarmFFmpeg(copy=True, bitrate=96)
        cmd = warm.command
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(cmd[cmd.index("-i") + 1], "-")  # stdin
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-b:a") + 1], "96k")
        self.assertEqual(cmd[-1], "pipe:1")
        warm.discard()

    def test_filters_force_an_encode(self):
        warm = player.WarmFFmpeg(copy=True, bitrate=96, filters=NO_FILTERS.with_(bass=6))
        self.assertEqual(warm.command[warm.command.index("-c:a") + 1], "libopus")
        warm.discard()

    def test_take_hands_over_the_process_once(self):
        warm = player.WarmFFmpeg(copy=True, bitrate=96)
        process = warm.take(list(warm.command))
        self.assertIs(process, FakePopen.made[0])
        self.assertIsNone(warm.take(list(warm.command)))
        warm.discard()
        self.assertFalse(process.killed)

    def test_other_command_is_not_taken_and_discard_kills(self):
        warm = player.WarmFFmpeg(copy=True, bitrate=96)
        self.assertIsNone(warm.take([*warm.command, "-x"]))
        warm.discard()
        time.sleep(0.05)
        self.assertTrue(FakePopen.made[0].killed)

    def test_discard_before_the_spawn_finished_kills_it_too(self):
        release = threading.Event()
        real = FakePopen.__init__

        def slow(self, args, **kwargs):
            release.wait(2)
            real(self, args, **kwargs)

        with mock.patch.object(FakePopen, "__init__", slow):
            warm = player.WarmFFmpeg(copy=True, bitrate=96)
            warm.discard()
            release.set()
            warm._thread.join(2)
        self.assertTrue(FakePopen.made[0].killed)

    def test_http_audio_uses_the_warm_process_and_falls_back_otherwise(self):
        warm = player.WarmFFmpeg(copy=True, bitrate=96)
        audio = player.HttpAudio.__new__(player.HttpAudio)
        audio.cleanup = lambda: None  # (discarded without __init__)
        audio._warm = warm
        self.assertIs(audio._spawn_process(list(warm.command)), FakePopen.made[0])
        self.assertIsNone(audio._warm)

        warm2 = player.WarmFFmpeg(copy=True, bitrate=96)
        other = player.HttpAudio.__new__(player.HttpAudio)
        other.cleanup = lambda: None
        other._warm = warm2
        with mock.patch.object(
            player.discord.FFmpegOpusAudio, "_spawn_process", return_value="own"
        ):
            self.assertEqual(other._spawn_process(["ffmpeg", "-different"]), "own")
        warm2.discard()


class OpenPriorityTest(unittest.IsolatedAsyncioTestCase):
    async def make_player(self):
        guild = types.SimpleNamespace(id=4343, voice_client=None)
        bot = types.SimpleNamespace(loop=asyncio.get_running_loop(), players={})
        with mock.patch.object(player.GuildPlayer, "_loop", new=lambda self: asyncio.sleep(0)):
            gp = player.GuildPlayer(bot, guild, channel=None)
        self.addAsyncCleanup(gp._stop_background)
        return gp

    async def test_lookahead_waits_while_a_track_is_being_opened(self):
        gp = await self.make_player()
        release = asyncio.Event()

        async def slow_open(track, vc, start):
            await release.wait()
            return None

        resolved = []

        class T:
            async def resolve(self):
                resolved.append(1)

        with mock.patch.object(gp, "_open_now", slow_open):
            opening = asyncio.create_task(gp._open(object(), None))
            await asyncio.sleep(0)
            prefetch = asyncio.create_task(gp._prefetch(T()))
            await asyncio.sleep(0.05)
            self.assertEqual(resolved, [])  # held back
            release.set()
            await opening
            await prefetch
        self.assertEqual(resolved, [1])
        self.assertTrue(gp._idle.is_set())

    async def test_idle_is_restored_when_opening_fails(self):
        gp = await self.make_player()

        async def broken(track, vc, start):
            raise RuntimeError

        with mock.patch.object(gp, "_open_now", broken):
            with self.assertRaises(RuntimeError):
                await gp._open(object(), None)
        self.assertTrue(gp._idle.is_set())
        self.assertEqual(gp._opening, 0)

    async def test_two_tracks_ahead_are_kept_and_downloaded(self):
        gp = await self.make_player()
        gp.current = Track(title="now", query="https://youtu.be/a")
        tracks = [Track(title=f"t{i}", query=f"https://youtu.be/{i}") for i in range(4)]
        for t in tracks:
            gp.queue.put_nowait(t)
        gp.cache = mock.Mock(close=mock.AsyncMock(), path=mock.Mock(return_value=None))
        with mock.patch.object(gp, "_prefetch", new=mock.AsyncMock()):
            gp._plan()
        keep, want = gp.cache.sync.call_args.args
        self.assertEqual([t.title for t in keep], ["now", "t0", "t1"])
        self.assertEqual([t.title for t in want], ["t0", "now", "t1"])

    def test_warm_ffmpeg_only_for_streamed_youtube_tracks(self):
        fake = types.SimpleNamespace(
            filters=NO_FILTERS.with_(bass=8), _bitrate=lambda vc: 96, _take_spare=lambda: None
        )
        vc = object()
        with mock.patch.object(player, "WarmFFmpeg", mock.Mock()) as warm:
            yt = Track(title="a", query="https://www.youtube.com/watch?v=x")
            self.assertIsNotNone(player.GuildPlayer._warm_ffmpeg(fake, yt, vc, 0.0))
            sc = Track(title="b", query="https://soundcloud.com/a/b")
            self.assertIsNone(player.GuildPlayer._warm_ffmpeg(fake, sc, vc, 0.0))
            self.assertIsNone(player.GuildPlayer._warm_ffmpeg(fake, yt, vc, 12.0))  # a seek
        self.assertEqual(warm.call_count, 1)
        self.assertTrue(warm.call_args.kwargs["copy"])  # not looked up yet: assume Opus

    def test_no_warm_ffmpeg_for_what_is_played_natively(self):
        """WebM/Opus without filters never reaches FFmpeg, so starting one would be wasted."""
        fake = types.SimpleNamespace(filters=NO_FILTERS, _bitrate=lambda vc: 96)
        yt = Track(title="a", query="https://www.youtube.com/watch?v=x")
        with mock.patch.object(player, "WarmFFmpeg", mock.Mock()) as warm:
            self.assertIsNone(player.GuildPlayer._warm_ffmpeg(fake, yt, object(), 0.0))
            yt.warm = leftover = mock.Mock()  # one started by /play before the filters went off
            self.assertIsNone(player.GuildPlayer._warm_ffmpeg(fake, yt, object(), 0.0))
        leftover.discard.assert_called_once()
        warm.assert_not_called()


class WarmupTest(unittest.IsolatedAsyncioTestCase):
    async def test_warm_up_runs_every_step_and_swallows_failures(self):
        calls = []

        async def fake_extract(query, **kwargs):
            calls.append(("extract", kwargs.get("default_clients", False)))
            if kwargs.get("default_clients"):
                raise sources.SourceError("blocked")
            return {}

        spotify = types.SimpleNamespace(
            sp=types.SimpleNamespace(
                auth_manager=types.SimpleNamespace(
                    get_access_token=lambda as_dict=False: calls.append("token")
                )
            )
        )
        with (
            mock.patch.object(sources, "_extract", fake_extract),
            mock.patch.object(sources, "uses_fast_clients", return_value=True),
            mock.patch.object(sources.subprocess, "run", lambda *a, **k: calls.append("ffmpeg")),
            mock.patch.object(
                sources.ytmusic,
                "find_video",
                mock.AsyncMock(side_effect=lambda *a: calls.append("ytm")),
            ),
        ):
            await sources.prewarm(spotify)
        self.assertEqual(
            sorted(map(str, calls)),
            sorted(map(str, [("extract", False), ("extract", True), "ffmpeg", "ytm", "token"])),
        )

    async def test_nothing_is_fetched_from_youtube_while_it_is_on_hold(self):
        with (
            mock.patch.object(sources, "youtube_blocked", return_value=True),
            mock.patch.object(sources, "_extract", mock.AsyncMock()) as extract,
            mock.patch.object(sources.subprocess, "run"),
            mock.patch.object(sources.ytmusic, "find_video", mock.AsyncMock()),
        ):
            await sources.prewarm(None)
        extract.assert_not_called()


class TextQueryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        self.addCleanup(sources._LOOKUPS.clear)

    def spotify(self, track):
        return types.SimpleNamespace(search_track=mock.AsyncMock(return_value=track))

    def song(self):
        return sources.SpotifyResolver._make_track("Radiohead", "Creep", 238, None)

    async def test_spotify_and_youtube_music_are_asked_together(self):
        video = ytmusic.Match("v", "Creep", "Radiohead", 239, 0.99)
        order = []

        async def search_track(text):
            order.append("spotify start")
            await asyncio.sleep(0.05)
            order.append("spotify end")
            return self.song()

        async def find_text(text):
            order.append("ytmusic start")
            await asyncio.sleep(0.01)
            order.append("ytmusic end")
            return video

        spotify = types.SimpleNamespace(search_track=search_track)
        with mock.patch.object(sources.ytmusic, "find_text", find_text):
            tracks = await sources.resolve("radiohead creep", spotify, None)
        self.assertEqual(order[:2], ["spotify start", "ytmusic start"])
        self.assertIs(tracks[0]._match, video)  # no second search when the track plays

    async def test_a_match_that_disagrees_with_spotify_is_ignored(self):
        other = ytmusic.Match("v", "Creep", "TLC", 238, 0.99)
        with mock.patch.object(sources.ytmusic, "find_text", mock.AsyncMock(return_value=other)):
            tracks = await sources.resolve("creep", self.spotify(self.song()), None)
        self.assertIsNone(tracks[0]._match)
        self.assertFalse(tracks[0]._matched)

    async def test_without_a_spotify_track_the_text_search_uses_the_match(self):
        video = ytmusic.Match("vid", "Creep", "Radiohead", 239, 0.99)
        extracted = []

        async def fake_extract(query, **kwargs):
            extracted.append(query)
            return {"url": "https://x.googlevideo.com/v", "id": "vid", "title": "Creep"}

        with (
            mock.patch.object(sources.ytmusic, "find_text", mock.AsyncMock(return_value=video)),
            mock.patch.object(sources, "_extract", fake_extract),
        ):
            tracks = await sources.resolve("radiohead creep", self.spotify(None), None)
        self.assertEqual(extracted, [video.url])
        self.assertEqual(tracks[0].title, "Creep")

    async def test_youtube_music_is_not_asked_while_youtube_is_on_hold(self):
        find = mock.AsyncMock()
        with (
            mock.patch.object(sources.ytmusic, "find_text", find),
            mock.patch.object(sources, "youtube_blocked", return_value=True),
            mock.patch.object(sources, "_search_text", mock.AsyncMock(return_value=[])),
        ):
            await sources.resolve("anything", self.spotify(None), None)
        find.assert_not_called()


class AgreesTest(unittest.TestCase):
    def test_artist_title_and_duration(self):
        match = ytmusic.Match("v", "Creep", "Radiohead", 239, 0.9)
        self.assertTrue(ytmusic.agrees(match, "Radiohead", "Creep", 238))
        self.assertFalse(ytmusic.agrees(match, "TLC", "Creep", 238))  # another artist
        self.assertFalse(ytmusic.agrees(match, "Radiohead", "Creep", 300))  # another recording
        self.assertFalse(ytmusic.agrees(match, "Radiohead", "Karma Police", 238))
        self.assertTrue(ytmusic.agrees(match, "Radiohead", "Creep", None))


if __name__ == "__main__":
    unittest.main()


class EarlyWarmTest(unittest.TestCase):
    """/play starts FFmpeg before the lookup and the voice connection are done."""

    def setUp(self):
        FakePopen.made = []
        for patcher in (
            mock.patch.object(player.subprocess, "Popen", FakePopen),
            mock.patch.object(player, "stop_process", lambda proc: proc.kill()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cog(self, players=None):
        from noteblock.bot import Music

        bot = types.SimpleNamespace(players=players or {})
        return Music(bot), types.SimpleNamespace(guild_id=1)

    def test_plays_from_youtube(self):
        for text in ("a song name", "https://youtu.be/x", "https://open.spotify.com/track/abc"):
            self.assertTrue(sources.plays_from_youtube(text), text)
        for text in ("https://soundcloud.com/a/b", "https://example.com/x", "  "):
            self.assertFalse(sources.plays_from_youtube(text), text)

    def test_started_for_an_idle_server(self):
        bass = types.SimpleNamespace(
            busy=False, queue=asyncio.Queue(), filters=NO_FILTERS.with_(bass=8)
        )
        cog, interaction = self.cog({1: bass})
        channel = types.SimpleNamespace(bitrate=64000)
        warm = cog._warm_ffmpeg(interaction, channel, "radiohead creep")
        self.assertIsNotNone(warm)
        self.assertEqual(warm.command[warm.command.index("-b:a") + 1], "64k")
        warm.discard()

    def test_not_started_without_filters(self):
        cog, interaction = self.cog()
        channel = types.SimpleNamespace(bitrate=64000)
        self.assertIsNone(cog._warm_ffmpeg(interaction, channel, "radiohead creep"))
        self.assertEqual(FakePopen.made, [])

    def test_not_started_when_the_track_has_to_wait_or_is_not_from_youtube(self):
        channel = types.SimpleNamespace(bitrate=64000)
        busy = types.SimpleNamespace(busy=True, queue=asyncio.Queue(), filters=NO_FILTERS)
        cog, interaction = self.cog({1: busy})
        self.assertIsNone(cog._warm_ffmpeg(interaction, channel, "radiohead creep"))
        cog, interaction = self.cog()
        self.assertIsNone(cog._warm_ffmpeg(interaction, channel, "https://soundcloud.com/a/b"))
        self.assertEqual(FakePopen.made, [])

    def test_the_player_takes_over_the_warm_process_of_a_track(self):
        fake = types.SimpleNamespace(
            filters=NO_FILTERS.with_(bass=8), _bitrate=lambda vc: 96, _take_spare=lambda: None
        )
        track = Track(title="a", query="https://soundcloud.com/a/b")
        warm = player.WarmFFmpeg(copy=True, bitrate=96)
        track.warm = warm
        self.assertIs(player.GuildPlayer._warm_ffmpeg(fake, track, object(), 0.0), warm)
        self.assertIsNone(track.warm)
        track.warm = other = player.WarmFFmpeg(copy=True, bitrate=96)
        self.assertIsNone(player.GuildPlayer._warm_ffmpeg(fake, track, object(), 5.0))  # a seek
        time.sleep(0.05)
        self.assertTrue(FakePopen.made[1].killed)
        self.assertIsNone(track.warm)
        self.assertIsNotNone(other)
        warm.discard()

    def test_an_unused_process_stops_by_itself(self):
        with mock.patch.object(player.WarmFFmpeg, "TTL", 0.05):
            player.WarmFFmpeg(copy=True, bitrate=96)
            time.sleep(0.3)
        self.assertTrue(FakePopen.made[0].killed)

    def test_a_taken_process_is_left_alone_by_the_timer(self):
        with mock.patch.object(player.WarmFFmpeg, "TTL", 0.05):
            warm = player.WarmFFmpeg(copy=True, bitrate=96)
            process = warm.take(list(warm.command))
            time.sleep(0.3)
        self.assertFalse(process.killed)

    def test_channel_bitrate_is_bounded(self):
        self.assertEqual(player.channel_bitrate(types.SimpleNamespace(bitrate=8000)), 64)
        self.assertEqual(player.channel_bitrate(types.SimpleNamespace(bitrate=384000)), 256)
        self.assertEqual(player.channel_bitrate(types.SimpleNamespace(bitrate=96000)), 96)


class ButtonOrderTest(unittest.IsolatedAsyncioTestCase):
    """The skip and pause buttons act first and acknowledge the click afterwards."""

    def setUp(self):
        self.events = []
        events = self.events

        class Response:
            done = False

            def is_done(self):
                return self.done

            async def defer(self):
                self.done = True
                events.append("defer")

        self.interaction = types.SimpleNamespace(response=Response())

        class FakePlayer:
            def skip(self):
                events.append("skip")

            def is_paused(self):
                return False

            async def pause(self):
                events.append("pause")

        self.player = FakePlayer()

    async def guard(self, interaction, *, radio=False, defer=True):
        self.events.append(f"guard defer={defer}")
        return self.player

    async def test_skip(self):
        from noteblock import panel as panel_mod

        with mock.patch.object(panel_mod, "_guard", self.guard):
            await panel_mod.PlayerControls.skip(None, self.interaction, None)
        self.assertEqual(self.events, ["guard defer=False", "skip", "defer"])

    async def test_pause(self):
        from noteblock import panel as panel_mod

        with mock.patch.object(panel_mod, "_guard", self.guard):
            await panel_mod.PlayerControls.pause(None, self.interaction, None)
        self.assertEqual(self.events, ["guard defer=False", "pause", "defer"])

    async def test_the_click_is_acknowledged_even_if_the_action_fails(self):
        from noteblock import panel as panel_mod

        def boom():
            raise RuntimeError

        self.player.skip = boom
        with mock.patch.object(panel_mod, "_guard", self.guard):
            with self.assertRaises(RuntimeError):
                await panel_mod.PlayerControls.skip(None, self.interaction, None)
        self.assertEqual(self.events[-1], "defer")


class DirectSourceWarmTest(unittest.TestCase):
    """With FFmpeg already running the stream request and its start-up overlap."""

    def run_direct(self, warm):
        info = {"url": "https://x.googlevideo.com/v", "protocol": "https", "ext": "webm"}
        track = Track(title="a", query="q")
        track.info, track.acodec = info, "opus"
        stream = mock.Mock()
        with (
            mock.patch.object(player, "HttpStream", return_value=stream),
            mock.patch.object(player, "HttpAudio", return_value="source") as audio,
        ):
            result = player.direct_source(
                track, bitrate=96, start=0.0, filters=NO_FILTERS, warm=warm, native=False
            )
        return result, stream, audio

    def test_without_a_warm_process_the_url_is_tried_first(self):
        _result, stream, _audio = self.run_direct(None)
        stream.open.assert_called_once()

    def test_with_a_warm_process_it_is_not_waited_for(self):
        warm = object()
        result, stream, audio = self.run_direct(warm)
        self.assertEqual(result, "source")
        stream.open.assert_not_called()
        self.assertIs(audio.call_args.kwargs["warm"], warm)

    def test_the_pipe_writer_ignores_the_cleanup_race(self):
        audio = player.HttpAudio.__new__(player.HttpAudio)
        audio.cleanup = lambda: None
        with mock.patch.object(
            player.discord.FFmpegOpusAudio, "_pipe_writer", side_effect=AttributeError("close")
        ):
            audio._pipe_writer(object())  # must not raise
