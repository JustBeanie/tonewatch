"""Minimal Wyoming speech-to-text client over asyncio TCP.

Implements the event framing and the ``transcribe``/``audio-start``/``audio-chunk``/
``audio-stop`` -> ``transcript`` exchange documented in the rhasspy/wyoming README at
tag v1.12.0: each event is a one-line JSON header (``type``, optional ``data``,
``data_length`` and ``payload_length``), then ``data_length`` bytes of JSON merged into
``data``, then ``payload_length`` bytes of binary payload. Every read is bounded.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from tonewatch.transcribe import TranscriptionError, TranscriptionResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    Connect = Callable[..., Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

RATE, WIDTH, CHANNELS = 16_000, 2, 1
CHUNK_BYTES = 8192
MAX_HEADER_BYTES = 64 * 1024
MAX_DATA_BYTES = 256 * 1024
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_EVENTS = 1000
MAX_TEXT_CHARS = 20_000
_FORMAT = {"rate": RATE, "width": WIDTH, "channels": CHANNELS}


async def write_event(
    writer: asyncio.StreamWriter,
    event_type: str,
    data: dict[str, Any] | None = None,
    payload: bytes | None = None,
) -> None:
    """Write one framed event."""
    header: dict[str, Any] = {"type": event_type}
    if data:
        header["data"] = data
    if payload:
        header["payload_length"] = len(payload)
    writer.write(json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n")
    if payload:
        writer.write(payload)
    await writer.drain()


def _length(header: dict[str, Any], key: str, cap: int) -> int:
    value = header.get(key)
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TranscriptionError(f"Wyoming event has an invalid {key}")
    if value > cap:
        raise TranscriptionError(f"Wyoming event {key} exceeds {cap} bytes")
    return value


async def read_event(reader: asyncio.StreamReader) -> tuple[str, dict[str, Any], bytes] | None:
    """Read one event; ``None`` means the server closed the connection cleanly."""
    try:
        line = await reader.readline()
    except (ValueError, asyncio.LimitOverrunError) as exc:
        raise TranscriptionError("Wyoming event header is too large") from exc
    if not line:
        return None
    if not line.endswith(b"\n"):
        raise TranscriptionError("Wyoming connection closed inside an event header")
    try:
        header = json.loads(line)
    except ValueError as exc:
        raise TranscriptionError("Wyoming event header is not JSON") from exc
    if not isinstance(header, dict) or not isinstance(header.get("type"), str):
        raise TranscriptionError("Wyoming event header has no type")
    data = header.get("data") or {}
    if not isinstance(data, dict):
        raise TranscriptionError("Wyoming event data is not an object")
    data_length = _length(header, "data_length", MAX_DATA_BYTES)
    payload_length = _length(header, "payload_length", MAX_PAYLOAD_BYTES)
    try:
        if data_length:
            extra = json.loads(await reader.readexactly(data_length))
            if not isinstance(extra, dict):
                raise TranscriptionError("Wyoming additional data is not an object")
            data = {**data, **extra}
        payload = await reader.readexactly(payload_length) if payload_length else b""
    except asyncio.IncompleteReadError as exc:
        raise TranscriptionError("Wyoming connection closed inside an event") from exc
    except ValueError as exc:
        raise TranscriptionError("Wyoming additional data is not JSON") from exc
    return header["type"], data, payload


async def transcribe(
    host: str,
    port: int,
    pcm: bytes,
    *,
    language: str | None = None,
    model: str | None = None,
    connect: Connect | None = None,
) -> TranscriptionResult:
    """Stream 16 kHz mono 16-bit PCM to a Wyoming ASR server and return its transcript."""
    opener = connect or asyncio.open_connection
    try:
        reader, writer = await opener(host, port, limit=MAX_HEADER_BYTES)
    except OSError as exc:
        raise TranscriptionError(f"Wyoming connection failed: {type(exc).__name__}") from exc
    try:
        request: dict[str, Any] = {}
        if model:
            request["name"] = model
        if language:
            request["language"] = language
        await write_event(writer, "transcribe", request)
        await write_event(writer, "audio-start", dict(_FORMAT))
        for start in range(0, len(pcm), CHUNK_BYTES):
            await write_event(
                writer, "audio-chunk", dict(_FORMAT), pcm[start : start + CHUNK_BYTES]
            )
        await write_event(writer, "audio-stop")
        for _ in range(MAX_EVENTS):
            event = await read_event(reader)
            if event is None:
                raise TranscriptionError(
                    "Wyoming server closed the connection without a transcript"
                )
            event_type, data, _payload = event
            if event_type == "transcript":
                text = data.get("text")
                if not isinstance(text, str):
                    raise TranscriptionError("Wyoming transcript has no text")
                found = data.get("language")
                return TranscriptionResult(
                    text[:MAX_TEXT_CHARS],
                    found if isinstance(found, str) else language,
                    model,
                )
            if event_type == "error":
                raise TranscriptionError("Wyoming server reported an error")
        raise TranscriptionError("Wyoming server sent too many events without a transcript")
    except OSError as exc:
        raise TranscriptionError(f"Wyoming connection failed: {type(exc).__name__}") from exc
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
