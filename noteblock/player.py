"""Per-server queue and playback loop."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING

import discord

from .sources import (
    SourceError,
    Track,
    YouTubeBlockedError,
    private_cookie_copy,
    youtube_blocked_until,
    ytdlp_cli_args,
)

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger(__name__)

IDLE_TIMEOUT = 5 * 60  # leave the voice channel after this many seconds with an empty queue
EMBED_COLOR = 0x8B5A3C  # note block brown
MIN_BITRATE, MAX_BITRATE = 64, 256  # kbps bounds for re-encoding to the voice channel's bitrate
# discord.py's player thread starts its 20 ms clock at the first read(). If the first packets
# arrive late it sends a burst to catch up and clients drop the start of the track, so collect
# about a second of audio before playing and keep a read-ahead buffer filled afterwards.
PREBUFFER_PACKETS = 50  # ~1 s of 20 ms Opus packets
READAHEAD_PACKETS = 100  # ~2 s; the most the reader thread runs ahead of the player
PREBUFFER_TIMEOUT = 20  # seconds to wait for the pre-buffer before playing what has arrived
# Gapless playback: this many seconds before the current track ends, the next one's audio source
# is created and pre-buffered, so it can start the moment the current one is over.
PRESTART_SECONDS = 20
PREPARED_MAX_AGE = 120  # a pre-started source idle for longer (e.g. paused) is rebuilt instead


class YTDLPAudio(discord.FFmpegOpusAudio):
    """Opus audio that yt-dlp downloads and pipes into FFmpeg.

    YouTube rejects stream URLs fetched by anything but yt-dlp, so yt-dlp does the downloading.
    ``cleanup()`` also reaps the yt-dlp process so skipping/stopping never leaves orphans.

    With ``info`` (the info dict yt-dlp already extracted) yt-dlp downloads straight from it
    instead of extracting ``page_url`` a second time.

    With ``copy`` (the source is already Opus) FFmpeg only remuxes the stream into Ogg, which
    avoids a lossy second encode; otherwise it encodes to Opus at ``bitrate`` kbps.

    Call :meth:`prebuffer` before handing the source to the voice client.
    """

    def __init__(
        self, page_url: str, *, info: dict | None = None, copy: bool, bitrate: int
    ) -> None:
        self._closing = threading.Event()
        self._packets = 0  # non-empty packets read ahead so far
        self._ready = threading.Event()  # pre-buffer filled (or the stream ended)
        self._buffer: queue.Queue[bytes] = queue.Queue(READAHEAD_PACKETS)
        self._reader: threading.Thread | None = None
        # With "-o -" yt-dlp still writes fragment files (DASH/HLS) into its working directory,
        # so give every process its own scratch directory and delete it on cleanup.
        self._workdir: str | None = tempfile.mkdtemp(prefix="noteblock-")
        self._ytdlp: subprocess.Popen | None = None
        try:
            self._ytdlp = self._spawn(page_url, info)
            super().__init__(
                self._ytdlp.stdout,
                pipe=True,
                codec="copy" if copy else None,  # discord.py: anything but copy/opus -> libopus
                bitrate=bitrate,
                before_options="-nostdin",
                options="-vn",
            )
        except BaseException:
            self._stop_ytdlp()
            raise

    def _spawn(self, page_url: str, info: dict | None) -> subprocess.Popen:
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
            cookies = private_cookie_copy(self._workdir)  # never the shared file (see its docs)
        return subprocess.Popen(
            [sys.executable, "-m", "yt_dlp", *ytdlp_cli_args(cookies), *target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # never PIPE it undrained: a full pipe would stall yt-dlp
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=self._workdir,
        )

    def prebuffer(self) -> bool:
        """Block until about a second of audio is buffered; False if the stream gave nothing.

        Starts a thread that keeps reading packets ahead of the player. Run it off the event loop.
        """
        if self._reader is None:
            self._reader = threading.Thread(
                target=self._read_ahead, daemon=True, name=f"noteblock-readahead:{id(self):#x}"
            )
            self._reader.start()
        self._ready.wait(PREBUFFER_TIMEOUT)
        return self._packets > 0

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
            while not self._closing.is_set():
                data = super().read()
                self._packets += bool(data)
                if not self._put(data) or not data:  # b"" (end of stream) is queued as well
                    return
                if self._buffer.qsize() >= PREBUFFER_PACKETS:
                    self._ready.set()
        except Exception as e:  # e.g. the pipe broke while reading
            log.warning("Audio read-ahead failed: %s", e)
            if self._current_error is None:
                self._current_error = e
            self._put(b"")
        finally:
            self._ready.set()

    def read(self) -> bytes:
        if self._reader is None:
            return super().read()
        while True:
            try:
                return self._buffer.get(timeout=0.5)
            except queue.Empty:
                if self._closing.is_set() or (not self._reader.is_alive() and self._buffer.empty()):
                    return b""

    def _stop_ytdlp(self) -> None:
        proc, self._ytdlp = getattr(self, "_ytdlp", None), None
        if proc is not None:
            try:
                if sys.platform == "win32":
                    # A venv's python.exe is a launcher that runs the real interpreter as a child,
                    # so kill the whole tree or the child lingers (holding the scratch dir).
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        timeout=10,
                        check=False,
                    )
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                log.warning("Couldn't stop yt-dlp process %s", proc.pid)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        workdir, self._workdir = getattr(self, "_workdir", None), None
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)

    def cleanup(self) -> None:
        self._closing.set()
        super().cleanup()  # kills FFmpeg, which ends the read-ahead thread's pipe read
        self._stop_ytdlp()
        reader = getattr(self, "_reader", None)
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2)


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


class GuildPlayer:
    def __init__(
        self, bot: NoteBlock, guild: discord.Guild, channel: discord.abc.Messageable
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.channel = channel
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.current: Track | None = None
        self._next = asyncio.Event()
        self._closed = False
        self._blocked_notice = 0.0  # youtube_blocked_until() value the channel was told about
        self._started_at = 0.0  # time.monotonic() when the current track started playing
        # Look-ahead: the queue's head is resolved in the background while a track plays, and
        # shortly before the track ends its audio source is created and pre-buffered.
        self._prefetch_track: Track | None = None
        self._prefetch_task: asyncio.Task | None = None
        self._prepare_track: Track | None = None  # head that is being / has been prepared
        self._prepare_task: asyncio.Task | None = None
        self._prepared: YTDLPAudio | None = None  # its source, once pre-buffered (at most one)
        self._prepared_at = 0.0
        self._watch_task: asyncio.Task | None = None
        self.task = asyncio.create_task(self._loop(), name=f"player-{guild.id}")

    @property
    def upcoming(self) -> list[Track]:
        return list(self.queue._queue)  # read-only peek at the pending tracks

    def _head(self) -> Track | None:
        return self.queue._queue[0] if self.queue._queue else None

    def add(self, track: Track) -> None:
        self.queue.put_nowait(track)
        self._plan()

    async def _say(self, content: str | None = None, *, embed: discord.Embed | None = None):
        try:
            await self.channel.send(content, embed=embed, suppress_embeds=embed is None)
        except discord.HTTPException:
            log.warning("Can't send messages in %s", self.channel)

    def _after(self, error: Exception | None) -> None:
        if error:
            log.error("Playback error in guild %s: %s", self.guild.id, error)
        self.bot.loop.call_soon_threadsafe(self._next.set)

    def clear(self) -> int:
        """Drop all upcoming tracks (the current one keeps playing); returns how many."""
        removed = 0
        while not self.queue.empty():
            self.queue.get_nowait()
            removed += 1
        self._plan()
        return removed

    # ------------------------------------------------------------------ look-ahead

    def _plan(self) -> None:
        """React to the queue's head (or the playback position) having changed. Idempotent."""
        head = self._head()
        if self._prepare_track is not None and self._prepare_track is not head:
            self._drop_prepared()  # that track is gone (cleared) or no longer next
        if self._closed or self.current is None or head is None:
            return
        if self._prefetch_track is not head:  # one attempt per track; playback retries on failure
            if self._prefetch_task is not None:
                self._prefetch_task.cancel()  # only stops waiting: the lookup itself carries on
            self._prefetch_track = head
            if not head.fresh:
                self._prefetch_task = asyncio.create_task(self._prefetch(head))
        if self._prepare_track is None and self._prestart_due():
            self._prepare_track = head
            self._prepare_task = asyncio.create_task(self._prepare(head))

    def _prestart_due(self) -> bool:
        track = self.current
        if track is None or not track.duration:  # unknown length: no pre-start
            return False
        return track.duration - (time.monotonic() - self._started_at) <= PRESTART_SECONDS

    async def _prefetch(self, track: Track) -> None:
        try:
            await track.resolve()
        except Exception as e:  # playback retries it when the track's turn comes
            log.debug("Prefetch of %s failed: %s", track.query, e)

    async def _watch(self, track: Track) -> None:
        """Wake up when the playing track is about to end and pre-start the next one."""
        if not track.duration:
            return
        delay = track.duration - PRESTART_SECONDS - (time.monotonic() - self._started_at)
        if delay > 0:
            await asyncio.sleep(delay)
        if self.current is track:
            self._plan()

    async def _prepare(self, track: Track) -> None:
        """Create and pre-buffer ``track``'s source ahead of its turn (see ``_take_prepared``)."""
        vc = self.guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            return
        source = None
        try:
            await track.resolve()
            source = self._source(track, vc)
            ready = await asyncio.to_thread(source.prebuffer)
        except asyncio.CancelledError:
            if source is not None:
                source.cleanup()
            raise
        except Exception as e:  # playback retries it when the track's turn comes
            log.debug("Pre-start of %s failed: %s", track.query, e)
            if source is not None:
                source.cleanup()
            return
        if not ready or self._closed or self._prepare_track is not track:
            source.cleanup()
            return
        self._prepared, self._prepared_at = source, time.monotonic()

    def _drop_prepared(self) -> None:
        """Forget the pre-started track: stop its task and kill its yt-dlp/FFmpeg processes."""
        task, self._prepare_task = self._prepare_task, None
        if task is not None and not task.done():
            task.cancel()  # _prepare cleans up the source it is holding
        source, self._prepared = self._prepared, None
        self._prepare_track = None
        if source is not None:
            source.cleanup()

    async def _take_prepared(self, track: Track) -> YTDLPAudio | None:
        """The pre-buffered source for ``track`` if there is a usable one, else None."""
        if self._prepare_track is not track:
            self._drop_prepared()
            return None
        task = self._prepare_task
        if task is not None and not task.done():
            await asyncio.wait({task})  # it started already: finishing is quicker than redoing it
        source, self._prepared = self._prepared, None
        self._prepare_track = self._prepare_task = None
        if source is not None and time.monotonic() - self._prepared_at > PREPARED_MAX_AGE:
            source.cleanup()
            return None
        return source

    async def _stop_background(self) -> None:
        tasks = [t for t in (self._prefetch_task, self._prepare_task, self._watch_task) if t]
        self._drop_prepared()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
        self, track: Track, content: str | None, embed: discord.Embed | None
    ) -> None:
        """Replace the track's "Loading…" reply with ``content``/``embed``, else send them."""
        message, track.status_message = track.status_message, None
        if message is not None:
            try:
                await message.edit(content=content, embed=embed)
                return
            except discord.HTTPException as e:  # deleted, or the interaction token expired
                log.info("Can't edit the status message: %s", e)
        await self._say(content, embed=embed)

    @staticmethod
    def _source(track: Track, vc: discord.VoiceClient) -> YTDLPAudio:
        bitrate = min(max(vc.channel.bitrate // 1000, MIN_BITRATE), MAX_BITRATE)
        return YTDLPAudio(
            track.source_url or track.query,
            info=track.info,
            copy=track.acodec == "opus",
            bitrate=bitrate,
        )

    async def _loop(self) -> None:
        while not self._closed:
            self._next.clear()
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    track = await self.queue.get()
            except TimeoutError:
                await self._say("The queue is empty — leaving the channel.")
                await self.destroy()
                return

            vc = self.guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                await self.destroy()
                return

            # A pre-started track skips the "Loading…" step: its source is ready already.
            source = await self._take_prepared(track)
            if source is None:
                try:
                    await self._set_status(track, loading_text(track))
                    await track.resolve()
                    source = self._source(track, vc)
                except YouTubeBlockedError as e:
                    # A direct YouTube link while YouTube is on hold. Tell the channel once per
                    # block window; the other queued YouTube tracks are skipped silently.
                    until = youtube_blocked_until()
                    if track.status_message or until != self._blocked_notice:
                        self._blocked_notice = until
                        await self._announce(track, f"{e}", None)
                    continue
                except SourceError as e:
                    await self._announce(track, f"{e} Skipping.", None)
                    continue
                except Exception:
                    log.exception("Failed to prepare %s", track.query)
                    await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                    continue

                try:
                    # Fill the buffer first so the first packets aren't late (PREBUFFER_PACKETS).
                    ready = await asyncio.to_thread(source.prebuffer)
                except BaseException:
                    source.cleanup()
                    raise
                if not ready:
                    source.cleanup()
                    log.error("No audio arrived for %s", track.query)
                    await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                    continue

            self.current = track
            try:
                vc.play(source, after=self._after)
            except discord.ClientException as e:
                log.error("vc.play failed: %s", e)
                source.cleanup()
                self.current = None
                if track.status_message:
                    await self._announce(track, f"Couldn't play “{track.title}”. Skipping.", None)
                continue

            self._started_at = time.monotonic()
            self._watch_task = asyncio.create_task(
                self._watch(track), name=f"watch-{self.guild.id}"
            )
            self._plan()  # prefetch what is next
            await self._announce(track, None, self.now_playing_embed())
            await self._next.wait()
            self.current = None
            self._watch_task.cancel()

    def now_playing_embed(self) -> discord.Embed:
        track = self.current
        embed = discord.Embed(title="Now playing", color=EMBED_COLOR)
        if track is None:
            embed.description = "Nothing is playing."
            return embed
        embed.description = track_link(track)
        embed.add_field(name="Duration", value=fmt_duration(track.duration))
        if track.requester:
            embed.add_field(name="Requested by", value=track.requester)
        if self.queue.qsize():
            embed.add_field(name="In queue", value=str(self.queue.qsize()))
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        return embed

    def skip(self) -> Track | None:
        vc = self.guild.voice_client
        skipped = self.current
        if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
            vc.stop()  # triggers _after -> next track
        return skipped

    async def destroy(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.bot.players.pop(self.guild.id, None)
        self.clear()
        await self._stop_background()
        vc = self.guild.voice_client
        if vc is not None:
            await vc.disconnect(force=True)
        if asyncio.current_task() is not self.task:
            self.task.cancel()
