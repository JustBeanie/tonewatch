"""Per-tone-set sequence matching with early pre-alerts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tonewatch.config.models import ToneSet, ToneSpec
    from tonewatch.dsp.segmenter import SegmenterUpdate, ToneSegment


@dataclass(slots=True)
class Detection:
    """One tone-set detection, emitted at the earliest valid time."""

    toneset_id: str
    detected_at_s: float
    segments: tuple[ToneSegment, ...]
    early: bool


class Matcher:
    """Match completed or still-open segments against configured tone sets.

    Each feed costs time proportional to what changed, not to uptime:

    - Only segments named in the update are tried as a final tone. A closed segment never
      changes, its predecessors closed before it, and a tone set's last detection time never
      moves backwards, so a segment that failed once would fail every later check too.
    - A segment is dropped once no current or future sequence can reach back to it.
    """

    def __init__(self, tonesets: list[ToneSet] | tuple[ToneSet, ...]) -> None:
        self.tonesets = tuple(tonesets)
        enabled = [toneset for toneset in self.tonesets if toneset.enabled]
        self._finals = tuple(
            (toneset, spec.freq_hz, spec.freq_hz * spec.tol_pct / 100, spec.min_s)
            for toneset in enabled
            for spec in (toneset.sequence[-1],)
        )
        self._max_gap_s = max((toneset.max_gap_s for toneset in enabled), default=0.0)
        self._max_links = max((len(toneset.sequence) - 1 for toneset in enabled), default=0)
        self._segments: dict[float, ToneSegment] = {}
        self._emitted: set[tuple[str, float]] = set()
        self._last_detected: dict[str, float] = {}
        # Detections whose final tone is still sounding, with the final tone's max_s.
        self._sounding: list[tuple[Detection, float | None]] = []

    @staticmethod
    def _key(segment: ToneSegment) -> float:
        return round(segment.start_s, 6)

    @staticmethod
    def _matches(segment: ToneSegment, spec: ToneSpec) -> bool:
        return abs(segment.freq_hz - spec.freq_hz) <= spec.freq_hz * spec.tol_pct / 100

    @staticmethod
    def _in_duration(segment: ToneSegment, spec: ToneSpec) -> bool:
        epsilon = 1e-6
        return segment.duration_s + epsilon >= spec.min_s and (
            spec.max_s is None or segment.duration_s <= spec.max_s + epsilon
        )

    def _cooldown_allows(self, toneset: ToneSet, detected_at_s: float) -> bool:
        previous = self._last_detected.get(toneset.id)
        return previous is None or detected_at_s - previous >= toneset.cooldown_s

    @staticmethod
    def _excess(segment: ToneSegment, max_s: float | None) -> float:
        return max(0.0, segment.duration_s - max_s) if max_s else 0.0

    def _emit(
        self, toneset: ToneSet, detected_at_s: float, segments: tuple[ToneSegment, ...]
    ) -> Detection:
        self._last_detected[toneset.id] = detected_at_s
        return Detection(toneset.id, detected_at_s, segments, early=True)

    def _update_sounding(self) -> None:
        """Refresh the excess of detections whose final tone may have grown."""
        for detection, max_s in self._sounding:
            final = detection.segments[-1]
            final.excess_s = self._excess(final, max_s)

    def _forget_unreachable(self, ordered: list[ToneSegment]) -> None:
        """Drop segments that no current or future final tone can chain back to.

        Every later final starts no earlier than the newest segment, and each link of a
        sequence reaches back at most the largest configured gap before the tone after it.
        """
        oldest = len(ordered) - 1
        for _ in range(self._max_links):
            reach_from = ordered[oldest].start_s
            previous = oldest
            while oldest and reach_from - ordered[oldest - 1].end_s <= self._max_gap_s:
                oldest -= 1
            if oldest == previous:
                break
        if oldest <= 0:
            return
        for segment in ordered[:oldest]:
            del self._segments[self._key(segment)]
        self._emitted = {item for item in self._emitted if item[1] in self._segments}

    def _find_chain(
        self, ordered: list[ToneSegment], toneset: ToneSet, final: ToneSegment
    ) -> tuple[ToneSegment, ...] | None:
        """Find the nearest valid predecessor for every tone in the sequence."""
        chain = [final]
        cursor = final
        for spec in reversed(toneset.sequence[:-1]):
            candidates = [
                segment
                for segment in ordered
                if segment.end_s <= cursor.start_s
                and self._matches(segment, spec)
                and self._in_duration(segment, spec)
                and 0 <= cursor.start_s - segment.end_s <= toneset.max_gap_s
            ]
            if not candidates:
                return None
            cursor = candidates[-1]
            chain.append(cursor)
        return tuple(reversed(chain))

    def feed(self, update: SegmenterUpdate) -> list[Detection]:
        """Consume segment updates and emit only newly valid detections."""
        changed = {
            self._key(segment): segment
            for segment in (*update.opened, *update.extended, *update.closed)
        }
        if not changed:
            return []
        self._segments.update(changed)
        ordered = sorted(self._segments.values(), key=lambda segment: segment.start_s)
        finals = sorted(changed.items(), key=lambda item: item[1].start_s)
        new_detections: list[Detection] = []
        new_specs: list[list[ToneSpec]] = []
        for toneset, freq_hz, tolerance_hz, min_s in self._finals:
            for key, final in finals:
                if abs(final.freq_hz - freq_hz) > tolerance_hz:
                    continue
                if final.duration_s + 1e-6 < min_s or (toneset.id, key) in self._emitted:
                    continue
                segments = self._find_chain(ordered, toneset, final)
                if segments is None:
                    continue
                detected_at = final.start_s + min_s
                if self._cooldown_allows(toneset, detected_at):
                    new_detections.append(self._emit(toneset, detected_at, segments))
                    new_specs.append(toneset.sequence)
                    self._emitted.add((toneset.id, key))
        self._update_sounding()
        for detection, specs in zip(new_detections, new_specs, strict=True):
            for segment, spec in zip(detection.segments, specs, strict=True):
                segment.excess_s = self._excess(segment, spec.max_s)
            self._sounding.append((detection, specs[-1].max_s))
        # Only the newest segment can still be open, and so still grow.
        newest = ordered[-1]
        self._sounding = [
            item for item in self._sounding if not newest.closed and item[0].segments[-1] is newest
        ]
        self._forget_unreachable(ordered)
        return new_detections
