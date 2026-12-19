"""An in-process Wyoming speech-to-text server on 127.0.0.1 with scripted replies.

It parses events independently of the client under test, following the framing in the
rhasspy/wyoming README: a JSON header line, ``data_length`` bytes of JSON, then
``payload_length`` bytes of payload.
"""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

FAKE_WYOMING_ADDRESS = "10.0.0.9"
TRANSCRIPT = "Engine 5 respond to 12 Example Lane for a smoke investigation"


def frame(event_type: str, data: dict[str, Any] | None = None, *, extra: bytes = b"") -> bytes:
    """Encode one event, putting ``extra`` JSON after the header as additional data."""
    header: dict[str, Any] = {"type": event_type, "data": data or {}}
    if extra:
        header["data_length"] = len(extra)
    return json.dumps(header).encode() + b"\n" + extra


class FakeWyoming:
    """Record every event received and answer ``audio-stop`` according to ``mode``."""

    def __init__(
        self,
        mode: str = "ok",
        *,
        text: str = TRANSCRIPT,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.mode, self.text, self.gate = mode, text, gate
        self.received: list[tuple[str, dict[str, Any], bytes]] = []
        self.connections = 0
        self.port = 0
        self.connected_to: tuple[str, int] | None = None
        self._server: asyncio.Server | None = None

    async def __aenter__(self) -> FakeWyoming:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_args: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def types(self) -> list[str]:
        """Event types in arrival order."""
        return [item[0] for item in self.received]

    @property
    def audio(self) -> bytes:
        """All received audio-chunk payloads joined."""
        return b"".join(payload for kind, _data, payload in self.received if kind == "audio-chunk")

    async def connect(
        self, _host: str, _port: int, **kwargs: Any
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Stand in for ``asyncio.open_connection``; every host reaches this server."""
        self.connected_to = (_host, _port)
        return await asyncio.open_connection("127.0.0.1", self.port, **kwargs)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while line := await reader.readline():
                header = json.loads(line)
                data = dict(header.get("data") or {})
                if header.get("data_length"):
                    data.update(json.loads(await reader.readexactly(header["data_length"])))
                length = header.get("payload_length") or 0
                payload = await reader.readexactly(length) if length else b""
                self.received.append((header["type"], data, payload))
                if header["type"] == "audio-stop":
                    if self.gate is not None:
                        await self.gate.wait()
                    writer.write(self._reply())
                    await writer.drain()
                    if self.mode == "hang":
                        await asyncio.sleep(3600)
                    return
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()

    def _reply(self) -> bytes:
        replies = {
            "ok": frame("transcript-start", {"language": "en"})
            + frame("transcript-chunk", {"text": "Engine 5"})
            + frame(
                "transcript", {"language": "en"}, extra=json.dumps({"text": self.text}).encode()
            ),
            "malformed": b"this is not json\n",
            "oversized_header": b'{"type": "transcript", "data": {"text": "'
            + b"x" * (70 * 1024)
            + b'"}}\n',
            "oversized_payload": json.dumps(
                {"type": "transcript", "payload_length": 5 * 1024 * 1024}
            ).encode()
            + b"\n",
            "bad_length": json.dumps({"type": "transcript", "data_length": "ten"}).encode() + b"\n",
            "error": frame("error", {"text": "model failed", "code": "asr"}),
            "no_text": frame("transcript", {"language": "en"}),
            "close": b"",
            "truncated": b'{"type": "transcript"',
            "hang": b"",
        }
        return replies[self.mode]


def fake_getaddrinfo(_host: str, port: int | None, **_kwargs: object) -> list[tuple[Any, ...]]:
    """Resolve every name to the fake server's private address without DNS."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (FAKE_WYOMING_ADDRESS, port or 10300))]
