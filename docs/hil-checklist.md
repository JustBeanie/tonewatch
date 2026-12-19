# ToneWatch hardware-in-the-loop checklist

Run this checklist on the target hardware after the container image or native
build changes. Each result line is intentionally left for the operator; CI and
local tests do not claim these hardware results.

## Docker sound card

Steps:

1. Connect a supported ALSA sound card and confirm the host exposes `/dev/snd`.
2. Review `docker/compose.soundcard.yml` and run `docker compose -f docker/compose.soundcard.yml up -d`.
3. Confirm the service is healthy with `docker compose -f docker/compose.soundcard.yml ps`.
4. Open the UI, select the mapped sound card, and play a known test tone.
5. Key a signal generator or scanner with a configured two-tone page followed by
   voice, and note when the final tone reaches its `min_s`.
6. Inspect the container with `docker inspect` and confirm `ReadonlyRootfs` is
   true, `CapDrop` contains `ALL`, and `no-new-privileges:true` is present.

Expected results: the service reaches healthy, the sound card is selectable,
the test tone produces a live level, the pre-alert arrives less than 1 s after
the final tone reaches `min_s`, the recording contains the voice with the tones
trimmed, and the hardened container remains usable.

Result: [ ]

## Docker RTL-SDR

Steps:

1. Connect the RTL-SDR and confirm the host exposes it under `/dev/bus/usb`.
2. If required by the host, blacklist `dvb_usb_rtl28xxu` so `rtl_fm` can claim
   the dongle.
3. Review `docker/compose.rtlsdr.yml` and run `docker compose -f docker/compose.rtlsdr.yml up -d`.
4. Configure a known local frequency and verify the channel starts.
5. Confirm the same read-only root, dropped capabilities, no-new-privileges,
   tmpfs and healthcheck settings remain active.

Expected results: the service reaches healthy, `rtl_fm` opens the mapped dongle,
audio levels update, and the hardening flags do not prevent device access.

Result: [ ]

## Home Assistant add-on

Steps:

1. Install the ToneWatch add-on build in Home Assistant and start it with the
   documented data and media mappings.
2. Confirm the add-on log reports a healthy app and that Supervisor discovery
   completes without exposing the API token.
3. Open the add-on through ingress and verify the dashboard loads.
4. Confirm the add-on container uses a read-only root, drops all capabilities,
   enables no-new-privileges and provides a writable `/tmp` tmpfs.
5. With `mqtt_mode: supervisor`, confirm the target obtains MQTT credentials
   through Supervisor and that a reconnect uses rotated credentials; inspect
   logs and the UI/API for the absence of credential values.
6. Confirm MQTT discovery creates the ToneWatch entities and that the M11
   integration auto-discovers the add-on when it is installed.
7. Trigger a recording and confirm it appears under **Media → tonewatch** and
   that its alert payload uses the documented absolute or relative URL behavior.
8. Run `tonewatch db checkpoint` during an active call and confirm the hot
   backup completes without stopping the paging monitor.
9. Follow [ADR 0009](decisions/0009-addon-mode.md)'s device-mapping decision:
   verify the exposed ALSA input is selectable and capture a real page. Do not
   treat PulseAudio visibility as verified unless the add-on mapping provides it.
10. Enable live streaming for one source. In the ToneWatch integration, open
    **Media → ToneWatch → Live feeds** and play it on a browser and on a media
    player, then run the `tonewatch.play_live` action against a speaker. Stop each
    player and confirm the ToneWatch live listener count drops back to zero.
    Inspect the entity states and the HA log for any `?t=` signed URL or token.
11. Give an agency coordinates and trigger a page for it. Confirm one
    `geo_location` entity appears on the HA map at the agency's location with a
    distance from home, that a second concurrent call gets its own entity, and
    that each entity disappears when its call ends and after reloading the
    integration.

Expected results: the add-on starts, ingress loads the UI, Supervisor discovery
works, MQTT credentials are rotated without disclosure, discovery and the M11
integration find the device, recordings appear in Media → tonewatch, hot backup
does not stop monitoring, the mapped audio input captures a page, live feeds play through HA without
leaking the signed URL and release their listener, `geo_location` entities
track active calls only, and the
hardening contract is visible in the add-on inspection output. These results are
`PENDING-HIL` until run on a real Home Assistant host.

Result: [ ]

## Windows build

Steps:

