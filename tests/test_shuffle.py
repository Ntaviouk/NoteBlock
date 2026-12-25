"""The shuffle button: when it shows, what it does to the queue, and the removed Stop button."""

import asyncio
import random
import types
import unittest
from unittest import mock

import discord

from noteblock import panel as panel_mod
from noteblock import player
from noteblock.panel import LegacyControls, Panel, PlayerControls
from noteblock.sources import Track


def tracks(count: int) -> list[Track]:
    return [Track(title=f"t{i}", query=f"https://youtu.be/{i}") for i in range(count)]


def ids(view: discord.ui.View) -> list[str]:
    return [item.custom_id for item in view.children]


class Base(unittest.IsolatedAsyncioTestCase):
    async def make_player(self) -> player.GuildPlayer:
        guild = types.SimpleNamespace(id=5151, voice_client=None)
        bot = types.SimpleNamespace(loop=asyncio.get_running_loop(), players={})
        with mock.patch.object(player.GuildPlayer, "_loop", new=lambda self: asyncio.sleep(0)):
            gp = player.GuildPlayer(bot, guild, channel=None)
        gp.cache = mock.Mock(close=mock.AsyncMock(), path=mock.Mock(return_value=None))
        gp._prefetch = mock.AsyncMock()
        gp.rng = random.Random(3)
        self.addAsyncCleanup(gp._stop_background)
        return gp

    async def playing(self, count: int = 6, *, playlist: bool = True) -> player.GuildPlayer:
        gp = await self.make_player()
        for track in tracks(count):
            gp.add(track)
        if playlist:
            gp.offer_shuffle()
        gp.current = Track(title="now", query="https://youtu.be/now")
        return gp

    def titles(self, gp) -> list[str]:
        return [t.title for t in gp.upcoming]


class ButtonTests(Base):
    async def test_stop_is_gone_from_the_panel_but_old_buttons_still_work(self):
        view = PlayerControls()
        view.show(paused=False)
        self.assertEqual(ids(view), ["nb:prev", "nb:pause", "nb:next"])
        self.assertEqual(ids(LegacyControls()), ["nb:stop"])
        self.assertTrue(LegacyControls().is_persistent())
        gp = mock.Mock(destroy=mock.AsyncMock())
        with mock.patch.object(panel_mod, "_guard", mock.AsyncMock(return_value=gp)):
            await LegacyControls().children[0].callback(mock.Mock())
        gp.destroy.assert_awaited_once()

    async def test_the_registered_view_has_the_shuffle_button(self):
        self.assertIn("nb:shuffle", ids(PlayerControls()))
        self.assertTrue(PlayerControls().is_persistent())

    async def shuffle_of(self, gp) -> discord.ui.Button | None:
        panel = Panel(gp, gp.current, "A")
        return next((i for i in panel.view.children if i.custom_id == "nb:shuffle"), None)

    async def test_visibility(self):
        self.assertIsNone(await self.shuffle_of(await self.playing(1, playlist=False)))
        self.assertIsNone(await self.shuffle_of(await self.playing(3, playlist=False)))
        self.assertIsNone(await self.shuffle_of(await self.playing(1)))
        gp = await self.playing(2)
        button = await self.shuffle_of(gp)
        self.assertEqual(button.style, discord.ButtonStyle.secondary)  # off by default
        self.assertEqual(button.label, ">< Shuffle")
        gp.queue.get_nowait()
        self.assertIsNone(await self.shuffle_of(gp))

    async def test_singles_after_a_drained_playlist_do_not_show_it(self):
        gp = await self.playing(2)
        gp.queue.get_nowait()
        gp.queue.get_nowait()
        for track in tracks(3):
            gp.add(track)
        self.assertFalse(gp.shuffle_available)

    async def test_the_button_follows_the_state_and_comes_back(self):
        gp = await self.playing(3)
        panel = Panel(gp, gp.current, "A")
        off = panel._key_of(panel.state())
        await gp.toggle_shuffle()
        panel._show_view(panel.state())
        self.assertNotEqual(panel._key_of(panel.state()), off)
        self.assertEqual(panel.view.shuffle_button.style, discord.ButtonStyle.success)
        panel.view.show(paused=False, shuffle=None)
        self.assertNotIn("nb:shuffle", ids(panel.view))
        panel.view.show(paused=False, shuffle=True)
        self.assertEqual(ids(panel.view)[-1], "nb:shuffle")


