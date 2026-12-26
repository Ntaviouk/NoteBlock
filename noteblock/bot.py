"""NoteBlock bot: slash commands and lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import ssl
import sys
from pathlib import Path

import aiohttp
import certifi
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from . import audiostore, cache, sources
from .autocomplete import PlayAutocomplete
from .filters import (
    BASS_RANGE,
    NIGHTCORE_RANGE,
    NO_FILTERS,
    PAN_RANGE,
    TEMPO_RANGE,
    TREBLE_RANGE,
    VAPORWAVE_RANGE,
)
from .interactions import SafeTree
from .panel import LegacyControls, PlayerControls
from .panel_store import PanelStore, cleanup_stored
from .player import (
    EMBED_COLOR,
    GuildPlayer,
    WarmFFmpeg,
    channel_bitrate,
    fmt_duration,
    loading_text,
    track_link,
)
from .radio import LIST_SIZE, RadioBrowser, RadioError
from .radio_ui import RadioControls
from .settings import SettingsStore
from .settings_ui import SettingsView, settings_embed
from .voice import ensure_voice, join_while

log = logging.getLogger("noteblock")

RECONNECT_MAX_DELAY = 15.0  # seconds; discord.py alone waits up to ~2 minutes

LOGO = Path(__file__).resolve().parent.parent / "assets" / "logo.png"


class NoteBlock(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # includes voice_states
        super().__init__(
            command_prefix=commands.when_mentioned,
            tree_cls=SafeTree,
            intents=intents,
            activity=discord.Activity(type=discord.ActivityType.listening, name="/play"),
        )
        self.players: dict[int, GuildPlayer] = {}
        self.settings = SettingsStore()  # per-server settings (/settings)
        self.panel_store = PanelStore()  # posted panel messages, cleaned up after a restart
        self._panels_cleaned = False
        self._prewarm: asyncio.Task | None = None
        self.voice_failures: list[float] = []  # monotonic times of failed voice connects
        self.http_session: aiohttp.ClientSession | None = None
        self.autocomplete = PlayAutocomplete(self)  # /play suggestions, see autocomplete.py
        self.radio_browser = RadioBrowser(None)  # gets the shared session in setup_hook
        self.spotify = sources.SpotifyResolver(
            os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
        )

    async def setup_hook(self) -> None:
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            connector=aiohttp.TCPConnector(ssl=ssl_ctx),
        )
        self.radio_browser.session = self.http_session
        self.add_view(PlayerControls())  # the panel buttons keep working across restarts
        self.add_view(RadioControls())
        self.add_view(LegacyControls())  # the old Stop button of earlier messages
        await self.add_cog(Music(self))

        dev_guild = os.getenv("DEV_GUILD_ID")
        if dev_guild:
            guild = discord.Object(int(dev_guild))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
        else:
            synced = await self.tree.sync()
        log.info("Synced %d slash commands", len(synced))

        await self._ensure_avatar()

    async def _ensure_avatar(self) -> None:
        """Use the NoteBlock logo as the bot avatar if none is set yet."""
        if self.user and self.user.avatar is None and LOGO.exists():
            try:
                await self.user.edit(avatar=LOGO.read_bytes())
                log.info("Avatar set from %s", LOGO.name)
            except discord.HTTPException as e:
                log.warning("Could not set avatar: %s", e)

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) on %d servers", self.user, self.user.id, len(self.guilds))
        if self._prewarm is None:  # the first /play and /radio shouldn't pay for cold caches
            self._prewarm = asyncio.create_task(self._warm_up(), name="prewarm")
        if not self._panels_cleaned:  # panels of the previous process: their buttons are dead
            self._panels_cleaned = True
            try:
                count = await cleanup_stored(self)
                log.info("Cleaned up %d panel messages of the previous run", count)
            except Exception:
                log.exception("Cleaning up the old panels failed")

    async def _warm_up(self) -> None:
        async def radio() -> None:
            try:
                await self.radio_browser.popular()  # the mirror list, TLS and the station pool
            except Exception as e:  # RadioError, network trouble: /radio then tries again itself
                log.debug("Warm-up of the radio directory failed: %s", e)

        await asyncio.gather(sources.prewarm(self.spotify), radio())

    async def on_message(self, message: discord.Message) -> None:
        # Only counts messages for the sticky panel; no message content is needed for that.
        if message.guild is not None and (player := self.players.get(message.guild.id)):
            player.note_message(message)
        await super().on_message(message)

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        player = self.players.get(member.guild.id)
        if player is None:
            return
        # Bot was kicked / disconnected manually.
        if member.id == self.user.id and after.channel is None:
            await player.destroy()
            return
        # Everybody left: no point playing to an empty room.
        vc = member.guild.voice_client
        if vc and vc.channel and all(m.bot for m in vc.channel.members):
            await player.destroy()

    async def close(self) -> None:
        self.autocomplete.stop()
        for player in list(self.players.values()):
            await player.destroy()
        try:  # the finished panels of this run: same rule as at startup
            await asyncio.wait_for(cleanup_stored(self), timeout=8)
        except Exception as e:
            log.info("Couldn't clean up the panels on shutdown: %r", e)
        if self.http_session:
            await self.http_session.close()
        await super().close()


class Music(commands.Cog):
    def __init__(self, bot: NoteBlock) -> None:
        self.bot = bot

    def _quiet(self, interaction: discord.Interaction) -> bool:
        """Whether this server wants private answers instead of public chatter."""
        return self.bot.settings.get(interaction.guild_id).quiet

    def _player(self, interaction: discord.Interaction) -> GuildPlayer:
        player = self.bot.players.get(interaction.guild_id)
        if player is None:
            player = GuildPlayer(self.bot, interaction.guild, interaction.channel)
            self.bot.players[interaction.guild_id] = player
        return player

    @app_commands.command(
        name="play", description="Play a track from YouTube, SoundCloud or Spotify"
    )
    @app_commands.describe(query="YouTube, SoundCloud or Spotify link (or a song name)")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        query = sources.expand_token(query.strip())  # a suggestion of the autocomplete
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
            return
        channel = member.voice.channel

        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.channel != channel and vc.is_playing():
            await interaction.response.send_message(
                f"I'm already playing in {vc.channel.mention}. Join that channel.",
                ephemeral=True,
            )
            return

        if (
            sources.youtube_blocked()
            and sources.is_youtube_link(query)
            and not sources.is_stored_link(query)
        ):
            await interaction.response.send_message(
                f"{sources.YOUTUBE_BLOCKED_MESSAGE}", ephemeral=True
            )
            return

        quiet = self._quiet(interaction)
        await interaction.response.defer(thinking=True, ephemeral=quiet)

        warm = self._warm_ffmpeg(interaction, channel, query)  # starts while everything else runs
        try:
            # Connecting to voice and looking the track up are both slow: do them together.
            tracks, error = await join_while(
                self.bot,
                interaction.guild,
                channel,
                self._lookup(query),
            )
            if tracks is not None and warm is not None:
                tracks[0].warm, warm = warm, None  # whoever starts that track takes it over
        except sources.SourceError as e:
            await interaction.followup.send(f"{e}", suppress_embeds=True)
            return
        except Exception:
            log.exception("Failed to resolve %r", query)
            await interaction.followup.send("Something went wrong while looking up the track.")
            return
        finally:
            if warm is not None:
                warm.discard()  # the lookup or the connection failed: nobody needs it
        if error:
            await interaction.followup.send(error)
            return

        player = self._player(interaction)
        await player.exit_radio()  # /play brings the queue back
        was_idle = player.current is None and player.queue.empty()
        for t in tracks:
            t.requester = member.mention
            t.requester_name = member.display_name

        if tracks.artist:
            artist = discord.utils.escape_markdown(tracks.artist)
            which = "latest" if tracks.latest else "top"
            msg = f"Added {which} **{len(tracks)}** tracks by **{artist}** to the queue."
        elif tracks.playlist:
            title = discord.utils.escape_markdown(discord.utils.escape_mentions(tracks.playlist))
            noun = "track" if len(tracks) == 1 else "tracks"
            msg = f"Added **{len(tracks)}** {noun} from **{title}** to the queue."
        elif len(tracks) > 1:
            msg = f"Added **{len(tracks)}** tracks to the queue."
        elif was_idle and quiet:
            # The player shows "loading" inside the panel it posts for the track.
            msg = f"Starting {track_link(tracks[0])}"
        elif was_idle:
            # The player edits this reply into the "Now playing" message once the track starts.
            # Send it before queueing so the player can't pick the track up without it.
            msg = None
            try:
                tracks[0].status_message = await interaction.followup.send(
                    loading_text(tracks[0]), wait=True
                )
            except discord.HTTPException as e:
                log.warning("Couldn't send the loading message: %s", e)
                msg = f"Starting {track_link(tracks[0])}"
        else:
            msg = f"Queued: {track_link(tracks[0])} (position {player.queue.qsize() + 1})"

        for t in tracks:
            player.add(t)
        if len(tracks) > 1:
            player.offer_shuffle()
        if msg:
            await interaction.followup.send(msg, suppress_embeds=True)
        if tracks.note:
            await interaction.followup.send(tracks.note, ephemeral=quiet)

    @play.autocomplete("query")
    async def play_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self.bot.autocomplete.choices(interaction.user.id, current)

    def _warm_ffmpeg(
        self, interaction: discord.Interaction, channel: discord.VoiceChannel, query: str
    ) -> WarmFFmpeg | None:
        """FFmpeg for the track that is about to start playing: started now, it is ready when
        the lookup and the voice connection are (it takes 0.5-0.9 s to start on a phone)."""
        player = self.bot.players.get(interaction.guild_id)
        if player is not None and (player.busy or not player.queue.empty()):
            return None  # the track waits for its turn
        if not sources.plays_from_youtube(query):
            return None
        filters = player.filters if player is not None else NO_FILTERS
        if not filters.active:
            return None  # WebM/Opus is read in this process (see player.WebmAudio)
        try:
            return WarmFFmpeg(copy=True, bitrate=channel_bitrate(channel), filters=filters)
        except Exception as e:  # an optimisation, never a reason to fail /play
            log.debug("Couldn't start FFmpeg ahead: %s", e)
            return None

    async def _lookup(self, query: str) -> sources.TrackList:
        """Resolve ``query``; the first track's stream lookup is started right away (in the
        background) so that it is done, or well on its way, when the voice connection is up."""
        tracks = await sources.resolve(query, self.bot.spotify, self.bot.http_session)
        head = tracks[0]
        if head.needs_lookup:  # (a stored track plays from its file)
            task = asyncio.ensure_future(head.resolve())
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieved
        return tracks

    @app_commands.command(name="skip", description="Skip the current track")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or not player.busy:
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            return
        quiet = self._quiet(interaction)
        if player.radio_on:
            await interaction.response.defer(ephemeral=quiet)  # another station may take a moment
            try:
                station = await player.radio.next()
            except RadioError as e:
                await interaction.followup.send(f"{e}", ephemeral=True)
                return
            if station is None:
                await interaction.followup.send("No working station found.", ephemeral=True)
                return
            name = discord.utils.escape_markdown(station.name)
            await interaction.followup.send(f"Next station: {name}", suppress_embeds=True)
            return
        skipped = player.skip()
        title = track_link(skipped) if skipped else "track"
        await interaction.response.send_message(
            f"Skipped: {title}", suppress_embeds=True, ephemeral=quiet
        )

    @app_commands.command(name="pause", description="Pause the current track")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or not player.busy:
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            return
        if not await player.pause():
            await interaction.response.send_message("Already paused.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Paused. Use /resume to continue.", ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="resume", description="Resume the paused track")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or not player.busy:
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            return
        if not await player.resume():
            await interaction.response.send_message("Not paused.", ephemeral=True)
            return
        await interaction.response.send_message("Resumed.", ephemeral=self._quiet(interaction))

    @app_commands.command(
        name="previous", description="Restart the current track, or go back to the previous one"
    )
    @app_commands.guild_only()
    async def previous(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or not player.busy:
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=self._quiet(interaction))  # may need a moment
        if player.radio_on:
            if player.radio.cursor <= 0:
                await interaction.followup.send("No earlier station.", ephemeral=True)
            elif (station := await player.radio.previous()) is None:
                await interaction.followup.send("Couldn't play that station.", ephemeral=True)
            else:
                name = discord.utils.escape_markdown(station.name)
                await interaction.followup.send(f"Back to: {name}", suppress_embeds=True)
            return
        result = await player.previous()
        if result.status == "none":
            await interaction.followup.send("Nothing is playing right now.", ephemeral=True)
        elif result.status == "failed":
            await interaction.followup.send("Couldn't restart the track.", ephemeral=True)
        elif result.status == "no_previous":
            await interaction.followup.send(
                "No previous track; restarted the current one.", ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"Back to: {track_link(result.track)}", suppress_embeds=True
            )

    @app_commands.command(name="queue", description="Show the track queue")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or (not player.busy and player.queue.empty()):
            await interaction.response.send_message("The queue is empty.", ephemeral=True)
            return
        embed = discord.Embed(title="Queue", color=EMBED_COLOR)
        if player.radio_on and player.radio.current:
            name = discord.utils.escape_markdown(player.radio.current.name)
            embed.add_field(name="Radio", value=f"{name} (the queue is on hold)", inline=False)
        elif player.current:
            embed.add_field(name="Now playing", value=track_link(player.current), inline=False)
        upcoming = player.upcoming
        if upcoming:
            lines = [
                f"`{i}.` {track_link(t)} · {fmt_duration(t.duration)}"
                for i, t in enumerate(upcoming[:10], start=1)
            ]
            if len(upcoming) > 10:
                lines.append(f"…and {len(upcoming) - 10} more")
            embed.add_field(name="Up next", value="\n".join(lines)[:1024], inline=False)
        embed.set_footer(text=f"Shuffle: {'on' if player.shuffle else 'off'}")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="clear", description="Clear the queue")
    @app_commands.guild_only()
    async def clear(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        removed = player.clear() if player else 0
        if not removed:
            await interaction.response.send_message("The queue is already empty.", ephemeral=True)
            return
        noun = "track" if removed == 1 else "tracks"
        await interaction.response.send_message(
            f"Cleared {removed} {noun} from the queue.", ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="stop", description="Stop the music, clear the queue and leave")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None and interaction.guild.voice_client is None:
            await interaction.response.send_message("I'm not playing anything.", ephemeral=True)
            return
        if player:
            await player.destroy()
        elif interaction.guild.voice_client:
            await interaction.guild.voice_client.disconnect(force=True)
        await interaction.response.send_message("Stopped. Bye!", ephemeral=self._quiet(interaction))

    # ------------------------------------------------------------------ /radio

    @app_commands.command(name="radio", description="Play an internet radio station")
    @app_commands.describe(
        query="Station name to search for (empty = a random popular station)",
        country="Country code (UA) or name",
        genre="Genre or tag, e.g. jazz",
    )
    @app_commands.guild_only()
    async def radio(
        self,
        interaction: discord.Interaction,
        query: str | None = None,
        country: str | None = None,
        genre: str | None = None,
    ) -> None:
        try:
            await self._radio(interaction, query, country, genre)
        except (aiohttp.ClientError, OSError, TimeoutError) as e:  # network trouble (DNS, ...)
            log.warning("/radio failed on a network error: %s", e)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send("Network problem. Try again in a moment.")
                else:
                    await interaction.response.send_message(
                        "Network problem. Try again in a moment.", ephemeral=True
                    )
            except (aiohttp.ClientError, OSError, TimeoutError, discord.HTTPException):
                pass

    async def _radio(
        self,
        interaction: discord.Interaction,
        query: str | None,
        country: str | None,
        genre: str | None,
    ) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
            return
        channel = member.voice.channel
        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.channel != channel and vc.is_playing():
            await interaction.response.send_message(
                f"I'm already playing in {vc.channel.mention}. Join that channel.",
                ephemeral=True,
            )
            return

        quiet = self._quiet(interaction)
        await interaction.response.defer(thinking=True, ephemeral=quiet)
        browser = self.bot.radio_browser
        criteria = {"name": query or "", "tag": genre or "", "country": country or ""}
        criteria = {k: v.strip() for k, v in criteria.items() if v and v.strip()}
        try:
            if criteria:
                stations = await self.bot.radio_browser.search(**criteria, limit=LIST_SIZE)
            else:
                stations = await self.bot.radio_browser.random_list()
        except RadioError as e:
            await interaction.followup.send(f"{e}")
            return
        if not stations:
            await interaction.followup.send("No stations found.")
            return

        if error := await ensure_voice(self.bot, interaction.guild, channel):
            await interaction.followup.send(error)
            return

        player = self._player(interaction)
        reply = None
        if not quiet:  # the message becomes the radio panel
            try:
                tuning = (
                    "Tuning in (offline station cache)..." if browser.offline else "Tuning in..."
                )
                reply = await interaction.followup.send(tuning, wait=True)
            except discord.HTTPException as e:
                log.warning("Couldn't send the tuning message: %s", e)
        station = await player.get_radio().start(stations, criteria, stations[0], reply)
        if station is not None and quiet:
            name = discord.utils.escape_markdown(station.name)
            await interaction.followup.send(f"Tuned in: {name}", suppress_embeds=True)
        if station is None:
            msg = "No working station found. Try again."
            if reply is None:
                await interaction.followup.send(msg)
            else:
                try:
                    await reply.edit(content=msg)
                except discord.HTTPException:
                    await interaction.followup.send(msg)
            if not player.busy and player.queue.empty():
                await player.destroy()  # nothing to keep the voice connection for

    # ------------------------------------------------------------------ /settings

    @app_commands.command(
        name="settings", description="Change how NoteBlock looks and behaves on this server"
    )
    @app_commands.guild_only()
    async def settings_menu(self, interaction: discord.Interaction) -> None:
        settings = self.bot.settings.get(interaction.guild_id)
        await interaction.response.send_message(
            embed=settings_embed(settings),
            view=SettingsView(self.bot, interaction.guild_id, interaction.user.id),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ /filter

    filter_group = app_commands.Group(
        name="filter", description="Audio filters, applied live", guild_only=True
    )

    async def _filter_player(self, interaction: discord.Interaction) -> GuildPlayer | None:
        """The player whose filters this member may change, else None (already answered)."""
        player = self.bot.players.get(interaction.guild_id)
        vc = interaction.guild.voice_client
        if player is None or not isinstance(vc, discord.VoiceClient):
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            return None
        voice = getattr(interaction.user, "voice", None)
        if voice is None or voice.channel != vc.channel:
            await interaction.response.send_message(
                "Join my voice channel to change the filters.", ephemeral=True
            )
            return None
        return player

    async def _filter_set(self, interaction: discord.Interaction, message: str, **changes) -> None:
        player = await self._filter_player(interaction)
        if player is None:
            return
        await player.set_filters(player.filters.with_(**changes))
        await interaction.response.send_message(message, ephemeral=self._quiet(interaction))

    @filter_group.command(name="bassboost", description="Boost the bass (0 turns it off)")
    @app_commands.describe(level="Boost in dB, 0 = off")
    async def filter_bass(
        self, interaction: discord.Interaction, level: app_commands.Range[int, *BASS_RANGE]
    ) -> None:
        msg = f"Bassboost set to {level} dB." if level else "Bassboost off."
        await self._filter_set(interaction, msg, bass=level)

    @filter_group.command(name="treble", description="Boost the treble (0 turns it off)")
    @app_commands.describe(level="Boost in dB, 0 = off")
    async def filter_treble(
        self, interaction: discord.Interaction, level: app_commands.Range[int, *TREBLE_RANGE]
    ) -> None:
        msg = f"Treble set to {level} dB." if level else "Treble off."
        await self._filter_set(interaction, msg, treble=level)

    @filter_group.command(name="nightcore", description="Faster and higher pitched")
    @app_commands.describe(speed="Speed factor, 1.0 or empty = off")
    async def filter_nightcore(
        self,
        interaction: discord.Interaction,
        speed: app_commands.Range[float, *NIGHTCORE_RANGE] = 1.0,
    ) -> None:
        msg = f"Nightcore set to x{speed:g}." if speed > 1.0 else "Nightcore off."
        await self._filter_set(interaction, msg, rate=speed)

    @filter_group.command(name="vaporwave", description="Slower and lower pitched")
    @app_commands.describe(speed="Speed factor, 1.0 or empty = off")
    async def filter_vaporwave(
        self,
        interaction: discord.Interaction,
        speed: app_commands.Range[float, *VAPORWAVE_RANGE] = 1.0,
    ) -> None:
        msg = f"Vaporwave set to x{speed:g}." if speed < 1.0 else "Vaporwave off."
        await self._filter_set(interaction, msg, rate=speed)

    @filter_group.command(name="speed", description="Change the tempo, keeping the pitch")
    @app_commands.describe(value="Tempo factor, 1.0 = normal")
    async def filter_speed(
        self, interaction: discord.Interaction, value: app_commands.Range[float, *TEMPO_RANGE]
    ) -> None:
        msg = f"Speed set to x{value:g}." if value != 1.0 else "Speed back to normal."
        await self._filter_set(interaction, msg, tempo=value)

    @filter_group.command(name="8d", description="Pan the sound around your head")
    @app_commands.describe(hz="Rotations per second, 0 = off")
    async def filter_8d(
        self,
        interaction: discord.Interaction,
        hz: app_commands.Range[float, *PAN_RANGE] = 0.2,
    ) -> None:
        msg = f"8D set to {hz:g} Hz." if hz else "8D off."
        await self._filter_set(interaction, msg, pan_hz=hz)

    @filter_group.command(name="reset", description="Turn all filters off")
    async def filter_reset(self, interaction: discord.Interaction) -> None:
        player = await self._filter_player(interaction)
        if player is None:
            return
        await player.set_filters(NO_FILTERS)
        await interaction.response.send_message(
            "All filters off.", ephemeral=self._quiet(interaction)
        )

    @filter_group.command(name="show", description="Show the active filters")
    async def filter_show(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        lines = player.filters.describe() if player else []
        text = "Active filters:\n" + "\n".join(f"- {line}" for line in lines)
        await interaction.response.send_message(
            text if lines else "No filters are active.", ephemeral=True
        )


def cap_reconnect_backoff(limit: float = RECONNECT_MAX_DELAY) -> None:
    """Cap the wait between reconnect attempts of the gateway and the voice connection.

    discord.py draws each wait from ``uniform(0, 2**n)`` seconds with n up to 10, so after a few
    failed attempts of a network outage the bot can sit idle for a minute or more although the
    network is back. There is no setting for this, so the ``ExponentialBackoff`` name that
    ``discord.client`` (gateway) and ``discord.voice_state`` (voice) use is replaced with a
    subclass that limits the delay. Nothing else of the library is touched.
    """
    from discord import client, voice_state
    from discord.backoff import ExponentialBackoff

    class CappedBackoff(ExponentialBackoff):
        def delay(self):
            wait = super().delay()
            return wait if wait <= limit else random.uniform(limit / 2, limit)

    client.ExponentialBackoff = CappedBackoff
    voice_state.ExponentialBackoff = CappedBackoff


def clean_up_on_sigterm() -> None:
    """A service manager stops the bot with SIGTERM, which skips ``atexit``: remove the cookie
    files first, then die of the signal as before."""

    def handle(signum, frame) -> None:
        sources.remove_temp_files()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, handle)


def main() -> None:
    load_dotenv()
    discord.utils.setup_logging(level=logging.INFO)
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set (see .env.example)")
    cache.wipe_all()  # temp audio files an earlier run left behind (the stored audio stays)
    audiostore.STORE.sweep()
    sources.load_cookies()  # logs whether YouTube cookies were found
    clean_up_on_sigterm()
    sources.check_pot_provider()  # logs whether the PO token provider answers
    cap_reconnect_backoff()
    # Threads that run Python code (lookups, downloads) hold the GIL for 5 ms at a time by
    # default; the 20 ms audio clock and the panel timer wake up sooner after a shorter slice.
    sys.setswitchinterval(0.001)
    NoteBlock().run(token, log_handler=None)


if __name__ == "__main__":
    main()
