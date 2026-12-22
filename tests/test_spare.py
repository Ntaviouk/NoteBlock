"""The idle spare FFmpeg of a player whose filters are on."""

import types
import unittest
from unittest import mock

import discord

from noteblock import player
from noteblock.filters import NO_FILTERS
from noteblock.sources import Track

BASS = NO_FILTERS.with_(bass=6)


class FakeWarm:
    made: list = []

    def __init__(self, *, copy, bitrate, filters=NO_FILTERS, ttl=None):
        self.bitrate, self.filters, self.ttl, self.dead = bitrate, filters, ttl, False
        self.discarded = False
        FakeWarm.made.append(self)

    def discard(self):
        self.discarded = self.dead = True


class SpareTest(unittest.TestCase):
    def setUp(self):
        FakeWarm.made = []
        patch = mock.patch.object(player, "WarmFFmpeg", FakeWarm)
        patch.start()
        self.addCleanup(patch.stop)
        vc = mock.Mock(spec=discord.VoiceClient)
        vc.channel = types.SimpleNamespace(bitrate=96000)
        self.gp = types.SimpleNamespace(
            _closed=False,
            filters=BASS,
            radio_on=False,
            _spare=None,
            guild=types.SimpleNamespace(voice_client=vc),
            cache=types.SimpleNamespace(path=lambda t: None),
            _bitrate=lambda vc: 96,
        )
        self.gp._take_spare = lambda: player.GuildPlayer._take_spare(self.gp)
        self.head = Track(title="h", query="https://youtu.be/a")

    def keep(self, head="default"):
        player.GuildPlayer._keep_spare(self.gp, self.head if head == "default" else head)

    def test_one_is_started_for_a_head_that_must_be_streamed(self):
        with mock.patch.object(Track, "stored", False):
            self.keep()
            self.keep()  # idempotent
        self.assertEqual(len(FakeWarm.made), 1)
        self.assertEqual(FakeWarm.made[0].ttl, player.SPARE_TTL)
        self.assertIs(self.gp._spare, FakeWarm.made[0])

    def test_nothing_without_filters_a_head_or_a_voice_connection(self):
        with mock.patch.object(Track, "stored", False):
            self.gp.filters = NO_FILTERS
            self.keep()
            self.gp.filters = BASS
            self.keep(None)
            self.gp.guild.voice_client = None
            self.keep()
        self.assertEqual(FakeWarm.made, [])

    def test_nothing_for_a_track_that_is_on_disk(self):
        self.gp.cache.path = lambda t: "/x.webm"
        with mock.patch.object(Track, "stored", False):
            self.keep()
        self.assertEqual(FakeWarm.made, [])
        with mock.patch.object(Track, "stored", True):
            self.gp.cache.path = lambda t: None
            self.keep()
        self.assertEqual(FakeWarm.made, [])

    def test_it_follows_the_filters_and_goes_when_not_needed(self):
        with mock.patch.object(Track, "stored", False):
            self.keep()
            first = self.gp._spare
            self.gp.filters = NO_FILTERS.with_(treble=4)
            self.keep()
            self.assertTrue(first.discarded)
            self.assertIsNot(self.gp._spare, first)
            second = self.gp._spare
            self.keep(None)
        self.assertTrue(second.discarded)
        self.assertIsNone(self.gp._spare)

    def test_an_expired_one_is_replaced(self):
        with mock.patch.object(Track, "stored", False):
            self.keep()
            self.gp._spare.dead = True
            self.keep()
        self.assertEqual(len(FakeWarm.made), 2)

    def test_taking_it_leaves_none_and_stale_ones_are_not_given_out(self):
        with mock.patch.object(Track, "stored", False):
            self.keep()
        spare = self.gp._spare
        self.assertIs(player.GuildPlayer._take_spare(self.gp), spare)
        self.assertIsNone(self.gp._spare)
        self.gp._spare = FakeWarm(copy=False, bitrate=96, filters=NO_FILTERS)  # old filters
        self.assertIsNone(player.GuildPlayer._take_spare(self.gp))
        self.assertTrue(FakeWarm.made[-1].discarded)

    def test_open_uses_the_spare_for_a_streamed_track(self):
        with mock.patch.object(Track, "stored", False):
            self.keep()
        spare = self.gp._spare
        self.gp._take_spare = lambda: player.GuildPlayer._take_spare(self.gp)
        track = Track(title="t", query="https://www.youtube.com/watch?v=x")
        got = player.GuildPlayer._warm_ffmpeg(self.gp, track, object(), 0.0)
        self.assertIs(got, spare)
        self.assertEqual(len(FakeWarm.made), 1)


if __name__ == "__main__":
    unittest.main()
