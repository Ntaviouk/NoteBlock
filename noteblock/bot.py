"""NoteBlock bot: slash commands and lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from . import sources
from .player import EMBED_COLOR, GuildPlayer, fmt_duration, track_link

log = logging.getLogger("noteblock")

LOGO = Path(__file__).resolve().parent.parent / "assets" / "logo.png"


class NoteBlock(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # includes voice_states
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            activity=discord.Activity(type=discord.ActivityType.listening, name="/play"),
        )
        self.players: dict[int, GuildPlayer] = {}
        self.http_session: aiohttp.ClientSession | None = None
        self.spotify = sources.SpotifyResolver(
            os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
        )

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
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
        for player in list(self.players.values()):
            await player.destroy()
        if self.http_session:
            await self.http_session.close()
        await super().close()


class Music(commands.Cog):
    def __init__(self, bot: NoteBlock) -> None:
        self.bot = bot

    def _player(self, interaction: discord.Interaction) -> GuildPlayer:
        player = self.bot.players.get(interaction.guild_id)
        if player is None:
            player = GuildPlayer(self.bot, interaction.guild, interaction.channel)
            self.bot.players[interaction.guild_id] = player
        return player

    @app_commands.command(name="play", description="Зіграти трек з YouTube, SoundCloud або Spotify")
    @app_commands.describe(query="Посилання на YouTube, SoundCloud або Spotify (або назва пісні)")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await interaction.response.send_message(
                "🔇 Спочатку зайди в голосовий канал.", ephemeral=True
            )
            return
        channel = member.voice.channel

        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.channel != channel and vc.is_playing():
            await interaction.response.send_message(
                f"🎶 Я вже граю в {vc.channel.mention}. Зайди туди.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True)

        try:
            tracks = await sources.resolve(query, self.bot.spotify, self.bot.http_session)
        except sources.SourceError as e:
            await interaction.followup.send(f"❌ {e}")
            return
        except Exception:
            log.exception("Failed to resolve %r", query)
            await interaction.followup.send("❌ Щось пішло не так під час пошуку треку.")
            return

        try:
            if vc is None:
                await channel.connect(self_deaf=True, timeout=20)
            elif vc.channel != channel:
                await vc.move_to(channel)
        except (discord.ClientException, asyncio.TimeoutError) as e:
            log.warning("Voice connect failed: %s", e)
            await interaction.followup.send(
                "❌ Не можу підключитися до голосового каналу. Перевір мої права (Connect/Speak)."
            )
            return

        player = self._player(interaction)
        was_idle = player.current is None and player.queue.empty()
        for t in tracks:
            t.requester = member.mention
            player.add(t)

        if len(tracks) > 1:
            msg = f"📜 Додав у чергу **{len(tracks)}** треків."
        elif was_idle:
            msg = f"▶️ Запускаю {track_link(tracks[0])}"
        else:
            msg = f"➕ Додав у чергу: {track_link(tracks[0])} (позиція {player.queue.qsize()})"
        await interaction.followup.send(msg, suppress_embeds=True)

    @app_commands.command(name="skip", description="Пропустити поточний трек")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or player.current is None:
            await interaction.response.send_message("Зараз нічого не грає.", ephemeral=True)
            return
        skipped = player.skip()
        title = track_link(skipped) if skipped else "трек"
        await interaction.response.send_message(f"⏭️ Пропущено: {title}", suppress_embeds=True)

    @app_commands.command(name="queue", description="Показати чергу треків")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None or (player.current is None and player.queue.empty()):
            await interaction.response.send_message("Черга порожня.", ephemeral=True)
            return
        embed = discord.Embed(title="📜 Черга", color=EMBED_COLOR)
        if player.current:
            embed.add_field(name="Зараз грає", value=track_link(player.current), inline=False)
        upcoming = player.upcoming
        if upcoming:
            lines = [
                f"`{i}.` {track_link(t)} · {fmt_duration(t.duration)}"
                for i, t in enumerate(upcoming[:10], start=1)
            ]
            if len(upcoming) > 10:
                lines.append(f"…і ще {len(upcoming) - 10}")
            embed.add_field(name="Далі", value="\n".join(lines)[:1024], inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="stop", description="Зупинити музику, очистити чергу і вийти")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)
        if player is None and interaction.guild.voice_client is None:
            await interaction.response.send_message("Я і так мовчу.", ephemeral=True)
            return
        if player:
            await player.destroy()
        elif interaction.guild.voice_client:
            await interaction.guild.voice_client.disconnect(force=True)
        await interaction.response.send_message("⏹️ Зупинено. Бувай!")


def main() -> None:
    load_dotenv()
    discord.utils.setup_logging(level=logging.INFO)
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set (see .env.example)")
    NoteBlock().run(token, log_handler=None)


if __name__ == "__main__":
    main()
