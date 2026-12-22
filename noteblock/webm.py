"""A small WebM/Opus demuxer: the Opus packets of a ``.webm`` file or stream, without FFmpeg.

YouTube serves its best audio as Opus in WebM, which the voice connection can send as it is: all
FFmpeg did with it ("copy" mode) was to move the packets into an Ogg container. Starting FFmpeg
costs about a second on the phone host (more with a seek), the packets can be read in Python in
milliseconds, so this is what makes starting, seeking, restarting and going back instant.

Only what such files use is supported: Opus packets of 20 ms (one frame each, without lacing) in
a track of a known-size Segment/Cluster layout. Anything else raises :class:`Unsupported` while
the file is opened, and the caller falls back to FFmpeg.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import BinaryIO, Protocol

# EBML element ids (with their length marker bits, as they are written in the file)
_EBML, _SEGMENT = 0x1A45DFA3, 0x18538067
_INFO, _TRACKS, _CLUSTER = 0x1549A966, 0x1654AE6B, 0x1F43B675
_TIMECODE_SCALE, _TRACK_ENTRY = 0x2AD7B1, 0xAE
_TRACK_NUMBER, _TRACK_TYPE, _CODEC_ID = 0xD7, 0x83, 0x86
_CLUSTER_TIMECODE, _SIMPLE_BLOCK, _BLOCK_GROUP, _BLOCK = 0xE7, 0xA3, 0xA0, 0xA1

_AUDIO = 2  # TrackType
_MAX_HEADER_ELEMENT = 4 * 1024 * 1024  # Info/Tracks bigger than this are not what we expect
_UNKNOWN = -1  # an element whose size is "unknown" (live streams)


class Unsupported(Exception):
    """The data isn't WebM/Opus in the shape this demuxer handles (FFmpeg can still play it)."""


class _Source(Protocol):
    def read(self, size: int, /) -> bytes: ...


def single_20ms_frame(toc: int) -> bool:
    """Whether an Opus packet with this TOC byte holds exactly one 20 ms frame."""
    if toc & 3:  # 1 frame per packet only (code 0)
        return False
    config = toc >> 3
    if config < 12:  # SILK-only: 10/20/40/60 ms
        return config % 4 == 1
    if config < 16:  # hybrid: 10/20 ms
        return config % 2 == 1
    return config % 4 == 3  # CELT-only: 2.5/5/10/20 ms


class _Input:
    """Buffered, counted reads over a file or a stream (``read`` may return fewer bytes)."""

    CHUNK = 64 * 1024

    def __init__(self, source: _Source, seekable: bool) -> None:
        self._f = source
        self.seekable = seekable
        self._buf = b""
        self._off = 0
        self.pos = 0  # offset of the next byte in the whole input

    def read(self, n: int) -> bytes:
        """Exactly ``n`` bytes, fewer only at the end of the input."""
        parts: list[bytes] = []
        need = n
        while need > 0:
            avail = len(self._buf) - self._off
            if not avail:
                chunk = self._f.read(self.CHUNK)
                if not chunk:
                    break
                self._buf, self._off, avail = chunk, 0, len(chunk)
            take = min(avail, need)
            parts.append(self._buf[self._off : self._off + take])
            self._off += take
            need -= take
        data = parts[0] if len(parts) == 1 else b"".join(parts)
        self.pos += len(data)
        return data

    def skip(self, n: int) -> None:
        if n <= len(self._buf) - self._off:
            self._off += n
            self.pos += n
        elif self.seekable:
            self.seek(self.pos + n)
        else:
            while n > 0:
                got = len(self.read(min(n, self.CHUNK)))
                if not got:
                    return
                n -= got

    def seek(self, pos: int) -> None:
        self._f.seek(pos)  # type: ignore[attr-defined]
        self._buf, self._off, self.pos = b"", 0, pos


def _vint(data: bytes, off: int = 0) -> tuple[int, int, bool]:
    """(value, length, all_ones) of the variable-length integer at ``data[off]``."""
    first = data[off]
    length, mask = 1, 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    if length > 8:
        raise Unsupported("invalid EBML number")
    chunk = data[off : off + length]
    if len(chunk) < length:
        raise EOFError
    value = first & (mask - 1)
    for b in chunk[1:]:
        value = (value << 8) | b
    return value, length, value == (1 << (7 * length)) - 1


