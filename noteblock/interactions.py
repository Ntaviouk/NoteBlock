"""Handling of interactions that Discord no longer accepts an answer for.

After a network outage the gateway replays the interactions queued meanwhile; by then their 3
second window is over and every answer fails with ``404 Unknown interaction`` (10062). Such a
failure is expected, not a bug: it is logged as one short line and the handler stops before any
side effect (the first answer of every handler is its ``defer``, so nothing has run yet).
"""

from __future__ import annotations

import logging

import discord

log = logging.getLogger("noteblock")

UNKNOWN_INTERACTION = 10062  # the 3 second window passed (or the id is unknown)
ALREADY_ACKNOWLEDGED = 40060  # a duplicate delivery of an interaction that was answered already


def is_expired(error: BaseException | None) -> bool:
    """Whether ``error`` only says that the interaction can not be answered (any more)."""
    return isinstance(error, discord.HTTPException) and error.code in (
        UNKNOWN_INTERACTION,
        ALREADY_ACKNOWLEDGED,
    )


def describe(interaction: discord.Interaction) -> str:
    """``/play`` for a command, ``nb:radio:pick`` for a component, else the interaction type."""
    data = interaction.data or {}
    if interaction.type is discord.InteractionType.application_command:
        command = interaction.command
        return "/" + (command.qualified_name if command else str(data.get("name", "?")))
    return str(data.get("custom_id") or interaction.type.name)


def log_expired(interaction: discord.Interaction, error: BaseException) -> None:
    """One concise line instead of a traceback."""
    log.warning(
        "Ignored expired interaction for %s (network delay?): %s",
        describe(interaction),
        getattr(error, "text", None) or error,
    )


class SafeErrors:
    """Mixin for views and modals: expired interactions get one line, other errors a traceback."""

    async def on_error(self, interaction: discord.Interaction, error: Exception, *args) -> None:
        if is_expired(error):
            log_expired(interaction, error)
            return
        await super().on_error(interaction, error, *args)  # type: ignore[misc]


class SafeTree(discord.app_commands.CommandTree):
    """Command tree whose error handler treats expired interactions as a warning."""

    async def on_error(
        self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError
    ) -> None:
        cause = getattr(error, "original", error)  # CommandInvokeError wraps what was raised
        if is_expired(cause):
            log_expired(interaction, cause)
            return
        await super().on_error(interaction, error)
