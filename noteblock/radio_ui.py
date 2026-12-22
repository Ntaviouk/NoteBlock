"""The radio panel: the faceplate of ``panel.py`` for a station, plus its controls.

:class:`RadioPanel` is a :class:`~noteblock.panel.Panel` that follows a
:class:`~noteblock.radio.RadioSession` instead of a track. :class:`RadioControls` has the transport
buttons, a dropdown of stations and the search / shuffle buttons; like the music buttons it is
persistent (fixed custom ids, registered at startup) and only the latest panel's buttons work.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import discord

from .interactions import SafeErrors, is_expired
from .panel import Panel, PanelState, _guard, button_labels, clean
from .radio import LIST_SIZE, RadioError, logo_ok

if TYPE_CHECKING:
    from .radio import RadioSession, Station

log = logging.getLogger(__name__)

OFF_MESSAGE = "Radio is off."
NO_STATIONS = "No stations found."
TAG_COUNT = 4  # tags shown on the panel
FIELD_MAX = 100  # Discord's limit for dropdown labels and descriptions


def _trim(text: str, limit: int = FIELD_MAX) -> str:
    """Single-line text of at most ``limit`` characters, without emoji and symbols."""
    text = "".join(ch for ch in clean(text) if ord(ch) < 0x2190).strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def station_options(
    stations: list[Station], current: Station | None = None
) -> list[discord.SelectOption]:
    """Dropdown entries: the name, and ``CC | codec kbps | tag`` below it."""
    options = []
    for station in stations[:LIST_SIZE]:
        info = [station.countrycode, station.format, station.tags[0] if station.tags else ""]
        options.append(
            discord.SelectOption(
                label=_trim(station.name, 100) or "Station",
                value=station.uuid[:100],
                description=_trim(" | ".join(x for x in info if x)) or None,
                default=current is not None and station.uuid == current.uuid,
            )
        )
    return options or [discord.SelectOption(label="No stations", value="-")]


# --------------------------------------------------------------------------- panel


class RadioPanel(Panel):
    """The radio's "now playing" message of a server."""

    kind = "radio"

    def __init__(self, player, session: RadioSession) -> None:
        self.session = session  # first: Panel.__init__ draws the buttons from the state
        self._snapshot: tuple[Station | None, str] | None = None  # shown once no longer live
        super().__init__(player, None, "A", RadioControls())

    def is_current(self) -> bool:
        return self.session.running

    def _new_view(self) -> discord.ui.View:
        return RadioControls()

    def _raw_position(self) -> float:
        return self.session.elapsed

    def state(self, status: str | None = None, *, final: bool = False) -> PanelState:
        session = self.session
        live = self.active and session.running
        paused = live and self.player.is_paused()
        if live or self._snapshot is None:
            station, hist = session.current, session.hist_label
        else:
            station, hist = self._snapshot
        if status is None:
            status = "PAUSED" if paused else "PLAYING"
        started_at = None
        if live and not paused and not final and status == "PLAYING":
            started_at = self._stable(time.time() - session.elapsed)
        else:
            self._marker = None
        place = station.countrycode or station.country if station else ""
        homepage = station.homepage if station else ""
        return PanelState(
            title=station.name if station else "Tuning in...",
            subtitle=" | ".join(x for x in (place, station.format if station else "") if x),
            position=self._shown(session.elapsed, live and not paused) if live else self._frozen,
            duration=None,
            status=status,
            show_next=False,
            filter_text=getattr(self.player, "filter_label", None),
            kind="radio",
            paused=paused,
            final=final,
            url=homepage if homepage.lower().startswith(("http://", "https://")) else None,
            tags=", ".join(station.tags[:TAG_COUNT]) if station and station.tags else "",
            hist=hist,
            offline=session.offline,
            started_at=started_at,
            thumbnail=station.favicon if station and logo_ok(station.favicon) else None,
        )

    def _show_view(self, state: PanelState) -> None:
        station = self.session.current
        self.view.show(
            paused=state.paused,
            stations=self.session.stations,
            current=station,
            labels=self.settings.labels,
        )

    def _key_of(self, state: PanelState) -> tuple:
        stations = tuple(s.uuid for s in self.session.stations)
        current = self.session.current
        return (*super()._key_of(state), stations, current.uuid if current else None)

    def freeze(self, position: float) -> None:
        self._frozen = position
        self._snapshot = (self.session.current, self.session.hist_label)


# --------------------------------------------------------------------------- controls


async def _reply(interaction: discord.Interaction, text: str) -> None:
    """A private answer to a click that was already acknowledged (``defer``)."""
    try:
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException as e:
        if is_expired(e):
            raise  # the view's on_error logs it as an expired interaction
        log.info("Can't answer the click: %s", e)


