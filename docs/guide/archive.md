# Archive calls to cloud storage

ToneWatch can copy every finished call, the recording and a JSON metadata
sidecar, to remote storage: any S3-compatible store (AWS S3, MinIO, Cloudflare
R2, Backblaze B2), a WebDAV server (Nextcloud, ownCloud, a NAS), or Google
Drive. Archiving runs in the background from a durable outbox, so a restart or
an unreachable store never loses a call and never delays an alert.

Add targets under **Settings → Archive targets** (or `POST /api/archive-targets`).
Credentials are write-only: the UI and API show `[REDACTED]` once a secret is
stored, and sending `[REDACTED]` back keeps the stored value. Use **Test
connection** after saving: it writes a small probe object, reads it back,
checks it, and deletes it.

## What gets written

Each call becomes two objects under the target's path template:

- `<key>.mp3` (or `.opus`, `.wav`): the recording, byte-identical to the local file.
- `<key>.json`: the sidecar, `schema: tonewatch.call/1`. It holds the call ID,
  source, tone sets and matched frequencies, start, end and duration, the agency,
  any CAD incident (including the address), any transcript, the recording's
  SHA-256, size and codec, and the ToneWatch version. The schema is published at
  [tonewatch-call-1.schema.json](../schemas/tonewatch-call-1.schema.json).

With `index_jsonl` on, ToneWatch also appends one line per call to
`index/<yyyy-mm-dd>.jsonl`, so the archive is browsable without ToneWatch.

The upload waits until the recording is closed and the CAD late-enrichment window
has passed, so the sidecar is complete. If CAD enrichment or a transcript arrives
later, only the sidecar is rewritten. Every object is verified by size and
SHA-256 before the job is marked done, and re-running a job never duplicates an
object.

### Path template

The default is `{agency}/{yyyy}/{mm}/{dd}/{started_at:%H%M%S}_{tone_set}_{call_id}`.
Placeholders: `agency`, `tone_set`, `source`, `call_id`, `yyyy`, `mm`, `dd`, and
`started_at` (which accepts a `strftime` format). Dates are UTC. The template
must contain `{call_id}`, and literal text may only use letters, digits, `.`,
`_`, `-` and `/`. A call without an agency uses `unassigned`.

## S3-compatible storage

| Setting | Meaning |
| --- | --- |
| `bucket`, `region` | Bucket name and region (`us-east-1` by default). |
| `endpoint_url` | Leave empty for AWS. Set it for MinIO, R2 or B2. |
| `path_style` | Use `https://host/bucket/key` addressing; MinIO usually needs it. |
| `access_key_id`, `secret_access_key` | An access key limited to this bucket. |
| `sse`, `storage_class` | Optional server-side encryption (`AES256` or `aws:kms`) and storage class. |

