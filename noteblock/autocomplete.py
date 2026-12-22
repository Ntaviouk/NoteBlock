"""Suggestions for the ``/play`` query while it is typed, and a head start on the likely choice.

Discord asks for the choices on every keystroke and wants an answer within 3 seconds. Typed text is
debounced (only the last keystroke of a burst searches YouTube Music) and answered with up to 8
songs, "Artist - Title (m:ss)"; choosing one sends ``ytm:<video id>``, which /play understands (see
``sources.expand_token``). A pasted link is offered back unchanged.

While the user is still choosing, the top suggestion (or the pasted link) is looked up in the
background, so that /play finds the stream already resolved: the work of the first second moves
to the time the user spends typing. That is bounded: one such lookup per user, a global limit, only
while no track is being opened, and only the newest wish of a user is carried out.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from discord import app_commands

from . import sources, ytmusic

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger(__name__)

MIN_CHARS = 3
DEBOUNCE = 0.3  # seconds of quiet before a typed text is searched
ANSWER_BUDGET = 2.6  # seconds; Discord gives up on the answer after 3
SEARCH_CONCURRENCY = 2  # suggestion searches at the same time, over all users
PREFETCH_CONCURRENCY = 1  # speculative lookups at the same time, over all users
QUIET_WAIT = 4.0  # seconds a speculative lookup waits for a track that is being opened
MAX_VALUE = 100  # Discord's limit for the name and the value of a choice


def choice(name: str, value: str) -> app_commands.Choice[str]:
    return app_commands.Choice(name=name[:MAX_VALUE] or value[:MAX_VALUE], value=value)


class Speculator:
    """Resolves what a user will most likely play, ahead of /play. One wish per user."""

    def __init__(self, bot: NoteBlock, concurrency: int = PREFETCH_CONCURRENCY) -> None:
        self.bot = bot
        self._gate = asyncio.Semaphore(concurrency)
        self._latest: dict[int, str] = {}  # user id -> the query wanted now
        self._running: dict[int, asyncio.Task] = {}

    def want(self, user_id: int, query: str) -> None:
        """Start (or queue as the user's next one) the lookup of ``query``; replaces an earlier
        wish of this user that has not started yet."""
        self._latest[user_id] = query
        if user_id not in self._running:
            task = asyncio.create_task(self._run(user_id), name=f"speculate-{user_id}")
            self._running[user_id] = task
            task.add_done_callback(lambda t, u=user_id: self._finished(u, t))

    def _finished(self, user_id: int, task: asyncio.Task) -> None:
        if self._running.get(user_id) is task:
            del self._running[user_id]
        if not task.cancelled() and task.exception() is not None:
            log.debug("Speculative lookup failed: %r", task.exception())

    async def _quiet(self) -> bool:
        """Wait until no track is being opened (it comes first); False if that takes too long."""
        waited = 0.0
        while any(p.opening for p in list(self.bot.players.values())):
            if waited >= QUIET_WAIT:
                return False
            await asyncio.sleep(0.2)
            waited += 0.2
        return True

    async def _run(self, user_id: int) -> None:
        while (query := self._latest.pop(user_id, None)) is not None:
            async with self._gate:
                if self._latest.get(user_id) not in (None, query):
                    continue  # the user typed on: the newer wish is worth more
                if sources.youtube_blocked() or not await self._quiet():
                    continue
                began = asyncio.get_running_loop().time()
                try:
                    done = await sources.prefetch(query, self.bot.spotify, self.bot.http_session)
                except Exception as e:  # best effort: /play does the work itself then
                    log.debug("Speculative lookup of %r failed: %r", query, e)
                    continue
                if done:
                    took = asyncio.get_running_loop().time() - began
                    log.debug("Looked up %r ahead of /play in %.1fs", query, took)

    def stop(self) -> None:
        for task in list(self._running.values()):
            task.cancel()
        self._latest.clear()


class PlayAutocomplete:
    """The answer to Discord's autocomplete request of ``/play query``."""

    def __init__(self, bot: NoteBlock) -> None:
        self.bot = bot
        self.speculator = Speculator(bot)
        self._searches = asyncio.Semaphore(SEARCH_CONCURRENCY)
        self._typing: dict[int, int] = {}  # user id -> number of the latest request

    async def choices(self, user_id: int, current: str) -> list[app_commands.Choice[str]]:
        text = current.strip()
        if len(text) < MIN_CHARS:
            return []
        if re.match(r"<?https?://", text, re.IGNORECASE):
            link = text.strip("<>")
            self.speculator.want(user_id, link)
            return [choice(link, link)] if len(link) <= MAX_VALUE else []
        if len(self._typing) > 1000:
            self._typing.clear()
        number = self._typing[user_id] = self._typing.get(user_id, 0) + 1
        found: list[ytmusic.Suggestion] | None = ytmusic.cached_suggestions(text)
        if found is None:
            try:
                async with asyncio.timeout(ANSWER_BUDGET):
                    await asyncio.sleep(DEBOUNCE)
                    if self._typing.get(user_id) != number:
                        return []  # the user typed on; Discord ignores this answer anyway
                    async with self._searches:
                        found = await ytmusic.suggest(text)
            except TimeoutError:
                found = None
        if self._typing.get(user_id) != number:
            return []
        choices = [choice(s.label, s.token) for s in found or []]
        if found:
            self.speculator.want(user_id, found[0].token)
        if len(text) <= MAX_VALUE:
            # searching the text itself stays possible, and is the only choice if there are no songs
            choices.append(choice(f"Search: {text}" if choices else text, text))
        return choices[:25]

    def stop(self) -> None:
        self.speculator.stop()
