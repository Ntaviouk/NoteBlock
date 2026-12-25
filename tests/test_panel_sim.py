"""Five minutes of the live clock on a virtual timeline: the real ``Panel._run`` against a fake
message whose edits take 50-400 ms, with and without rate-limit answers (429)."""

import asyncio
import random
import re
import statistics
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from noteblock import panel as panel_mod
from noteblock.panel import Panel
from noteblock.sources import Track

START = 0.37  # seconds into the track when the simulation begins
SECONDS = 300


class Clock:
    """Virtual time: ``sleep`` advances it, nothing really waits."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._yield = asyncio.sleep  # the real one, taken before it is patched

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += max(delay, 0.0)
        await self._yield(0)  # let the other tasks run


class SimMessage:
    def __init__(self, clock: Clock, rnd: random.Random, p429: float) -> None:
        self.clock, self.rnd, self.p429 = clock, rnd, p429
        self.t0 = clock.now
        self.shown: list[tuple[int, float]] = []  # (second on the clock, virtual landing time)
        self.limited = 0

    async def edit(self, **kwargs) -> None:
        latency = min(max(self.rnd.lognormvariate(-1.8, 0.55), 0.05), 0.4)
        sent = self.clock.now
        await self.clock.sleep(latency)
        if self.rnd.random() < self.p429:
            self.limited += 1
            error = discord.HTTPException(SimpleNamespace(status=429, reason="429"), "slow down")
            error.retry_after = self.rnd.choice([1.0, 2.0, 5.0])
            raise error
        text = kwargs["embed"].description
        minutes, seconds = map(int, re.search(r"(\d\d):(\d\d)", text).groups())
        self.shown.append((minutes * 60 + seconds, sent - self.t0 + latency / 2))


class SimPlayer:
    def __init__(self, track: Track, clock: Clock) -> None:
        self.current = track
        self.clock = clock
        self.begin = clock.now
        self.upcoming: list[Track] = []
        self.filters = SimpleNamespace(speed=1.0)
        self.filter_label = None
        self.settings = SimpleNamespace(style="compact", labels="text")
        self.guild = SimpleNamespace(id=1)

    @property
    def position(self) -> float:
        return START + self.clock.now - self.begin

    def is_paused(self) -> bool:
        return False

    def forget_panel(self, panel) -> None:
        pass


async def simulate(seed: int, p429: float) -> SimMessage:
    clock = Clock()
    rnd = random.Random(seed)
    track = Track(title="Song", query="q", duration=SECONDS + 60)
    player = SimPlayer(track, clock)
    panel = Panel(player, track, "A")
    message = panel.message = SimMessage(clock, rnd, p429)
    panel._key = panel._key_of(panel.state())
    real_sleep = clock._yield

    async def sleep(delay: float) -> None:
        # wake-up jitter of a loaded loop, then the time passes
        await clock.sleep(delay + rnd.uniform(0, 0.012))

    task_done = False

    async def stopper() -> None:
        nonlocal task_done
        while clock.now - player.begin < SECONDS:
            await real_sleep(0)
        task_done = True
        panel.active = False

    with (
        mock.patch.object(
            panel_mod,
            "asyncio",
            SimpleNamespace(
                sleep=sleep,
                Lock=asyncio.Lock,
                ensure_future=asyncio.ensure_future,
                wait=asyncio.wait,
                CancelledError=asyncio.CancelledError,
            ),
        ),
        mock.patch.object(
            panel_mod, "time", SimpleNamespace(monotonic=clock.monotonic, time=time.time)
        ),  # only the panel sees the virtual time, not the event loop
    ):
        watcher = asyncio.create_task(stopper())
        await panel._run()
        await watcher
    assert task_done
    return message


class ClockSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_second_is_shown_once_and_in_order(self) -> None:
        for seed in range(5):
            message = await simulate(seed, p429=0.0)
            seconds = [s for s, _ in message.shown]
            self.assertGreater(len(seconds), SECONDS - 3, seed)
            steps = {b - a for a, b in zip(seconds, seconds[1:], strict=False)}
            self.assertEqual(steps, {1}, (seed, steps))  # no skips, no repeats

    async def test_edits_land_close_to_the_second(self) -> None:
        errors: list[float] = []
        for seed in range(5):
            message = await simulate(seed, p429=0.0)
            errors += [landed - (second - START) for second, landed in message.shown[3:]]
        # the clock changes within +-250 ms of the real second, with a spread well under 100 ms
        self.assertLess(abs(statistics.mean(errors)), 0.15)
        self.assertLess(statistics.pstdev(errors), 0.1)
        self.assertLess(sorted(abs(e) for e in errors)[int(len(errors) * 0.95)], 0.25)

    async def test_rate_limits_skip_seconds_but_never_go_back_or_repeat(self) -> None:
        for seed in range(5):
            message = await simulate(seed, p429=0.02)
            self.assertGreater(message.limited, 0, seed)
            seconds = [s for s, _ in message.shown]
            steps = [b - a for a, b in zip(seconds, seconds[1:], strict=False)]
            self.assertGreaterEqual(min(steps), 1, seed)  # never backwards, never twice
            self.assertGreater(len(seconds), SECONDS * 0.8, seed)
            self.assertLessEqual(max(steps), 9, seed)  # the longest back-off is 5 s


if __name__ == "__main__":
    unittest.main()
