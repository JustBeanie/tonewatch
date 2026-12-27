# DSP benchmark

Measured locally on 2026-09-11 with Python 3.13.13 on an Intel(R) Core(TM)
i9-9900K CPU @ 3.60GHz.

The `just bench` recipe runs pytest-benchmark over 600 seconds of generated
audio: 20 blocks of 30 s, each a real two-tone page (1000 Hz 1.0 s, 0.1 s gap,
1500 Hz 3.0 s) followed by seeded `voice_like` audio and pink noise. It uses 200
two-tone sets (199 decoys spread across the band plus the one that fires), and
builds a fresh engine per round. The test asserts exactly 20 detections, all for
the page set, so the segmenter and matcher are exercised rather than idling on
non-tonal frames.

| Measurement | Result |
| --- | ---: |
| Mean engine time | 478.72 ms |
| Minimum engine time | 473.43 ms |
| Audio duration | 600 s |
| Throughput | ~1,250x realtime |
| Detections | 20 / 20 expected |
| Benchmark rounds | 5 |

M13 discovery-enabled reruns use the same signal, with `DiscoveryTracker` fed each
engine output and matched spans used for suppression. The latest local `just bench`
run on 2026-09-12 measured a 549.4001 ms mean, 501.1919 ms minimum, and 605.7891 ms
maximum for 600 seconds of audio, or approximately 1,092x realtime, with five rounds
and 20 expected detections.

The target is 20x realtime. The first M2 run measured a non-tonal stream only
(469 ms, 1,278x); PM review replaced it with this realistic mix, which costs
about 2% more. Raspberry Pi 4/5 numbers are still to be recorded by hand.

## Live cost over uptime

The benchmark above feeds ten minutes of audio in one call, so the matcher runs once.
A live channel feeds it every chunk for days. Until 2026-12-27 the matcher rechecked
every segment heard since the channel started, for every tone set, on every chunk, so
a long-running channel fell behind live audio. It now checks only the segments that
changed and drops the ones no sequence can still reach.

Median time to process one 100 ms chunk, measured on the same i9-9900K:

| Tone sets | Page every | Uptime | Before | After |
| ---: | ---: | ---: | ---: | ---: |
| 20 | 5 min | 0 h | 0.21 ms | 0.16 ms |
| 20 | 5 min | 24 h | 37.7 ms | 0.17 ms |
| 20 | 5 min | 7 days | 1,121 ms | 0.15 ms |
| 200 | 30 s | 1 h | 56.5 ms | 0.16 ms |
| 200 | 30 s | 24 h | 11,667 ms | 0.15 ms |

A chunk must finish in under 100 ms to keep up. `test_live_chunk_after_a_day_of_uptime`
in `just bench` covers this case.

## `analyze --json` schema

`tonewatch analyze FILE.wav --config config.yaml --json` emits one stable JSON
object with `schema_version: 1`, `segments`, and `detections`. `--frames`
adds the `frames` array. Segment objects contain `freq_hz`, `start_s`, `end_s`,
`mean_purity`, `closed`, and `excess_s`. Detection objects contain
`toneset_id`, `detected_at_s`, `early`, and their matched `segments`. Numeric
values are seconds, hertz, or unitless purity as named; no wall-clock fields
are included.
