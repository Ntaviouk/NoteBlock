"""Per-server settings (``/settings``): panel style, button labels, quiet mode, sticky panel.

Kept in a small JSON file so they survive restarts. The file lives in ``NOTEBLOCK_DATA_DIR``
(default ``~/.local/share/noteblock``) and is written atomically. A missing, unreadable or damaged
file just means defaults; unknown values inside it fall back to the default of that one setting.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)

STYLES = ("compact", "minimal", "retro", "card")
LABELS = ("text", "symbols")
FILE_NAME = "settings.json"


@dataclass(frozen=True)
class GuildSettings:
    style: str = "compact"  # how the Now playing panel looks, see styles.py
    labels: str = "text"  # "text": "|| Pause", "symbols": "||"
    quiet: bool = False  # on: no separate "Queued"/"Loading" messages; /play answers privately
    sticky: bool = True  # keep the panel at the bottom of its channel

    @classmethod
    def from_dict(cls, data: object) -> GuildSettings:
        """Settings from loosely trusted data: every invalid value becomes its default."""
        default = cls()
        if not isinstance(data, dict):
            return default
        values = {}
        for f in fields(cls):
            value = data.get(f.name, getattr(default, f.name))
            if f.name == "style" and value not in STYLES:
                value = default.style
            elif f.name == "labels" and value not in LABELS:
                value = default.labels
            elif f.type in ("bool", bool) and not isinstance(value, bool):
                value = getattr(default, f.name)
            values[f.name] = value
        return cls(**values)


DEFAULTS = GuildSettings()


def data_dir() -> Path:
    env = os.getenv("NOTEBLOCK_DATA_DIR")
    return Path(env).expanduser() if env else Path.home() / ".local" / "share" / "noteblock"


class SettingsStore:
    """All servers' settings, loaded once and saved after every change."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else data_dir() / FILE_NAME
        self._guilds: dict[int, GuildSettings] = {}
        self.load()

    def load(self) -> None:
        self._guilds = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            guilds = raw["guilds"]
            if not isinstance(guilds, dict):
                raise TypeError("guilds is not an object")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("Ignoring the settings file %s: %s", self.path, e)
            return
        for key, data in guilds.items():
            try:
                self._guilds[int(key)] = GuildSettings.from_dict(data)
            except ValueError:
                continue

    def get(self, guild_id: int | None) -> GuildSettings:
        return self._guilds.get(guild_id, DEFAULTS) if guild_id is not None else DEFAULTS

    def update(self, guild_id: int, **changes: object) -> GuildSettings:
        """Change some settings of a server and save them; returns the new settings."""
        new = GuildSettings.from_dict({**asdict(self.get(guild_id)), **changes})
        self._guilds[guild_id] = new
        self.save()
        return new

    def save(self) -> None:
        payload = {
            "version": 1,
            "guilds": {str(gid): asdict(s) for gid, s in sorted(self._guilds.items())},
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written file
        except OSError as e:
            log.warning("Couldn't save the settings to %s: %s", self.path, e)


__all__ = ["DEFAULTS", "LABELS", "STYLES", "GuildSettings", "SettingsStore", "data_dir"]
