"""Remembers which panel messages the bot posted, so a restart can clean them up.

Panels are tracked in memory only; after a restart the old messages would keep their dead buttons
(or pile up as finished records). Per server this stores two slots in ``panels.json`` (next to
``settings.json``): the ``panel`` (live, has buttons) and the ``record`` (finished, static).
:func:`cleanup_stored` deletes or strips the stored messages; it runs at startup and on shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import discord

from .settings import data_dir

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger(__name__)

FILE_NAME = "panels.json"
SLOTS = ("panel", "record")


class StoredPanel(NamedTuple):
    guild_id: int
    slot: str
    channel_id: int
    message_id: int
    kind: str


class PanelStore:
    """(channel, message, kind) of each server's current panel and last finished panel."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else data_dir() / FILE_NAME
        self._data: dict[int, dict[str, tuple[int, int, str]]] = {}
        self._io_lock = threading.Lock()  # guards the fields below
        self._io_lock_file = threading.Lock()  # one file write at a time
        self._latest: tuple[int, str] | None = None  # state waiting for the background writer
        self._gen = 0  # numbers the states; an older one never overwrites a newer file
        self._written = 0
        self._writing = False
        self.load()

    def load(self) -> None:
        self._data = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            guilds = raw["guilds"]
            if not isinstance(guilds, dict):
                raise TypeError("guilds is not an object")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("Ignoring the panels file %s: %s", self.path, e)
            return
        for key, slots in guilds.items():
            try:
                gid = int(key)
                for slot in SLOTS:
                    entry = slots.get(slot) if isinstance(slots, dict) else None
                    if entry:
                        self._data.setdefault(gid, {})[slot] = (
                            int(entry["channel_id"]),
                            int(entry["message_id"]),
                            str(entry.get("kind", "track")),
                        )
            except (ValueError, KeyError, TypeError, AttributeError):
                continue

    def get(self, guild_id: int, slot: str) -> tuple[int, int, str] | None:
        return self._data.get(guild_id, {}).get(slot)

    def set(self, guild_id: int, slot: str, channel_id: int, message_id: int, kind: str) -> None:
        self._data.setdefault(guild_id, {})[slot] = (channel_id, message_id, kind)
        self._changed()

    def clear(self, guild_id: int, slot: str, message_id: int | None = None) -> None:
        """Forget a slot (only if it still holds ``message_id``, when given)."""
        entry = self.get(guild_id, slot)
        if entry is None or (message_id is not None and entry[1] != message_id):
            return
        slots = self._data[guild_id]
        del slots[slot]
        if not slots:
            del self._data[guild_id]
        self._changed()

    def take_all(self) -> list[StoredPanel]:
        """Everything stored, removed from the store (and the file)."""
        entries = [
            StoredPanel(gid, slot, *entry)
            for gid, slots in self._data.items()
            for slot, entry in slots.items()
        ]
        self._data = {}
        self.save()
        return entries

    def _changed(self) -> None:
        """Persist a change without making the event loop wait for the disk (9 ms per write on
        the phone host, several per track change): the state is rendered here, the file is written
        by a worker thread, and changes made in the meantime share one write."""
        state = self._stamp()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no event loop (start-up, tests): just write it
            self._write(*state)
            return
        with self._io_lock:
            self._latest = state
            if self._writing:
                return
            self._writing = True
        loop.run_in_executor(None, self._drain)

    def _drain(self) -> None:
        while True:
            with self._io_lock:
                state, self._latest = self._latest, None
                if state is None:
                    self._writing = False
                    return
            self._write(*state)

    def save(self) -> None:
        """Write the current state now (and drop any older state still waiting to be written)."""
        state = self._stamp()
        with self._io_lock:
            self._latest = None
        self._write(*state)

    def _stamp(self) -> tuple[int, str]:
        with self._io_lock:
            self._gen += 1
            return self._gen, self._render()

    def _render(self) -> str:
        payload = {
            "version": 1,
            "guilds": {
                str(gid): {
                    slot: {"channel_id": c, "message_id": m, "kind": k}
                    for slot, (c, m, k) in slots.items()
                }
                for gid, slots in sorted(self._data.items())
            },
        }
        return json.dumps(payload, indent=2)

    def _write(self, gen: int, text: str) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            with self._io_lock_file:
                if gen < self._written:
                    return  # a newer state is already on disk
                self._written = gen
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written file
        except OSError as e:
            log.warning("Couldn't save the panels to %s: %s", self.path, e)


async def _channel(bot: NoteBlock, channel_id: int) -> object | None:
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:  # NotFound, Forbidden, ...
            return None
    return channel


async def cleanup_stored(bot: NoteBlock) -> int:
    """Delete (sticky or quiet server) or strip the buttons of every stored panel message.

    The store is emptied first, so panels posted meanwhile are kept. Returns how many messages
    were handled. Every failure is tolerated: the message may be gone or out of reach.
    """
    store: PanelStore | None = getattr(bot, "panel_store", None)
    if store is None:
        return 0
    handled = 0
    for entry in store.take_all():
        channel = await _channel(bot, entry.channel_id)
        partial = getattr(channel, "get_partial_message", None)
        if partial is None:
            continue
        message = partial(entry.message_id)
        settings = bot.settings.get(entry.guild_id)
        try:
            if settings.sticky or settings.quiet:
                await message.delete()
            else:
                await message.edit(view=None)
            handled += 1
        except discord.HTTPException as e:  # NotFound, Forbidden, ...
            log.info("Can't clean up the old panel %s: %s", entry.message_id, e)
    return handled


__all__ = ["PanelStore", "StoredPanel", "cleanup_stored"]
