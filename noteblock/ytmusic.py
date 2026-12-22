"""Finding the YouTube video of a song through YouTube Music's search (``ytmusicapi``, no login).

yt-dlp's ``ytsearch1:`` runs a full extraction of the first web search hit, which is often a lyric
video, a cover or a live version, and costs a few seconds on a phone. YouTube Music's "songs"
filter lists the official audio releases with their artists and exact duration, so the right video
can be picked by title, artist and duration, and its stream is then looked up directly. Everything
here is best effort: no good match, an error or a slow answer returns None and the caller searches
with yt-dlp as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher

from .ttlcache import TTLCache

log = logging.getLogger(__name__)

SEARCH_LIMIT = 5  # results looked at per search
SUGGEST_LIMIT = 8  # songs offered while a /play query is typed
SUGGEST_TIMEOUT = 2.4  # Discord wants an autocomplete answer within 3 s
SUGGEST_TTL = 10 * 60
SEARCH_TIMEOUT = 6.0  # seconds before giving up on one search (yt-dlp's search takes over)
DURATION_TOLERANCE = 10  # seconds either way from the duration the metadata claims
MIN_SCORE = 0.65
MATCH_TTL = 24 * 60 * 60  # a found video stays the answer for this long
FAILURES_BEFORE_PAUSE = 3  # errors in a row that switch the lookup off for a while
PAUSE_SECONDS = 5 * 60

# "(feat. X)", "[Remastered]" and trailing " - Remastered 2011" / " - Radio Edit" style noise
_BRACKETS_RE = re.compile(r"[(\[{][^)\]}]*[)\]}]")
_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:\d{4}\s+)?(?:remaster(?:ed)?|radio edit|single version|album version|"
    r"live|mono|stereo|version)\b.*$",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[\W_]+")


@dataclass(frozen=True)
class Match:
    """The YouTube video chosen for a song."""

    video_id: str
    title: str
    artists: str
    duration: int | None
    score: float

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def normalize(text: str) -> str:
    """Lower-case words of ``text`` without brackets, edition suffixes and punctuation."""
    text = unicodedata.normalize("NFKC", text or "")
    text = _BRACKETS_RE.sub(" ", text)
    text = _SUFFIX_RE.sub("", text)
    return _NON_WORD_RE.sub(" ", text.casefold()).strip()


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:  # "song" vs "song feat other"
        return 0.9
    return SequenceMatcher(None, a, b).ratio()


def _artist_names(result: dict) -> list[str]:
    artists = result.get("artists")
    return [
        str(a["name"])
        for a in (artists if isinstance(artists, list) else [])
        if isinstance(a, dict) and a.get("name")
    ]


def _score(result: dict, artists: list[str], name: str, duration: int | None) -> float | None:
    """How well a YouTube Music "song" result fits; None when it can't be the song."""
    video_id = result.get("videoId")
    title = normalize(str(result.get("title") or ""))
    if not video_id or not title:
        return None
    found = result.get("duration_seconds")
    if duration and isinstance(found, int) and found > 0:
        if abs(found - duration) > DURATION_TOLERANCE:
            return None
        duration_term = 1.0 - abs(found - duration) / (2 * DURATION_TOLERANCE)
    else:
        duration_term = 0.5  # unknown on either side: neither for nor against
    title_sim = _similarity(normalize(name), title)
    if title_sim < 0.6:
        return None
    theirs = [normalize(a) for a in _artist_names(result)]
    ours = [normalize(a) for a in artists]
    artist_sim = max((_similarity(a, b) for a in ours for b in theirs), default=0.0)
    return 0.6 * title_sim + 0.25 * artist_sim + 0.15 * duration_term


