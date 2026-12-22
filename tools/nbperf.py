"""Profiling harness for the track start-up paths (run on the production host).

Plays through the real ``GuildPlayer`` with a fake voice client that consumes Opus packets in real
time (20 ms apart, like discord.py's player thread), real network and real FFmpeg, and prints
per-stage timings. Nothing is sent to Discord. Example::

    python tools/nbperf.py yt_url yt_query spotify_track --warmup

Scenarios: yt_url, yt_query, spotify_track, spotify_query, spotify_playlist, skip, skip_cold,
natural (a track ends by itself), seek, soak (40 s of playback: underruns, RAM), previous_back,
previous, filter, radio, search_quality, typed (the /play autocomplete answers, then Enter 1.5 s
later), repeat (a track played before: the persistent store), filter_next (a skip with filters
on to a track that is not on disk yet), ac_lag (autocomplete traffic during playback: stalls,
loop lag). Set NOTEBLOCK_CACHE_DIR to keep the store away from the real one.
``--warmup`` plays a throwaway track first (a long-running service has warm yt-dlp / JS state).
Environment: ``NBPERF_ENV`` = a .env file with the Spotify
credentials, ``NBPERF_CONNECT`` = simulated voice connect seconds (default 1.0).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
import time
import types

import aiohttp
import discord

YT_URL = "https://www.youtube.com/watch?v=9bZkp7q19f0"
YT_URL2 = "https://www.youtube.com/watch?v=kJQP7kiw5Fk"
YT_URL3 = "https://www.youtube.com/watch?v=JGwWNGJdvx8"
YT_QUERY = "Imagine Dragons Believer"
SPOTIFY_TRACK = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
SPOTIFY_QUERY = "Radiohead Creep"
SPOTIFY_PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
SPOTIFY_ALBUM = "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"
WARMUP = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
MULTI_URLS = [
    f"https://www.youtube.com/watch?v={v}"
    for v in (
        "9bZkp7q19f0",
        "kJQP7kiw5Fk",
        "JGwWNGJdvx8",
        "fJ9rUzIMcZQ",
        "hT_nvWreIhg",
        "OPf0YbXqDm0",
    )
]
MULTI_TEXT = [
    "Radiohead Creep",
    "Imagine Dragons Believer",
    "The Weeknd Blinding Lights",
    "Doja Cat Say So",
    "Maneskin Beggin",
    "BTS Dynamite",
]


class FakeVoiceClient(discord.VoiceClient):
    """Consumes packets from its source on a 20 ms clock, like discord.py's AudioPlayer."""

    def __init__(self, guild, loop) -> None:  # no super().__init__: no gateway
        self._g = guild
        self._loop = loop
        self._channel = types.SimpleNamespace(
            id=1, bitrate=96000, members=[], mention="#vc", permissions_for=lambda m: None
        )
        self._src = None
        self._after = None
        self._thread = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self.switched = threading.Event()  # a source other than the armed one delivered a packet
        self.switch_at = 0.0
        self._armed_src = None
        self.packets = 0
        self.stalls: list[float] = []  # seconds a read() took when it was more than 20 ms
        self.ended_at = 0.0  # when the source ran out of packets (natural end of a track)

    @property
    def guild(self):
        return self._g

    @property
    def channel(self):
        return self._channel

    def is_connected(self) -> bool:
        return True

    def is_playing(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and self._resume.is_set()

    def is_paused(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._resume.is_set()

    @property
    def source(self):
        return self._src

    @source.setter
    def source(self, value) -> None:
        self._src = value

    def arm(self) -> None:
        """Start timing: the next packet of a source other than the current one stops it."""
        self.switched.clear()
        self.switch_at = 0.0
        self._armed_src = self._src

    def play(self, source, *, after=None, **kwargs) -> None:
        self._src, self._after = source, after
        self._stop.clear()
        self._resume.set()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        error = None
        start = time.perf_counter()
        n = 0
        try:
            while not self._stop.is_set():
                if not self._resume.is_set():
                    self._resume.wait(0.1)
                    start, n = time.perf_counter(), 0
                    continue
                began = time.perf_counter()
                data = self._src.read()
                took = time.perf_counter() - began
                if not data:
                    self.ended_at = time.perf_counter()
                    break
                self.packets += 1
                if took > 0.02 and n > 0:
                    self.stalls.append(round(took, 3))
                if not self.switched.is_set() and self._src is not self._armed_src:
                    self.switch_at = time.perf_counter()
                    self.switched.set()
                n += 1
                delay = start + n * 0.02 - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
        except Exception as e:  # noqa: BLE001
            error = e
        finally:
            if self._after:  # like discord.py's AudioPlayer: the callback first, then clean-up
                self._after(error)
            try:
                self._src.cleanup()
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        self._stop.set()
        self._resume.set()

    def pause(self) -> None:
        self._resume.clear()

    def resume(self) -> None:
        self._resume.set()

    async def disconnect(self, *, force: bool = False) -> None:
        self.stop()
        self._g.voice_client = None


class FakeMessage:
    def __init__(self, channel) -> None:
        self.id = next(channel.ids)
        self.channel = channel
        self.content = ""
        self.edits = 0

    async def edit(self, **kwargs):
        self.edits += 1
        await asyncio.sleep(0.05)  # an HTTP round trip
        return self

    async def delete(self) -> None:
        pass


class FakeChannel:
    def __init__(self) -> None:
        self.id = 5
        self.ids = iter(range(1000, 10**6))

    async def send(self, content=None, **kwargs):
        await asyncio.sleep(0.05)
        return FakeMessage(self)

    def get_partial_message(self, message_id):
        m = FakeMessage(self)
        m.id = message_id
        return m


def tree_rss_mb() -> dict[str, float]:
    """Resident memory (MB) of this process and of the processes it started (FFmpeg)."""
    me = os.getpid()
    rss: dict[int, int] = {}
    parent: dict[int, int] = {}
    names: dict[int, str] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/status") as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
            pid = int(entry)
            rss[pid] = int(fields.get("VmRSS", "0 kB").split()[0])
            parent[pid] = int(fields["PPid"].strip())
            names[pid] = fields["Name"].strip()
        except (OSError, KeyError, ValueError):
            continue
    kids = [p for p, pp in parent.items() if pp == me]
    ffmpeg = [p for p in kids if names[p].startswith("ffmpeg")]
    return {
        "python_mb": round(rss.get(me, 0) / 1024, 1),
        "ffmpeg_procs": len(ffmpeg),
        "ffmpeg_mb": round(sum(rss[p] for p in ffmpeg) / 1024, 1),
    }


class LagMonitor:
    """Measures how late the event loop wakes up (blocking calls show up as lag)."""

    def __init__(self) -> None:
        self.max = 0.0
        self.over = []  # (when, lag) of lags over 50 ms
        self._task = None

    async def _run(self) -> None:
        t0 = time.perf_counter()
        while True:
            before = time.perf_counter()
            await asyncio.sleep(0.01)
            lag = time.perf_counter() - before - 0.01
            self.max = max(self.max, lag)
            if lag > 0.05:
                self.over.append((round(before - t0, 2), round(lag, 3)))

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    def reset(self) -> None:
        self.max = 0.0
        self.over = []

    def summary(self) -> str:
        return f"loop lag max {self.max * 1000:.0f} ms, >50ms: {self.over[:8]}"


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Rig:
    def __init__(self) -> None:
        from noteblock import sources
        from noteblock.bot import Music
        from noteblock.radio import RadioBrowser
        from noteblock.settings import DEFAULTS

        self.loop = asyncio.get_running_loop()
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.guild = types.SimpleNamespace(id=999001, voice_client=None, me=None)
        self.bot = types.SimpleNamespace(
            loop=self.loop,
            players={},
            settings=types.SimpleNamespace(get=lambda gid: DEFAULTS),
            panel_store=None,
            http_session=self.session,
            voice_failures=[],
            radio_browser=RadioBrowser(self.session),
            spotify=sources.SpotifyResolver(
                os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
            ),
        )
        self.cog = types.SimpleNamespace(bot=self.bot)
        self.music = Music
        self.lookup = lambda q: Music._lookup(self.cog, q)
        self.vc = FakeVoiceClient(self.guild, self.loop)
        self.guild.voice_client = self.vc
        self.channel = FakeChannel()
        self.player = None
        self.logs = LogCapture()
        logging.getLogger("noteblock").addHandler(self.logs)
        logging.getLogger("noteblock").setLevel(logging.INFO)
        self.lag = LagMonitor()
        self.lag.start()
        self.connect = float(os.getenv("NBPERF_CONNECT", "1.0"))

    def make_player(self):
        from noteblock.player import GuildPlayer

        self.player = GuildPlayer(self.bot, self.guild, self.channel)
        self.bot.players[self.guild.id] = self.player
        return self.player

    async def wait_first(self, timeout: float = 90.0) -> float:
        """Seconds (perf_counter) at which the fake voice client got its next first packet."""
        ok = await asyncio.to_thread(self.vc.switched.wait, timeout)
        if not ok:
            raise TimeoutError("no audio")
        return self.vc.switch_at

    async def play(self, query: str):
        """The /play flow of bot.py: voice connect (simulated) and lookup run together."""
        player = self.player or self.make_player()
        self.vc.arm()
        t0 = time.perf_counter()
        was_idle = player.current is None

        async def connect():
            await asyncio.sleep(self.connect)

        # what bot.py's /play does at this point (absent in older versions of the code)
        warm = None
        if hasattr(self.music, "_warm_ffmpeg") and was_idle:
            interaction = types.SimpleNamespace(guild_id=self.guild.id)
            warm = self.music._warm_ffmpeg(self.cog, interaction, self.vc.channel, query)
        tracks, _ = await asyncio.gather(self.lookup(query), connect())
        if warm is not None:
            tracks[0].warm = warm
        t_lookup = time.perf_counter() - t0
        for t in tracks:
            player.add(t)
        first = await self.wait_first() if was_idle else None
        return tracks, t_lookup, (first - t0 if first else None)

    async def close(self) -> None:
        if self.player is not None:
            await self.player.destroy()
        await self.session.close()


def stage_lines(rig: Rig, start: int) -> list[str]:
    return [ln for ln in rig.logs.lines[start:] if ln.startswith(("start ", "seek "))]


async def run_scenario(rig: Rig, name: str) -> dict:
    from noteblock import sources

    out: dict = {"scenario": name}
    mark = len(rig.logs.lines)
    rig.lag.reset()
    if name in ("yt_url", "yt_query", "spotify_track", "spotify_query"):
        q = {
            "yt_url": YT_URL,
            "yt_query": YT_QUERY,
            "spotify_track": SPOTIFY_TRACK,
            "spotify_query": SPOTIFY_QUERY,
        }[name]
        tracks, t_lookup, t_first = await rig.play(q)
        out.update(resolve_s=round(t_lookup, 2), first_audio_s=round(t_first, 2))
    elif name in ("multi_url", "multi_text"):
        # several different videos / songs, to see past a single video's luck with the 403s
        queries = MULTI_URLS if name == "multi_url" else MULTI_TEXT
        times, lines = [], []
        for q in queries:
            began = len(rig.logs.lines)
            tracks, _t, first = await rig.play(q)
            times.append(round(first, 2))
            lines += stage_lines(rig, began)
            await rig.player.destroy()
            rig.player = None
            rig.guild.voice_client = rig.vc = FakeVoiceClient(rig.guild, rig.loop)
            sources._LOOKUPS.clear()
            await asyncio.sleep(0.5)
        ordered = sorted(times)
        out.update(
            first_audio_s=times,
            median_s=ordered[len(ordered) // 2],
            mean_s=round(sum(times) / len(times), 2),
            refused=sum("direct failed" in ln for ln in lines),
        )
    elif name == "spotify_playlist":
        rig.vc.arm()
        t0 = time.perf_counter()
        player = rig.make_player()
        tracks, _ = await asyncio.gather(rig.lookup(SPOTIFY_PLAYLIST), asyncio.sleep(rig.connect))
        tracks = type(tracks)(list(tracks)[:20])
        t_list = time.perf_counter() - t0
        for t in tracks:
            player.add(t)
        first = await rig.wait_first()
        out.update(playlist_s=round(t_list, 2), first_audio_s=round(first - t0, 2))
        await asyncio.sleep(30 - (time.perf_counter() - first))
        cached = sum(1 for t in list(player.upcoming) if player.cache.path(t))
        fresh = sum(1 for t in player.upcoming[:6] if t.fresh)
        total = min(6, len(player.upcoming))
        out.update(after_30s=f"{cached} next cached, {fresh}/{total} of the next 6 resolved")
    elif name in ("skip", "skip_cold"):
        # two queued tracks; "skip" waits for the next one to be cached/armed first
        tracks, _, t_first = await rig.play(YT_URL)
        player = rig.player
        await rig.play(YT_URL2)
        if name == "skip":
            await asyncio.sleep(12)
        else:
            await asyncio.sleep(0.5)
        out["next_cached"] = bool(player.upcoming and player.cache.path(player.upcoming[0]))
        rig.vc.arm()
        t0 = time.perf_counter()
        player.skip()
        first = await rig.wait_first()
        out.update(skip_to_audio_s=round(first - t0, 2))
    elif name == "natural":  # the next track is cached; the current one ends by itself
        player = rig.make_player()
        await rig.play(YT_URL)
        await rig.play(YT_URL2)
        await asyncio.sleep(14)  # the next track gets cached and armed
        track = player.current
        out["next_cached"] = bool(player.upcoming and player.cache.path(player.upcoming[0]))
        out["armed"] = player._armed is not None
        rig.vc.arm()
        await player.restart_current(max((track.duration or 60) - 4, 0))  # near the end
        rig.vc.arm()
        rig.vc.ended_at = 0.0
        first = await rig.wait_first()
        out.update(natural_gap_s=round(first - rig.vc.ended_at, 3) if rig.vc.ended_at else None)
    elif name == "soak":  # 40 s of a streamed track plus a queued one: underruns, loop lag, RAM
        await rig.play(YT_URL)
        await rig.play(YT_URL2)
        await asyncio.sleep(40)
        out["position_s"] = round(rig.player.position, 1)
        out["packets"] = rig.vc.packets
    elif name == "seek":  # a seek inside a cached track
        player = rig.make_player()
        await rig.play(YT_URL)
        await asyncio.sleep(10)  # the file is cached by now
        out["cached"] = bool(player.cache.path(player.current))
        rig.vc.arm()
        t0 = time.perf_counter()
        ok = await player.restart_current(90)
        first = await rig.wait_first()
        out.update(seek_ok=ok, seek_to_audio_s=round(first - t0, 3))
    elif name == "previous":  # restart of the current track (played > 5 s)
        player = rig.make_player()
        await rig.play(YT_URL)
        await asyncio.sleep(8)
        rig.vc.arm()
        t0 = time.perf_counter()
        res = await player.previous()
        first = await rig.wait_first()
        out.update(previous_status=res.status, previous_to_audio_s=round(first - t0, 2))
    elif name == "previous_back":
        player = rig.make_player()
        await rig.play(YT_URL)
        await rig.play(YT_URL2)
        await asyncio.sleep(10)  # the next track is cached
        rig.vc.arm()
        player.skip()
        await rig.wait_first()
        await asyncio.sleep(1.5)  # < 5 s into the track: "previous" goes back
        rig.vc.arm()
        t0 = time.perf_counter()
        res = await player.previous()
        first = await rig.wait_first()
        out.update(previous_status=res.status, previous_to_audio_s=round(first - t0, 2))
    elif name == "filter":
        await rig.play(YT_URL)
        await asyncio.sleep(10)
        from noteblock.filters import NO_FILTERS

        rig.vc.arm()
        t0 = time.perf_counter()
        await rig.player.set_filters(NO_FILTERS.with_(bass=8))
        # wait for the restart: debounce + new source
        src = rig.player._source
        while rig.player._source is src and time.perf_counter() - t0 < 30:
            await asyncio.sleep(0.02)
        out.update(filter_apply_s=round(time.perf_counter() - t0, 2))
        out["filter_swap_was_file"] = bool(rig.player.cache.path(rig.player.current))
    elif name == "typed":
        from noteblock.autocomplete import PlayAutocomplete

        ac = rig.bot.autocomplete = PlayAutocomplete(rig.bot)
        t0 = time.perf_counter()
        words = YT_QUERY.split()
        for i in range(3, len(YT_QUERY) + 1, 4):  # keystrokes, 150 ms apart
            asyncio.ensure_future(ac.choices(42, YT_QUERY[:i]))
            await asyncio.sleep(0.15)
        choices = await ac.choices(42, YT_QUERY)
        t_choices = time.perf_counter() - t0
        await asyncio.sleep(1.5)  # the user looks at the list and presses Enter
        first_choice = choices[0]
        tracks, t_lookup, t_first = await rig.play(first_choice.value)
        out.update(
            choices=len(choices),
            top=first_choice.name,
            autocomplete_s=round(t_choices, 2),
            enter_resolve_s=round(t_lookup, 2),
            enter_to_audio_s=round(t_first, 2),
            words=len(words),
        )
        ac.stop()
    elif name == "repeat":  # a track played before (and cached in the persistent store)
        player = rig.make_player()
        await rig.play(YT_URL)
        await asyncio.sleep(14)  # downloaded into the store by now
        await player.destroy()
        rig.player = None
        rig.guild.voice_client = rig.vc = FakeVoiceClient(rig.guild, rig.loop)
        sources._LOOKUPS.clear()
        mark = len(rig.logs.lines)
        tracks, t_lookup, t_first = await rig.play(YT_URL)
        out.update(resolve_s=round(t_lookup, 2), first_audio_s=round(t_first, 2))
    elif name == "filter_next":  # filters on: skip to a queued track that still has to be streamed
        from noteblock.filters import NO_FILTERS

        player = rig.make_player()
        await player.set_filters(NO_FILTERS.with_(bass=8))
        await rig.play(YT_URL)
        await rig.play(YT_URL2)
        # too early for the next track to be on disk (NBPERF_NEXT_DELAY seconds)
        await asyncio.sleep(float(os.getenv("NBPERF_NEXT_DELAY", "1.2")))
        out["next_cached"] = bool(player.upcoming and player.cache.path(player.upcoming[0]))
        out["spare"] = getattr(player, "_spare", None) is not None
        out["before_skip"] = tree_rss_mb()
        rig.vc.arm()
        t0 = time.perf_counter()
        player.skip()
        first = await rig.wait_first()
        out.update(skip_to_audio_s=round(first - t0, 2))
    elif name == "ac_lag":  # autocomplete traffic and speculation while a track plays
        from noteblock.autocomplete import PlayAutocomplete

        ac = rig.bot.autocomplete = PlayAutocomplete(rig.bot)
        await rig.play(YT_URL)
        await asyncio.sleep(6)
        rig.lag.reset()
        rig.vc.stalls.clear()
        texts = MULTI_TEXT + [YT_QUERY, SPOTIFY_QUERY]
        for i in range(24):  # a user typing something new every 0.8 s for ~20 s
            asyncio.ensure_future(ac.choices(7 + i % 3, texts[i % len(texts)] + f" {i}"))
            await asyncio.sleep(0.8)
        out["position_s"] = round(rig.player.position, 1)
        ac.stop()
    elif name == "radio":
        player = rig.make_player()
        t0 = time.perf_counter()
        stations = await rig.bot.radio_browser.random_list()
        t_list = time.perf_counter() - t0
        rig.vc.arm()
        station = await player.get_radio().start(stations, {}, stations[0], None)
        first = await rig.wait_first()
        out.update(list_s=round(t_list, 2), radio_total_s=round(first - t0, 2), ok=bool(station))
    elif name == "search_quality":
        return out
    else:
        raise SystemExit(f"unknown scenario {name}")
    out["start_logs"] = stage_lines(rig, mark)
    out["other_logs"] = [ln[:200] for ln in rig.logs.lines[mark:] if ln not in out["start_logs"]]
    out["lag"] = rig.lag.summary()
    out["rss"] = tree_rss_mb()
    out["stalls"] = f"{len(rig.vc.stalls)} reads > 20 ms {rig.vc.stalls[:6]}"
    sources._LOOKUPS.clear()
    return out


async def amain(args) -> None:
    if args.debug:
        asyncio.get_running_loop().slow_callback_duration = 0.03
    rig = Rig()
    try:
        if args.warmup:
            from noteblock import sources

            if hasattr(sources, "prewarm"):  # what the bot does once it is ready
                t0 = time.perf_counter()
                await asyncio.gather(
                    sources.prewarm(rig.bot.spotify), rig.bot.radio_browser.popular()
                )
                print(f"prewarm: {time.perf_counter() - t0:.2f}s", flush=True)
            t0 = time.perf_counter()
            await rig.play(WARMUP)
            print(f"warmup: first audio {time.perf_counter() - t0:.2f}s", flush=True)
            await rig.player.destroy()
            rig.player = None
            rig.guild.voice_client = rig.vc = FakeVoiceClient(rig.guild, rig.loop)
        for name in args.scenarios:
            res = await run_scenario(rig, name)
            print(res, flush=True)
            if rig.player is not None:
                await rig.player.destroy()
                rig.player = None
            rig.guild.voice_client = rig.vc = FakeVoiceClient(rig.guild, rig.loop)
            await asyncio.sleep(1)
    finally:
        await rig.close()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("scenarios", nargs="+")
    p.add_argument("--warmup", action="store_true")
    p.add_argument("--debug", action="store_true", help="asyncio debug: log callbacks > 30 ms")
    args = p.parse_args()
    if args.debug:
        logging.basicConfig(level=logging.WARNING, format="SLOW %(message)s")
    env = os.getenv("NBPERF_ENV")
    if env:
        from dotenv import load_dotenv

        load_dotenv(env)
    sys.stdout.reconfigure(line_buffering=True)
    if os.getenv("NBPERF_SWITCH"):  # experiment: GIL switch interval in seconds
        sys.setswitchinterval(float(os.environ["NBPERF_SWITCH"]))
    asyncio.run(amain(args), debug=args.debug)


if __name__ == "__main__":
    main()
