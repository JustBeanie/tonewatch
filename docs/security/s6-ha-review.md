# S6 review: Home Assistant surface and v0.7.0 egress

Reviewed on 2026-12-18 against OWASP ASVS 5.0 Level 2. This review covers the
Home Assistant integration, the Home Assistant add-on manifest, and the egress
paths added in v0.7.0: archive targets, Apprise, and transcription. ASVS rows in
`asvs/checklist.csv` cite only this repository, so results for the other two
repositories are recorded here, with the commit each one was read at.

## Scope and revisions

| Component | Repository | Revision reviewed |
| --- | --- | --- |
| Backend and web UI | `JustBeanie/tonewatch` | the v0.7.0 branch, which contains archive targets, Apprise, alert routing, and transcription |
| Home Assistant integration | `JustBeanie/ha-tonewatch` | `9e9545bc551b1be90f28ac570203f38f33c85ca6` (live feeds and agency `geo_location`) |
| Home Assistant add-on | `JustBeanie/ha-addons`, folder `tonewatch/` | `681b8364b5c65a801022c9d476ee6d475789d14a` (add-on 0.6.3) |

In the tables below, a path that starts with `custom_components/tonewatch/` is in
the integration, and `tonewatch/config.yaml` is in the add-on. Every other path is
in this repository.

## ToneWatch findings (fixed in this repository)

| ID | Severity | Location | Problem | Fix and regression test |
| --- | --- | --- | --- | --- |
| S6-01 | Medium | `backend/src/tonewatch/api/routes/config.py` (`_crud` update) | The CRUD update restores stored secrets in place of the `[REDACTED]` placeholder before validating. Models without `hide_input_in_errors`, such as `CadFeed`, then put the restored input into the 422 text. A writer could read back a stored CAD broker password by submitting the placeholder with an invalid field. | `FrozenModel` now sets `hide_input_in_errors=True`, so no configuration model echoes its input. Test: `test_cad_feed_validation_error_never_echoes_restored_password`. |
| S6-02 | Low | `backend/src/tonewatch/api/app.py` (request validation) | FastAPI's default 422 handler returns each failing `input`. For a typed body such as `PUT /api/config`, that is the submitted object, credentials included, so they ended up in the response and in any proxy or browser log of it. | A `RequestValidationError` handler returns `loc`, `msg`, and `type` without `input`. Test: `test_request_body_validation_errors_never_echo_input`. |
| S6-03 | Low | `backend/src/tonewatch/alerts/apprise_target.py` (`_fixed_endpoint`) | Any opt-in Apprise scheme whose plugin class had an HTTPS `notify_url` skipped the outbound host check. Some plugins still let the URL choose the server: `infobip` and `xmatters` use a `https://{host}/...` template, `trigv` builds a per-instance URL, and `notica`, `notifico`, and `revolt` have self-hosted modes. With such a scheme opted in, a target could reach link-local or metadata addresses. | A plugin now counts as fixed only when its endpoint host is a literal, the instance has not overridden it, and its mode is the vendor-hosted one. Every other plugin's host goes through the policy. Test: `test_apprise_opt_in_plugins_with_url_chosen_hosts_are_checked`. |
| S6-04 | Low | `web/src/features/map/MapCanvas.tsx` | Every response sends `Cross-Origin-Embedder-Policy: require-corp`. Leaflet loaded tiles as no-cors images, so a cross-origin tile server that sends no `Cross-Origin-Resource-Policy` header was blocked. | Tiles now load with `crossOrigin: "anonymous"`, which works with any tile server that sends CORS headers. Test: `loads tiles in CORS mode so require-corp does not block them` (`web/tests/m16b.test.tsx`). Confirming this against the deployed tile provider is a hardware-in-the-loop (HIL) check. |

Two accepted risks come out of this review: AR-007 covers the Apprise DNS
window, and AR-008 covers the add-on's USB and `/media` access.

## Egress verification (v0.7.0)

Every outbound HTTP client in `backend/src` was checked. That meant grepping for
`httpx.AsyncClient(`, `httpx.Client(`, `asyncio.open_connection`, and `socket.`,
and reading the Apprise path.