def pick_best(
    results: Iterable[dict], artists: str, name: str, duration: int | None
) -> Match | None:
    """The result that best fits a song with these ``artists`` ("A, B"), ``name`` and duration."""
    wanted = [a.strip() for a in artists.split(",") if a.strip()]
    best: tuple[float, dict] | None = None
    for result in results:
        if not isinstance(result, dict):
            continue
        score = _score(result, wanted, name, duration)
        if score is not None and (best is None or score > best[0]):
            best = (score, result)
    if best is None or best[0] < MIN_SCORE:
        return None
    score, result = best
    found = result.get("duration_seconds")
    return Match(
        video_id=str(result["videoId"]),
        title=str(result.get("title") or ""),
        artists=", ".join(_artist_names(result)),
        duration=found if isinstance(found, int) else None,
        score=score,
    )


def pick_for_text(results: Iterable[dict], text: str) -> Match | None:
    """The first "song" result whose artist + title covers (nearly) every word of free ``text``."""
    words = normalize(text).split()
    if not words:
        return None
    for result in results:
        if not isinstance(result, dict) or not result.get("videoId"):
            continue
        found = normalize(" ".join([*_artist_names(result), str(result.get("title") or "")]))
        have = set(found.split())
        covered = sum(1 for w in words if w in have)
        if covered / len(words) >= 0.8:
            duration = result.get("duration_seconds")
            return Match(
                video_id=str(result["videoId"]),
                title=str(result.get("title") or ""),
                artists=", ".join(_artist_names(result)),
                duration=duration if isinstance(duration, int) else None,
                score=covered / len(words),
            )
    return None


def agrees(match: Match, artists: str, name: str, duration: int | None) -> bool:
    """Whether ``match`` is plausibly the song ``name`` by ``artists`` ("A, B", of about
    ``duration`` seconds)."""
    if _similarity(normalize(name), normalize(match.title)) < 0.6:
        return False
    ours = [normalize(a) for a in artists.split(",") if a.strip()]
    theirs = [normalize(a) for a in match.artists.split(",") if a.strip()]
    if ours and theirs and max(_similarity(a, b) for a in ours for b in theirs) < 0.6:
        return False
    if duration and match.duration:
        return abs(match.duration - duration) <= DURATION_TOLERANCE
    return True


_client = None
_client_lock = threading.Lock()  # creating the client, and one search at a time
# The /play autocomplete has a client of its own: a search for suggestions never makes the
# search for a track that is about to play wait for the lock.
_suggest_client = None
_suggest_lock = threading.Lock()
_failures = 0
_paused_until = 0.0
_MATCHES: TTLCache[Match | None] = TTLCache(1024)


