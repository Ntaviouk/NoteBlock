"""Per-server cache of whole audio files, so next / previous / seek start instantly.

A server's :class:`TrackCache` keeps the audio of the tracks around the one that is playing: the
one that just finished (``previous``), the playing one (for seeking) and the next ones. Tracks are
downloaded one at a time, in this process from the stream URL the lookup found (see
``streaming.py``) or, when that is not possible, by ``python -m yt_dlp --load-info-json`` (so the
extraction that resolved the track is not repeated). They keep their original container and codec.

Finished files go to the persistent store (``audiostore.py``) when it can hold them, so a track
that was played once starts from disk later, also after a restart. Only when the store is off, or
the track has no usable id, a file lives in this server's temp directory and is deleted with it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from . import audiostore
from .sources import fast_refused, is_fast_url, note_fast_refused, ytdlp_cli_args
from .streaming import (
    HttpStream,
    StreamError,
    direct_kind,
    download_to_file,
    request_headers,
    start_delay,
)

if TYPE_CHECKING:
    from .sources import Track

log = logging.getLogger(__name__)

# Bytes of audio kept in the cache at most (AUDIO_CACHE_MB, default 500), over all servers and
# sessions; 0 turns the cache off.
CACHE_LIMIT = audiostore.LIMIT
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
    """Delete the temp files of an earlier run; call it at startup. The persistent store
    (``audiostore.py``) is not touched: it is meant to survive."""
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


_REFUSED = "refused"  # _download_direct: the server refused the URL (yt-dlp would be refused too)


def _download_direct(track: Track, work: str, cancelled: threading.Event) -> str | None:
    """Download ``track`` in this process (see ``streaming.py``); the file inside ``work``.

    None when its format needs yt-dlp or the download failed (the caller falls back to it).
    """
    info = track.info or {}
    if direct_kind(info) != "http":
        return None
    ext = re.sub(r"[^A-Za-z0-9]", "", str(info.get("ext") or "")) or "audio"
    size = info.get("filesize")
    started = time.monotonic()
    stream = HttpStream(
        info["url"],
        request_headers(info),
        not_before=time.time() + start_delay(info),
        size=size if isinstance(size, int) and size > 0 else None,
        eager=True,  # (the site's wait only matters if the first request is refused)
    )
    path = os.path.join(work, f"out.{ext}")
    try:
        written = download_to_file(stream, path + ".part", cancelled, DOWNLOAD_TIMEOUT)
    except (InterruptedError, StreamError, TimeoutError, OSError) as e:
        with contextlib.suppress(OSError):
            os.remove(path + ".part")  # yt-dlp would try to resume from it
        if isinstance(e, StreamError) and e.status in (401, 403, 404, 410):
            log.warning("Direct download of %r failed (%s)", track.title, e)
            return _REFUSED
        if not isinstance(e, InterruptedError):
            log.warning("Direct download of %r failed (%s); using yt-dlp", track.title, e)
        return None
    os.replace(path + ".part", path)
    log.debug(
        "Cached %r directly: %d bytes in %.1fs", track.title, written, time.monotonic() - started
    )
    return path


def tail_of(path: str) -> str:
    """The last few non-empty lines of a text file (yt-dlp's stderr), joined; "" if unreadable."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(f.tell() - 4096, 0))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return " | ".join(ln.strip() for ln in text.splitlines() if ln.strip())[-600:]


def _download_ytdlp(track: Track, work: str, cancelled: threading.Event) -> str | None:
    """Download ``track`` with a yt-dlp process (extraction is skipped: it gets the info)."""
    proc: subprocess.Popen | None = None
    try:
        info_file = os.path.join(work, "info.json")
        with open(info_file, "w", encoding="utf-8") as f:
            # pre-signed URLs; a cookie session's headers/cookies are part of the info
            json.dump(track.info, f)
        errors = open(os.path.join(work, "stderr.txt"), "wb")  # noqa: SIM115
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
            stderr=errors,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=work,
        )
        errors.close()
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
            log.warning(
                "Caching %r failed (yt-dlp exit code %s): %s",
                track.title,
                proc.returncode,
                tail_of(os.path.join(work, "stderr.txt")) or "no output",
            )
            return None
        for name in os.listdir(work):
            stem, ext = os.path.splitext(name)
            if stem == "out" and ext not in (".part", ".ytdl", ""):
                return os.path.join(work, name)
        log.warning("Caching %r produced no file", track.title)
        return None
    finally:
        if proc is not None and proc.poll() is None:
            stop_process(proc)


def track_key(track: Track) -> str | None:
    """The persistent store's key of ``track`` (known once its video is looked up)."""
    if track.store_key is None:
        track.store_key = audiostore.key_for_info(track.info)
    return track.store_key


def track_meta(track: Track) -> dict:
    """What the store remembers of ``track`` so a later /play can skip the lookup."""
    info = track.info or {}
    return {
        "title": info.get("title") or track.title,
        "duration": track.duration,
        "uploader": track.uploader,
        "artist": _plain(info.get("artist")) or track.artist,
        "name": _plain(info.get("track")) or track.name,
        "thumbnail": track.thumbnail,
        "webpage_url": info.get("webpage_url") or track.webpage_url or track.source_url,
        "acodec": track.acodec,
        "abr": track.abr,
        "ext": str(info.get("ext") or ""),
        "id": info.get("id"),
        "extractor_key": info.get("extractor_key"),
    }


