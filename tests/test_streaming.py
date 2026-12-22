"""Tests for noteblock.streaming (direct HTTP streaming) against a local range-capable server."""

import http.server
import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from noteblock import streaming

DATA = bytes(range(256)) * 4000  # ~1 MB


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "ok"  # "ok", "403", "noranges", "flaky"
    seen: list[str] = []
    flaked = False

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        cls = type(self)
        cls.seen.append(self.headers.get("Range", ""))
        if cls.mode == "slow_first":  # the first connection's first request is answered late
            cls.requests = getattr(cls, "requests", 0) + 1
            if cls.requests == 1:
                time.sleep(0.6)
        if self.path.startswith("/moved"):
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if cls.mode == "403_until" and time.time() < cls.until:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if cls.mode == "403_twice":
            cls.refusals = getattr(cls, "refusals", 0) + 1
        if cls.mode == "403" or (cls.mode == "403_twice" and cls.refusals <= 2):
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        if cls.mode == "noranges" or not rng:
            body = DATA
            self.send_response(200)
        else:
            start, _, end = rng.removeprefix("bytes=").partition("-")
            start, end = int(start), min(int(end), len(DATA) - 1)
            if start >= len(DATA):
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = DATA[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if cls.mode == "flaky" and not cls.flaked and rng and rng.startswith("bytes=0-"):
            cls.flaked = True  # cut the first response short once
            self.wfile.write(body[: len(body) // 2])
            self.close_connection = True
            return
        self.wfile.write(body)


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):  # clients close connections on purpose
        pass


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = QuietServer(("127.0.0.1", 0), Handler)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/file"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.mode, Handler.seen, Handler.flaked, Handler.refusals = "ok", [], False, 0

    @staticmethod
    def drain(stream):
        out = bytearray()
        while data := stream.read(8192):
            out += data
        return bytes(out)


class HttpStreamTest(ServerCase):
    def test_reads_everything_in_chunks(self):
        stream = streaming.HttpStream(self.url, chunk_size=300_000)
        self.assertEqual(self.drain(stream), DATA)
        self.assertIsNone(stream.error)
        self.assertEqual(len(Handler.seen), 4)  # ranges of at most chunk_size
        self.assertEqual(Handler.seen[0], "bytes=0-299999")

    def test_refusal_is_reported_not_raised(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url)
        self.assertEqual(self.drain(stream), b"")
        self.assertEqual(stream.error.status, 403)

    def test_server_without_ranges(self):
        Handler.mode = "noranges"
        stream = streaming.HttpStream(self.url, chunk_size=1000)
        self.assertEqual(self.drain(stream), DATA)
        self.assertEqual(len(Handler.seen), 1)

    def test_resumes_after_a_cut_connection(self):
        Handler.mode = "flaky"
        stream = streaming.HttpStream(self.url)
        self.assertEqual(self.drain(stream), DATA)
        self.assertIsNone(stream.error)

    def test_follows_redirects(self):
        stream = streaming.HttpStream(self.url.replace("/file", "/moved"))
        self.assertEqual(self.drain(stream), DATA)

    def test_waits_for_available_at_while_the_caller_is_free(self):
        stream = streaming.HttpStream(self.url, not_before=time.time() + 0.4)
        started = time.monotonic()
        stream.start()
        self.assertLess(time.monotonic() - started, 0.2)  # start() doesn't block
        self.assertEqual(self.drain(stream), DATA)
        self.assertGreaterEqual(time.monotonic() - started, 0.35)

    def test_close_wakes_a_blocked_reader(self):
        stream = streaming.HttpStream(self.url, not_before=time.time() + 30)
        stream.start()
        threading.Timer(0.2, stream.close).start()
        started = time.monotonic()
        self.assertEqual(stream.read(10), b"")
        self.assertLess(time.monotonic() - started, 3)

    def test_a_passing_403_is_retried(self):
        Handler.mode = "403_twice"
        stream = streaming.HttpStream(self.url)
        self.assertEqual(self.drain(stream), DATA)
        self.assertIsNone(stream.error)


class EagerTest(ServerCase):
    def first_byte(self, stream) -> float:
        began = time.monotonic()
        data = stream.read(1000, timeout=5)
        took = time.monotonic() - began
        self.assertEqual(data, DATA[:1000])
        stream.close()
        return took

    def test_an_eager_stream_does_not_wait_for_the_time_the_site_named(self):
        stream = streaming.HttpStream(self.url, not_before=time.time() + 1.0, eager=True)
        self.assertLess(self.first_byte(stream), 0.5)

    def test_a_patient_stream_still_waits(self):
        stream = streaming.HttpStream(self.url, not_before=time.time() + 0.4)
        self.assertGreater(self.first_byte(stream), 0.3)

    def test_a_refusal_before_that_time_waits_for_it_and_asks_again(self):
        Handler.mode, Handler.until = "403_until", time.time() + 0.6
        stream = streaming.HttpStream(self.url, not_before=time.time() + 0.7, eager=True)
        self.assertGreater(self.first_byte(stream), 0.5)
        self.assertIsNone(stream.error)
        self.assertEqual(Handler.seen[0], Handler.seen[1])

    def test_a_refusal_after_that_time_is_final(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url, not_before=time.time() - 1, eager=True)
        self.assertEqual(self.drain(stream), b"")
        self.assertEqual(stream.error.status, 403)

    def test_an_eager_refusal_is_reported_after_the_wait(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url, not_before=time.time() + 0.3, eager=True)
        began = time.monotonic()
        self.assertEqual(self.drain(stream), b"")
        self.assertEqual(stream.error.status, 403)
        self.assertGreater(time.monotonic() - began, 0.25)

    def test_closing_during_the_wait_ends_the_stream(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url, not_before=time.time() + 30, eager=True)
        stream.start()
        time.sleep(0.2)
        began = time.monotonic()
        stream.close()
        self.assertEqual(stream.read(10, timeout=2), b"")
        self.assertLess(time.monotonic() - began, 1.5)


class HedgeTest(ServerCase):
    def setUp(self):
        super().setUp()
        Handler.requests = 0
        Handler.mode = "slow_first"
        patch = mock.patch.object(streaming, "HEDGE_AFTER", 0.1)
        patch.start()
        self.addCleanup(patch.stop)

    def first_byte(self, **kwargs) -> float:
        stream = streaming.HttpStream(self.url, chunk_size=300_000, **kwargs)
        began = time.monotonic()
        data = stream.read(1000, timeout=5)
        took = time.monotonic() - began
        self.assertEqual(data, DATA[:1000])
        stream.close()
        return took

    def test_a_slow_first_answer_is_beaten_by_a_second_connection(self):
        self.assertLess(self.first_byte(hedge=True), 0.4)
        self.assertEqual(Handler.seen[:2], ["bytes=0-299999"] * 2)  # the same request, twice

    def test_without_hedging_the_slow_answer_is_waited_for(self):
        self.assertGreater(self.first_byte(), 0.5)
        self.assertEqual(Handler.requests, 1)

    def test_a_fast_answer_sends_no_second_request(self):
        Handler.mode = "ok"
        self.first_byte(hedge=True)
        self.assertEqual(Handler.seen[0], "bytes=0-299999")
        self.assertEqual(len(Handler.seen), 1)

    def test_the_whole_stream_is_intact_after_a_hedge(self):
        stream = streaming.HttpStream(self.url, chunk_size=300_000, hedge=True)
        self.assertEqual(self.drain(stream), DATA)
        self.assertIsNone(stream.error)

    def test_a_refusal_with_hedging_is_still_reported(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url, hedge=True)
        self.assertEqual(self.drain(stream), b"")
        self.assertEqual(stream.error.status, 403)

    def test_a_refused_connection_raises_the_error(self):
        stream = streaming.HttpStream(self.url, hedge=True)
        with (
            mock.patch.object(streaming.HttpStream, "_send", side_effect=OSError("refused")),
            mock.patch.object(streaming, "MAX_FAILURES", 1),
        ):
            self.assertEqual(self.drain(stream), b"")
        self.assertIsNotNone(stream.error)


class OpenTest(ServerCase):
    def test_refusal_is_raised_quickly(self):
        Handler.mode = "403"
        stream = streaming.HttpStream(self.url)
        started = time.monotonic()
        with self.assertRaises(streaming.StreamError) as caught:
            stream.open()
        self.assertEqual(caught.exception.status, 403)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(len(Handler.seen), 3)  # one request and two retries
        self.assertTrue(stream.closed)

    def test_a_passing_403_opens_within_the_budget(self):
        Handler.mode = "403_twice"
        stream = streaming.HttpStream(self.url)
        started = time.monotonic()
        stream.open()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(self.drain(stream), DATA)

    def test_open_succeeds_without_consuming_data(self):
        stream = streaming.HttpStream(self.url)
        stream.open()
        self.assertEqual(self.drain(stream), DATA)

    def test_direct_source_does_not_start_ffmpeg_for_a_refused_url(self):
        from unittest import mock

        from noteblock import player

        Handler.mode = "403"
        track = types.SimpleNamespace(info={"url": self.url, "protocol": "https"}, acodec="opus")
        started = time.monotonic()
        with mock.patch.object(player, "HttpAudio") as audio:
            with self.assertRaises(streaming.StreamError) as caught:
                player.direct_source(track, bitrate=96, start=0.0, filters=player.NO_FILTERS)
        audio.assert_not_called()
        self.assertEqual(caught.exception.status, 403)
        self.assertLess(time.monotonic() - started, 2.0)


class DownloadTest(ServerCase):
    def test_writes_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.part")
            n = streaming.download_to_file(
                streaming.HttpStream(self.url), path, threading.Event(), 30
            )
            self.assertEqual(n, len(DATA))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), DATA)

    def test_failure_raises(self):
        Handler.mode = "403"
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(streaming.StreamError):
                streaming.download_to_file(
                    streaming.HttpStream(self.url), os.path.join(d, "a"), threading.Event(), 30
                )

    def test_cancel(self):
        cancelled = threading.Event()
        cancelled.set()
        with tempfile.TemporaryDirectory() as d, self.assertRaises(InterruptedError):
            streaming.download_to_file(
                streaming.HttpStream(self.url), os.path.join(d, "a"), cancelled, 30
            )


