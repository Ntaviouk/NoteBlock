"""The "Now playing" panel: a retro hi-fi faceplate drawn in ASCII, with transport buttons.

Rendering is pure (:func:`render_panel` / :func:`build_embed` take a :class:`PanelState`), so other
modes (live filters, internet radio) can reuse it: set ``filter_text`` for a FILTER line, or
``kind="radio"`` for the radio faceplate. :class:`Panel` owns one posted message: it keeps it up
to date and turns it into a static, button-less record when it is superseded or playback ends.
All text the bot draws is plain ASCII; only track titles can contain other characters.
"""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import discord

from .interactions import SafeErrors, is_expired

if TYPE_CHECKING:
    from .player import GuildPlayer
    from .sources import Track

log = logging.getLogger(__name__)

PANEL_COLOR = 0x1E1F22  # dark
PANEL_INTERVAL = 10.0  # seconds between progress edits of the live panel
INNER = 42  # characters between the left and the right border
MARGIN = 2  # blank columns inside the border on both sides
BAR_CELLS = 36  # width of the progress bar between its brackets

PAUSE_LABEL, RESUME_LABEL = "||", ">"

# kind -> (spaced header, tag on the right)
HEADERS = {
    "track": ("N O T E B L O C K", "SIDE {side}"),
    "radio": ("N O T E B L O C K", "R A D I O"),
}


# --------------------------------------------------------------------------- text helpers


def clean(text: str) -> str:
    """Single-line text that can't break out of the code block."""
    out = []
    for ch in text.replace("`", "'"):
        cat = unicodedata.category(ch)
        if ch in "︎️" or cat == "Cf":
            continue  # variation selectors and zero-width characters
        out.append(" " if cat.startswith("C") or cat in ("Zl", "Zp") else ch)
    return " ".join("".join(out).split())


def _wide(ch: str) -> bool:
    """Characters whose width in a monospace font can't be relied on (CJK, emoji, symbols)."""
    return unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x2190


def _cols(ch: str) -> int:
    """Columns a character takes: wide ones count double, so a cut line is never too long."""
    if unicodedata.combining(ch):
        return 0
    return 2 if _wide(ch) else 1


def _width(text: str) -> int:
    return sum(_cols(ch) for ch in text)


def fit(text: str, cap: int) -> str:
    """``text`` cut to at most ``cap`` columns, ending in "..." when it was shortened."""
    text = clean(text)
    if _width(text) <= cap:
        return text
    kept, used = [], 0
    for ch in text:
        w = _cols(ch)
        if used + w > cap - 3:
            break
        kept.append(ch)
        used += w
    return "".join(kept).rstrip() + "..."


def clock(seconds: float) -> str:
    s = max(int(seconds), 0)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m:02}:{s:02}"


