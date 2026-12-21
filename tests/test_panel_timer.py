"""Tests for the live end timestamp, edit skipping, 429 backoff and artist/name handling."""

import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from noteblock import panel as panel_mod
from noteblock.filters import FilterSet
from noteblock.panel import Panel
from noteblock.sources import Track
from noteblock.styles import PanelState, render

NOW = 1_000_000.0


class FakeMessage:
    def __init__(self, error: Exception | None = None) -> None:
        self.edits = 0
        self.error = error

    async def edit(self, **kwargs) -> None:
        if self.error:
            raise self.error
        self.edits += 1


class FakePlayer:
    def __init__(self, track: Track, speed: float = 1.0) -> None:
        self.current = track
        self.position = 30.0
        self.paused = False
        self.upcoming: list[Track] = []
        self.filters = SimpleNamespace(speed=speed)
        self.filter_label = None
        self.settings = SimpleNamespace(style="compact", labels="text")
        self.guild = SimpleNamespace(id=1)
        self.forgot = False

    def is_paused(self) -> bool:
        return self.paused

    def forget_panel(self, panel) -> None:
        self.forgot = True


def make(track: Track | None = None, speed: float = 1.0):
    track = track or Track(title="Song", query="q", duration=230)
    player = FakePlayer(track, speed)
    panel = Panel(player, track, "A")
    return player, panel


def ends(panel: Panel) -> int | None:
    with mock.patch.object(panel_mod.time, "time", return_value=NOW):
        return panel.state().ends_at


class EndsTests(unittest.TestCase):
    def test_end_time(self) -> None:
        _, panel = make()
        self.assertEqual(ends(panel), int(NOW) + 200)

    def test_speed_filter(self) -> None:
        _, panel = make(speed=2.0)
        self.assertEqual(ends(panel), int(NOW) + 100)
        spec = FilterSet(tempo=1.25)
        self.assertEqual(spec.speed, 1.25)

    def test_paused_has_none(self) -> None:
        player, panel = make()
        player.paused = True
        self.assertIsNone(ends(panel))

    def test_unknown_duration_none(self) -> None:
        _, panel = make(Track(title="Live", query="q"))
        self.assertIsNone(ends(panel))

    def test_final_none(self) -> None:
        _, panel = make()
        self.assertIsNone(panel.state("FINISHED", final=True).ends_at)

    def test_jitter_is_ignored_but_seek_is_not(self) -> None:
        _, panel = make()
        first = ends(panel)
        with mock.patch.object(panel_mod.time, "time", return_value=NOW + 1.4):
            self.assertEqual(panel.state().ends_at, first)
        with mock.patch.object(panel_mod.time, "time", return_value=NOW + 30):
            self.assertEqual(panel.state().ends_at, int(NOW) + 230)

    def test_rendered_in_every_style(self) -> None:
        _, panel = make()
        state = panel.state()
        state.ends_at = 123
        for style in ("compact", "minimal", "retro", "card"):
            r = render(style, state)
            text = (r.content or "") + (r.embed.to_dict().get("description", "") if r.embed else "")
            self.assertIn("ends <t:123:R>", text, style)
        state.ends_at = None
        for style in ("compact", "minimal", "retro", "card"):
            r = render(style, state)
            self.assertNotIn("<t:", (r.content or "") + str(r.embed.to_dict() if r.embed else ""))

    def test_radio_stamp(self) -> None:
        state = PanelState(title="FM", kind="radio", started_at=50)
        for style in ("compact", "minimal", "retro", "card"):
            r = render(style, state)
            text = (r.content or "") + str(r.embed.to_dict() if r.embed else "")
            self.assertIn("on air since <t:50:R>", text, style)


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_unchanged_output_is_not_edited(self) -> None:
        player, panel = make()
        panel.message = FakeMessage()
        panel._key = panel._key_of(panel.state())
        await panel.refresh()
        await panel.refresh()
        self.assertEqual(panel.message.edits, 0)
        player.position = 40.0
        await panel.refresh()
        await panel.refresh()
        self.assertEqual(panel.message.edits, 1)

    async def test_429_backs_off(self) -> None:
        player, panel = make()
        response = SimpleNamespace(status=429, reason="Too Many Requests")
        error = discord.HTTPException(response, "slow down")
        error.retry_after = 30.0
        panel.message = FakeMessage(error)
        player.position = 40.0
        await panel.refresh()
        self.assertTrue(panel.active)
        self.assertFalse(player.forgot)
        panel.message.error = None
        player.position = 50.0
        await panel.refresh()  # inside the back-off: skipped
        self.assertEqual(panel.message.edits, 0)
        panel._quiet_until = 0.0
        await panel.refresh()
        self.assertEqual(panel.message.edits, 1)

    async def test_other_errors_stop_updates(self) -> None:
        player, panel = make()
        response = SimpleNamespace(status=404, reason="Not Found")
        panel.message = FakeMessage(discord.HTTPException(response, "gone"))
        player.position = 40.0
        await panel.refresh()
        self.assertFalse(panel.active)
        self.assertTrue(player.forgot)


class ArtistTests(unittest.TestCase):
    YT = {
        "title": "Rick Astley - Never Gonna Give You Up (Official Video)",
        "channel": "Rick Astley",
        "uploader": "Rick Astley",
        "url": "https://stream",
        "webpage_url": "https://www.youtube.com/watch?v=x",
        "duration": 213,
    }

    def labels(self, track: Track) -> tuple[str, str]:
        return Panel(FakePlayer(track), track, "A").state().title, Panel(
            FakePlayer(track), track, "A"
        ).state().subtitle

    def test_spotify_track_keeps_metadata(self) -> None:
        from noteblock.sources import SpotifyResolver

        track = SpotifyResolver._make_track(
            "Daft Punk", "Get Lucky", 248, "https://open.spotify.com/t/1"
        )
        track.apply_info({**self.YT, "title": "Daft Punk - Get Lucky (Official Audio) HQ"})
        self.assertEqual((track.artist, track.name), ("Daft Punk", "Get Lucky"))
        self.assertEqual(track.title, "Daft Punk — Get Lucky")
        self.assertEqual(self.labels(track), ("Get Lucky", "Daft Punk"))

    def test_youtube_without_separator_uses_channel(self) -> None:
        track = Track(title="x", query="q", webpage_url="https://www.youtube.com/watch?v=x")
        track.apply_info(
            {**self.YT, "title": "Never Gonna Give You Up", "channel": "RickAstleyVEVO"}
        )
        self.assertEqual(self.labels(track), ("Never Gonna Give You Up", "RickAstleyVEVO"))

    def test_youtube_split_and_no_host(self) -> None:
        track = Track(title="x", query="q", webpage_url="https://www.youtube.com/watch?v=x")
        track.apply_info(self.YT)
        self.assertEqual(self.labels(track)[1], "Rick Astley")
        bare = Track(title="Plain", query="q", webpage_url="https://www.youtube.com/watch?v=x")
        self.assertEqual(self.labels(bare), ("Plain", ""))

    def test_artist_track_tags_win(self) -> None:
        track = Track(title="x", query="q")
        track.apply_info({**self.YT, "title": "weird title", "track": "Song", "artist": "Band"})
        self.assertEqual(self.labels(track), ("Song", "Band"))


if __name__ == "__main__":
    unittest.main()
