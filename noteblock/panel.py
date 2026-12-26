"""The "Now playing" panel: one posted message with transport buttons.

How it looks is decided by the server's ``style`` setting (see ``styles.py``); rendering is pure
(:func:`~noteblock.styles.render` takes a :class:`~noteblock.styles.PanelState`), so other modes
(live filters, internet radio) reuse it. :class:`Panel` owns one posted message: it keeps it up to
date, re-sends it at the bottom of the channel when it is buried (``sticky`` setting) and turns it
into a static, button-less record when it is superseded or playback ends. All text the bot draws
is plain ASCII; only track titles can contain other characters.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import re
import statistics
import time
from typing import TYPE_CHECKING

import discord

from .interactions import SafeErrors, is_expired
from .settings import DEFAULTS, GuildSettings
from .styles import (
    PANEL_COLOR,
    PanelState,
    Rendered,
    clean,
    clock,
    fit,
    progress_bar,
    render,
    render_panel,
    track_labels,
)

if TYPE_CHECKING:
    from .player import GuildPlayer
    from .sources import Track

log = logging.getLogger(__name__)

PANEL_INTERVAL = 1.0  # nominal seconds between progress edits (and the shortest 429 back-off)
SLOW_EDIT = 1.0  # an edit that takes longer (discord.py waits out rate limits inside it) ...
SLOW_GAP = 1.9  # ... or a logged rate limit puts edits this far apart (every second second) ...
SLOW_SECONDS = 60.0  # ... for this long, doubled for each further episode ...
SLOW_MAX = 300.0  # ... up to this, then once a second is tried again
SLOW_EPISODE = 10.0  # signs of trouble this close together are the same episode
SLOW_CALM = 10 * 60.0  # this long without trouble and the next episode starts over
# Discord allows very few edits of a message older than an hour (error 30046; on the production
# host every one of 5300 rate limits was a panel that had passed that age, at exactly 1 h 0 m 4 s).
# So a live panel is posted again, silently, before it gets there.
ROTATE_AFTER = 55 * 60.0  # age of the message
ROTATE_RETRY = 10 * 60.0  # a failed re-post (no permission to send) is tried again after this
OLD_GAP = 9.9  # ... and until then an old message is edited this rarely
PREEMPT_AFTER = 0.4  # seconds a redraw waits for a timed edit in flight before cancelling it
MIN_EDIT_GAP = 0.9  # wall seconds between two edits of one panel, whatever the schedule says
PAUSED_POLL = 1.0  # seconds between checks (for changes other than the clock) while paused
GAP_FLOOR = MIN_EDIT_GAP - 0.05  # what refresh() enforces (a wake-up may come a little early)
LATENCY_START = 0.25  # first guess of the seconds a message.edit takes to show up
LATENCY_MIN, LATENCY_MAX = 0.05, 1.0
LATENCY_ALPHA = 0.3  # weight of the newest measurement in the latency average
LATENCY_WINDOW = 5  # edits whose median feeds that average (one slow edit is not a trend)
WAKE_SLACK = 0.03  # seconds a wake-up may be early before the clock sleeps the rest
MARKER_DRIFT = 2  # seconds a countdown timestamp may drift before the panel adopts a new one
DEFAULT_BACKOFF = 10.0  # seconds of no edits after a rate-limit answer without retry_after
NO_MENTIONS = discord.AllowedMentions.none()  # a title can't ping anybody

# button labels: (previous, pause, resume, next, stop) per labels setting and panel kind
LABELS = {
    ("text", "track"): ("|<< Prev", "|| Pause", "> Play", ">>| Next", "[] Stop"),
    ("text", "radio"): ("<< Prev", "|| Pause", "> Play", ">> Next", "[] Stop"),
    ("symbols", "track"): ("|<<", "||", ">", ">>|", "[]"),
    ("symbols", "radio"): ("<<", "||", ">", ">>", "[]"),
}
SHUFFLE_LABELS = {"text": ">< Shuffle", "symbols": "><"}


# what to tell the user privately after "previous" (see GuildPlayer.previous); BACK and
# RESTARTED need no note: the panel itself shows the result
PREVIOUS_NOTES = {
    "none": "Nothing is playing.",
    "no_previous": "No previous track; restarted the current one.",
    "failed": "Couldn't restart the track.",
}


def button_labels(labels: str, kind: str, *, paused: bool) -> tuple[str, str, str, str]:
    """(previous, pause/resume, next, stop) button labels."""
    prev, pause, resume, nxt, stop = LABELS.get((labels, kind), LABELS[("text", kind)])
    return prev, resume if paused else pause, nxt, stop


class Backoff:
    """Until when the panels of one channel edit less often; longer the more it happens."""

    def __init__(self) -> None:
        self.until = 0.0  # monotonic time
        self.level = 0  # episodes in a row
        self._last = float("-inf")

    def strike(self, now: float) -> None:
        """A rate limit or a slow edit was seen at ``now``."""
        if now - self._last >= SLOW_EPISODE:
            if now - self.until > SLOW_CALM:
                self.level = 0
            self.level = min(self.level + 1, 10)
            self._last = now
        self.until = max(self.until, now + min(SLOW_SECONDS * 2 ** (self.level - 1), SLOW_MAX))


# channel id -> its Backoff: the panel is replaced with every track, the channel's limits are not
_backoffs: dict[int, Backoff] = {}
_EDIT_URL_RE = re.compile(r"/channels/(\d+)/messages/\d+")


class _RateLimitWatch(logging.Filter):
    """Notes discord.py's "We are being rate limited" warnings for message edits; it retries them
    itself, so nothing else would tell. Never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(record.msg, str)
            and record.msg.startswith("We are being rate limited")
            and isinstance(args, tuple)
            and len(args) >= 2
            and args[0] == "PATCH"
            and (m := _EDIT_URL_RE.search(str(args[1])))
        ):
            _backoffs.setdefault(int(m.group(1)), Backoff()).strike(time.monotonic())
        return True


