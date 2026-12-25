"""Streaming a resolved audio URL in this process, without starting a yt-dlp download process.

Starting ``python -m yt_dlp`` costs seconds on a phone (a new interpreter plus the yt-dlp import),
but the extraction has already produced everything a download needs: the direct stream URL and
the HTTP headers. :class:`HttpStream` fetches such a URL in ranged chunks (YouTube throttles
larger requests) on a worker thread and hands the bytes to FFmpeg's stdin or to a file. HLS
playlists (SoundCloud) need no download step at all: FFmpeg reads the playlist URL itself.
Anything else, and every failure, is left to the yt-dlp process (see ``player.py``/``cache.py``).
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import logging
import queue
import re
import shlex
import socket
import ssl
import threading
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit

import certifi

log = logging.getLogger(__name__)

CHUNK_SIZE = 10 * 1024 * 1024  # YouTube slows down or refuses ranges much larger than this
BLOCK_SIZE = 64 * 1024  # bytes handed from the network thread to the reader at a time
QUEUE_BLOCKS = 32  # blocks (2 MB) the network thread may run ahead of the reader
SOCKET_TIMEOUT = 15.0
MAX_FAILURES = 3  # consecutive failed requests before a stream gives up
REFUSED_DELAYS = (0.2, 0.5)  # pauses before the retries of an HTTP 401/403; then it is believed
REFUSED_BUDGET = 1.5  # seconds after the first refusal in which those retries must be over
# A refusal before "available_at" usually ends long before it (phone host: the default client's
# URLs are served 0.2-0.8 s after the lookup, the site names 3-4 s), so ask again in these steps
# (the last one repeats) until that time.
EARLY_POLLS = (0.2, 0.25, 0.25, 0.3, 0.5, 0.5, 1.0)
OPEN_TIMEOUT = 15.0  # seconds open() waits for the first response
MAX_REDIRECTS = 3
MAX_START_WAIT = 120.0  # never wait longer than this for "available_at"
HEDGE_AFTER = 0.4  # seconds without a response to the first request before a second one is sent

_CONTENT_RANGE_RE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")
# Headers that are set per request (or must not be forwarded to a raw byte stream).
_DROPPED_HEADERS = frozenset({"host", "range", "accept-encoding", "connection"})


class StreamError(Exception):
    """The stream can't be read; ``status`` is the HTTP status when the server refused."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def direct_kind(info: dict | None) -> str | None:
    """How ``info`` can be played without yt-dlp: ``"http"`` (a plain file), ``"hls"``, or None."""
    if not info or not info.get("url") or info.get("has_drm"):
        return None
    if info.get("requested_formats") or info.get("fragments"):
        return None
    protocol = str(info.get("protocol") or "")
    if protocol in ("http", "https"):
        return "http"
    if protocol.startswith("m3u8"):
        return "hls"
    return None


def request_headers(info: dict) -> dict[str, str]:
    """The HTTP headers to fetch ``info["url"]`` with (those yt-dlp would send)."""
    headers = {
        str(k): str(v)
        for k, v in (info.get("http_headers") or {}).items()
        if str(k).lower() not in _DROPPED_HEADERS
    }
    if cookies := info.get("cookies"):
        headers["Cookie"] = str(cookies)
    return headers


def start_delay(info: dict, now: float | None = None) -> float:
    """Seconds until the format may be downloaded (yt-dlp's "Sleeping N seconds as required by
    the site"); YouTube sets ``available_at`` a little ahead when the video starts with an ad."""
    try:
        available_at = float(info.get("available_at") or 0)
    except (TypeError, ValueError):
        return 0.0
    now = time.time() if now is None else now
    return min(max(available_at - now, 0.0), MAX_START_WAIT)


def ffmpeg_header_options(headers: dict[str, str]) -> str:
    """FFmpeg input options that send ``headers`` (for HLS playlists and their segments)."""
    block = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    return f"-headers {shlex.quote(block)}" if block else ""


@functools.cache
def _ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


