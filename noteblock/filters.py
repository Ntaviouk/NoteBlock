"""Audio filters as an FFmpeg ``-af`` chain: pure and reusable (tracks now, radio streams later).

A :class:`FilterSet` is an immutable bundle of settings. :meth:`FilterSet.chain` renders it,
:meth:`FilterSet.speed` says how many seconds of source audio one second of output carries (the
player needs it to keep the playback position in source time) and :func:`audio_options` builds
the FFmpeg output options for a source.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

SAMPLE_RATE = 48000  # what the voice connection (and Opus) runs at

BASS_RANGE = (0, 20)  # dB
TREBLE_RANGE = (0, 15)  # dB
NIGHTCORE_RANGE = (1.0, 1.5)  # rate factor: faster and higher pitched
VAPORWAVE_RANGE = (0.6, 1.0)  # rate factor: slower and lower pitched
TEMPO_RANGE = (0.5, 2.0)
PAN_RANGE = (0.0, 1.0)  # Hz of the rotating pan

_EPS = 0.005  # factors this close to 1.0 (or Hz to 0) mean "off"


def _num(value: float) -> str:
    """Short number for FFmpeg and labels: ``1.25``, ``2``."""
    return f"{value:.3f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class FilterSet:
    bass: int = 0  # dB of low-shelf boost
    treble: int = 0  # dB of high-shelf boost
    rate: float = 1.0  # speed AND pitch (> 1 nightcore, < 1 vaporwave)
    tempo: float = 1.0  # speed without pitch change
    pan_hz: float = 0.0  # rotating stereo panning ("8D"), 0 = off

    @property
    def active(self) -> bool:
        return bool(self.chain())

    @property
    def speed(self) -> float:
        """Seconds of source audio carried by one second of output."""
        return self.rate * self.tempo

    def with_(self, **changes: float) -> FilterSet:
        """A copy with ``changes`` applied; values that mean "off" are normalised to it."""
        new = replace(self, **changes)
        return replace(
            new,
            bass=max(int(new.bass), 0),
            treble=max(int(new.treble), 0),
            rate=1.0 if abs(new.rate - 1.0) < _EPS else round(new.rate, 3),
            tempo=1.0 if abs(new.tempo - 1.0) < _EPS else round(new.tempo, 3),
            pan_hz=0.0 if new.pan_hz < _EPS else round(new.pan_hz, 3),
        )

    def chain(self) -> str | None:
        """The ``-af`` value, or None when nothing is active (the audio stays untouched)."""
        parts: list[str] = []
        if self.rate != 1.0:
            # Resample first: asetrate reinterprets the samples, so it needs a known base rate.
            parts += [
                f"aresample={SAMPLE_RATE}",
                f"asetrate={round(SAMPLE_RATE * self.rate)}",
                f"aresample={SAMPLE_RATE}",
            ]
        if self.tempo != 1.0:
            # atempo accepts 0.5-2.0 per instance; chain for anything outside that.
            remaining = self.tempo
            while remaining > 2.0:
                parts.append("atempo=2.0")
                remaining /= 2.0
            while remaining < 0.5:
                parts.append("atempo=0.5")
                remaining /= 0.5
            parts.append(f"atempo={_num(remaining)}")
        if self.bass:
            parts.append(f"bass=g={self.bass}:f=110:w=0.6")
        if self.treble:
            parts.append(f"treble=g={self.treble}:f=4000:w=0.6")
        if self.pan_hz:
            # Full-depth sine tremolo, right channel half a period behind: the sound circles.
            parts += [
                "aformat=channel_layouts=stereo",
                f"apulsator=mode=sine:hz={_num(self.pan_hz)}:offset_r=0.5:amount=1",
            ]
        if self.bass or self.treble:
            parts.append("alimiter=limit=0.95:attack=5:release=50:level=0")  # boosts must not clip
        return ",".join(parts) or None

    def label(self) -> str | None:
        """Short text for the panel's FILTER line, None when nothing is active."""
        items = []
        if self.bass:
            items.append(f"bass+{self.bass}")
        if self.treble:
            items.append(f"treble+{self.treble}")
        if self.rate > 1.0:
            items.append(f"nightcore x{_num(self.rate)}")
        elif self.rate < 1.0:
            items.append(f"vaporwave x{_num(self.rate)}")
        if self.tempo != 1.0:
            items.append(f"speed x{_num(self.tempo)}")
        if self.pan_hz:
            items.append(f"8d {_num(self.pan_hz)}hz")
        return "  ".join(items) or None

    def describe(self) -> list[str]:
        """One line per active filter, for ``/filter show``."""
        lines = []
        if self.bass:
            lines.append(f"Bassboost: {self.bass} dB")
        if self.treble:
            lines.append(f"Treble: {self.treble} dB")
        if self.rate > 1.0:
            lines.append(f"Nightcore: x{_num(self.rate)}")
        elif self.rate < 1.0:
            lines.append(f"Vaporwave: x{_num(self.rate)}")
        if self.tempo != 1.0:
            lines.append(f"Speed: x{_num(self.tempo)}")
        if self.pan_hz:
            lines.append(f"8D: {_num(self.pan_hz)} Hz")
        return lines


NO_FILTERS = FilterSet()
OGG_PAGES = "-page_duration 20000"  # microseconds of audio per Ogg page


def audio_options(filters: FilterSet) -> str:
    """FFmpeg output options for a source: no video, plus ``-af`` when a filter is active.

    ``-page_duration`` makes the Ogg muxer write a page every packet instead of every second:
    otherwise the first audio only reaches the voice client a second after FFmpeg has it.
    """
    chain = filters.chain()
    return f"-vn -af {chain} {OGG_PAGES}" if chain else f"-vn {OGG_PAGES}"
