"""Turning user input (YouTube / SoundCloud / Spotify links or plain text) into playable tracks."""

from __future__ import annotations

import asyncio
import atexit
import base64
import collections
import contextlib
import contextvars
import functools
import html
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import weakref
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, urlparse

import aiohttp
import yt_dlp

from . import audiostore, streaming, ytmusic
from .ttlcache import TTLCache

if TYPE_CHECKING:
    import discord

log = logging.getLogger(__name__)

MAX_PLAYLIST_TRACKS = 100
MIX_TRACKS = 25  # tracks queued from a YouTube mix (they are practically endless)
MAX_PLAYLIST_INDEX = 900  # how far into a playlist an "index=" link is followed
ARTIST_TOP_TRACKS = 10  # tracks queued for an artist link (Spotify artist, SoundCloud user, ...)
STREAM_URL_TTL = 5 * 60  # seconds a resolved stream URL is trusted before re-extracting
# googlevideo URLs say when they expire; trust them until then minus a margin, for at most this long
YOUTUBE_URL_MARGIN = 10 * 60
YOUTUBE_URL_MAX_TTL = 60 * 60
# Extraction results are remembered, so a repeated query (or a repeated track) costs no lookup.
LOOKUP_CACHE_SIZE = 256
LOOKUP_CACHE_TTL = 30 * 60  # at most; never longer than the stream URL is trusted
LOOKUP_CACHE_SHORT_TTL = 60  # for sources whose stream URLs carry no expiry (see _lookup_ttl)
SEARCH_MAP_TTL = 24 * 60 * 60  # "ytsearch1:..." query -> the YouTube video it found
# Prefer Opus so the player can remux it as-is instead of re-encoding. Shared by the extraction
# (Track.resolve) and the yt-dlp download process so both pick the same format. Only directly
# downloadable (http/https) audio qualifies: videos with auto-dubbed audio list HLS (m3u8) tracks
# that don't stream through ``-o -``, and "DRC" variants are dynamic-range-compressed copies.
AUDIO_FORMAT = (
    "bestaudio[acodec=opus][protocol^=http][format_id!*=drc]"
    "/bestaudio[protocol^=http][format_id!*=drc]"
    "/bestaudio[protocol^=http]/bestaudio/best"
)
# Original language first (not an auto-dub), then plain https over any other protocol; the rest
# of yt-dlp's default order (quality, codec, bitrate...) applies as usual.
AUDIO_SORT = ("lang", "proto:https")
# Second attempt when the first yields no audio: yt-dlp's own clients, the plainest selector.
PLAIN_AUDIO_FORMAT = "bestaudio[protocol^=http]/bestaudio/best"
# YouTube player clients used when a PO token provider is configured (YTDLP_PLAYER_CLIENTS
# overrides them). "default" is whatever yt-dlp currently picks for the session (with cookies:
# tv_samsung, web_embedded, web). Several of those need a GVS PO token, which the provider now
# supplies, and tv_samsung needs none, so it keeps working if the provider is down. mweb is the
# client yt-dlp's PO Token Guide recommends for PO tokens; it works with account cookies.
POT_PLAYER_CLIENTS = ("default", "mweb")
# Without a PO token provider or cookies yt-dlp's default clients need a JavaScript challenge
# solved for every extraction (deno: ~2.5 s on a phone). visionos returns Opus over plain https
# without one, which roughly halves the lookup. Measured on the phone host: video URL 5.0 s ->
# 1.9 s, "ytsearch1:" 6.2 s -> 2.8 s. If it fails for a video, the lookup is retried with
# yt-dlp's default clients. YTDLP_PLAYER_CLIENTS overrides the list (or "default" restores
# yt-dlp's own choice); account cookies and a PO token provider switch it off.
FAST_PLAYER_CLIENTS = ("visionos",)
# Now and then YouTube refuses (HTTP 403) the stream URLs of the fast client for every video for a
# while: each track then costs a lookup, a refused stream (1.3 s), and a second lookup with the
# default clients (about 4 s). After such a refusal the default clients are used at once for this
# long; then the fast one is tried again, in the background (see probe_fast_client), and the time
# doubles for as long as it stays refused.
FAST_REFUSED_SECONDS = 10 * 60
FAST_REFUSED_MAX = 60 * 60

YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
SOUNDCLOUD_HOSTS = {"soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.link"}

SPOTIFY_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[\w-]+/)?(track|album|playlist|artist)/([A-Za-z0-9]+)"
)
# soundcloud.com/{user}, /{user}/tracks and /{user}/popular-tracks are artist pages; track pages
# (/{user}/{track}) and sets (/{user}/sets/...) have other shapes. Reserved names are site pages.
SOUNDCLOUD_USER_RE = re.compile(r"^/([^/]+)(?:/(?:tracks|popular-tracks))?/?$")
SOUNDCLOUD_RESERVED = {
    *("discover", "search", "charts", "you", "stations", "feed", "upload", "pages", "tags"),
    *("settings", "messages", "notifications", "people"),
}
# youtube.com/@handle, /channel/UC..., /c/name or /user/name, optionally with /videos or /featured.
YOUTUBE_CHANNEL_RE = re.compile(
    r"^(/(?:@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+))(?:/(?:videos|featured))?/?$"
)
META_TAG_RE = re.compile(r"<meta\s+([^>]*?)/?>", re.IGNORECASE)
META_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE
)
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
# "Song - Song, Lyrics, and Music Video by Artist | Spotify" / "Song - song and lyrics by Artist"
TITLE_PARSE_RE = re.compile(
    r"^(.+?) - (?:song|single)\b.*?\bby (.+?)\s*\|\s*Spotify$", re.IGNORECASE
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Spotify serves full OpenGraph tags on the main page only to link-preview crawlers.
BOT_USER_AGENT = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"


class SourceError(Exception):
    """A user-facing error while looking up a track."""


YOUTUBE_BLOCKED_MESSAGE = (
    "YouTube is blocking the bot (sign-in check), so YouTube links are skipped for now. "
    "The YouTube cookies need refreshing."
)
YOUTUBE_BLOCK_SECONDS = 10 * 60  # how long YouTube is left alone after a bot check
_youtube_blocked_until = 0.0  # time.monotonic() value; guarded by _block_lock
_block_lock = threading.Lock()


class YouTubeBlockedError(SourceError):
    """YouTube asked for a sign-in / bot check: the cookies are missing or no longer valid."""

    def __init__(self, message: str = YOUTUBE_BLOCKED_MESSAGE) -> None:
        super().__init__(message)


def youtube_blocked_until() -> float:
    """``time.monotonic()`` time until which YouTube is not contacted (in the past if never)."""
    return _youtube_blocked_until


def youtube_blocked() -> bool:
    """Whether a recent bot check has put YouTube on hold (the circuit breaker is open)."""
    return time.monotonic() < _youtube_blocked_until


YOUTUBE_SIGNIN_MESSAGE = "YouTube wants a sign-in for this video; skipping it."
SIGNIN_VIDEO_TTL = 30 * 60  # a video that asked for a sign-in is not asked for again this long
SIGNIN_WINDOW = 5 * 60  # sign-ins on this many different videos within it open the breaker
SIGNIN_VIDEOS_TO_BLOCK = 2
_SIGNIN_VIDEOS: TTLCache[bool] = TTLCache(256)  # video id -> True: asked for a sign-in recently
_signin_seen: dict[str, float] = {}  # video id -> time.monotonic() of its latest sign-in check
_BACKGROUND: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "noteblock_background_lookup", default=False
)


# Account cookies (YTDLP_COOKIES_MODE): "fallback" (default) sends them only for a video that asks
# for a sign-in (age limit etc.), "always" for every extraction, "off" never.
COOKIES_MODES = ("fallback", "always", "off")
COOKIES_NEEDED_TTL = 24 * 60 * 60  # a video that needed the cookies goes straight to them this long
COOKIES_MAX_PER_HOUR = 20  # default of YTDLP_COOKIES_MAX_PER_HOUR
_NEEDS_COOKIES: TTLCache[bool] = TTLCache(256)  # video id -> True: only resolves with cookies
_SIGNIN_BY_BACKGROUND: TTLCache[bool] = TTLCache(256)  # sign-in seen only by a speculative lookup
_cookie_uses: collections.deque[float] = collections.deque()  # time.monotonic() of each use
_cookie_uses_lock = threading.Lock()


class YouTubeSignInError(SourceError):
    """YouTube wants a sign-in for this one video; other videos are not affected."""

    def __init__(self, message: str = YOUTUBE_SIGNIN_MESSAGE) -> None:
        super().__init__(message)


@contextlib.contextmanager
def background_lookups():
    """Mark the extractions started inside as speculative (warm-up, autocomplete, lookahead):
    a sign-in check answering them is remembered for that video but never opens the breaker."""
    token = _BACKGROUND.set(True)
    try:
        yield
    finally:
        _BACKGROUND.reset(token)


def _note_signin(video_id: str, *, confirmed: bool) -> bool:
    """Record a sign-in check on ``video_id``; True if it opened the breaker.

    The breaker opens when the check is ``confirmed`` (the default clients got it too) or when
    sign-ins on at least ``SIGNIN_VIDEOS_TO_BLOCK`` different videos fall within
    ``SIGNIN_WINDOW``. Background lookups only update the per-video negative cache.
    """
    _SIGNIN_VIDEOS.put(video_id, True, SIGNIN_VIDEO_TTL)
    if _BACKGROUND.get():
        _SIGNIN_BY_BACKGROUND.put(video_id, True, SIGNIN_VIDEO_TTL)
        log.info("YouTube asked for a sign-in on video %s (background lookup)", video_id)
        return False
    with _block_lock:
        now = time.monotonic()
        for seen, when in list(_signin_seen.items()):
            if now - when > SIGNIN_WINDOW:
                del _signin_seen[seen]
        _signin_seen[video_id] = now
        distinct = len(_signin_seen)
    if confirmed or distinct >= SIGNIN_VIDEOS_TO_BLOCK:
        _block_youtube(video_id)
        return True
    log.info("YouTube asked for a sign-in on video %s; skipping only that video", video_id)
    return False


def reset_signin_state() -> None:
    """Forget the sign-in bookkeeping (tests)."""
    _SIGNIN_VIDEOS.clear()
    _SIGNIN_BY_BACKGROUND.clear()
    _NEEDS_COOKIES.clear()
    with _cookie_uses_lock:
        _cookie_uses.clear()
    with _block_lock:
        _signin_seen.clear()


def _block_youtube(video_id: str) -> None:
    """Open the circuit breaker; logs once per block window."""
    global _youtube_blocked_until
    with _block_lock:
        now = time.monotonic()
        if now < _youtube_blocked_until:
            return
        _youtube_blocked_until = now + YOUTUBE_BLOCK_SECONDS
    log.warning(
        "YouTube asked for a sign-in (video %s); the cookies need refreshing. "
        "Not contacting YouTube for %d minutes.",
        video_id,
        YOUTUBE_BLOCK_SECONDS // 60,
    )


_COOKIE_HEADER = "# Netscape HTTP Cookie File"
_COOKIE_HEADERS = (_COOKIE_HEADER, "# HTTP Cookie File")
_COOKIE_FIELDS = 7
_AUTH_COOKIES = frozenset({"SID", "__Secure-3PSID", "LOGIN_INFO"})


@dataclass
class CookieStats:
    cookies: int = 0
    dropped: int = 0
    has_auth: bool = False


