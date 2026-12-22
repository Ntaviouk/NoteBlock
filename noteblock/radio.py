"""Internet radio: the Radio Browser station directory, a live stream source and the session.

:class:`RadioBrowser` searches https://www.radio-browser.info (free, no key). :class:`RadioAudio`
plays a station's stream through FFmpeg like the music sources do, so pause, the elapsed time and
the audio filters work the same way. :class:`RadioSession` is the radio mode of one server's
:class:`~noteblock.player.GuildPlayer`: the playing station, the browsing history and the list
offered in the panel's dropdown (the panel itself is in ``radio_ui.py``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import aiohttp
import discord

from .filters import NO_FILTERS, FilterSet, audio_options
from .panel import fit
from .player import DEVNULL, BufferedOpusAudio, GuildPlayer

log = logging.getLogger(__name__)

USER_AGENT = "NoteBlock/1.0 (+https://github.com/Ntaviouk/NoteBlock)"
ANY_SERVER = "all.api.radio-browser.info"  # DNS round-robin over the working mirrors
KNOWN_SERVERS = ("de1.api.radio-browser.info", "de2.api.radio-browser.info")
SERVERS_TTL = 3600  # seconds the mirror list is reused
TRY_TIMEOUT = 4  # seconds one mirror gets
TOTAL_BUDGET = 12  # seconds all the tries of a request may take
OFFLINE_RETRY = 60  # seconds before the API is tried again after the disk copy was used
UNREACHABLE = "Radio Browser isn't reachable right now. Try again later."
POPULAR_POOL = 500  # the most voted stations a random pick is made from
POPULAR_TTL = 30 * 60  # seconds the pool is reused
LIST_SIZE = 25  # stations in the panel's dropdown (Discord's limit)
HISTORY_SIZE = 10  # stations remembered for the << button
MAX_ATTEMPTS = 3  # stations tried in a row before giving up
STABLE_AFTER = 30  # seconds a stream must have played for its end not to count as a failure
# What a station URL (or its HLS playlist) may make FFmpeg open: no file:, concat:, data:...
PROTOCOLS = "http,https,tcp,tls,crypto"
STREAM_TIMEOUT = 10  # seconds to wait for the first audio of a station
LOGO_TIMEOUT = 2  # seconds a station logo gets to prove it is an image
LOGO_MAX_URL = 2000  # Discord rejects longer image URLs
LOGO_CACHE_SIZE = 2000  # logo verdicts remembered (URL -> usable)

_HOST = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*\.radio-browser\.info$")

# ISO 3166 code -> common names (lower case, comma separated) for the /radio country option.
_COUNTRY_NAMES = {
    "UA": "ukraine,україна,украина", "PL": "poland,polska", "DE": "germany,deutschland",
    "FR": "france", "GB": "united kingdom,uk,england,britain,great britain",
    "US": "united states,usa,america", "IT": "italy", "ES": "spain", "PT": "portugal",
    "NL": "netherlands", "BE": "belgium", "CH": "switzerland", "AT": "austria",
    "SE": "sweden", "NO": "norway", "FI": "finland", "DK": "denmark", "IE": "ireland",
    "CZ": "czechia,czech republic", "SK": "slovakia", "HU": "hungary", "RO": "romania",
    "BG": "bulgaria", "GR": "greece", "TR": "turkey", "LT": "lithuania", "LV": "latvia",
    "EE": "estonia", "MD": "moldova", "RU": "russia,россия", "BY": "belarus",
    "CA": "canada", "MX": "mexico", "BR": "brazil", "AR": "argentina", "AU": "australia",
    "NZ": "new zealand", "JP": "japan", "CN": "china", "IN": "india",
    "KR": "south korea,korea",
}  # fmt: skip
COUNTRIES = {n: code for code, names in _COUNTRY_NAMES.items() for n in names.split(",")}


class RadioError(Exception):
    """The station directory can't be used right now; the message is safe to show."""


