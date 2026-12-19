"""OpenAI-compatible ``POST {base}/v1/audio/transcriptions`` client on a DNS-pinned transport."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx

from tonewatch.alerts.urlsafety import PinnedIPTransport, UnsafeURL, resolve_and_validate
from tonewatch.transcribe import TranscriptionError, TranscriptionResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from tonewatch.config.models import TranscriptionConfig

MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TEXT_CHARS = 20_000


def endpoint(base_url: str) -> str:
    """Return the transcription URL; a base that already ends in ``/v1`` is accepted."""
    base = base_url.rstrip("/")
    base = base.removesuffix("/v1")
    return f"{base}/v1/audio/transcriptions"


async def _read_limited(response: httpx.Response) -> bytes:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) > MAX_RESPONSE_BYTES:
            raise TranscriptionError("transcription response is too large")
    return bytes(data)


async def transcribe(
    config: TranscriptionConfig,
    wav: bytes,
    *,
    prompt: str = "",
    resolver: Callable[..., Any] | None = None,
    transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
) -> TranscriptionResult:
    """Send one WAV file and return the transcript text."""
    settings = config.openai
    schemes = frozenset({"https", "http"} if config.allow_insecure_http else {"https"})
    try:
        resolved = await resolve_and_validate(
            endpoint(settings.base_url),
            schemes=schemes,
            allow_private=config.allow_private_hosts,
            resolver=resolver,
        )
    except (UnsafeURL, OSError) as exc:
        raise TranscriptionError(f"transcription endpoint is not allowed: {exc}") from exc
    fields = {"model": settings.model, "response_format": "json"}
    if prompt:
        fields["prompt"] = prompt
    if config.language:
        fields["language"] = config.language
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    transport = PinnedIPTransport(resolved, transport_factory() if transport_factory else None)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=config.timeout_s,
            trust_env=False,
        ) as client:
            request = client.build_request(
                "POST",
                resolved.original,
                headers=headers,
                data=fields,
                files={"file": ("call.wav", wav, "audio/wav")},
            )
            response = await client.send(request, stream=True)
            try:
                body = await _read_limited(response)
            finally:
                await response.aclose()
    except httpx.HTTPError as exc:
        raise TranscriptionError(f"transcription request failed: {type(exc).__name__}") from exc
    if not 200 <= response.status_code < 300:  # noqa: PLR2004 -- the HTTP success range.
        raise TranscriptionError(f"transcription endpoint returned HTTP {response.status_code}")
    try:
        document = json.loads(body)
    except ValueError as exc:
        raise TranscriptionError("transcription response is not JSON") from exc
    text = document.get("text") if isinstance(document, dict) else None
    if not isinstance(text, str):
        raise TranscriptionError("transcription response has no text")
    language = document.get("language")
    return TranscriptionResult(
        text[:MAX_TEXT_CHARS],
        language if isinstance(language, str) else config.language,
        settings.model,
    )