| Surface | Destination policy | DNS pinning | Redirects | Secret handling |
| --- | --- | --- | --- | --- |
| Webhook (`alerts/webhook.py`) | `resolve_and_validate` | `PinnedIPTransport` | off; each hop is validated again | header and secret masking (existing TM-026) |
| Stream sources (`sources/stream.py`) | `resolve_and_validate` | the FFmpeg open is accepted under AR-003 | off; each hop is validated again | existing TM-027 |
| Archive WebDAV and Google Drive (`archive/httpclient.py`) | `resolve_and_validate`; https only unless `allow_insecure_http` is set; private ranges need `allow_private_endpoint` | `PinnedIPTransport` | `follow_redirects=False` | errors pass through each backend's `_redact`; `trust_env=False` |
| Archive S3 (`archive/s3.py`) | `resolve_and_validate` before every request | `PinnedIPTransport` | `follow_redirects=False` | access keys are replaced in error text; `trust_env=False` |
| Transcription, OpenAI-compatible (`transcribe/openai_compat.py`) | `resolve_and_validate`, plus a model validator that rejects credentials, queries, and fragments | `PinnedIPTransport` | `follow_redirects=False` | errors name only the exception type; the key is masked by `mask_secrets` |
| Transcription, Wyoming (`transcribe/service.py`, `transcribe/wyoming.py`) | `resolve_and_validate` with the `tcp` scheme | connects to the validated address, not the name | not applicable (raw TCP) | errors name only the exception type |
| Apprise (`alerts/apprise_target.py`) | scheme allowlist plus `check_destination` on every resolved address; fixed-vendor plugins are now narrowed (S6-03) | not possible, because Apprise opens its own connection (AR-007) | `asset.http_redirects = False` and `plugin.redirects = False` | URLs are write-only `url_secrets`; Apprise and urllib3 loggers are silenced |
| Supervisor MQTT and discovery (`alerts/mqtt.py`, `integrations/supervisor.py`) | fixed `http://supervisor` host | not applicable | default | Supervisor bearer token kept in memory only (TM-028) |

**Secret masking.** `test_egress_secrets_are_masked_on_every_read_surface` puts a
transcription API key, a WebDAV app password, a Google Drive client secret and
refresh token, and an Apprise URL token into a real lifespan. It then reads them
back through every surface: `GET /api/config`, the `PUT` round trip, the export,
the configuration versions list and each version, the audit log, the log ring,
the archive and alert target lists, and the support bundle. No secret appears in
any of them.

The 422 surface is covered by S6-01 and S6-02. For S3 targets, the existing
`test_archive_secret_is_masked_everywhere` covers the same surfaces.

**Threat-model accuracy.** TM-053's first evidence line pointed at the prompt
type alias, not the endpoint validator; it now cites
`TranscriptionConfig.safe_endpoints`. TM-057 now also cites S6-03 and AR-007.
TM-055 and TM-056 match the code as cited.

## COEP `require-corp` and the HA ingress iframe

The security middleware in `backend/src/tonewatch/api/app.py` sends these headers
on every response:

- `Cross-Origin-Embedder-Policy: require-corp`
- `Cross-Origin-Opener-Policy: same-origin`
- `Cross-Origin-Resource-Policy: same-origin`
- `X-Frame-Options: SAMEORIGIN`
- a CSP with `frame-ancestors 'self'`

Home Assistant ingress proxies the add-on under the Home Assistant origin, at
`/api/hassio_ingress/<session>/`, so the browser sees the panel iframe and every
request it makes as same-origin with the Home Assistant frontend that embeds it.
From that:

- `frame-ancestors 'self'` and `SAMEORIGIN` allow the frame, because the parent
  and the frame share an origin.
- COEP on the framed document constrains only what that document loads. The SPA
  loads only same-origin scripts, styles, recordings, live audio, and API calls,
  so they all pass `require-corp`.
- The parent frontend does not send COEP, so nothing requires CORP on the iframe
  navigation.
- COOP is ignored for documents that are not top-level.

The one cross-origin load is the optional map tile layer, which is fixed by
S6-04.

**Decision: keep `require-corp`.** The HIL check is in the next section; the
carry-over item is handled by step 1 there.

## HIL checks

1. With the add-on installed, open the panel through ingress. Confirm the UI,
   the call list, recording playback, and the live player all load, and that the
   browser console shows no COEP, CORP, or frame-ancestors errors.
2. With a tile URL configured, confirm the map tiles render inside the ingress
   panel.

## Home Assistant integration (ha-tonewatch)

