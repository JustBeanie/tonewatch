# Webhooks

A webhook sends each alert to a web address you choose, as JSON. Use one to connect
ToneWatch to your own script, Node-RED, n8n or any service that accepts a POST request.

## Add a webhook

1. Open **Alerts** and set the type to **webhook**.
2. Enter a name, the address and a secret. The address must start with `https://`.
   Use a long random secret; your receiver needs the same one.
3. Select **Save target**, then **Send test**.
4. [Tick it in **Alert routing**](alert-routing.md#the-routing-matrix) for the tone sets
   that should use it.

To send to a plain `http://` address on your own network, the target needs
`allow_insecure_http: true` in the
[configuration file](admin.md#edit-the-configuration-file).

## What arrives

ToneWatch sends a message when the tones match and again when the recording is ready:

```json
{
  "call_id": "0b8f6c1e-5d0a-4f43-9c1e-2f6f0a7f3f10",
  "phase": "pre_alert",
  "toneset": "station-7",
  "tone_sets": ["station-7"],
  "tone_set_names": ["Station 7"],
  "source_id": "scanner",
  "detected_at": "2026-12-24T18:30:00-07:00",
  "recording_url": null,
  "agency": null,
  "test": false,
  "drill": false
}
```

| Field | Meaning |
| --- | --- |
| `phase` | `pre_alert`, `recording_ready` or `closed`. |
| `recording_url` | The recording's address once it exists. It's a full address only when [`TONEWATCH_PUBLIC_BASE_URL`](home-assistant.md#recording-links) is set. Fetching it needs the API token. |
| `test`, `drill` | `true` for tests and drills. Check these before you sound an alarm. |
| `downgraded` | Present and `true` during [quiet hours](alert-routing.md#quiet-hours) set to downgrade. |

Later messages about [CAD incidents](cad.md) and [transcripts](transcription.md) are
sent only if you add `call_enriched` or `call_transcribed` to the target's `events`.

With `include_audio: true`, the message is sent as a form instead: the JSON is in a field
named `payload` and the recording is a file named `audio`.

## Check that a message is genuine

Every request carries two headers:

- `X-ToneWatch-Timestamp`: when it was sent, in Unix seconds
- `X-ToneWatch-Signature`: `sha256=` followed by a signature made with your secret

The signature is an HMAC-SHA256 of the timestamp, a period and the exact JSON text. For a
message with audio, sign the text of the `payload` field. In Python:

```python
import hashlib
import hmac
import time


def is_genuine(secret: str, timestamp: str, signature: str, body: bytes) -> bool:
    if abs(time.time() - int(timestamp)) > 300:
        return False
    signed = timestamp.encode() + b"." + body
    expected = "sha256=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
```

Compare against the body as it arrived. Parsing the JSON and writing it out again can
change it.

## If a message doesn't arrive

- Open **Admin · Deliveries** to see each attempt and its error.
- Your receiver must answer with a 2xx status within 10 seconds.
- Redirects are refused, so use the final address.
