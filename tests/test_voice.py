"""Tests for noteblock.voice and the /settings access, using fakes (no Discord)."""

import logging
import unittest
from types import SimpleNamespace

import discord

from noteblock import voice
from noteblock.bot import Music
from noteblock.settings_ui import SettingsView


class FakeVC:
    def __init__(self, connected: bool, channel=None) -> None:
        self.connected = connected
        self.channel = channel
        self.disconnected = False

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self, force=False) -> None:
        self.disconnected = True
        self.guild.voice_client = None

    async def move_to(self, channel, timeout=None) -> None:
        self.channel = channel


class FakeChannel:
    id = 5

    def __init__(self, guild, results, connect=True, speak=True) -> None:
        self.guild, self.results, self.calls = guild, list(results), 0
        self.perms = SimpleNamespace(connect=connect, speak=speak)

    def permissions_for(self, _member):
        return self.perms

    async def connect(self, **kwargs):
        self.calls += 1
        outcome = self.results.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        vc = FakeVC(True, self)
        vc.guild = self.guild
        self.guild.voice_client = vc
        return vc


class FakePlayer:
    def __init__(self, bot, guild) -> None:
        self.bot, self.guild, self.destroyed = bot, guild, False

    async def destroy(self) -> None:
        self.destroyed = True
        self.bot.players.pop(self.guild.id, None)
        if self.guild.voice_client:
            await self.guild.voice_client.disconnect(force=True)


class FakeWS:
    def __init__(self) -> None:
        self.closed_with = []

    async def close(self, code=1000) -> None:
        self.closed_with.append(code)


def make():
    guild = SimpleNamespace(id=1, me=object(), voice_client=None)
    bot = SimpleNamespace(players={}, voice_failures=[], ws=FakeWS())
    return bot, guild


class EnsureVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_voice_client_is_cleaned(self):
        bot, guild = make()
        stale = FakeVC(False)
        stale.guild = guild
        guild.voice_client = stale
        player = FakePlayer(bot, guild)
        bot.players[guild.id] = player
        ch = FakeChannel(guild, [None])
        self.assertIsNone(await voice.ensure_voice(bot, guild, ch))
        self.assertTrue(stale.disconnected)
        self.assertTrue(player.destroyed)
        self.assertIsNot(guild.voice_client, stale)
        self.assertEqual(ch.calls, 1)

    async def test_connected_client_is_left_alone(self):
        bot, guild = make()
        ch = FakeChannel(guild, [])
        vc = FakeVC(True, ch)
        vc.guild = guild
        guild.voice_client = vc
        self.assertIsNone(await voice.ensure_voice(bot, guild, ch))
        self.assertFalse(vc.disconnected)

    async def test_timeout_then_success(self):
        bot, guild = make()
        ch = FakeChannel(guild, [TimeoutError(), None])
        self.assertIsNone(await voice.ensure_voice(bot, guild, ch))
        self.assertEqual(ch.calls, 2)
        self.assertEqual(bot.voice_failures, [])

    async def test_timeout_twice_gives_network_message(self):
        bot, guild = make()
        ch = FakeChannel(guild, [TimeoutError(), TimeoutError()])
        with self.assertLogs("noteblock", logging.WARNING) as logs:
            msg = await voice.ensure_voice(bot, guild, ch)
        self.assertEqual(msg, voice.NETWORK_MESSAGE)
        self.assertEqual(ch.calls, 2)
        self.assertEqual(len(bot.voice_failures), 1)
        self.assertEqual(bot.ws.closed_with, [])
        # The log names the exception type even though str(TimeoutError()) is empty.
        self.assertTrue(any("TimeoutError" in line for line in logs.output))

    async def test_missing_permission_message(self):
        bot, guild = make()
        ch = FakeChannel(guild, [], speak=False)
        self.assertEqual(await voice.ensure_voice(bot, guild, ch), voice.PERMISSION_MESSAGE)
        self.assertEqual(ch.calls, 0)

    async def test_two_failed_requests_recycle_gateway(self):
        bot, guild = make()
        for _ in range(2):
            ch = FakeChannel(guild, [TimeoutError(), TimeoutError()])
            await voice.ensure_voice(bot, guild, ch)
        self.assertEqual(bot.ws.closed_with, [4000])
        self.assertEqual(bot.voice_failures, [])

    async def test_old_failure_does_not_recycle(self):
        bot, guild = make()
        bot.voice_failures.append(-10_000.0)
        ch = FakeChannel(guild, [TimeoutError(), TimeoutError()])
        await voice.ensure_voice(bot, guild, ch)
        self.assertEqual(bot.ws.closed_with, [])
        self.assertEqual(len(bot.voice_failures), 1)


class SettingsAccessTests(unittest.IsolatedAsyncioTestCase):
    def test_no_default_permissions(self):
        cmd = Music.settings_menu
        self.assertIsNone(cmd.default_permissions)

    async def test_view_only_for_opener(self):
        sent = []

        async def send_message(*a, **k):
            sent.append(a)

        def inter(uid):
            return SimpleNamespace(
                user=SimpleNamespace(id=uid),
                response=SimpleNamespace(send_message=send_message),
                permissions=discord.Permissions.none(),  # no manage_guild
            )

        settings = SimpleNamespace(style="compact", labels="text", quiet=False, sticky=True)
        bot = SimpleNamespace(settings=SimpleNamespace(get=lambda _g: settings))
        view = SettingsView(bot, 1, 42)
        self.assertTrue(await view.interaction_check(inter(42)))
        self.assertFalse(await view.interaction_check(inter(7)))
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