| Check | Result | Evidence |
| --- | --- | --- |
| Diagnostics redaction | Pass. The redaction is key-based (`async_redact_data`) over `entry.data`. Coordinator data is reduced to counts and the connection state, and no incidents, transcripts, or URLs are dumped. | `custom_components/tonewatch/diagnostics.py:13`, `custom_components/tonewatch/diagnostics.py:35`; `test_diagnostics_redacts_all_secrets_and_includes_connection_state` |
| media_source auth proxy (recordings and clips) | Pass. HA authentication is required and checked explicitly. The bearer token is added server-side, the recording id must be digits, the upstream is the configured entry, and responses carry an allowlist of headers. | `custom_components/tonewatch/media_source.py:332`, `custom_components/tonewatch/media_source.py:335`, `custom_components/tonewatch/media_source.py:337`; `test_media_proxy_requires_ha_auth_forwards_range_and_redacts_token` |
| Live folder proxy (`ToneWatchLiveView`) | Pass, with HA-05. A signed URL is minted for each playback and is never returned to the client. The minted host must match the configured host, and `Cache-Control: no-store` is set. | `custom_components/tonewatch/media_source.py:412`, `custom_components/tonewatch/media_source.py:417`; `test_b_proxy_maps_failures_without_leaking_signed_url`, `test_h_live_url_never_in_entity_state` |
| WebSocket reconnect | Pass, with HA-04 and HA-06. Backoff is exponential, capped at 60 s, and jittered. The bearer header is sent on every reconnect, and the URL has no query. | `custom_components/tonewatch/api.py:258`, `custom_components/tonewatch/api.py:280`; `test_websocket_auth_event_update_and_reconnect` |
| Token in logs | Pass. Log lines carry only exception types or token-free URLs, and no headers are logged. | `custom_components/tonewatch/media_source.py:459`; `test_disconnect_and_reconnect_are_logged_once` |
| `call_enriched` incident in HA state | Finding HA-01 | `custom_components/tonewatch/event.py:131` |
| Agency `geo_location` | Pass. Entities show the agency's point and allowlisted agency fields, never the incident location. | `custom_components/tonewatch/agency.py:44`; `test_e_geo_location_per_active_call_uses_agency_point_only` |
| Zeroconf discovery | Finding HA-02 | `custom_components/tonewatch/config_flow.py:118` |
| Transport security | Finding HA-03 | `custom_components/tonewatch/api.py:41`, `custom_components/tonewatch/config_flow.py:65` |

### Integration findings

