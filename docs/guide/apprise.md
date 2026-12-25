# Notify phones with Apprise

ToneWatch can send pages straight to phones, email, and chat apps through
[Apprise](https://github.com/caronc/apprise), without Home Assistant. One
Apprise target holds one or more Apprise URLs; every URL gets the same message.

## Get a page on your phone

[ntfy](https://ntfy.sh) is the quickest to set up, because it needs no account:

1. Install the ntfy app and subscribe to a topic. Anyone who knows the topic name can read
   your alerts, so make up a long, random one.
2. In ToneWatch, open **Alerts**, set the type to **apprise**, and enter a name and
   `ntfys://ntfy.sh/your-topic-name` as the URL.
3. Select **Save target**, then **Send test**. Your phone should buzz.
4. Open **Alert routing**, tick **Pre-alert** and **Final** for your tone sets, and select
   **Save matrix**.

For other services, see the [examples](#examples).

## What gets sent

An Apprise target sends one notification per alert phase it subscribes to
(`events`, default `pre_alert` and `recording_ready`; `closed`,
`call_enriched` and `call_transcribed` are also available).

| Phase | Body template field | Default |
| --- | --- | --- |
| `pre_alert` | `pre_alert_template` | `{agency} {tone_set} paged at {time} on {source}.` |
| `recording_ready`, `closed` | `final_template` | `{agency} {tone_set} call from {time}: {phase}.` |
| `call_enriched` | `enriched_template` | `{incident_type} at {incident_address} ({agency}, {time}).` |
| `call_transcribed` | `transcribed_template` | `{agency} {tone_set} at {time}: {transcript}` |

The title comes from `title_template` (default
`ToneWatch: {agency_short} {tone_set}`). Test sends and drills prefix the title
with `TEST` or `DRILL`.

Templates are plain strings with a fixed set of placeholders: `{tone_set}`,
`{agency}`, `{agency_short}`, `{time}`, `{date}`, `{detected_at}`, `{source}`,
`{phase}`, `{call_id}`, `{call_id_short}`, `{incident_type}`,
`{incident_address}`, `{incident_id}`, `{cross_streets}`, `{municipality}`,
`{transcript}` (see [Transcribe calls](transcription.md)), and `{recording_link}`. Anything else in braces, such as `{tone_set.upper}` or
`{0}`, is rejected when the target is saved. Placeholders are filled by a plain
lookup; no expression is ever evaluated. A missing value becomes an empty
string. `{time}` and `{date}` use the target's `timezone` IANA name when set,
otherwise `TZ`, otherwise UTC.

## Recordings

With `include_audio: true`, the `recording_ready` notification attaches the
recording to services that accept attachments (for example ntfy, Pushover,
Telegram, Discord, and email). For a service without attachment support, and
whenever `include_audio` is off, ToneWatch appends a `Recording:` link instead,
built from the `public_base_url` setting. Without `public_base_url` there is no
link and the message is text only. Put `{recording_link}` in
`final_template` to place the link yourself.

## Examples

All values below are invented; substitute your own.

ntfy (attachments supported):

```yaml
type: apprise
id: phones
name: Crew phones
url_secrets:
  - ntfys://ntfy.sh/example-station-7-pages
include_audio: true
```

Pushover:

```yaml
type: apprise
id: pushover
name: Pushover
url_secrets:
  - pover://exampleuserkey123@exampleapptoken456
```

Telegram (bot token, then chat ID):

```yaml
type: apprise
id: telegram
name: Telegram group
url_secrets:
  - tgram://123456789:ExampleBotToken/-1001234567890
```

Email over SMTP with STARTTLS on a LAN mail relay:

```yaml
type: apprise
id: email
name: Officers email
url_secrets:
  - mailtos://alerts:example-password@mail.example.org?smtp=relay.example.org&to=officers@example.org
allow_private_hosts: true
```

See the [Apprise wiki](https://github.com/caronc/apprise/wiki) for every
service's URL format.

## Schemes and network safety

Apprise URLs carry service tokens and passwords, so ToneWatch treats each URL
as a secret: it is write-only in the API and the web UI, and masked in
`GET /api/config`, config exports, the support bundle, and logs. Apprise's own
log lines are kept out of ToneWatch's logs because they can quote URLs.

These schemes are allowed by default:

| Scheme | Service |
| --- | --- |
| `ntfys://` | ntfy over HTTPS (ntfy.sh or your own server) |
| `pover://` | Pushover |
| `tgram://` | Telegram bot |
| `mailtos://` | Email over SMTP with TLS |
| `discord://` | Discord webhook |
| `slack://` | Slack |
| `gotifys://` | Gotify over HTTPS |
| `matrixs://` | Matrix over HTTPS |
| `jsons://` | Generic JSON POST over HTTPS |

Any other Apprise scheme, including the plain-text `ntfy://`, `mailto://`, and
`json://`, must be listed in the target's `extra_schemes`. `file://` is never
allowed, and URL arguments that read local files (`attach`, `pgp`, `pgppub`,
`pgpprv`) are rejected.

Before each send, ToneWatch resolves the host the URL will contact (the SMTP
server for email, the server for self-hosted ntfy, Gotify, Matrix, and JSON)
and applies the same outbound policy as webhooks: loopback, link-local
(including cloud metadata addresses), multicast, and unspecified addresses are
always refused, and private network addresses are refused unless the target
sets `allow_private_hosts: true`. Every resolved address must pass. Services
with a fixed vendor endpoint (Pushover, Telegram, Discord, Slack, ntfy.sh) are
not resolved. HTTP redirects are not followed. Apprise makes its own
connection after this check, so a DNS server that changes its answer between
the check and the send is not caught; only point Apprise at DNS you trust.

Apprise runs in a worker thread with a per-URL `timeout_s` (default 15
seconds, at most 25), so a slow service never stalls detection. Failed sends
retry like other targets and appear in the delivery log; a retry only resends
to the URLs that failed. `min_interval_s` and `max_per_hour` rate-limit the
target. The **Send test** button sends one `TEST` message, and admin alerts can
route to an Apprise target like any other.

## Services covered by tests

- `json://` (opted in through `extra_schemes`) to a local receiver: real
  delivery through the application, with attachments, links, retries, the send
  test button, and delivery-log rows.
- `ntfys://`, `pover://`, `tgram://`, `mailtos://`, `jsons://`, `discord://`,
  `slack://`, `gotifys://`, and `matrixs://`: URL parsing and the destination
  checks above. These tests never contact the real services.
