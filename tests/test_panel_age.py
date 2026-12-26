"""Discord allows very few edits of an old message, so a live panel is posted again in time; the
simulation runs the real ``Panel._run`` against a model of the channel's limits."""

import asyncio
import random
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from noteblock import panel as panel_mod
from noteblock.panel import Panel
from noteblock.sources import Track

HOUR = 3600.0
SNOWFLAKE_EPOCH = 1_420_070_400.0


def snowflake(at: float, serial: int) -> int:
    return (int((at - SNOWFLAKE_EPOCH) * 1000) << 22) + serial


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self._yield = asyncio.sleep  # the real one, taken before it is patched

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += max(delay, 0.0)
        await self._yield(0)


class Channel:
    """The limits as observed: an edit bucket of 5 per 5 s, which discord.py waits out before it
    is exceeded, and one edit per 5 s of a message older than an hour, which it can't know about."""

    id = 77

    def __init__(self, clock: Clock, can_send: bool = True) -> None:
        self.clock, self.can_send = clock, can_send
        self.window_start, self.used = -1e18, 0
        self.old_edit = -1e18
        self.limited = 0  # 429 answers
        self.sends: list[bool] = []  # the ``silent`` flag of each
        self.deleted: list[int] = []
        self.edits: list[float] = []

    async def edit(self, message: "Message") -> None:
        if self.clock.now - self.window_start >= 5:
            self.window_start, self.used = self.clock.now, 0
        if self.used >= 5:  # discord.py sleeps until the reset instead of asking
            await self.clock.sleep(self.window_start + 5 - self.clock.now)
            self.window_start, self.used = self.clock.now, 0
        self.used += 1
        await self.clock.sleep(0.15)
        if self.clock.now - message.created > HOUR:
            if self.clock.now - self.old_edit < 5:
                self.limited += 1
                error = discord.HTTPException(SimpleNamespace(status=429, reason="429"), "30046")
                error.retry_after = 5.0
                raise error
            self.old_edit = self.clock.now
        self.edits.append(self.clock.now)

    async def send(self, **kwargs) -> "Message":
        if not self.can_send:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="no"), "missing access")
        await self.clock.sleep(0.2)
        self.sends.append(kwargs["silent"])
        return Message(self)


class Message:
    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self.created = channel.clock.now
        self.id = snowflake(self.created, len(channel.sends))

    async def edit(self, **kwargs) -> None:
        await self.channel.edit(self)

    async def delete(self) -> None:
        self.channel.deleted.append(self.id)


class Player:
    def __init__(self, clock: Clock, track: Track) -> None:
        self.current, self.clock, self.begin = track, clock, clock.now
        self.upcoming: list[Track] = []
        self.filters = SimpleNamespace(speed=1.0)
        self.filter_label = None
        self.settings = SimpleNamespace(style="compact", labels="text")
        self.guild = SimpleNamespace(id=1)

    @property
    def position(self) -> float:
        return self.clock.now - self.begin

    def is_paused(self) -> bool:
        return False

    def forget_panel(self, panel) -> None:
        pass


class Simulated(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        panel_mod._backoffs.clear()
        self.addCleanup(panel_mod._backoffs.clear)
        self.clock = Clock()
        track = Track(title="Song", query="q", duration=10 * int(HOUR))
        self.player = Player(self.clock, track)
        namespace = SimpleNamespace(
            sleep=self.clock.sleep,
            Lock=asyncio.Lock,
            ensure_future=asyncio.ensure_future,
            shield=asyncio.shield,
            wait=asyncio.wait,
            CancelledError=asyncio.CancelledError,
        )
        clock = SimpleNamespace(monotonic=self.clock.time, time=self.clock.time)
        for patch in (
            mock.patch.object(panel_mod, "asyncio", namespace),
            mock.patch.object(panel_mod, "time", clock),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    async def run_panel(self, channel: Channel, seconds: float, clicks: bool = True) -> Panel:
        panel = Panel(self.player, self.player.current, "A")
        panel._adopt(Message(channel))
        panel._key = panel._key_of(panel.state())
        rnd = random.Random(1)
        end = self.clock.now + seconds

        async def watch() -> None:
            click = self.clock.now + 20
            while self.clock.now < end:
                if clicks and self.clock.now >= click:  # a button redraws the panel
                    click = self.clock.now + rnd.uniform(1, 40)
                    await panel.refresh(force=True)
                await self.clock._yield(0)
            panel.active = False

        watcher = asyncio.create_task(watch())
        await panel._run()
        await watcher
        return panel

    async def test_three_hours_with_button_edits_and_not_one_429(self) -> None:
        channel = Channel(self.clock)
        await self.run_panel(channel, 3 * HOUR)
        self.assertEqual(channel.limited, 0)
        self.assertEqual(channel.sends, [True, True, True])  # silently, every 55 minutes
        self.assertEqual(len(channel.deleted), 3)
        self.assertGreater(len(channel.edits), 3 * HOUR * 0.9)  # still about once a second

    async def test_without_the_repost_an_old_message_is_rate_limited(self) -> None:
        channel = Channel(self.clock)
        with mock.patch.object(panel_mod, "ROTATE_AFTER", 1e9):
            await self.run_panel(channel, 1.2 * HOUR, clicks=False)
        self.assertGreater(channel.limited, 0)

    async def test_when_posting_fails_the_old_message_is_edited_rarely(self) -> None:
        channel = Channel(self.clock, can_send=False)
        await self.run_panel(channel, 1.5 * HOUR, clicks=False)
        self.assertEqual(channel.limited, 0)
        start = self.player.begin
        late = [t for t in channel.edits if t - start > HOUR]
        self.assertGreater(len(late), 0)
        self.assertGreaterEqual(min(b - a for a, b in zip(late, late[1:], strict=False)), 9)

    async def test_a_panel_retired_while_it_is_posted_leaves_no_second_one(self) -> None:
        channel = Channel(self.clock)
        panel = Panel(self.player, self.player.current, "A")
        first = Message(channel)
        panel._adopt(first)
        send = channel.send

        async def retired_meanwhile(**kwargs):
            panel.stop_updates()
            return await send(**kwargs)

        channel.send = retired_meanwhile
        await panel.resend()
        self.assertEqual(panel.message.id, first.id)
        self.assertNotIn(first.id, channel.deleted)
        self.assertEqual(len(channel.deleted), 1)


class BackoffTests(unittest.TestCase):
    def test_each_further_episode_lasts_longer(self) -> None:
        backoff = panel_mod.Backoff()
        now = 1000.0
        lengths = []
        for _ in range(5):
            backoff.strike(now)
            backoff.strike(now + 2)  # the same episode
            lengths.append(round(backoff.until - now))
            now = backoff.until + 5
        self.assertEqual(lengths, [62, 122, 242, 302, 302])  # capped at 300 past the last sign
        backoff.strike(backoff.until + panel_mod.SLOW_CALM + 1)  # calm long enough: from the start
        self.assertEqual(backoff.level, 1)


class AgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_age_comes_from_the_snowflake(self) -> None:
        track = Track(title="Song", query="q", duration=100)
        player = Player(Clock(), track)
        panel = Panel(player, track, "A")
        old = SimpleNamespace(id=snowflake(time.time() - HOUR, 1))
        panel._adopt(old)
        self.assertTrue(panel._aged())
        panel._adopt(SimpleNamespace(id=1000))  # not a real id: as old as its adoption
        self.assertFalse(panel._aged())


if __name__ == "__main__":
    unittest.main()
