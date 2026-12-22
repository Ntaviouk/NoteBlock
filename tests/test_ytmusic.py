"""Tests for the YouTube Music song lookup (matching, caching, failure handling)."""

import unittest
from unittest import mock

from noteblock import sources, ytmusic


def song(video_id, title, artists, seconds):
    return {
        "videoId": video_id,
        "title": title,
        "artists": [{"name": a} for a in artists],
        "duration_seconds": seconds,
    }


BELIEVER = [
    song("cover", "Believer (Cover)", ["Some Band"], 205),
    song("live", "Believer - Live", ["Imagine Dragons"], 260),
    song("right", "Believer", ["Imagine Dragons"], 205),
]


class NormalizeTest(unittest.TestCase):
    def test_noise_is_removed(self):
        self.assertEqual(ytmusic.normalize("Creep (Remastered) [HD]"), "creep")
        self.assertEqual(ytmusic.normalize("Creep - Remastered 2011"), "creep")
        self.assertEqual(ytmusic.normalize("Beggin'"), "beggin")

    def test_cyrillic_survives(self):
        self.assertEqual(ytmusic.normalize("Обійми!"), "обійми")


class PickBestTest(unittest.TestCase):
    def test_duration_and_title_choose_the_right_result(self):
        match = ytmusic.pick_best(BELIEVER, "Imagine Dragons", "Believer", 204)
        self.assertEqual(match.video_id, "right")
        self.assertEqual(match.url, "https://www.youtube.com/watch?v=right")

    def test_a_result_with_another_duration_is_refused(self):
        results = [song("long", "Believer", ["Imagine Dragons"], 230)]
        self.assertIsNone(ytmusic.pick_best(results, "Imagine Dragons", "Believer", 204))

    def test_unknown_duration_is_not_held_against_a_result(self):
        match = ytmusic.pick_best(BELIEVER[2:], "Imagine Dragons", "Believer", None)
        self.assertEqual(match.video_id, "right")

    def test_another_title_is_no_match(self):
        results = [song("x", "Thunder", ["Imagine Dragons"], 204)]
        self.assertIsNone(ytmusic.pick_best(results, "Imagine Dragons", "Believer", 204))

    def test_title_with_an_edition_suffix_matches(self):
        results = [song("x", "Creep", ["Radiohead"], 238)]
        match = ytmusic.pick_best(results, "Radiohead", "Creep - Remastered", 239)
        self.assertEqual(match.video_id, "x")

    def test_cyrillic_title_and_artist(self):
        results = [song("ua", "Обійми", ["Океан Ельзи"], 225)]
        self.assertEqual(ytmusic.pick_best(results, "Океан Ельзи", "Обійми", 224).video_id, "ua")

    def test_several_artists_any_of_them_counts(self):
        results = [song("x", "MEOW", ["Jerry Heil", "Baby Lasagna"], 190)]
        match = ytmusic.pick_best(results, "Jerry Heil, Baby Lasagna", "MEOW", 189)
        self.assertEqual(match.video_id, "x")

    def test_junk_results_are_skipped(self):
        junk = [None, {}, {"videoId": "x"}, {"title": "t"}, "text"]
        self.assertIsNone(ytmusic.pick_best(junk, "A", "B", 100))


class PickForTextTest(unittest.TestCase):
    def test_takes_the_first_result_that_covers_the_words(self):
        results = [
            song("a", "Thunder", ["Imagine Dragons"], 187),
            song("b", "Believer", ["Imagine Dragons"], 204),
        ]
        self.assertEqual(ytmusic.pick_for_text(results, "imagine dragons believer").video_id, "b")

    def test_unrelated_results_are_refused(self):
        results = [song("a", "Thunder", ["Imagine Dragons"], 187)]
        self.assertIsNone(ytmusic.pick_for_text(results, "lofi hip hop radio beats to relax"))

    def test_empty_text(self):
        self.assertIsNone(ytmusic.pick_for_text(BELIEVER, "  "))


class FindVideoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ytmusic._MATCHES.clear()
        ytmusic._failures = 0
        ytmusic._paused_until = 0.0
        self.addCleanup(ytmusic._MATCHES.clear)
        self.addCleanup(setattr, ytmusic, "_paused_until", 0.0)
        self.addCleanup(setattr, ytmusic, "_failures", 0)

    async def test_search_is_made_once_per_song(self):
        search = mock.AsyncMock(return_value=BELIEVER)
        with mock.patch.object(ytmusic, "_search", search):
            first = await ytmusic.find_video("Imagine Dragons", "Believer", 204)
            second = await ytmusic.find_video("Imagine Dragons", "Believer", 204)
        self.assertEqual(first, second)
        self.assertEqual(first.video_id, "right")
        search.assert_awaited_once_with("Imagine Dragons Believer")

    async def test_failed_search_gives_none(self):
        with mock.patch.object(ytmusic, "_search", mock.AsyncMock(return_value=None)):
            self.assertIsNone(await ytmusic.find_video("A", "B", 100))

    async def test_errors_are_counted_and_pause_the_lookup(self):
        def boom(query):
            raise RuntimeError("html changed")

        with mock.patch.object(ytmusic, "_search_blocking", boom):
            for _ in range(ytmusic.FAILURES_BEFORE_PAUSE):
                self.assertIsNone(await ytmusic.find_video("A", "B", 100))
        self.assertFalse(ytmusic.enabled())
        search = mock.AsyncMock()
        with mock.patch.object(ytmusic, "_search", search):
            self.assertIsNone(await ytmusic.find_video("C", "D", 100))
        search.assert_not_called()

    async def test_a_success_resets_the_failure_count(self):
        ytmusic._failures = 2
        with mock.patch.object(ytmusic, "_search_blocking", lambda q: BELIEVER):
            await ytmusic.find_video("Imagine Dragons", "Believer", 204)
        self.assertEqual(ytmusic._failures, 0)

    async def test_environment_switch(self):
        with (
            mock.patch.dict("os.environ", {"NOTEBLOCK_YTMUSIC": "0"}),
            mock.patch.object(ytmusic, "_search", mock.AsyncMock(return_value=BELIEVER)) as s,
        ):
            self.assertIsNone(await ytmusic.find_video("Imagine Dragons", "Believer", 204))
            self.assertIsNone(await ytmusic.find_text("imagine dragons believer"))
        s.assert_not_called()

    async def test_find_text(self):
        results = [song("a", "Thunder", ["Imagine Dragons"], 187), BELIEVER[2]]
        with mock.patch.object(ytmusic, "_search", mock.AsyncMock(return_value=results)):
            match = await ytmusic.find_text("imagine dragons believer")
        self.assertEqual(match.video_id, "right")


class TrackLookupTest(unittest.IsolatedAsyncioTestCase):
    """Spotify tracks look their video up through YouTube Music before yt-dlp's search."""

    def setUp(self):
        sources._LOOKUPS.clear()
        sources._SEARCH_MAP.clear()
        self.addCleanup(sources._LOOKUPS.clear)
        self.addCleanup(sources._SEARCH_MAP.clear)
        self.extracted = []

    def track(self, **kwargs):
        defaults = {"artist": "Imagine Dragons", "name": "Believer", "duration": 204}
        return sources.SpotifyResolver._make_track(
            defaults["artist"] if "artist" not in kwargs else kwargs["artist"],
            defaults["name"],
            kwargs.get("duration", defaults["duration"]),
            None,
        )

    def patches(self, match, fail_urls=()):
        async def fake(query, **kwargs):
            self.extracted.append(query)
            if query in fail_urls:
                raise sources.SourceError("gone")
            return {"url": "https://x.googlevideo.com/v", "id": "right", "title": "Believer"}

        return (
            mock.patch.object(sources, "_extract", fake),
            mock.patch.object(sources.ytmusic, "find_video", mock.AsyncMock(return_value=match)),
        )

    async def test_the_matched_video_is_extracted_directly(self):
        match = ytmusic.Match("right", "Believer", "Imagine Dragons", 205, 0.99)
        a, b = self.patches(match)
        with a, b:
            track = self.track()
            await track.resolve()
        self.assertEqual(self.extracted, [match.url])
        self.assertTrue(track.fresh)

    async def test_no_match_searches_with_yt_dlp(self):
        a, b = self.patches(None)
        with a, b:
            await self.track().resolve()
        self.assertEqual(self.extracted, ["ytsearch1:Imagine Dragons - Believer audio"])

    async def test_unusable_match_falls_back_to_the_search(self):
        match = ytmusic.Match("right", "Believer", "Imagine Dragons", 205, 0.99)
        a, b = self.patches(match, fail_urls={match.url})
        with a, b:
            await self.track().resolve()
        self.assertEqual(self.extracted, [match.url, "ytsearch1:Imagine Dragons - Believer audio"])

    async def test_a_bare_title_is_not_searched_on_youtube_music(self):
        a, b = self.patches(None)
        with a, b as find:
            await self.track(artist="", duration=None).resolve()
        find.assert_not_called()

    async def test_the_match_is_searched_once(self):
        match = ytmusic.Match("right", "Believer", "Imagine Dragons", 205, 0.99)
        a, b = self.patches(match)
        with a, b as find:
            track = self.track()
            await track.resolve()
            track.invalidate()
            await track.resolve()
        find.assert_awaited_once()
        self.assertEqual(self.extracted, [match.url, match.url])

    async def test_invalidate_forgets_the_remembered_lookup_of_the_match(self):
        match = ytmusic.Match("right", "Believer", "Imagine Dragons", 205, 0.99)
        track = self.track()
        track._match = match
        sources._LOOKUPS.put((match.url, False), {"url": "u"}, 60)
        sources._LOOKUPS.put((track.query, False), {"url": "u"}, 60)
        track.invalidate()
        self.assertIsNone(sources._LOOKUPS.get((match.url, False)))
        self.assertIsNone(sources._LOOKUPS.get((track.query, False)))