class SearchModal(SafeErrors, discord.ui.Modal, title="Search stations"):
    name = discord.ui.TextInput(
        label="Station name", required=False, max_length=60, placeholder="Radio Roks"
    )
    genre = discord.ui.TextInput(label="Genre", required=False, max_length=60, placeholder="jazz")
    country = discord.ui.TextInput(
        label="Country (code or name)", required=False, max_length=40, placeholder="UA"
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        player = getattr(interaction.client, "players", {}).get(interaction.guild_id)
        if player is None or not player.radio_on:
            await interaction.response.send_message(OFF_MESSAGE, ephemeral=True)
            return
        criteria = {
            "name": self.name.value.strip(),
            "tag": self.genre.value.strip(),
            "country": self.country.value.strip(),
        }
        if not any(criteria.values()):
            await interaction.response.send_message(
                "Type a name, a genre or a country.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        radio = player.radio
        try:
            found = await radio.browser.search(**criteria)
        except RadioError as e:
            await _reply(interaction, str(e))
            return
        if not found:
            await _reply(interaction, NO_STATIONS)
            return
        radio.offline = radio.browser.offline
        radio.set_list(found, criteria)
        await radio.refresh_panel()
        note = " (from the offline cache)" if radio.offline else ""
        await _reply(interaction, f"{len(found)} stations found{note}. Pick one from the list.")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        if is_expired(error):
            await super().on_error(interaction, error)
            return
        log.error("Radio search failed", exc_info=error)
        try:
            await _reply(interaction, "Something went wrong during the search.")
        except discord.HTTPException:
            pass  # the reply window closed as well


class RadioControls(SafeErrors, discord.ui.View):
    """Station buttons, dropdown and search. Persistent, like ``PlayerControls``."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    def show(
        self,
        *,
        paused: bool,
        stations: list[Station] | None = None,
        current: Station | None = None,
        labels: str = "text",
    ) -> None:
        prev, pause, nxt, stop = button_labels(labels, "radio", paused=paused)
        self.previous.label, self.pause.label = prev, pause
        self.skip.label, self.stop_button.label = nxt, stop
        self.pick.options = station_options(stations or [], current)
        self.pick.placeholder = f"Pick a station ({len(stations or [])})"

    @discord.ui.button(
        label="<<", custom_id="nb:radio:prev", style=discord.ButtonStyle.secondary, row=0
    )
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction, radio=True):
            if player.radio.cursor <= 0:
                await _reply(interaction, "No earlier station.")
            elif await player.radio.previous() is None:
                await _reply(interaction, "Couldn't play that station.")

    @discord.ui.button(
        label="||", custom_id="nb:radio:pause", style=discord.ButtonStyle.secondary, row=0
    )
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction, radio=True):
            if player.is_paused():
                await player.resume()
            else:
                await player.pause()

    @discord.ui.button(
        label=">>", custom_id="nb:radio:next", style=discord.ButtonStyle.secondary, row=0
    )
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction, radio=True):
            try:
                station = await player.radio.next()
            except RadioError as e:
                await _reply(interaction, str(e))
                return
            if station is None:
                await _reply(interaction, "No working station found.")

    @discord.ui.button(
        label="[]", custom_id="nb:radio:stop", style=discord.ButtonStyle.secondary, row=0
    )
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if player := await _guard(interaction, radio=True):
            await player.destroy()

    @discord.ui.select(
        custom_id="nb:radio:pick",
        placeholder="Pick a station",
        options=[discord.SelectOption(label="No stations", value="-")],
        row=1,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        if player := await _guard(interaction, radio=True):
            radio = player.radio
            wanted = select.values[0] if select.values else ""
            station = next((s for s in radio.stations if s.uuid == wanted), None)
            if station is None:
                await _reply(interaction, "That list is out of date. Press Shuffle list.")
            elif not await radio.play_new(station):
                await _reply(interaction, "Couldn't play that station.")

    @discord.ui.button(
        label="Search", custom_id="nb:radio:search", style=discord.ButtonStyle.secondary, row=2
    )
    async def search(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await _guard(interaction, radio=True, defer=False):
            await interaction.response.send_modal(SearchModal())

    @discord.ui.button(
        label="Shuffle list",
        custom_id="nb:radio:list",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction, radio=True):
            try:
                await player.radio.new_list()
            except RadioError as e:
                await _reply(interaction, str(e))
                return
            await player.radio.refresh_panel()


__all__ = ["RadioControls", "RadioPanel", "SearchModal", "station_options"]
