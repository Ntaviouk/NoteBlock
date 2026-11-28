"""Turning user input (YouTube / SoundCloud / Spotify links or plain text) into playable tracks."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import aiohttp
import yt_dlp

log = logging.getLogger(__name__)

MAX_PLAYLIST_TRACKS = 100
STREAM_URL_TTL = 5 * 60  # seconds a resolved stream URL is trusted before re-extracting
# Prefer Opus so the player can remux it as-is instead of re-encoding. Shared by the extraction
# (Track.resolve) and the yt-dlp download process so both pick the same format.
AUDIO_FORMAT = "bestaudio[acodec=opus]/bestaudio/best"

YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
SOUNDCLOUD_HOSTS = {"soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.link"}

SPOTIFY_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[\w-]+/)?(track|album|playlist)/([A-Za-z0-9]+)"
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


def _cookie_file() -> str | None:
    data = os.getenv("YTDLP_COOKIES")
    if not data:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(data)
    return f.name


_COOKIE_FILE = _cookie_file()


def ytdlp_cli_args() -> list[str]:
    """Arguments for ``python -m yt_dlp`` that make it stream the best audio track to stdout."""
    args = [
        *("-f", AUDIO_FORMAT),
        *("-o", "-"),
        "--quiet",
        "--no-warnings",
        "--no-part",
        "--no-playlist",
        *("--source-address", "0.0.0.0"),  # same IPv4 address as the extraction (URLs are IP-bound)
    ]
    if _COOKIE_FILE:
        args += ["--cookies", _COOKIE_FILE]
    return args


def _ydl_opts(*, flat: bool) -> dict:
    opts = {
        "format": AUDIO_FORMAT,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,  # watch?v=X&list=Y -> just the video; /playlist?list=Y still works
        "source_address": "0.0.0.0",
        "extractor_retries": 2,
    }
    if flat:
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = MAX_PLAYLIST_TRACKS
    if _COOKIE_FILE:
        opts["cookiefile"] = _COOKIE_FILE
    return opts


async def _extract(query: str, *, flat: bool) -> dict:
    def run() -> dict | None:
        with yt_dlp.YoutubeDL(_ydl_opts(flat=flat)) as ydl:
            return ydl.extract_info(query, download=False)

    try:
        info = await asyncio.to_thread(run)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e).removeprefix("ERROR: ")
        raise SourceError(f"Couldn't fetch the track: {msg[:300]}") from e
    if not info:
        raise SourceError("Nothing found.")
    return info


def _int(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass
class Track:
    title: str
    query: str  # URL or "ytsearch1:..." that yt-dlp can resolve
    duration: int | None = None
    webpage_url: str | None = None
    thumbnail: str | None = None
    requester: str = ""
    stream_url: str | None = None
    source_url: str | None = None  # page URL yt-dlp resolved this track to (what it downloads)
    headers: dict[str, str] = field(default_factory=dict)
    acodec: str | None = None  # audio codec of the resolved format, e.g. "opus"
    abr: float | None = None  # its average bitrate in kbps, if known
    resolved_at: float = 0.0

    def apply_info(self, info: dict) -> None:
        self.stream_url = info.get("url")
        self.acodec = info.get("acodec")
        self.abr = info.get("abr")
        self.source_url = info.get("webpage_url") or info.get("original_url") or self.source_url
        self.headers = info.get("http_headers") or {}
        self.title = info.get("title") or self.title
        self.duration = _int(info.get("duration")) or self.duration
        self.webpage_url = self.webpage_url or info.get("webpage_url")
        self.thumbnail = info.get("thumbnail") or self.thumbnail
        self.resolved_at = time.monotonic()

    async def resolve(self) -> None:
        """Make sure ``stream_url`` is fresh (stream URLs expire)."""
        if self.stream_url and time.monotonic() - self.resolved_at < STREAM_URL_TTL:
            return
        info = await _extract(self.query, flat=False)
        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise SourceError(f"Couldn't find audio for “{self.title}”.")
            info = entries[0]
        self.apply_info(info)
        if not self.stream_url:
            raise SourceError(f"“{self.title}” has no audio stream.")


# --------------------------------------------------------------------------- YouTube / SoundCloud


async def _resolve_ytdlp(url: str) -> list[Track]:
    info = await _extract(url, flat=True)
    if "entries" in info:
        tracks = []
        for e in info["entries"]:
            if not e:
                continue
            link = e.get("webpage_url") or e.get("url")
            if not link:
                continue
            tracks.append(
                Track(
                    title=e.get("title") or link,
                    query=link,
                    duration=_int(e.get("duration")),
                    webpage_url=link,
                    thumbnail=e.get("thumbnail"),
                )
            )
        if not tracks:
            raise SourceError("The playlist is empty or unavailable.")
        return tracks

    track = Track(title=info.get("title") or url, query=info.get("webpage_url") or url)
    track.apply_info(info)
    return [track]


async def _search_youtube(text: str) -> list[Track]:
    info = await _extract(f"ytsearch1:{text}", flat=False)
    entries = [e for e in info.get("entries", []) if e]
    if not entries:
        raise SourceError(f"Nothing found for “{text}”.")
    e = entries[0]
    track = Track(title=e.get("title") or text, query=e.get("webpage_url") or f"ytsearch1:{text}")
    track.apply_info(e)
    return [track]


# --------------------------------------------------------------------------- Spotify


class SpotifyResolver:
    """Spotify doesn't allow streaming, so we read track metadata and find the audio on YouTube."""

    def __init__(self, client_id: str | None, client_secret: str | None) -> None:
        self.sp = None
        if client_id and client_secret:
            import spotipy
            from spotipy.oauth2 import SpotifyClientCredentials

            self.sp = spotipy.Spotify(
                auth_manager=SpotifyClientCredentials(client_id, client_secret),
                requests_timeout=10,
            )

    async def resolve(self, url: str, session: aiohttp.ClientSession) -> list[Track]:
        if urlparse(url).hostname == "spotify.link":
            async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
                url = str(resp.url)

        m = SPOTIFY_RE.search(url)
        if not m:
            raise SourceError("Only Spotify track, album and playlist links are supported.")
        kind, sid = m.groups()

        if self.sp is not None:
            try:
                items = await asyncio.to_thread(self._fetch_api, kind, sid)
            except Exception as e:  # spotipy raises several exception types
                log.warning("Spotify API error: %s", e)
                raise SourceError("Spotify returned no data (private playlist?).") from e
        elif kind == "track":
            items = [await self._scrape_track(url, sid, session)]
        else:
            raise SourceError(
                "Spotify albums and playlists need SPOTIFY_CLIENT_ID and "
                "SPOTIFY_CLIENT_SECRET in the bot's settings."
            )

        tracks = [self._make_track(*item) for item in items[:MAX_PLAYLIST_TRACKS]]
        if not tracks:
            raise SourceError("This Spotify link has no tracks.")
        return tracks

    @staticmethod
    def _make_track(artist: str, name: str, duration: int | None, link: str | None) -> Track:
        return Track(
            title=f"{artist} — {name}" if artist else name,
            query=f"ytsearch1:{artist} - {name} audio",
            duration=duration,
            webpage_url=link,
        )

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
            raw.extend(i.get("track") for i in page["items"])
            while page.get("next") and len(raw) < MAX_PLAYLIST_TRACKS:
                page = sp.next(page)
                raw.extend(i.get("track") for i in page["items"])

        return [item for t in raw if (item := self._api_item(t))]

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
    def _parse_embed(page: str) -> tuple[str, str, int | None] | None:
        """The embed page carries the track as JSON in __NEXT_DATA__."""
        m = NEXT_DATA_RE.search(page)
        if not m:
            return None
        try:
            data = json.loads(m.group(1))
            entity = data["props"]["pageProps"]["state"]["data"]["entity"]
        except (ValueError, KeyError, TypeError):
            return None
        if not isinstance(entity, dict):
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


# --------------------------------------------------------------------------- entry point


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


async def resolve(
    query: str, spotify: SpotifyResolver, session: aiohttp.ClientSession
) -> list[Track]:
    query = query.strip().strip("<>")
    if not query:
        raise SourceError("Empty query.")

    if not re.match(r"https?://", query, re.IGNORECASE):
        track = await spotify.search_track(query)
        return [track] if track else await _search_youtube(query)

    host = _host(query)
    if host in SPOTIFY_HOSTS:
        return await spotify.resolve(query, session)
    if host in YOUTUBE_HOSTS or host in SOUNDCLOUD_HOSTS:
        return await _resolve_ytdlp(query)
    raise SourceError("Only YouTube, SoundCloud and Spotify links are supported.")
