"""Tests for the persisted panel messages, the startup cleanup and the previous button."""

import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from noteblock.panel_store import PanelStore, cleanup_stored
from noteblock.player import PREVIOUS_RESTART_AFTER, GuildPlayer


def _http_error(cls: type[discord.HTTPException]) -> discord.HTTPException:
    return cls(mock.Mock(status=404, reason="x"), "gone")


class FakePartial:
    def __init__(self, log: list, message_id: int, error: Exception | None) -> None:
        self.log, self.id, self.error = log, message_id, error

    async def delete(self) -> None:
        if self.error:
            raise self.error
        self.log.append(("delete", self.id))

    async def edit(self, **kwargs: object) -> None:
        if self.error:
            raise self.error
        self.log.append(("edit", self.id, kwargs))


class FakeChannel:
    def __init__(self, log: list, error: Exception | None = None) -> None:
        self.log, self.error = log, error

    def get_partial_message(self, message_id: int) -> FakePartial:
        return FakePartial(self.log, message_id, self.error)


class FakeBot:
    def __init__(self, store: PanelStore, channels: dict, sticky=True, quiet=False) -> None:
        self.panel_store = store
        self.channels = channels
        self.settings = SimpleNamespace(get=lambda gid: SimpleNamespace(sticky=sticky, quiet=quiet))

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        raise _http_error(discord.NotFound)


class StoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "panels.json"
        self.store = PanelStore(self.path)

    def test_set_clear_persist(self) -> None:
        self.store.set(1, "panel", 10, 100, "track")
        self.store.set(1, "record", 10, 99, "track")
        again = PanelStore(self.path)
        self.assertEqual(again.get(1, "panel"), (10, 100, "track"))
        self.assertEqual(again.get(1, "record"), (10, 99, "track"))
        again.clear(1, "panel", message_id=555)  # a different message: kept
        self.assertIsNotNone(again.get(1, "panel"))
        again.clear(1, "panel", message_id=100)
        self.assertIsNone(PanelStore(self.path).get(1, "panel"))

    def test_damaged_file_is_ignored(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(PanelStore(self.path).take_all(), [])

    async def test_cleanup_deletes_when_sticky(self) -> None:
        log: list = []
        self.store.set(1, "panel", 10, 100, "track")
        self.store.set(1, "record", 10, 99, "track")
        bot = FakeBot(self.store, {10: FakeChannel(log)})
        self.assertEqual(await cleanup_stored(bot), 2)
        self.assertCountEqual(log, [("delete", 100), ("delete", 99)])
        self.assertEqual(PanelStore(self.path).take_all(), [])

    async def test_cleanup_strips_buttons_when_not_sticky(self) -> None:
        log: list = []
        self.store.set(1, "panel", 10, 100, "track")
        bot = FakeBot(self.store, {10: FakeChannel(log)}, sticky=False)
        await cleanup_stored(bot)
        self.assertEqual(log, [("edit", 100, {"view": None})])

    async def test_cleanup_tolerates_missing_things(self) -> None:
        log: list = []
        self.store.set(1, "panel", 10, 100, "track")  # message gone
        self.store.set(2, "panel", 20, 200, "track")  # channel gone
        self.store.set(3, "panel", 30, 300, "track")  # no permission
        self.store.set(4, "panel", 40, 400, "track")  # fine
        channels = {
            10: FakeChannel(log, _http_error(discord.NotFound)),
            30: FakeChannel(log, _http_error(discord.Forbidden)),
            40: FakeChannel(log),
        }
        bot = FakeBot(self.store, channels)
        self.assertEqual(await cleanup_stored(bot), 1)
        self.assertEqual(log, [("delete", 400)])
        self.assertEqual(self.store.take_all(), [])


class FakeMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.channel = SimpleNamespace(id=10)


class PostDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PanelStore(Path(tmp.name) / "panels.json")
        self.player = SimpleNamespace(
            bot=SimpleNamespace(panel_store=self.store),
            guild=SimpleNamespace(id=1),
            panel=None,
            _panel_tasks=set(),
            _record=None,
        )

    def test_finish_moves_panel_to_record_and_forget_clears(self) -> None:
        self.store.set(1, "panel", 10, 100, "track")
        panel = SimpleNamespace(message=FakeMessage(100), kind="track", finish=mock.Mock())
        with mock.patch("noteblock.player.asyncio.create_task") as create:
            create.return_value = mock.Mock()
            GuildPlayer._spawn_finish(self.player, panel, "FINISHED")
        self.assertIsNone(self.store.get(1, "panel"))
        self.assertEqual(self.store.get(1, "record"), (10, 100, "track"))
        panel2 = SimpleNamespace(message=FakeMessage(101), kind="track")
        self.store.set(1, "panel", 10, 101, "track")
        self.player.panel = panel2
        GuildPlayer.forget_panel(self.player, panel2)
        self.assertIsNone(self.store.get(1, "panel"))


class FakeVC(discord.VoiceClient):
    def __init__(self) -> None:  # no real connection
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class PreviousTests(unittest.IsolatedAsyncioTestCase):
    def _player(self, *, history: list, position: float, current="cur", restart=True):
        vc = FakeVC()
        queue = SimpleNamespace(front=[], put_front=lambda t: queue.front.append(t))
        calls: list = []

        async def restart_current(at: float = 0.0) -> bool:
            calls.append(at)
            return restart

        player = SimpleNamespace(
            current=current,
            guild=SimpleNamespace(voice_client=vc),
            history=deque(history),
            position=position,
            queue=queue,
            _keep_history=True,
            restart_current=restart_current,
        )
        return player, vc, calls

    async def test_nothing_playing(self) -> None:
        player, _, calls = self._player(history=[], position=0, current=None)
        result = await GuildPlayer.previous(player)
        self.assertEqual((result.status, result.track), ("none", None))
        self.assertEqual(calls, [])

    async def test_empty_history_restarts_current(self) -> None:
        player, vc, calls = self._player(history=[], position=2)
        result = await GuildPlayer.previous(player)
        self.assertEqual((result.status, result.track), ("no_previous", "cur"))
        self.assertEqual(calls, [0.0])
        self.assertFalse(vc.stopped)

    async def test_restart_failure_is_reported(self) -> None:
        player, _, _ = self._player(history=[], position=2, restart=False)
        self.assertEqual((await GuildPlayer.previous(player)).status, "failed")

    async def test_old_position_restarts_even_with_history(self) -> None:
        player, vc, calls = self._player(history=["old"], position=PREVIOUS_RESTART_AFTER + 1)
        result = await GuildPlayer.previous(player)
        self.assertEqual(result.status, "restarted")
        self.assertEqual(calls, [0.0])
        self.assertFalse(vc.stopped)
        self.assertEqual(list(player.history), ["old"])

    async def test_young_position_goes_back(self) -> None:
        player, vc, calls = self._player(history=["old"], position=1)
        result = await GuildPlayer.previous(player)
        self.assertEqual((result.status, result.track), ("back", "old"))
        self.assertEqual(calls, [])
        self.assertTrue(vc.stopped)
        self.assertEqual(player.queue.front, ["cur", "old"])  # "old" is played first
        self.assertFalse(player._keep_history)
        self.assertEqual(len(player.history), 0)


if __name__ == "__main__":
    unittest.main()