def _children(data: bytes) -> Iterator[tuple[int, bytes]]:
    """(id, body) of every element in ``data`` (a master element's body)."""
    off = 0
    while off < len(data):
        first = data[off]
        id_len = 1
        while id_len <= 4 and not first & (0x80 >> (id_len - 1)):
            id_len += 1
        if id_len > 4 or off + id_len >= len(data):
            return
        element_id = int.from_bytes(data[off : off + id_len], "big")
        size, size_len, unknown = _vint(data, off + id_len)
        start = off + id_len + size_len
        if unknown:
            return
        yield element_id, data[start : start + size]
        off = start + size


def _uint(body: bytes) -> int:
    return int.from_bytes(body, "big")


class WebmOpus:
    """Reads Opus packets from WebM data (``source.read(n)``; ``seek`` too if ``seekable``).

    ``open(start)`` parses the headers, positions at ``start`` seconds (a seekable file hops over
    whole clusters, a stream reads through) and checks the first packet; then ``read()`` returns
    one packet per call and ``b""`` at the end. Not thread safe.
    """

    def __init__(self, source: _Source, *, seekable: bool = False) -> None:
        self._in = _Input(source, seekable)
        self._scale = 1_000_000  # nanoseconds per timecode tick
        self._track = 0
        self._first_cluster: tuple[int, int] | None = None  # (offset of its body, size)
        self._packets: Iterator[tuple[float, bytes]] = iter(())
        self._ahead: tuple[float, bytes] | None = None  # the packet already read by open()
        self._floor_ms = 0.0

    # -- element reading

    def _element(self) -> tuple[int, int] | None:
        """(id, size) of the next element, None at the end of the data."""
        inp = self._in
        head = inp.read(1)
        if not head:
            return None
        first = head[0]
        id_len = 1
        while id_len <= 4 and not first & (0x80 >> (id_len - 1)):
            id_len += 1
        if id_len > 4:
            raise Unsupported("invalid element id")
        raw = head + inp.read(id_len - 1)
        size_head = inp.read(1)
        if len(raw) < id_len or not size_head:
            return None
        s = size_head[0]
        size_len = 1
        while size_len <= 8 and not s & (0x80 >> (size_len - 1)):
            size_len += 1
        if size_len > 8:
            raise Unsupported("invalid element size")
        rest = inp.read(size_len - 1)
        if len(rest) < size_len - 1:
            return None
        size = s & ((0x80 >> (size_len - 1)) - 1)
        for b in rest:
            size = (size << 8) | b
        if size == (1 << (7 * size_len)) - 1:
            size = _UNKNOWN
        return int.from_bytes(raw, "big"), size

    # -- headers

    def open(self, start: float = 0.0) -> None:
        """Parse the headers and get ready to deliver packets from ``start`` seconds on."""
        try:
            self._read_headers()
            self._position(start)
            self._packets = self._blocks()
            self._floor_ms = max(start * 1000 - 9, 0.0)  # half a packet of slack
            self._ahead = self._next_from(self._packets)
        except EOFError:
            raise Unsupported("truncated file") from None
        if self._ahead is not None and not single_20ms_frame(self._ahead[1][0]):
            raise Unsupported("not 20 ms Opus packets")

    def _next_from(self, packets: Iterator[tuple[float, bytes]]) -> tuple[float, bytes] | None:
        for ms, frame in packets:
            if ms >= self._floor_ms and frame:
                return ms, frame
        return None

    def _read_headers(self) -> None:
        head = self._element()
        if head is None or head[0] != _EBML:
            raise Unsupported("not an EBML file")
        self._in.skip(head[1])
        segment = self._element()
        if segment is None or segment[0] != _SEGMENT:
            raise Unsupported("no segment")
        while True:
            element = self._element()
            if element is None:
                raise Unsupported("no audio data")
            element_id, size = element
            if element_id == _CLUSTER:
                if size == _UNKNOWN:
                    raise Unsupported("cluster of unknown size")
                if not self._track:
                    raise Unsupported("no Opus track before the first cluster")
                self._first_cluster = (self._in.pos, size)
                return
            if size == _UNKNOWN:
                raise Unsupported("element of unknown size")
            if element_id in (_INFO, _TRACKS) and size <= _MAX_HEADER_ELEMENT:
                body = self._in.read(size)
                if len(body) < size:
                    raise EOFError
                if element_id == _INFO:
                    self._parse_info(body)
                else:
                    self._parse_tracks(body)
            else:
                self._in.skip(size)

    def _parse_info(self, body: bytes) -> None:
        for element_id, data in _children(body):
            if element_id == _TIMECODE_SCALE and data:
                self._scale = _uint(data) or self._scale

    def _parse_tracks(self, body: bytes) -> None:
        for element_id, entry in _children(body):
            if element_id != _TRACK_ENTRY:
                continue
            number = kind = 0
            codec = b""
            for child_id, data in _children(entry):
                if child_id == _TRACK_NUMBER:
                    number = _uint(data)
                elif child_id == _TRACK_TYPE:
                    kind = _uint(data)
                elif child_id == _CODEC_ID:
                    codec = data
            if kind == _AUDIO and codec == b"A_OPUS" and number and not self._track:
                self._track = number

    # -- positioning

    def _position(self, start: float) -> None:
        """Move to the cluster that holds second ``start`` (files only; a stream reads through)."""
        inp = self._in
        assert self._first_cluster is not None
        body, size = self._first_cluster
        if not (start > 0 and inp.seekable):
            return  # the first cluster is where the reading goes on
        target = start * 1000
        best = body
        end = body + size
        while True:
            # the cluster at ``best`` starts with its Timecode: where does the next one begin?
            inp.seek(end)
            nxt = None
            while True:
                element = self._element()
                if element is None:
                    break
                element_id, esize = element
                if esize == _UNKNOWN:
                    break
                if element_id == _CLUSTER:
                    nxt = (inp.pos, esize)
                    break
                inp.skip(esize)
            if nxt is None:
                break
            ms = self._cluster_ms(nxt[0])
            if ms is None or ms > target:
                break
            best, end = nxt[0], nxt[0] + nxt[1]
        inp.seek(best)
        self._first_cluster = (best, end - best)

    def _cluster_ms(self, body: int) -> float | None:
        """Start time (ms) of the cluster whose body begins at ``body``."""
        self._in.seek(body)
        element = self._element()
        if element is None or element[0] != _CLUSTER_TIMECODE or element[1] < 0:
            return None
        return _uint(self._in.read(element[1])) * self._scale / 1_000_000

    # -- packets

    def _blocks(self) -> Iterator[tuple[float, bytes]]:
        """(time in ms, Opus packet) of every block from the first cluster to the end."""
        inp = self._in
        assert self._first_cluster is not None
        body, size = self._first_cluster
        if inp.pos != body:
            inp.seek(body)
        while True:
            end = body + size
            cluster_ms = 0.0
            while inp.pos < end:
                element = self._element()
                if element is None:
                    return
                element_id, esize = element
                if esize == _UNKNOWN:
                    raise Unsupported("block of unknown size")
                if element_id == _CLUSTER_TIMECODE:
                    cluster_ms = _uint(inp.read(esize)) * self._scale / 1_000_000
                elif element_id in (_SIMPLE_BLOCK, _BLOCK_GROUP):
                    data = inp.read(esize)
                    if len(data) < esize:
                        return
                    if element_id == _BLOCK_GROUP:
                        data = next((d for i, d in _children(data) if i == _BLOCK), b"")
                    packet = self._packet(data, cluster_ms)
                    if packet is not None:
                        yield packet
                else:
                    inp.skip(esize)
            while True:  # the next cluster (other top-level elements are skipped)
                element = self._element()
                if element is None:
                    return
                element_id, esize = element
                if esize == _UNKNOWN:
                    raise Unsupported("element of unknown size")
                if element_id == _CLUSTER:
                    body, size = inp.pos, esize
                    break
                inp.skip(esize)

    def _packet(self, data: bytes, cluster_ms: float) -> tuple[float, bytes] | None:
        if not data:
            return None
        number, length, _ = _vint(data)
        if number != self._track or len(data) < length + 3:
            return None
        relative = int.from_bytes(data[length : length + 2], "big", signed=True)
        if data[length + 2] & 0x06:
            raise Unsupported("laced blocks")
        ms = cluster_ms + relative * self._scale / 1_000_000
        return ms, data[length + 3 :]

    def read(self) -> bytes:
        """The next Opus packet, ``b""`` at the end."""
        ahead, self._ahead = self._ahead, None
        if ahead is not None:
            return ahead[1]
        try:
            found = self._next_from(self._packets)
        except EOFError:  # cut off in the middle of a block
            return b""
        return found[1] if found is not None else b""


def open_webm(source: BinaryIO, start: float = 0.0, *, seekable: bool = True) -> WebmOpus:
    """A :class:`WebmOpus` over ``source``, already opened at ``start`` seconds."""
    demux = WebmOpus(source, seekable=seekable)
    demux.open(start)
    return demux