def _plain(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _download_blocking(
    track: Track, directory: str, cancelled: threading.Event, key: str | None = None
) -> str | None:
    """Download ``track`` into ``directory``; the path of the finished file, None on failure.

    The audio is fetched in this process when its stream URL allows it, else (or if that fails)
    by yt-dlp. A scratch directory ``<uid>.*.dl`` holds the partial file; the finished file is then
    moved to ``<uid>.<ext>``, so a file with that name is always whole. With a ``key`` the scratch
    directory is inside the persistent store and the file is moved into it as ``key``.
    """
    work = None
    try:
        store = audiostore.STORE
        scratch = store.work_dir() if key is not None else directory
        work = tempfile.mkdtemp(prefix=f"{track.uid}.", suffix=".dl", dir=scratch)
        while not _DOWNLOAD_LOCK.acquire(timeout=0.2):
            if cancelled.is_set():
                return None
        try:
            if cancelled.is_set():
                return None
            found = _download_direct(track, work, cancelled)
            if found == _REFUSED:
                if is_fast_url((track.info or {}).get("url")):
                    note_fast_refused()
                return None
            if found is None and not cancelled.is_set():
                found = _download_ytdlp(track, work, cancelled)
            if found is None:
                return None
            if key is not None:
                aliases = [(alias, track.alias_meta) for alias in track.aliases]
                return store.add(key, found, track_meta(track), aliases)
            final = os.path.join(directory, f"{track.uid}{os.path.splitext(found)[1]}")
            os.replace(found, final)
            return final
        finally:
            _DOWNLOAD_LOCK.release()
    except (OSError, TypeError, ValueError) as e:
        log.warning("Caching %r failed: %s", track.title, e)
        return None
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


class TrackCache:
    """Audio files of the tracks around the playing one, for one server."""

    def __init__(
        self,
        guild_id: int,
        on_change: Callable[[], None] | None = None,
        wait_idle: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._on_change = on_change  # called when a download finishes
        self._wait_idle = wait_idle  # returns when nothing more urgent is going on (player.py)
        self.dir = os.path.join(ROOT, str(guild_id))
        self._files: dict[str, str] = {}  # Track.uid -> finished file
        self._failed: set[str] = set()  # downloads that failed; not retried while still wanted
        self._wanted: list[Track] = []
        self._active: str | None = None  # uid being downloaded
        self._key: str | None = None  # store key of the download in progress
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
            path = None
        if path is None and (stored := audiostore.STORE.path(track_key(track))):
            path = self._files[track.uid] = stored  # played before: the file is still there
        return path

    def sync(self, keep: Iterable[Track], want: Iterable[Track]) -> None:
        """Keep only the files of ``keep``; download the ``want`` tracks one after another.

        Cheap and idempotent: call it whenever the queue or the playing track changes.
        """
        if self._closed or not self.enabled:
            return
        keep = list(keep)
        keep_ids = {t.uid for t in keep}
        for uid in [u for u in self._files if u not in keep_ids]:
            path = self._files.pop(uid)
            if not audiostore.STORE.contains(path):  # store files stay, others are only ours
                with contextlib.suppress(OSError):
                    os.remove(path)
        audiostore.STORE.pin(self, {k for t in keep if (k := track_key(t))})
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
        return track.uid not in self._failed and self.path(track) is None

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
                if not audiostore.STORE.contains(path):  # a stored file is kept for next time
                    with contextlib.suppress(OSError):
                        os.remove(path)
            else:
                self._files[track.uid] = path
                if self._on_change is not None:
                    self._on_change()

    async def _fetch(self, track: Track) -> str | None:
        if self._wait_idle is not None:
            await self._wait_idle()  # a track that is about to play is opened first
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
        store = audiostore.STORE
        key = track_key(track)
        if key is not None and store.enabled:
            # room in the persistent store (evicts the least recently used files); else temp files
            if not await asyncio.to_thread(store.reserve, size or 10 * 1024 * 1024):
                log.info("Audio cache is full; not caching %r", track.title)
                return None
            self._key = key
        else:
            self._key = None
            if await asyncio.to_thread(_dir_size, ROOT) + (size or 0) > CACHE_LIMIT:
                log.info("Audio cache is full; not caching %r", track.title)
                return None
            os.makedirs(self.dir, exist_ok=True)
        for attempt in (1, 2):
            path = await self._download(track)
            if path is not None or attempt == 2:
                return path
            # A refused stream URL: one more try with a fresh lookup, by yt-dlp's default clients.
            log.info("Caching %r failed; looking it up again", track.title)
            try:
                if fast_refused() and is_fast_url((track.info or {}).get("url")):
                    await track.use_default_clients()
                    if self._on_change is not None:
                        self._on_change()  # the next tracks are looked up again too
                elif track.plain:
                    track.invalidate()
                    await track.resolve()
                else:
                    await track.retry_plain()
            except Exception as e:
                log.debug("Caching %r: lookup failed: %s", track.title, e)
                return None
        return None

    async def _download(self, track: Track) -> str | None:
        cancelled = threading.Event()
        future = asyncio.ensure_future(
            asyncio.to_thread(_download_blocking, track, self.dir, cancelled, self._key)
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
            if audiostore.STORE.contains(path):
                audiostore.STORE.remove(track.store_key)  # damaged: don't offer it again
            else:
                with contextlib.suppress(OSError):
                    os.remove(path)

    async def close(self) -> None:
        """Stop downloading and delete this server's temp files (the stored audio stays)."""
        self._closed = True
        audiostore.STORE.pin(self, set())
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