def logo_url(value: object) -> str:
    """``value`` if it is a usable http(s) image URL for an embed thumbnail, else ``""``."""
    url = str(value or "").strip()
    if not url or len(url) >= LOGO_MAX_URL or url.casefold() in ("null", "none", "undefined"):
        return ""
    if not url.lower().startswith(("http://", "https://")) or any(c.isspace() for c in url):
        return ""
    return url


_logo_verdicts: dict[str, bool] = {}  # URL -> serves an image (filled by check_logo)


def logo_ok(url: str) -> bool:
    """Whether ``url`` was checked and is an image (False while unknown: render without it)."""
    return bool(url) and _logo_verdicts.get(url, False)


async def check_logo(session: aiohttp.ClientSession | None, url: str) -> bool | None:
    """Fetch only the headers of ``url``; True if 200 and ``image/*``. Cached per URL.

    Returns None when ``url`` was already checked, so callers know nothing changed.
    """
    if not url or session is None or url in _logo_verdicts:
        return None
    try:
        async with session.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=aiohttp.ClientTimeout(total=LOGO_TIMEOUT),
        ) as resp:
            ok = resp.status == 200 and resp.content_type.startswith("image/")
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
        ok = False
    if len(_logo_verdicts) >= LOGO_CACHE_SIZE:
        _logo_verdicts.pop(next(iter(_logo_verdicts)))
    _logo_verdicts[url] = ok
    return ok


@dataclass(frozen=True)
class Station:
    uuid: str
    name: str
    url: str
    country: str = ""
    countrycode: str = ""
    codec: str = ""
    bitrate: int = 0
    tags: tuple[str, ...] = ()
    hls: bool = False
    homepage: str = ""
    favicon: str = ""  # the station's logo URL ("" if none / unusable)

    @classmethod
    def from_json(cls, data: dict) -> Station | None:
        url = (data.get("url_resolved") or data.get("url") or "").strip()
        uuid = str(data.get("stationuuid") or "").strip()
        name = " ".join(str(data.get("name") or "").split())
        if not uuid or not url.lower().startswith(("http://", "https://")):
            return None
        tags = tuple(t.strip() for t in str(data.get("tags") or "").split(",") if t.strip())
        try:
            bitrate = max(int(data.get("bitrate") or 0), 0)
        except (TypeError, ValueError):
            bitrate = 0
        return cls(
            uuid=uuid,
            name=name or "Unnamed station",
            url=url,
            country=str(data.get("country") or "").strip(),
            countrycode=str(data.get("countrycode") or "").strip().upper(),
            codec=str(data.get("codec") or "").strip().upper(),
            bitrate=bitrate,
            tags=tags,
            hls=bool(data.get("hls")),
            homepage=str(data.get("homepage") or "").strip(),
            favicon=logo_url(data.get("favicon")),
        )

    @property
    def format(self) -> str:
        """``MP3 128k``, ``HLS``, ... (what is known about the stream)."""
        codec = "HLS" if self.hls else (self.codec if self.codec != "UNKNOWN" else "")
        rate = f"{self.bitrate}k" if self.bitrate else ""
        return " ".join(x for x in (codec, rate) if x)


# --------------------------------------------------------------------------- Radio Browser


def country_params(country: str) -> dict[str, str]:
    """Search parameters for a country given as a 2-letter code or a (common) name."""
    country = " ".join(country.split())
    if not country:
        return {}
    if len(country) == 2 and country.isalpha():
        return {"countrycode": country.upper()}
    code = COUNTRIES.get(country.casefold())
    return {"countrycode": code} if code else {"country": country}


class RadioUnavailable(RadioError):
    """Every Radio Browser mirror failed."""


