# Transcribe calls

ToneWatch can attach a speech-to-text transcript to each call. The transcript
shows on the call page, is searchable from the calls list, is written to the
archive sidecar, and is sent to MQTT, webhook, WebSocket, and Apprise targets
that subscribe to the `call_transcribed` event.

Transcription is **off by default**. ToneWatch does not ship a speech model; it
sends audio to a server you run or choose:

- a **Wyoming** server, such as the Home Assistant Whisper add-on or the
  `wyoming-faster-whisper` container, or
- an **OpenAI-compatible** server that implements
  `POST /v1/audio/transcriptions`, either self-hosted or a cloud provider.

## What is sent, and when

The call event is never delayed. Pages, recordings, and alerts go out as usual;
the transcript arrives later as a separate `call_transcribed` event.

When a call closes, ToneWatch takes the final recording, skips the pre-roll and
the tone burst (the recorder already cuts the tones out of the file; the voice
starts right after them), and sends at most `max_audio_s` seconds of the voice:

- to Wyoming as 16 kHz mono 16-bit PCM, in the `transcribe`, `audio-start`,
  `audio-chunk`, `audio-stop` sequence;
- to an OpenAI-compatible endpoint as a 16 kHz mono WAV file, with `model`,
  `response_format=json`, and the optional `language` and `prompt` fields.

Calls wait on a bounded queue (`queue_size`, default 8) and are transcribed one
at a time. When the queue is full, the **oldest waiting call is dropped**, so a
burst of pages never delays the newest one. Each call has `timeout_s` (default
60) to finish; a call that times out or fails is logged by call ID and skipped.

## Home Assistant Whisper add-on (Wyoming)

1. Install and start the **Whisper** add-on from the Home Assistant add-on
   store.
2. In ToneWatch, open **Settings > Transcription**, choose **Wyoming**, and keep
   host `core-whisper` and port `10300`.
3. Tick **Allow a server on a private network address**. Add-ons talk over the
   Supervisor's private network, and ToneWatch refuses private addresses unless
   you allow them.
4. Tick **Transcribe calls** and save.

In `config.yaml` the same settings are:

```yaml
transcription:
  enabled: true
  engine: wyoming
  wyoming:
    host: core-whisper
    port: 10300
  allow_private_hosts: true
  language: en
```

## A `wyoming-faster-whisper` container

Run the server on a machine on your network:

```sh
docker run -d --name whisper -p 10300:10300 -v whisper-data:/data \
  rhasspy/wyoming-whisper:3.13.0 --model tiny-int8 --language en
```

Then point ToneWatch at it, with `allow_private_hosts: true` when the host has a
private (LAN) address:

```yaml
transcription:
  enabled: true
  engine: wyoming
  wyoming:
    host: 192.168.1.40
    port: 10300
  allow_private_hosts: true
```

Wyoming has no authentication or encryption. Keep the server on a trusted
network and never expose port 10300 to the internet.

## An OpenAI-compatible server

Any server that implements `POST /v1/audio/transcriptions` works, for example a
self-hosted [speaches](https://github.com/speaches-ai/speaches) server or a
cloud provider. `base_url` is the server root; a base that already ends in
`/v1` is accepted too.

```yaml
transcription:
  enabled: true
  engine: openai
  openai:
    base_url: https://stt.example.com
    model: whisper-1
    api_key: "<your key>"
  language: en
  prompt: "Engine 5, Medic 12, Ladder 3"
  agency_prompts:
    county-fire: "Station 7, Tower 7, Battalion 2"
```

- `api_key` is write-only. The API, exports, the support bundle, and the logs
  show `[REDACTED]`; saving the masked value back keeps the stored key.
- `https` is required unless `allow_insecure_http: true`. A server on a private
  address needs `allow_private_hosts: true`. Loopback, link-local, and
  cloud-metadata addresses are always refused, and DNS is resolved once and
  pinned for the request.
- `prompt` is a vocabulary hint sent with every call. `agency_prompts` adds a
  per-agency hint, keyed by agency ID, for calls whose tone sets belong to that
  agency. Prompts are sent only to OpenAI-compatible servers; Wyoming has no
  prompt field.

> **Privacy:** with a cloud provider, call audio **leaves this machine**. The
> provider receives everything said on the channel, which often includes names,
> addresses, and medical details, and its own retention rules apply. Prefer a
> server on your own network.

## Privacy, retention, and logs

- The transcript is stored on the call row. Deleting a call deletes its
  transcript, and when retention removes a call's recording the transcript is
  removed with it.
- Transcript text never appears in ToneWatch logs. Log lines name the call ID,
  the engine, and the transcript length only.
- Transcripts in an archive sidecar or sent to an alert target follow that
  system's retention, not ToneWatch's.

## Settings reference

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Transcribe closed calls. |
| `engine` | `wyoming` | `wyoming` or `openai`. |
| `wyoming.host`, `wyoming.port` | `core-whisper`, `10300` | Wyoming server. |
| `wyoming.model` | none | Optional model name sent in `transcribe`. |
| `openai.base_url`, `openai.model` | `https://api.openai.com`, `whisper-1` | OpenAI-compatible server. |
| `openai.api_key` | empty | Bearer token; write-only. |
| `language` | none | Optional language hint such as `en`. |
| `timeout_s` | `60` | Time limit per call. |
| `queue_size` | `8` | Calls that may wait; the oldest is dropped when full. |
| `max_audio_s` | `120` | Longest voice portion sent. |
| `prompt`, `agency_prompts` | empty | Vocabulary hints (OpenAI-compatible only). |
| `allow_private_hosts` | `false` | Allow private (LAN, add-on) addresses. |
| `allow_insecure_http` | `false` | Allow `http://` for the OpenAI-compatible server. |

## Alert payloads

Targets opt in by adding `call_transcribed` to their `events`. The payload is
the usual call payload with `event: call_transcribed`, `phase:
call_transcribed`, and `transcript`, `transcript_engine`, `transcript_model`,
`transcript_language`, and `transcribed_at`. MQTT publishes it on the same
`tonewatch/<instance>/call` topic. The WebSocket stream sends a
`call_transcribed` message with the call ID and text. Apprise targets render
`transcribed_template` (default `{agency} {tone_set} at {time}: {transcript}`).