1. Run the Windows build workflow artifact or build the documented PyInstaller
   package on a supported Windows host.
2. Run `tonewatch --version`, `tonewatch devices`, and `tonewatch analyze` on a
   fixture WAV.
3. Connect a sound card and repeat the device and live-level checks.
4. Record the installed sounddevice and NumPy versions for the release notes.

Expected results: the executable starts, lists devices, analyzes the fixture,
and the sound card path produces audio without a callback warning or crash.

Result: [ ]

## Stream reconnect

Steps:

1. Configure a local test stream that produces a known audio signal.
2. Confirm the channel detects audio and records a call.
3. Stop the stream server for longer than one reconnect interval, then start it
   again.
4. Watch the channel status and logs through the reconnect sequence.

Expected results: the channel reports the disconnect, retries with backoff,
reconnects without a process restart, and resumes detection with monotonic
timestamps.

Result: [ ]

## Feed-health sensor

Steps:

1. Start a healthy sound card or stream channel and verify the feed-health value
   in the UI and Home Assistant entity.
2. Remove or stop the input and wait for the documented no-data threshold.
3. Restore the input and observe the recovery transition.

Expected results: the sensor reports healthy while frames arrive, changes to the
documented unavailable or unhealthy state after the bounded threshold, and
returns to healthy after input resumes without repeated transition spam.

Result: [ ]

## Archive round trip

Run this against at least one real backend before each release: an S3 bucket
(AWS, Cloudflare R2, Backblaze B2 or a LAN MinIO) or a WebDAV server (Nextcloud
or a NAS). Use a test bucket or folder with no real recordings.

Steps:

1. Add the target in **Archive targets** with `retention: copy` and press
   **Test connection**; confirm it succeeds and leaves no probe object behind.
2. Replay a short test recording so one call finishes. After the CAD window,
   confirm the job reaches `done` on the health page and in the delivery log.
3. In the bucket or folder, confirm the recording and its `.json` sidecar are
   under the expected path, the sidecar validates against
   `docs/schemas/tonewatch-call-1.schema.json`, and its `sha256` matches
   `sha256sum` of the downloaded recording.
4. Stop ToneWatch while a second call's upload is running, start it again, and
   confirm the job finishes with no duplicate objects.
5. Switch the target to `retention: offload`, finish one more call, and confirm
   the local file is removed only after the job is `done`, and that the
   recording still plays in the UI through the archive.
6. Run **Backfill** for the test date range; confirm the preview count matches
   and that no call is uploaded twice.

Expected results: test connection, upload, verify, resume, offload and
backfill all behave as documented, and no credential appears in the UI, logs,
export or support bundle.

Result: [ ]

## Google Drive archive

The Drive backend is tested in CI against an in-process fake of the Drive v3
API. Run this once against real Google Drive before a release that changes it.
Use a test Google account and a test Shared Drive with no real recordings.

Steps:

1. In a test Google Cloud project, enable the Google Drive API and create a
   service account with a JSON key.
2. Create a Shared Drive, add the service account's email as a Content manager,
   and copy the Shared Drive id from its URL.
3. Add a `gdrive` entry to `archive_targets` through `PUT /api/config` with
   `auth: service_account`, the key JSON as `service_account_json`, the Shared
   Drive id as `shared_drive_id`, and the default `folder: ToneWatch`.
4. Replay a short test recording so one call finishes, and wait for its archive
   job to reach `done`.
5. In the Drive UI, open `ToneWatch/<agency>/<yyyy>/<mm>/<dd>/` and check that the
   recording and its `.json` sidecar are there, and that the sidecar's `sha256`
   matches `sha256sum` of the downloaded recording.
6. Trigger a late CAD enrichment (or requeue the job) and confirm the `.json`
   file keeps the same file id (same sharing link) and that no second file with
   the same name appears.
7. Repeat steps 3 to 5 with `auth: refresh_token`, using an OAuth desktop-app
   client id, client secret and a refresh token for a test account, without
   `shared_drive_id` (files go to My Drive).
8. Delete the service account key in Google Cloud and finish one more call.

Expected results: uploads create each folder once; overwrites keep one file
per name; jobs reach `done` only after Drive's checksums match; the deleted key
fails with a non-retryable
`invalid_grant` error that contains no key material; `GET /api/config`, the
export and the support bundle show `[REDACTED]` for every Drive secret.

Result: [ ]
