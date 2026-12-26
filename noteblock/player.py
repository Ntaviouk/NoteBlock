"""Per-server queue and playback loop."""

from __future__ import annotations

import asyncio
import atexit
import collections
import functools
import io
import itertools
import json
import logging
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

import discord

from .cache import TrackCache, stop_process, tail_of
from .filters import NO_FILTERS, FilterSet, audio_options
from .panel import NO_MENTIONS, Panel
from .settings import DEFAULTS, GuildSettings
from .sources import (
    SourceError,
    Track,
    YouTubeBlockedError,
    YouTubeSignInError,
    background_lookups,
    fast_refused,
    is_fast_url,
    is_youtube_query,
    note_fast_refused,
    private_cookie_copy,
    temp_prefix,
    url_client,
    uses_fast_clients,
    youtube_blocked_until,
    ytdlp_cli_args,
)
from .streaming import (
    HttpStream,
    direct_kind,
    ffmpeg_header_options,
    request_headers,
    start_delay,
)
from .webm import Unsupported, WebmOpus

if TYPE_CHECKING:
    from .bot import NoteBlock
    from .radio import RadioSession

log = logging.getLogger(__name__)

IDLE_TIMEOUT = 5 * 60  # leave the voice channel after this many seconds with an empty queue
EMBED_COLOR = 0x8B5A3C  # note block brown
MIN_BITRATE, MAX_BITRATE = 64, 256  # kbps bounds for re-encoding to the voice channel's bitrate
# discord.py's player thread starts its 20 ms clock at the first read(). If the first packets
# arrive late it sends a burst to catch up and clients drop the start of the track, so collect
# about half a second of audio before playing and keep a read-ahead buffer filled afterwards.
PREBUFFER_PACKETS = 25  # ~0.5 s of 20 ms Opus packets
READAHEAD_PACKETS = 100  # ~2 s; the most the reader thread runs ahead of the player
PREBUFFER_TIMEOUT = 20  # seconds to wait for the pre-buffer before playing what has arrived
FRAME_SECONDS = 0.02  # every Opus packet the voice client sends is 20 ms of audio
HISTORY_SIZE = 20  # played tracks remembered for "previous"
PREVIOUS_RESTART_AFTER = 5  # seconds into a track after which "previous" restarts it instead
FILTER_DEBOUNCE = 0.25  # seconds of quiet after the last /filter change before it is applied
STICKY_AFTER = 5  # the panel moves to the bottom once this many messages are below it
STICKY_COOLDOWN = 15.0  # seconds between two such moves of one server's panel
LOOKAHEAD = 3  # queued tracks whose lookup is started in the background
LOOKAHEAD_CONCURRENCY = 2  # lookups of those that run at the same time
CACHE_AHEAD = 2  # queued tracks whose audio is downloaded ahead (the first one first)
SPARE_TTL = 10 * 60  # seconds an idle spare FFmpeg (see GuildPlayer._keep_spare) may wait
ARM_ATTEMPTS = 2  # tries to open the next track ahead of its turn before leaving it to the turn


class PacketAudio(discord.AudioSource):
    """Opus packets with a read-ahead thread and a playback position.

    Subclasses produce the packets (:meth:`_produce`). Call :meth:`prebuffer` before handing the
    source to the voice client. ``position`` counts the 20 ms packets the voice client has taken,
    so it stands still while playback is paused.
    """

    prebuffer_timeout = PREBUFFER_TIMEOUT  # seconds prebuffer() waits for the first packets
    _current_error: Exception | None = None

    def _init_buffer(self, start: float, filters: FilterSet = NO_FILTERS) -> None:
        self.filters = filters  # what this source was built with (it can't change afterwards)
        self._closing = threading.Event()
        self._packets = 0  # non-empty packets read ahead so far
        self._ready = threading.Event()  # pre-buffer filled (or the stream ended)
        self._buffer: queue.Queue[bytes] = queue.Queue(READAHEAD_PACKETS)
        self._reader: threading.Thread | None = None
        self._start = start  # seconds into the track this source begins at
        self._speed = filters.speed  # source seconds carried by one second of output
        self._played = 0  # packets handed to the voice client

    def is_opus(self) -> bool:
        return True

    @property
    def position(self) -> float:
        """Seconds of the track (source time, whatever the filters do to the speed) played."""
        return self._start + self._played * FRAME_SECONDS * self._speed

    def prebuffer(self) -> bool:
        """Block until a little audio is buffered; False if the stream gave nothing.

        Starts a thread that keeps reading packets ahead of the player. Run it off the event loop.
        """
        if self._reader is None:
            self._reader = threading.Thread(
                target=self._read_ahead, daemon=True, name=f"noteblock-readahead:{id(self):#x}"
            )
            self._reader.start()
        deadline = time.monotonic() + self.prebuffer_timeout
        while not self._ready.wait(0.05):
            if self._failed() or time.monotonic() >= deadline:
                break
        return self._packets > 0

    def _failed(self) -> bool:
        """Whether the source is known to have no audio coming (don't wait for the timeout)."""
        return False

    def _produce(self) -> bytes:
        """The next packet, ``b""`` at the end (runs on the read-ahead thread)."""
        return super().read()

    def _start_reading(self) -> bool:
        """Get the input ready (on the read-ahead thread); False if there is nothing to read."""
        return True

    def _put(self, data: bytes) -> bool:
        while not self._closing.is_set():
            try:
                self._buffer.put(data, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _read_ahead(self) -> None:
        try:
            if not self._start_reading():
                self._put(b"")
                return
            while not self._closing.is_set():
                data = self._produce()
                self._packets += bool(data)
                if not self._put(data) or not data:  # b"" (end of stream) is queued as well
                    return
                if self._buffer.qsize() >= PREBUFFER_PACKETS:
                    self._ready.set()
        except Exception as e:  # e.g. the pipe broke while reading
            if self._closing.is_set():  # the source was closed under the reader: expected
                return
            log.warning("Audio read-ahead failed: %s", e)
            if self._current_error is None:
                self._current_error = e
            self._put(b"")
        finally:
            self._ready.set()

    def read(self) -> bytes:
        data = self._next_packet()
        if data:
            self._played += 1
        return data

    def _next_packet(self) -> bytes:
        if self._reader is None:
            return self._produce()
        while True:
            try:
                return self._buffer.get(timeout=0.5)
            except queue.Empty:
                if self._closing.is_set() or (not self._reader.is_alive() and self._buffer.empty()):
                    return b""

    def cleanup(self) -> None:
        self._closing.set()
        super().cleanup()  # kills FFmpeg, which ends the read-ahead thread's pipe read
        reader = getattr(self, "_reader", None)
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2)


class BufferedOpusAudio(PacketAudio, discord.FFmpegOpusAudio):
    """:class:`PacketAudio` whose packets come from an FFmpeg process."""


# discord.py treats an int (``subprocess.DEVNULL``) as a file to copy FFmpeg's stderr into, which
# fails ("Write error for ...") and closes the pipe on FFmpeg: a real file object has a fileno.
DEVNULL = open(os.devnull, "wb")  # noqa: SIM115 - closed at exit
atexit.register(DEVNULL.close)


