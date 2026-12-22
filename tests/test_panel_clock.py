"""Tests for the second-aligned panel clock and the finer ASCII progress bars."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from noteblock import panel as panel_mod
from noteblock.panel import (
    LATENCY_MAX,
    LATENCY_MIN,
    LATENCY_START,
    MIN_EDIT_GAP,
    Panel,
    next_tick,
    update_latency,
)
from noteblock.sources import Track
from noteblock.styles import (
    COMPACT_BAR,
    MINIMAL_BAR,
    RETRO_BAR,
    PanelState,
    line_bar,
    progress_bar,
    render,
)


class NextTickTests(unittest.TestCase):
    def test_sleeps_to_boundary_minus_latency(self) -> None:
        boundary, delay = next_tick(83.4, 1.0, 0.25, None)
        self.assertEqual(boundary, 84)
        self.assertAlmostEqual(delay, 0.6 - 0.25)

    def test_exact_second_waits_a_full_one(self) -> None:
        boundary, delay = next_tick(83.0, 1.0, 0.25, None)
        self.assertEqual(boundary, 84)
        self.assertAlmostEqual(delay, 0.75)

    def test_speed_scales_wall_time(self) -> None:
        _, slow = next_tick(10.5, 0.5, 0.25, None)  # 0.5 source seconds take a whole second
        self.assertAlmostEqual(slow, 1.0 - 0.25)
        boundary, fast = next_tick(10.5, 2.0, 0.25, None)
        self.assertEqual(boundary, 11)  # no edit in the past: 0.25 s of wall time, minus latency
        self.assertAlmostEqual(fast, 0.0)

    def test_fast_filter_skips_boundaries_to_keep_the_gap(self) -> None:
        # at speed 2 a source second is half a wall second: some seconds are never shown
        boundary, delay = next_tick(10.0, 2.0, 0.25, 0.0)
        self.assertEqual(boundary, 13)  # 12 would be 0.75 s away, inside the gap
        self.assertGreaterEqual(delay, MIN_EDIT_GAP)

    def test_late_boundary_is_not_edited_twice(self) -> None:
        # the boundary is within the latency and an edit just went out: skip to the next one
        boundary, delay = next_tick(10.95, 1.0, 0.25, 0.1)
        self.assertEqual(boundary, 12)
        self.assertAlmostEqual(delay, 1.05 - 0.25)

    def test_no_negative_sleep(self) -> None:
        _, delay = next_tick(10.95, 1.0, 0.25, None)
        self.assertEqual(delay, 0.0)

    def test_edits_never_closer_than_the_gap(self) -> None:
        for speed in (0.5, 1.0, 1.25, 2.0, 3.0):
            clock, last, pos = 0.0, None, 0.0
            starts = []
            for _ in range(40):
                since = None if last is None else clock - last
                _, delay = next_tick(pos, speed, 0.25, since)
                clock += delay
                pos += delay * speed
                starts.append(clock)
                last = clock
            gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
            self.assertTrue(all(g >= MIN_EDIT_GAP - 1e-9 for g in gaps), (speed, min(gaps)))

    def test_steady_state_shows_every_second_in_turn(self) -> None:
        clock, last, pos, shown = 0.0, None, 0.4, []
        for _ in range(10):
            since = None if last is None else clock - last
            boundary, delay = next_tick(pos, 1.0, 0.25, since)
            clock += delay
            pos += delay
            shown.append(boundary)
            last = clock
        self.assertEqual(shown, list(range(1, 11)))

    def test_bad_speed_is_treated_as_one(self) -> None:
        self.assertEqual(next_tick(5.5, 0.0, 0.25, None), next_tick(5.5, 1.0, 0.25, None))


class LatencyTests(unittest.TestCase):
    def test_moves_toward_the_sample(self) -> None:
        value = update_latency(0.25, 0.65)
        self.assertGreater(value, 0.25)
        self.assertLess(value, 0.65)

    def test_converges(self) -> None:
        value = LATENCY_START
        for _ in range(60):
            value = update_latency(value, 0.5)
        self.assertAlmostEqual(value, 0.5, places=3)

    def test_clamped(self) -> None:
        self.assertEqual(update_latency(0.9, 30.0), LATENCY_MAX)
        self.assertEqual(update_latency(0.1, -5.0), LATENCY_MIN)
        for _ in range(50):
            self.assertLessEqual(update_latency(LATENCY_MAX, 99.0), LATENCY_MAX)


class FakeMessage:
    def __init__(self, delay: float = 0.0) -> None:
        self.edits: list[dict] = []
        self.delay = delay

    async def edit(self, **kwargs) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        self.edits.append(kwargs)


class FakePlayer:
    def __init__(self, track: Track) -> None:
        self.current = track
        self.position = 30.0
        self.paused = False
        self.upcoming: list[Track] = []
        self.filters = SimpleNamespace(speed=1.0)
        self.filter_label = None
        self.settings = SimpleNamespace(style="compact", labels="text")
        self.guild = SimpleNamespace(id=1)

    def is_paused(self) -> bool:
        return self.paused

    def forget_panel(self, panel) -> None:
        pass


def make() -> tuple[FakePlayer, Panel]:
    track = Track(title="Song", query="q", duration=230)
    player = FakePlayer(track)
    panel = Panel(player, track, "A")
    panel.message = FakeMessage()
    return player, panel


def description(message: FakeMessage) -> str:
    return message.edits[-1]["embed"].description


class RefreshClockTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_edit_shows_the_boundary_second(self) -> None:
        player, panel = make()
        player.position = 83.78  # the edit is sent ahead of the boundary
        await panel.refresh(at=84)
        self.assertIn("01:24", description(panel.message))

    async def test_seek_overrides_the_scheduled_second(self) -> None:
        player, panel = make()
        player.position = 120.2
        await panel.refresh(at=84)
        self.assertIn("02:00", description(panel.message))

    async def test_no_double_edit_within_the_gap(self) -> None:
        player, panel = make()
        player.position = 10.9
        await panel.refresh(at=11)
        player.position = 11.8
        await panel.refresh(at=12)  # 0 s later: too soon
        self.assertEqual(len(panel.message.edits), 1)
        panel._last_edit -= MIN_EDIT_GAP
        await panel.refresh(at=12)
        self.assertEqual(len(panel.message.edits), 2)
        self.assertIn("00:12", description(panel.message))

    async def test_forced_redraw_ignores_the_gap_but_counts_for_it(self) -> None:
        player, panel = make()
        await panel.refresh(force=True)
        await panel.refresh(force=True)
        self.assertEqual(len(panel.message.edits), 2)
        player.position = 41.0
        await panel.refresh()
        self.assertEqual(len(panel.message.edits), 2)

    async def test_edit_time_feeds_the_latency_average(self) -> None:
        player, panel = make()
        panel.message = FakeMessage(delay=0.3)
        player.position = 40.0
        await panel.refresh()
        self.assertGreater(panel._latency, LATENCY_START)
        self.assertLessEqual(panel._latency, LATENCY_MAX)

    async def test_paused_makes_no_periodic_edits(self) -> None:
        player, panel = make()
        player.paused = True
        panel._key = panel._key_of(panel.state())
        sleeps = 0

        async def fake_sleep(delay: float) -> None:
            nonlocal sleeps
            sleeps += 1
            self.assertEqual(delay, panel_mod.PAUSED_POLL)
            if sleeps >= 4:
                panel.active = False

        with mock.patch.object(panel_mod.asyncio, "sleep", fake_sleep):
            await panel._run()
        self.assertEqual(sleeps, 4)
        self.assertEqual(panel.message.edits, [])

    async def test_run_edits_once_per_second_when_playing(self) -> None:
        player, panel = make()
        player.position = 30.4
        panel._key = panel._key_of(panel.state())
        delays: list[float] = []

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            player.position += delay  # real time passes
            if len(delays) >= 3:
                panel.active = False

        clock = [100.0]

        def mono() -> float:
            return clock[0]

        async def advance(delay: float) -> None:
            clock[0] += delay
            await fake_sleep(delay)

        with (
            mock.patch.object(panel_mod.asyncio, "sleep", advance),
            mock.patch.object(panel_mod.time, "monotonic", mono),
        ):
            await panel._run()
        self.assertEqual(len(panel.message.edits), 2)
        self.assertIn("00:32", description(panel.message))


class BarTests(unittest.TestCase):
    DURATION = 180

    def test_widths(self) -> None:
        for pos in range(0, 181, 7):
            self.assertEqual(len(line_bar(pos, self.DURATION, COMPACT_BAR)), COMPACT_BAR)
            self.assertEqual(len(line_bar(pos, self.DURATION, MINIMAL_BAR)), MINIMAL_BAR)
            self.assertEqual(len(progress_bar(pos, self.DURATION)), RETRO_BAR + 2)

    def test_samples(self) -> None:
        self.assertEqual(line_bar(0, 180, 28), ".---------------------------")
        self.assertEqual(line_bar(180, 180, 28), "=" * 28)
        self.assertEqual(progress_bar(0, 180, 24), "[-" + "." * 23 + "]")
        self.assertEqual(progress_bar(180, 180, 24), "[" + "#" * 24 + "]")

    def test_pure_ascii(self) -> None:
        for pos in range(0, 181):
            for bar in (
                line_bar(pos, 180, COMPACT_BAR),
                progress_bar(pos, 180),
                progress_bar(pos, None),
            ):
                self.assertTrue(bar.isascii(), bar)

    def test_progress_is_monotonic_and_moves_often(self) -> None:
        def level(bar: str) -> int:
            """Sub-steps filled: full cells x3 plus the head's step."""
            full = bar.count("=") or bar.count("#")
            head = next((i for i, c in enumerate(".:>") if c in bar), 0)
            return full * 3 + head + (1 if any(c in bar for c in ".:>") else 0)

        for duration in (180, 240, 300):
            for cells in (COMPACT_BAR, MINIMAL_BAR):
                bars = [line_bar(s, duration, cells) for s in range(duration + 1)]
                levels = [level(b) for b in bars]
                self.assertEqual(levels, sorted(levels), (duration, cells))
                changes = [i for i in range(1, len(bars)) if bars[i] != bars[i - 1]]
                gaps = [b - a for a, b in zip(changes, changes[1:], strict=False)]
                limit = 1 + duration // (cells * 3 - 1) + 1
                self.assertLessEqual(max(gaps), limit, (duration, cells, max(gaps)))
            retro = [progress_bar(s, duration) for s in range(duration + 1)]
            changes = [i for i in range(1, len(retro)) if retro[i] != retro[i - 1]]
            gaps = [b - a for a, b in zip(changes, changes[1:], strict=False)]
            self.assertLessEqual(max(gaps), 5, duration)

    def test_each_style_renders_the_finer_bar(self) -> None:
        state = PanelState(title="T", position=91.0, duration=180)
        compact = render("compact", state).embed.description
        self.assertIn("[" + line_bar(91, 180, COMPACT_BAR) + "]", compact)
        self.assertLessEqual(len("01:31  [" + "x" * COMPACT_BAR + "]  03:00"), 44)
        self.assertIn(line_bar(91, 180, MINIMAL_BAR), render("minimal", state).content)
        self.assertIn(progress_bar(91, 180), render("retro", state).content)

    def test_retro_stays_in_its_box(self) -> None:
        lines = render("retro", PanelState(title="T", position=91.0, duration=180)).content
        rows = [r for r in lines.splitlines()[1:-1]]
        self.assertEqual(len({len(r) for r in rows}), 1)

    def test_radio_clock_counts_seconds(self) -> None:
        for pos, text in ((83.0, "01:23"), (84.0, "01:24"), (85.0, "01:25")):
            state = PanelState(title="FM", kind="radio", position=pos)
            self.assertIn(text, render("compact", state).embed.description)


if __name__ == "__main__":
    unittest.main()
