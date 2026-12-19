# ADR 0013: Archive storage backends

## Status

Accepted for the archive foundation (S3). WebDAV and Google Drive follow the
per-backend plan below.

## Context

Finished calls (recording plus a `tonewatch.call/1` JSON sidecar) are copied to
remote storage: S3-compatible stores first, then WebDAV and Google Drive. The
container image has a 350,000,000-byte budget; the CI size gate measured the
current image at 114,116,910 bytes. Size is not a hard limit today, but every
new runtime dependency is shipped to every install, adds a supply-chain and
license surface, and must work on the Windows build and arm64.

The archive needs only a handful of operations per backend: create or
overwrite an object, read its size and stored hash, read a small object (the
optional daily index), delete, and a write/verify/delete probe. Uploads are
single requests: recordings are capped at `max_s` (300 s by default), a few MB.

## Measurement

Each candidate was installed into an empty throwaway directory with
`uv pip install --target <dir> --python-platform x86_64-manylinux_2_28
--python-version 3.13 <package>`, and the directory was measured with
`du -sb` (apparent bytes, including transitive dependencies) on 2026-12-18.

| Candidate | Resolved versions | Installed bytes | New to ToneWatch |
|---|---|---:|---|
| Apache OpenDAL Python binding (s3, webdav, gdrive in one wheel) | opendal 0.48.0 | 51,256,855 | all of it |
| aiobotocore (S3) | aiobotocore 3.10.0, botocore 1.43.117, aiohttp 3.14.5, plus 14 helpers | 34,680,509 | almost all (botocore alone is 20,342,120) |
| webdav4 (WebDAV) | webdav4 0.11.0, python-dateutil 4.0.0 (httpx, anyio and others already present) | 3,162,032 closure | about 438,110 (webdav4 and python-dateutil) |
| google-api-python-client (Drive) | google-api-python-client 2.204.1, google-auth 2.63.7, protobuf 7.37.1, cryptography 51.0.1, plus 18 more | 139,869,526 | almost all |
| google-auth only (service-account JWT signing) | google-auth 2.63.7, cryptography 51.0.1, pyasn1 0.6.5, pyasn1-modules 0.4.2, cffi 2.1.1, pycparser 3.12 | 18,642,420 | about 15.5 MB is cryptography |
| Minimal clients on the existing `httpx` | none | 0 | none |

## Decision

Use small in-tree clients on the existing `httpx` dependency, behind an
`ArchiveBackend` protocol (`put`, `stat`, `get`, `delete`, `probe`, `aclose`) in
`tonewatch.archive.backend`. The library choice stays behind that interface, so a
backend can be swapped for a library later without touching the outbox.

- **S3 (this change):** AWS Signature Version 4 signing in
  `tonewatch.archive.s3` (about 100 lines). Before building on it, the signer was
  checked against botocore 1.43.117's `S3SigV4Auth` in a throwaway environment for
  PUT, HEAD and DELETE requests with metadata headers, non-default ports, spaces and
  non-ASCII keys (identical `Authorization` headers), and a unit test pins the
  published AWS "GET Object" example signature. Requests use the payload's
  SHA-256 as `x-amz-content-sha256`, so the server rejects a body that changed in
  transit; ToneWatch then verifies with `HEAD` (size and `x-amz-meta-sha256`) and,
  where the ETag is an MD5 (single-part PUT without SSE-KMS), the ETag.
- **WebDAV (next):** plain `httpx` with `PUT`, `MKCOL` for missing folders,
  `PROPFIND` (depth 0) for size, `GET` and `DELETE`; the SHA-256 is stored in the
  sidecar and re-checked by downloading small objects only when the server lacks
  a usable `getcontentlength`. webdav4 would add only about 0.44 MB, but it hides
  the request layer that the SSRF-pinned transport needs.
- **Google Drive (after WebDAV):** plain `httpx` against the Drive v3 REST API
  (`files.create` with `uploadType=multipart`, `files.list` by name in the target
  folder, `files.update`, `files.delete`, and `md5Checksum`/`size` for verify).
  An OAuth installed-app refresh token needs no extra dependency. A service
  account needs RS256 JWT signing; that is the one place a library is worth it,
  and `google-auth` (or `cryptography` directly, about 15.5 MB) will be measured
  again when that backend lands. google-api-python-client (about 140 MB) is
  rejected.

## Why not OpenDAL

OpenDAL covers all three services in one wheel, but it is the largest single
addition (51 MB), its HTTP stack is native Rust code that cannot use
ToneWatch's DNS-pinned `PinnedIPTransport`, so the private-range and
rebinding protections in `alerts/urlsafety.py` would not apply to archive
traffic, and its Python binding is still pre-1.0. aiobotocore has the same
transport problem plus 35 MB of dependencies, most of it the botocore service
models for hundreds of AWS APIs ToneWatch never calls.

## Consequences

- No new runtime dependencies for S3. `jsonschema` is added to the dev group only,
  for the sidecar schema test.
- ToneWatch owns the signing code. It is small and covered by the AWS example
  vector, the in-process fake store in the unit tests, and the MinIO contract
  tests in CI.
- Multipart upload is not implemented. Single PUTs allow up to 5 GiB, far above
  the recording cap. If larger objects are ever needed, multipart is an addition
  to `S3Backend`, not a new dependency.
- The CI contract job uses `bitnamilegacy/minio:2025.7.23-debian-12-r5`, pinned by
  index digest `sha256:6dabb4a2088c9a79908de3bc05f4586c23ad2182c8908e7e3acbf61c1467fb20`
  (read from the Docker Hub registry on 2026-12-18). The upstream `minio/minio`
  repository refused anonymous pulls when this was checked.
