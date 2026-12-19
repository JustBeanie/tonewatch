# ADR 0016: Out-of-process call transcription

## Status

Accepted for v0.7.0: optional transcription through a Wyoming server or an
OpenAI-compatible endpoint, off by default.

## Context

Dispatch audio is short and high value, and a transcript makes calls searchable
and readable on a phone. The container image has about 2.8 MB of headroom, so
no speech model can ship inside it. Home Assistant users already run Whisper as
an add-on that speaks the Wyoming protocol, and many self-hosted and cloud
speech servers implement the OpenAI `POST /v1/audio/transcriptions` API.

## Decision

- `backend/src/tonewatch/transcribe/` holds two engines and one service. The
  `TranscriptionService` is built by the `Supervisor`, started and stopped with
  it, and reloaded on every configuration change. It listens only while
  `transcription.enabled` is true.
- **Wyoming client.** Written in-house over `asyncio` streams from the
  protocol description in the `rhasspy/wyoming` README at tag `v1.12.0`
  (commit `a0494c81de682fc4449743265e412f0461f501e3`): a one-line JSON header
  with `type`, optional `data`, `data_length`, and `payload_length`, then the
  additional JSON data, then the binary payload. The client sends `transcribe`
  (with optional `name` and `language`), `audio-start`, 8 KiB `audio-chunk`
  events of 16 kHz mono 16-bit PCM, and `audio-stop`, then waits for
  `transcript`. It ignores the streaming `transcript-start`/`-chunk`/`-stop`
  events, treats `error` as a failure, and bounds every read: 64 KiB per
  header line, 256 KiB of additional data, 1 MiB of payload, and 1000 events.
- The official `wyoming` package (1.12.0, a 47,317-byte pure-Python wheel with
  no required runtime dependencies) was not adopted. The client side used here
  is about 150 lines, and owning it lets every read be bounded and the socket be
  opened only to an address that passed the SSRF policy. No dependency is added.
- **OpenAI-compatible client.** Multipart `file`, `model`,
  `response_format=json`, and optional `prompt` and `language`, sent with httpx
  through the existing `PinnedIPTransport`, without redirects, with a bounded
  1 MiB response.
- **SSRF.** Both endpoints go through `alerts/urlsafety.py`: the OpenAI base URL
  as an `https` URL (`http` only with `allow_insecure_http`), and the Wyoming
  host as `tcp://host:port`. Private addresses need `allow_private_hosts`;
  loopback, link-local, and metadata addresses are always refused. The check
  runs when the configuration is saved (literal addresses) and again after DNS
  before each connection.
- **Voice only.** The recorder already removes the tonal spans it sees from the
  recording; it now also reports `CallClosed.voice_offset_s`, the position in
  the final recording right after the first tone burst (tonal spans less than
  1 s apart). The service decodes the recording with PyAV from that offset for
  at most `max_audio_s`, so the pre-roll and any tone tail before the burst are
  never sent.
- **Queue.** One worker, a deque bounded by `queue_size`, drop-oldest when
  full, and `timeout_s` per call. The newest page matters most, and a slow or
  absent server must never grow memory or delay alerts.
- **Storage.** Migration `0012_call_transcript` adds nullable transcript
  columns to `calls`, so a deleted call takes its transcript with it; retention
  also clears the transcript when it removes the call's recording.
- **Fan-out.** A new `CallTranscribed` event reaches alert targets as the
  opt-in `call_transcribed` event (MQTT on the existing call topic, webhook,
  script, and Apprise with a `{transcript}` placeholder and
  `transcribed_template`), the WebSocket stream as `call_transcribed`, and the
  archive, which re-uploads only the sidecar, now with a `transcript` object.
- **Vocabulary prompts.** A global `prompt` and per-agency `agency_prompts` in
  the transcription section, rather than a field on `Agency`, so the agency
  model and its editor stay unchanged. Wyoming has no prompt field, so prompts
  go only to OpenAI-compatible servers.

## Consequences

- Transcript text is never logged. Database driver loggers (`aiosqlite`,
  `sqlalchemy.engine`) are held at WARNING, because their DEBUG records include
  bound parameters such as transcripts and CAD addresses.
- A cloud endpoint receives call audio. The settings page and the docs carry a
  privacy warning, and the threat model records it (TM-053, TM-054).
- A hardware-in-the-loop run against the Home Assistant Whisper add-on is still
  required before release; the automated tests use an in-process fake Wyoming
  server and a fake OpenAI-compatible endpoint.
