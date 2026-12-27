"""The matcher forgets old segments without changing a single detection."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hypothesis import given, settings
from hypothesis import strategies as st

from tonewatch.config.models import ToneSet
from tonewatch.dsp.matcher import Detection, Matcher
from tonewatch.dsp.segmenter import Segmenter, SegmenterUpdate, ToneSegment
from tonewatch.dsp.spectrum import SpectrumFrame

if TYPE_CHECKING:
    from tonewatch.config.models import ToneSpec

HOP_S = 0.1
WINDOW_S = 0.256
FREQUENCIES = (400.0, 404.0, 600.0, 1000.0)


class _FullHistoryMatcher:
    """Reference: recheck every segment ever heard, for every tone set, on every feed."""

    def __init__(self, tonesets: list[ToneSet]) -> None:
        self.tonesets = tonesets
        self.segments: dict[float, ToneSegment] = {}
        self.emitted: set[tuple[str, float]] = set()
        self.last: dict[str, float] = {}
        self.detections: list[tuple[Detection, ToneSet]] = []

    @staticmethod
    def _fits(segment: ToneSegment, spec: ToneSpec) -> bool:
        return abs(segment.freq_hz - spec.freq_hz) <= spec.freq_hz * spec.tol_pct / 100

    def _chain(self, toneset: ToneSet, final: ToneSegment) -> tuple[ToneSegment, ...] | None:
        chain = [final]
        for spec in reversed(toneset.sequence[:-1]):
            candidates = [
                segment
                for _, segment in sorted(self.segments.items())
                if self._fits(segment, spec)
                and segment.duration_s + 1e-6 >= spec.min_s
                and (spec.max_s is None or segment.duration_s <= spec.max_s + 1e-6)
                and 0 <= chain[0].start_s - segment.end_s <= toneset.max_gap_s
            ]
            if not candidates:
                return None
            chain.insert(0, candidates[-1])
        return tuple(chain)

    def feed(self, update: SegmenterUpdate) -> None:
        for segment in (*update.opened, *update.extended, *update.closed):
            self.segments[round(segment.start_s, 6)] = segment
        for toneset in self.tonesets:
            spec = toneset.sequence[-1]
            for key, final in sorted(self.segments.items()):
                if (toneset.id, key) in self.emitted or not self._fits(final, spec):
                    continue
                chain = self._chain(toneset, final)
                if final.duration_s + 1e-6 < spec.min_s or chain is None:
                    continue
                at = final.start_s + spec.min_s
                if toneset.id in self.last and at - self.last[toneset.id] < toneset.cooldown_s:
                    continue
                self.last[toneset.id] = at
                self.emitted.add((toneset.id, key))
                self.detections.append((Detection(toneset.id, at, chain, early=True), toneset))
        for detection, toneset in self.detections:
            for segment, item in zip(detection.segments, toneset.sequence, strict=True):
                segment.excess_s = max(0.0, segment.duration_s - item.max_s) if item.max_s else 0.0


def _frames(runs: list[tuple[float | None, int]]) -> list[SpectrumFrame]:
    frames: list[SpectrumFrame] = []
    for freq_hz, count in runs:
        for _ in range(count):
            at = WINDOW_S + len(frames) * HOP_S
            frames.append(SpectrumFrame(at, freq_hz or 0.0, -10, 0.9, freq_hz is not None))
    return frames


@st.composite
def _toneset_lists(draw: st.DrawFn) -> list[ToneSet]:
    spec = st.builds(
        lambda freq, low, extra: {
            "freq_hz": freq,
            "min_s": low,
            "max_s": None if extra is None else low + extra,
        },
        st.sampled_from(FREQUENCIES),
        st.sampled_from([0.1, 0.3, 0.6]),
        st.sampled_from([None, 0.0, 0.3, 1.0]),
    )
    return [
        ToneSet.model_validate(
            {
                "id": f"set-{index}",
                "name": "set",
                "sequence": draw(st.lists(spec, min_size=1, max_size=4)),
                "max_gap_s": draw(st.sampled_from([0.1, 0.5, 3.0])),
                "cooldown_s": draw(st.sampled_from([0, 1, 30])),
                "enabled": draw(st.sampled_from([True, True, True, False])),
            }
        )
        for index in range(draw(st.integers(1, 4)))
    ]


@settings(max_examples=150, deadline=None)
@given(
    tonesets=_toneset_lists(),
    runs=st.lists(
        st.tuples(st.sampled_from([None, *FREQUENCIES]), st.integers(1, 12)),
        min_size=1,
        max_size=30,
    ),
    chunk=st.sampled_from([1, 1, 4, 1000]),
)
def test_detections_match_a_matcher_that_never_forgets(
    tonesets: list[ToneSet], runs: list[tuple[float | None, int]], chunk: int
) -> None:
    frames = _frames(runs)
    reference = _FullHistoryMatcher([item for item in tonesets if item.enabled])
    matcher = Matcher(tonesets)
    segmenters = Segmenter(), Segmenter()
    detections: list[Detection] = []
    for start in range(0, len(frames), chunk):
        part = frames[start : start + chunk]
        reference.feed(segmenters[0].feed(part))
        detections.extend(matcher.feed(segmenters[1].feed(part)))
        # Compare every detection each time: a sounding tone keeps updating its excess.
        assert detections == [detection for detection, _ in reference.detections]


def test_history_stays_bounded_over_a_day_of_pages() -> None:
    page = ToneSet.model_validate(
        {
            "id": "page",
            "name": "page",
            "sequence": [{"freq_hz": 400, "min_s": 0.8}, {"freq_hz": 1000, "min_s": 2.0}],
            "cooldown_s": 5,
        }
    )
    matcher, segmenter = Matcher([page]), Segmenter()
    pages, detected, most_retained = 2880, 0, 0  # one page every 30 s for 24 h
    for index in range(pages):
        for frame in _frames([(400, 10), (1000, 30), (None, 4)]):
            shifted = SpectrumFrame(
                frame.t_end_s + index * 30,
                frame.freq_hz,
                frame.level_dbfs,
                frame.purity,
                frame.tonal,
            )
            detected += len(matcher.feed(segmenter.feed([shifted])))
            most_retained = max(most_retained, len(matcher._segments))
    assert detected == pages
    assert most_retained <= 2
    assert len(matcher._emitted) <= 1
    assert matcher._sounding == []
