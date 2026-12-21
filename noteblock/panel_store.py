"""Remembers which panel messages the bot posted, so a restart can clean them up.

Panels are tracked in memory only; after a restart the old messages would keep their dead buttons
(or pile up as finished records). Per server this stores two slots in ``panels.json`` (next to
``settings.json``): the ``panel`` (live, has buttons) and the ``record`` (finished, static).
:func:`cleanup_stored` deletes or strips the stored messages; it runs at startup and on shutdown.
"""

from __future__ import annotations

import json
import logging
import os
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
        self.save()

    def clear(self, guild_id: int, slot: str, message_id: int | None = None) -> None:
        """Forget a slot (only if it still holds ``message_id``, when given)."""
        entry = self.get(guild_id, slot)
        if entry is None or (message_id is not None and entry[1] != message_id):
            return
        slots = self._data[guild_id]
        del slots[slot]
        if not slots:
            del self._data[guild_id]
        self.save()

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

    def save(self) -> None:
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
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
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