def _normalize_cookies(text: str) -> tuple[str, CookieStats]:
    """Repair a Netscape cookies.txt that was mangled by a web form or env var.

    Returns the cleaned text and counts only; cookie values are never logged.
    """
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text.strip() and "\\n" in text:
        # Pasted as a single line with literal backslash sequences.
        text = text.replace("\\n", "\n").replace("\\t", "\t")
    stats = CookieStats()
    lines: list[str] = []
    for raw in text.split("\n"):
        if not raw.strip():
            continue
        if raw.lstrip().startswith("#") and not raw.lstrip().startswith("#HttpOnly_"):
            lines.append(raw.strip())
            continue
        fields = raw.split("\t")
        if len(fields) != _COOKIE_FIELDS:
            fields = raw.split(None, _COOKIE_FIELDS - 1)
        if len(fields) != _COOKIE_FIELDS:
            stats.dropped += 1
            continue
        stats.cookies += 1
        stats.has_auth = stats.has_auth or fields[5] in _AUTH_COOKIES
        lines.append("\t".join(fields))
    if not lines or not lines[0].startswith(_COOKIE_HEADERS):
        lines.insert(0, _COOKIE_HEADER)
    return "\n".join(lines) + "\n", stats


def _cookie_text() -> str | None:
    """Raw cookies.txt text: YTDLP_COOKIES_B64, else YTDLP_COOKIES_FILE, else YTDLP_COOKIES."""
    b64 = "".join((os.getenv("YTDLP_COOKIES_B64") or "").split())
    if b64:
        try:
            raw = base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=True)
            return raw.decode("utf-8", errors="replace")
        except ValueError:
            log.warning("YTDLP_COOKIES_B64 is not valid base64; falling back to the next source")
    path = (os.getenv("YTDLP_COOKIES_FILE") or "").strip()
    if path:
        try:
            with open(os.path.expanduser(path), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError as e:
            log.warning(
                "YTDLP_COOKIES_FILE could not be read (%s); falling back to the next source",
                e.strerror or type(e).__name__,
            )
    return os.getenv("YTDLP_COOKIES") or None


# Every temp file or directory that holds account cookies is named after its process, so it can be
# removed when the process ends, and by a later one if that never happened (killed).
_TEMP_PREFIX = "noteblock-yt-"
_TEMP_NAME_RE = re.compile(rf"^{_TEMP_PREFIX}(\d+)-")


def temp_prefix() -> str:
    """Name prefix for the temp files and directories of this process."""
    return f"{_TEMP_PREFIX}{os.getpid()}-"


def _process_alive(pid: int) -> bool:
    if os.name != "posix":  # signal 0 means something else on Windows: assume it runs
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # not ours to signal: it exists
        return True
    return True


def remove_temp_files(*, stale_only: bool = False) -> None:
    """Delete this process's cookie files; with ``stale_only`` those of processes that are gone."""
    root = tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not (found := _TEMP_NAME_RE.match(name)):
            continue
        pid = int(found.group(1))
        if (_process_alive(pid) or pid == os.getpid()) if stale_only else pid != os.getpid():
            continue
        path = os.path.join(root, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                os.remove(path)
    if not stale_only:
        _cookie_file.cache_clear()  # the shared file is gone: written again if asked for


@functools.cache
def _cookie_file() -> str | None:
    """Write the normalized cookies to a temp file once, on first use (after logging/.env setup)."""
    data = _cookie_text()
    if not data:
        log.debug("No YouTube cookies configured")
        return None
    text, stats = _normalize_cookies(data)
    message = (
        "YouTube cookies loaded: %d cookies (%d malformed lines dropped), auth cookies present: %s"
    )
    level = logging.INFO if stats.cookies and stats.has_auth else logging.WARNING
    log.log(level, message, stats.cookies, stats.dropped, "yes" if stats.has_auth else "no")
    fd, path = tempfile.mkstemp(prefix=temp_prefix(), suffix=".txt")
    os.close(fd)  # reopened by name: an open handle would stop the removal on Windows
    written = False
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        written = True
    finally:
        if not written:
            with contextlib.suppress(OSError):
                os.remove(path)
    return path


atexit.register(remove_temp_files)


def cookies_mode() -> str:
    """``YTDLP_COOKIES_MODE``: "fallback" (default), "always" or "off"."""
    mode = (os.getenv("YTDLP_COOKIES_MODE") or "").strip().lower()
    if mode and mode not in COOKIES_MODES:
        log.warning("YTDLP_COOKIES_MODE=%r is not one of %s; using fallback", mode, COOKIES_MODES)
        return "fallback"
    return mode or "fallback"


def load_cookies() -> str | None:
    """Load the YouTube cookies now (logging the result); later calls reuse the same file.

    With ``YTDLP_COOKIES_MODE=off`` nothing is loaded (and no file is written).
    Cookie files that an earlier, killed process left behind are removed.
    """
    remove_temp_files(stale_only=True)
    if cookies_mode() == "off":
        log.info("YouTube cookies are turned off (YTDLP_COOKIES_MODE=off)")
        return None
    cookies = _cookie_file()
    if cookies and cookies_mode() == "fallback":
        log.info("Account cookies are used only for videos that ask for a sign-in")
    return cookies


def _normal_cookie_file() -> str | None:
    """The cookie file for ordinary extractions: only in ``always`` mode."""
    return _cookie_file() if cookies_mode() == "always" else None


def cookie_fallback_enabled() -> bool:
    """Whether a video that asks for a sign-in may be retried with the account cookies."""
    return cookies_mode() == "fallback" and bool(_cookie_file())


def needs_cookies(video_id: str | None) -> bool:
    """Whether ``video_id`` was resolved with the account cookies recently (it needs them)."""
    return bool(video_id) and cookie_fallback_enabled() and bool(_NEEDS_COOKIES.get(video_id))


def _cookie_limit() -> int:
    try:
        return max(int(os.getenv("YTDLP_COOKIES_MAX_PER_HOUR") or COOKIES_MAX_PER_HOUR), 0)
    except ValueError:
        return COOKIES_MAX_PER_HOUR


def _take_cookie_slot() -> bool:
    """Count one cookie extraction; False if ``YTDLP_COOKIES_MAX_PER_HOUR`` is used up."""
    now = time.monotonic()
    with _cookie_uses_lock:
        while _cookie_uses and now - _cookie_uses[0] > 3600:
            _cookie_uses.popleft()
        if len(_cookie_uses) >= _cookie_limit():
            return False
        _cookie_uses.append(now)
        return True


def private_cookie_copy(directory: str, *, page_url: str | None = None) -> str | None:
    """A copy of the cookies inside ``directory``, or None if none are to be used.

    yt-dlp writes the cookie jar back on exit and YouTube rotates cookies, so every consumer except
    the in-process extraction gets its own copy and can never overwrite the shared file.

    Without ``page_url`` the copy is made whenever cookies are configured (and not turned off). With
    it (a download process that extracts by itself) only in ``always`` mode, or in ``fallback`` mode
    for a video that is known to need them.
    """
    mode = cookies_mode()
    if mode == "off" or (
        page_url is not None
        and mode == "fallback"
        and not needs_cookies(youtube_video_id(page_url))
    ):
        return None
    shared = _cookie_file()
    if not shared:
        return None
    copy = os.path.join(directory, "cookies.txt")
    shutil.copyfile(shared, copy)
    return copy


def pot_provider_url() -> str | None:
    """Base URL of the bgutil PO token provider (``POT_PROVIDER_URL``), None if not configured."""
    return (os.getenv("POT_PROVIDER_URL") or "").strip().rstrip("/") or None


def _configured_clients() -> list[str]:
    configured = os.getenv("YTDLP_PLAYER_CLIENTS") or ""
    return [c for c in re.split(r"[\s,]+", configured) if c]


_fast_refused_until = 0.0
_fast_strikes = 0  # refusals in a row, without the fast client having worked in between
_fast_probe: asyncio.Task | None = None
_PROBING: contextvars.ContextVar[bool] = contextvars.ContextVar("noteblock_probe", default=False)


def fast_refused() -> bool:
    """Whether the fast client's URLs were refused recently (lookups use the default clients)."""
    return time.monotonic() < _fast_refused_until


def note_fast_refused() -> None:
    """A stream URL of the fast client was refused: use the default clients for a while."""
    global _fast_refused_until, _fast_strikes
    if not uses_fast_clients():
        return
    opening = not fast_refused()
    if opening:
        _fast_strikes = min(_fast_strikes + 1, 10)
    seconds = min(FAST_REFUSED_SECONDS * 2 ** max(_fast_strikes - 1, 0), FAST_REFUSED_MAX)
    if opening:
        log.info(
            "The fast YouTube client's URLs are refused; using the default clients for %d minutes",
            seconds // 60,
        )
    _fast_refused_until = max(_fast_refused_until, time.monotonic() + seconds)


def _url_served(info: dict) -> bool:
    """Whether the server hands out the first bytes of ``info``'s stream URL (blocking)."""
    if streaming.direct_kind(info) != "http":
        return True  # nothing that can be checked
    stream = streaming.HttpStream(info["url"], streaming.request_headers(info), chunk_size=1024)
    try:
        stream.open(timeout=10)
    except streaming.StreamError as e:
        return e.status not in (401, 403)
    except TimeoutError:
        return True  # a slow network says nothing about the client
    finally:
        stream.close()
    return True


async def _check_fast_url(info: dict) -> bool:
    global _fast_refused_until, _fast_strikes
    served = await asyncio.to_thread(_url_served, info)
    if served:
        _fast_refused_until, _fast_strikes = 0.0, 0
    else:
        note_fast_refused()
    return served


async def probe_fast_client() -> None:
    """See whether the fast client works again, so no listener has to find out."""
    _PROBING.set(True)  # this task's own context
    with background_lookups():
        try:
            _LOOKUPS.pop((PREWARM_VIDEO, False))
            await _check_fast_url(await _extract(PREWARM_VIDEO, flat=False))
        except Exception as e:
            log.info("Checking the fast YouTube client failed: %s", e)
            note_fast_refused()


def _avoid_fast_client() -> bool:
    """Whether a YouTube lookup should skip the fast client. When the time of a refusal is over,
    this starts the background check and keeps the default clients until it has answered."""
    global _fast_probe
    if _PROBING.get():
        return False
    if fast_refused():
        return True
    over = 0 < _fast_refused_until <= time.monotonic()
    if not (_fast_strikes and over and uses_fast_clients()):
        return False
    if not youtube_blocked() and (_fast_probe is None or _fast_probe.done()):
        _fast_probe = asyncio.ensure_future(probe_fast_client())
    return True


def url_client(url: str | None) -> str | None:
    """The player client a googlevideo URL was made for (its ``c=`` parameter), else None."""
    if not url:
        return None
    values = parse_qs(urlparse(url).query).get("c")
    return values[0] if values else None


def is_fast_url(url: str | None) -> bool:
    """Whether ``url`` is a stream URL of the fast client."""
    client = url_client(url)
    return client is not None and client.casefold() in FAST_PLAYER_CLIENTS


def uses_fast_clients() -> bool:
    """Whether lookups use ``FAST_PLAYER_CLIENTS`` (and fall back to yt-dlp's defaults)."""
    return not (pot_provider_url() or _configured_clients() or _normal_cookie_file())


def youtube_extractor_args(*, fast: bool = True) -> dict[str, dict[str, list[str]]]:
    """yt-dlp ``extractor_args`` for YouTube: the PO token provider and the player clients.

    Empty (yt-dlp's own defaults) with ``fast=False`` and no provider configured.
    """
    url = pot_provider_url()
    configured = _configured_clients()
    if not url:
        if configured:
            return {"youtube": {"player_client": configured}}
        if fast and uses_fast_clients():
            return {"youtube": {"player_client": list(FAST_PLAYER_CLIENTS)}}
        return {}
    return {
        "youtube": {"player_client": configured or list(POT_PLAYER_CLIENTS)},
        "youtubepot-bgutilhttp": {"base_url": [url]},
    }


_pot_warned = False  # the "provider unreachable" warning is logged once


def check_pot_provider(timeout: float = 3.0, *, quiet: bool = False) -> bool | None:
    """Ping the PO token provider and log the result; None if none is configured.

    Blocking (a short HTTP request): call it before the event loop starts or from a thread.
    Logs at INFO when the provider answers (not with ``quiet``) and, once until it answers again,
    at WARNING when it doesn't.
    """
    global _pot_warned
    url = pot_provider_url()
    if not url:
        if not quiet:
            log.info("PO token provider not configured (POT_PROVIDER_URL is empty)")
        return None
    try:
        with urllib.request.urlopen(f"{url}/ping", timeout=timeout) as resp:
            version = json.load(resp).get("version", "?")
    except (OSError, ValueError, AttributeError) as e:  # URLError/timeouts are OSErrors
        if not _pot_warned:
            _pot_warned = True
            log.warning(
                "PO token provider at %s is not reachable (%s); YouTube extraction continues "
                "with the clients that need no PO token, which may be blocked",
                url,
                e,
            )
        return False
    _pot_warned = False  # warn again if it goes down later
    if not quiet:
        log.info("PO token provider reachable at %s (bgutil %s)", url, version)
    return True


def ytdlp_cli_args(
    cookies: str | None = None, *, to_file: bool = False, plain: bool = False
) -> list[str]:
    """Arguments for ``python -m yt_dlp`` that make it stream the best audio track to stdout.

    ``cookies`` is a private cookie file (see :func:`private_cookie_copy`). It is only needed when
    yt-dlp extracts by itself: ``--load-info-json`` downloads pre-signed stream URLs.

    With ``to_file`` the caller adds ``-o <template>`` itself and yt-dlp keeps its usual ``.part``
    file until the download is complete. ``plain`` is the retry selection (``PLAIN_AUDIO_FORMAT``,
    yt-dlp's default clients and format order).
    """
    args = [
        *("-f", PLAIN_AUDIO_FORMAT if plain else AUDIO_FORMAT),
        *(() if plain else ("-S", ",".join(AUDIO_SORT))),
        *(() if to_file else ("-o", "-", "--no-part")),
        "--quiet",
        "--no-warnings",
        "--no-playlist",
        *("--source-address", "0.0.0.0"),  # same IPv4 address as the extraction (URLs are IP-bound)
    ]
    if cookies:
        args += ["--cookies", cookies]
    for ie_key, ie_args in youtube_extractor_args(fast=not plain).items():
        # Only matters when yt-dlp has to extract by itself (no info file); same as in-process.
        for name, values in ie_args.items():
            args += ["--extractor-args", f"{ie_key}:{name}={','.join(values)}"]
    return args


# Every in-process YoutubeDL that uses the shared cookie file loads it on start and saves it on
# close, so only one may run at a time or they overwrite each other's (rotated) cookies.
_COOKIE_LOCK = threading.Lock()


# Idle ``YoutubeDL`` instances by option set. A new instance has to rebuild its extractors and
# fetch YouTube's visitor data again; a reused one keeps its session (cookies, visitor data),
# which on the phone host cut a lookup from 1.7 s to 1.0 s and made refused (403) stream URLs
# rarer. An instance serves one thread at a time, so concurrent lookups each take their own.
YDL_POOL_IDLE = 2  # idle instances kept per option set
YDL_MAX_AGE = 30 * 60  # seconds an instance is reused before it is replaced (stale session)
YDL_MAX_USES = 200
_ydl_pool: dict[str, list[tuple[yt_dlp.YoutubeDL, float, int]]] = {}
_ydl_pool_lock = threading.Lock()


def _pool_key(opts: dict) -> str:
    return json.dumps(opts, sort_keys=True, default=lambda o: f"{type(o).__name__}:{id(o)}")


@contextlib.contextmanager
def _ydl(opts: dict):
    """A ``YoutubeDL`` for ``opts``, exclusive while it uses the shared cookie file.

    Without cookies the instance comes from (and goes back to) a pool; ``opts`` must be built from
    JSON-like values and shared objects (the ``logger``) so equal option sets share instances.
    """
    if opts.get("cookiefile"):
        with _COOKIE_LOCK, yt_dlp.YoutubeDL(opts) as ydl:  # saves the cookies when it closes
            yield ydl
        return
    key = _pool_key(opts)
    now = time.monotonic()
    ydl, born, uses = None, now, 0
    with _ydl_pool_lock:
        idle = _ydl_pool.get(key, [])
        while idle and ydl is None:
            candidate, born, uses = idle.pop()
            if now - born < YDL_MAX_AGE and uses < YDL_MAX_USES:
                ydl = candidate
            else:
                candidate.close()
    if ydl is None:
        ydl, born, uses = yt_dlp.YoutubeDL(opts), now, 0
    healthy = True
    try:
        yield ydl
    except yt_dlp.utils.DownloadError:
        raise  # a failed lookup says nothing about the instance
    except BaseException:
        healthy = False
        raise
    finally:
        with _ydl_pool_lock:
            idle = _ydl_pool.setdefault(key, [])
            if healthy and len(idle) < YDL_POOL_IDLE:
                idle.append((ydl, born, uses + 1))
            else:
                ydl.close()


def _ydl_opts(
    *,
    flat: bool,
    limit: int = MAX_PLAYLIST_TRACKS,
    fast: bool = True,
    plain: bool = False,
    cookies: str | None = None,
    playlist: bool = False,
) -> dict:
    """Options of an extraction. ``cookies`` is a private cookie file (see _extract_with_cookies);
    otherwise the account cookies are only included in ``always`` mode."""
    opts = {
        "format": PLAIN_AUDIO_FORMAT if plain else AUDIO_FORMAT,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        # watch?v=X&list=Y -> just the video (``playlist``: the list); /playlist?list=Y always works
        "noplaylist": not playlist,
        "source_address": "0.0.0.0",
        "extractor_retries": 2,
    }
    if not plain:
        opts["format_sort"] = list(AUDIO_SORT)
    if flat:
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = limit
    if cookies := cookies or _normal_cookie_file():
        opts["cookiefile"] = cookies
    if extractor_args := youtube_extractor_args(fast=fast):
        opts["extractor_args"] = extractor_args
    return opts


BOT_CHECK_RE = re.compile(
    r"sign in to confirm|not a bot|inappropriate for some users|age[- ]?(?:gate|restrict)",
    re.IGNORECASE,
)
YOUTUBE_ERROR_ID_RE = re.compile(r"\[youtube[^\]]*\]\s+([\w-]{11}):")
# yt-dlp appends long how-to-pass-cookies advice (with GitHub links) to some errors.
ERROR_ADVICE_RE = re.compile(r"\s+(?:Use --cookies|See\s+https?://).*", re.DOTALL)
MAX_ERROR_LENGTH = 200


def _short_error(e: Exception) -> str:
    """A yt-dlp error message trimmed for chat: no "ERROR: " prefix, advice or links, capped."""
    msg = ERROR_ADVICE_RE.sub("", str(e).removeprefix("ERROR: ")).strip()
    return msg if len(msg) <= MAX_ERROR_LENGTH else msg[: MAX_ERROR_LENGTH - 1].rstrip() + "…"


class _SilentLogger:
    """yt-dlp ``logger`` that keeps everything, even its "ERROR: ..." lines, out of stderr."""

    def debug(self, msg: str) -> None:
        pass

    warning = error = debug


_SILENT = _SilentLogger()  # one shared object: equal option sets then share pooled instances


_LOOKUPS: TTLCache[dict] = TTLCache(LOOKUP_CACHE_SIZE)  # (query, variant) -> info of a video
_SEARCH_MAP: TTLCache[str] = TTLCache(1024)  # "ytsearch1:..." query -> YouTube video id
_DEFAULT = "default"  # variant: yt-dlp's default clients, the usual format selection


def _variant(plain: bool, default_clients: bool) -> bool | str:
    """How a lookup was done, as part of its cache key."""
    return plain or (_DEFAULT if default_clients else False)


def forget_lookup(query: str) -> None:
    """Drop the remembered lookups of ``query`` (its stream URL turned out not to work)."""
    for variant in (False, True, _DEFAULT):
        _LOOKUPS.pop((query, variant))


def _lookup_ttl(info: dict) -> float:
    """How long ``info`` may be reused: as long as its stream URL is trusted, within limits.

    A stream URL without a known expiry is only trusted for ``STREAM_URL_TTL`` after the lookup,
    and a track resolved from this cache starts that clock again, so those are kept briefly.
    """
    url = info.get("url") or ""
    ttl = stream_url_ttl(url)
    if ttl == STREAM_URL_TTL:
        return LOOKUP_CACHE_SHORT_TTL
    return min(ttl, LOOKUP_CACHE_TTL)


def _remember(query: str, variant: bool | str, info: dict, *, flat: bool) -> None:
    """Remember a single video's info (or a search's first result) under ``query``."""
    video = info
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if flat or not query.startswith("ytsearch") or not entries:
            return
        video = entries[0]
    if not video.get("url") or video.get("_type") in ("url", "playlist"):
        return
    ttl = _lookup_ttl(video)
    if ttl <= 0:
        return
    _LOOKUPS.put((query, variant), info, ttl)
    if (
        query.startswith("ytsearch1:")
        and video is not info
        and video.get("extractor_key") == "Youtube"
        and video.get("id")
    ):
        _SEARCH_MAP.put(query, str(video["id"]), SEARCH_MAP_TTL)


_INFLIGHT: dict[tuple, asyncio.Future] = {}  # extractions running now: callers share them
# the ones a speculative lookup started (they never use the cookies, see _extract)
_BACKGROUND_TASKS: weakref.WeakSet[asyncio.Future] = weakref.WeakSet()


def _inflight_done(key: tuple, task: asyncio.Future) -> None:
    if _INFLIGHT.get(key) is task:
        del _INFLIGHT[key]
    _consume_exception(task)


async def _extract(
    query: str,
    *,
    flat: bool,
    limit: int = MAX_PLAYLIST_TRACKS,
    quiet_errors: bool = False,
    plain: bool = False,
    playlist: bool = False,
    default_clients: bool = False,
) -> dict:
    """``quiet_errors`` stops yt-dlp printing failures itself; they are still raised.

    ``plain`` skips the fast player clients and selects ``PLAIN_AUDIO_FORMAT``; ``default_clients``
    only skips the fast clients (also done by itself while their URLs are refused). Results for
    single
    videos and searches are served from a short-lived cache (see ``_remember``); a search whose
    first result is known skips the search and extracts that video directly. The same extraction
    asked for twice at once (a speculative one from the /play autocomplete, then /play itself) runs
    once.

    ``playlist`` extracts the list of a ``watch?v=...&list=...`` link instead of just its video.
    """
    if not plain and is_youtube_query(query) and _avoid_fast_client():
        default_clients = True
    variant = _variant(plain, default_clients)
    if not playlist and (cached := _LOOKUPS.get((query, variant))) is not None:
        log.debug("Lookup cache hit for %r", query)
        return cached
    key = (query, flat, limit, variant, playlist)
    task = _INFLIGHT.get(key)
    if task is None or task.done():
        task = _INFLIGHT[key] = asyncio.ensure_future(
            _extract_new(
                query,
                flat=flat,
                limit=limit,
                quiet_errors=quiet_errors,
                plain=plain,
                playlist=playlist,
                default_clients=default_clients,
            )
        )
        task.add_done_callback(functools.partial(_inflight_done, key))
        if _BACKGROUND.get():
            _BACKGROUND_TASKS.add(task)
    try:
        return await asyncio.shield(task)  # a caller that gives up doesn't abort the others
    except YouTubeSignInError:
        # A speculative extraction (autocomplete, look-ahead) was joined by the user's request: it
        # never tried the cookies, so the user's request gets that one try now.
        if _BACKGROUND.get() or task not in _BACKGROUND_TASKS:
            raise
        info = await _cookie_retry_joined(
            query, flat=flat, plain=plain, quiet_errors=quiet_errors, variant=variant
        )
        if info is None:
            raise
        return info


async def _extract_new(
    query: str,
    *,
    flat: bool,
    limit: int,
    quiet_errors: bool,
    plain: bool,
    playlist: bool,
    default_clients: bool,
) -> dict:
    variant = _variant(plain, default_clients)
    if not flat and query.startswith("ytsearch1:") and (video_id := _SEARCH_MAP.get(query)):
        try:
            info = await _extract(
                f"https://www.youtube.com/watch?v={video_id}",
                flat=False,
                plain=plain,
                default_clients=default_clients,
            )
        except (YouTubeBlockedError, YouTubeSignInError):
            raise
        except SourceError as e:
            log.info("Remembered result of %r no longer works (%s); searching again", query, e)
            _SEARCH_MAP.pop(query)
        else:
            result = {"entries": [info]}
            _remember(query, variant, result, flat=False)
            return result
    info = await _extract_uncached(
        query,
        flat=flat,
        limit=limit,
        quiet_errors=quiet_errors,
        plain=plain,
        playlist=playlist,
        default_clients=default_clients,
    )
    _remember(query, variant, info, flat=flat)
    return info


def _extract_with_cookies(video_id: str, *, plain: bool, quiet_errors: bool) -> dict | None:
    """Extract one video with the account cookies (blocking); None if it still fails.

    Uses a fresh ``YoutubeDL`` under the cookie lock with a private copy of the cookies, so yt-dlp
    can't overwrite the shared file. The default clients are used: the fast one ignores cookies.
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    with tempfile.TemporaryDirectory(prefix=temp_prefix()) as directory:
        copy = private_cookie_copy(directory)
        if not copy:
            return None
        opts = _ydl_opts(flat=False, fast=False, plain=plain, cookies=copy)
        if quiet_errors:
            opts["logger"] = _SILENT
        try:
            with _ydl(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
            log.info(
                "Video %s also failed with the account cookies (%s)", video_id, _short_error(e)
            )
            return None
    return info or None


async def _cookie_extract(
    video_id: str, *, plain: bool, quiet_errors: bool
) -> dict | Literal[False] | None:
    """Retry ``video_id`` with the account cookies, within ``YTDLP_COOKIES_MAX_PER_HOUR``.

    Returns the info, None if it failed with them too, or False if the hourly limit is used up.

    On success the video is remembered as needing them. Nothing here counts towards the breaker or
    the per-video sign-in cache.
    """
    if not _take_cookie_slot():
        log.info(
            "Account cookie limit reached (%d per hour); skipping video %s",
            _cookie_limit(),
            video_id,
        )
        return False
    info = await asyncio.to_thread(
        _extract_with_cookies, video_id, plain=plain, quiet_errors=quiet_errors
    )
    if info is None:
        _NEEDS_COOKIES.pop(video_id)
        return None
    log.info("Used account cookies for age-restricted video %s", video_id)
    _NEEDS_COOKIES.put(video_id, True, COOKIES_NEEDED_TTL)
    _SIGNIN_VIDEOS.pop(video_id)
    _SIGNIN_BY_BACKGROUND.pop(video_id)
    with _block_lock:
        _signin_seen.pop(video_id, None)
    return info


def _as_result(query: str, info: dict) -> dict:
    """``info`` of a video in the shape ``yt-dlp`` would have given for ``query``."""
    return {"entries": [info]} if query.startswith("ytsearch") else info


async def _cookie_retry_joined(
    query: str, *, flat: bool, plain: bool, quiet_errors: bool, variant: bool | str = False
) -> dict | None:
    """The cookie retry for a user's request that joined a speculative extraction which got a
    sign-in check (the extraction itself never uses cookies). None if there is nothing to retry
    (cookies off, not a single video) or it failed too; then the caller raises the sign-in error.
    """
    video_id = youtube_video_id(query)
    if video_id is None and not flat and query.startswith("ytsearch1:"):
        video_id = _SEARCH_MAP.get(query)
    if not video_id or not cookie_fallback_enabled():
        return None
    result = await _cookie_extract(video_id, plain=plain, quiet_errors=quiet_errors)
    if result:
        info = _as_result(query, result)
        _remember(query, variant, info, flat=flat)
        return info
    _SIGNIN_BY_BACKGROUND.pop(video_id)
    if result is False:  # over the hourly limit: this video only, never the breaker
        _SIGNIN_VIDEOS.put(video_id, True, SIGNIN_VIDEO_TTL)
        return None
    if _note_signin(video_id, confirmed=False):  # failed with the cookies too: a real sign-in check
        raise YouTubeBlockedError
    return None


async def _extract_uncached(
    query: str,
    *,
    flat: bool,
    limit: int,
    quiet_errors: bool,
    plain: bool,
    playlist: bool = False,
    default_clients: bool = False,
) -> dict:
    def run(fast: bool) -> dict | None:
        opts = _ydl_opts(flat=flat, limit=limit, fast=fast, plain=plain, playlist=playlist)
        if quiet_errors:
            opts["logger"] = _SILENT
        with _ydl(opts) as ydl:
            return ydl.extract_info(query, download=False)

    youtube = is_youtube_query(query)
    if youtube and youtube_blocked():
        raise YouTubeBlockedError
    # (a list extraction is not its video's: no per-video sign-in or cookie handling)
    video_id = youtube_video_id(query) if youtube and not playlist else None
    # Cookies are for a user's request for a video that asked for a sign-in; speculative lookups
    # (autocomplete, look-ahead, warm-up) never use them, only what was resolved with them.
    # A flat lookup of a single video link (what /play does first) is that video's extraction.
    may_use_cookies = (
        (not flat or video_id is not None) and not _BACKGROUND.get() and cookie_fallback_enabled()
    )
    cookies_tried = False
    if video_id and (
        needs_cookies(video_id) or (_SIGNIN_BY_BACKGROUND.get(video_id) and may_use_cookies)
    ):
        # Known to need the cookies, or only a speculative lookup saw its sign-in check: this is
        # the user's request, so the cookies get their one try.
        if not may_use_cookies:
            raise YouTubeSignInError
        cookies_tried = True
        result = await _cookie_extract(video_id, plain=plain, quiet_errors=quiet_errors)
        if result:
            return _as_result(query, result)
        _SIGNIN_BY_BACKGROUND.pop(video_id)
        if result is False:  # over the hourly limit: skip it like any sign-in check
            raise YouTubeSignInError
    if video_id and _SIGNIN_VIDEOS.get(video_id):
        raise YouTubeSignInError
    retried = False
    try:
        try:
            info = await asyncio.to_thread(run, not (plain or default_clients))
        except yt_dlp.utils.DownloadError as e:
            # The fast client can't play everything (age limits, some regions, a per-video
            # sign-in check): try yt-dlp's own choice before giving up.
            if plain or default_clients or not (youtube and uses_fast_clients()):
                raise
            log.info(
                "Fast player client failed for %r (%s); retrying with the defaults",
                query,
                _short_error(e),
            )
            retried = True
            info = await asyncio.to_thread(run, False)
    except yt_dlp.utils.DownloadError as e:
        msg = _short_error(e)
        if youtube:
            # yt-dlp's own warnings are silenced; explain a likely cause of the failure instead.
            await asyncio.to_thread(check_pot_provider, quiet=True)
        if BOT_CHECK_RE.search(msg):
            found = YOUTUBE_ERROR_ID_RE.search(msg)
            video_id = found.group(1) if found else video_id or query
            if may_use_cookies and not cookies_tried and VIDEO_ID_RE.match(video_id):
                result = await _cookie_extract(video_id, plain=plain, quiet_errors=quiet_errors)
                if result:
                    return _as_result(query, result)
                if result is False:  # over the hourly limit: this video only, never the breaker
                    _SIGNIN_VIDEOS.put(video_id, True, SIGNIN_VIDEO_TTL)
                    raise YouTubeSignInError from e
            if _note_signin(video_id, confirmed=retried):
                raise YouTubeBlockedError from e
            raise YouTubeSignInError from e
        raise SourceError(f"Couldn't fetch the track: {msg}") from e
    if not info:
        raise SourceError("Nothing found.")
    return info


def is_youtube_link(text: str) -> bool:
    """Whether the user's input is a YouTube / YouTube Music URL."""
    text = text.strip().strip("<>")
    return bool(re.match(r"https?://", text, re.IGNORECASE)) and _host(text) in YOUTUBE_HOSTS


def plays_from_youtube(query: str) -> bool:
    """Whether the track(s) for this /play input will most likely be streamed from YouTube: a
    YouTube or Spotify link, or a song name (SoundCloud links and others are not)."""
    text = query.strip().strip("<>")
    if not re.match(r"https?://", text, re.IGNORECASE):
        return bool(text)
    return _host(text) in YOUTUBE_HOSTS or _host(text) in SPOTIFY_HOSTS


def is_youtube_query(query: str) -> bool:
    """Whether yt-dlp would have to contact YouTube for this link or search query."""
    return query.startswith("ytsearch") or is_youtube_link(query)


def _int(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


_EXPIRE_PATH_RE = re.compile(r"/expire/(\d+)(?:/|$)")


def stream_url_ttl(url: str | None, now: float | None = None) -> float:
    """Seconds a freshly resolved stream URL stays usable.

    YouTube (googlevideo) URLs carry their expiry as ``expire=<unix time>``; they are trusted until
    10 minutes before that, for at most an hour. Every other source keeps ``STREAM_URL_TTL``.
    """
    if not url:
        return STREAM_URL_TTL
    parsed = urlparse(url)
    if not (parsed.hostname or "").lower().endswith("googlevideo.com"):
        return STREAM_URL_TTL
    values = parse_qs(parsed.query).get("expire")
    expire = _int(values[0]) if values else None
    if expire is None and (m := _EXPIRE_PATH_RE.search(parsed.path)):
        expire = _int(m.group(1))
    if expire is None:
        return STREAM_URL_TTL
    remaining = expire - (time.time() if now is None else now) - YOUTUBE_URL_MARGIN
    return min(max(remaining, 0.0), YOUTUBE_URL_MAX_TTL)


def _consume_exception(task: asyncio.Future) -> None:
    """Mark a finished task's exception as retrieved (its awaiters may have given up)."""
    if not task.cancelled():
        task.exception()


def _text(value) -> str:
    """A metadata value as a stripped string ("" for anything that isn't text)."""
    return value.strip() if isinstance(value, str) else ""


@dataclass
class Track:
    title: str
    query: str  # URL or "ytsearch1:..." that yt-dlp can resolve
    # Free-text "artist - title" behind a "ytsearch1:" query: lets resolve() search SoundCloud
    # instead when YouTube is blocked.
    search_terms: str | None = None
    duration: int | None = None
    webpage_url: str | None = None
    thumbnail: str | None = None
    # What the panel shows: ``name``/``artist`` when the metadata is known (Spotify, or the
    # artist/track tags of yt-dlp), else the title is split; ``uploader`` is the channel/user.
    artist: str = ""
    name: str = ""
    uploader: str = ""
    requester: str = ""  # a mention of the member who asked for it
    requester_name: str = ""  # their display name (for footers, where a mention doesn't render)
    # Place in the order the tracks were queued in: what turning shuffle off goes back to.
    order: int = field(default=0, repr=False, compare=False)
    stream_url: str | None = None
    source_url: str | None = None  # page URL yt-dlp resolved this track to (what it downloads)
    headers: dict[str, str] = field(default_factory=dict)
    acodec: str | None = None  # audio codec of the resolved format, e.g. "opus"
    abr: float | None = None  # its average bitrate in kbps, if known
    plain: bool = False  # resolved/downloaded with the retry selection (PLAIN_AUDIO_FORMAT)
    default_clients: bool = False  # the fast client's URL of this track was refused
    resolved_at: float = 0.0
    ttl: float = STREAM_URL_TTL  # seconds after resolved_at that stream_url is still trusted
    # Names this track's cached audio file (see cache.py).
    uid: str = field(default_factory=lambda: uuid.uuid4().hex[:12], repr=False, compare=False)
    # yt-dlp info of the resolved video (JSON-safe): lets the download skip a second extraction.
    info: dict | None = field(default=None, repr=False)
    # "Loading…" reply that becomes the "Now playing" message once playback starts.
    status_message: discord.WebhookMessage | None = field(default=None, repr=False)
    # The lookup in progress, so concurrent resolve() calls (prefetch + playback) share one.
    _resolving: asyncio.Future | None = field(default=None, repr=False, compare=False)
    # An FFmpeg started ahead for this track (see player.WarmFFmpeg); the player takes it over.
    warm: object | None = field(default=None, repr=False, compare=False)
    # The YouTube video that YouTube Music's search picked for this song (see ytmusic.py).
    _match: ytmusic.Match | None = field(default=None, repr=False, compare=False)
    _matched: bool = field(default=False, repr=False, compare=False)
    # Persistent audio store (audiostore.py): the key of this track's file, the queries that led to
    # it ("q:<text>", "sp:<spotify id>") and what a repeat needs to rebuild a Spotify track.
    store_key: str | None = field(default=None, repr=False, compare=False)
    aliases: list[str] = field(default_factory=list, repr=False, compare=False)
    alias_meta: dict | None = field(default=None, repr=False, compare=False)

    def apply_info(self, info: dict, *, safe: dict | None = None) -> None:
        """Take over a lookup result; ``safe`` is ``info`` already made JSON-safe (it takes ~30 ms
        on the phone, so :meth:`_refresh` does that off the event loop)."""
        self.stream_url = info.get("url")
        self.acodec = info.get("acodec")
        self.abr = info.get("abr")
        self.source_url = info.get("webpage_url") or info.get("original_url") or self.source_url
        self.headers = info.get("http_headers") or {}
        if not self.search_terms:  # a Spotify track keeps its "Artist — Name" and metadata
            self.title = info.get("title") or self.title
            self.name = _text(info.get("track")) or self.name
            self.artist = _text(info.get("artist")) or self.artist
        self.uploader = (
            _text(info.get("channel") or info.get("uploader") or info.get("creator"))
            or self.uploader
        )
        self.duration = _int(info.get("duration")) or self.duration
        self.webpage_url = self.webpage_url or info.get("webpage_url")
        self.thumbnail = info.get("thumbnail") or self.thumbnail
        # JSON-safe, for ``--load-info-json``
        self.info = safe if safe is not None else yt_dlp.YoutubeDL.sanitize_info(info)
        self.resolved_at = time.monotonic()
        self.ttl = stream_url_ttl(self.stream_url)

    @property
    def fresh(self) -> bool:
        """Whether ``stream_url`` is resolved and still trusted (stream URLs expire)."""
        return bool(self.stream_url) and time.monotonic() - self.resolved_at < self.ttl

    @property
    def needs_lookup(self) -> bool:
        """Whether :meth:`resolve` has something to do before this track can be streamed (a track
        in the persistent store plays from its file instead)."""
        return not self.stored and not self.fresh

    @property
    def stored(self) -> bool:
        """Whether this track's audio is in the persistent store (no lookup is needed to play)."""
        return audiostore.STORE.has(self.store_key)

    async def resolve(self) -> None:
        """Make sure ``stream_url`` is fresh. Concurrent calls share a single lookup."""
        if self.fresh:
            return
        task = self._resolving
        if task is None or task.done():
            task = self._resolving = asyncio.ensure_future(self._refresh())
            task.add_done_callback(_consume_exception)
        # Shielded: a caller that gives up (e.g. a cancelled prefetch) doesn't abort the lookup.
        await asyncio.shield(task)

    async def retry_plain(self) -> None:
        """Look the track up again with yt-dlp's default clients and ``PLAIN_AUDIO_FORMAT``."""
        self.plain = True
        self.invalidate()
        await self.resolve()

    def lookup_url(self) -> str:
        """What :meth:`resolve` extracts for this track."""
        return self._match.url if self._match is not None else self.query

    def start_default_lookup(self) -> asyncio.Future:
        """Begin extracting with yt-dlp's default clients; a later :meth:`use_default_clients`
        takes that extraction over (or finds its result in the cache)."""
        task = asyncio.ensure_future(_extract(self.lookup_url(), flat=False, default_clients=True))
        task.add_done_callback(_consume_exception)
        return task

    async def use_default_clients(self) -> None:
        """The fast client's URL was refused: look the track up with the default clients."""
        self.default_clients = True
        self.stream_url = None
        for query in {self.query, self.lookup_url()}:
            _LOOKUPS.pop((query, False))
        await self.resolve()

    def drop_refused_url(self) -> bool:
        """While the fast client is refused, forget a URL it made; True if one was dropped."""
        if not (fast_refused() and is_fast_url(self.stream_url)) or self.stored:
            return False
        self.stream_url = None
        return True

    def invalidate(self) -> None:
        """The stream URL didn't work: forget it, and anything remembered about it."""
        self.stream_url = None
        forget_lookup(self.query)
        if self._match is not None:
            forget_lookup(self._match.url)

    async def _refresh(self) -> None:
        info = await self._lookup()
        safe = await asyncio.to_thread(yt_dlp.YoutubeDL.sanitize_info, info)
        self.apply_info(info, safe=safe)
        if not self.stream_url:
            raise SourceError(f"“{self.title}” has no audio stream.")

    async def _lookup(self) -> dict:
        if self.search_terms and self.query.startswith("ytsearch"):
            if not youtube_blocked():
                try:
                    return await self._extract_first()
                except (YouTubeBlockedError, YouTubeSignInError):
                    pass
            log.info("YouTube is unavailable; searching SoundCloud for %r", self.search_terms)
            info = await _soundcloud_fallback(self.search_terms, self.duration, self.title)
            # Keep webpage_url (e.g. the Spotify link); later resolves go straight to the track.
            self.query = info.get("webpage_url") or self.query
            return info
        return await self._extract_first()

    async def _song_match(self) -> ytmusic.Match | None:
        """The YouTube video YouTube Music lists for this (Spotify) song; searched once."""
        if not self._matched:
            self._matched = True
            if self.search_terms and self.query.startswith("ytsearch") and self.name:
                if self.artist or self.duration:  # a bare title is too ambiguous to trust
                    self._match = await ytmusic.find_video(self.artist, self.name, self.duration)
        return self._match

    async def _extract_first(self) -> dict:
        info = None
        if match := await self._song_match():
            try:
                info = await _extract(
                    match.url, flat=False, plain=self.plain, default_clients=self.default_clients
                )
            except YouTubeBlockedError:
                raise
            except SourceError as e:  # fall back to the plain search below
                log.info("Video %s for %r unusable (%s); searching", match.video_id, self.title, e)
                self._match = None
        if info is None:
            info = await _extract(
                self.query, flat=False, plain=self.plain, default_clients=self.default_clients
            )
        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise SourceError(f"Couldn't find audio for “{self.title}”.")
            info = entries[0]
        return info


class TrackList(list[Track]):
    """Result of :func:`resolve`; ``artist`` is set when the link was an artist page,
    ``playlist`` when it was a video in a YouTube playlist."""

    def __init__(
        self,
        tracks: Iterable[Track] = (),
        *,
        artist: str | None = None,
        latest: bool = False,
        playlist: str | None = None,
        note: str | None = None,
    ) -> None:
        super().__init__(tracks)
        self.artist = artist
        self.latest = latest  # the artist's newest tracks rather than the most popular ones
        self.playlist = playlist  # title of the YouTube playlist the tracks come from
        self.note = note  # something the user should be told besides what was added


# --------------------------------------------------------------------------- stored audio

YTM_TOKEN_RE = re.compile(r"^ytm:([\w-]{11})$")  # what the /play autocomplete offers for a song
VIDEO_ID_RE = re.compile(r"^[\w-]{11}$")


def expand_token(query: str) -> str:
    """``ytm:<video id>`` (a suggestion of the /play autocomplete) as the video's URL."""
    if m := YTM_TOKEN_RE.match(query):
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    return query


def youtube_video_id(url: str) -> str | None:
    """The video id of a link to a single YouTube video (watch, youtu.be, shorts), else None."""
    parsed = urlparse(url)
    host = _host(url)
    parts = [p for p in parsed.path.split("/") if p]
    video = ""
    if host == "youtu.be":
        video = parts[0] if parts else ""
    elif host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            video = (parse_qs(parsed.query).get("v") or [""])[0]
        elif len(parts) == 2 and parts[0] in ("shorts", "live"):
            video = parts[1]
    return video if VIDEO_ID_RE.match(video) else None


def is_stored_link(query: str) -> bool:
    """Whether ``query`` links a YouTube video whose audio is in the persistent store (it plays
    without contacting YouTube, also while the bot is on hold)."""
    video = youtube_video_id(expand_token(query.strip().strip("<>")))
    return video is not None and audiostore.STORE.has(audiostore.youtube_key(video))


def text_alias(text: str) -> str:
    return "q:" + " ".join(text.casefold().split())


def _attach_store(track: Track, key: str | None = None) -> bool:
    """Make ``track`` use its file of the persistent store (found by ``key`` or by its aliases),
    so playing it needs no lookup. False if there is no such file."""
    store = audiostore.STORE
    if key is None:
        for alias in track.aliases:
            if entry := store.alias_get(alias):
                key = entry["key"]
                break
    meta = store.meta(key)
    if meta is None:
        return False
    track.store_key = key
    track.acodec = meta.get("acodec")
    track.abr = meta.get("abr")
    track.source_url = track.source_url or meta.get("webpage_url")
    track.duration = track.duration or _int(meta.get("duration"))
    track.thumbnail = track.thumbnail or meta.get("thumbnail")
    # just enough for the player (WebM/Opus is read natively) and the store; a lookup replaces it
    track.info = {
        "id": meta.get("id"),
        "extractor_key": meta.get("extractor_key"),
        "ext": meta.get("ext"),
    }
    return True


def stored_track(key: str, *, query: str | None = None, alias: str | None = None) -> Track | None:
    """A track rebuilt from the persistent store (no network), None if its file isn't there."""
    store = audiostore.STORE
    meta = store.meta(key)
    if meta is None:
        return None
    alias_meta = (store.alias_get(alias) or {}).get("meta") if alias else None
    if alias_meta and alias_meta.get("name"):  # a Spotify track keeps its own title
        track = SpotifyResolver._make_track(
            alias_meta.get("artist", ""),
            alias_meta["name"],
            _int(alias_meta.get("duration")),
            alias_meta.get("link"),
        )
    else:
        link = meta.get("webpage_url") or query or ""
        track = Track(
            title=meta.get("title") or key,
            query=query or link,
            uploader=meta.get("uploader", ""),
            artist=meta.get("artist", ""),
            name=meta.get("name", ""),
            duration=_int(meta.get("duration")),
            webpage_url=link or None,
            thumbnail=meta.get("thumbnail"),
        )
    if alias and alias not in track.aliases:
        track.aliases.append(alias)
    return track if _attach_store(track, key) else None


async def prefetch(query: str, spotify: SpotifyResolver, session: aiohttp.ClientSession) -> bool:
    """Do ahead what /play ``query`` would do first, so that /play finds it in the caches: the
    extraction of a single YouTube video (of a playlist link only the linked video), or the lookup
    of a Spotify track. Best effort; True when something was (or already is) ready."""
    query = expand_token(query.strip().strip("<>"))
    if not re.match(r"https?://", query, re.IGNORECASE):
        return False
    host = _host(query)
    try:
        with background_lookups():  # a sign-in answering a guess must not open the breaker
            if host in YOUTUBE_HOSTS and (video := youtube_video_id(query)):
                if audiostore.STORE.has(audiostore.youtube_key(video)):
                    return True
                if youtube_blocked():
                    return False
                # what /play does with this link
                if youtube_list_link(query):
                    await _extract(_watch_url(video), flat=False)
                else:
                    await _extract(query, flat=True)
                return True
            if host in SPOTIFY_HOSTS and not youtube_blocked():
                tracks = await spotify.resolve(query, session)
                if len(tracks) == 1 and tracks.artist is None and not tracks[0].stored:
                    await tracks[0].resolve()
                    return True
    except (SourceError, aiohttp.ClientError, TimeoutError, OSError) as e:
        log.debug("Prefetch of %r failed: %s", query, e)
    return False


# --------------------------------------------------------------------------- YouTube / SoundCloud

SOUNDCLOUD_CANDIDATES = 10  # search results considered by the fallback
SOUNDCLOUD_MIN_DURATION = 35  # seconds; SoundCloud Go+ tracks are served as 30 s previews
SOUNDCLOUD_DURATION_TOLERANCE = 15  # seconds either way from the duration the metadata claims


def _plausible_duration(duration, expected: int | None) -> bool:
    """Whether a SoundCloud result of ``duration`` s could be the track (unknown passes)."""
    if duration is None:
        return True
    if duration <= SOUNDCLOUD_MIN_DURATION:
        return False
    return expected is None or abs(duration - expected) <= SOUNDCLOUD_DURATION_TOLERANCE


async def _soundcloud_fallback(terms: str, duration: int | None, title: str) -> dict:
    """yt-dlp info of the SoundCloud track that best matches ``terms``, for when YouTube is out.

    Takes the first search result of about the expected ``duration`` that isn't a preview snippet
    and can be extracted at all (DRM-protected, geo-blocked or removed tracks are skipped).
    """
    found = await _extract(
        f"scsearch{SOUNDCLOUD_CANDIDATES}:{terms}", flat=True, limit=SOUNDCLOUD_CANDIDATES
    )
    for entry in found.get("entries") or []:
        link = entry and (entry.get("url") or entry.get("webpage_url"))
        if not link or not _plausible_duration(entry.get("duration"), duration):
            continue
        try:
            info = await _extract(link, flat=False, quiet_errors=True)
        except SourceError as e:
            log.info("SoundCloud candidate %r skipped: %s", entry.get("title") or link, e)
            continue
        if "preview" in str(info.get("format_id")) or not _plausible_duration(
            info.get("duration"), duration
        ):
            continue
        return info
    raise SourceError(f"Couldn't find “{title}” on SoundCloud (YouTube is unavailable).")


# YouTube's placeholders for playlist entries that can't be played
UNAVAILABLE_TITLES = frozenset({"[Private video]", "[Deleted video]"})


def _flat_tracks(entries: Iterable[dict | None]) -> list[Track]:
    tracks = []
    for e in entries:
        if not e:
            continue
        link = e.get("webpage_url") or e.get("url")
        if not link or e.get("title") in UNAVAILABLE_TITLES:
            continue
        tracks.append(
            Track(
                title=e.get("title") or link,
                uploader=_text(e.get("channel") or e.get("uploader")),
                query=link,
                duration=_int(e.get("duration")),
                webpage_url=link,
                thumbnail=e.get("thumbnail"),
            )
        )
    return tracks


async def _resolve_ytdlp(url: str) -> list[Track]:
    info = await _extract(url, flat=True)
    if "entries" in info:
        entries = list(info["entries"])
        tracks = _flat_tracks(entries)
        _log_skipped(len(entries) - len(tracks), info.get("title") or url)
        if not tracks:
            raise SourceError("The playlist is empty or unavailable.")
        return tracks

    track = Track(title=info.get("title") or url, query=info.get("webpage_url") or url)
    track.apply_info(info)
    return [track]


def _log_skipped(count: int, title: str) -> None:
    if count:
        log.info("Skipped %d unavailable entries of playlist %r", count, title)


# --------------------------------------------------------------------------- playlist links
#
# watch?v=X&list=Y (also youtu.be/X?list=Y and music.youtube.com) queues the list from X on.

PRIVATE_LISTS = frozenset({"WL", "LL", "LM"})  # Watch later, liked videos / songs
PRIVATE_LIST_NOTE = "That list is private, so only the video was added."
FAILED_LIST_NOTE = "Couldn't load the playlist, so only the video was added."
LIST_ID_RE = re.compile(r"^[\w-]+$")


def youtube_list_link(url: str) -> tuple[str, str, int | None] | None:
    """(video id, list id, "index=" parameter) of a YouTube video link that names a list."""
    video = youtube_video_id(url)
    if video is None:
        return None
    params = parse_qs(urlparse(url).query)
    list_id = (params.get("list") or [""])[0]
    if not list_id and params.get("start_radio") == ["1"]:
        list_id = f"RD{video}"  # the video's own mix
    if not LIST_ID_RE.match(list_id):
        return None
    return video, list_id, _int((params.get("index") or [None])[0])


def _is_mix(list_id: str) -> bool:
    """An auto-generated, practically endless mix ("RDCLAK..." are ordinary curated playlists)."""
    return list_id.startswith("RD") and not list_id.startswith("RDCLAK")


def _watch_url(video: str) -> str:
    return f"https://www.youtube.com/watch?v={video}"


async def _video_track(video: str) -> Track:
    """The linked video, fully resolved (or from the persistent store)."""
    url = _watch_url(video)
    if track := stored_track(audiostore.youtube_key(video), query=url):
        return track
    info = await _extract(url, flat=False)
    track = Track(title=info.get("title") or url, query=info.get("webpage_url") or url)
    track.apply_info(info)
    return track


async def _list_tracks(video: str, list_id: str, index: int | None) -> tuple[list[Track], str]:
    """(tracks, title) of the list, starting at ``video``.

    A playlist that doesn't contain it starts at ``index`` (1-based), else at its beginning. A mix
    always starts with the video and has at most ``MIX_TRACKS`` tracks.
    """
    mix = _is_mix(list_id)
    skip = min(max((index or 1) - 1, 0), MAX_PLAYLIST_INDEX)
    if mix:  # only the watch page serves a mix; it may list some tracks before the video
        url, limit = f"{_watch_url(video)}&list={list_id}", 2 * MIX_TRACKS
    else:
        url = f"https://www.youtube.com/playlist?list={list_id}"
        limit = MAX_PLAYLIST_TRACKS + skip
    info = await _extract(url, flat=True, limit=limit, playlist=mix)
    entries = list(info.get("entries") or [])
    start = next((i for i, e in enumerate(entries) if e and e.get("id") == video), None)
    found = start is not None
    if not found:
        start = skip if not mix and skip < len(entries) else 0
    wanted = MIX_TRACKS if mix else MAX_PLAYLIST_TRACKS
    rest = entries[start:]
    title = info.get("title") or "the playlist"
    playable = _flat_tracks(rest)
    _log_skipped(len(rest) - len(playable), title)
    if mix and not found and playable:
        playable.insert(0, Track(title=_watch_url(video), query=_watch_url(video)))
    return playable[:wanted], title


async def _resolve_youtube_list(video: str, list_id: str, index: int | None) -> TrackList:
    """The list from the linked video on; that video is looked up at the same time as the list, so
    it can start at once. Just the video if the list is private or can't be read."""
    if list_id in PRIVATE_LISTS:
        return TrackList([await _video_track(video)], note=PRIVATE_LIST_NOTE)

    async def listed() -> tuple[list[Track], str]:
        try:
            return await _list_tracks(video, list_id, index)
        except SourceError as e:
            log.info("Playlist %s couldn't be loaded: %s", list_id, e)
            return [], ""

    async def linked() -> Track | SourceError:
        try:
            return await _video_track(video)
        except SourceError as e:
            return e

    (tracks, title), head = await asyncio.gather(listed(), linked())
    if not tracks:
        if isinstance(head, SourceError):
            raise head
        return TrackList([head], note=FAILED_LIST_NOTE)
    # (if the video's lookup failed, the player tries its entry again, and reports it)
    if isinstance(head, Track) and youtube_video_id(tracks[0].query) == video:
        tracks[0] = head
    return TrackList(tracks, playlist=title)


async def _search_youtube(text: str) -> list[Track]:
    info = None
    if match := await ytmusic.find_text(text):
        try:
            info = {"entries": [await _extract(match.url, flat=False)]}
        except YouTubeBlockedError:
            raise
        except SourceError as e:  # fall back to yt-dlp's own search
            log.info("Video %s for %r unusable (%s); searching", match.video_id, text, e)
    if info is None:
        info = await _extract(f"ytsearch1:{text}", flat=False)
    entries = [e for e in info.get("entries", []) if e]
    if not entries:
        raise SourceError(f"Nothing found for “{text}”.")
    e = entries[0]
    track = Track(title=e.get("title") or text, query=e.get("webpage_url") or f"ytsearch1:{text}")
    track.apply_info(e)
    return [track]


async def _search_text(text: str) -> list[Track]:
    """The first YouTube result for ``text``; SoundCloud's if YouTube is blocked."""
    if not youtube_blocked():
        try:
            return await _search_youtube(text)
        except (YouTubeBlockedError, YouTubeSignInError):
            pass
    info = await _soundcloud_fallback(text, None, text)
    track = Track(title=info.get("title") or text, query=info.get("webpage_url") or text)
    track.apply_info(info)
    return [track]


def _soundcloud_user(url: str) -> str | None:
    """The user slug if ``url`` is a SoundCloud artist page, else None."""
    parsed = urlparse(url)
    if _host(url) not in {"soundcloud.com", "m.soundcloud.com"}:  # not on.soundcloud.com
        return None
    m = SOUNDCLOUD_USER_RE.match(parsed.path)
    return m.group(1) if m and m.group(1).lower() not in SOUNDCLOUD_RESERVED else None


def _soundcloud_popular(user: str) -> tuple[str, list[dict]]:
    """The artist's "Popular tracks" from SoundCloud's API as (name, flat yt-dlp style entries).

    yt-dlp has no extractor for that list, so this borrows the client of its user extractor
    (including the web client_id it keeps up to date). It touches private yt-dlp members, so the
    caller falls back to the plain track list if it breaks.
    """
    with _ydl(_ydl_opts(flat=True)) as ydl:
        ie = ydl.get_info_extractor("SoundcloudUser")
        ie.set_downloader(ydl)
        ie.initialize()
        profile = ie._call_api(
            ie._resolv_url(f"{ie._BASE_URL}{user}"),
            user,
            "Downloading user info",
            headers=ie._HEADERS,
        )
        top = ie._call_api(
            f"{ie._API_V2_BASE}users/{profile['id']}/toptracks",
            user,
            "Downloading popular tracks",
            query={"limit": ARTIST_TOP_TRACKS},
            headers=ie._HEADERS,
        )
    entries = [
        {
            "title": t.get("title"),
            "webpage_url": t.get("permalink_url"),
            "duration": (_int(t.get("duration")) or 0) // 1000 or None,
            "thumbnail": t.get("artwork_url"),
        }
        for t in top.get("collection", [])
        if isinstance(t, dict)
    ]
    return profile.get("username") or user, entries


async def _resolve_soundcloud_artist(user: str) -> TrackList:
    """The artist's popular tracks, or their newest uploads if that list can't be fetched."""
    try:
        name, entries = await asyncio.to_thread(_soundcloud_popular, user)
        tracks = _flat_tracks(entries)[:ARTIST_TOP_TRACKS]
        if tracks:
            return TrackList(tracks, artist=name)
    except Exception as e:  # yt-dlp internals or the API may change
        log.warning("SoundCloud popular tracks failed for %s: %s", user, e)

    info = await _extract(
        f"https://soundcloud.com/{user}/tracks", flat=True, limit=ARTIST_TOP_TRACKS
    )
    tracks = _flat_tracks(info.get("entries") or [])
    if not tracks:
        raise SourceError("This SoundCloud artist has no tracks.")
    name = re.sub(r"\s*\(\w+\)$", "", info.get("title") or "") or user  # "Name (Tracks)"
    return TrackList(tracks, artist=name, latest=True)


def _youtube_channel_videos(url: str) -> str | None:
    """The ``/videos`` tab URL if ``url`` is a YouTube channel page, else None."""
    if _host(url) not in {"youtube.com", "m.youtube.com"}:
        return None
    m = YOUTUBE_CHANNEL_RE.match(urlparse(url).path)
    return f"https://www.youtube.com{m.group(1)}/videos" if m else None


async def _resolve_youtube_channel(videos_url: str) -> TrackList:
    """The channel's most popular videos (its "Popular videos" playlist), else the latest ones.

    yt-dlp ignores the ``?sort=p`` option of the Videos tab, so the popular list is taken from
    the auto-generated playlist ``UULP`` + the channel ID without its ``UC`` prefix.
    """
    info = await _extract(videos_url, flat=True, limit=ARTIST_TOP_TRACKS)
    entries = info.get("entries") or []
    latest = True
    channel_id = str(info.get("channel_id") or "")
    if channel_id.startswith("UC"):
        try:
            popular = await _extract(
                f"https://www.youtube.com/playlist?list=UULP{channel_id[2:]}",
                flat=True,
                limit=ARTIST_TOP_TRACKS,
            )
        except SourceError as e:
            log.warning("YouTube popular videos failed for %s: %s", channel_id, e)
        else:
            if popular.get("entries"):
                entries, latest = popular["entries"], False
    tracks = _flat_tracks(entries)[:ARTIST_TOP_TRACKS]
    if not tracks:
        raise SourceError("This YouTube channel has no videos.")
    name = info.get("channel") or info.get("uploader") or info.get("title") or videos_url
    return TrackList(tracks, artist=name, latest=latest)


# --------------------------------------------------------------------------- Spotify


SPOTIFY_TRACK_TTL = 10 * 60  # a looked-up Spotify track link is remembered this long
_SPOTIFY_TRACKS: TTLCache[list] = TTLCache(128)  # track id -> its (artist, name, ...) tuples


class SpotifyResolver:
    """Spotify doesn't allow streaming, so we read track metadata and find the audio on YouTube."""

    def __init__(self, client_id: str | None, client_secret: str | None) -> None:
        self.sp = None
        if client_id and client_secret:
            import spotipy
            from spotipy.cache_handler import MemoryCacheHandler
            from spotipy.oauth2 import SpotifyClientCredentials

            self.sp = spotipy.Spotify(
                auth_manager=SpotifyClientCredentials(
                    client_id, client_secret, cache_handler=MemoryCacheHandler()
                ),
                requests_timeout=10,
            )

    async def resolve(self, url: str, session: aiohttp.ClientSession) -> TrackList:
        if urlparse(url).hostname == "spotify.link":
            async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
                url = str(resp.url)

        m = SPOTIFY_RE.search(url)
        if not m:
            raise SourceError("Only Spotify track, album, playlist and artist links are supported.")
        kind, sid = m.groups()
        if kind == "track" and (entry := audiostore.STORE.alias_get(f"sp:{sid}")):
            if track := stored_track(entry["key"], alias=f"sp:{sid}"):  # played before
                return TrackList([track])

        artist: str | None = None
        limit = ARTIST_TOP_TRACKS if kind == "artist" else MAX_PLAYLIST_TRACKS
        if kind == "artist":
            artist, items = await self._resolve_artist(sid, session)
        else:
            items = await self._resolve_items(kind, sid, url, session)

        tracks = [self._make_track(*item) for item in items[:limit]]
        if not tracks:
            raise SourceError("This Spotify link has no tracks.")
        return TrackList(tracks, artist=artist)

    async def _resolve_items(self, kind: str, sid: str, url: str, session: aiohttp.ClientSession):
        """Track tuples of a track, album or playlist: the API first, then the public pages.

        The API refuses private, editorial and algorithmic playlists (404) and may return nothing;
        the embed page still lists those. Without API credentials only the pages are used.
        """
        if kind == "track" and (known := _SPOTIFY_TRACKS.get(sid)) is not None:
            return known  # looked at a moment ago (the /play autocomplete does that ahead)
        items = await self._resolve_items_uncached(kind, sid, url, session)
        if kind == "track":
            _SPOTIFY_TRACKS.put(sid, items, SPOTIFY_TRACK_TTL)
        return items

    async def _resolve_items_uncached(
        self, kind: str, sid: str, url: str, session: aiohttp.ClientSession
    ):
        api_failed = False
        if self.sp is not None:
            try:
                items = await asyncio.to_thread(self._fetch_api, kind, sid)
            except Exception as e:  # spotipy raises several exception types
                log.warning("Spotify API error for %s %s: %s", kind, sid, e)
                api_failed = True
            else:
                if items:
                    return items
                log.info(
                    "Spotify API returned no tracks for %s %s, trying the embed page", kind, sid
                )

        if kind == "track":
            try:
                return [await self._scrape_track(url, sid, session)]
            except SourceError:
                if self.sp is None:
                    raise
        else:
            found = await self._scrape_list(kind, sid, session)
            if found and found[1]:
                items = found[1]
                log.info(
                    "Spotify %s %s read from its embed page: %d tracks (the page may list at most "
                    "about 100)",
                    kind,
                    sid,
                    len(items),
                )
                return items

        if self.sp is None and kind != "track":
            raise SourceError(
                f"Couldn't read this Spotify {kind}. It may be private or unavailable. "
                "Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET to give the bot more to try."
            )
        if api_failed:
            raise SourceError(f"Couldn't read this Spotify {kind}: it is private or unavailable.")
        raise SourceError("This Spotify link has no tracks.")

    async def _resolve_artist(self, sid: str, session: aiohttp.ClientSession):
        """(name, top tracks): embed page first (the real top tracks), then the API."""
        found = await self._scrape_artist(sid, session)
        if found:
            return found
        if self.sp is None:
            raise SourceError(
                "Spotify artist links need SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET "
                "in the bot's settings."
            )
        try:  # top-tracks endpoint, then search (see _fetch_artist_api)
            return await asyncio.to_thread(self._fetch_artist_api, sid)
        except Exception as e:  # spotipy raises several exception types
            log.warning("Spotify API error: %s", e)
            raise SourceError("Spotify returned no data for this artist.") from e

    @staticmethod
    def _make_track(artist: str, name: str, duration: int | None, link: str | None) -> Track:
        track = Track(
            artist=artist,
            name=name,
            title=f"{artist} — {name}" if artist else name,
            query=f"ytsearch1:{artist} - {name} audio",
            search_terms=f"{artist} - {name}" if artist else name,
            duration=duration,
            webpage_url=link,
        )
        m = SPOTIFY_RE.search(link or "")
        if m and m.group(1) == "track":  # remembered with its audio, see audiostore.py
            track.aliases = [f"sp:{m.group(2)}"]
            track.alias_meta = {"artist": artist, "name": name, "duration": duration, "link": link}
            _attach_store(track)
        return track

    async def search_track(self, text: str) -> Track | None:
        """Find a track by free text via the Spotify API; None if unavailable or not found."""
        if self.sp is None:
            return None
        try:
            found = await asyncio.to_thread(self.sp.search, q=text, type="track", limit=1)
            items = found["tracks"]["items"]
        except Exception as e:  # spotipy raises several exception types
            log.warning("Spotify search failed for %r: %s", text, e)
            return None
        item = self._api_item(items[0]) if items else None
        return self._make_track(*item) if item else None

    @staticmethod
    def _api_item(t: dict | None) -> tuple[str, str, int | None, str | None] | None:
        """(artists, name, duration in seconds, Spotify URL) from an API track object."""
        if not t or t.get("type", "track") != "track" or not t.get("name"):
            return None
        artists = ", ".join(a["name"] for a in t.get("artists", []) if a.get("name"))
        duration = _int(t.get("duration_ms"))
        return (
            artists,
            t["name"],
            duration // 1000 if duration else None,
            (t.get("external_urls") or {}).get("spotify"),
        )

    @staticmethod
    def _playlist_entry(entry: dict | None) -> dict | None:
        """The track object of a playlist entry: ``item`` (current API), else ``track`` (older)."""
        if not isinstance(entry, dict):
            return None
        return entry.get("item") or entry.get("track")

    def _fetch_api(self, kind: str, sid: str) -> list[tuple[str, str, int | None, str | None]]:
        sp = self.sp
        raw: list[dict] = []
        if kind == "track":
            raw = [sp.track(sid)]
        elif kind == "album":
            page = sp.album_tracks(sid, limit=50)
            raw.extend(page["items"])
            while page.get("next") and len(raw) < MAX_PLAYLIST_TRACKS:
                page = sp.next(page)
                raw.extend(page["items"])
        else:
            page = sp.playlist_items(sid, limit=100, additional_types=("track",))
            raw.extend(self._playlist_entry(i) for i in page["items"])
            while page.get("next") and len(raw) < MAX_PLAYLIST_TRACKS:
                page = sp.next(page)
                raw.extend(self._playlist_entry(i) for i in page["items"])

        return [item for t in raw if (item := self._api_item(t))]

    def _fetch_artist_api(
        self, sid: str
    ) -> tuple[str, list[tuple[str, str, int | None, str | None]]]:
        """(artist name, their top tracks)."""
        sp = self.sp
        name = sp.artist(sid)["name"]
        try:
            raw = sp.artist_top_tracks(sid, country="US")["tracks"]
        except Exception as e:  # restricted for development-mode apps since 2025
            log.info("Spotify top-tracks endpoint unavailable (%s), using search", e)
            raw = self._search_artist_tracks(sid, name)
        return name, [item for t in raw if (item := self._api_item(t))]

    def _search_artist_tracks(self, sid: str, name: str) -> list[dict]:
        """The artist's tracks from the search results (most relevant first)."""
        query = f'artist:"{name.replace(chr(34), "")}"'
        found: list[dict] = []
        seen: set[str] = set()
        # Development-mode apps get at most 10 results per page, often fewer after filtering.
        for offset in range(0, 50, 10):
            page = self.sp.search(q=query, type="track", limit=10, offset=offset)["tracks"]["items"]
            for t in page:
                if not t or sid not in {a.get("id") for a in t.get("artists", [])}:
                    continue
                key = str(t.get("name", "")).casefold()
                if key not in seen:
                    seen.add(key)
                    found.append(t)
            if len(found) >= ARTIST_TOP_TRACKS or not page:
                break
        return found[:ARTIST_TOP_TRACKS]

    @staticmethod
    async def _fetch_page(session: aiohttp.ClientSession, url: str, user_agent: str) -> str | None:
        try:
            async with session.get(url, headers={"User-Agent": user_agent}) as resp:
                if resp.status != 200:
                    return None
                return await resp.text()
        except (TimeoutError, aiohttp.ClientError) as e:
            log.warning("Spotify page fetch failed (%s): %s", url, e)
            return None

    @staticmethod
    def _embed_entity(page: str) -> dict | None:
        """The embed page carries its track/artist as JSON in __NEXT_DATA__."""
        m = NEXT_DATA_RE.search(page)
        if not m:
            return None
        try:
            data = json.loads(m.group(1))
            entity = data["props"]["pageProps"]["state"]["data"]["entity"]
        except (ValueError, KeyError, TypeError):
            return None
        return entity if isinstance(entity, dict) else None

    @staticmethod
    def _parse_embed(page: str) -> tuple[str, str, int | None] | None:
        entity = SpotifyResolver._embed_entity(page)
        if entity is None:
            return None
        name = str(entity.get("name") or entity.get("title") or "").strip()
        if not name:
            return None
        artists = entity.get("artists")
        names = [
            str(a["name"]).strip()
            for a in (artists if isinstance(artists, list) else [])
            if isinstance(a, dict) and a.get("name")
        ]
        duration_ms = _int(entity.get("duration"))
        return ", ".join(names), name, duration_ms // 1000 if duration_ms else None

    @staticmethod
    def _parse_main(page: str) -> tuple[str, str, int | None] | None:
        """The main page has OpenGraph/music meta tags and a descriptive <title>."""
        meta: dict[str, str] = {}
        for tag in META_TAG_RE.findall(page):
            attrs = {k.lower(): html.unescape(a or b) for k, a, b in META_ATTR_RE.findall(tag)}
            key = attrs.get("property") or attrs.get("name")
            if key and "content" in attrs:
                meta.setdefault(key.lower(), attrs["content"])

        name = meta.get("og:title", "").strip()
        artist = meta.get("music:musician_description", "").strip()
        if not artist:
            # og:description looks like "Artist · Album · Song · 2021"
            artist = meta.get("og:description", "").split(" · ")[0].strip()
        if not name or not artist:
            t = TITLE_TAG_RE.search(page)
            parsed = TITLE_PARSE_RE.match(html.unescape(t.group(1)).strip()) if t else None
            if parsed:
                name = name or parsed.group(1).strip()
                artist = artist or parsed.group(2).strip()
        if not name:
            return None
        duration = _int(meta.get("music:duration"))
        return artist, name, duration or None

    @staticmethod
    async def _scrape_track(url: str, sid: str, session: aiohttp.ClientSession):
        """Fallback without API keys: read the embed page, then the public page's tags."""
        embed = await SpotifyResolver._fetch_page(
            session, f"https://open.spotify.com/embed/track/{sid}", USER_AGENT
        )
        found = SpotifyResolver._parse_embed(embed) if embed else None
        opened = embed is not None
        if not found:
            main = await SpotifyResolver._fetch_page(
                session, f"https://open.spotify.com/track/{sid}", BOT_USER_AGENT
            )
            opened = opened or main is not None
            found = SpotifyResolver._parse_main(main) if main else None
        if not found:
            if not opened:
                raise SourceError("Couldn't open the Spotify page.")
            raise SourceError("Couldn't read the track title from Spotify.")
        artist, name, duration = found
        return artist, name, duration, url

    @staticmethod
    def _parse_list_embed(page: str):
        """(name, tracks) from an artist/playlist/album embed page, whose ``trackList`` has them."""
        entity = SpotifyResolver._embed_entity(page)
        listed = entity.get("trackList") if entity else None
        name = str(entity.get("name") or entity.get("title") or "").strip() if entity else ""
        if not name or not isinstance(listed, list):
            return None
        items = []
        for t in listed:
            title = str(t.get("title") or "").strip() if isinstance(t, dict) else ""
            if not title or t.get("entityType", "track") != "track":
                continue
            track_id = str(t.get("uri") or "").rpartition(":")[2]
            duration_ms = _int(t.get("duration"))
            items.append(
                (
                    str(t.get("subtitle") or "").replace("\xa0", " ").strip(),  # "A,\xa0B"
                    title,
                    duration_ms // 1000 if duration_ms else None,
                    f"https://open.spotify.com/track/{track_id}" if track_id else None,
                )
            )
        return name, items

    @staticmethod
    async def _scrape_artist(sid: str, session: aiohttp.ClientSession):
        """Fallback without API keys: the artist embed page lists their top tracks."""
        page = await SpotifyResolver._fetch_page(
            session, f"https://open.spotify.com/embed/artist/{sid}", USER_AGENT
        )
        found = SpotifyResolver._parse_list_embed(page) if page else None
        return found if found and found[1] else None

    @staticmethod
    async def _scrape_list(kind: str, sid: str, session: aiohttp.ClientSession):
        """(name, tracks) of a playlist or album from its embed page, None if unreadable."""
        page = await SpotifyResolver._fetch_page(
            session, f"https://open.spotify.com/embed/{kind}/{sid}", USER_AGENT
        )
        return SpotifyResolver._parse_list_embed(page) if page else None


# --------------------------------------------------------------------------- start-up warm-up

# A well-known music video (not "Me at the zoo": YouTube puts a sign-in check on that one).
PREWARM_VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


async def prewarm(spotify: SpotifyResolver | None = None) -> None:
    """Pay the one-time costs of the first track lookup in the background, after start-up.

    The first extraction in a process imports YouTube's extractor and builds a ``YoutubeDL``, the
    first one with yt-dlp's default clients starts the JavaScript runtime cold, and the first
    YouTube Music search creates its client; FFmpeg's files and Spotify's token are cold too. That
    made the first /play after a restart about 2 s slower. Every step is best effort.
    """

    async def step(name: str, work) -> None:
        began = time.monotonic()
        try:
            await work
        except Exception as e:  # a failed warm-up changes nothing: the real lookup tries again
            log.info("Warm-up of %s failed: %s", name, e)
        else:
            log.info("Warmed up %s in %.1fs", name, time.monotonic() - began)

    def ffmpeg() -> None:
        subprocess.run(
            ["ffmpeg", "-version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )

    async def lookup() -> None:
        info = await _extract(PREWARM_VIDEO, flat=False)
        # Refused from the start: the first track then goes to the default clients at once.
        if uses_fast_clients() and info and is_fast_url(info.get("url")):
            await _check_fast_url(info)

    async def youtube() -> None:
        if youtube_blocked():
            return
        with background_lookups():  # whatever YouTube answers must never open the breaker
            await step("the YouTube lookup", lookup())
            if uses_fast_clients():  # the fallback path: its JavaScript runtime starts cold
                await step(
                    "the YouTube fallback lookup",
                    _extract(PREWARM_VIDEO, flat=False, default_clients=True),
                )

    work = [
        youtube(),
        step("FFmpeg", asyncio.to_thread(ffmpeg)),
        step("YouTube Music search", ytmusic.find_video("Rick Astley", "Never Gonna Give You Up")),
        step("YouTube Music suggestions", ytmusic.suggest("rick astley never gonna")),
    ]
    if spotify is not None and spotify.sp is not None:
        token = spotify.sp.auth_manager.get_access_token
        work.append(step("the Spotify token", asyncio.to_thread(token, as_dict=False)))
    await asyncio.gather(*work)


# --------------------------------------------------------------------------- entry point


async def _none() -> None:
    return None


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


async def resolve(
    query: str, spotify: SpotifyResolver, session: aiohttp.ClientSession
) -> TrackList:
    query = expand_token(query.strip().strip("<>"))
    if not query:
        raise SourceError("Empty query.")

    if not re.match(r"https?://", query, re.IGNORECASE):
        alias = text_alias(query)  # typed before and played: its audio is in the store
        if entry := audiostore.STORE.alias_get(alias):
            if track := stored_track(entry["key"], alias=alias):
                return TrackList([track])
        # Spotify names the song, YouTube Music finds its video: ask both at the same time.
        track, video = await asyncio.gather(
            spotify.search_track(query),
            ytmusic.find_text(query) if not youtube_blocked() else _none(),
        )
        if track is None:
            found = await _search_text(query)
            if found:
                found[0].aliases.append(alias)
            return TrackList(found)
        if (
            video is not None
            and track.name
            and ytmusic.agrees(video, track.artist, track.name, track.duration)
        ):
            track._match, track._matched = video, True  # no second search for this song
        track.aliases.append(alias)
        return TrackList([track])

    host = _host(query)
    if host in SPOTIFY_HOSTS:
        return await spotify.resolve(query, session)
    if user := _soundcloud_user(query):
        return await _resolve_soundcloud_artist(user)
    if channel := _youtube_channel_videos(query):
        return await _resolve_youtube_channel(channel)
    if host in YOUTUBE_HOSTS and (link := youtube_list_link(query)):
        return await _resolve_youtube_list(*link)
    if host in YOUTUBE_HOSTS and (video := youtube_video_id(query)):
        if track := stored_track(
            audiostore.youtube_key(video), query=f"https://www.youtube.com/watch?v={video}"
        ):
            return TrackList([track])  # played before: no lookup at all
    if host in YOUTUBE_HOSTS or host in SOUNDCLOUD_HOSTS:
        return TrackList(await _resolve_ytdlp(query))
    raise SourceError("Only YouTube, SoundCloud and Spotify links are supported.")
