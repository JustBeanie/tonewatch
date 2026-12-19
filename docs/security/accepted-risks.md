# Accepted security risks

Any suppression must reference an entry below and expire no more than 90 days
after it is recorded.

## AR-001 — Windows token-file ACL verification

- Recorded: 2026-09-11
- Expires: 2027-03-03
- Owner: ToneWatch maintainers
- Risk: Windows does not expose POSIX mode bits, and the application does not
  yet call a native owner-only ACL API for the token file.
- Scope: Windows native packaging only; POSIX startup enforces `0600`.
- Mitigation: Keep the Windows data directory owner-private until native ACL
  enforcement is added.

## AR-002 — Zeroconf metadata disclosure

- Recorded: 2026-09-11
- Expires: 2027-03-03
- Owner: ToneWatch maintainers
- Risk: The optional Zeroconf responder exposes limited service metadata to the
  local network; this is not an authentication or bearer-token disclosure.
- Scope: Zeroconf-enabled deployments on the local network.
- Mitigation: The TXT record omits the API token, and the responder remains
  optional and disabled in addon mode.

## AR-003 - DNS rebinding TOCTOU window

- Recorded: 2026-09-11
- Expires: 2027-03-03
- Owner: ToneWatch maintainers
- Risk: A DNS answer can change between Python validation and FFmpeg's socket
  connect; option (a) preserves the hostname so HTTP Host, HTTPS SNI, and
  certificate checks remain correct, but cannot eliminate that small TOCTOU
  window without breaking name-based feeds.
- Scope: HTTP, HTTPS, and RTSP stream reconnects.
- Mitigation: Resolve immediately before every open and every HTTP redirect;
  reject unsafe answers and set FFmpeg max_redirects=0.

## AR-004 - Windows TLS custom-CA behavior

- Recorded: 2026-09-11
- Expires: 2027-03-03
- Owner: ToneWatch maintainers
- Risk: The Windows PyAV 18.1.0 / libavformat 62.12 Schannel backend ignores
  FFmpeg's `ca_file` option and validates certificates only through the Windows
  certificate store.
- Scope: Windows HTTPS stream feeds using a private CA; public-CA feeds and
  certificate verification itself remain supported.
- Mitigation: The decoder explicitly requests `tls_verify=1`; deployments with
  a private CA install it in the Windows certificate store. The portable TLS
  regression test checks refusal of a self-signed certificate and records the
  platform-specific custom-CA result.

## AR-005 - Deployment TLS and HSTS

- Recorded: 2026-09-11
- Expires: 2027-03-03
- Owner: ToneWatch maintainers
- Risk: ToneWatch is a plain-HTTP local service and does not emit
  `Strict-Transport-Security`; TLS termination and HSTS are deployment concerns
  for a reverse proxy or Home Assistant ingress.
- Scope: Browser-facing deployments outside a trusted local network.
- Mitigation: M12 deployment documentation must specify HTTPS termination and
  HSTS at the reverse proxy before exposing ToneWatch to untrusted networks.

## AR-006 - braces stack-exhaustion advisory with no fixed release

- Recorded: 2026-10-22
- Expires: 2027-01-20
- Owner: ToneWatch maintainers
- Risk: `braces` 3.0.3 (GHSA-vfj7-8cjw-p6xm) can overflow the call stack on
  deeply nested brace patterns. No fixed release exists, and `micromatch` 4.0.8
  (latest) still requires it.
- Scope: Web development tooling only, via `markdownlint-cli2` -> `globby` ->
  `fast-glob` -> `micromatch`. It is not part of the built UI or the container.
- Mitigation: Glob patterns come from repository configuration, never from
  users. The OSV-Scanner ignore in `.github/osv-scanner.toml` cites this entry
  and expires with it; recheck for a `braces` or `micromatch` fix before then.

## AR-007 - Apprise DNS answer can change after the destination check

- Recorded: 2026-12-18
- Expires: 2027-03-18
- Owner: ToneWatch maintainers
- Risk: Apprise opens its own connections through `requests`, so ToneWatch
  cannot pin the address it validated. A DNS server that changes its answer
  between `check_destination` and the send could steer a self-hosted Apprise
  service (ntfy, Gotify, Matrix, JSON, SMTP) to an address the policy refuses.
- Scope: Apprise targets whose URL names a self-hosted server; fixed vendor
  endpoints are not resolved by name from the URL.
- Mitigation: Every resolved candidate must pass the policy, redirects are off,
  the window is a single notification, and `docs/guide/apprise.md` tells users
  to point Apprise only at DNS they trust. Recheck for a supported way to pin the
  connection, such as a transport hook in Apprise, before this expires.

## AR-008 - Add-on USB and /media write access

- Recorded: 2026-12-18
- Expires: 2027-03-18
- Owner: ToneWatch maintainers
- Risk: The Home Assistant add-on declares `usb: true`, which exposes every USB
  device to the container, and maps `/media` read-write, which is wider than the
  `/media/tonewatch` folder it uses.
- Scope: Home Assistant add-on installs only.
- Mitigation: RTL-SDR dongles are opened through libusb and their device path
  changes when they are replugged, so a fixed `devices` list breaks them; the
  Supervisor cannot map a single `/media` subfolder. The add-on declares no
  `privileged`, `full_access`, `host_network`, `hassio_api`, or
  `homeassistant_api`, and publishes no host port. Revisit when the Supervisor
  supports narrower USB or media grants, and add the manifest privilege test
  (ADDON-01 in `s6-ha-review.md`).
