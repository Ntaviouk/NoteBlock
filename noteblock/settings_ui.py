"""The ``/settings`` menu: an ephemeral message with one dropdown per setting."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from .interactions import SafeErrors
from .settings import GuildSettings

if TYPE_CHECKING:
    from .bot import NoteBlock

log = logging.getLogger(__name__)

NEED_PERMISSION = "You need the Manage Server permission."

# key -> (name, [(value, label, description)])
CHOICES: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    "style": (
        "Panel style",
        [
            ("compact", "compact", "Small embed: title, artist, one progress line"),
            ("minimal", "minimal", "Two lines of plain text, no embed"),
            ("retro", "retro", "ASCII cassette faceplate"),
            ("card", "card", "Classic embed with Queue / Next / Requested by fields"),
        ],
    ),
    "labels": (
        "Button labels",
        [
            ("text", "text", "|<< Prev  || Pause  >>| Next  [] Stop"),
            ("symbols", "symbols", "|<<  ||  >>|  []"),
        ],
    ),
    "quiet": (
        "Quiet mode",
        [
            ("on", "on", "/play answers privately; only the panel is posted"),
            ("off", "off", "Separate Loading / Queued / Added messages in the channel"),
        ],
    ),
    "sticky": (
        "Sticky panel",
        [
            ("on", "on", "Move the panel to the bottom when it gets buried"),
            ("off", "off", "Leave the panel where it was posted"),
        ],
    ),
}
BOOLEAN = ("quiet", "sticky")


def shown(settings: GuildSettings, key: str) -> str:
    value = getattr(settings, key)
    return ("on" if value else "off") if key in BOOLEAN else str(value)


def settings_embed(settings: GuildSettings) -> discord.Embed:
    lines = [f"{CHOICES[key][0]}: **{shown(settings, key)}**" for key in CHOICES]
    return discord.Embed(
        title="NoteBlock settings", description="\n".join(lines), color=discord.Color.dark_grey()
    )


def allowed(interaction: discord.Interaction) -> bool:
    perms = interaction.permissions
    return perms.manage_guild or perms.administrator


class _Choice(discord.ui.Select):
    def __init__(self, key: str, current: str) -> None:
        name, choices = CHOICES[key]
        super().__init__(
            placeholder=f"{name}: {current}",
            options=[
                discord.SelectOption(
                    label=label, value=value, description=desc, default=value == current
                )
                for value, label, desc in choices
            ],
        )
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose(interaction, self.key, self.values[0])


class SettingsView(SafeErrors, discord.ui.View):
    """Dropdowns for the settings of one server; a change is saved and applied at once."""

    def __init__(self, bot: NoteBlock, guild_id: int, user_id: int) -> None:
        super().__init__(timeout=300)
        self.bot, self.guild_id, self.user_id = bot, guild_id, user_id
        current = bot.settings.get(guild_id)
        for key in CHOICES:
            self.add_item(_Choice(key, shown(current, key)))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id or not allowed(interaction):
            await interaction.response.send_message(NEED_PERMISSION, ephemeral=True)
            return False
        return True

    async def choose(self, interaction: discord.Interaction, key: str, value: str) -> None:
        new_value: object = (value == "on") if key in BOOLEAN else value
        settings = self.bot.settings.update(self.guild_id, **{key: new_value})
        name = CHOICES[key][0]
        self.stop()
        await interaction.response.edit_message(
            content=f"{name} set to {shown(settings, key)}.",
            embed=settings_embed(settings),
            view=SettingsView(self.bot, self.guild_id, self.user_id),
        )
        player = self.bot.players.get(self.guild_id)
        if player is not None:
            try:
                await player.apply_settings()
            except Exception:
                log.exception("Couldn't apply the new settings to the panel")
