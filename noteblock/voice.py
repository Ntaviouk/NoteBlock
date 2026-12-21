"""Joining a voice channel, with recovery after a network blip.

Why this exists: after a network outage the gateway may report ``RESUMED`` while Discord's voice
state/server events no longer reach the bot (or the bot's own voice state update goes nowhere), so
the voice handshake waits for events that never come and times out. A bot restart fixed it, a
retry alone did not. Here the connect is made short (so the user is not kept waiting), stale voice
clients are removed before every attempt, a failed attempt is retried once, and when two requests
in a row fail although the permissions are fine the gateway connection itself is recycled.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, TypeVar

import discord

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger("noteblock")

T = TypeVar("T")
_leaving: set[asyncio.Task] = set()  # keeps the clean-up tasks of join_while alive

CONNECT_TIMEOUT = 12.0  # seconds per attempt (discord.py's default is 30)
GATEWAY_RESET_WINDOW = 120.0  # two failed requests within this time recycle the gateway

PERMISSION_MESSAGE = "Can't connect to the voice channel. Check my permissions (Connect/Speak)."
NETWORK_MESSAGE = "Can't reach Discord voice right now (network). Try again in a few seconds."


async def drop_stale_voice(bot: NoteBlock, guild: discord.Guild) -> bool:
    """Remove a voice client that is not connected (and the player bound to it).

    Returns True if something was removed.
    """
    vc = guild.voice_client
    if vc is None or vc.is_connected():
        return False
    log.info("Dropping a stale voice client in guild %s", guild.id)
    player = bot.players.get(guild.id)
    if player is not None:
        await player.destroy()  # also disconnects the voice client
    vc = guild.voice_client
    if vc is not None:
        try:
            await vc.disconnect(force=True)
        except Exception:
            log.debug("Disconnecting the stale voice client failed", exc_info=True)
    return True


async def _attempt(guild: discord.Guild, channel: discord.abc.Connectable) -> None:
    vc = guild.voice_client
    if vc is None:
        await channel.connect(self_deaf=True, timeout=CONNECT_TIMEOUT, reconnect=True)
    elif vc.channel != channel:
        await vc.move_to(channel, timeout=CONNECT_TIMEOUT)


async def _recycle_gateway(bot: NoteBlock) -> None:
    """Close the gateway socket with code 4000 so discord.py reconnects and RESUMEs.

    This is what discord.py itself does when the heartbeat stops being answered
    (``KeepAliveHandler.run`` calls ``ws.close(4000)``); ``Client.connect`` then opens a new socket.
    """
    ws = getattr(bot, "ws", None)
    if ws is None:
        return
    log.warning("Voice failed twice in a row; recycling the gateway connection")
    try:
        await ws.close(code=4000)
    except Exception:
        log.warning("Recycling the gateway failed", exc_info=True)


async def ensure_voice(
    bot: NoteBlock, guild: discord.Guild, channel: discord.abc.Connectable
) -> str | None:
    """Make the bot be connected to ``channel``.

    Returns None on success, otherwise the message to show the user.
    """
    perms = channel.permissions_for(guild.me)
    if not (perms.connect and perms.speak):
        log.warning("Voice connect refused: missing Connect/Speak in channel %s", channel.id)
        return PERMISSION_MESSAGE

    last: BaseException | None = None
    for attempt in (1, 2):
        await drop_stale_voice(bot, guild)
        try:
            await _attempt(guild, channel)
        except (discord.ClientException, TimeoutError) as e:
            last = e
            log.warning("Voice connect failed (attempt %d/2): %s: %r", attempt, type(e).__name__, e)
            await drop_stale_voice(bot, guild)
            continue
        bot.voice_failures.clear()
        return None

    log.warning("Voice connect failed twice with permissions OK: %s: %r", type(last).__name__, last)
    now = time.monotonic()
    bot.voice_failures[:] = [t for t in bot.voice_failures if now - t < GATEWAY_RESET_WINDOW]
    bot.voice_failures.append(now)
    if len(bot.voice_failures) >= 2:
        bot.voice_failures.clear()
        await _recycle_gateway(bot)
    return NETWORK_MESSAGE


async def _leave_if_unused(bot: NoteBlock, guild: discord.Guild) -> None:
    """Disconnect the voice client a failed /play connected for nothing."""
    player = bot.players.get(guild.id)
    if player is not None:
        if player.busy or not player.queue.empty():
            return  # another request is using it
        await player.destroy()
        return
    vc = guild.voice_client
    if vc is not None:
        try:
            await vc.disconnect(force=True)
        except Exception:
            log.debug("Leaving the voice channel failed", exc_info=True)


async def join_while(
    bot: NoteBlock, guild: discord.Guild, channel: discord.abc.Connectable, work: Awaitable[T]
) -> tuple[T | None, str | None]:
    """Connect to ``channel`` while ``work`` (the track lookup) runs; both take seconds.

    Returns ``(result, None)``, or ``(None, message)`` if the connection failed (the work is then
    abandoned). If ``work`` raises, its exception propagates at once and a voice client that this
    call connected is dropped again once the connection attempt is over.
    """
    fresh = guild.voice_client is None
    voice = asyncio.ensure_future(ensure_voice(bot, guild, channel))
    job = asyncio.ensure_future(work)
    handed_over = False  # the connection attempt finishes (and is cleaned up) on its own
    try:
        await asyncio.wait({voice, job}, return_when=asyncio.FIRST_COMPLETED)
        if voice.done() and (error := voice.result()):
            return None, error
        if job.done() and job.exception() is not None:
            handed_over = True
            _drop_when_done(bot, guild, voice, fresh)
            return job.result(), None  # raises
        try:
            result = await job
        except Exception:
            handed_over = True
            _drop_when_done(bot, guild, voice, fresh)
            raise
        error = await voice
        return (None, error) if error else (result, None)
    finally:
        for task in (voice, job):
            if not task.done() and (task is job or not handed_over):
                task.cancel()
        await asyncio.gather(job, return_exceptions=True)


def _drop_when_done(
    bot: NoteBlock, guild: discord.Guild, voice: asyncio.Future, fresh: bool
) -> None:
    """After the voice attempt ends, leave the channel it joined if nobody asked for it."""
    if not fresh:
        return

    async def finish() -> None:
        await asyncio.gather(voice, return_exceptions=True)
        await _leave_if_unused(bot, guild)

    task = asyncio.ensure_future(finish())
    _leaving.add(task)
    task.add_done_callback(_leaving.discard)
