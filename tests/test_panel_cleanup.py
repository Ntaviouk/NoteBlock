"""Tests for deleting the previous finished panel (GuildPlayer.drop_record), using fakes."""

import asyncio
import unittest
from types import SimpleNamespace

from noteblock.player import GuildPlayer


class FakeMessage:
    def __init__(self) -> None:
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


async def _noop() -> None:
    return None


class DropRecordTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, *, sticky: bool, quiet: bool) -> FakeMessage:
        message = FakeMessage()
        panel = SimpleNamespace(message=message)
        player = SimpleNamespace(
            settings=SimpleNamespace(sticky=sticky, quiet=quiet),
            _record=(panel, asyncio.create_task(_noop())),
            _panel_tasks=set(),
            _delete_after=GuildPlayer._delete_after,
        )
        GuildPlayer.drop_record(player)
        await asyncio.gather(*player._panel_tasks)
        self.assertIsNone(player._record)
        return message

    async def test_sticky_deletes_finished_panel(self) -> None:
        self.assertTrue((await self._run(sticky=True, quiet=False)).deleted)

    async def test_quiet_deletes_finished_panel(self) -> None:
        self.assertTrue((await self._run(sticky=False, quiet=True)).deleted)

    async def test_both_off_keeps_finished_panel(self) -> None:
        self.assertFalse((await self._run(sticky=False, quiet=False)).deleted)


if __name__ == "__main__":
    unittest.main()
