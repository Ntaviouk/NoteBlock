"""Per-server cache of whole audio files, so next / previous / seek start instantly.

A server's :class:`TrackCache` keeps the audio of the tracks around the one that is playing in a
temp directory: the one that just finished (``previous``), the playing one (for seeking) and the
next one. Tracks are downloaded one at a time by ``python -m yt_dlp --load-info-json`` (so the
extraction that resolved the track is not repeated) and keep their original container and codec.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from .sources import ytdlp_cli_args

if TYPE_CHECKING:
    from .sources import Track

log = logging.getLogger(__name__)

# Megabytes of audio kept in the cache at most, over all servers; 0 turns the cache off.
try:
    CACHE_LIMIT = max(int(os.getenv("AUDIO_CACHE_MB", "200")), 0) * 1024 * 1024
except ValueError:
    CACHE_LIMIT = 200 * 1024 * 1024
MAX_TRACK_BYTES = 80 * 1024 * 1024  # longer recordings (podcasts, mixes) are streamed instead
DOWNLOAD_TIMEOUT = 15 * 60  # seconds a single download may take
ROOT = os.path.join(tempfile.gettempdir(), "noteblock-cache")

# Only one download runs at a time (a phone has little bandwidth and CPU to spare).
_DOWNLOAD_LOCK = threading.Lock()


def stop_process(proc: subprocess.Popen) -> None:
    """Kill ``proc`` (and, on Windows, the interpreter a venv launcher started) and reap it."""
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
        log.warning("Couldn't stop process %s", proc.pid)


def wipe_all() -> None:
    """Delete every cached file (stale leftovers of an earlier run); call it at startup."""
    shutil.rmtree(ROOT, ignore_errors=True)


def _dir_size(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(base, name))
    return total


def _estimated_size(track: Track) -> int | None:
    info = track.info or {}
    size = info.get("filesize") or info.get("filesize_approx")
    if not size and track.duration and track.abr:
        size = track.duration * track.abr * 1000 / 8
    return int(size) if size else None


def _download_blocking(track: Track, directory: str, cancelled: threading.Event) -> str | None:
    """Download ``track`` into ``directory``; the path of the finished file, None on failure.

    yt-dlp writes ``<uid>.*.dl/out.<ext>.part`` and renames it when it is complete; the file is then
    moved to ``<uid>.<ext>``, so a file with that name is always whole.
    """
    work = None
    proc: subprocess.Popen | None = None
    try:
        work = tempfile.mkdtemp(prefix=f"{track.uid}.", suffix=".dl", dir=directory)
        while not _DOWNLOAD_LOCK.acquire(timeout=0.2):
            if cancelled.is_set():
                return None
        try:
            if cancelled.is_set():
                return None
            info_file = os.path.join(work, "info.json")
            with open(info_file, "w", encoding="utf-8") as f:
                json.dump(track.info, f)  # pre-signed URLs: no cookies needed
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "yt_dlp",
                    *ytdlp_cli_args(to_file=True, plain=track.plain),
                    *("-o", "out.%(ext)s"),
                    *("--load-info-json", info_file),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                cwd=work,
            )
            waited = 0.0
            while True:
                try:
                    proc.wait(0.2)
                    break
                except subprocess.TimeoutExpired:
                    waited += 0.2
                    if cancelled.is_set() or waited > DOWNLOAD_TIMEOUT:
                        return None
            if proc.returncode != 0:
                log.warning("Caching %r failed (yt-dlp exit code %s)", track.title, proc.returncode)
                return None
            for name in os.listdir(work):
                stem, ext = os.path.splitext(name)
                if stem == "out" and ext not in (".part", ".ytdl", ""):
                    final = os.path.join(directory, f"{track.uid}{ext}")
                    os.replace(os.path.join(work, name), final)
                    return final
            log.warning("Caching %r produced no file", track.title)
            return None
        finally:
            if proc is not None and proc.poll() is None:
                stop_process(proc)
            _DOWNLOAD_LOCK.release()
    except (OSError, TypeError, ValueError) as e:
        log.warning("Caching %r failed: %s", track.title, e)
        return None
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


class TrackCache:
    """Audio files of the tracks around the playing one, for one server."""

    def __init__(self, guild_id: int, on_change: Callable[[], None] | None = None) -> None:
        self._on_change = on_change  # called when a download finishes
        self.dir = os.path.join(ROOT, str(guild_id))
        self._files: dict[str, str] = {}  # Track.uid -> finished file
        self._failed: set[str] = set()  # downloads that failed; not retried while still wanted
        self._wanted: list[Track] = []
        self._active: str | None = None  # uid being downloaded
        self._worker: asyncio.Task | None = None
        self._closed = False

    @property
    def enabled(self) -> bool:
        return CACHE_LIMIT > 0

    def path(self, track: Track) -> str | None:
        """The finished audio file of ``track``, if it is cached."""
        path = self._files.get(track.uid)
        if path is not None and not os.path.exists(path):
            del self._files[track.uid]
            return None
        return path

    def sync(self, keep: Iterable[Track], want: Iterable[Track]) -> None:
        """Keep only the files of ``keep``; download the ``want`` tracks one after another.

        Cheap and idempotent: call it whenever the queue or the playing track changes.
        """
        if self._closed or not self.enabled:
            return
        keep_ids = {t.uid for t in keep}
        for uid in [u for u in self._files if u not in keep_ids]:
            with contextlib.suppress(OSError):
                os.remove(self._files[uid])
            del self._files[uid]
        self._failed &= keep_ids
        self._wanted = [t for t in want if t.uid in keep_ids]
        worker = self._worker
        if worker is not None and not worker.done():
            if worker is asyncio.current_task() or self._active in {t.uid for t in self._wanted}:
                return  # the worker rereads ``_wanted`` after every download
            worker.cancel()  # downloading something nobody needs any more
        if any(self._needs(t) for t in self._wanted):
            self._worker = asyncio.create_task(self._run(), name=f"cache-{self.dir}")

    def _needs(self, track: Track) -> bool:
        return track.uid not in self._files and track.uid not in self._failed

    async def _run(self) -> None:
        while not self._closed:
            track = next((t for t in self._wanted if self._needs(t)), None)
            if track is None:
                return
            self._active = track.uid
            try:
                path = await self._fetch(track)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Caching %r failed", track.title)
                path = None
            finally:
                self._active = None
            if path is None:
                self._failed.add(track.uid)
            elif self._closed or track.uid not in {t.uid for t in self._wanted}:
                with contextlib.suppress(OSError):
                    os.remove(path)
            else:
                self._files[track.uid] = path
                if self._on_change is not None:
                    self._on_change()

    async def _fetch(self, track: Track) -> str | None:
        try:
            await track.resolve()  # re-extracts if the stream URL went stale; shares lookups
        except Exception as e:
            log.debug("Caching %r: lookup failed: %s", track.title, e)
            return None
        if not track.info:
            return None
        size = _estimated_size(track)
        if size is not None and size > MAX_TRACK_BYTES:
            return None
        if _dir_size(ROOT) + (size or 0) > CACHE_LIMIT:
            log.info("Audio cache is full; not caching %r", track.title)
            return None
        os.makedirs(self.dir, exist_ok=True)
        cancelled = threading.Event()
        future = asyncio.ensure_future(
            asyncio.to_thread(_download_blocking, track, self.dir, cancelled)
        )
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled.set()  # the thread kills yt-dlp and removes its scratch directory
            await asyncio.wait({future})
            raise

    def discard(self, track: Track) -> None:
        """Forget ``track``'s file (it turned out to be unusable); it is not downloaded again."""
        path = self._files.pop(track.uid, None)
        self._failed.add(track.uid)
        if path is not None:
            with contextlib.suppress(OSError):
                os.remove(path)

    async def close(self) -> None:
        """Stop downloading and delete everything this server cached."""
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self._files.clear()
        for _ in range(5):  # on Windows a file FFmpeg is still reading can't be deleted yet
            shutil.rmtree(self.dir, ignore_errors=True)
            if not os.path.exists(self.dir):
                break
            await asyncio.sleep(0.3)
