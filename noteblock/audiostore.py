"""Audio files that outlive a session: a persistent, size-capped (LRU) store of finished tracks.

``cache.py`` downloads the tracks around the playing one (previous, current, next). Those files
used to be deleted when the bot left the channel. Here they are kept, named after the video they
belong to (``youtube-<id>``), under ``~/.cache/noteblock/audio`` (``NOTEBLOCK_CACHE_DIR``), so
playing a track again, in this session or after a restart, starts from disk without any lookup.

A small ``index.json`` remembers what each file is (title, duration, codec...) and which queries
led to it ("aliases": a typed song name, a Spotify track), so even the lookup can be skipped. The
total size is capped by ``AUDIO_CACHE_MB``; the least recently used unpinned files are removed
first. Files that a server is using right now are pinned. Everything here is best effort: when the
directory can't be used the store is simply off and ``cache.py`` falls back to temp files.
"""

from __future__ import annotations

import atexit
import collections
import contextlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

try:
    LIMIT = max(int(os.getenv("AUDIO_CACHE_MB", "500")), 0) * 1024 * 1024
except ValueError:
    LIMIT = 500 * 1024 * 1024
MIN_FREE = 1024 * 1024 * 1024  # never fill the disk below this much free space
MAX_ALIASES = 3000
INDEX_NAME = "index.json"
WORK_NAME = ".work"
SAVE_DELAY = 2.0  # seconds the index waits for more changes before it is written

_KEY_RE = re.compile(r"[^A-Za-z0-9_-]")


def default_dir() -> Path:
    env = os.getenv("NOTEBLOCK_CACHE_DIR")
    return Path(env).expanduser() if env else Path.home() / ".cache" / "noteblock" / "audio"


def key_for_info(info: dict | None) -> str | None:
    """``youtube-<id>`` style key of a yt-dlp info dict, None if it doesn't name a video."""
    if not isinstance(info, dict):
        return None
    ident, extractor = info.get("id"), info.get("extractor_key") or info.get("extractor")
    if not ident or not extractor:
        return None
    return _KEY_RE.sub("_", f"{str(extractor).lower()}-{ident}")[:80]


def youtube_key(video_id: str) -> str:
    return f"youtube-{video_id}"