All seven are fixed in
[ha-tonewatch#42](https://github.com/JustBeanie/ha-tonewatch/pull/42), each with
a regression test. The line references below are to the reviewed commit.

| Finding | Fix | Regression test |
| --- | --- | --- |
| HA-01 | CAD incident fields are allowlisted, address and cross streets are opt-in, and incident and transcript attributes are unrecorded | `test_call_enriched_strips_incident_address_and_is_unrecorded`, `test_a_transcript_attributes_are_not_recorded` |
| HA-02 | zeroconf rediscovery aborts without updating host or port; moving an instance goes through Reconfigure | `test_zeroconf_rediscovery_does_not_redirect_token` |
| HA-03 | `ssl` and `verify_ssl` settings build `https`/`wss` URLs; version 1 entries migrate to plain HTTP defaults | `test_ssl_option_uses_https_and_wss`, `test_version_1_entry_migrates_to_plain_http_defaults` |
| HA-04 | unparsable frames are skipped and logged without their body | `test_malformed_ws_frame_does_not_kill_push_task` |
| HA-05 | live source ids must be slugs in the media source, live proxy and `play_live` | `test_live_proxy_rejects_dot_segment_source_ids`, `test_play_live_rejects_source_ids_that_are_not_slugs` |
| HA-06 | 401/403 and close codes 4401/4403 start reauth and stop retrying | `test_ws_auth_rejection_starts_reauth_and_stops_retrying` |
| HA-07 | backoff resets after a healthy session, `active_calls` is capped at 50, diagnostics redact `token`/`api_key`/`authorization`, ids accept only ASCII digits | `test_backoff_resets_after_a_healthy_session`, `test_active_calls_are_capped`, `test_media_proxy_accepts_only_ascii_digit_ids` |

The `tonewatch_call_transcribed` bus event still carries the transcript text, and
an integration cannot exclude a bus event from the recorder. The integration
README tells users to add it to the recorder's `exclude: event_types`.

**HA-01: Medium (privacy).** `custom_components/tonewatch/event.py:131`
- Problem: the activity event copies the backend's raw `incident` dict into the
  `call_enriched` event attributes. That dict can include an incident address,
  cross streets, or narrative text. The recorder stores event state, so this CAD
  data persists in HA history after ToneWatch's own CAD retention has deleted it.
  The CAD guide says addresses follow the call retention policy, but this copy
  follows HA's recorder purge instead. `docs/guide/cad.md` now says so and
  explains how to keep addresses out of HA history.
- Fix:
  - Allowlist only `incident_id`, `type`, and `priority`.
  - Add an opt-in option to include more.
  - Set `_unrecorded_attributes = frozenset({"incident"})`.
- Test: `test_call_enriched_strips_incident_address_and_is_unrecorded`.
- Related (low): `custom_components/tonewatch/event.py:70` copies the raw
  `agency` dict next to the allowlisted agency fields. Drop it.
- Tracked as TM-058.

**HA-02: Medium.** `custom_components/tonewatch/config_flow.py:118`
- Problem: on zeroconf rediscovery, `_abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})`
  moves an existing entry to whatever host announces its `instance_id`. That id
  is broadcast in clear on the LAN, so a host on the LAN can claim it. The entry
  then reloads and sends `Authorization: Bearer <token>` to that host without the
  user doing anything.
- Fix: abort without updates, or route the change through a confirm or
  reconfigure step that validates the new host again.
- Test: `test_zeroconf_rediscovery_does_not_redirect_token`. It also needs a
  change to `test_zeroconf_rediscovery_updates_moved_host`, which currently
  asserts this behavior.
- Tracked as TM-059.

**HA-03: Medium.** `custom_components/tonewatch/api.py:41`, `custom_components/tonewatch/config_flow.py:65`
- Problem: both URL builders hard-code `http://`, so the bearer token and live
  audio cross the LAN in cleartext. Add-on installs use the Supervisor's internal
  network, but standalone installs use the LAN.
- Fix: add `ssl` and `verify_ssl` options, and build `https`/`wss` URLs from them.
- Test: `test_ssl_option_uses_https_and_wss`.
- Tracked as TM-060.

**HA-04: Low.** `custom_components/tonewatch/api.py:314`
- Problem: `message.json()` raises `ValueError` on a malformed text frame.
  `ValueError` is not in the reconnect loop's `except` tuple, so the push task
  ends for good and the integration stops receiving events.
- Fix: skip frames that do not parse.
- Test: `test_malformed_ws_frame_does_not_kill_push_task`.

**HA-05: Low.** `custom_components/tonewatch/media_source.py:420`, `custom_components/tonewatch/services.py:26`
- Problem: the live `source_id` is checked only for being non-empty. After
  `quote(..., safe="")`, the segments `.` and `..` survive, so the minting `POST`
  can be steered to another path on the same backend. That path carries the
  integration's token. There is no cross-host impact.
- Fix: require that the id is one of the configured sources, or matches the
  backend's slug pattern.
- Test: `test_live_proxy_rejects_dot_segment_source_ids`.

**HA-06: Low.** `custom_components/tonewatch/api.py:272`
- Problem: a 401 or 403 handshake, or a 4401 or 4403 close, is retried forever
  and never starts reauthentication. Reauth runs only on the initial fetch.
- Fix: stop the loop and call `entry.async_start_reauth`.
- Test: `test_ws_auth_rejection_starts_reauth_and_stops_retrying`.

**HA-07: Info.**
- `str.isdigit()` accepts non-ASCII digits (`custom_components/tonewatch/media_source.py:335`).
- The backoff attempt counter is never reset after a healthy session (`custom_components/tonewatch/api.py:282`).
- `active_calls` has no size cap (`custom_components/tonewatch/api.py:437`).
- The redaction set lacks generic `token` and `api_key` keys (`custom_components/tonewatch/diagnostics.py:13`).

## Home Assistant add-on (ha-addons/tonewatch)

`tonewatch/config.yaml` at `681b836` declares:

- `ingress: true`
- `audio: true`
- `usb: true`
- `map: media` (read-write, `/media`)
- `services: mqtt:want`
- `discovery: tonewatch`
- no `ports`

It does not declare `hassio_api`, `homeassistant_api`, `privileged`,
`full_access`, `host_network`, `docker_api`, `apparmor: false`, or explicit
`devices`. Since the add-on publishes no host port, the API is reachable only
through ingress and the Supervisor's internal network.

The backend calls only `http://supervisor/services/mqtt` and
`http://supervisor/discovery` (`backend/src/tonewatch/alerts/mqtt.py:65`,
`backend/src/tonewatch/integrations/supervisor.py:59`). Both are granted by
`services` and `discovery`, so no Supervisor API role is needed. TM-025's
concern about `hassio_api` therefore does not apply.

| Permission | Why it is needed | Result |
| --- | --- | --- |
| `audio` | soundcard capture | Least privilege for the feature |
| `usb` | RTL-SDR dongles through libusb; the device path changes on replug | Accepted as AR-008 |
| `map: media` read-write | recordings under `/media/tonewatch`; the Supervisor cannot map a subfolder | Accepted as AR-008 |
| `services: mqtt:want`, `discovery` | broker credentials and HA discovery | Least privilege |

**ADDON-01: Low.** `tonewatch/tests/test_manifest.py` Fixed in
[ha-addons#39](https://github.com/JustBeanie/ha-addons/pull/39).
- Problem: the manifest test pins the permissions the add-on needs, but nothing
  fails if an elevated key is added later.
- Fix: add `test_no_elevated_privileges`. It asserts that none of these keys is
  present or true: `privileged`, `full_access`, `host_network`, `host_pid`,
  `hassio_api`, `homeassistant_api`, `docker_api`, `devices`, `uart`, `gpio`,
  `kernel_modules`, and `apparmor: false`.