def _matches(station: Station, name: str, tag: str, params: dict[str, str]) -> bool:
    """The local counterpart of a Radio Browser search (case-insensitive substrings)."""
    if name and name.casefold() not in station.name.casefold():
        return False
    if tag and not any(tag.casefold() in t.casefold() for t in station.tags):
        return False
    if "countrycode" in params and station.countrycode != params["countrycode"]:
        return False
    return not (
        "country" in params and params["country"].casefold() not in station.country.casefold()
    )


def _cache_path() -> Path:
    base = os.getenv("NOTEBLOCK_CACHE_DIR")
    return (
        Path(base) / "radio_pool.json"
        if base
        else Path.home() / ".cache" / "noteblock" / "radio_pool.json"
    )


class RadioBrowser:
    """Minimal client of the Radio Browser API (https://api.radio-browser.info).

    The directory is mirrored and the mirrors are flaky, so a request tries them one after the
    other. The popular stations are also kept on disk; when no mirror answers, searches and random
    picks are served from that copy (``offline`` tells the caller).
    """

    def __init__(
        self, session: aiohttp.ClientSession | None, cache_file: Path | None = None
    ) -> None:
        self.session = session
        self.cache_file = cache_file or _cache_path()
        self.offline = False  # the last answer came from the disk copy
        self._servers: list[str] = []
        self._servers_at = float("-inf")  # when the list was fetched (monotonic)
        self._servers_retry = 0.0  # no new attempt before this time
        self._good: str | None = None  # the mirror that answered last
        self._pool: list[Station] = []
        self._pool_at = 0.0
        self._disk: list[Station] | None = None  # the disk copy, loaded once

    # -- mirrors

    async def _discover(self, deadline: float) -> None:
        """Refresh the list of API servers (at most once per SERVERS_TTL; failures are quiet)."""
        now = time.monotonic()
        if (self._servers and now - self._servers_at < SERVERS_TTL) or now < self._servers_retry:
            return
        try:
            rows = await self._fetch(ANY_SERVER, "/json/servers", None, deadline)
            names = {str(r.get("name", "")).lower() for r in rows if isinstance(r, dict)}
            servers = sorted(n for n in names if _HOST.match(n))
        except (RadioUnavailable, TypeError) as e:
            log.info("Radio Browser server list unavailable (%s)", e)
            self._servers_retry = time.monotonic() + 60
            return
        if servers:
            self._servers, self._servers_at = servers, time.monotonic()

    async def _fetch(self, host: str, path: str, params: dict | None, deadline: float):
        """One try on one mirror: the decoded JSON, RadioUnavailable on any failure."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise RadioUnavailable("out of time")
        try:
            async with self.session.get(
                f"https://{host}{path}",
                params=params,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=min(TRY_TIMEOUT, left)),
            ) as resp:
                resp.raise_for_status()
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as e:
            raise RadioUnavailable(f"{host}: {e}") from e

    async def _get(self, path: str, params: dict | None = None):
        """GET ``path`` from the mirrors (the last good one first) until one answers."""
        if self.session is None:
            raise RadioError("The radio is not available.")
        deadline = time.monotonic() + TOTAL_BUDGET
        await self._discover(deadline)
        hosts = list(dict.fromkeys([ANY_SERVER, *self._servers, *KNOWN_SERVERS]))
        random.shuffle(hosts)
        if self._good in hosts:
            hosts.remove(self._good)
            hosts.insert(0, self._good)
        error: Exception | None = None
        for host in hosts:
            try:
                data = await self._fetch(host, path, params, deadline)
            except RadioUnavailable as e:
                log.info("Radio Browser request failed: %s", e)
                error = e
                if time.monotonic() >= deadline:
                    break
                continue
            self._good = host
            return data
        self._servers_at = float("-inf")  # look the mirrors up again next time
        raise RadioUnavailable(UNREACHABLE) from error

    # -- disk copy

    def _save_pool(self, stations: list[Station]) -> None:
        data = {"saved": time.time(), "stations": [asdict(s) for s in stations]}
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        except OSError as e:
            log.warning("Can't save the radio cache: %s", e)

    def _load_pool(self) -> list[Station]:
        """The stations saved on disk (empty if there is no usable copy)."""
        if self._disk is None:
            self._disk = []
            try:
                rows = json.loads(self.cache_file.read_text(encoding="utf-8"))["stations"]
                for row in rows:
                    row["tags"] = tuple(row.get("tags") or ())
                    self._disk.append(Station(**row))
            except (OSError, ValueError, KeyError, TypeError) as e:
                if not isinstance(e, FileNotFoundError):
                    log.warning("Can't read the radio cache: %s", e)
                self._disk = []
        return self._disk

    def _offline_pool(self) -> list[Station]:
        return self._pool or self._load_pool()

    # -- queries

    async def search(
        self,
        *,
        name: str = "",
        tag: str = "",
        country: str = "",
        order: str = "clickcount",
        limit: int = LIST_SIZE,
    ) -> list[Station]:
        """Working stations (by popularity, or ``order="random"``); one per station name.

        With no mirror reachable the saved popular stations are filtered instead.
        """
        try:
            found = await self._search_api(name, tag, country, order, limit)
        except RadioUnavailable:
            pool = self._offline_pool()
            if not pool:
                self.offline = False
                raise
            self.offline = True
            params = country_params(country)
            found = [s for s in pool if _matches(s, name.strip(), tag.strip(), params)]
            if order == "random":
                random.shuffle(found)
            return found[:limit]
        self.offline = False
        return found

    async def _search_api(
        self, name: str, tag: str, country: str, order: str, limit: int
    ) -> list[Station]:
        params: dict[str, str | int] = {
            "hidebroken": "true",
            "lastcheckok": 1,
            "order": order,
            "reverse": "false" if order in ("random", "name") else "true",
            "limit": limit * 2 if limit < POPULAR_POOL else limit,  # headroom for duplicates
        }
        if name.strip():
            params["name"] = name.strip()
        if tag.strip():
            params["tag"] = tag.strip()
        params.update(country_params(country))
        rows = await self._get("/json/stations/search", params)
        if not isinstance(rows, list):
            raise RadioError("Radio Browser returned something unexpected.")
        found: list[Station] = []
        seen: set[str] = set()
        for row in rows:
            station = Station.from_json(row) if isinstance(row, dict) else None
            if station is None or station.name.casefold() in seen:
                continue
            seen.add(station.name.casefold())
            found.append(station)
            if len(found) >= limit:
                break
        return found

    async def popular(self) -> list[Station]:
        """The most voted stations (cached for a while): the pool of random picks."""
        if self._pool and time.monotonic() - self._pool_at <= POPULAR_TTL:
            self.offline = False
            return self._pool
        try:
            pool = await self._search_api("", "", "", "votes", POPULAR_POOL)
        except RadioUnavailable:
            pool = self._offline_pool()
            if not pool:
                self.offline = False
                raise
            self.offline = True
            self._pool, self._pool_at = pool, time.monotonic() - POPULAR_TTL + OFFLINE_RETRY
            return pool
        self.offline = False
        if pool:
            self._pool, self._pool_at = pool, time.monotonic()
            self._disk = pool
            await asyncio.to_thread(self._save_pool, pool)
        return pool

    async def random_list(self, count: int = LIST_SIZE) -> list[Station]:
        pool = await self.popular()
        return random.sample(pool, k=min(count, len(pool)))

    async def click(self, station: Station) -> None:
        """Count a listen (the API asks clients to do it); best effort, skipped when offline."""
        if self.offline:
            return
        try:
            await self._get(f"/json/url/{station.uuid}")
        except RadioError:
            pass


# --------------------------------------------------------------------------- audio


class RadioAudio(BufferedOpusAudio):
    """A live stream re-encoded to Opus at ``bitrate`` kbps, with the filters ``filters``.

    FFmpeg reconnects by itself after short dropouts. ``start`` only sets where the elapsed time
    begins (a stream restarted by a filter change keeps counting); the elapsed time is real time,
    whatever the filters do to the speed.
    """

    prebuffer_timeout = STREAM_TIMEOUT

    def __init__(
        self,
        url: str,
        *,
        bitrate: int,
        start: float = 0.0,
        filters: FilterSet = NO_FILTERS,
    ) -> None:
        self._init_buffer(start, filters)
        self._speed = 1.0
        super().__init__(
            url,
            bitrate=bitrate,
            before_options=(
                "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
                f"-rw_timeout {STREAM_TIMEOUT * 1_000_000} -user_agent NoteBlock/1.0 "
                f"-protocol_whitelist {PROTOCOLS}"
            ),
            options=audio_options(filters),
            stderr=DEVNULL,  # dead stations are expected; don't spam the log
        )


# --------------------------------------------------------------------------- session


@dataclass
class RadioSession:
    """The radio mode of one :class:`GuildPlayer` (kept while the player lives)."""

    player: GuildPlayer
    running: bool = False
    current: Station | None = None
    stations: list[Station] = field(default_factory=list)  # the panel's dropdown
    criteria: dict[str, str] = field(default_factory=dict)  # the search behind it
    history: list[Station] = field(default_factory=list)
    cursor: int = -1  # index in `history` of the station that plays
    source: RadioAudio | None = None
    offline: bool = False  # the stations come from the saved copy, not from the API

    def __post_init__(self) -> None:
        self._token = 0  # identifies the stream whose end is meant (see _after)
        self._failures = 0  # streams in a row that failed to start or died early
        self._lock = asyncio.Lock()  # one start/switch at a time
        self._tasks: set[asyncio.Task] = set()

    # -- state

    @property
    def browser(self) -> RadioBrowser:
        return self.player.bot.radio_browser

    @property
    def elapsed(self) -> float:
        """Seconds the current station has been playing (frozen while paused)."""
        return self.source.position if self.source is not None else 0.0

    @property
    def hist_label(self) -> str:
        return f"{self.cursor + 1}/{len(self.history)}" if self.history else "-"

    def _vc(self) -> discord.VoiceClient | None:
        vc = self.player.guild.voice_client
        return vc if isinstance(vc, discord.VoiceClient) else None

    def set_list(self, stations: list[Station], criteria: dict[str, str]) -> None:
        self.stations = stations[:LIST_SIZE]
        self.criteria = {k: v for k, v in criteria.items() if v}

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=f"radio-{name}-{self.player.guild.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- streams

    async def _open(self, station: Station, start: float = 0.0) -> RadioAudio | None:
        """A pre-buffered source of ``station``; None if it gave no audio."""
        vc = self._vc()
        if vc is None:
            return None
        try:
            source = await asyncio.to_thread(
                RadioAudio,
                station.url,
                bitrate=self.player._bitrate(vc),
                start=start,
                filters=self.player.filters,
            )
            if await GuildPlayer._buffered(source):
                return source
        except Exception as e:  # FFmpeg missing, a broken pipe, ...
            log.warning("Can't open %s: %s", station.name, e)
        else:
            log.info("No audio from %s (%s)", station.name, station.url)
        return None

    def _play(self, source: RadioAudio, station: Station, *, keep_pause: bool = False) -> bool:
        """Hand ``source`` to the voice client (the previous stream is stopped and cleaned up)."""
        vc = self._vc()
        if vc is None:
            source.cleanup()
            return False
        paused = keep_pause and vc.is_paused()
        self._token += 1
        token = self._token
        if vc.is_playing() or vc.is_paused():
            vc.stop()  # its player thread cleans the old source up; its end is ignored (token)
        try:
            vc.play(source, after=lambda error: self._after(token, error))
        except discord.ClientException as e:
            log.error("vc.play failed: %s", e)
            threading.Thread(target=source.cleanup, daemon=True).start()
            return False
        if paused:
            vc.pause()
        self.source, self.current = source, station
        return True

    def _after(self, token: int, error: Exception | None) -> None:  # voice thread
        if error:
            log.warning("Radio stream error: %s", error)
        self.player.bot.loop.call_soon_threadsafe(self._ended, token)

    def _ended(self, token: int) -> None:
        if token == self._token and self.running:
            self._spawn(self._recover(), "recover")

    def _push(self, station: Station) -> None:
        """Make ``station`` the newest history entry, dropping what lies "forward" of the cursor."""
        del self.history[self.cursor + 1 :]
        self.history.append(station)
        del self.history[:-HISTORY_SIZE]
        self.cursor = len(self.history) - 1

    async def _switched(self, station: Station) -> None:
        self._spawn(self.browser.click(station), "click")
        self._spawn(self._load_logo(station), "logo")
        await self.refresh_panel()

    async def _load_logo(self, station: Station) -> None:
        """Validate the station's logo in the background; show it once it is known to work."""
        if await check_logo(self.browser.session, station.favicon) and self.current is station:
            await self.refresh_panel()

    async def refresh_panel(self) -> None:
        panel = self.player.panel
        if panel is not None and panel.kind == "radio":
            await panel.refresh(force=True)

    # -- picking

    async def _candidates(self, exclude: list[Station] | None = None) -> list[Station]:
        """Random stations (of the current search, else of the popular ones), best guess first."""
        if self.criteria:
            found = await self.browser.search(**self.criteria, order="random", limit=LIST_SIZE)
        else:
            found = []
        if not found:
            found = list(await self.browser.popular())
        recent = {s.uuid for s in self.history[-HISTORY_SIZE:]}
        recent |= {s.uuid for s in exclude or ()}
        random.shuffle(found)
        fresh = [s for s in found if s.uuid not in recent]
        return fresh or found

    # -- commands

    async def start(
        self,
        stations: list[Station],
        criteria: dict[str, str],
        first: Station,
        reply: discord.Message | None = None,
    ) -> Station | None:
        """Switch the server to the radio, playing ``first`` (or another station of the list).

        The playing track (if any) stops only once a station delivers audio. ``reply`` is the
        message that becomes the radio panel. Returns the station, None if none worked.
        """
        async with self._lock:
            others = [s for s in stations if s is not first]
            random.shuffle(others)
            source = station = None
            for station in [first, *others][:MAX_ATTEMPTS]:
                source = await self._open(station)
                if source is not None:
                    break
            if source is None:
                return None
            await self.player.enter_radio()
            if not self._play(source, station):
                await self.player.exit_radio()
                return None
            self.set_list(stations, criteria)
            self._push(station)
            self._failures = 0
            self.offline = self.browser.offline
            await self.show_panel(reply)
            self._spawn(self.browser.click(station), "click")
            self._spawn(self._load_logo(station), "logo")
            return station

    async def show_panel(self, reply: discord.Message | None) -> None:
        """Post the radio panel (in place of ``reply``), retiring the previous panel."""
        from .radio_ui import RadioPanel

        player = self.player
        if player.panel is not None:
            player._retire_panel("FINISHED")
        player.drop_record()
        panel = RadioPanel(player, self)
        shown = panel.payload()
        message = None
        if reply is not None:
            try:
                message = await reply.edit(**panel.fields(shown), view=panel.view)
            except discord.HTTPException as e:
                log.info("Can't edit the status message: %s", e)
        if message is None:
            message = await player._say(
                shown.content, embed=shown.embed, view=panel.view, suppress=False
            )
        if message is None or not self.running:
            panel.view.stop()
            panel.stop_updates()
            return
        panel.attach(message)
        player.panel = panel

    async def play_new(self, station: Station) -> bool:
        """Play a station picked by the user (it becomes the newest history entry)."""
        async with self._lock:
            source = await self._open(station)
            if source is None or not self.running or not self._play(source, station):
                return False
            self._push(station)
            self._failures = 0
        await self._switched(station)
        return True

    async def next(self) -> Station | None:
        """Forward in the history if the user went back, else a new random station."""
        async with self._lock:
            if not self.running:
                return None
            station = None
            if self.cursor < len(self.history) - 1:
                candidate = self.history[self.cursor + 1]
                source = await self._open(candidate)
                if source is not None and self._play(source, candidate):
                    self.cursor += 1
                    station = candidate
            if station is None:
                for candidate in (await self._candidates([self.current]))[:MAX_ATTEMPTS]:
                    source = await self._open(candidate)
                    if source is not None and self._play(source, candidate):
                        self._push(candidate)
                        station = candidate
                        break
            if station is None:
                return None
            self._failures = 0
        await self._switched(station)
        return station

    async def previous(self) -> Station | None:
        """Back one step in the history; None if there is nothing before this station."""
        async with self._lock:
            if not self.running or self.cursor <= 0:
                return None
            candidate = self.history[self.cursor - 1]
            source = await self._open(candidate)
            if source is None or not self._play(source, candidate):
                return None
            self.cursor -= 1
            self._failures = 0
        await self._switched(candidate)
        return candidate

    async def new_list(self) -> list[Station]:
        """A fresh random list for the dropdown (of the current search, if there is one)."""
        found = await self._candidates()
        self.offline = self.browser.offline
        self.set_list(found, self.criteria)
        return self.stations

    async def pause(self) -> bool:
        vc = self._vc()
        if vc is None or not self.running or not vc.is_playing():
            return False
        vc.pause()
        await self.refresh_panel()
        return True

    async def resume(self) -> bool:
        vc = self._vc()
        if vc is None or not self.running or not vc.is_paused():
            return False
        vc.resume()
        await self.refresh_panel()
        return True

    async def restart_stream(self) -> bool:
        """Open the current station again (the audio filters changed); keeps the elapsed time."""
        async with self._lock:
            station = self.current
            if not self.running or station is None:
                return False
            source = await self._open(station, start=self.elapsed)
            if (
                source is None
                or not self.running
                or not self._play(source, station, keep_pause=True)
            ):
                return False
        await self.refresh_panel()
        return True

    async def _recover(self) -> None:
        """The stream ended or died: move on to another station, give up after MAX_ATTEMPTS."""
        async with self._lock:
            if not self.running:
                return
            failed = self.current
            self._failures = 1 if self.elapsed >= STABLE_AFTER else self._failures + 1
            try:
                pool = await self._candidates([failed] if failed else None)
            except RadioError:
                pool = []
            found = None
            for candidate in pool:
                if self._failures >= MAX_ATTEMPTS or not self.running:
                    break
                if failed is not None:
                    name = discord.utils.escape_markdown(fit(failed.name, 40))
                    await self.player._say(f"Station {name} is not responding. Trying another.")
                source = await self._open(candidate)
                if source is not None and self.running and self._play(source, candidate):
                    self._push(candidate)
                    found = candidate
                    break
                failed = candidate
                self._failures += 1
            if not self.running:
                return
            if found is None:
                await self.player._say("No working station found. Radio stopped.")
                await self.player.exit_radio("STOPPED")
                return
        await self._switched(found)

    async def stop(self) -> None:
        """Leave the radio mode: the stream stops, the pending work is cancelled."""
        self.running = False
        self._token += 1  # the end of the stopped stream is not a failure
        vc = self._vc()
        if vc is not None and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        self.source = None
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is not current:
                task.cancel()


__all__ = [
    "COUNTRIES",
    "HISTORY_SIZE",
    "LIST_SIZE",
    "RadioAudio",
    "RadioBrowser",
    "RadioError",
    "RadioSession",
    "RadioUnavailable",
    "Station",
    "check_logo",
    "country_params",
    "logo_ok",
    "logo_url",
]