def channel_bitrate(channel) -> int:
    """kbps to encode for a voice channel (its own bitrate, within sane bounds)."""
    return min(max(channel.bitrate // 1000, MIN_BITRATE), MAX_BITRATE)


def _seek_options(start: float) -> str:
    return "-nostdin" + (f" -ss {start:.2f}" if start else "")


class FileAudio(BufferedOpusAudio):
    """Opus audio from a cached file (see ``cache.py``): starts almost instantly, seeks cheaply.

    With ``copy`` (the file is already Opus) FFmpeg only remuxes it into Ogg, also after seeking
    to ``start`` seconds; otherwise it encodes to Opus at ``bitrate`` kbps.
    """

    def __init__(
        self,
        path: str,
        *,
        copy: bool,
        bitrate: int,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
    ) -> None:
        self._init_buffer(start, filters)
        super().__init__(
            path,
            codec="copy" if copy and not filters.active else None,  # filters need a re-encode
            bitrate=bitrate,
            before_options=_seek_options(start),
            options=audio_options(filters),
        )


class WebmAudio(PacketAudio):
    """Opus audio taken from WebM/Opus data in this process (see ``webm.py``): no FFmpeg at all.

    The source is a cached file or an :class:`HttpStream` of YouTube's Opus format, which the
    voice connection can send as it is. Starting, seeking and restarting cost milliseconds
    instead of the second FFmpeg needs to start. Data that isn't in the supported shape sets
    ``unsupported``; the caller then plays it through FFmpeg.
    """

    unsupported = False

    def __init__(
        self,
        source,
        *,
        seekable: bool,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
        stream: HttpStream | None = None,
        wait: float = 0.0,
    ) -> None:
        self._init_buffer(start, filters)
        self._input = source
        self._demux = WebmOpus(source, seekable=seekable)
        self._opened = False
        self.http = stream  # the network stream, if that is where the data comes from
        self.wait = wait  # seconds the site asked us to wait before downloading
        self.prebuffer_timeout = PREBUFFER_TIMEOUT + wait
        if stream is not None:
            stream.start()

    def open(self) -> None:
        """Parse the headers and move to the start; raises ``Unsupported``. Blocking."""
        if not self._opened:
            self._opened = True
            self._demux.open(self._start)

    def _start_reading(self) -> bool:
        try:
            self.open()
        except Unsupported as e:
            if self.http is not None and self.http.error is None:
                log.info("Not playing %s natively: %s", self.http.url.split("?")[0], e)
            self.unsupported = self.http is None or self.http.error is None
            return False
        return True

    def _produce(self) -> bytes:
        return self._demux.read()

    def _failed(self) -> bool:
        error = self.http is not None and self.http.error is not None
        return (error or self.unsupported) and not self._packets

    def cleanup(self) -> None:
        if self.http is not None:
            self.http.close()  # first: it wakes the reader thread
        super().cleanup()
        close = getattr(self._input, "close", None)
        if close is not None and self.http is None:
            close()


def native_ok(track: Track | None, filters: FilterSet) -> bool:
    """Whether ``track``'s audio is WebM/Opus that :class:`WebmAudio` can play (no filters)."""
    if filters.active or track is None or track.acodec != "opus":
        return False
    info = track.info or {}
    return str(info.get("ext") or "") == "webm"


def open_file_source(
    path: str,
    *,
    copy: bool,
    bitrate: int,
    start: float,
    filters: FilterSet,
    native: bool,
) -> PacketAudio:
    """A source for the cached file ``path``: read in this process when it is WebM/Opus (and no
    filter is active), else through FFmpeg. Blocking (opens the file or starts FFmpeg)."""
    if native and path.endswith(".webm"):
        f = open(path, "rb")  # noqa: SIM115 - the source closes it
        source = WebmAudio(f, seekable=True, start=start, filters=filters)
        try:
            source.open()
            return source
        except (Unsupported, OSError) as e:
            log.info("Playing %s through FFmpeg: %s", os.path.basename(path), e)
            f.close()
    return FileAudio(path, copy=copy, bitrate=bitrate, start=start, filters=filters)


class _CommandProbe(discord.FFmpegOpusAudio):
    """Builds the FFmpeg command line discord.py would run, without starting anything."""

    class Captured(Exception):  # noqa: N818 - carries the result out of the constructor
        def __init__(self, command: list[str], kwargs: dict) -> None:
            super().__init__(command)
            self.command, self.kwargs = command, kwargs

    def _spawn_process(self, args, **kwargs):
        raise self.Captured(list(args), kwargs)


class WarmFFmpeg:
    """An FFmpeg started before its input is known, waiting on its stdin.

    Starting FFmpeg costs 0.5-0.9 s on the phone host (mostly loading it under proot), about as
    long as the track lookup or opening the stream. Starting it at the same time hides that.
    :class:`HttpAudio` takes the process over when its command line is the same, else it starts
    its own; whoever does not take it calls :meth:`discard`.
    """

    TTL = 30.0  # seconds a process that nobody took waits before it is stopped

    def __init__(
        self,
        *,
        copy: bool,
        bitrate: int,
        filters: FilterSet = NO_FILTERS,
        ttl: float | None = None,
    ) -> None:
        self.bitrate, self.filters = bitrate, filters
        try:
            _CommandProbe(
                io.BytesIO(),
                pipe=True,
                codec="copy" if copy and not filters.active else None,
                bitrate=bitrate,
                before_options=_seek_options(0.0),
                options=audio_options(filters),
                stderr=DEVNULL,  # a refused stream ends it early: no error noise
            )
        except _CommandProbe.Captured as probe:
            self.command, self._kwargs = probe.command, probe.kwargs
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._dead = False
        self._thread = threading.Thread(target=self._spawn, daemon=True, name="noteblock-warm")
        self._thread.start()
        self._expiry = threading.Timer(
            ttl or self.TTL, self.discard
        )  # the track may never be played
        self._expiry.daemon = True
        self._expiry.start()

    def _spawn(self) -> None:
        try:
            process = subprocess.Popen(
                self.command,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **self._kwargs,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("Starting FFmpeg ahead failed: %s", e)
            return
        with self._lock:
            if not self._dead:
                self._process = process
                return
        stop_process(process)

    @property
    def dead(self) -> bool:
        """Whether it was discarded (or has expired): it can't be taken any more."""
        return self._dead

    def take(self, command: list[str]) -> subprocess.Popen | None:
        """The waiting process if ``command`` is what it was started with, else None."""
        self._thread.join(timeout=10)
        with self._lock:
            if self._dead or self._process is None or command != self.command:
                return None
            process, self._process = self._process, None
        self._expiry.cancel()
        return process

    def discard(self) -> None:
        """Stop the process if nobody took it (idempotent, never blocks)."""
        self._expiry.cancel()
        with self._lock:
            self._dead = True
            process, self._process = self._process, None
        if process is not None:
            threading.Thread(target=stop_process, args=(process,), daemon=True).start()


class HttpAudio(BufferedOpusAudio):
    """Opus audio from a stream URL that this process downloads (see ``streaming.py``).

    The extraction already produced the URL and headers, so no yt-dlp process is needed. The
    fetching starts (and waits for YouTube's ``available_at``) while FFmpeg is still starting.
    With ``warm`` the FFmpeg is already started (see :class:`WarmFFmpeg`).
    """

    def __init__(
        self,
        stream: HttpStream,
        *,
        wait: float = 0.0,
        copy: bool,
        bitrate: int,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
        warm: WarmFFmpeg | None = None,
    ) -> None:
        self._init_buffer(start, filters)
        self._warm = warm
        self.http = stream
        self.wait = wait  # seconds the site asked us to wait before downloading
        self.prebuffer_timeout = PREBUFFER_TIMEOUT + wait
        stream.start()
        try:
            super().__init__(
                stream,
                pipe=True,
                codec="copy" if copy and not filters.active else None,  # else libopus
                bitrate=bitrate,
                before_options=_seek_options(start),
                options=audio_options(filters),
            )
        except BaseException:
            stream.close()
            raise

    def _pipe_writer(self, source) -> None:
        try:
            super()._pipe_writer(source)
        except AttributeError:  # cleanup() took the pipe away just as the stream ended
            pass

    def _spawn_process(self, args, **kwargs):
        warm, self._warm = self._warm, None
        if warm is not None and (process := warm.take(list(args))) is not None:
            return process
        return super()._spawn_process(args, **kwargs)

    def _failed(self) -> bool:
        return self.http.error is not None and not self._packets

    def cleanup(self) -> None:
        self.http.close()  # first: it wakes the thread that feeds FFmpeg
        super().cleanup()


class UrlAudio(BufferedOpusAudio):
    """Opus audio that FFmpeg reads from a URL itself (HLS playlists: SoundCloud)."""

    wait = 0.0

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        *,
        bitrate: int,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
    ) -> None:
        self._init_buffer(start, filters)
        before = f"{_seek_options(start)} -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        super().__init__(
            url,
            codec=None,
            bitrate=bitrate,
            before_options=f"{before} {ffmpeg_header_options(headers)}".strip(),
            options=audio_options(filters),
        )


def direct_source(
    track: Track,
    *,
    bitrate: int,
    start: float,
    filters: FilterSet,
    warm: WarmFFmpeg | None = None,
    native: bool = True,
    on_refused: Callable[[], None] | None = None,
) -> PacketAudio | None:
    """A source that plays ``track`` without a yt-dlp process, None if its format needs one.

    WebM/Opus is read in this process (``native``, see :class:`WebmAudio`), everything else goes
    through FFmpeg. Blocking (starts FFmpeg): run it off the event loop.
    """
    info = track.info
    kind = direct_kind(info)
    if kind is None:
        return None
    headers = request_headers(info)
    if kind == "hls":
        return UrlAudio(info["url"], headers, bitrate=bitrate, start=start, filters=filters)
    wait = start_delay(info)
    size = info.get("filesize")
    stream = HttpStream(
        info["url"],
        headers,
        not_before=time.time() + wait if wait else 0.0,
        size=size if isinstance(size, int) and size > 0 else None,
        hedge=True,
        eager=True,
        on_refused=on_refused,
    )
    if native and native_ok(track, filters):
        return WebmAudio(
            stream, seekable=False, start=start, filters=filters, stream=stream, wait=wait
        )
    if not wait and warm is None:
        # Learn about a refused URL (HTTP 403) before FFmpeg is started, not from its exit code.
        # With FFmpeg already running (``warm``) there is nothing left to save: the request and
        # FFmpeg's start-up overlap, and a refusal ends the pre-buffering at once (``_failed``).
        stream.open()
    return HttpAudio(
        stream,
        wait=wait,
        copy=track.acodec == "opus",
        bitrate=bitrate,
        start=start,
        filters=filters,
        warm=warm,
    )


class YTDLPAudio(BufferedOpusAudio):
    """Opus audio that yt-dlp downloads and pipes into FFmpeg (the fallback of ``HttpAudio``).

    ``cleanup()`` also reaps the yt-dlp process so skipping/stopping never leaves orphans.

    With ``info`` (the info dict yt-dlp already extracted) yt-dlp downloads straight from it
    instead of extracting ``page_url`` a second time.

    With ``copy`` (the source is already Opus) FFmpeg only remuxes the stream into Ogg, which
    avoids a lossy second encode; otherwise it encodes to Opus at ``bitrate`` kbps. ``start``
    skips that many seconds of the stream. Active ``filters`` always re-encode.
    """

    def __init__(
        self,
        page_url: str,
        *,
        info: dict | None = None,
        plain: bool = False,
        copy: bool,
        bitrate: int,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
    ) -> None:
        self._init_buffer(start, filters)
        # With "-o -" yt-dlp still writes fragment files (DASH/HLS) into its working directory,
        # so give every process its own scratch directory and delete it on cleanup.
        self._workdir: str | None = tempfile.mkdtemp(prefix=temp_prefix())
        self._ytdlp: subprocess.Popen | None = None
        self.last_error = ""  # the end of yt-dlp's stderr, kept when it is stopped
        try:
            self._ytdlp = self._spawn(page_url, info, plain)
            super().__init__(
                self._ytdlp.stdout,
                pipe=True,
                codec="copy" if copy and not filters.active else None,  # else libopus
                bitrate=bitrate,
                before_options=_seek_options(start),
                options=audio_options(filters),
            )
        except BaseException:
            self._stop_ytdlp()
            raise

    def _spawn(self, page_url: str, info: dict | None, plain: bool) -> subprocess.Popen:
        target = [page_url]
        cookies = None
        if info is not None:
            info_file = os.path.join(self._workdir, "info.json")
            try:
                with open(info_file, "w", encoding="utf-8") as f:
                    json.dump(info, f)
                target = ["--load-info-json", info_file]  # pre-signed URLs: no cookies needed
            except (OSError, TypeError, ValueError) as e:
                log.warning("Couldn't write the info file (%s); letting yt-dlp extract again", e)
        if target == [page_url]:
            # never the shared file (see its docs); only for a video that needs the cookies
            cookies = private_cookie_copy(self._workdir, page_url=page_url)
        self._stderr_file = open(os.path.join(self._workdir, "stderr.txt"), "wb")  # noqa: SIM115
        return subprocess.Popen(
            [sys.executable, "-m", "yt_dlp", *ytdlp_cli_args(cookies, plain=plain), *target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,  # a file: an undrained PIPE would stall yt-dlp
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=self._workdir,
        )

    def _stop_ytdlp(self) -> None:
        proc, self._ytdlp = getattr(self, "_ytdlp", None), None
        if proc is not None:
            stop_process(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        workdir, self._workdir = getattr(self, "_workdir", None), None
        stderr_file = getattr(self, "_stderr_file", None)
        if stderr_file is not None:
            stderr_file.close()
        if workdir:
            self.last_error = tail_of(os.path.join(workdir, "stderr.txt"))
            shutil.rmtree(workdir, ignore_errors=True)

    def cleanup(self) -> None:
        super().cleanup()
        self._stop_ytdlp()


class StartTimings:
    """Where the time of starting a track went, for one log line."""

    STAGES = ("lookup", "stream", "first audio")

    def __init__(self) -> None:
        self.begin = self._last = time.monotonic()
        self.parts = dict.fromkeys(self.STAGES, 0.0)
        self.wait = 0.0  # seconds the site asked to wait (not necessarily waited, see HttpStream)
        self.waited = 0.0  # seconds actually spent waiting because it refused

    def mark(self, stage: str) -> None:
        """The time since the previous mark belongs to ``stage``."""
        now = time.monotonic()
        self.parts[stage] = self.parts.get(stage, 0.0) + now - self._last
        self._last = now

    def line(self, title: str, label: str, via: str) -> str:
        parts = [f"{name} {seconds:.1f}s" for name, seconds in self.parts.items()]
        if self.wait:
            parts.append(f"site asked to wait {self.wait:.1f}s (waited {self.waited:.1f}s)")
        total = time.monotonic() - self.begin
        return f"{label} {title} ({via}): {', '.join(parts)}, total {total:.1f}s"


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "—"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def loading_text(track: Track) -> str:
    return f"Loading **{discord.utils.escape_markdown(track.title)}**…"


def track_link(track: Track) -> str:
    title = discord.utils.escape_markdown(track.title)
    return f"[{title}]({track.webpage_url})" if track.webpage_url else title


class TrackQueue(asyncio.Queue[Track]):
    """An ``asyncio.Queue`` of tracks that also takes tracks at the front."""

    def put_front(self, track: Track) -> None:
        self._queue.appendleft(track)
        self._unfinished_tasks += 1
        self._wakeup_next(self._getters)

    def move_to_front(self, index: int) -> None:
        track = self._queue[index]
        del self._queue[index]
        self._queue.appendleft(track)

    def restore_order(self) -> None:
        """Back to the order the tracks were queued in (:attr:`Track.order`)."""
        tracks = sorted(self._queue, key=lambda t: t.order)
        self._queue.clear()
        self._queue.extend(tracks)


class PreviousResult(NamedTuple):
    """Outcome of :meth:`GuildPlayer.previous`: ``none`` (nothing playing), ``back`` (the earlier
    track plays), ``restarted`` (the current track played a while, so it started over),
    ``no_previous`` (nothing earlier: the current track started over) or ``failed``."""

    status: str
    track: Track | None


class GuildPlayer:
    def __init__(
        self, bot: NoteBlock, guild: discord.Guild, channel: discord.abc.Messageable
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.channel = channel
        self.queue = TrackQueue()
        self.current: Track | None = None
        self.history: collections.deque[Track] = collections.deque(maxlen=HISTORY_SIZE)
        self.cache = TrackCache(guild.id, on_change=self._plan, wait_idle=self._wait_idle)
        self._source: PacketAudio | None = None  # what the voice client plays now
        self._next = asyncio.Event()
        self._closed = False
        self._keep_history = True  # False: the track that ends is not "played", it went back
        # Shuffle: the next track is drawn at random and moved to the head of the queue early, so
        # look-ahead, cache and arming all work on the track that will really play.
        self.shuffle = False
        self.rng = random.Random()
        self._multi = False  # the queue was filled by a multi-track /play (see offer_shuffle)
        self._order = itertools.count(1)  # stamps Track.order
        self._keep_order = False  # "previous": the track after the earlier one is the one left
        self._swap_lock = asyncio.Lock()
        # The next track's file, already opened in FFmpeg and pre-buffered (it idles on a full
        # pipe), so a skip or a track change only has to hand it to the voice client.
        self._armed: tuple[Track, PacketAudio] | None = None
        self._arming: tuple[Track, asyncio.Task] | None = None
        self._arm_failures: dict[str, int] = {}  # Track.uid -> attempts that didn't produce audio
        # An FFmpeg already started (waiting on its stdin) with the live filters, for the next
        # track that has to be streamed through FFmpeg: starting one takes 0.7-1 s on the phone.
        self._spare: WarmFFmpeg | None = None
        # The latest "Now playing" panel: the only one with working buttons (see panel.py).
        self.panel: Panel | None = None
        self.filters = NO_FILTERS  # live audio filters of this session (see set_filters)
        # Internet radio (see radio.py): while it is on, the loop below leaves the queue alone.
        self.radio: RadioSession | None = None
        self._music_ok = asyncio.Event()  # set while the queue may be played (radio is off)
        self._music_ok.set()
        self._filter_dirty = False
        self._filter_task: asyncio.Task | None = None
        self._panels_shown = 0
        self._panel_tasks: set[asyncio.Task] = set()  # panels being turned into static records
        # The last panel that became a static record and the task editing it: with the `sticky`
        # or `quiet` setting the next panel replaces it instead of piling up below it.
        self._record: tuple[Panel, asyncio.Task] | None = None
        self._sticky_at = float("-inf")  # when the panel was last moved to the bottom
        self._refresh_task: asyncio.Task | None = None
        self._blocked_notice = 0.0  # youtube_blocked_until() value the channel was told about
        # Look-ahead: the first LOOKAHEAD queued tracks are resolved in the background while a
        # track plays, and the head's audio is downloaded into the cache (see _plan).
        self._lookups: dict[str, asyncio.Task] = {}  # Track.uid -> its lookup
        self._prefetched: set[str] = set()  # tracks already tried (one attempt each)
        self._lookup_gate = asyncio.Semaphore(LOOKAHEAD_CONCURRENCY)
        # Opening the track that is about to play comes first: while one is being opened the
        # background work (look-ahead lookups, downloads) waits, so it can't slow that start down.
        self._opening = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self.task = asyncio.create_task(self._loop(), name=f"player-{guild.id}")

    @property
    def settings(self) -> GuildSettings:
        store = getattr(self.bot, "settings", None)
        return store.get(self.guild.id) if store is not None else DEFAULTS

    @property
    def opening(self) -> bool:
        """Whether a track is being opened (it comes first: background work waits)."""
        return self._opening > 0

    @property
    def upcoming(self) -> list[Track]:
        return list(self.queue._queue)  # read-only peek at the pending tracks

    @property
    def position(self) -> float:
        """Seconds of the current track played so far (0 when nothing plays); frozen on pause."""
        if self.radio_on:
            return self.radio.elapsed
        source = self._source
        return source.position if self.current is not None and source is not None else 0.0

    @property
    def radio_on(self) -> bool:
        return self.radio is not None and self.radio.running

    @property
    def busy(self) -> bool:
        """Whether a track or a radio station is playing (or paused) right now."""
        return self.current is not None or self.radio_on

    @property
    def filter_label(self) -> str | None:
        """Text of the panel's FILTER line; None when no filter is active."""
        return self.filters.label()

    def _head(self) -> Track | None:
        return self.queue._queue[0] if self.queue._queue else None

    def add(self, track: Track) -> None:
        if self.queue.empty():  # what an earlier playlist offered is over
            self._multi = False
        track.order = next(self._order)
        self.queue.put_nowait(track)
        self._plan()
        if self.settings.quiet and self.panel is not None:  # nothing else announces the queue
            if self._refresh_task is None or self._refresh_task.done():
                self._refresh_task = asyncio.create_task(
                    self._refresh_panel(force=False), name=f"queue-refresh-{self.guild.id}"
                )

    # ------------------------------------------------------------------ shuffle

    @property
    def shuffle_available(self) -> bool:
        """Whether the panel offers shuffle (and, when it is on, whether it has an effect)."""
        return self._multi and self.queue.qsize() >= 2

    def offer_shuffle(self) -> None:
        """The tracks just added came from one playlist, album, artist, ..."""
        self._multi = True
        if self.shuffle and (self.current is not None or self.opening):
            self._pick_next()
            self._plan()

    async def toggle_shuffle(self) -> None:
        self.shuffle = not self.shuffle
        if self.shuffle:
            self._pick_next()
        else:
            self.queue.restore_order()
        self._plan()
        await self._refresh_panel()

    def _pick_next(self) -> None:
        """With shuffle on, move a random upcoming track to the head of the queue."""
        if not (self.shuffle and self.shuffle_available):
            return
        self.queue.restore_order()  # an earlier draw that didn't play goes back first
        self.queue.move_to_front(self.rng.randrange(self.queue.qsize()))

    async def _say(
        self,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        suppress: bool | None = None,
    ) -> discord.Message | None:
        """Post a message; ``suppress`` hides link previews (default: when there is no embed)."""
        try:
            return await self.channel.send(
                content,
                embed=embed,
                view=view,
                suppress_embeds=embed is None if suppress is None else suppress,
                allowed_mentions=NO_MENTIONS,
            )
        except discord.HTTPException:
            log.warning("Can't send messages in %s", self.channel)
            return None

    def _after(self, error: Exception | None) -> None:
        if error:
            log.error("Playback error in guild %s: %s", self.guild.id, error)
        self.bot.loop.call_soon_threadsafe(self._next.set)

    def clear(self) -> int:
        """Drop all upcoming tracks (the current one keeps playing); returns how many."""
        removed = 0
        self._multi = False
        while not self.queue.empty():
            self.queue.get_nowait()
            removed += 1
        self._plan()
        return removed

    # ------------------------------------------------------------------ look-ahead

    def _plan(self) -> None:
        """React to the queue's head (or the playing track) having changed. Idempotent.

        Keeps the audio files of the previous, the current and the next track and downloads the
        next one (then the current one, if it is being streamed) in the background.
        """
        if self._closed or self.current is None:  # between tracks the loop is still using files
            return
        head = self._head()
        ahead = self.upcoming[:CACHE_AHEAD]
        previous = self.history[-1] if self.history else None
        want = [t for t in (head, self.current, *ahead[1:]) if t is not None]
        keep = [t for t in (previous, self.current, *ahead) if t is not None]
        self.cache.sync(keep, want)
        self._arm(head)
        self._keep_spare(head)
        window = self.upcoming[:LOOKAHEAD]
        for track in window:  # looked up with a client that is refused now: do it again
            if self.cache.path(track) is None and track.drop_refused_url():
                self._prefetched.discard(track.uid)
        ids = {t.uid for t in window}
        for uid in [u for u in self._lookups if u not in ids]:
            self._lookups.pop(uid).cancel()  # only stops waiting: the lookup itself carries on
        self._prefetched &= ids
        self._arm_failures = {u: n for u, n in self._arm_failures.items() if u in ids}
        for track in window:  # one attempt per track; playback retries on failure
            if track.uid in self._prefetched:
                continue
            self._prefetched.add(track.uid)
            if track.needs_lookup:
                task = asyncio.create_task(self._prefetch(track), name=f"lookup-{track.uid}")
                self._lookups[track.uid] = task
                task.add_done_callback(functools.partial(self._prefetch_done, track.uid))

    def _keep_spare(self, head: Track | None) -> None:
        """Keep one idle FFmpeg ready while filters are on and the queue's head will have to be
        streamed through FFmpeg (it isn't on disk); stop it when that stops being true."""
        vc = self.guild.voice_client
        bitrate = self._bitrate(vc) if isinstance(vc, discord.VoiceClient) else None
        need = (
            bitrate is not None
            and not self._closed
            and self.filters.active
            and head is not None
            and not self.radio_on
            and not head.stored
            and self.cache.path(head) is None
        )
        spare = self._spare
        if spare is not None and (
            not need or spare.dead or spare.filters != self.filters or spare.bitrate != bitrate
        ):
            self._spare = None
            spare.discard()
            spare = None
        if need and spare is None:
            try:
                self._spare = WarmFFmpeg(
                    copy=False, bitrate=bitrate, filters=self.filters, ttl=SPARE_TTL
                )
            except Exception as e:  # an optimisation, never a reason to fail
                log.debug("Couldn't start a spare FFmpeg: %s", e)

    def _take_spare(self) -> WarmFFmpeg | None:
        spare, self._spare = self._spare, None
        if spare is not None and (spare.dead or spare.filters != self.filters):
            spare.discard()
            return None
        return spare

    def _arm(self, head: Track | None) -> None:
        """Open the queue's head from its cached file ahead of its turn (once the file exists)."""
        arming = self._arming
        stale = arming is not None and not arming[1].done() and arming[0] is not head
        if stale or (self._armed is not None and self._armed[0] is not head):
            self._drop_armed()
        if head is None or self._armed or self.cache.path(head) is None:
            return
        if self._arming is not None and not self._arming[1].done():
            return
        if self._arm_failures.get(head.uid, 0) >= ARM_ATTEMPTS:  # its turn opens it, and reports
            return
        self._arming = (head, asyncio.create_task(self._arm_task(head), name="arm"))

    async def _arm_task(self, track: Track) -> None:
        vc = self.guild.voice_client
        if not isinstance(vc, discord.VoiceClient):
            return
        source = None
        try:
            source = await self._file_source(track, vc, 0.0)
            ready = source is not None and await self._buffered(source)
        except asyncio.CancelledError:
            if source is not None:
                await asyncio.to_thread(source.cleanup)
            raise
        except Exception as e:  # the track's turn opens it again, and reports the problem
            log.debug("Opening %r ahead failed: %s", track.title, e)
            self._arm_failures[track.uid] = self._arm_failures.get(track.uid, 0) + 1
            return
        if not ready:
            self._arm_failures[track.uid] = self._arm_failures.get(track.uid, 0) + 1
            return
        if self._closed or self._head() is not track:
            await asyncio.to_thread(source.cleanup)
        else:
            self._armed = (track, source)

    def _drop_armed(self) -> None:
        """Close the pre-opened source (stops its FFmpeg) and any attempt to open one."""
        armed, self._armed = self._armed, None
        arming, self._arming = self._arming, None
        if arming is not None and not arming[1].done():
            arming[1].cancel()  # _arm_task closes the source it is holding
        if armed is not None:
            threading.Thread(target=armed[1].cleanup, daemon=True).start()

    async def _take_armed(self, track: Track) -> PacketAudio | None:
        """The pre-opened source of ``track``, waiting for it if it is being opened right now."""
        arming = self._arming
        if arming is not None and arming[0] is track and not arming[1].done():
            await asyncio.wait({arming[1]})  # nearly there: finishing beats starting over
        armed = self._armed
        if armed is None or armed[0] is not track:
            return None
        self._armed = None
        return armed[1]

    def _prefetch_done(self, uid: str, task: asyncio.Task) -> None:
        if self._lookups.get(uid) is task:
            del self._lookups[uid]

    async def _wait_idle(self) -> None:
        """Return once no track is being opened (see ``_opening``)."""
        await self._idle.wait()

    async def _prefetch(self, track: Track) -> None:
        try:
            async with self._lookup_gate:
                await self._wait_idle()
                with background_lookups():  # a guess ahead of time must not open the breaker
                    await track.resolve()
        except Exception as e:  # playback retries it when the track's turn comes
            log.debug("Prefetch of %s failed: %s", track.query, e)

    async def _stop_background(self) -> None:
        tasks = list(self._lookups.values())
        self._lookups.clear()
        self._drop_armed()
        if self._spare is not None:
            self._spare.discard()
            self._spare = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.cache.close()

    async def _set_status(self, track: Track, content: str) -> None:
        """Show ``content`` in the track's "Loading…" reply, if it has one (best effort)."""
        message = track.status_message
        if message is None or message.content == content:
            return
        try:
            track.status_message = await message.edit(content=content)
        except discord.HTTPException as e:  # deleted, or the interaction token expired
            log.info("Can't edit the status message: %s", e)
            track.status_message = None

    async def _announce(
        self,
        track: Track,
        content: str | None,
        embed: discord.Embed | None,
        view: discord.ui.View | None = None,
        *,
        suppress: bool | None = None,
    ) -> discord.Message | None:
        """Replace the track's "Loading…" reply with ``content``/``embed``, else send them.

        Returns the message that now shows them (None if nothing could be posted).
        """
        message, track.status_message = track.status_message, None
        if message is not None:
            try:
                extra = {"view": view} if view is not None else {}
                return await message.edit(
                    content=content, embed=embed, allowed_mentions=NO_MENTIONS, **extra
                )
            except discord.HTTPException as e:  # deleted, or the interaction token expired
                log.info("Can't edit the status message: %s", e)
        return await self._say(content, embed=embed, view=view, suppress=suppress)

    # ------------------------------------------------------------------ now playing panel

    async def _show_panel(self, track: Track) -> None:
        """Post the panel of the track that just started (in place of its "Loading…" reply)."""
        if self.panel is not None:  # normally retired when the previous track ended
            self._retire_panel("FINISHED")
        self.drop_record()
        panel = Panel(self, track, "AB"[self._panels_shown % 2])
        self._panels_shown += 1
        shown = panel.payload()
        message = await self._announce(
            track, shown.content, shown.embed, panel.view, suppress=False
        )
        if message is None or self._closed or self.current is not track:
            panel.view.stop()
            panel.stop_updates()
            if message is not None:  # the track is already over: leave a static record
                panel.message = message
                self._spawn_finish(panel, "FINISHED")
            return
        panel.attach(message)
        self.panel = panel

    def _spawn_finish(self, panel: Panel, status: str) -> None:
        store = getattr(self.bot, "panel_store", None)
        message = panel.message
        if store is not None and message is not None:
            store.clear(self.guild.id, "panel", message.id)
            store.set(self.guild.id, "record", message.channel.id, message.id, panel.kind)
        task = asyncio.create_task(panel.finish(status), name=f"panel-final-{self.guild.id}")
        self._panel_tasks.add(task)
        task.add_done_callback(self._panel_tasks.discard)
        self._record = (panel, task)

    def drop_record(self) -> None:
        """With `sticky` or `quiet`: delete the last static panel record, a new panel follows."""
        record, self._record = self._record, None
        settings = self.settings
        if record is None or not (settings.sticky or settings.quiet):
            return
        panel, task = record
        message = panel.message
        if message is None:
            return
        store = getattr(getattr(self, "bot", None), "panel_store", None)
        if store is not None:
            store.clear(self.guild.id, "record", message.id)
        deleter = asyncio.create_task(self._delete_after(task, message))
        self._panel_tasks.add(deleter)
        deleter.add_done_callback(self._panel_tasks.discard)

    @staticmethod
    async def _delete_after(task: asyncio.Task, message: discord.PartialMessage) -> None:
        await asyncio.gather(task, return_exceptions=True)  # let its last edit finish first
        try:
            await message.delete()
        except discord.HTTPException as e:
            log.info("Can't delete the old panel: %s", e)

    async def _show_loading(self, track: Track) -> None:
        """Tell the channel that ``track`` is being prepared.

        Normally inside the panel itself (status LOADING), which then becomes the real panel; the
        `quiet` setting off keeps the separate "Loading…" text of /play.
        """
        if track.status_message is not None or not self.settings.quiet:
            await self._set_status(track, loading_text(track))
            return
        if self.panel is not None:
            self._retire_panel("FINISHED")
        self.drop_record()
        panel = Panel(self, track, "AB"[self._panels_shown % 2])
        panel.view.stop()  # a throwaway used for drawing: the loading message has no buttons
        shown = panel.payload(panel.state("LOADING"))
        track.status_message = await self._say(shown.content, embed=shown.embed, suppress=False)

    def note_message(self, message: discord.Message) -> None:
        """A message was posted somewhere: move the panel to the bottom if it is buried (sticky)."""
        panel = self.panel
        if panel is None or not panel.active or panel.message is None:
            return
        if message.channel.id != panel.message.channel.id or message.id <= panel.message.id:
            return
        panel.below += 1
        now = time.monotonic()
        if (
            not self.settings.sticky
            or panel.below < STICKY_AFTER
            or now - self._sticky_at < STICKY_COOLDOWN
        ):
            return
        self._sticky_at = now
        task = asyncio.create_task(panel.resend(), name=f"panel-sticky-{self.guild.id}")
        self._panel_tasks.add(task)
        task.add_done_callback(self._panel_tasks.discard)

    async def apply_settings(self) -> None:
        """Redraw the panel after a /settings change (style and button labels)."""
        panel = self.panel
        if panel is not None and panel.active:
            await panel.refresh(force=True)

    def _retire_panel(self, status: str) -> None:
        """Turn the latest panel into a static record (the edit happens in the background)."""
        panel, self.panel = self.panel, None
        if panel is not None:
            panel.freeze(self.position)
            panel.stop_updates()
            self._spawn_finish(panel, status)

    def forget_panel(self, panel: Panel) -> None:
        if self.panel is panel:
            self.panel = None
            store = getattr(self.bot, "panel_store", None)
            if store is not None and panel.message is not None:
                store.clear(self.guild.id, "panel", panel.message.id)

    async def _refresh_panel(self, *, force: bool = True) -> None:
        """Redraw the panel (pause, resume, seek, previous) without making the caller wait for
        Discord: a forced redraw is queued behind an edit that is in flight, and merged."""
        panel = self.panel
        if panel is not None and panel.is_current():
            if force:
                panel.request_refresh()
            else:
                await panel.refresh(force=False)

    async def _open(
        self, track: Track, vc: discord.VoiceClient, start: float = 0.0
    ) -> PacketAudio | None:
        """A pre-buffered source for ``track`` from second ``start``; None if no audio arrived.

        Uses the cached file when there is one (near-instant), else streams it. Logs where the
        time went (lookup, opening the stream, first audio).
        """
        self._opening += 1
        self._idle.clear()
        try:
            return await self._open_now(track, vc, start)
        finally:
            self._opening -= 1
            if not self._opening:
                self._idle.set()

    async def _open_now(
        self, track: Track, vc: discord.VoiceClient, start: float
    ) -> PacketAudio | None:
        timings = StartTimings()
        label = "seek" if start else "start"
        source = await self._take_armed(track) if not start else None
        if source is not None and source.filters != self.filters:  # filters changed meanwhile
            await asyncio.to_thread(source.cleanup)
            source = None
        via = "file"
        if source is None:
            source = await self._file_source(track, vc, start)
        timings.mark("stream")
        if source is not None:
            if await self._buffered(source):
                timings.mark("first audio")
                log.info(timings.line(track.title, label, via))
                if (ahead := track.warm) is not None:  # nothing to start FFmpeg for
                    track.warm = None
                    ahead.discard()
                return source
            log.warning("Cached audio of %r is unusable; streaming it instead", track.title)
            self.cache.discard(track)
            timings.mark("file failed")
        track.drop_refused_url()  # looked up ahead with a client that is refused by now
        warm = self._warm_ffmpeg(track, vc, start)  # starts while the lookup runs
        try:
            await track.resolve()
            timings.mark("lookup")
            source = await self._stream(track, vc, start, timings, warm)
            if source is None and not track.plain:
                log.warning("No audio from %r; retrying with yt-dlp's default clients", track.title)
                await track.retry_plain()
                timings.mark("retry lookup")
                source = await self._stream(track, vc, start, timings)
        finally:
            if warm is not None:
                warm.discard()  # a no-op once a source took the process over
        if source is not None:
            via = "direct" if isinstance(source, HttpAudio | UrlAudio | WebmAudio) else "yt-dlp"
            log.info(timings.line(track.title, label, via))
        return source

    def _warm_ffmpeg(
        self, track: Track, vc: discord.VoiceClient, start: float
    ) -> WarmFFmpeg | None:
        """The FFmpeg a streamed YouTube track will most likely need (Opus, from stdin): the one
        /play started already, else a new one."""
        warm, track.warm = track.warm, None
        # WebM/Opus without filters is read in this process: no FFmpeg to warm up for it
        native = not self.filters.active and (not track.fresh or native_ok(track, self.filters))
        if start or native:
            if warm is not None:
                warm.discard()
            return None
        if warm is not None:
            return warm
        if not (is_youtube_query(track.query) or direct_kind(track.info) == "http"):
            return None
        if (spare := self._take_spare()) is not None:  # started long ago: no waiting at all
            return spare
        copy = track.acodec == "opus" if track.fresh else True
        try:
            return WarmFFmpeg(copy=copy, bitrate=self._bitrate(vc), filters=self.filters)
        except Exception as e:  # never let an optimisation break the start
            log.debug("Couldn't start FFmpeg ahead: %s", e)
            return None

    async def _stream(
        self,
        track: Track,
        vc: discord.VoiceClient,
        start: float,
        timings: StartTimings | None = None,
        warm: WarmFFmpeg | None = None,
    ) -> PacketAudio | None:
        """Stream ``track``: straight from its URL when its format allows, else (or if that fails
        for any reason) through a yt-dlp process."""
        bitrate = self._bitrate(vc)
        refused = False
        # A fast-client URL that is refused is looked up again with the default clients; that
        # lookup starts at the first refusal, while the stream still retries.
        fast = (
            uses_fast_clients()
            and not track.plain
            and not track.default_clients
            and is_fast_url((track.info or {}).get("url"))
        )
        loop = asyncio.get_running_loop()
        head_start: list[asyncio.Future] = []

        def on_refused() -> None:  # on the network thread
            loop.call_soon_threadsafe(
                lambda: head_start or head_start.append(track.start_default_lookup())
            )

        for attempt in (1, 2):  # the second one only after a refused URL was looked up again
            if not direct_kind(track.info):
                break
            problem: object = "no audio"
            refused, status = False, None
            try:
                for native in (True, False):  # a source that isn't playable natively: FFmpeg
                    source = await asyncio.to_thread(
                        direct_source,
                        track,
                        bitrate=bitrate,
                        start=start,
                        filters=self.filters,
                        warm=warm if attempt == 1 else None,
                        native=native,
                        on_refused=on_refused if fast and attempt == 1 else None,
                    )
                    if timings is not None:
                        timings.mark("stream")
                        timings.wait = max(timings.wait, getattr(source, "wait", 0.0))
                    ready = await self._buffered(source)
                    if timings is not None:
                        waited = getattr(getattr(source, "http", None), "waited", 0.0)
                        timings.waited = max(timings.waited, waited)
                    if ready:
                        if timings is not None:
                            timings.mark("first audio")
                        return source
                    if not getattr(source, "unsupported", False):
                        break
                error = getattr(getattr(source, "http", None), "error", None)
                problem = error or problem
                status = getattr(error, "status", None)
                refused = status in (401, 403, 404, 410)
            except Exception as e:
                problem = e
                status = getattr(e, "status", None)
                refused = status in (401, 403, 404, 410)
            log.warning("Direct stream of %r failed (%s)", track.title, problem)
            if timings is not None:
                timings.mark("direct failed")
            if not refused or attempt == 2:
                break
            # A refused URL: look the track up again with yt-dlp's default clients (a different
            # client gives a different URL), don't reuse the refused one.
            url = (track.info or {}).get("url")
            if (
                status in (401, 403)
                and not (track.plain or track.default_clients or fast_refused())
                and (url_client(url) is None or is_fast_url(url))
            ):
                note_fast_refused()  # the next tracks skip the client that is refused now
            try:
                if fast and status in (401, 403):
                    await track.use_default_clients()
                elif track.plain:
                    track.invalidate()
                    await track.resolve()
                else:
                    track.invalidate()
                    await track.retry_plain()
            except Exception as e:
                log.warning("Looking %r up again failed: %s", track.title, e)
                break
            if timings is not None:
                timings.mark("lookup")
        log.info("Using yt-dlp for %r", track.title)
        source = await asyncio.to_thread(
            YTDLPAudio,
            track.source_url or track.query,
            info=None if refused else track.info,  # refused URLs: let yt-dlp extract its own
            plain=track.plain or refused,  # it extracts by itself: not with the refused client
            copy=track.acodec == "opus",
            bitrate=bitrate,
            start=start,
            filters=self.filters,
        )
        if timings is not None:
            timings.mark("stream")
        if not await self._buffered(source):
            log.warning("yt-dlp gave no audio for %r: %s", track.title, source.last_error or "?")
            return None
        if timings is not None:
            timings.mark("first audio")
        return source

    @staticmethod
    def _bitrate(vc: discord.VoiceClient) -> int:
        return channel_bitrate(vc.channel)

    async def _file_source(
        self, track: Track, vc: discord.VoiceClient, start: float
    ) -> PacketAudio | None:
        """A source reading the cached file of ``track`` (FFmpeg starts off the loop)."""
        path = self.cache.path(track)
        if path is None:
            return None
        return await asyncio.to_thread(
            open_file_source,
            path,
            copy=track.acodec == "opus",
            bitrate=self._bitrate(vc),
            start=start,
            filters=self.filters,
            native=native_ok(track, self.filters),
        )

    @staticmethod
    async def _buffered(source: PacketAudio) -> bool:
        """Fill the buffer first so the first packets aren't late (PREBUFFER_PACKETS)."""
        try:
            ready = await asyncio.to_thread(source.prebuffer)
        except BaseException:  # cancelled: don't wait for the clean-up here
            threading.Thread(target=source.cleanup, daemon=True).start()
            raise
        if not ready:  # stopping FFmpeg takes a moment: not on the event loop
            await asyncio.to_thread(source.cleanup)
        return ready

    async def _open_loading(self, track: Track, vc: discord.VoiceClient) -> PacketAudio | None:
        """:meth:`_open`, with the "Loading…" message being posted at the same time."""
        loading = None
        if self.cache.path(track) is None:  # a cached track starts without "Loading…"
            loading = asyncio.create_task(self._show_loading(track), name="loading")
        try:
            return await self._open(track, vc)
        finally:
            if loading is not None:  # the panel replaces that message: it has to exist by then
                for result in await asyncio.gather(loading, return_exceptions=True):
                    if isinstance(result, Exception):
                        log.warning("Couldn't show the loading message: %r", result)

    async def _loop(self) -> None:
        while not self._closed:
            self._next.clear()
            await self._music_ok.wait()  # parked while the radio plays; the queue is kept
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    track = await self.queue.get()
            except TimeoutError:
                if self.radio_on:  # the radio started while the loop was waiting
                    continue
                await self._say("The queue is empty — leaving the channel.")
                await self.destroy()
                return
            if self.radio_on:
                self.queue.put_front(track)
                continue

            vc = self.guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                await self.destroy()
                return

            # Draw what follows this track now, before it even opens: the next one is then
            # known (also if this one fails) and can be prepared while this one plays.
            keep_order, self._keep_order = self._keep_order, False
            if not keep_order:
                self._pick_next()

            try:
                source = await self._open_loading(track, vc)
            except YouTubeBlockedError as e:
                # A direct YouTube link while YouTube is on hold. Tell the channel once per
                # block window; the other queued YouTube tracks are skipped silently.
                until = youtube_blocked_until()
                if track.status_message or until != self._blocked_notice:
                    self._blocked_notice = until
                    await self._announce(track, f"{e}", None)
                continue
            except YouTubeSignInError as e:  # only this video; the queue plays on
                await self._announce(track, f"{e}", None)
                continue
            except SourceError as e:
                await self._announce(track, f"{e} Skipping.", None)
                continue
            except Exception:
                log.exception("Failed to prepare %s", track.query)
                await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                continue
            if source is None:
                log.error("No audio arrived for %s", track.query)
                await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                continue

            if self.radio_on:  # the radio took the voice client while the track was loading
                await asyncio.to_thread(source.cleanup)
                self.queue.put_front(track)
                continue
            self.current, self._source = track, source
            try:
                vc.play(source, after=self._after)
            except discord.ClientException as e:
                log.error("vc.play failed: %s", e)
                await asyncio.to_thread(source.cleanup)
                self.current = self._source = None
                if track.status_message:
                    await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                continue

            self._plan()  # download what is next, prefetch its lookup
            await self._show_panel(track)
            await self._next.wait()
            self._retire_panel("FINISHED")  # while the position is still known
            self.current = self._source = None
            if self._keep_history:
                self.history.append(track)
            self._keep_history = True

    def skip(self) -> Track | None:
        vc = self.guild.voice_client
        skipped = self.current
        if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
            vc.stop()  # triggers _after -> the loop starts the next track (from its file)
        return skipped

    def is_paused(self) -> bool:
        vc = self.guild.voice_client
        if self.radio_on:
            return isinstance(vc, discord.VoiceClient) and vc.is_paused()
        return self.current is not None and isinstance(vc, discord.VoiceClient) and vc.is_paused()

    async def pause(self) -> bool:
        """Pause playback; False if nothing is playing (or it is paused already)."""
        vc = self.guild.voice_client
        if self.radio_on:
            return await self.radio.pause()
        if self.current is None or not isinstance(vc, discord.VoiceClient) or not vc.is_playing():
            return False
        vc.pause()
        await self._refresh_panel()
        return True

    async def resume(self) -> bool:
        """Resume playback; False if it isn't paused."""
        vc = self.guild.voice_client
        if self.radio_on:
            return await self.radio.resume()
        if self.current is None or not isinstance(vc, discord.VoiceClient) or not vc.is_paused():
            return False
        vc.resume()
        await self._refresh_panel()
        return True

    async def restart_current(self, at_seconds: float = 0.0) -> bool:
        """Play the current track again from ``at_seconds`` without touching queue or history.

        Instant from the cached file; otherwise yt-dlp streams the track again and FFmpeg skips
        ahead. Returns False if nothing could be switched.
        """
        async with self._swap_lock:
            track, vc = self.current, self.guild.voice_client
            if track is None or not isinstance(vc, discord.VoiceClient):
                return False
            if not (vc.is_playing() or vc.is_paused()):
                return False
            if track.duration:
                at_seconds = min(at_seconds, max(track.duration - 1, 0))
            try:
                source = await self._open(track, vc, max(at_seconds, 0.0))
            except Exception as e:
                log.warning("Couldn't restart %r at %ss: %s", track.title, at_seconds, e)
                return False
            if source is None:
                return False
            paused = vc.is_paused()
            if self.current is not track or not (vc.is_playing() or paused):
                await asyncio.to_thread(source.cleanup)  # the track ended or was skipped
                return False
            old = self._source
            try:
                vc.source = source  # note: the voice client resumes playback when swapping
            except (ValueError, TypeError) as e:
                log.warning("Couldn't swap the audio source: %s", e)
                await asyncio.to_thread(source.cleanup)
                return False
            if paused:
                vc.pause()
            self._source = source
            if old is not None:
                await asyncio.to_thread(old.cleanup)
            self._plan()
            await self._refresh_panel()  # the position jumped
            return True

    async def set_filters(self, filters: FilterSet) -> None:
        """Change the audio filters: the panel shows them now, the audio follows shortly.

        Changes arriving within FILTER_DEBOUNCE of each other are applied together: the playing
        track restarts at its current position with the new chain, and the pre-opened next track
        is opened again.
        """
        if filters == self.filters:
            return
        self.filters = filters
        self._filter_dirty = True
        if self._filter_task is None or self._filter_task.done():
            self._filter_task = asyncio.create_task(
                self._apply_filters(), name=f"filters-{self.guild.id}"
            )
        await self._refresh_panel()

    async def _apply_filters(self) -> None:
        while True:
            while self._filter_dirty:
                self._filter_dirty = False
                await asyncio.sleep(FILTER_DEBOUNCE)
            if self._closed:
                return
            self._drop_armed()  # re-armed with the new chain by _plan
            if self.radio_on:
                await self.radio.restart_stream()
            elif self.current is not None:
                await self.restart_current(self.position)
            self._plan()
            if not self._filter_dirty:
                return

    async def previous(self) -> PreviousResult:
        """Go back: restart the current track if it has played a while, else the one before it.

        With nothing earlier to go back to the current track restarts from 0 (``no_previous``).
        """
        track, vc = self.current, self.guild.voice_client
        if track is None or not isinstance(vc, discord.VoiceClient):
            return PreviousResult("none", None)
        if self.position > PREVIOUS_RESTART_AFTER or not self.history:
            status = "restarted" if self.position > PREVIOUS_RESTART_AFTER else "no_previous"
            if not await self.restart_current(0.0):
                return PreviousResult("failed", track)
            return PreviousResult(status, track)
        earlier = self.history.pop()
        self.queue.put_front(track)  # it plays again after the earlier one
        self.queue.put_front(earlier)
        self._keep_history = False  # `track` is not "played" yet: it goes back to the queue
        self._keep_order = True  # ... and follows `earlier`, shuffle or not
        vc.stop()
        return PreviousResult("back", earlier)

    # ------------------------------------------------------------------ radio

    def get_radio(self) -> RadioSession:
        if self.radio is None:
            from .radio import RadioSession  # radio.py builds on this module

            self.radio = RadioSession(self)
        return self.radio

    async def enter_radio(self) -> None:
        """Hand the voice client to the radio: the playing track stops, the queue is kept."""
        radio = self.get_radio()
        self._drop_armed()
        if self.panel is not None:
            self._retire_panel("FINISHED")
        self._music_ok.clear()
        radio.running = True
        vc = self.guild.voice_client
        if self.current is not None and isinstance(vc, discord.VoiceClient):
            vc.stop()
            for _ in range(60):  # the loop notices the end and clears `current`
                if self.current is None:
                    break
                await asyncio.sleep(0.05)

    async def exit_radio(self, status: str = "STOPPED") -> None:
        """Turn the radio off; the queue is played again."""
        radio = self.radio
        if radio is None or not radio.running:
            return
        self._retire_panel(status)  # while the elapsed time is still known
        await radio.stop()
        self._music_ok.set()

    async def destroy(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.radio is not None:
            self._retire_panel("STOPPED")
            await self.radio.stop()
            self._music_ok.set()
        if self._filter_task is not None and self._filter_task is not asyncio.current_task():
            self._filter_task.cancel()
        self.bot.players.pop(self.guild.id, None)
        self.clear()
        self._retire_panel("STOPPED")
        if self._panel_tasks:
            await asyncio.gather(*self._panel_tasks, return_exceptions=True)
        vc = self.guild.voice_client
        if vc is not None:
            await vc.disconnect(force=True)
        await self._stop_background()  # also deletes the cached audio
        if asyncio.current_task() is not self.task:
            self.task.cancel()
