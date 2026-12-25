# Tune detection

The default settings suit most channels. Change them only when pages are missed or
ToneWatch alerts too often.

Change one thing at a time, then test it with the same recording of a real page.
[Check a recording](troubleshooting.md#check-a-recording) shows how.

## Pages are missed

First make sure the source has audio and the tones are between 250 and 3000 Hz. Then:

| What you see | Try |
| --- | --- |
| The measured frequency is slightly off | Raise `tol_pct`, or correct `freq_hz`. |
| The start of a tone is cut off | Lower `min_s`. |
| There's a pause between the tones | Raise `max_gap_s`. |
| The audio is noisy or distorted | Improve the audio: lower the volume if it's near 0 dBFS, or use a better signal or cable. |
| The channel is very quiet | Turn up the source. |

## Too many alerts

| What you see | Try |
| --- | --- |
| Voice or noise sets it off | Raise `min_s`. |
| Another department's tones match | Lower `tol_pct`. |
| A long steady tone matches | Set `max_s`. |
| Unrelated tones are joined together | Lower `max_gap_s`. |
| One page alerts twice | Raise `cooldown_s`. |

## Tone set settings

| Setting | Default | Effect |
| --- | ---: | --- |
| `tol_pct` | `1.5` | Frequency tolerance around each tone, as a percent. |
| `min_s` | required | Minimum duration for that tone to match. |
| `max_s` | unlimited | Maximum duration for that tone; longer audio is reported as excess. |
| `max_gap_s` | `0.5` | Largest gap allowed between adjacent tones in a sequence. |
| `cooldown_s` | `60` | Time after a match before the same tone set can alert again. |

`freq_hz` must be between 250 and 3000 Hz. A tone set can contain one to eight
ordered tones. `min_s` must be positive, and `max_s`, when supplied, must be at
least `min_s`.

Two limits are built in and can't be changed: a tone needs a purity of at least 0.6 and a
level of at least -45 dBFS. Audio that falls short has to be fixed at the source.

## Squelch

Squelch decides when a channel counts as active. It affects the activity display, live
audio and, if you choose, when a recording stops. **It never blocks tone detection**, so
changing it can't fix a missed page.

Set the mode for each source under **Sources**:

| Mode | How it works |
| --- | --- |
| `off` | No gate. This is the default. |
| `level` | Opens and closes at fixed levels that you choose. |
| `noise_floor` | Follows the quietest tenth of recent audio, plus `floor_margin_db`. |
| `auto` | Learns the channel's noise and sets its own levels. Start here if you want squelch. |

If the source reports **stuck open**, the channel never seems to go quiet. If it reports
**chatter**, the gate is opening and closing too often. ToneWatch adjusts itself for both
in `auto` mode.

??? info "How auto mode works, and calibrating over the API"
    Set `squelch.mode` to `auto` to estimate a long-window noise floor and
    spread from the running stream. Auto mode fails open while it calibrates, then uses the
    10th percentile as the floor, a bounded `auto_k * spread` margin, and hysteresis for its
    open and close thresholds. `auto_window_s`, `auto_min_samples_s`, `auto_k`,
    `min_margin_db`, and `max_margin_db` tune the estimator.

    The source diagnostics expose `calibrating`, `stuck_open`, `chatter`, and
    `transitions_per_min`. A stuck carrier adds bounded 3 dB steps that decay after normal
    operation. Chatter temporarily increases the hang time. Both flags are transition-logged
    and visible in the REST and WebSocket status.

    To measure a running source without opening another device, call
    `POST /api/sources/{id}/squelch/calibrate` with `{ "seconds": 5 }` through `{ "seconds": 120 }`.
    The response contains p10/p50/p90, a coarse histogram, and suggested `level` thresholds.
    Calibration does not write configuration; apply the suggestion with a normal source update.
