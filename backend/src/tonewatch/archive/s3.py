"""Minimal S3-compatible client: SigV4-signed PUT, HEAD, GET and DELETE over httpx."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote

import httpx

from tonewatch.alerts.urlsafety import PinnedIPTransport, UnsafeURL, resolve_and_validate
from tonewatch.archive.backend import ArchiveError, ObjectStat, PutResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from tonewatch.config.models import S3ArchiveTarget

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
HTTP_OK_MAX = 299
HTTP_NOT_FOUND = 404
HTTP_SERVER_ERROR = 500
_ERROR_CODE = re.compile(r"<Code>([^<]{1,100})</Code>")
_RETRYABLE_4XX = frozenset({408, 409, 429})


@dataclass(frozen=True)
class _Reply:
    status_code: int
    headers: httpx.Headers
    content: bytes


def _hmac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


def uri_encode(value: str, *, keep_slash: bool) -> str:
    """Percent-encode everything except RFC 3986 unreserved characters (and '/' in paths)."""
    return quote(value, safe="-_.~/" if keep_slash else "-_.~")


def sign_v4(
    method: str,
    *,
    host: str,
    path: str,
    query: dict[str, str],
    headers: dict[str, str],
    payload_sha256: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    now: datetime,
    service: str = "s3",
) -> dict[str, str]:
    """Return the request headers plus a SigV4 ``Authorization`` header.

    ``path`` must already be URI-encoded. Every supplied header is signed.
    """
    amz_date = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    signed = {name.lower(): " ".join(str(value).split()) for name, value in headers.items()}
    signed.update({"host": host, "x-amz-date": amz_date, "x-amz-content-sha256": payload_sha256})
    names = sorted(signed)
    canonical_query = "&".join(
        f"{uri_encode(key, keep_slash=False)}={uri_encode(value, keep_slash=False)}"
        for key, value in sorted(query.items())
    )
    canonical_request = "\n".join(
        [
            method,
            path,
            canonical_query,
            "".join(f"{name}:{signed[name]}\n" for name in names),
            ";".join(names),
            payload_sha256,
        ]
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    key = _hmac(("AWS4" + secret_access_key).encode("utf-8"), day)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    signed["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return signed


def _host_header(url: httpx.URL) -> str:
    host = url.host
    rendered = f"[{host}]" if ":" in host else host
    # Mirror PinnedIPTransport, which rewrites Host after DNS pinning.
    if url.port is not None and url.port not in (80, 443):
        rendered = f"{rendered}:{url.port}"
    return rendered


class S3Backend:
    """Archive backend for AWS S3 and S3-compatible stores (MinIO, R2, B2)."""

    transport_factory: ClassVar[Callable[[], httpx.AsyncBaseTransport]] = httpx.AsyncHTTPTransport

    def __init__(
        self,
        target: S3ArchiveTarget,
        *,
        resolver: Callable[..., Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Derive the virtual-host or path-style origin for one bucket."""
        self.target = target
        self._resolver = resolver
        self._clock = clock or (lambda: datetime.now(UTC))
        endpoint = httpx.URL(target.endpoint_url or f"https://s3.{target.region}.amazonaws.com")
        base_path = endpoint.path.rstrip("/")
        port = f":{endpoint.port}" if endpoint.port is not None else ""
        host = endpoint.host if target.path_style else f"{target.bucket}.{endpoint.host}"
        self._origin = f"{endpoint.scheme}://{host}{port}"
        self._prefix = f"{base_path}/{target.bucket}" if target.path_style else base_path
        self._schemes = frozenset({"https", "http"} if target.allow_insecure_http else {"https"})

    def _redact(self, value: str) -> str:
        for secret in (self.target.secret_access_key, self.target.access_key_id):
            value = value.replace(secret, "[REDACTED]")
        return value[:500]

    async def _send(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> _Reply:
        path = uri_encode(f"{self._prefix}/{key}", keep_slash=True)
        url = httpx.URL(self._origin + path)
        try:
            resolved = await resolve_and_validate(
                url,
                schemes=self._schemes,
                allow_private=self.target.allow_private_endpoint,
                resolver=self._resolver,
            )
        except UnsafeURL as exc:
            raise ArchiveError(
                f"S3 endpoint rejected: {exc}", retryable="did not resolve" in str(exc)
            ) from exc
        signed = sign_v4(
            method,
            host=_host_header(url),
            path=path,
            query={},
            headers=headers or {},
            payload_sha256=hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256,
            access_key_id=self.target.access_key_id,
            secret_access_key=self.target.secret_access_key,
            region=self.target.region,
            now=self._clock(),
        )
        client = httpx.AsyncClient(
            transport=PinnedIPTransport(resolved, type(self).transport_factory()),
            follow_redirects=False,
            timeout=60.0,
            trust_env=False,
        )
        try:
            request = client.build_request(method, url, headers=signed, content=body or None)
            response = await client.send(request, stream=True)
            try:
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise ArchiveError("S3 response exceeds the size limit", retryable=False)
            finally:
                await response.aclose()
        except httpx.HTTPError as exc:
            raise ArchiveError(self._redact(f"S3 {method} failed: {exc}")) from exc
        finally:
            await client.aclose()
        return _Reply(response.status_code, response.headers, bytes(data))

    def _raise_for(self, method: str, response: _Reply) -> None:
        if response.status_code <= HTTP_OK_MAX:
            return
        match = _ERROR_CODE.search(response.content[:4096].decode("utf-8", errors="replace"))
        code = f" {match.group(1)}" if match else ""
        raise ArchiveError(
            self._redact(f"S3 {method} returned HTTP {response.status_code}{code}"),
            retryable=response.status_code >= HTTP_SERVER_ERROR
            or response.status_code in _RETRYABLE_4XX,
        )

    async def put(self, key: str, body: bytes, *, content_type: str, sha256: str) -> PutResult:
        """Upload one object in a single PUT, storing its sha256 as user metadata."""
        headers = {"content-type": content_type, "x-amz-meta-sha256": sha256}
        if self.target.sse is not None:
            headers["x-amz-server-side-encryption"] = self.target.sse
        if self.target.storage_class is not None:
            headers["x-amz-storage-class"] = self.target.storage_class
        response = await self._send("PUT", key, body=body, headers=headers)
        self._raise_for("PUT", response)
        etag = response.headers.get("etag")
        return PutResult(etag.strip('"') if etag else None)

    async def stat(self, key: str) -> ObjectStat | None:
        """HEAD one object."""
        response = await self._send("HEAD", key)
        if response.status_code == HTTP_NOT_FOUND:
            return None
        self._raise_for("HEAD", response)
        etag = response.headers.get("etag")
        return ObjectStat(
            size=int(response.headers.get("content-length", "-1")),
            sha256=response.headers.get("x-amz-meta-sha256"),
            etag=etag.strip('"') if etag else None,
        )

    async def get(self, key: str) -> bytes | None:
        """GET one bounded object body."""
        response = await self._send("GET", key)
        if response.status_code == HTTP_NOT_FOUND:
            return None
        self._raise_for("GET", response)
        return response.content

    async def delete(self, key: str) -> None:
        """DELETE one object; a missing key counts as deleted."""
        response = await self._send("DELETE", key)
        if response.status_code != HTTP_NOT_FOUND:
            self._raise_for("DELETE", response)

    async def probe(self) -> None:
        """Write, verify and delete a small probe object."""
        body = b"tonewatch archive probe\n"
        digest = hashlib.sha256(body).hexdigest()
        key = f".tonewatch-probe-{secrets.token_hex(8)}"
        await self.put(key, body, content_type="text/plain", sha256=digest)
        try:
            stat = await self.stat(key)
            if stat is None or stat.size != len(body) or stat.sha256 != digest:
                raise ArchiveError("S3 probe object did not verify", retryable=False)
        finally:
            await self.delete(key)

    async def aclose(self) -> None:
        """Nothing to release: each request uses its own pinned client."""