- **AWS S3:** create a bucket and an IAM user whose policy allows only
  `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on `arn:aws:s3:::<bucket>/*`.
- **MinIO:** set `endpoint_url` to the MinIO API URL and turn on `path_style`.
  A LAN address needs `allow_private_endpoint`, and plain `http://` needs
  `allow_insecure_http`.
- **Cloudflare R2:** `endpoint_url` is `https://<account-id>.r2.cloudflarestorage.com`
  and `region` is `auto`. Create an R2 API token with object read and write on
  the bucket.
- **Backblaze B2:** use the bucket's S3 endpoint, such as
  `https://s3.us-west-004.backblazeb2.com`, with the matching region
  (`us-west-004`) and an application key restricted to the bucket.

## WebDAV (Nextcloud, ownCloud, NAS)

Set `url` to the WebDAV collection, a `username`, and an `app_password`. For
Nextcloud the URL is `https://<host>/remote.php/dav/files/<user>/`; create an
app password under **Personal settings → Security**. `base_path` is an optional
folder below the URL. Missing folders are created with `MKCOL`. A NAS on the LAN
needs `allow_private_endpoint` (and `allow_insecure_http` without TLS).

## Google Drive

There is no browser sign-in inside the container. Choose one of two modes:

- **Service account with a Shared Drive (recommended).** In Google Cloud, create
  a service account and a JSON key, and enable the Drive API. Add the service
  account's email as a **Content manager** of a Shared Drive. Paste the whole
  JSON key into `service_account_json` and set `shared_drive_id` (the ID in the
  Shared Drive's URL). Service accounts have no storage of their own, so a Shared
  Drive is required.
- **OAuth refresh token.** Create an OAuth client of type "Desktop app", obtain a
  refresh token for the Drive scope with any OAuth tool you trust, and paste
  `client_id`, `client_secret` and `refresh_token`. Files then count against
  that user's quota.

`folder` (default `ToneWatch`) is created under `parent_folder_id`, or at the
root of the drive. Deleted probe objects go to the Drive trash.

## Copy or offload

Each target has a `retention` mode:

- **`copy`** (default): the local recording stays, and local retention is unchanged.
- **`offload`**: after the recording and the sidecar are uploaded **and
  verified**, ToneWatch deletes the local recording file and marks the recording
  as archived. Playback in the UI and `GET /api/recordings/<id>` then fetches the
  file from the archive through ToneWatch (still authenticated, and checked
  against the stored SHA-256). If the archive cannot serve it, the API answers
  `409` with "archived to <target>".

Offload is careful about data loss:

- Nothing is deleted before the upload verified. A failed verify keeps the file.
- The verified state and the job's `done` state are written in one database
  commit. If ToneWatch stops between that commit and the delete, the delete
  finishes on the next start.
- When several targets archive the same call, the file is deleted only after
  every other job for that call has settled.
- Only files inside the recordings root are ever deleted.
- Local retention does not try to delete offloaded files again; it removes an
  offloaded recording's database row only by age.

A later job that needs the local file (for example a backfill to a second
target) fails with "recording was offloaded" instead of uploading anything.

## Filters

`filters.sources`, `filters.tone_sets` and `filters.agencies` limit a target to
some calls; empty lists mean all. `filters.skip_drills` (on by default) skips
administrative drills.

## Backfill

To archive calls recorded before a target existed, open **Backfill** on the
archive targets page, choose a target and a date range, and press **Preview**.
The preview shows how many calls and bytes would be queued, how many already
have a job for the target, and how many the target's filters exclude. **Queue**
then adds the jobs. Backfill is idempotent: calls that already have a job for
the target are never queued twice. One backfill covers at most 10,000 calls.

## Monitoring

- **Health** (**Admin → System health**) shows, per target, the queue depth,
  bytes pending, the age of the oldest pending job, the last success, the last
  error (credentials removed), and consecutive failures. `/metrics` exposes
  `tonewatch_archive_queue_depth`, `tonewatch_archive_bytes_pending`,
  `tonewatch_archive_oldest_pending_seconds` and
  `tonewatch_archive_consecutive_failures`.
- **Admin alerts** fire through the admin alert targets when a target reaches
  `admin_alerts.archive_failures` consecutive failures (default 5), or when its
  oldest pending job is older than `admin_alerts.archive_backlog_hours`
  (default 6). A recovery message follows when the condition clears.
- **Delivery log** (**Admin → Deliveries**, kind **Archive uploads**) lists every
  attempt with the target, call, object key, bytes, result, and error. **Retry**
  requeues a failed or cancelled job from the start.
- **Events:** each verified upload publishes `call_archived` on MQTT
  (`tonewatch/<instance>/archived`) and on the WebSocket stream, and
  `GET /api/calls/<id>` lists each target's archive status, so Home Assistant can
  show "archived to ...".

Removing or disabling a target cancels its queued jobs (status `cancelled`).
Re-enable the target and use **Retry** or **Backfill** to queue them again.

## Privacy and retention

The sidecar contains CAD incident details, including addresses and cross
streets, and any call transcript. Once uploaded, recordings, addresses, and
transcripts follow the **remote store's** retention and access rules, not
ToneWatch's: local retention never deletes archived objects. Set a lifecycle
rule on the bucket or folder if you need archived calls to expire, and limit who
can read it. Endpoint URLs go through the same SSRF policy as webhooks; a
private-range endpoint needs an explicit `allow_private_endpoint`.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Test connection: "endpoint rejected" | The host resolves to a private or blocked address. Set `allow_private_endpoint` for a LAN store, or `allow_insecure_http` for `http://`. |
| `HTTP 403 AccessDenied` (S3) | The key cannot write to the bucket, or the region is wrong. |
| `HTTP 401` (WebDAV) | Wrong username or app password. |
| "service accounts have no Drive storage" | Set `shared_drive_id` and add the service account to that Shared Drive. |
| "did not verify by size and sha256" | A proxy or the store changed the object. The job retries with backoff. |
| Jobs stay queued | The CAD window has not passed yet, or the target keeps failing; check the delivery log. |
| "job exceeded max_age_hours" | The store was unreachable for longer than `max_age_hours` (72 by default). Retry the job after fixing the store. |