logging.getLogger("discord.http").addFilter(_RateLimitWatch())


def update_latency(old: float, sample: float) -> float:
    """Exponential moving average of the edit round-trip time, kept within its limits."""
    value = old + LATENCY_ALPHA * (sample - old)
    return min(max(value, LATENCY_MIN), LATENCY_MAX)


def next_tick(
    position: float,
    speed: float,
    latency: float,
    since_last: float | None,
    gap: float = MIN_EDIT_GAP,
) -> tuple[int, float]:
    """(second to show, seconds to sleep before editing) for the next live-clock edit.

    ``position`` is in source seconds, ``speed`` the source seconds per wall second. The edit is
    timed so the message lands as the playback position crosses a whole second: sleep until the
    boundary minus ``latency``. ``since_last`` (wall seconds since the previous edit, None if
    none) keeps edits ``gap`` apart: boundaries that would come too soon are skipped (fast
    filters pass several source seconds per wall second).
    """
    speed = speed if speed > 0 else 1.0
    boundary = int(position) + 1
    while True:
        delay = (boundary - position) / speed - latency
        if since_last is None or delay >= gap - since_last:
            return boundary, max(delay, 0.0)
        boundary += 1


def _retry_after(error: discord.HTTPException) -> float:
    """Seconds Discord asks to wait after a 429 (never less than one tick)."""
    value = getattr(error, "retry_after", None)
    if value is None:
        headers = getattr(getattr(error, "response", None), "headers", None) or {}
        value = headers.get("Retry-After")
    try:
        return max(float(value), PANEL_INTERVAL)
    except (TypeError, ValueError):
        return DEFAULT_BACKOFF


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
        self.below = 0  # messages posted in the channel after the panel (see GuildPlayer)
        self._frozen = 0.0  # position shown once the panel is no longer live
        self._lock = asyncio.Lock()  # edits are serialized, so the final state always wins
        self._key: tuple | None = None  # what the message shows now
        self._task: asyncio.Task | None = None
        self._marker: int | None = None  # the timestamp shown (see _stable)
        self._redraw: asyncio.Task | None = None  # the forced redraw in flight (request_refresh)
        self._redraw_again = False
        self._quiet_until = 0.0  # monotonic time before which timed refreshes are skipped
        self._latency = LATENCY_START  # average seconds a message.edit takes
        self._samples: collections.deque[float] = collections.deque(maxlen=LATENCY_WINDOW)
        self._last_edit: float | None = None  # monotonic time the last edit started
        self._at: int | None = None  # the whole second the scheduled edit in flight shows
        self._own_backoff = Backoff()  # for a message whose channel is unknown
        self._born: float | None = None  # Unix time the message was posted
        self._rotate_after = 0.0  # monotonic time before which it isn't posted again
        self._timed: asyncio.Future | None = None  # the timed (not forced) edit in flight
        self._show_view(self.state())

    @property
    def settings(self) -> GuildSettings:
        return getattr(self.player, "settings", DEFAULTS)

    def state(self, status: str | None = None, *, final: bool = False) -> PanelState:
        player, track = self.player, self.track
        live = self.active and player.current is track
        paused = live and player.is_paused()
        position = self._shown(player.position, live and not paused) if live else self._frozen
        if status is None:
            status = "PAUSED" if paused else "PLAYING"
        title, subtitle = track_labels(
            track.title,
            track.webpage_url,
            name=getattr(track, "name", ""),
            artist=getattr(track, "artist", ""),
            uploader=getattr(track, "uploader", ""),
        )
        ends_at = None
        if live and not paused and not final and status == "PLAYING" and track.duration:
            speed = getattr(getattr(player, "filters", None), "speed", 1.0) or 1.0
            left = (track.duration - position) / speed
            if left > 0:
                ends_at = self._stable(time.time() + left)
        if ends_at is None:
            self._marker = None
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
            shuffle=player.shuffle
            if not final and getattr(player, "shuffle_available", False)
            else None,
            final=final,
            url=track.webpage_url,
            thumbnail=track.thumbnail,
            requester=track.requester,
            requester_name=track.requester_name,
            ends_at=ends_at,
        )

    def _shown(self, position: float, ticking: bool) -> float:
        """The position to draw: the whole second a scheduled edit was timed for (the edit is sent
        a little before the playback reaches it), unless the playback moved elsewhere (seek)."""
        at = self._at
        if ticking and at is not None and at - 1 < position < at + 1:
            return float(at)
        return position

    def _raw_position(self) -> float:
        """Playback position in source seconds right now (what the clock is scheduled by)."""
        return self.player.position

    def _speed(self) -> float:
        return getattr(getattr(self.player, "filters", None), "speed", 1.0) or 1.0

    def _stable(self, raw: float) -> int:
        """``raw`` as whole seconds, but the previous value while it is within MARKER_DRIFT of it,
        so the rendered panel (and the "unchanged" check) isn't defeated by timing jitter."""
        value = round(raw)
        if self._marker is not None and abs(value - self._marker) <= MARKER_DRIFT:
            return self._marker
        self._marker = value
        return value

    def payload(self, state: PanelState | None = None) -> Rendered:
        """The message content and/or embed for ``state`` in the server's style."""
        return render(self.settings.style, state or self.state())

    @staticmethod
    def fields(rendered: Rendered) -> dict:
        """Keyword arguments that make a message show ``rendered`` (and nothing else)."""
        return {
            "content": rendered.content,
            "embed": rendered.embed,
            "allowed_mentions": NO_MENTIONS,
        }

    def is_current(self) -> bool:
        """Whether this panel shows what the player is playing right now."""
        return self.track is self.player.current

    def _new_view(self) -> discord.ui.View:
        return PlayerControls()

    def _show_view(self, state: PanelState) -> None:
        """Bring the buttons in line with ``state`` (before every edit)."""
        self.view.show(paused=state.paused, labels=self.settings.labels, shuffle=state.shuffle)

    def _adopt(self, message: discord.Message | discord.WebhookMessage) -> None:
        """Edit through a partial message so edits use the bot token: the followup message of a
        slash command can only be edited for 15 minutes."""
        channel = getattr(message, "channel", None)
        partial = getattr(channel, "get_partial_message", None)
        self.message = partial(message.id) if partial else message
        self.below = 0
        ident = getattr(message, "id", None)
        if isinstance(ident, int) and ident > 1 << 50:  # a real snowflake carries its own age
            self._born = discord.utils.snowflake_time(ident).timestamp()
        else:
            self._born = time.time()
        store = getattr(getattr(self.player, "bot", None), "panel_store", None)
        channel_id = getattr(channel, "id", None)
        if store is not None and channel_id is not None:
            store.set(self.player.guild.id, "panel", channel_id, message.id, self.kind)

    def attach(self, message: discord.Message | discord.WebhookMessage) -> None:
        """Adopt the posted message and start the updater."""
        self._adopt(message)
        state = self.state()
        self._show_view(state)
        self._key = self._key_of(state)
        self._task = asyncio.create_task(self._run(), name=f"panel-{self.player.guild.id}")

    def _key_of(self, state: PanelState) -> tuple:
        return (
            self.settings.style,
            self.settings.labels,
            self.payload(state).key(),
            state.paused,
            state.shuffle,
        )

    def _backoff(self) -> Backoff:
        channel = getattr(getattr(self.message, "channel", None), "id", None)
        if channel is None:
            return self._own_backoff
        return _backoffs.setdefault(channel, Backoff())

    def _aged(self) -> bool:
        """Whether the message is close to the age from which Discord limits its edits."""
        return self._born is not None and time.time() - self._born >= ROTATE_AFTER

    def _gap(self) -> float:
        """Least wall seconds between two timed edits right now."""
        now = time.monotonic()
        if self._aged() and now < self._rotate_after:
            return OLD_GAP
        return SLOW_GAP if now < self._backoff().until else MIN_EDIT_GAP

    async def _preempt(self) -> None:
        """Don't let a redraw queue behind a timed edit that is stuck (rate limit): give it
        PREEMPT_AFTER to finish, then cancel it."""
        timed = self._timed
        if timed is None or timed.done():
            return
        await asyncio.wait({timed}, timeout=PREEMPT_AFTER)
        if not timed.done():
            self._backoff().strike(time.monotonic())
            timed.cancel()

    async def _run(self) -> None:
        """Edit the clock once per displayed second, timed to land as the second changes."""
        while self.active:
            if self.player.is_paused():  # the clock is frozen: only other changes need an edit
                await asyncio.sleep(PAUSED_POLL)
                if self.active:
                    await self.refresh()
                continue
            since = None if self._last_edit is None else time.monotonic() - self._last_edit
            at, delay = next_tick(
                self._raw_position(), self._speed(), self._latency, since, self._gap()
            )
            # never zero: a tick that was skipped (rate limit) must not spin until the next second
            await asyncio.sleep(max(delay, WAKE_SLACK))
            # Woke up early (the playback clock lagged behind the one the delay was computed
            # from): wait the rest, so the edit doesn't announce the second ahead of the audio.
            rest = (at - self._raw_position()) / self._speed() - self._latency
            if self.active and WAKE_SLACK < rest <= 1.0:
                await asyncio.sleep(rest)
            if self.active:
                await self.refresh(at=at)

    async def refresh(self, *, force: bool = False, at: int | None = None) -> None:
        """Edit the message if what it shows changed (or ``force``).

        ``at`` is the whole second the playback clock is meant to show (see :func:`next_tick`).
        """
        if force:
            await self._preempt()
        async with self._lock:
            if not self.active or self.message is None:
                return
            self._at = at
            try:
                state = self.state()
            finally:
                self._at = None
            key = self._key_of(state)
            if key == self._key and not force:
                return
            now = time.monotonic()
            if not force and now < self._quiet_until:
                return  # rate limited a moment ago: skip this tick
            floor = self._gap() - (MIN_EDIT_GAP - GAP_FLOOR)
            if not force and self._last_edit is not None and now - self._last_edit < floor:
                return  # edited a moment ago: the next scheduled tick will catch up
            if self._aged() and now >= self._rotate_after:
                # its own task: stopping the updates must not abandon a message half posted
                if await asyncio.shield(asyncio.ensure_future(self._repost(state, silent=True))):
                    self._last_edit = now
                else:
                    self._rotate_after = time.monotonic() + ROTATE_RETRY
                return
            self._show_view(state)
            edit = asyncio.ensure_future(
                self.message.edit(**self.fields(self.payload(state)), view=self.view)
            )
            if not force:
                self._timed = edit
            try:
                await asyncio.wait({edit})
            except asyncio.CancelledError:
                edit.cancel()
                raise
            if edit.cancelled():  # a redraw took its place (_preempt)
                return
            try:
                edit.result()
            except discord.HTTPException as e:
                if e.status == 429:  # rate limited: wait it out, the panel is fine
                    delay = _retry_after(e)
                    self._quiet_until = time.monotonic() + delay
                    log.info("Panel edit rate limited; pausing updates for %.0fs", delay)
                    return
                # deleted, or no permission any more
                log.info("Stopping the panel updates: %s", e)
                self.stop_updates()
                self.player.forget_panel(self)
                return
            done = time.monotonic()
            if done - now > SLOW_EDIT:  # waited out a rate limit, or a bad connection
                self._backoff().strike(done)
            else:
                self._samples.append(done - now)
                self._latency = update_latency(self._latency, statistics.median(self._samples))
            self._last_edit = now
            self._key = key

    def request_refresh(self) -> None:
        """Redraw the message soon, without waiting for it. At most one such redraw is in flight;
        requests that arrive meanwhile are merged into one more."""
        if not self.active or self.message is None:
            return
        self._redraw_again = True
        if self._redraw is None or self._redraw.done():
            self._redraw = asyncio.create_task(self._redraws(), name=f"panel-redraw-{id(self):x}")

    async def _redraws(self) -> None:
        while self._redraw_again and self.active:
            self._redraw_again = False
            await self.refresh(force=True)

    async def resend(self) -> bool:
        """Post the panel again at the bottom of its channel and delete the old message."""
        async with self._lock:
            if not self.active or self.message is None:
                return False
            return await self._repost(self.state())

    async def _repost(self, state: PanelState, *, silent: bool = False) -> bool:
        """:meth:`resend` with the lock held; ``silent`` posts without a notification."""
        old = self.message
        old_view, view = self.view, self._new_view()
        self.view = view
        self._show_view(state)
        try:
            message = await old.channel.send(
                **self.fields(self.payload(state)),
                view=view,
                suppress_embeds=False,
                silent=silent,
            )
        except discord.HTTPException as e:
            log.info("Can't move the panel to the bottom: %s", e)
            view.stop()
            self.view = old_view
            return False
        if not self.active:  # retired while it was being posted: the old message stays
            view.stop()
            self.view = old_view
            old = message
        else:
            old_view.stop()
            self._adopt(message)
            self._key = self._key_of(state)
        try:
            await old.delete()
        except discord.HTTPException as e:
            log.info("Can't delete the old panel: %s", e)
        return True

    def stop_updates(self) -> None:
        """Make the panel inert right away: no more edits, no updater task."""
        self.active = False
        self._redraw_again = False
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def freeze(self, position: float) -> None:
        duration = self.track.duration
        self._frozen = duration if duration and position >= duration - 3 else position

    async def finish(self, status: str) -> None:
        """Replace the buttons with a static final state (best effort)."""
        self.stop_updates()
        await self._preempt()
        async with self._lock:
            self.view.stop()  # forget this message's buttons
            if self.message is None:
                return
            try:
                state = self.state(status, final=True)
                await self.message.edit(**self.fields(self.payload(state)), view=None)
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


