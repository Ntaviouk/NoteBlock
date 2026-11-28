"""Turning user input (YouTube / SoundCloud / Spotify links or plain text) into playable tracks."""

from __future__ import annotations

import asyncio
import html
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

YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
SOUNDCLOUD_HOSTS = {"soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.link"}

SPOTIFY_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[\w-]+/)?(track|album|playlist)/([A-Za-z0-9]+)"
)
META_RE = re.compile(r'<meta\s+property="og:(title|description)"\s+content="([^"]*)"')
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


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


def _ydl_opts(*, flat: bool) -> dict:
    opts = {
        "format": "bestaudio/best",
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
        raise SourceError(f"Не вдалося отримати трек: {msg[:300]}") from e
    if not info:
        raise SourceError("Нічого не знайдено.")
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
    headers: dict[str, str] = field(default_factory=dict)
    resolved_at: float = 0.0

    def apply_info(self, info: dict) -> None:
        self.stream_url = info.get("url")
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
                raise SourceError(f"Не знайшов аудіо для «{self.title}».")
            info = entries[0]
        self.apply_info(info)
        if not self.stream_url:
            raise SourceError(f"У «{self.title}» немає аудіопотоку.")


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
            raise SourceError("Плейлист порожній або недоступний.")
        return tracks

    track = Track(title=info.get("title") or url, query=info.get("webpage_url") or url)
    track.apply_info(info)
    return [track]


async def _search_youtube(text: str) -> list[Track]:
    info = await _extract(f"ytsearch1:{text}", flat=False)
    entries = [e for e in info.get("entries", []) if e]
    if not entries:
        raise SourceError(f"Нічого не знайдено за запитом «{text}».")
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
            raise SourceError("Підтримуються лише посилання Spotify на трек, альбом або плейлист.")
        kind, sid = m.groups()

        if self.sp is not None:
            try:
                items = await asyncio.to_thread(self._fetch_api, kind, sid)
            except Exception as e:  # spotipy raises several exception types
                log.warning("Spotify API error: %s", e)
                raise SourceError("Spotify не віддав дані (приватний плейлист?).") from e
        elif kind == "track":
            items = [await self._scrape_track(url, session)]
        else:
            raise SourceError(
                "Для альбомів і плейлистів Spotify потрібні SPOTIFY_CLIENT_ID і "
                "SPOTIFY_CLIENT_SECRET у налаштуваннях бота."
            )

        tracks = []
        for artist, name, duration, link in items[:MAX_PLAYLIST_TRACKS]:
            full = f"{artist} — {name}" if artist else name
            tracks.append(
                Track(
                    title=full,
                    query=f"ytsearch1:{artist} - {name} audio",
                    duration=duration,
                    webpage_url=link,
                )
            )
        if not tracks:
            raise SourceError("У цьому Spotify-посиланні немає треків.")
        return tracks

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

        result = []
        for t in raw:
            if not t or t.get("type", "track") != "track" or not t.get("name"):
                continue
            artists = ", ".join(a["name"] for a in t.get("artists", []) if a.get("name"))
            duration = _int(t.get("duration_ms"))
            result.append(
                (
                    artists,
                    t["name"],
                    duration // 1000 if duration else None,
                    (t.get("external_urls") or {}).get("spotify"),
                )
            )
        return result

    @staticmethod
    async def _scrape_track(url: str, session: aiohttp.ClientSession):
        """Fallback without API keys: read the public page's OpenGraph tags."""
        async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status != 200:
                raise SourceError("Не вдалося відкрити сторінку Spotify.")
            page = await resp.text()
        meta = {k: html.unescape(v) for k, v in META_RE.findall(page)}
        name = meta.get("title")
        if not name:
            raise SourceError("Не вдалося прочитати назву треку зі Spotify.")
        # og:description looks like "Artist · Album · Song · 2021"
        artist = meta.get("description", "").split(" · ")[0].strip()
        return artist, name, None, url


# --------------------------------------------------------------------------- entry point


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


async def resolve(
    query: str, spotify: SpotifyResolver, session: aiohttp.ClientSession
) -> list[Track]:
    query = query.strip().strip("<>")
    if not query:
        raise SourceError("Порожній запит.")

    if not re.match(r"https?://", query, re.IGNORECASE):
        return await _search_youtube(query)

    host = _host(query)
    if host in SPOTIFY_HOSTS:
        return await spotify.resolve(query, session)
    if host in YOUTUBE_HOSTS or host in SOUNDCLOUD_HOSTS:
        return await _resolve_ytdlp(query)
    raise SourceError("Підтримуються посилання YouTube, SoundCloud і Spotify.")
