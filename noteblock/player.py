"""Per-server queue and playback loop."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING

import discord

from .sources import SourceError, Track, ytdlp_cli_args

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger(__name__)

IDLE_TIMEOUT = 5 * 60  # leave the voice channel after this many seconds with an empty queue
EMBED_COLOR = 0x8B5A3C  # note block brown
MIN_BITRATE, MAX_BITRATE = 64, 256  # kbps bounds for re-encoding to the voice channel's bitrate


class YTDLPAudio(discord.FFmpegOpusAudio):
    """Opus audio that yt-dlp downloads and pipes into FFmpeg.

    YouTube rejects stream URLs fetched by anything but yt-dlp, so yt-dlp does the downloading.
    ``cleanup()`` also reaps the yt-dlp process so skipping/stopping never leaves orphans.

    With ``copy`` (the source is already Opus) FFmpeg only remuxes the stream into Ogg, which
    avoids a lossy second encode; otherwise it encodes to Opus at ``bitrate`` kbps.
    """

    def __init__(self, page_url: str, *, copy: bool, bitrate: int) -> None:
        # With "-o -" yt-dlp still writes fragment files (DASH/HLS) into its working directory,
        # so give every process its own scratch directory and delete it on cleanup.
        self._workdir: str | None = tempfile.mkdtemp(prefix="noteblock-")
        self._ytdlp: subprocess.Popen | None = None
        try:
            self._ytdlp = self._spawn(page_url)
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

    def _spawn(self, page_url: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-m", "yt_dlp", *ytdlp_cli_args(), page_url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # never PIPE it undrained: a full pipe would stall yt-dlp
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=self._workdir,
        )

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
        super().cleanup()
        self._stop_ytdlp()


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "—"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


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
        self.task = asyncio.create_task(self._loop(), name=f"player-{guild.id}")

    @property
    def upcoming(self) -> list[Track]:
        return list(self.queue._queue)  # read-only peek at the pending tracks

    def add(self, track: Track) -> None:
        self.queue.put_nowait(track)

    async def _say(self, content: str | None = None, *, embed: discord.Embed | None = None):
        try:
            await self.channel.send(content, embed=embed)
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
        return removed

    @staticmethod
    def _source(track: Track, vc: discord.VoiceClient) -> YTDLPAudio:
        bitrate = min(max(vc.channel.bitrate // 1000, MIN_BITRATE), MAX_BITRATE)
        return YTDLPAudio(
            track.source_url or track.query, copy=track.acodec == "opus", bitrate=bitrate
        )

    async def _loop(self) -> None:
        while not self._closed:
            self._next.clear()
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    track = await self.queue.get()
            except TimeoutError:
                await self._say("💤 The queue is empty — leaving the channel.")
                await self.destroy()
                return

            vc = self.guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                await self.destroy()
                return

            try:
                await track.resolve()
                source = self._source(track, vc)
            except SourceError as e:
                await self._say(f"⚠️ {e} Skipping.")
                continue
            except Exception:
                log.exception("Failed to prepare %s", track.query)
                await self._say(f"⚠️ Couldn't play “{track.title}”. Skipping.")
                continue

            self.current = track
            try:
                vc.play(source, after=self._after)
            except discord.ClientException as e:
                log.error("vc.play failed: %s", e)
                self.current = None
                continue

            await self._say(embed=self.now_playing_embed())
            await self._next.wait()
            self.current = None

    def now_playing_embed(self) -> discord.Embed:
        track = self.current
        embed = discord.Embed(title="🎵 Now playing", color=EMBED_COLOR)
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
        vc = self.guild.voice_client
        if vc is not None:
            await vc.disconnect(force=True)
        if asyncio.current_task() is not self.task:
            self.task.cancel()