def enabled() -> bool:
    """Whether the lookup is on (``NOTEBLOCK_YTMUSIC=0`` turns it off) and not paused by errors."""
    if (os.getenv("NOTEBLOCK_YTMUSIC") or "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return time.monotonic() >= _paused_until


def _new_client(timeout: float):
    import functools

    import requests
    from ytmusicapi import YTMusic

    # its own session: the default one waits up to 30 s, a stuck request would hold the
    # lock (and every later search) that long
    session = requests.Session()
    session.request = functools.partial(session.request, timeout=timeout)
    return YTMusic(requests_session=session)


def _search_blocking(query: str) -> list[dict]:
    global _client
    with _client_lock:
        if _client is None:
            _client = _new_client(SEARCH_TIMEOUT - 1)
        return _client.search(query, filter="songs", limit=SEARCH_LIMIT) or []


def _suggest_blocking(query: str, limit: int) -> list[dict]:
    global _suggest_client
    with _suggest_lock:
        if _suggest_client is None:
            _suggest_client = _new_client(SUGGEST_TIMEOUT - 0.3)
        return _suggest_client.search(query, filter="songs", limit=limit) or []


async def _search(query: str) -> list[dict] | None:
    """Raw "songs" results of ``query``; None if the search failed (counted, see PAUSE_SECONDS)."""
    global _failures, _paused_until
    try:
        results = await asyncio.wait_for(
            asyncio.to_thread(_search_blocking, query), timeout=SEARCH_TIMEOUT
        )
    except Exception as e:  # ImportError, network errors, parsing changes: all mean "use yt-dlp"
        _failures += 1
        log.info("YouTube Music search failed for %r (%s: %s)", query, type(e).__name__, e)
        if _failures >= FAILURES_BEFORE_PAUSE:
            _failures = 0
            _paused_until = time.monotonic() + PAUSE_SECONDS
            log.warning("YouTube Music search keeps failing; using yt-dlp's search for a while")
        return None
    _failures = 0
    return results


async def find_video(artists: str, name: str, duration: int | None = None) -> Match | None:
    """The YouTube video of the song ``name`` by ``artists``, None if there is no good match."""
    if not enabled():
        return None
    key = (artists.casefold(), name.casefold(), duration)
    if (hit := _MATCHES.get(key)) is not None:
        return hit
    results = await _search(f"{artists} {name}".strip())
    if results is None:
        return None
    match = pick_best(results, artists, name, duration)
    if match is not None:
        _MATCHES.put(key, match, MATCH_TTL)
    return match


async def find_text(text: str) -> Match | None:
    """The YouTube video for a free-text query when the first songs clearly match it."""
    if not enabled():
        return None
    key = ("text", text.casefold())
    if (hit := _MATCHES.get(key)) is not None:
        return hit
    results = await _search(text)
    match = pick_for_text(results, text) if results else None
    if match is not None:
        _MATCHES.put(key, match, MATCH_TTL)
    return match


@dataclass(frozen=True)
class Suggestion:
    """A song offered by the /play autocomplete."""

    video_id: str
    title: str
    artists: str
    duration: int | None

    @property
    def token(self) -> str:
        """What /play receives when this is chosen (see ``sources.expand_token``)."""
        return f"ytm:{self.video_id}"

    @property
    def label(self) -> str:
        """``Artist - Title (m:ss)``, at most 100 characters (Discord's limit for a choice)."""
        length = ""
        if self.duration:
            minutes, seconds = divmod(self.duration, 60)
            length = f" ({minutes}:{seconds:02})"
        text = " - ".join(p for p in (self.artists, self.title) if p) or self.video_id
        if len(text) + len(length) > 100:
            text = text[: 100 - len(length) - 3].rstrip() + "..."
        return text + length


def suggestions_from(results: Iterable[dict], limit: int = SUGGEST_LIMIT) -> list[Suggestion]:
    found: list[Suggestion] = []
    seen: set[str] = set()
    for result in results:
        if not isinstance(result, dict):
            continue
        video_id = str(result.get("videoId") or "")
        title = str(result.get("title") or "").strip()
        if not re.fullmatch(r"[\w-]{11}", video_id) or not title or video_id in seen:
            continue
        seen.add(video_id)
        duration = result.get("duration_seconds")
        found.append(
            Suggestion(
                video_id,
                title,
                ", ".join(_artist_names(result)),
                duration if isinstance(duration, int) and duration > 0 else None,
            )
        )
        if len(found) >= limit:
            break
    return found


_SUGGESTIONS: TTLCache[list[Suggestion]] = TTLCache(256)


def cached_suggestions(text: str) -> list[Suggestion] | None:
    return _SUGGESTIONS.get(" ".join(text.casefold().split()))


async def suggest(text: str, limit: int = SUGGEST_LIMIT) -> list[Suggestion] | None:
    """Songs for the text typed so far (YouTube Music "songs"), None if the search failed or
    took too long. Remembered per text; failures don't count towards pausing the track lookup."""
    if not enabled():
        return None
    key = " ".join(text.casefold().split())
    if (hit := _SUGGESTIONS.get(key)) is not None:
        return hit
    try:
        results = await asyncio.wait_for(
            asyncio.to_thread(_suggest_blocking, text, limit), timeout=SUGGEST_TIMEOUT
        )
    except Exception as e:  # network, parsing, timeout: the autocomplete just offers the text
        log.info("YouTube Music suggestions failed for %r (%s: %s)", text, type(e).__name__, e)
        return None
    found = suggestions_from(results, limit)
    _SUGGESTIONS.put(key, found, SUGGEST_TTL)
    return found
