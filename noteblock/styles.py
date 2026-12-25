"""How the "Now playing" panel looks: one :class:`PanelState`, four pluggable styles.

``render(style, state)`` is pure and returns a :class:`Rendered`: the message content and/or the
embed to show. The styles (see ``STYLES`` in settings.py):

* ``compact`` (default): a normal embed, no ASCII box.
* ``minimal``: plain message text, two lines, no embed.
* ``retro``: the cassette faceplate drawn in ASCII, narrow enough for a phone.
* ``card``: a classic embed with fields.

Every style has a track and a radio variant (``state.kind``). All text drawn here is plain ASCII;
only titles and names can contain other characters, so every width calculation counts wide
(CJK, emoji, symbol) characters double.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from urllib.parse import urlparse

import discord

PANEL_COLOR = 0x1E1F22  # dark
INNER = 30  # retro: characters between the left and the right border
MARGIN = 2  # retro: blank columns inside the border on both sides
RETRO_BAR = INNER - 2 * MARGIN - 2  # retro: bar cells between its brackets
# compact / card: bar cells between its brackets; "01:23  [<28>]  03:33" is 44 columns
COMPACT_BAR = 28
MINIMAL_BAR = 20  # minimal: bar cells
# head-cell sub-steps (3 per cell, so a bar moves 3x as often as it has cells), weakest first
LINE_STEPS = ".:>"  # compact / minimal / card: =====.-----  =====:-----  =====>-----
RETRO_STEPS = "-=>"  # retro: [####-.....]  [####=.....]  [####>.....]
RADIO_FOOTER = "Stations by radio-browser.info"

# status shown in the retro status row
RETRO_STATUS = {
    "PLAYING": "PLAY",
    "PAUSED": "PAUSE",
    "LOADING": "LOAD",
    "FINISHED": "END",
    "STOPPED": "STOP",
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


def _bar(position: float, duration: int, cells: int, full: str, empty: str, steps: str) -> str:
    """A ``cells``-wide bar. Every cell has ``len(steps)`` sub-steps: the head cell shows the
    current one, so the bar moves ``cells * len(steps)`` times over the track, not ``cells``."""
    n = len(steps)
    units = int(min(max(position / duration, 0.0), 1.0) * cells * n)
    if units >= cells * n:
        return full * cells
    done, sub = divmod(units, n)
    return full * done + steps[sub] + empty * (cells - done - 1)


def progress_bar(position: float, duration: int | None, cells: int = RETRO_BAR) -> str:
    """Retro bar: ``[####=.....]`` for a known duration, ``[ LIVE ]==*====`` for an unknown one.

    Fill ``#``, empty ``.``; the head cell grows ``-`` then ``=`` then ``>`` before it turns ``#``.
    """
    if not duration:
        label = "[ LIVE ]"
        run = cells + 2 - len(label)
        at = int(position // 10) % run  # the marker creeps along while the stream plays
        return label + "=" * at + "*" + "=" * (run - at - 1)
    return "[" + _bar(position, duration, cells, "#", ".", RETRO_STEPS) + "]"


def line_bar(position: float, duration: int, cells: int) -> str:
    """``=====:-----`` (``cells`` characters) for the compact and minimal styles.

    Fill ``=``, empty ``-``; the head cell grows ``.`` then ``:`` then ``>`` before it turns ``=``.
    """
    return _bar(position, duration, cells, "=", "-", LINE_STEPS)


def split_title(title: str, webpage_url: str | None, source: str = "") -> tuple[str, str]:
    """(song, artist-or-source) from a "Artist - Song" style title.

    Without a separator the artist is ``source`` (the channel/uploader), else the site's host;
    never the host of YouTube, which says nothing.
    """
    for sep in (" - ", " — ", " – "):
        artist, found, song = title.partition(sep)
        if found and artist.strip() and song.strip():
            return song.strip(), artist.strip()
    if source:
        return title, source
    host = urlparse(webpage_url or "").netloc.lower().removeprefix("www.")
    if host.removeprefix("m.").removeprefix("music.") in ("youtube.com", "youtu.be"):
        host = ""
    return title, host


def track_labels(
    title: str,
    webpage_url: str | None = None,
    *,
    name: str = "",
    artist: str = "",
    uploader: str = "",
) -> tuple[str, str]:
    """(song, artist) of a track: known metadata first, then the title, then the uploader."""
    if name:
        return name, artist or uploader
    return split_title(title, webpage_url, uploader)


def md(text: str, cap: int) -> str:
    """``text`` as one line of Discord markdown: cut, escaped, without link-ending brackets."""
    text = discord.utils.escape_markdown(fit(text, cap))
    return text.replace("[", "(").replace("]", ")")


def link(text: str, url: str | None) -> str:
    """A masked link; the angle brackets keep Discord from adding a preview of the URL."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return text
    return f"[{text}](<{url.replace(')', '%29').replace(' ', '%20')}>)"


# --------------------------------------------------------------------------- state


@dataclass
class PanelState:
    """Everything a panel shows, whatever its style."""

    title: str
    subtitle: str = ""  # the artist; for radio "UA | MP3 128k"
    position: float = 0.0
    duration: int | None = None  # None: unknown length (live), drawn as LIVE
    status: str = "PLAYING"  # PLAYING, PAUSED, LOADING, or the final FINISHED / STOPPED
    queue_len: int | None = None  # None: not shown
    next_title: str | None = None
    show_next: bool = True  # False: no "next" at all (radio, final state)
    filter_text: str | None = None
    kind: str = "track"  # "track" or "radio"
    side: str = "A"  # retro: the cassette side
    paused: bool = False
    shuffle: bool | None = None  # the shuffle button: on / off; None: no button
    final: bool = False  # static record: no buttons
    url: str | None = None  # link of the title
    thumbnail: str | None = None
    requester: str = ""  # a mention (embed fields) ...
    requester_name: str = ""  # ... and the plain name (footers)
    tags: str = ""  # radio: "rock, pop"
    hist: str | None = None  # radio: "3/10"
    offline: bool = False  # radio: the station list comes from the saved copy
    ends_at: int | None = None  # unix time the playing track ends (shown as a live countdown)
    started_at: int | None = None  # radio: unix time the station started


@dataclass
class Rendered:
    """What a panel message shows: text and/or an embed (the other one is cleared on edit)."""

    content: str | None = None
    embed: discord.Embed | None = None

    def key(self) -> tuple:
        return (self.content, self.embed.to_dict() if self.embed else None)


def _tag(state: PanelState) -> str:
    """The status word appended to a progress line (nothing while it plays normally)."""
    return "" if state.status == "PLAYING" else state.status


def _join(parts: list[str], sep: str) -> str:
    return sep.join(p for p in parts if p)


# --------------------------------------------------------------------------- compact


def _compact_progress(state: PanelState) -> str:
    """The inline-code progress line shared by compact and card."""
    if state.kind == "radio":
        parts = [
            "LIVE",
            clock(state.position),
            f"HIST {state.hist}" if state.hist else "",
            "OFFLINE" if state.offline else "",
        ]
    elif state.duration:
        bar = line_bar(state.position, state.duration, COMPACT_BAR)
        parts = [clock(state.position), f"[{bar}]", clock(state.duration)]
    else:
        parts = ["LIVE", clock(state.position)]
    return "`" + _join([*parts, _tag(state)], "  ") + "`"


def _small_line(state: PanelState) -> str:
    """``next: ...  |  queue 3  |  bass+5`` as Discord small text; empty when nothing to say."""
    parts = []
    if state.kind == "radio":
        parts.append(md(state.tags, 50) if state.tags else "")
    else:
        if state.show_next and state.next_title:
            parts.append("next: " + md(state.next_title, 40))
        if state.queue_len:
            parts.append(f"queue {state.queue_len}")
    if state.filter_text:
        parts.append(md(state.filter_text, 40))
    text = _join(parts, "  |  ")
    return f"-# {text}" if text else ""


def render_compact(state: PanelState) -> Rendered:
    lines = []
    if state.subtitle:
        lines.append(md(state.subtitle, 80))
    lines.append(_compact_progress(state))
    if small := _small_line(state):
        lines.append(small)
    embed = discord.Embed(
        color=PANEL_COLOR,
        title=clean(state.title)[:256] or None,
        url=state.url if (state.url or "").lower().startswith(("http://", "https://")) else None,
        description="\n".join(lines),
    )
    if state.thumbnail:
        embed.set_thumbnail(url=state.thumbnail)
    if state.kind == "radio":
        embed.set_footer(text=RADIO_FOOTER)
    elif state.requester_name:
        embed.set_footer(text=f"requested by: {clean(state.requester_name)[:100]}")
    return Rendered(embed=embed)


# --------------------------------------------------------------------------- minimal


def render_minimal(state: PanelState) -> Rendered:
    head = link(md(state.title, 90), state.url)
    if state.subtitle:
        head += " - " + md(state.subtitle, 60)
    if state.kind == "radio":
        parts = [
            "LIVE " + clock(state.position),
            f"HIST {state.hist}" if state.hist else "",
            "OFFLINE" if state.offline else "",
        ]
    elif state.duration:
        bar = line_bar(state.position, state.duration, MINIMAL_BAR)
        parts = [f"{clock(state.position)} / {clock(state.duration)}", bar]
    else:
        parts = ["LIVE " + clock(state.position)]
    if state.kind != "radio" and state.queue_len:
        parts.append(f"queue {state.queue_len}")
    if state.filter_text:
        parts.append(clean(state.filter_text))
    parts.append(_tag(state))
    line = f"`{_join(parts, '   ')}`"
    return Rendered(content=f"> {head}\n{line}")


# --------------------------------------------------------------------------- retro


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
    return _line(f"{label} " + fit(value, INNER - 2 * MARGIN - len(label) - 1))


def render_retro(state: PanelState) -> Rendered:
    radio = state.kind == "radio"
    tag = "[ RADIO ]" if radio else f"[ SIDE {state.side} ]"
    rule = "+" + "-" * INNER + "+"
    cap = INNER - 2 * MARGIN
    total = clock(state.duration) if state.duration else "--:--"
    now = clock(state.position)
    times = now + total.rjust(cap - len(now))

    head = RETRO_STATUS.get(state.status, state.status[:5])
    if radio:
        row = _join(
            [head, f"HIST {state.hist}" if state.hist else "", "OFFLINE" if state.offline else ""],
            "  ",
        )
    else:
        row = head
        if state.queue_len is not None:
            row += f"  q:{state.queue_len}"
        room = cap - len(row) - 2
        if state.show_next and state.next_title and room >= 10:
            row += "  " + fit("next: " + state.next_title, room)

    lines = [rule, _two("NOTEBLOCK", tag), "|" + "=" * INNER + "|"]
    lines.append(_line("> " + fit(state.title.upper(), cap - 2)))
    if state.subtitle:
        lines.append(_line("  " + fit(state.subtitle, cap - 2)))
    lines += [_line(progress_bar(state.position, state.duration)), _line(times), _line(row)]
    if radio and state.tags:
        lines.append(_field("TAGS", state.tags))
    if state.filter_text:
        lines.append(_field("FILTER", state.filter_text))
    lines.append(rule)
    text = "```text\n" + "\n".join(lines) + "\n```"
    return Rendered(content=text)


def render_panel(state: PanelState) -> str:
    """The retro faceplate as a fenced ``text`` code block."""
    return render_retro(state).content or ""


# --------------------------------------------------------------------------- card


def render_card(state: PanelState) -> Rendered:
    radio = state.kind == "radio"
    lines = []
    if state.subtitle:
        lines.append(md(state.subtitle, 80))
    lines.append(_compact_progress(state))
    embed = discord.Embed(
        color=PANEL_COLOR,
        title=clean(state.title)[:256] or None,
        url=state.url if (state.url or "").lower().startswith(("http://", "https://")) else None,
        description="\n".join(lines),
    )
    embed.set_author(name="On air" if radio else "Now playing")
    if radio:
        if state.tags:
            embed.add_field(name="Tags", value=md(state.tags, 100))
        if state.hist:
            embed.add_field(name="History", value=state.hist)
        embed.add_field(name="Source", value="offline cache" if state.offline else "live")
        embed.set_footer(text=RADIO_FOOTER)
    else:
        if state.queue_len is not None:
            embed.add_field(name="Queue", value=str(state.queue_len))
        if state.show_next:
            embed.add_field(
                name="Next", value=md(state.next_title, 60) if state.next_title else "-"
            )
        if state.requester:
            embed.add_field(name="Requested by", value=state.requester)
    if state.filter_text:
        embed.add_field(name="Filter", value=md(state.filter_text, 60))
    if state.thumbnail:
        embed.set_thumbnail(url=state.thumbnail)
    return Rendered(embed=embed)


RENDERERS = {
    "compact": render_compact,
    "minimal": render_minimal,
    "retro": render_retro,
    "card": render_card,
}


def render(style: str, state: PanelState) -> Rendered:
    """The panel in ``style`` (an unknown name falls back to compact)."""
    return RENDERERS.get(style, render_compact)(state)


__all__ = [
    "PANEL_COLOR",
    "PanelState",
    "Rendered",
    "clean",
    "clock",
    "fit",
    "line_bar",
    "progress_bar",
    "render",
    "render_panel",
    "split_title",
    "track_labels",
]
