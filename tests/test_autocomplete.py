"""The /play autocomplete and its speculative lookup."""

import asyncio
import types
import unittest
from unittest import mock

from noteblock import autocomplete, sources, ytmusic
from noteblock.autocomplete import PlayAutocomplete, Speculator


def result(video_id, title, artist, seconds):
    return {
        "videoId": video_id,
        "title": title,
        "artists": [{"name": artist}],
        "duration_seconds": seconds,
    }


SONGS = [
    result("aaaaaaaaaaa", "Believer", "Imagine Dragons", 204),
    result("bbbbbbbbbbb", "Believer (Live)", "Imagine Dragons", 3725),
    result("aaaaaaaaaaa", "Believer", "Imagine Dragons", 204),  # a duplicate
    {"videoId": None, "title": "no id"},
    "junk",
]


class SuggestionTest(unittest.TestCase):
    def test_label_and_token(self):
        s = ytmusic.suggestions_from(SONGS)
        self.assertEqual([x.video_id for x in s], ["aaaaaaaaaaa", "bbbbbbbbbbb"])
        self.assertEqual(s[0].label, "Imagine Dragons - Believer (3:24)")
        self.assertEqual(s[1].label, "Imagine Dragons - Believer (Live) (62:05)")
        self.assertEqual(s[0].token, "ytm:aaaaaaaaaaa")

    def test_long_labels_fit_discord(self):
        long = ytmusic.Suggestion("aaaaaaaaaaa", "T" * 300, "A" * 50, 61)
        self.assertLessEqual(len(long.label), 100)
        self.assertTrue(long.label.endswith("... (1:01)"))

    def test_limit_and_missing_duration(self):
        many = [result(f"{i:011d}", f"Song {i}", "A", None) for i in range(20)]
        s = ytmusic.suggestions_from(many, 8)
        self.assertEqual(len(s), 8)
        self.assertEqual(s[0].label, "A - Song 0")
        self.assertTrue(ytmusic.suggestions_from([{"videoId": "short", "title": "x"}]) == [])


class SuggestSearchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ytmusic._SUGGESTIONS.clear()
        self.addCleanup(ytmusic._SUGGESTIONS.clear)

    async def test_results_are_cached_per_text(self):
        calls = []

        def blocking(query, limit):
            calls.append((query, limit))
            return SONGS

        with mock.patch.object(ytmusic, "_suggest_blocking", blocking):
            first = await ytmusic.suggest("Imagine  Dragons")
            second = await ytmusic.suggest("imagine dragons")
        self.assertEqual(len(first), 2)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(ytmusic.cached_suggestions("IMAGINE dragons"))

    async def test_a_failure_gives_none_and_does_not_pause_the_lookup(self):
        def boom(query, limit):
            raise OSError("down")

        before = ytmusic._failures
        with mock.patch.object(ytmusic, "_suggest_blocking", boom):
            self.assertIsNone(await ytmusic.suggest("anything"))
        self.assertEqual(ytmusic._failures, before)

    async def test_off_switch(self):
        with (
            mock.patch.object(ytmusic, "enabled", return_value=False),
            mock.patch.object(ytmusic, "_suggest_blocking") as blocking,
        ):
            self.assertIsNone(await ytmusic.suggest("hello"))
        blocking.assert_not_called()


def make_bot(players=None):
    return types.SimpleNamespace(players=players or {}, spotify=object(), http_session=object())


class AutocompleteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ytmusic._SUGGESTIONS.clear()
        self.addCleanup(ytmusic._SUGGESTIONS.clear)
        self.bot = make_bot()
        self.ac = PlayAutocomplete(self.bot)
        self.ac.speculator.want = mock.Mock()
        patch = mock.patch.object(autocomplete, "DEBOUNCE", 0.02)
        patch.start()
        self.addCleanup(patch.stop)

    def songs(self):
        return mock.patch.object(
            ytmusic, "suggest", mock.AsyncMock(return_value=ytmusic.suggestions_from(SONGS))
        )

    async def test_short_text_gets_nothing(self):
        self.assertEqual(await self.ac.choices(1, "ab"), [])
        self.assertEqual(await self.ac.choices(1, "  "), [])

    async def test_songs_then_the_text_itself(self):
        with self.songs():
            choices = await self.ac.choices(1, "believer")
        self.assertEqual(
            [(c.name, c.value) for c in choices],
            [
                ("Imagine Dragons - Believer (3:24)", "ytm:aaaaaaaaaaa"),
                ("Imagine Dragons - Believer (Live) (62:05)", "ytm:bbbbbbbbbbb"),
                ("Search: believer", "believer"),
            ],
        )
        self.assertTrue(all(len(c.value) <= 100 and len(c.name) <= 100 for c in choices))
        self.ac.speculator.want.assert_called_once_with(1, "ytm:aaaaaaaaaaa")

    async def test_without_songs_the_text_is_the_only_choice(self):
        with mock.patch.object(ytmusic, "suggest", mock.AsyncMock(return_value=None)):
            choices = await self.ac.choices(1, "some obscure thing")
        self.assertEqual([(c.name, c.value) for c in choices], [("some obscure thing",) * 2])
        self.ac.speculator.want.assert_not_called()

    async def test_a_link_comes_back_unchanged_and_is_looked_up(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        with self.songs() as suggest:
            choices = await self.ac.choices(1, url)
        self.assertEqual([(c.name, c.value) for c in choices], [(url, url)])
        suggest.assert_not_called()
        self.ac.speculator.want.assert_called_once_with(1, url)

    async def test_a_link_that_is_too_long_is_left_alone(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk&x=" + "y" * 100
        self.assertEqual(await self.ac.choices(1, url), [])
        self.ac.speculator.want.assert_called_once()

    async def test_only_the_last_keystroke_searches(self):
        with self.songs() as suggest:
            answers = await asyncio.gather(
                self.ac.choices(1, "bel"),
                self.ac.choices(1, "beli"),
                self.ac.choices(1, "belie"),
            )
        self.assertEqual(answers[0], [])
        self.assertEqual(answers[1], [])
        self.assertTrue(answers[2])
        suggest.assert_awaited_once_with("belie")

    async def test_users_do_not_cancel_each_other(self):
        with self.songs() as suggest:
            a, b = await asyncio.gather(self.ac.choices(1, "believer"), self.ac.choices(2, "creep"))
        self.assertTrue(a)
        self.assertTrue(b)
        self.assertEqual(suggest.await_count, 2)

    async def test_cached_text_answers_at_once(self):
        with self.songs() as suggest:
            await self.ac.choices(1, "believer")
        ytmusic._SUGGESTIONS.put("believer", ytmusic.suggestions_from(SONGS), 60)
        with (
            mock.patch.object(autocomplete, "DEBOUNCE", 5.0),
            mock.patch.object(ytmusic, "suggest", suggest),
        ):
            choices = await asyncio.wait_for(self.ac.choices(1, "Believer"), 1)
        self.assertEqual(len(choices), 3)

    async def test_a_slow_search_still_answers_in_time(self):
        async def slow(text):
            await asyncio.sleep(5)

        with (
            mock.patch.object(autocomplete, "ANSWER_BUDGET", 0.1),
            mock.patch.object(ytmusic, "suggest", slow),
        ):
            choices = await asyncio.wait_for(self.ac.choices(1, "believer"), 1)
        self.assertEqual([c.value for c in choices], ["believer"])


class RegistrationTest(unittest.TestCase):
    def test_play_has_an_autocomplete_for_its_query(self):
        from noteblock.bot import Music

        param = Music.play._params["query"]
        self.assertIsNotNone(param.autocomplete)


class SpeculatorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = make_bot()
        self.prefetched = []
        self.release = asyncio.Event()

        async def prefetch(query, spotify, session):
            self.prefetched.append(query)
            await self.release.wait()
            return True

        patch = mock.patch.object(sources, "prefetch", prefetch)
        patch.start()
        self.addCleanup(patch.stop)
        blocked = mock.patch.object(sources, "youtube_blocked", return_value=False)
        blocked.start()
        self.addCleanup(blocked.stop)

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0.01)

    async def test_one_lookup_per_user_and_the_newest_wish_wins(self):
        sp = Speculator(self.bot)
        sp.want(1, "ytm:a")
        await self.settle()
        sp.want(1, "ytm:b")
        sp.want(1, "ytm:c")  # replaces b before it starts
        await self.settle()
        self.assertEqual(self.prefetched, ["ytm:a"])  # still only one in flight
        self.release.set()
        await self.settle()
        self.assertEqual(self.prefetched, ["ytm:a", "ytm:c"])

    async def test_global_limit(self):
        sp = Speculator(self.bot, concurrency=1)
        sp.want(1, "ytm:a")
        sp.want(2, "ytm:b")
        await self.settle()
        self.assertEqual(len(self.prefetched), 1)
        self.release.set()
        await self.settle()
        self.assertEqual(sorted(self.prefetched), ["ytm:a", "ytm:b"])

    async def test_waits_while_a_track_is_being_opened(self):
        self.release.set()
        player = types.SimpleNamespace(opening=True)
        bot = make_bot({1: player})
        sp = Speculator(bot)
        sp.want(1, "ytm:a")
        await asyncio.sleep(0.5)
        self.assertEqual(self.prefetched, [])  # playback comes first
        player.opening = False
        await asyncio.sleep(0.5)
        self.assertEqual(self.prefetched, ["ytm:a"])
        sp.stop()

    async def test_gives_up_when_opening_never_ends(self):
        player = types.SimpleNamespace(opening=True)
        sp = Speculator(make_bot({1: player}))
        with mock.patch.object(autocomplete, "QUIET_WAIT", 0.3):
            sp.want(1, "ytm:a")
            await asyncio.sleep(0.8)
        self.assertEqual(self.prefetched, [])
        self.assertFalse(sp._running)

    async def test_nothing_while_youtube_is_on_hold(self):
        self.release.set()
        sp = Speculator(self.bot)
        with mock.patch.object(sources, "youtube_blocked", return_value=True):
            sp.want(1, "ytm:a")
            await self.settle()
        self.assertEqual(self.prefetched, [])

    async def test_a_failing_lookup_does_not_stop_later_ones(self):
        async def boom(query, spotify, session):
            raise RuntimeError("x")  # (the Speculator logs it and carries on)

        sp = Speculator(self.bot)
        with mock.patch.object(sources, "prefetch", boom):
            sp.want(1, "ytm:a")
            await self.settle()
        self.release.set()
        sp.want(1, "ytm:b")
        await self.settle()
        self.assertEqual(self.prefetched, ["ytm:b"])


if __name__ == "__main__":
    unittest.main()
