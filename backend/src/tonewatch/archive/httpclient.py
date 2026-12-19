"""One SSRF-checked, DNS-pinned, size-bounded HTTP request for the archive backends."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from tonewatch.alerts.urlsafety import PinnedIPTransport, UnsafeURL, resolve_and_validate
from tonewatch.archive.backend import ArchiveError

if TYPE_CHECKING:
    from collections.abc import Callable

HTTP_OK_MAX = 299
HTTP_NOT_FOUND = 404
HTTP_SERVER_ERROR = 500
RETRYABLE_4XX = frozenset({408, 409, 423, 429})
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Reply:
    """A fully read, bounded response."""

    status_code: int
    headers: httpx.Headers
    content: bytes


def is_retryable_status(status: int) -> bool:
    """Server errors, timeouts, conflicts, locks and rate limits are worth retrying."""
    return status >= HTTP_SERVER_ERROR or status in RETRYABLE_4XX


async def send(
    method: str,
    url: str | httpx.URL,
    *,
    label: str,
    redact: Callable[[str], str],
    transport_factory: Callable[[], httpx.AsyncBaseTransport],
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
    allow_private: bool = False,
    allow_http: bool = False,
    resolver: Callable[..., Any] | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    sink: Callable[[bytes], None] | None = None,
) -> Reply:
    """Resolve and validate ``url`` once, then send one request to the pinned address.

    The body is read up to ``max_bytes``. With ``sink``, a 2xx body is streamed to it
    instead of being kept, so large objects can be hashed without buffering them.
    """
    try:
        resolved = await resolve_and_validate(
            url,
            schemes=frozenset({"https", "http"} if allow_http else {"https"}),
            allow_private=allow_private,
            resolver=resolver,
        )
    except UnsafeURL as exc:
        raise ArchiveError(
            f"{label} endpoint rejected: {exc}", retryable="did not resolve" in str(exc)
        ) from exc
    client = httpx.AsyncClient(
        transport=PinnedIPTransport(resolved, transport_factory()),
        follow_redirects=False,
        timeout=60.0,
        trust_env=False,
    )
    try:
        request = client.build_request(method, url, headers=headers, content=content)
        response = await client.send(request, stream=True)
        try:
            data = bytearray()
            total = 0
            stream_out = sink is not None and response.status_code <= HTTP_OK_MAX
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ArchiveError(f"{label} response exceeds the size limit", retryable=False)
                if stream_out and sink is not None:
                    sink(chunk)
                else:
                    data.extend(chunk)
        finally:
            await response.aclose()
    except httpx.HTTPError as exc:
        raise ArchiveError(redact(f"{label} {method} failed: {exc}")) from exc
    finally:
        await client.aclose()
    return Reply(response.status_code, response.headers, bytes(data))
