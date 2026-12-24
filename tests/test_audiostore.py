"""The persistent audio store, its use by the per-server cache and by /play."""

import asyncio
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from noteblock import audiostore, cache, sources
from noteblock.audiostore import AudioStore
from noteblock.sources import Track


def make_file(directory: str, name: str, size: int = 100) -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    return path


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "audio"
        self.src = Path(self.tmp.name) / "src"
        self.src.mkdir()
        self.store = AudioStore(self.dir, limit=1000)
        self.store.min_free = 0
        self.addCleanup(self.store.flush)

    def add(self, key, size=100, aliases=(), store=None, meta=None):
        path = make_file(str(self.src), f"{key}.webm", size)
        return (store or self.store).add(key, path, meta or {"title": key, "ext": "webm"}, aliases)


class AudioStoreTest(StoreTestCase):
    def test_key_for_info(self):
        self.assertEqual(
            audiostore.key_for_info({"id": "abc", "extractor_key": "Youtube"}), "youtube-abc"
        )
        self.assertEqual(
            audiostore.key_for_info({"id": "a/b c", "extractor_key": "Soundcloud"}),
            "soundcloud-a_b_c",
        )
        self.assertIsNone(audiostore.key_for_info({"id": "x"}))
        self.assertIsNone(audiostore.key_for_info(None))

    def test_added_file_is_found_and_the_source_is_moved(self):
        path = self.add("youtube-a")
        self.assertEqual(self.store.path("youtube-a"), path)
        self.assertTrue(os.path.isfile(path))
        self.assertFalse((self.src / "youtube-a.webm").exists())
        self.assertEqual(self.store.meta("youtube-a")["title"], "youtube-a")
        self.assertTrue(self.store.contains(path))
        self.assertFalse(self.store.contains(str(self.src / "x.webm")))

    def test_the_index_survives_a_restart(self):
        self.add("youtube-a", aliases=[("q:song", {"artist": "A"})])
        self.store.flush()
        again = AudioStore(self.dir, limit=1000)
        self.assertIsNotNone(again.path("youtube-a"))
        self.assertEqual(again.alias_get("q:song")["meta"], {"artist": "A"})
        self.assertEqual(again.alias_get("q:song")["key"], "youtube-a")

    def test_a_deleted_file_is_forgotten(self):
        path = self.add("youtube-a", aliases=[("q:song", None)])
        os.remove(path)
        self.assertIsNone(self.store.path("youtube-a"))
        self.assertIsNone(self.store.alias_get("q:song"))

    def test_least_recently_used_goes_first(self):
        for key in ("a", "b", "c"):
            self.add(key, 300)
        self.store._entries["a"]["used"] = 1.0
        self.store._entries["b"]["used"] = 3.0
        self.store._entries["c"]["used"] = 2.0
        self.assertIsNotNone(self.add("d", 300))  # 1200 > 1000: the oldest ("a") makes room
        self.assertIsNone(self.store.path("a"))
        self.assertIsNotNone(self.store.path("b"))
        self.assertLessEqual(self.store.total, 1000)

    def test_pinned_files_are_not_evicted(self):
        for key in ("a", "b", "c"):
            self.add(key, 300)
            self.store._entries[key]["used"] = {"a": 1.0, "b": 2.0, "c": 3.0}[key]
        owner = object()
        self.store.pin(owner, {"a"})
        self.add("d", 300)
        self.assertIsNotNone(self.store.path("a"))  # pinned although the oldest
        self.assertIsNone(self.store.path("b"))
        self.store.pin(owner, set())
        self.assertTrue(self.store.reserve(900))
        self.assertIsNone(self.store.path("a"))

    def test_nothing_fits_when_everything_is_pinned(self):
        self.add("a", 600)
        self.store.pin(self, {"a"})
        self.assertFalse(self.store.reserve(600))
        self.assertIsNone(self.add("b", 600))
        self.assertIsNotNone(self.store.path("a"))
        self.assertFalse(self.store.reserve(5000))  # bigger than the whole store

    def test_replacing_a_key_keeps_one_file(self):
        self.add("a", 100)
        self.add("a", 200)
        self.assertEqual(self.store.total, 200)

    def test_dropping_a_file_drops_its_aliases(self):
        self.add("a", aliases=[("q:x", None), ("sp:1", None)])
        self.store.remove("a")
        self.assertIsNone(self.store.alias_get("q:x"))
        self.assertIsNone(self.store.path("a"))

    def test_sweep_removes_unknown_files_and_scratch(self):
        self.add("a")
        self.store.flush()
        stray = make_file(str(self.dir), "stray.webm")
        work = Path(self.store.work_dir()) / "x.dl"
        work.mkdir()
        fresh = AudioStore(self.dir, limit=1000)
        fresh.sweep()
        self.assertFalse(os.path.exists(stray))
        self.assertFalse(work.exists())
        self.assertIsNotNone(fresh.path("a"))

    def test_sweep_applies_a_lowered_limit(self):
        for key in ("a", "b", "c"):
            self.add(key, 300)
        self.store.flush()
        small = AudioStore(self.dir, limit=400)
        small.sweep()
        self.assertEqual(small.total, 300)

    def test_a_limit_of_zero_turns_it_off(self):
        off = AudioStore(self.dir, limit=0)
        self.assertFalse(off.enabled)
        self.assertIsNone(self.add("a", store=off))
        self.assertIsNone(off.path("a"))

    def test_low_disk_space_refuses(self):
        self.store.min_free = 1 << 60
        self.assertFalse(self.store.reserve(10))

    def test_wipe_all_leaves_the_store_alone(self):
        path = self.add("a")
        with mock.patch.object(audiostore, "STORE", self.store):
            cache.wipe_all()
        self.assertTrue(os.path.isfile(path))


