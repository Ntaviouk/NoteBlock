"""Tests for the in-process WebM/Opus path: the demuxer, the source built on it and how the
player chooses between it and FFmpeg."""

import asyncio
import io
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from noteblock import filters as filters_mod
from noteblock import player, radio
from noteblock.filters import NO_FILTERS
from noteblock.sources import Track
from noteblock.webm import Unsupported, WebmOpus, open_webm, single_20ms_frame

TOC_20MS = 0xFC  # CELT-only, 20 ms, stereo, one frame
TOC_40MS = 0x10  # SILK-only, 40 ms


def vint(value: int, length: int | None = None) -> bytes:
    length = length or next(n for n in range(1, 9) if value < (1 << (7 * n)) - 1)
    return ((1 << (7 * length)) | value).to_bytes(length, "big")


def element(element_id: int, body: bytes, *, unknown: bool = False) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    size = b"\x01\xff\xff\xff\xff\xff\xff\xff" if unknown else vint(len(body))
    return raw_id + size + body


def uint(value: int) -> bytes:
    return value.to_bytes(max((value.bit_length() + 7) // 8, 1), "big")


def packet(index: int, toc: int = TOC_20MS) -> bytes:
    return bytes([toc, index % 256, index // 256])


def build_webm(
    count: int = 1000,
    *,
    per_cluster: int = 250,
    toc: int = TOC_20MS,
    codec: bytes = b"A_OPUS",
    lacing: int = 0,
    groups: bool = False,
    other_track: bool = False,
    scale: int = 1_000_000,
) -> bytes:
    info = element(0x1549A966, element(0x2AD7B1, uint(scale)) + element(0x4489, b"\x40\x00"))
    entries = element(
        0xAE, element(0xD7, b"\x01") + element(0x83, b"\x01") + element(0x86, b"V_VP9")
    )
    if not other_track:
        entries = b""
    entries += element(0xAE, element(0xD7, b"\x02") + element(0x83, b"\x02") + element(0x86, codec))
    tracks = element(0x1654AE6B, entries)
    clusters = b""
    for first in range(0, count, per_cluster):
        body = element(0xE7, uint(first * 20 * 1_000_000 // scale))
        for i in range(first, min(first + per_cluster, count)):
            rel = (i - first) * 20 * 1_000_000 // scale
            header = vint(2, 1) + rel.to_bytes(2, "big", signed=True) + bytes([lacing << 1])
            block = header + packet(i, toc)
            if other_track:  # a video block in between, which must be ignored
                body += element(0xA3, vint(1, 1) + b"\x00\x00\x80" + b"video")
            body += element(0xA0, element(0xA1, block)) if groups else element(0xA3, block)
        clusters += element(0x1F43B675, body)
    segment = element(0x18538067, element(0xEC, b"\x00" * 40) + info + tracks + clusters)
    return element(0x1A45DFA3, element(0x4282, b"webm")) + segment


class OneShot(io.RawIOBase):
    """A stream that isn't seekable and hands out small pieces, like an HTTP body."""

    def __init__(self, data: bytes, piece: int = 777) -> None:
        self._data, self._piece = io.BytesIO(data), piece

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self._data.read(min(size, self._piece) if size > 0 else self._piece)


def drain(demux: WebmOpus) -> list[bytes]:
    out = []
    while data := demux.read():
        out.append(data)
    return out


class DemuxTests(unittest.TestCase):
    def test_every_packet_comes_out_in_order(self):
        data = build_webm()
        for seekable, source in ((True, io.BytesIO(data)), (False, OneShot(data))):
            packets = drain(open_webm(source, seekable=seekable))
            self.assertEqual(packets, [packet(i) for i in range(1000)], seekable)

    def test_block_groups_and_foreign_tracks(self):
        data = build_webm(300, groups=True, other_track=True)
        self.assertEqual(drain(open_webm(io.BytesIO(data))), [packet(i) for i in range(300)])

    def test_other_timecode_scale(self):
        data = build_webm(300, scale=500_000)
        self.assertEqual(
            drain(open_webm(io.BytesIO(data), 2.0)), [packet(i) for i in range(100, 300)]
        )

    def test_seek_in_a_file_hops_over_clusters(self):
        data = build_webm()
        for start, first in ((7.3, 365), (5.0, 250), (4.99, 250), (12.5, 625), (19.98, 999)):
            demux = open_webm(io.BytesIO(data), start)
            got = drain(demux)
            self.assertEqual(got[0], packet(first), start)
            self.assertEqual(got, [packet(i) for i in range(first, 1000)], start)

    def test_seek_in_a_stream_reads_through_to_the_same_packet(self):
        data = build_webm()
        for start in (0.0, 7.3, 12.5):
            on_file = drain(open_webm(io.BytesIO(data), start))
            on_stream = drain(open_webm(OneShot(data), start, seekable=False))
            self.assertEqual(on_file, on_stream, start)

    def test_a_seek_past_the_end_gives_nothing(self):
        self.assertEqual(drain(open_webm(io.BytesIO(build_webm()), 99.0)), [])

    def test_a_file_cut_short_ends_quietly(self):
        data = build_webm()
        packets = drain(open_webm(io.BytesIO(data[: len(data) // 2])))
        self.assertTrue(0 < len(packets) < 1000)
        self.assertEqual(packets, [packet(i) for i in range(len(packets))])

    def test_unsupported_data_is_refused_when_opening(self):
        for data in (
            build_webm(toc=TOC_40MS),  # not 20 ms
            build_webm(codec=b"A_VORBIS"),  # not Opus
            build_webm(lacing=2),  # laced blocks
            b"OggS" + b"\x00" * 100,  # not WebM
            b"",
        ):
            with self.assertRaises(Unsupported):
                open_webm(io.BytesIO(data))

    def test_20ms_single_frame_table(self):
        self.assertTrue(single_20ms_frame(0xFC))  # CELT 20 ms
        self.assertTrue(single_20ms_frame(0x0C))  # SILK 20 ms (config 1)
        self.assertTrue(single_20ms_frame(0x6C))  # hybrid 20 ms (config 13)
        self.assertFalse(single_20ms_frame(0x10))  # SILK 40 ms
        self.assertFalse(single_20ms_frame(0xD0))  # CELT 10 ms
        self.assertFalse(single_20ms_frame(0xFD))  # two frames in the packet


class WebmAudioTests(unittest.TestCase):
    def source(self, data: bytes, start: float = 0.0, **kwargs) -> player.WebmAudio:
        return player.WebmAudio(io.BytesIO(data), seekable=True, start=start, **kwargs)

    def test_plays_through_the_player_interface(self):
        audio = self.source(build_webm())
        self.assertTrue(audio.is_opus())
        self.assertTrue(audio.prebuffer())
        self.assertGreaterEqual(audio._buffer.qsize(), player.PREBUFFER_PACKETS)
        self.assertEqual([audio.read() for _ in range(3)], [packet(i) for i in range(3)])
        self.assertAlmostEqual(audio.position, 0.06)
        audio.cleanup()

    def test_position_starts_at_the_seek_point(self):
        audio = self.source(build_webm(), start=7.3)
        self.assertTrue(audio.prebuffer())
        self.assertEqual(audio.read(), packet(365))
        self.assertAlmostEqual(audio.position, 7.32)
        audio.cleanup()

    def test_the_end_is_an_empty_packet(self):
        audio = self.source(build_webm(60))
        audio.prebuffer()
        self.assertEqual(len([p for p in iter(audio.read, b"")]), 60)
        audio.cleanup()

    def test_unsupported_data_is_reported_not_played(self):
        audio = self.source(build_webm(toc=TOC_40MS))
        self.assertFalse(audio.prebuffer())
        self.assertTrue(audio.unsupported)
        audio.cleanup()

    def test_a_failed_stream_is_not_unsupported(self):
        stream = mock.Mock()
        stream.read.return_value = b""
        stream.error = OSError("HTTP 403")
        audio = player.WebmAudio(stream, seekable=False, stream=stream)
        self.assertFalse(audio.prebuffer())
        self.assertFalse(audio.unsupported)  # the stream failed: the caller looks at ``http.error``
        audio.cleanup()
        stream.close.assert_called()

    def test_cleanup_closes_the_file_and_the_reader_stops(self):
        f = io.BytesIO(build_webm())
        audio = player.WebmAudio(f, seekable=True)
        audio.prebuffer()
        audio.cleanup()
        self.assertTrue(f.closed)
        self.assertFalse(audio._reader.is_alive())

    def test_a_reader_that_is_closed_under_it_does_not_log_a_failure(self):
        audio = self.source(build_webm())
        audio.prebuffer()
        with self.assertNoLogs("noteblock.player", "WARNING"):
            audio.cleanup()

    def test_the_read_ahead_thread_does_not_run_ahead_of_its_limit(self):
        audio = self.source(build_webm())
        audio.prebuffer()
        self.assertLessEqual(audio._buffer.qsize(), player.READAHEAD_PACKETS)
        audio.cleanup()


class FileSourceChoiceTests(unittest.TestCase):
    def write(self, name: str, data: bytes) -> str:
        import tempfile

        directory = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, directory, True)
        path = f"{directory}/{name}"
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_webm_without_filters_is_read_in_process(self):
        path = self.write("a.webm", build_webm())
        source = player.open_file_source(
            path, copy=True, bitrate=96, start=3.0, filters=NO_FILTERS, native=True
        )
        self.assertIsInstance(source, player.WebmAudio)
        self.assertTrue(source.prebuffer())
        self.assertEqual(source.read(), packet(150))
        source.cleanup()

    def test_other_files_and_filters_go_through_ffmpeg(self):
        for name, native in (("a.webm", False), ("a.m4a", True)):
            path = self.write(name, build_webm())
            with mock.patch.object(player, "FileAudio", return_value="ffmpeg") as ffmpeg:
                source = player.open_file_source(
                    path, copy=True, bitrate=96, start=0.0, filters=NO_FILTERS, native=native
                )
            self.assertEqual(source, "ffmpeg", name)
            ffmpeg.assert_called_once()

    def test_a_webm_the_demuxer_does_not_know_falls_back_to_ffmpeg(self):
        path = self.write("a.webm", build_webm(toc=TOC_40MS))
        with mock.patch.object(player, "FileAudio", return_value="ffmpeg"):
            source = player.open_file_source(
                path, copy=True, bitrate=96, start=0.0, filters=NO_FILTERS, native=True
            )
        self.assertEqual(source, "ffmpeg")

    def test_native_ok(self):
        track = Track(title="a", query="q")
        track.acodec, track.info = "opus", {"ext": "webm"}
        self.assertTrue(player.native_ok(track, NO_FILTERS))
        self.assertFalse(player.native_ok(track, NO_FILTERS.with_(bass=5)))
        track.info = {"ext": "m4a"}
        self.assertFalse(player.native_ok(track, NO_FILTERS))
        track.acodec, track.info = "aac", {"ext": "webm"}
        self.assertFalse(player.native_ok(track, NO_FILTERS))
        self.assertFalse(player.native_ok(None, NO_FILTERS))


class DirectChoiceTests(unittest.TestCase):
    def track(self, ext="webm", acodec="opus") -> Track:
        track = Track(title="a", query="q")
        track.info = {"url": "https://x.googlevideo.com/v", "protocol": "https", "ext": ext}
        track.acodec = acodec
        return track

    def test_youtube_opus_is_streamed_in_process(self):
        with mock.patch.object(player, "HttpStream") as stream:
            source = player.direct_source(
                self.track(), bitrate=96, start=0.0, filters=NO_FILTERS, native=True
            )
        self.assertIsInstance(source, player.WebmAudio)
        stream.return_value.start.assert_called_once()
        stream.return_value.open.assert_not_called()  # learned from the first read instead
        source.cleanup()

    def test_other_formats_and_filters_use_ffmpeg(self):
        cases = (
            (self.track("m4a", "aac"), NO_FILTERS, True),
            (self.track(), NO_FILTERS.with_(bass=5), True),
            (self.track(), NO_FILTERS, False),
        )
        for track, filters, native in cases:
            with (
                mock.patch.object(player, "HttpStream"),
                mock.patch.object(player, "HttpAudio", return_value="ffmpeg") as audio,
            ):
                source = player.direct_source(
                    track, bitrate=96, start=0.0, filters=filters, native=native
                )
            self.assertEqual(source, "ffmpeg")
            audio.assert_called_once()


class FakeSource:
    def __init__(self, ready: bool, unsupported: bool = False) -> None:
        self.ready, self.unsupported = ready, unsupported
        self.http = SimpleNamespace(error=None)
        self.wait = 0.0
        self.cleaned = False

    def prebuffer(self) -> bool:
        return self.ready

    def cleanup(self) -> None:
        self.cleaned = True


class StreamFallbackTests(unittest.IsolatedAsyncioTestCase):
    def player(self):
        gp = player.GuildPlayer.__new__(player.GuildPlayer)
        gp.filters = NO_FILTERS
        return gp

    async def test_unsupported_data_is_played_through_ffmpeg(self):
        native, ffmpeg = FakeSource(False, unsupported=True), FakeSource(True)
        calls = []

        def direct(track, **kwargs):
            calls.append(kwargs["native"])
            return native if kwargs["native"] else ffmpeg

        track = Track(title="a", query="q")
        track.info = {"url": "https://x/a", "protocol": "https"}
        vc = SimpleNamespace(channel=SimpleNamespace(bitrate=96000))
        with mock.patch.object(player, "direct_source", direct):
            source = await self.player()._stream(track, vc, 0.0)
        self.assertIs(source, ffmpeg)
        self.assertEqual(calls, [True, False])
        self.assertTrue(native.cleaned)

    async def test_a_refused_stream_is_not_retried_through_ffmpeg(self):
        refused = FakeSource(False)
        refused.http.error = SimpleNamespace(status=403)
        calls = []

        def direct(track, **kwargs):
            calls.append(kwargs["native"])
            return refused

        track = Track(title="a", query="q")
        track.info = {"url": "https://x/a", "protocol": "https"}
        track.invalidate = lambda: None

        async def again():
            raise RuntimeError("stop")

        track.retry_plain = track.resolve = again
        vc = SimpleNamespace(channel=SimpleNamespace(bitrate=96000))
        with (
            mock.patch.object(player, "direct_source", direct),
            mock.patch.object(player, "YTDLPAudio", side_effect=RuntimeError("yt-dlp")),
            self.assertRaises(RuntimeError),
        ):
            await self.player()._stream(track, vc, 0.0)
        self.assertEqual(calls, [True])  # one native try; the refusal went to the lookup


class ArmRetryTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        gp = player.GuildPlayer.__new__(player.GuildPlayer)
        gp._armed = None
        gp._arming = None
        gp._arm_failures = {}
        gp.cache = SimpleNamespace(path=lambda t: "/file")
        gp.armed_calls = 0

        async def arm_task(track):
            gp.armed_calls += 1
            gp._arm_failures[track.uid] = gp._arm_failures.get(track.uid, 0) + 1

        gp._arm_task = arm_task
        return gp

    async def test_a_failed_attempt_is_retried_but_not_forever(self):
        gp = self.make()
        head = Track(title="a", query="q")
        for _ in range(5):
            gp._arm(head)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertEqual(gp.armed_calls, player.ARM_ATTEMPTS)


class SmallFixesTests(unittest.TestCase):
    def test_ffmpeg_stderr_target_is_a_real_file(self):
        """discord.py copies an int stderr (subprocess.DEVNULL) into it and fails with
        "Write error ..."; a file object with a fileno is handed to the process directly."""
        self.assertIsInstance(player.DEVNULL.fileno(), int)
        self.assertIs(radio.DEVNULL, player.DEVNULL)

    def test_the_radio_stream_gets_the_file_as_stderr_and_no_reader_thread(self):
        with mock.patch.object(player.discord.player.subprocess, "Popen") as popen:
            audio = radio.RadioAudio("http://station/stream", bitrate=96)
        self.assertIs(popen.call_args.kwargs["stderr"], player.DEVNULL)  # not subprocess.PIPE
        self.assertIsNone(audio._pipe_reader_thread)
        audio._process = player.discord.player.MISSING  # nothing to stop

    def test_ffmpeg_writes_a_page_per_packet(self):
        self.assertIn("-page_duration 20000", filters_mod.audio_options(NO_FILTERS))
        self.assertIn("-page_duration 20000", filters_mod.audio_options(NO_FILTERS.with_(bass=4)))
        self.assertIn("-af", filters_mod.audio_options(NO_FILTERS.with_(bass=4)))

    def test_prebuffer_is_about_half_a_second(self):
        self.assertEqual(player.PREBUFFER_PACKETS * player.FRAME_SECONDS, 0.5)

    def test_threads_exist_only_while_a_source_lives(self):
        before = threading.active_count()
        audio = player.WebmAudio(io.BytesIO(build_webm()), seekable=True)
        audio.prebuffer()
        audio.cleanup()
        self.assertEqual(threading.active_count(), before)


if __name__ == "__main__":
    unittest.main()