async def _reply(interaction: discord.Interaction, text: str) -> None:
    """A private answer to a click that was already acknowledged (``defer``)."""
    try:
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException as e:
        if is_expired(e):
            raise  # the view's on_error logs it as an expired interaction
        log.info("Can't answer the click: %s", e)


async def _acknowledge(interaction: discord.Interaction) -> None:
    """Acknowledge a click once its (quick) action has been started."""
    if not interaction.response.is_done():
        await interaction.response.defer()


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

    def show(self, *, paused: bool, labels: str = "text", shuffle: bool | None = None) -> None:
        """``shuffle``: the state of the shuffle button; None takes the button off."""
        prev, pause, nxt, _stop = button_labels(labels, "track", paused=paused)
        self.previous.label, self.pause.label, self.skip.label = prev, pause, nxt
        button = self.shuffle_button
        button.label = SHUFFLE_LABELS.get(labels, SHUFFLE_LABELS["text"])
        button.style = discord.ButtonStyle.success if shuffle else discord.ButtonStyle.secondary
        if shuffle is None:
            if button in self.children:
                self.remove_item(button)
        elif button not in self.children:
            self.add_item(button)

    @discord.ui.button(label="|<<", custom_id="nb:prev", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction):
            result = await player.previous()
            if text := PREVIOUS_NOTES.get(result.status):
                await _reply(interaction, text)

    @discord.ui.button(label="||", custom_id="nb:pause", style=discord.ButtonStyle.secondary)
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # The action goes first and the click is acknowledged afterwards: Discord's round trip
        # for the acknowledgement would otherwise delay it (a quick action, well within 3 s).
        if player := await _guard(interaction, defer=False):
            try:
                if player.is_paused():
                    await player.resume()
                else:
                    await player.pause()
            finally:
                await _acknowledge(interaction)

    @discord.ui.button(label=">>|", custom_id="nb:next", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if player := await _guard(interaction, defer=False):
            try:
                player.skip()  # before the acknowledgement: see pause()
            finally:
                await _acknowledge(interaction)

    @discord.ui.button(label="><", custom_id="nb:shuffle", style=discord.ButtonStyle.secondary)
    async def shuffle_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if player := await _guard(interaction):
            await player.toggle_shuffle()


class LegacyControls(SafeErrors, discord.ui.View):
    """Buttons that panels no longer have but messages posted earlier may still show."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="[]", custom_id="nb:stop", style=discord.ButtonStyle.secondary)
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if player := await _guard(interaction):
            await player.destroy()


__all__ = [
    "PANEL_COLOR",
    "LegacyControls",
    "Panel",
    "PanelState",
    "PlayerControls",
    "button_labels",
    "clean",
    "clock",
    "fit",
    "progress_bar",
    "render_panel",
]