def progress_bar(position: float, duration: int | None, cells: int = BAR_CELLS) -> str:
    """``[####>.....]`` for a known duration, ``[ LIVE ]==*====`` for an unknown one."""
    if not duration:
        label = "[ LIVE ]"
        run = cells + 2 - len(label)
        at = int(position // 10) % run  # the marker creeps along while the stream plays
        return label + "=" * at + "*" + "=" * (run - at - 1)
    frac = min(max(position / duration, 0.0), 1.0)
    done = int(frac * cells)
    if done >= cells:
        return "[" + "#" * cells + "]"
    return "[" + "#" * done + ">" + "." * (cells - done - 1) + "]"


def split_title(title: str, webpage_url: str | None) -> tuple[str, str]:
    """(song, artist-or-source) from a "Artist - Song" style title."""
    for sep in (" - ", " — ", " – "):
        artist, found, song = title.partition(sep)
        if found and artist.strip() and song.strip():
            return song.strip(), artist.strip()
    host = urlparse(webpage_url or "").netloc.lower().removeprefix("www.")
    return title, host


# --------------------------------------------------------------------------- rendering


@dataclass
class PanelState:
    """Everything the faceplate shows."""

    title: str
    subtitle: str = ""
    position: float = 0.0
    duration: int | None = None  # None: unknown length, drawn as a LIVE bar
    status: str = "PLAYING"
    queue_len: int | None = None  # None: no QUEUE field
    next_title: str | None = None
    show_next: bool = True  # False: no NEXT line at all (e.g. radio, final state)
    filter_text: str | None = None  # adds a FILTER line
    status_note: str | None = None  # extra text on the STATUS row, e.g. "HIST  3/10"
    fields: tuple[tuple[str, str], ...] = ()  # extra "LABEL  value" lines (e.g. radio TAGS)
    kind: str = "track"  # "track" or "radio", see HEADERS
    side: str = "A"
    paused: bool = False
    final: bool = False  # static record: no buttons


def _line(text: str = "") -> str:
    """A body line. The right border is dropped when the text may not align (wide characters)."""
    body = " " * MARGIN + text
    if any(_wide(ch) for ch in text):
        return "|" + body
    return "|" + body.ljust(INNER) + "|"


def _two(left: str, right: str) -> str:
    gap = INNER - 2 * MARGIN - len(left) - len(right)
    return "|" + " " * MARGIN + left + " " * max(gap, 1) + right + " " * MARGIN + "|"


def _field(label: str, value: str) -> str:
    return _line(f"{label:<8}" + fit(value, INNER - 2 * MARGIN - 8))


def render_panel(state: PanelState) -> str:
    """The faceplate as a fenced ``text`` code block."""
    name, tag = HEADERS.get(state.kind, HEADERS["track"])
    rule = "+" + "-" * INNER + "+"
    bar_width = BAR_CELLS + 2
    cap = INNER - 2 * MARGIN
    status = state.status
    status_row = f"{'STATUS':<8}{status:<10}"
    if state.queue_len is not None:
        status_row += f"QUEUE  {state.queue_len}"
    elif state.status_note:
        status_row += state.status_note
    total = clock(state.duration) if state.duration else "--:--"
    times = clock(state.position) + total.rjust(bar_width - len(clock(state.position)))

    lines = [
        rule,
        _two(name, "[ " + tag.format(side=state.side) + " ]"),
        "|" + "=" * INNER + "|",
        _line(),
        _line("> " + fit(state.title.upper(), cap - 2)),
        _line("  " + fit(state.subtitle, cap - 2)) if state.subtitle else _line(),
        _line(),
        _line(progress_bar(state.position, state.duration)),
        _line(times),
        _line(),
        _line(status_row),
    ]
    lines.extend(_field(label, value) for label, value in state.fields)
    if state.filter_text:
        lines.append(_field("FILTER", state.filter_text))
    if state.show_next:
        lines.append(_field("NEXT", state.next_title or "-"))
    lines.append(rule)
    return "```text\n" + "\n".join(lines) + "\n```"


def build_embed(state: PanelState, track: Track | None = None) -> discord.Embed:
    """The panel embed; ``track`` adds the link, the requester and the thumbnail."""
    embed = discord.Embed(color=PANEL_COLOR, description=render_panel(state))
    if track is not None:
        embed.title = clean(track.title)[:256] or None
        if track.webpage_url:
            embed.url = track.webpage_url
        if track.requester:
            embed.add_field(name="Requested by", value=track.requester)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
    return embed


# --------------------------------------------------------------------------- live panel


class Panel:
    """One posted panel message of a guild: keeps it fresh, then freezes it.

    Only the guild's latest panel has buttons. :meth:`finish` (also used when a panel is
    superseded) edits the message into a static record without them.
    """

    kind = "track"  # which buttons belong to this panel (see _guard)

    def __init__(
        self,
        player: GuildPlayer,
        track: Track | None,
        side: str,
        view: discord.ui.View | None = None,
    ) -> None:
        self.player = player
        self.track = track
        self.side = side
        self.view = view if view is not None else PlayerControls()
        self.message: discord.Message | discord.PartialMessage | None = None
        self.active = True
        self._frozen = 0.0  # position shown once the panel is no longer live
        self._lock = asyncio.Lock()  # edits are serialized, so the final state always wins
        self._key: tuple | None = None  # what the message shows now
        self._task: asyncio.Task | None = None

    def state(self, status: str | None = None, *, final: bool = False) -> PanelState:
        player, track = self.player, self.track
        live = self.active and player.current is track
        paused = live and player.is_paused()
        position = player.position if live else self._frozen
        if status is None:
            status = "PAUSED" if paused else "PLAYING"
        title, subtitle = split_title(track.title, track.webpage_url)
        head = player.upcoming[0] if player.upcoming else None
        return PanelState(
            title=title,
            subtitle=subtitle,
            position=position,
            duration=track.duration,
            status=status,
            queue_len=None if final else len(player.upcoming),
            next_title=head.title if head else None,
            show_next=not final,
            filter_text=getattr(player, "filter_label", None),
            side=self.side,
            paused=paused,
            final=final,
        )

    def embed(self, state: PanelState | None = None) -> discord.Embed:
        return build_embed(state or self.state(), self.track)

    def is_current(self) -> bool:
        """Whether this panel shows what the player is playing right now."""
        return self.track is self.player.current

    def _show_view(self, state: PanelState) -> None:
        """Bring the buttons in line with ``state`` (before every edit)."""
        self.view.show(paused=state.paused)

    def attach(self, message: discord.Message | discord.WebhookMessage) -> None:
        """Adopt the posted message and start the updater.

        Edits go through a partial message so they use the bot token: the followup message of a
        slash command can only be edited for 15 minutes.
        """
        channel = getattr(message, "channel", None)
        partial = getattr(channel, "get_partial_message", None)
        self.message = partial(message.id) if partial else message
        state = self.state()
        self._show_view(state)
        self._key = self._key_of(state)
        self._task = asyncio.create_task(self._run(), name=f"panel-{self.player.guild.id}")

    def _key_of(self, state: PanelState) -> tuple:
        return (render_panel(state), state.paused, state.final)

    async def _run(self) -> None:
        while self.active:
            await asyncio.sleep(PANEL_INTERVAL)
            if self.active:
                await self.refresh()

    async def refresh(self, *, force: bool = False) -> None:
        """Edit the message if what it shows changed (or ``force``)."""
        async with self._lock:
            if not self.active or self.message is None:
                return
            state = self.state()
            key = self._key_of(state)
            if key == self._key and not force:
                return
            self._show_view(state)
            try:
                await self.message.edit(embed=self.embed(state), view=self.view)
            except discord.HTTPException as e:  # deleted, or no permission any more
                log.info("Stopping the panel updates: %s", e)
                self.stop_updates()
                self.player.forget_panel(self)
                return
            self._key = key

    def stop_updates(self) -> None:
        """Make the panel inert right away: no more edits, no updater task."""
        self.active = False
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def freeze(self, position: float) -> None:
        duration = self.track.duration
        self._frozen = duration if duration and position >= duration - 3 else position

    async def finish(self, status: str) -> None:
        """Replace the buttons with a static final state (best effort)."""
        self.stop_updates()
        async with self._lock:
            self.view.stop()  # forget this message's buttons
            if self.message is None:
                return
            try:
                state = self.state(status, final=True)
                await self.message.edit(embed=self.embed(state), view=None)
            except discord.HTTPException as e:
                log.info("Can't finalize the panel: %s", e)


# --------------------------------------------------------------------------- buttons


async def _strip(interaction: discord.Interaction, text: str) -> None:
    """Remove the buttons of the message the click came from and tell the user why."""
    try:
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException as e:
        if is_expired(e):
            raise  # the view's on_error logs it as an expired interaction
        log.info("Can't strip the buttons: %s", e)


async def _guard(
    interaction: discord.Interaction, *, radio: bool = False, defer: bool = True
) -> GuildPlayer | None:
    """The player this click may control, with the interaction acknowledged; else None.

    ``radio`` selects the radio panel's buttons; ``defer=False`` leaves the interaction open
    (a modal must be its first response).
    """
    players = getattr(interaction.client, "players", {})
    player = players.get(interaction.guild_id)
    if player is None or (radio and not player.radio_on):
        await _strip(interaction, "Radio is off." if radio else "Nothing is playing.")
        return None
    panel = player.panel
    message = interaction.message
    if (
        panel is None
        or panel.kind != ("radio" if radio else "track")
        or panel.message is None
        or message is None
        or message.id != panel.message.id
    ):
        await _strip(interaction, "This panel is no longer active.")
        return None
    vc = interaction.guild.voice_client if interaction.guild else None
    member = interaction.user
    voice = getattr(member, "voice", None)
    if vc is None or voice is None or voice.channel is None or voice.channel != vc.channel:
        await interaction.response.send_message(
            "Join my voice channel to use the controls.", ephemeral=True
        )
        return None
    if defer:
        await interaction.response.defer()  # the work below may take longer than 3 seconds
    return player


class PlayerControls(SafeErrors, discord.ui.View):
    """Transport buttons. Persistent: fixed custom ids, no timeout, registered once at startup."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    def show(self, *, paused: bool) -> None:
        self.pause.label = RESUME_LABEL if paused else PAUSE_LABEL

    @discord.ui.button(label="|<<", custom_id="nb:prev", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction):
            await player.previous()

    @discord.ui.button(label=PAUSE_LABEL, custom_id="nb:pause", style=discord.ButtonStyle.secondary)
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction):
            if player.is_paused():
                await player.resume()
            else:
                await player.pause()

    @discord.ui.button(label=">>|", custom_id="nb:next", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction):
            player.skip()

    @discord.ui.button(label="[]", custom_id="nb:stop", style=discord.ButtonStyle.secondary)
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if player := await _guard(interaction):
            await player.destroy()


__all__ = ["Panel", "PanelState", "PlayerControls", "build_embed", "render_panel"]