class AudioStore:
    """The index and the files of the persistent cache; safe to use from any thread."""

    def __init__(self, directory: Path | str | None = None, limit: int = LIMIT) -> None:
        self._dir = str(directory) if directory is not None else None
        self.limit = limit
        self.min_free = MIN_FREE
        self._lock = threading.RLock()
        self._loaded = False
        self._entries: dict[str, dict] = {}
        self._aliases: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self._pins: dict[object, frozenset[str]] = {}
        self._dirty = False
        self._timer: threading.Timer | None = None
        self.usable = limit > 0

    # -- setup

    @property
    def dir(self) -> str:
        if self._dir is None:
            self._dir = str(default_dir())
        return self._dir

    @property
    def enabled(self) -> bool:
        return self.usable and self.limit > 0

    def _load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            try:
                with open(os.path.join(self.dir, INDEX_NAME), encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return
            entries = data.get("entries") if isinstance(data, dict) else None
            for key, entry in (entries if isinstance(entries, dict) else {}).items():
                if not isinstance(entry, dict) or not entry.get("file"):
                    continue
                path = os.path.join(self.dir, str(entry["file"]))
                if os.path.isfile(path):
                    entry["size"] = os.path.getsize(path)
                    entry.setdefault("used", 0.0)
                    self._entries[key] = entry
            aliases = data.get("aliases")
            for name, value in (aliases if isinstance(aliases, dict) else {}).items():
                if isinstance(value, dict) and value.get("key") in self._entries:
                    self._aliases[name] = value

    def sweep(self) -> None:
        """Start-up clean-up: scratch directories and files the index doesn't know. Call it once,
        before anything is stored (a second process sharing the directory would lose its work)."""
        if not self.enabled:
            return
        self._load()
        shutil.rmtree(os.path.join(self.dir, WORK_NAME), ignore_errors=True)
        known = {e["file"] for e in self._entries.values()} | {INDEX_NAME}
        with contextlib.suppress(OSError):
            for name in os.listdir(self.dir):
                if name not in known:
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(self.dir, name))
        with self._lock:
            self._evict(0)  # the limit may have been lowered

    # -- reading

    def contains(self, path: str) -> bool:
        """Whether ``path`` is a file of the store (it must not be deleted by anybody else)."""
        return self._dir is not None and os.path.dirname(os.path.abspath(path)) == os.path.abspath(
            self.dir
        )

    def meta(self, key: str | None) -> dict | None:
        """A copy of the stored description of ``key``, None if its file is gone."""
        if not key or not self.enabled:
            return None
        self._load()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if not os.path.isfile(os.path.join(self.dir, entry["file"])):
                self._drop(key)
                return None
            return dict(entry)

    def path(self, key: str | None) -> str | None:
        """The file of ``key`` (and mark it as used just now), None if it isn't stored."""
        entry = self.meta(key)
        if entry is None:
            return None
        with self._lock:
            live = self._entries.get(key)
            if live is not None:
                live["used"] = time.time()
        return os.path.join(self.dir, entry["file"])

    def has(self, key: str | None) -> bool:
        return self.meta(key) is not None

    def alias_get(self, name: str) -> dict | None:
        """``{"key": ..., "meta": ...}`` remembered for a query, if its file is still stored."""
        if not self.enabled:
            return None
        self._load()
        with self._lock:
            value = self._aliases.get(name)
            if value is None:
                return None
            if value["key"] not in self._entries:
                del self._aliases[name]
                return None
            return dict(value)

    # -- writing

    def work_dir(self) -> str:
        """A directory on the store's file system for downloads in progress."""
        path = os.path.join(self.dir, WORK_NAME)
        os.makedirs(path, exist_ok=True)
        return path

    def pin(self, owner: object, keys: set[str]) -> None:
        """``owner`` is using these files: they are not evicted. Replaces its earlier pins."""
        with self._lock:
            if keys:
                self._pins[owner] = frozenset(keys)
            else:
                self._pins.pop(owner, None)

    def _pinned(self) -> set[str]:
        return set().union(*self._pins.values()) if self._pins else set()

    @property
    def total(self) -> int:
        with self._lock:
            return sum(e["size"] for e in self._entries.values())

    def reserve(self, size: int) -> bool:
        """Make room for a file of about ``size`` bytes (evicting old ones); False if it can't."""
        if not self.enabled or size > self.limit:
            return False
        self._load()
        with self._lock:
            if not self._evict(size):
                return False
        try:
            os.makedirs(self.dir, exist_ok=True)
            return shutil.disk_usage(self.dir).free - size >= self.min_free
        except OSError:
            return False

    def _evict(self, incoming: int) -> bool:
        """Remove least recently used unpinned files until ``incoming`` more bytes fit."""
        pinned = self._pinned()
        total = sum(e["size"] for e in self._entries.values())
        for key in sorted(self._entries, key=lambda k: self._entries[k].get("used", 0.0)):
            if total + incoming <= self.limit:
                break
            if key in pinned:
                continue
            total -= self._entries[key]["size"]
            self._drop(key)
        return total + incoming <= self.limit

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(self.dir, entry["file"]))
            for name in [n for n, v in self._aliases.items() if v["key"] == key]:
                del self._aliases[name]
            self._save_soon()

    def remove(self, key: str | None) -> None:
        """Forget ``key`` and delete its file (it turned out to be unusable)."""
        with self._lock:
            if key in self._entries:
                self._drop(key)

    def add(
        self,
        key: str,
        source: str,
        meta: dict,
        aliases: list[tuple[str, dict | None]] = (),
    ) -> str | None:
        """Move the finished file ``source`` into the store as ``key``; its new path.

        ``aliases`` are queries that lead to it (name, extra description). None when the file
        doesn't fit or can't be moved (``source`` is left where it is).
        """
        if not self.enabled:
            return None
        self._load()
        try:
            size = os.path.getsize(source)
            ext = re.sub(r"[^A-Za-z0-9]", "", os.path.splitext(source)[1]) or "audio"
            name = f"{key}.{ext}"
            with self._lock:
                old = self._entries.get(key)
                if old is not None:
                    self._drop(key)
                if not self._evict(size):
                    return None
                os.makedirs(self.dir, exist_ok=True)
                dest = os.path.join(self.dir, name)
                try:
                    os.replace(source, dest)
                except OSError:  # another file system
                    shutil.move(source, dest)
                entry = {k: v for k, v in meta.items() if v not in (None, "")}
                entry.update(file=name, size=size, used=time.time())
                self._entries[key] = entry
                for alias, alias_meta in aliases:
                    self._aliases[alias] = {"key": key, "meta": alias_meta}
                    self._aliases.move_to_end(alias)
                while len(self._aliases) > MAX_ALIASES:
                    self._aliases.popitem(last=False)
                self._save_soon()
                return dest
        except OSError as e:
            log.warning("Couldn't store %s: %s", key, e)
            return None

    # -- the index file

    def _save_soon(self) -> None:
        self._dirty = True
        if self._timer is None:
            self._timer = threading.Timer(SAVE_DELAY, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self) -> None:
        """Write the index now if it changed (atomically)."""
        with self._lock:
            self._timer = None
            if not self._dirty:
                return
            self._dirty = False
            data = {"version": 1, "entries": self._entries, "aliases": dict(self._aliases)}
            path = os.path.join(self.dir, INDEX_NAME)
            try:
                os.makedirs(self.dir, exist_ok=True)
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(path + ".tmp", path)
            except OSError as e:
                log.warning("Couldn't save the audio index: %s", e)


STORE = AudioStore()
atexit.register(STORE.flush)