class OrderTests(Base):
    async def test_the_head_is_a_drawn_track_and_the_panel_shows_it(self):
        gp = await self.playing()
        expected = random.Random(3).randrange(6)
        self.assertNotEqual(expected, 0)  # the seed must really move something
        with mock.patch.object(gp, "_arm") as arm:
            await gp.toggle_shuffle()
        head = gp.upcoming[0]
        self.assertEqual(head.title, f"t{expected}")
        self.assertEqual(sorted(self.titles(gp)), [f"t{i}" for i in range(6)])
        arm.assert_called_with(head)  # armed, cached and looked up: the same track
        self.assertIs(gp.cache.sync.call_args.args[1][0], head)
        self.assertEqual(Panel(gp, gp.current, "A").state().next_title, head.title)

    async def test_off_gives_the_original_order_minus_what_was_played(self):
        gp = await self.playing()
        await gp.toggle_shuffle()
        played = []
        for _ in range(3):  # what the loop does at each track start: take the head, draw again
            played.append(gp.queue.get_nowait().title)
            gp._pick_next()
        for i in (6, 7, 8):  # added while shuffle is on
            gp.add(Track(title=f"t{i}", query=f"https://youtu.be/{i}"))
        gp._pick_next()
        await gp.toggle_shuffle()
        self.assertEqual(self.titles(gp), [f"t{i}" for i in range(9) if f"t{i}" not in played])
        self.assertNotEqual(played, ["t0", "t1", "t2"])

    async def test_off_between_tracks_restores_the_order_too(self):
        gp = await self.playing()
        await gp.toggle_shuffle()
        gp.current = None
        await gp.toggle_shuffle()
        self.assertEqual(self.titles(gp), [f"t{i}" for i in range(6)])

    async def test_turning_it_off_restores_the_order_and_replans(self):
        gp = await self.playing()
        await gp.toggle_shuffle()
        with mock.patch.object(gp, "_arm") as arm:
            await gp.toggle_shuffle()
        self.assertEqual(self.titles(gp), [f"t{i}" for i in range(6)])
        arm.assert_called_with(gp.upcoming[0])

    async def test_a_new_head_drops_the_armed_source_and_a_pending_attempt(self):
        gp = await self.playing()
        source = mock.Mock()
        pending = asyncio.create_task(asyncio.sleep(10))
        gp._armed = (gp.upcoming[0], source)
        await gp.toggle_shuffle()
        self.assertIsNone(gp._armed)
        gp._arming = (Track(title="other", query="q"), pending)
        gp._arm(gp.upcoming[0])
        self.assertIsNone(gp._arming)
        await asyncio.gather(pending, return_exceptions=True)
        self.assertTrue(pending.cancelled())

    async def test_no_effect_without_a_playlist(self):
        gp = await self.playing(playlist=False)
        gp.shuffle = True
        gp._pick_next()
        self.assertEqual(self.titles(gp), [f"t{i}" for i in range(6)])

    async def test_previous_returns_to_the_track_that_was_left(self):
        gp = await self.playing()
        gp.shuffle = True
        gp.history.append(Track(title="old", query="q"))
        vc = mock.Mock(spec=discord.VoiceClient)
        gp.guild.voice_client = vc
        await gp.previous()
        self.assertEqual(self.titles(gp)[:2], ["old", "now"])
        self.assertTrue(gp._keep_order)

    async def test_the_loop_draws_at_every_track_start(self):
        guild = types.SimpleNamespace(id=5252, voice_client=None)
        bot = types.SimpleNamespace(loop=asyncio.get_running_loop(), players={})
        gp = player.GuildPlayer(bot, guild, channel=None)
        self.addAsyncCleanup(gp._stop_background)
        self.addCleanup(gp.task.cancel)
        gp.rng = random.Random(3)
        gp.shuffle = True
        guild.voice_client = mock.Mock(spec=discord.VoiceClient)
        opened = []

        async def open_loading(track, vc):
            opened.append((track.title, self.titles(gp)))
            raise player.SourceError("no")  # the next one must be drawn all the same

        with (
            mock.patch.object(gp, "_open_loading", open_loading),
            mock.patch.object(gp, "_announce", mock.AsyncMock()),
            mock.patch.object(gp, "_plan"),
        ):
            for track in tracks(5):
                gp.add(track)
            gp.offer_shuffle()
            while len(opened) < 5:
                await asyncio.sleep(0)
        for (_, before), (title, _) in zip(opened, opened[1:], strict=False):
            self.assertEqual(title, before[0])
        self.assertEqual(sorted(t for t, _ in opened), [f"t{i}" for i in range(5)])
        self.assertNotEqual([t for t, _ in opened], [f"t{i}" for i in range(5)])


class GuardTests(Base):
    async def test_members_outside_the_voice_channel_cannot_toggle(self):
        gp = await self.playing()
        panel = Panel(gp, gp.current, "A")
        panel.message = mock.Mock(id=9, edit=mock.AsyncMock())
        gp.panel = panel
        channel = object()
        interaction = mock.Mock()
        interaction.client.players = {5151: gp}
        interaction.guild_id = 5151
        interaction.message.id = 9
        interaction.guild.voice_client.channel = channel
        interaction.user.voice = None
        interaction.response.send_message = mock.AsyncMock()
        await panel.view.shuffle_button.callback(interaction)
        self.assertFalse(gp.shuffle)
        interaction.response.send_message.assert_awaited_once()

        interaction.user.voice = types.SimpleNamespace(channel=channel)
        interaction.response.defer = mock.AsyncMock()
        await panel.view.shuffle_button.callback(interaction)
        self.assertTrue(gp.shuffle)
        interaction.response.defer.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