class TrackCacheStoreTest(StoreTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(audiostore, "STORE", self.store)
        patch.start()
        self.addCleanup(patch.stop)
        self.track = Track(title="T", query="q")
        self.track.info = {"id": "vid", "extractor_key": "Youtube", "ext": "webm"}

    def test_a_stored_file_is_found_without_downloading(self):
        self.add("youtube-vid")
        tc = cache.TrackCache(1)
        self.assertIsNotNone(tc.path(self.track))
        self.assertFalse(tc._needs(self.track))

    def test_sync_keeps_store_files_and_pins_them(self):
        stored = self.add("youtube-vid")
        tc = cache.TrackCache(1)
        tc.path(self.track)
        tc.sync([self.track], [])
        self.assertIn("youtube-vid", self.store._pinned())
        tc.sync([], [])  # no longer wanted by this server
        self.assertTrue(os.path.isfile(stored))
        self.assertEqual(self.store._pinned(), set())
        self.assertIsNone(tc._files.get(self.track.uid))

    async def test_close_keeps_the_store(self):
        stored = self.add("youtube-vid")
        tc = cache.TrackCache(1)
        tc.path(self.track)
        tc.sync([self.track], [])
        await tc.close()
        self.assertTrue(os.path.isfile(stored))
        self.assertEqual(self.store._pinned(), set())

    def test_discard_deletes_a_damaged_stored_file(self):
        stored = self.add("youtube-vid")
        tc = cache.TrackCache(1)
        tc.path(self.track)
        tc.discard(self.track)
        self.assertFalse(os.path.exists(stored))
        self.assertIsNone(self.store.path("youtube-vid"))

    def test_a_download_ends_up_in_the_store_with_its_aliases(self):
        self.track.aliases = ["q:song"]
        self.track.duration = 200
        cancelled = threading.Event()

        def direct(track, work, cancel):
            return make_file(work, "out.webm", 50)

        with mock.patch.object(cache, "_download_direct", direct):
            path = cache._download_blocking(self.track, str(self.src), cancelled, "youtube-vid")
        self.assertEqual(path, self.store.path("youtube-vid"))
        self.assertEqual(self.store.alias_get("q:song")["key"], "youtube-vid")
        self.assertEqual(self.store.meta("youtube-vid")["duration"], 200)
        self.assertEqual(os.listdir(self.store.work_dir()), [])  # scratch directory is gone

    async def test_fetch_downloads_into_the_store(self):
        self.store.limit = 100 << 20
        tc = cache.TrackCache(1)
        self.track.stream_url = "https://x.googlevideo.com/v"
        self.track.resolved_at = __import__("time").monotonic()
        self.track.ttl = 600

        def direct(track, work, cancel):
            return make_file(work, "out.webm", 50)

        with mock.patch.object(cache, "_download_direct", direct):
            path = await tc._fetch(self.track)
        self.assertTrue(self.store.contains(path))
        self.assertTrue(cache.audiostore.STORE.has("youtube-vid"))


class StoredPlayTest(StoreTestCase, unittest.IsolatedAsyncioTestCase):
    """/play of something played before needs no lookup."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(audiostore, "STORE", self.store)
        patch.start()
        self.addCleanup(patch.stop)
        sources._LOOKUPS.clear()
        self.addCleanup(sources._LOOKUPS.clear)
        self.meta = {
            "title": "Artist - Song",
            "duration": 200,
            "uploader": "Artist - Topic",
            "artist": "Artist",
            "name": "Song",
            "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "acodec": "opus",
            "ext": "webm",
            "id": "abcdefghijk",
            "extractor_key": "Youtube",
        }

    async def resolve(self, query, spotify=None):
        no_network = mock.AsyncMock(side_effect=AssertionError("network used"))
        with (
            mock.patch.object(sources, "_extract", no_network),
            mock.patch.object(sources.ytmusic, "find_text", no_network),
        ):
            return await sources.resolve(query, spotify or mock.Mock(), None)

    async def test_a_stored_video_link_is_played_from_the_store(self):
        self.add("youtube-abcdefghijk", meta=self.meta)
        for link in (
            "https://www.youtube.com/watch?v=abcdefghijk",
            "https://youtu.be/abcdefghijk?t=3",
            "ytm:abcdefghijk",
        ):
            (track,) = await self.resolve(link)
            self.assertEqual(track.title, "Artist - Song")
            self.assertEqual(track.store_key, "youtube-abcdefghijk")
            self.assertTrue(track.stored)
            self.assertEqual(track.acodec, "opus")
            self.assertEqual(track.duration, 200)

    async def test_a_stored_video_in_a_playlist_link_keeps_its_file(self):
        self.add("youtube-abcdefghijk", meta=self.meta)
        link = "https://www.youtube.com/watch?v=abcdefghijk&list=PLx"
        entries = [
            {"id": v, "url": f"https://www.youtube.com/watch?v={v}", "title": v}
            for v in ("abcdefghijk", "lmnopqrstuv")
        ]
        listed = mock.AsyncMock(return_value={"title": "L", "entries": entries})
        with mock.patch.object(sources, "_extract", listed):
            tracks = await sources.resolve(link, mock.Mock(), None)
        self.assertEqual([t.stored for t in tracks], [True, False])
        listed.assert_awaited_once()  # the list only, not the stored video
        blocked = mock.AsyncMock(side_effect=sources.YouTubeBlockedError)
        with mock.patch.object(sources, "_extract", blocked):
            (track,) = tracks = await sources.resolve(link, mock.Mock(), None)
        self.assertTrue(track.stored)
        self.assertEqual(tracks.note, sources.FAILED_LIST_NOTE)

    def test_stored_links_are_known_without_the_network(self):
        self.add("youtube-abcdefghijk", meta=self.meta)
        self.assertTrue(sources.is_stored_link("<https://youtu.be/abcdefghijk>"))
        self.assertTrue(sources.is_stored_link("ytm:abcdefghijk"))
        self.assertFalse(sources.is_stored_link("ytm:zzzzzzzzzzz"))
        self.assertFalse(sources.is_stored_link("a song"))

    async def test_a_link_that_is_not_stored_goes_to_yt_dlp(self):
        info = {"title": "T", "url": "https://x/y", "webpage_url": "w"}
        extract = mock.AsyncMock(return_value=info)
        with mock.patch.object(sources, "_extract", extract):
            tracks = await sources.resolve(
                "https://www.youtube.com/watch?v=abcdefghijk", mock.Mock(), None
            )
        extract.assert_awaited()
        self.assertFalse(tracks[0].stored)

    async def test_a_typed_text_that_was_played_comes_from_the_store(self):
        self.add(
            "youtube-abcdefghijk", meta=self.meta, aliases=[(sources.text_alias("A  Song"), None)]
        )
        (track,) = await self.resolve("a song")
        self.assertEqual(track.title, "Artist - Song")
        self.assertTrue(track.stored)

    async def test_a_spotify_track_keeps_its_own_title(self):
        alias_meta = {
            "artist": "Artist",
            "name": "Song",
            "duration": 201,
            "link": "https://open.spotify.com/track/4hcyGb2pj8a21jVkbz4y3o",
        }
        self.add(
            "youtube-abcdefghijk",
            meta=self.meta,
            aliases=[("sp:4hcyGb2pj8a21jVkbz4y3o", alias_meta)],
        )
        spotify = sources.SpotifyResolver(None, None)
        (track,) = await self.resolve(alias_meta["link"] + "?si=x", spotify)
        self.assertEqual(track.title, "Artist — Song")
        self.assertEqual(track.search_terms, "Artist - Song")
        self.assertTrue(track.stored)

    async def test_spotify_playlist_items_find_their_files(self):
        self.add(
            "youtube-abcdefghijk",
            meta=self.meta,
            aliases=[("sp:4hcyGb2pj8a21jVkbz4y3o", None)],
        )
        track = sources.SpotifyResolver._make_track(
            "Artist", "Song", 200, "https://open.spotify.com/track/4hcyGb2pj8a21jVkbz4y3o"
        )
        self.assertTrue(track.stored)
        other = sources.SpotifyResolver._make_track(
            "B", "C", 1, "https://open.spotify.com/track/zzzzzzzzzzzzzzzzzzzzzz"
        )
        self.assertFalse(other.stored)

    async def test_text_and_spotify_results_remember_the_query(self):
        song = sources.SpotifyResolver._make_track("Radiohead", "Creep", 238, None)
        spotify = types.SimpleNamespace(search_track=mock.AsyncMock(return_value=song))
        with mock.patch.object(sources.ytmusic, "find_text", mock.AsyncMock(return_value=None)):
            (track,) = await sources.resolve("Radiohead  Creep", spotify, None)
        self.assertIn("q:radiohead creep", track.aliases)

    async def test_the_lookup_of_a_stored_head_is_skipped(self):
        from noteblock.bot import Music

        self.add("youtube-abcdefghijk", meta=self.meta)
        stored = await self.resolve("ytm:abcdefghijk")
        with mock.patch.object(sources.Track, "resolve", mock.AsyncMock()) as resolve:
            cog = types.SimpleNamespace(bot=types.SimpleNamespace(spotify=None, http_session=None))
            with mock.patch.object(sources, "resolve", mock.AsyncMock(return_value=stored)):
                await Music._lookup(cog, "ytm:abcdefghijk")
            await asyncio.sleep(0)
        resolve.assert_not_called()


class ExtractSharingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        self.addCleanup(sources._LOOKUPS.clear)

    async def test_the_same_extraction_runs_once(self):
        calls = 0

        async def slow(query, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {"url": "https://x.googlevideo.com/v", "id": "i", "title": "T"}

        with mock.patch.object(sources, "_extract_uncached", slow):
            first, second = await asyncio.gather(
                sources._extract("https://youtu.be/x", flat=True),
                sources._extract("https://youtu.be/x", flat=True),
            )
        self.assertEqual(calls, 1)
        self.assertIs(first, second)

    async def test_a_waiter_that_gives_up_does_not_abort_it(self):
        async def slow(query, **kwargs):
            await asyncio.sleep(0.05)
            return {"url": "https://x.googlevideo.com/v", "id": "i", "title": "T"}

        with mock.patch.object(sources, "_extract_uncached", slow):
            early = asyncio.ensure_future(sources._extract("https://youtu.be/y", flat=True))
            await asyncio.sleep(0.01)
            early.cancel()
            info = await sources._extract("https://youtu.be/y", flat=True)
        self.assertEqual(info["title"], "T")

    async def test_failures_are_shared_and_not_remembered(self):
        async def failing(query, **kwargs):
            await asyncio.sleep(0.01)
            raise sources.SourceError("nope")

        with mock.patch.object(sources, "_extract_uncached", failing):
            results = await asyncio.gather(
                sources._extract("https://youtu.be/z", flat=True),
                sources._extract("https://youtu.be/z", flat=True),
                return_exceptions=True,
            )
        self.assertTrue(all(isinstance(r, sources.SourceError) for r in results))
        self.assertFalse(sources._INFLIGHT)


class TokenTest(unittest.TestCase):
    def test_expand_token(self):
        self.assertEqual(
            sources.expand_token("ytm:abcdefghijk"), "https://www.youtube.com/watch?v=abcdefghijk"
        )
        self.assertEqual(sources.expand_token("ytm:short"), "ytm:short")
        self.assertEqual(sources.expand_token("some song"), "some song")

    def test_youtube_video_id(self):
        vid = sources.youtube_video_id
        self.assertEqual(vid("https://www.youtube.com/watch?v=abcdefghijk&t=1"), "abcdefghijk")
        self.assertEqual(vid("https://music.youtube.com/watch?v=abcdefghijk"), "abcdefghijk")
        self.assertEqual(vid("https://youtu.be/abcdefghijk?si=x"), "abcdefghijk")
        self.assertEqual(vid("https://www.youtube.com/shorts/abcdefghijk"), "abcdefghijk")
        self.assertIsNone(vid("https://www.youtube.com/playlist?list=PLabcdefghijk"))
        self.assertIsNone(vid("https://www.youtube.com/@channel"))
        self.assertIsNone(vid("https://example.com/watch?v=abcdefghijk"))


class PrefetchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sources._LOOKUPS.clear()
        self.addCleanup(sources._LOOKUPS.clear)
        store = AudioStore(tempfile.mkdtemp(), limit=1000)
        patch = mock.patch.object(audiostore, "STORE", store)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_a_video_link_is_extracted_the_way_play_does(self):
        extract = mock.AsyncMock(return_value={})
        with mock.patch.object(sources, "_extract", extract):
            ok = await sources.prefetch("ytm:abcdefghijk", mock.Mock(), None)
        self.assertTrue(ok)
        extract.assert_awaited_once_with("https://www.youtube.com/watch?v=abcdefghijk", flat=True)

    async def test_playlists_and_text_are_not_prefetched(self):
        extract = mock.AsyncMock()
        with mock.patch.object(sources, "_extract", extract):
            for q in ("https://www.youtube.com/playlist?list=PLx", "hello world", "https://a.b/c"):
                self.assertFalse(await sources.prefetch(q, mock.Mock(), None))
        extract.assert_not_called()

    async def test_errors_are_swallowed(self):
        extract = mock.AsyncMock(side_effect=sources.SourceError("x"))
        with mock.patch.object(sources, "_extract", extract):
            self.assertFalse(
                await sources.prefetch("https://youtu.be/abcdefghijk", mock.Mock(), None)
            )

    async def test_a_spotify_track_is_resolved_ahead(self):
        track = sources.SpotifyResolver._make_track("A", "B", 10, None)
        track.resolve = mock.AsyncMock()
        spotify = types.SimpleNamespace(
            resolve=mock.AsyncMock(return_value=sources.TrackList([track]))
        )
        url = "https://open.spotify.com/track/4hcyGb2pj8a21jVkbz4y3o"
        self.assertTrue(await sources.prefetch(url, spotify, None))
        track.resolve.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