class HelpersTest(unittest.TestCase):
    def test_direct_kind(self):
        self.assertEqual(streaming.direct_kind({"url": "u", "protocol": "https"}), "http")
        self.assertEqual(streaming.direct_kind({"url": "u", "protocol": "m3u8_native"}), "hls")
        self.assertIsNone(streaming.direct_kind({"url": "u", "protocol": "http_dash_segments"}))
        self.assertIsNone(streaming.direct_kind({"url": "u", "protocol": "https", "has_drm": True}))
        self.assertIsNone(streaming.direct_kind({"protocol": "https"}))
        self.assertIsNone(streaming.direct_kind(None))

    def test_start_delay(self):
        self.assertEqual(streaming.start_delay({"available_at": 110}, now=100), 10)
        self.assertEqual(streaming.start_delay({"available_at": 90}, now=100), 0)
        self.assertEqual(streaming.start_delay({}, now=100), 0)
        self.assertEqual(streaming.start_delay({"available_at": 10**9}, now=0), 120)

    def test_request_headers(self):
        info = {"http_headers": {"User-Agent": "x", "Accept-Encoding": "gzip"}, "cookies": "a=b"}
        self.assertEqual(streaming.request_headers(info), {"User-Agent": "x", "Cookie": "a=b"})


if __name__ == "__main__":
    unittest.main()
