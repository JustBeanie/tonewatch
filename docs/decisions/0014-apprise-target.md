# ADR 0014: Apprise notification target

## Status

Accepted for v0.7.0: `AppriseTarget` alert target backed by Apprise 2.4.0.

## Decision

ToneWatch adds `apprise>=2.4.0` (BSD-2-Clause) as a runtime dependency and an
`apprise` alert target. One dependency covers ntfy, Pushover, Telegram,
Discord, Slack, Matrix, Gotify, email, and many SMS gateways, which users
without Home Assistant need to reach phones directly.

## Measured size

Measured on 2026-12-18 by installing `apprise==2.4.0` for CPython 3.13 on
`x86_64-manylinux_2_28` into an empty target directory with `uv pip install
--target` and summing file bytes. The image builder does not compile bytecode
and deletes `__pycache__`, so these source-only sizes match what the image
carries (before `strip` on charset-normalizer's shared objects).

| Package | Version | Installed bytes | Already in the runtime image? |
| --- | --- | ---: | --- |
| apprise | 2.4.0 | 9,024,603 | no |
| charset-normalizer | 3.5.3 (lock: 3.5.1) | 710,596 | no |
| oauthlib | 4.0.1 | 529,903 | no |
| urllib3 | 2.8.1 (lock: 2.8.0) | 456,244 | no |
| markdown | 3.11.4 (lock: 3.10.3) | 375,212 | no |
| requests | 2.34.2 | 234,577 | no |
| requests-oauthlib | 2.0.0 | 68,155 | no |
| **New total** | | **11,399,290** | |

`certifi`, `click`, `idna`, `pyyaml`, and `tzdata` are already runtime
dependencies. `requests`, `urllib3`, `charset-normalizer`, and `markdown` were
already in `uv.lock` for development tools only; `oauthlib` and
`requests-oauthlib` are new to the lock. Of Apprise's own 9.0 MB, plugins are
4.7 MB, translations (`i18n`) 2.2 MB, and bundled icons 0.7 MB.

The CI size gate measured the image at 114,116,910 bytes before this change,
against the 350,000,000-byte budget, so the roughly 11.4 MB increase fits
without trimming. Removing Apprise's translations or unused plugins in the
builder stage would save up to about 6 MB if the budget tightens later; that is
not done now because Apprise discovers plugins by scanning its package
directory and trimming would need its own verification.

## Security design

- Every Apprise URL is a secret. The field is `url_secrets`, so the existing
  key-based `mask_secrets`/`restore_secrets` path masks it everywhere and
  restores it on PUT. The model accepts the `[REDACTED]` placeholder only so a
  GET/PUT round trip validates; restoration replaces it before saving.
- Configuration validation errors hide input values (`hide_input_in_errors`
  on `AppConfig`, `AppriseTarget`, and the alert-target route adapters), so a
  rejected update never echoes a restored URL.
- Scheme allowlist: `ntfys`, `pover`, `tgram`, `mailtos`, `discord`, `slack`,
  `gotifys`, `matrixs`, `jsons` by default. Others need a per-target
  `extra_schemes` opt-in. `file` is never allowed, and the local-file URL
  arguments `attach`, `pgp`, `pgppub`, and `pgpprv` are rejected.
- Before each send the plugin's network host (SMTP host for email) is resolved
  and every address must pass the `alerts/urlsafety.py` policy; private
  addresses need `allow_private_hosts`. Fixed vendor endpoints are not
  resolved. Redirects are disabled on the asset and on each plugin.
  Loopback stays blocked unless the operator sets the test-only
  `TONEWATCH_APPRISE_ALLOW_LOOPBACK` setting, which the integration tests use
  for a 127.0.0.1 sink.
- Templates use a fixed placeholder set and a single-pass regex lookup; no
  `str.format`, Jinja, or attribute access. Apprise's own templating is
  disabled (`allow_templates=False`) and persistent storage is memory-only.
- Apprise, urllib3, and oauthlib loggers do not propagate, because they log
  request paths and service responses that contain URL secrets.
- Apprise is synchronous: parsing and sending run in `asyncio.to_thread`
  behind a per-URL timeout.

## Residual risk

Apprise opens its own connections, so the address it connects to is not pinned
to the address ToneWatch validated. A hostile DNS server could answer
differently between the check and the send (DNS rebinding). Webhooks avoid
this with a pinned transport; Apprise offers no such hook. The exposure is
limited to authenticated configuration writers, and is documented in the user
guide.

A timed-out send leaves its worker thread running until Apprise's own socket
timeouts (4 seconds connect and read by default) end it.
