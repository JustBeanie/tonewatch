"""Optional, out-of-process call transcription (Wyoming or OpenAI-compatible engines)."""

from __future__ import annotations

from dataclasses import dataclass


class TranscriptionError(Exception):
    """An engine failed; the message is bounded and never contains audio or credentials."""


@dataclass(frozen=True)
class TranscriptionResult:
    """Text returned by one engine for one call."""

    text: str
    language: str | None = None
    model: str | None = None
