"""Minimal WebDAV client: PUT, MKCOL, PROPFIND, GET and DELETE over the pinned transport.

The stored SHA-256 is verified by downloading the object and hashing the stream, not by
a dead property: PROPPATCH support varies (``rclone serve webdav`` and other servers
built on Go's ``x/net/webdav`` refuse custom properties), while GET works everywhere.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote

import httpx

from tonewatch.archive import httpclient
from tonewatch.archive.backend import ArchiveError, ObjectStat, PutResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from tonewatch.config.models import WebDavArchiveTarget

MAX_STAT_BYTES = 1024 * 1024 * 1024
MAX_PROPFIND_BYTES = 1024 * 1024
HTTP_MULTI_STATUS = 207
HTTP_METHOD_NOT_ALLOWED = 405
_PARENT_MISSING = frozenset({404, 409})
_LENGTH = re.compile(r"<(?:[\w.-]+:)?getcontentlength\b[^>]*>\s*(\d{1,19})\s*<", re.IGNORECASE)
_COLLECTION = re.compile(r"<(?:[\w.-]+:)?collection\b", re.IGNORECASE)
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop><d:getcontentlength/><d:resourcetype/>'
    b"</d:prop></d:propfind>"
)


class WebDavBackend:
    """Archive backend for WebDAV servers (Nextcloud, ownCloud, NAS appliances)."""

    transport_factory: ClassVar[Callable[[], httpx.AsyncBaseTransport]] = httpx.AsyncHTTPTransport

    def __init__(
        self, target: WebDavArchiveTarget, *, resolver: Callable[..., Any] | None = None
    ) -> None:
        """Remember the collection root and precompute the Basic credentials."""
        self.target = target
        self._resolver = resolver
        self._root = str(httpx.URL(target.url)).rstrip("/")
        self._base = [segment for segment in target.base_path.split("/") if segment]
        token = f"{target.username}:{target.app_password}".encode()
        self._basic = base64.b64encode(token).decode("ascii")

    def _redact(self, value: str) -> str:
        for secret in (self._basic, self.target.app_password):
            value = value.replace(secret, "[REDACTED]")
        return value[:500]

    def _url(self, segments: list[str], *, collection: bool = False) -> str:
        path = "/".join(quote(segment, safe="-_.~") for segment in segments)
        return f"{self._root}/{path}{'/' if collection else ''}"

    def _segments(self, key: str) -> list[str]:
        return [*self._base, *key.split("/")]

    async def _send(
        self,
        method: str,
        segments: list[str],
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        collection: bool = False,
        max_bytes: int = httpclient.MAX_RESPONSE_BYTES,
        sink: Callable[[bytes], None] | None = None,
    ) -> httpclient.Reply:
        return await httpclient.send(
            method,
            self._url(segments, collection=collection),
            label="WebDAV",
            redact=self._redact,
            transport_factory=type(self).transport_factory,
            headers={"authorization": f"Basic {self._basic}", **(headers or {})},
            content=content,
            allow_private=self.target.allow_private_endpoint,
            allow_http=self.target.allow_insecure_http,
            resolver=self._resolver,
            max_bytes=max_bytes,
            sink=sink,
        )

    def _raise_for(self, method: str, reply: httpclient.Reply) -> None:
        if reply.status_code <= httpclient.HTTP_OK_MAX:
            return
        raise ArchiveError(
            self._redact(f"WebDAV {method} returned HTTP {reply.status_code}"),
            retryable=httpclient.is_retryable_status(reply.status_code),
        )

    async def _make_collections(self, folders: list[str]) -> None:
        """MKCOL each parent from the top; 405 means the collection already exists."""
        for depth in range(1, len(folders) + 1):
            reply = await self._send("MKCOL", folders[:depth], collection=True)
            if reply.status_code != HTTP_METHOD_NOT_ALLOWED:
                self._raise_for("MKCOL", reply)

    async def put(self, key: str, body: bytes, *, content_type: str, sha256: str) -> PutResult:
        """PUT one object, creating missing parent collections on the first 404 or 409."""
        del sha256  # Verified by hashing the stored object in ``stat``.
        segments = self._segments(key)
        headers = {"content-type": content_type}
        reply = await self._send("PUT", segments, headers=headers, content=body)
        if reply.status_code in _PARENT_MISSING and len(segments) > 1:
            await self._make_collections(segments[:-1])
            reply = await self._send("PUT", segments, headers=headers, content=body)
        self._raise_for("PUT", reply)
        # WebDAV ETags are opaque (often not an MD5 of the content), so none is reported.
        return PutResult(None)

    async def stat(self, key: str) -> ObjectStat | None:
        """PROPFIND (depth 0) for existence and size, then hash a streamed GET."""
        segments = self._segments(key)
        reply = await self._send(
            "PROPFIND",
            segments,
            headers={"depth": "0", "content-type": "application/xml; charset=utf-8"},
            content=_PROPFIND_BODY,
            max_bytes=MAX_PROPFIND_BYTES,
        )
        if reply.status_code == httpclient.HTTP_NOT_FOUND:
            return None
        self._raise_for("PROPFIND", reply)
        text = reply.content.decode("utf-8", errors="replace")
        if reply.status_code == HTTP_MULTI_STATUS and _COLLECTION.search(text):
            raise ArchiveError(f"WebDAV key {key} is a collection", retryable=False)
        match = _LENGTH.search(text)
        digest = hashlib.sha256()
        counted = [0]

        def feed(chunk: bytes) -> None:
            digest.update(chunk)
            counted[0] += len(chunk)

        got = await self._send("GET", segments, max_bytes=MAX_STAT_BYTES, sink=feed)
        if got.status_code == httpclient.HTTP_NOT_FOUND:
            return None
        self._raise_for("GET", got)
        size = int(match.group(1)) if match else counted[0]
        if size != counted[0]:
            raise ArchiveError(f"WebDAV {key} length does not match its body")
        return ObjectStat(size=size, sha256=digest.hexdigest())

    async def get(self, key: str) -> bytes | None:
        """GET one bounded object body."""
        reply = await self._send("GET", self._segments(key))
        if reply.status_code == httpclient.HTTP_NOT_FOUND:
            return None
        self._raise_for("GET", reply)
        return reply.content

    async def delete(self, key: str) -> None:
        """DELETE one object; a missing key counts as deleted."""
        reply = await self._send("DELETE", self._segments(key))
        if reply.status_code != httpclient.HTTP_NOT_FOUND:
            self._raise_for("DELETE", reply)

    async def probe(self) -> None:
        """Write, verify and delete a small probe object under the base path."""
        body = b"tonewatch archive probe\n"
        digest = hashlib.sha256(body).hexdigest()
        key = f".tonewatch-probe-{secrets.token_hex(8)}"
        await self.put(key, body, content_type="text/plain", sha256=digest)
        try:
            stat = await self.stat(key)
            if stat is None or stat.size != len(body) or stat.sha256 != digest:
                raise ArchiveError("WebDAV probe object did not verify", retryable=False)
        finally:
            await self.delete(key)

    async def aclose(self) -> None:
        """Nothing to release: each request uses its own pinned client."""
