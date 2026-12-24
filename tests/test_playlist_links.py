"""watch?v=X&list=Y queues the list from X on."""

import contextlib
import types
import unittest
from unittest import mock

import discord
import yt_dlp

from noteblock import bot, sources

PL = "PLSS9h5nGWSGONLTsx75M-ZzgfpepfCPCO"


def vid(n: int) -> str:
    return f"video{n:06d}"


def watch(n: int) -> str:
    return f"https://www.youtube.com/watch?v={vid(n)}"


def entry(n: int, title: str | None = None) -> dict:
    return {"_type": "url", "id": vid(n), "url": watch(n), "title": title or f"Song {n}"}


class FakeYtdlp(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entries = [entry(n) for n in range(1, 6)]
        self.broken: set[str] = set()  # URLs that fail
        self.calls: list[tuple[str, dict]] = []
        for p in (
            mock.patch.object(sources, "_ydl", self.fake_ydl),
            mock.patch.object(sources, "uses_fast_clients", return_value=False),
            mock.patch.object(sources, "fast_refused", return_value=False),
            mock.patch.object(sources, "check_pot_provider"),
            mock.patch.object(sources, "_youtube_blocked_until", 0.0),
            mock.patch.object(sources.audiostore.STORE, "has", return_value=False),
            mock.patch.object(sources.audiostore.STORE, "meta", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.reset()
        self.addCleanup(self.reset)

    @staticmethod
    def reset():
        sources.reset_signin_state()
        sources._LOOKUPS.clear()
        sources._INFLIGHT.clear()

    @contextlib.contextmanager
    def fake_ydl(self, opts):
        test = self

        class Ydl:
            def extract_info(self, query, download=False):
                test.calls.append((query, opts))
                if query in test.broken:
                    raise yt_dlp.utils.DownloadError("ERROR: unavailable")
                if "list=" in query:
                    return {"title": "My list", "entries": test.entries[: opts["playlistend"]]}
                video = query.rsplit("=", 1)[-1]
                return {
                    "id": video,
                    "title": f"Full {video}",
                    "url": "https://x/a.m4a",
                    "webpage_url": query,
                }

        yield Ydl()

    async def resolve(self, url: str) -> sources.TrackList:
        return await sources.resolve(url, mock.Mock(), None)

    def queries(self, tracks) -> list[str]:
        return [t.query for t in tracks]


class PlaylistLinkTest(FakeYtdlp):
    async def test_starts_at_the_video_and_drops_earlier_entries(self):
        tracks = await self.resolve(f"{watch(3)}&list={PL}")
        self.assertEqual(self.queries(tracks), [watch(3), watch(4), watch(5)])
        self.assertEqual(tracks.playlist, "My list")
        self.assertIsNone(tracks.note)
        self.assertTrue(tracks[0].fresh)  # ready to play
        self.assertFalse(tracks[1].fresh)
        asked = {q for q, _ in self.calls}
        self.assertEqual(asked, {watch(3), f"https://www.youtube.com/playlist?list={PL}"})

    async def test_other_link_forms(self):
        for url in (
            f"https://youtu.be/{vid(4)}?list={PL}&si=abc",
            f"https://music.youtube.com/watch?v={vid(4)}&list={PL}",
            f"<https://m.youtube.com/watch?list={PL}&v={vid(4)}>",
        ):
            self.assertEqual(self.queries(await self.resolve(url)), [watch(4), watch(5)], url)

    async def test_video_not_in_the_list(self):
        tracks = await self.resolve(f"{watch(99)}&list={PL}&index=4")
        self.assertEqual(self.queries(tracks), [watch(4), watch(5)])
        for suffix in ("", "&index=50", "&index=x"):
            tracks = await self.resolve(f"{watch(99)}&list={PL}{suffix}")
            self.assertEqual(self.queries(tracks), [watch(n) for n in range(1, 6)], suffix)

    async def test_the_video_wins_over_index_and_the_limit_reaches_past_it(self):
        self.entries = [entry(n) for n in range(1, 301)]
        tracks = await self.resolve(f"{watch(150)}&list={PL}&index=150")
        self.assertEqual(len(tracks), sources.MAX_PLAYLIST_TRACKS)
        self.assertEqual(tracks[0].query, watch(150))
        self.assertEqual(tracks[-1].query, watch(249))

    async def test_unavailable_entries_are_skipped_and_counted(self):
        self.entries[2:4] = [entry(3, "[Private video]"), entry(4, "[Deleted video]")]
        self.entries.append(None)
        with self.assertLogs(sources.log, "INFO") as logs:
            tracks = await self.resolve(f"{watch(2)}&list={PL}")
        self.assertEqual(self.queries(tracks), [watch(2), watch(5)])
        self.assertIn("Skipped 3 unavailable", "\n".join(logs.output))

    async def test_mix_is_capped(self):
        self.entries = [entry(n) for n in range(1, 80)]
        for url in (f"{watch(3)}&list=RD{vid(3)}", f"{watch(3)}&start_radio=1"):
            self.calls.clear()
            tracks = await self.resolve(url)
            self.assertEqual(self.queries(tracks), [watch(n) for n in range(3, 28)])
            query, opts = next(c for c in self.calls if "list=" in c[0])
            self.assertEqual(query, f"{watch(3)}&list=RD{vid(3)}")
            self.assertFalse(opts["noplaylist"])
            self.assertEqual(opts["playlistend"], 2 * sources.MIX_TRACKS)

    async def test_mix_without_the_video_still_plays_it_first(self):
        self.entries = [entry(n) for n in range(1, 80)]
        tracks = await self.resolve(f"{watch(200)}&list=RDxyz")
        self.assertEqual(len(tracks), sources.MIX_TRACKS)
        self.assertEqual(self.queries(tracks)[:2], [watch(200), watch(1)])

    async def test_private_lists_add_only_the_video(self):
        for list_id in ("WL", "LL", "LM"):
            tracks = await self.resolve(f"{watch(3)}&list={list_id}&index=2")
            self.assertEqual(self.queries(tracks), [watch(3)])
            self.assertEqual(tracks.note, sources.PRIVATE_LIST_NOTE)
            self.assertIsNone(tracks.playlist)
        self.assertEqual({q for q, _ in self.calls}, {watch(3)})

    async def test_unreadable_list_adds_only_the_video(self):
        self.broken.add(f"https://www.youtube.com/playlist?list={PL}")
        tracks = await self.resolve(f"{watch(3)}&list={PL}")
        self.assertEqual(self.queries(tracks), [watch(3)])
        self.assertEqual(tracks.note, sources.FAILED_LIST_NOTE)
        self.broken.add(watch(2))
        self.broken.add(f"https://www.youtube.com/playlist?list={PL}x")
        with self.assertRaises(sources.SourceError):
            await self.resolve(f"{watch(2)}&list={PL}x")

    async def test_unplayable_linked_video_keeps_the_list(self):
        self.broken.add(watch(3))
        tracks = await self.resolve(f"{watch(3)}&list={PL}")
        self.assertEqual(self.queries(tracks), [watch(3), watch(4), watch(5)])
        self.assertFalse(tracks[0].fresh)

    async def test_the_playlist_is_not_cached_but_the_video_is(self):
        url = f"{watch(3)}&list={PL}"
        self.entries[0] = entry(1)
        with mock.patch.object(sources, "_lookup_ttl", return_value=60):
            await self.resolve(url)
            await self.resolve(url)
        asked = [q for q, _ in self.calls]
        self.assertEqual(asked.count(watch(3)), 1)
        self.assertEqual(len(asked), 3)

    async def test_playlist_page_is_unchanged(self):
        tracks = await self.resolve(f"https://www.youtube.com/playlist?list={PL}")
        self.assertEqual(self.queries(tracks), [watch(n) for n in range(1, 6)])
        self.assertIsNone(tracks.playlist)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0][1]["noplaylist"])

    async def test_prefetch_looks_up_only_the_video(self):
        for url in (f"{watch(3)}&list={PL}", f"{watch(4)}&list=RD{vid(4)}"):
            self.calls.clear()
            self.assertTrue(await sources.prefetch(url, mock.Mock(), None))
            self.assertEqual([q for q, _ in self.calls], [url.split("&")[0]])


class ReplyTest(unittest.IsolatedAsyncioTestCase):
    async def reply(self, tracks: sources.TrackList) -> list[str]:
        """What /play answers while something else is already playing."""
        channel = object()
        member = mock.Mock(spec=discord.Member)
        member.voice = types.SimpleNamespace(channel=channel)
        member.mention, member.display_name = "<@1>", "u"
        interaction = mock.Mock()
        interaction.user = member
        interaction.guild.voice_client = None
        interaction.response.defer = mock.AsyncMock()
        interaction.followup.send = mock.AsyncMock()
        player = mock.Mock(exit_radio=mock.AsyncMock())
        player.queue.qsize.return_value = 0
        player.queue.empty.return_value = True
        cog = types.SimpleNamespace(
            bot=mock.Mock(),
            _quiet=lambda i: False,
            _warm_ffmpeg=lambda *a: None,
            _lookup=mock.Mock(),
            _player=lambda i: player,
        )
        with mock.patch.object(bot, "join_while", mock.AsyncMock(return_value=(tracks, None))):
            command = next(
                c for c in vars(bot).values() if isinstance(c, type) and "play" in vars(c)
            ).play
            await command.callback(cog, interaction, "https://youtu.be/x")
        return [c.args[0] for c in interaction.followup.send.await_args_list]

    async def test_playlist_reply(self):
        two = [sources.Track(title=t, query=t) for t in ("a", "b")]
        self.assertEqual(
            await self.reply(sources.TrackList(two, playlist="Hits")),
            ["Added **2** tracks from **Hits** to the queue."],
        )
        self.assertEqual(
            await self.reply(sources.TrackList(two[:1], playlist="Hits")),
            ["Added **1** track from **Hits** to the queue."],
        )

    async def test_other_replies(self):
        two = [sources.Track(title=t, query=t) for t in ("a", "b")]
        self.assertEqual(
            await self.reply(sources.TrackList(two)), ["Added **2** tracks to the queue."]
        )
        sent = await self.reply(sources.TrackList(two[:1], note=sources.PRIVATE_LIST_NOTE))
        self.assertEqual(sent[1], sources.PRIVATE_LIST_NOTE)


if __name__ == "__main__":
    unittest.main()