class HttpStream:
    """A blocking, file-like view of an HTTP resource that is fetched ahead on a thread.

    ``read(n)`` returns up to ``n`` bytes and ``b""`` at the end *or* on failure: check ``error``
    afterwards (discord.py's pipe writer doesn't tolerate a ``read`` that raises). The fetching
    starts in :meth:`start` (``read`` calls it too), waits until ``not_before`` (a Unix time) and
    reads the resource in ``chunk_size`` ranges; transient errors resume from the last byte.
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        not_before: float = 0.0,
        chunk_size: int = CHUNK_SIZE,
        size: int | None = None,
        hedge: bool = False,
        eager: bool = False,
        on_refused: Callable[[], None] | None = None,
    ) -> None:
        self.url = url
        # Playback only: when the first request gets no answer for HEDGE_AFTER seconds, a second
        # connection asks too and the faster one wins. Responses are normally there in ~20 ms
        # (phone host, YouTube); now and then one takes 0.5 s or more, which is what the listener
        # of a track that is about to start would wait for.
        self.hedge = hedge
        # ``eager``: ask at once instead of waiting for ``not_before``, and while the answer is a
        # refusal ask again until that time (EARLY_POLLS). YouTube's "available_at" (yt-dlp
        # sleeps for it) is up to ~4 s ahead, but on the phone host the data was served and
        # identical at once or well before it (checked byte for byte).
        self.eager = eager
        self.on_refused = on_refused  # called once, on the network thread, at the first 401/403
        self.waited = 0.0  # seconds spent waiting because the server refused before not_before
        self.headers = dict(headers or {})
        self.not_before = not_before
        self.chunk_size = chunk_size
        self.total = size  # exact length in bytes once known
        self.error: StreamError | None = None
        self.received = 0
        self.first_byte_at: float | None = None  # time.monotonic() of the first byte
        self._pos = 0
        self._queue: queue.Queue[bytes | None] = queue.Queue(QUEUE_BLOCKS)
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._left = b""
        self._eof = False
        self._conn: http.client.HTTPConnection | None = None
        self._opened = threading.Event()  # first response accepted, or the stream failed/ended

    # ------------------------------------------------------------------ consumer side

    def start(self) -> None:
        """Begin fetching in the background (idempotent)."""
        if self._thread is None and not self._cancel.is_set():
            self._thread = threading.Thread(
                target=self._run, daemon=True, name=f"noteblock-http:{id(self):#x}"
            )
            self._thread.start()

    def open(self, timeout: float = OPEN_TIMEOUT) -> None:
        """Start fetching and wait until the first response is accepted (status 2xx).

        Raises ``StreamError`` as soon as the server refuses (after the short 403 retries) or the
        request fails, and ``TimeoutError`` if nothing arrived within ``timeout``. The stream is
        closed when it raises. Blocking: run it off the event loop.
        """
        self.start()
        if not self._opened.wait(timeout):
            self.close()
            raise TimeoutError("no response")
        if self.error is not None:
            self.close()
            raise self.error

    def read(self, size: int = BLOCK_SIZE, timeout: float | None = None) -> bytes:
        """Up to ``size`` bytes; ``b""`` at the end or on failure. With ``timeout`` raises
        ``TimeoutError`` instead of waiting longer than that for data."""
        self.start()
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._left:
            if self._eof:
                return b""
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                if self._cancel.is_set():
                    return b""
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError from None
                continue
            if item is None:
                self._eof = True
                return b""
            self._left = item
        data, self._left = self._left[:size], self._left[size:]
        return data

    def close(self) -> None:
        """Stop fetching and wake a blocked ``read``; safe from any thread."""
        self._cancel.set()
        self._drop_connection()
        with contextlib.suppress(queue.Empty):
            while True:
                self._queue.get_nowait()

    @property
    def closed(self) -> bool:
        return self._cancel.is_set()

    # ------------------------------------------------------------------ network thread

    def _put(self, item: bytes | None) -> bool:
        while not self._cancel.is_set():
            try:
                self._queue.put(item, timeout=0.25)
                return True
            except queue.Full:
                continue
        return False

    def _run(self) -> None:
        try:
            delay = self.not_before - time.time()
            if not self.eager and delay > 0 and self._cancel.wait(min(delay, MAX_START_WAIT)):
                return
            self._fetch_all()
        except StreamError as e:
            self.error = e
        except Exception as e:  # never leave a reader waiting for a thread that died
            self.error = StreamError(f"{type(e).__name__}: {e}")
        finally:
            self._opened.set()
            self._drop_connection()
            self._put(None)

    def _fetch_all(self) -> None:
        failures = 0
        refusals = 0
        refused_since = 0.0
        redirects = 0
        early = 0
        while not self._cancel.is_set():
            if self.total is not None and self._pos >= self.total:
                return
            end = self._pos + self.chunk_size - 1
            if self.total is not None:
                end = min(end, self.total - 1)
            try:
                done = self._fetch_range(self._pos, end)
            except _Redirect as r:
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise StreamError("too many redirects") from None
                self.url = urljoin(self.url, r.location)
                self._drop_connection()
                continue
            except StreamError as e:
                # googlevideo now and then answers 403 to a request that works a moment later
                if e.status not in (401, 403) or self._cancel.is_set():
                    raise
                if (callback := self.on_refused) is not None:
                    self.on_refused = None
                    with contextlib.suppress(Exception):  # only a head start for the caller
                        callback()
                remaining = min(self.not_before - time.time(), MAX_START_WAIT)
                if self.eager and remaining > 0:
                    # refused before the time the site named: ask again, it may serve earlier
                    self._drop_connection()
                    pause = min(EARLY_POLLS[min(early, len(EARLY_POLLS) - 1)], remaining)
                    early += 1
                    if self._cancel.wait(pause):
                        return
                    self.waited += pause
                    continue
                now = time.monotonic()
                refused_since = refused_since or now
                if refusals >= len(REFUSED_DELAYS) or now - refused_since > REFUSED_BUDGET:
                    raise
                delay = REFUSED_DELAYS[refusals]
                refusals += 1
                log.debug("HTTP %s at byte %d; asking again", e.status, self._pos)
                self._drop_connection()
                self._cancel.wait(delay)
                continue
            except (OSError, http.client.HTTPException) as e:
                if self._cancel.is_set():
                    return
                failures += 1
                if failures >= MAX_FAILURES:
                    raise StreamError(f"{type(e).__name__}: {e}") from e
                log.debug("Stream hiccup at byte %d (%s); resuming", self._pos, e)
                self._drop_connection()
                self._cancel.wait(0.3 * failures)
                continue
            failures = refusals = 0
            refused_since = 0.0
            if done:
                break
        else:
            return
        if self._cancel.is_set():  # closed by the consumer: not a failure
            return
        if self.total is not None and self._pos < self.total:
            raise StreamError(f"stream ended at byte {self._pos} of {self.total}")

    def _new_connection(self) -> http.client.HTTPConnection:
        parts = urlsplit(self.url)
        if parts.scheme == "https":
            return http.client.HTTPSConnection(
                parts.hostname,
                parts.port,
                timeout=SOCKET_TIMEOUT,
                context=_ssl_context(),
                source_address=("0.0.0.0", 0),  # IPv4, like the extraction (URLs are IP-bound)
            )
        if parts.scheme == "http":
            return http.client.HTTPConnection(
                parts.hostname,
                parts.port,
                timeout=SOCKET_TIMEOUT,
                source_address=("0.0.0.0", 0),
            )
        raise StreamError(f"unsupported URL scheme {parts.scheme!r}")

    def _connect(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = self._new_connection()
        return self._conn

    @staticmethod
    def _close_connection(conn: http.client.HTTPConnection) -> None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)  # wakes a recv blocked in the network thread
        with contextlib.suppress(Exception):
            conn.close()

    def _drop_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            self._close_connection(conn)

    def _send(
        self, conn: http.client.HTTPConnection, start: int, end: int
    ) -> http.client.HTTPResponse:
        parts = urlsplit(self.url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        headers = {**self.headers, "Accept-Encoding": "identity", "Range": f"bytes={start}-{end}"}
        conn.request("GET", target, headers=headers)
        return conn.getresponse()

    def _hedged_response(self, start: int, end: int) -> http.client.HTTPResponse:
        """The response to the first request: sent on the main connection, and on a second one
        too if the answer takes longer than HEDGE_AFTER. The first to answer wins."""
        answers: queue.Queue = queue.Queue()
        connections = [self._connect()]
        losers: list[http.client.HTTPConnection] = []

        def attempt(conn: http.client.HTTPConnection) -> None:
            try:
                answers.put((conn, self._send(conn, start, end), None))
            except Exception as e:
                answers.put((conn, None, e))
            if conn in losers:  # it lost while it was still connecting: close what it opened
                self._close_connection(conn)

        def spawn(conn: http.client.HTTPConnection) -> None:
            threading.Thread(
                target=attempt, args=(conn,), daemon=True, name="noteblock-hedge"
            ).start()

        spawn(connections[0])
        begun = time.monotonic()
        pending, error = 1, None
        while pending:
            try:
                conn, resp, failure = answers.get(timeout=0.05)
            except queue.Empty:
                if self._cancel.is_set():
                    break
                if len(connections) == 1 and time.monotonic() - begun >= HEDGE_AFTER:
                    log.debug("No answer after %.1fs; asking on a second connection", HEDGE_AFTER)
                    connections.append(self._new_connection())
                    spawn(connections[1])
                    pending += 1
                continue
            pending -= 1
            if failure is None:
                losers.extend(c for c in connections if c is not conn)
                for other in losers:  # the slower one: closed, its thread ends with an error
                    threading.Thread(target=self._close_connection, args=(other,)).start()
                self._conn = conn
                return resp
            error = error or failure
        for conn in connections:
            self._close_connection(conn)
        raise error or OSError("closed")

    def _fetch_range(self, start: int, end: int) -> bool:
        """Fetch bytes ``start``-``end`` into the queue; True when the resource is complete."""
        if self.hedge and self.received == 0 and start == 0 and self._conn is None:
            resp = self._hedged_response(start, end)  # the very first request of a stream
        else:
            resp = self._send(self._connect(), start, end)
        status = resp.status
        if status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
            location = resp.getheader("Location")
            resp.read()
            raise _Redirect(location)
        if status == 416:  # asked for bytes past the end
            resp.read()
            if self.total is None:
                self.total = start
            return True
        if status >= 500:
            resp.read()
            raise OSError(f"HTTP {status}")
        if status not in (200, 206):
            resp.read()
            raise StreamError(f"HTTP {status}", status)
        self._opened.set()  # a usable response: open() may return, the body follows
        whole = status == 200  # the server ignored the Range header
        if whole:
            if start:
                raise StreamError("the server doesn't support ranges")
            length = resp.getheader("Content-Length")
            if length and length.isdigit():
                self.total = int(length)
        else:
            m = _CONTENT_RANGE_RE.match(resp.getheader("Content-Range") or "")
            if m is None or int(m.group(1)) != start:
                raise StreamError("unexpected Content-Range")
            if m.group(3) != "*":
                self.total = int(m.group(3))
        while True:
            block = resp.read1(BLOCK_SIZE)
            if not block:
                break
            if self.first_byte_at is None:
                self.first_byte_at = time.monotonic()
            if not self._put(block):
                return True
            self._pos += len(block)
            self.received += len(block)
        if resp.length:  # fewer bytes than announced: resume from where it stopped
            raise http.client.IncompleteRead(b"", resp.length)
        if whole:
            self.total = self._pos
            return True
        return self.total is None and self._pos <= start  # an empty range means the end


class _Redirect(Exception):
    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def download_to_file(
    stream: HttpStream, path: str, cancelled: threading.Event, timeout: float
) -> int:
    """Write ``stream`` to ``path``; the number of bytes. Raises ``StreamError`` if it failed or
    ended early, ``TimeoutError`` after ``timeout`` seconds and ``InterruptedError`` if
    ``cancelled`` is set. The stream is closed afterwards."""
    deadline = time.monotonic() + timeout
    written = 0
    try:
        stream.start()
        with open(path, "wb") as f:
            while True:
                if cancelled.is_set():
                    raise InterruptedError
                if time.monotonic() > deadline:
                    raise TimeoutError
                try:
                    data = stream.read(1 << 20, timeout=0.25)
                except TimeoutError:
                    continue
                if not data:
                    break
                f.write(data)
                written += len(data)
        if stream.error is not None:
            raise stream.error
        if stream.total is not None and written != stream.total:
            raise StreamError(f"got {written} of {stream.total} bytes")
        if not written:
            raise StreamError("no data")
        return written
    finally:
        stream.close()
