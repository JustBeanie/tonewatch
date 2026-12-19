"""Object keys and the versioned ``tonewatch.call/1`` metadata sidecar."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tonewatch import __version__

if TYPE_CHECKING:
    from tonewatch.config.models import AppConfig

SCHEMA_ID = "tonewatch.call/1"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_CODECS = {".mp3": "mp3", ".ogg": "opus", ".opus": "opus"}
_MEDIA_TYPES = {"mp3": "audio/mpeg", "opus": "audio/ogg"}


def safe_segment(value: str | None, fallback: str) -> str:
    """Reduce one path component to ``[A-Za-z0-9._-]`` without leading dots."""
    cleaned = _UNSAFE.sub("_", value or "").strip("._")
    return cleaned[:100] or fallback


def as_utc(value: datetime) -> datetime:
    """Treat naive database timestamps as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def render_key(
    template: str,
    *,
    call_id: str,
    started_at: datetime,
    source: str | None,
    tone_set: str | None,
    agency: str | None,
) -> str:
    """Render a validated path template; dates and times are always UTC."""
    when = as_utc(started_at)

    class _Started:
        def __format__(self, spec: str) -> str:
            return safe_segment(when.strftime(spec) if spec else when.isoformat(), "unknown")

    rendered = template.format(
        agency=safe_segment(agency, "unassigned"),
        tone_set=safe_segment(tone_set, "unknown"),
        call_id=safe_segment(call_id, "unknown"),
        source=safe_segment(source, "unknown"),
        yyyy=f"{when.year:04d}",
        mm=f"{when.month:02d}",
        dd=f"{when.day:02d}",
        started_at=_Started(),
    )
    return "/".join(safe_segment(part, "unknown") for part in rendered.split("/"))


def codec_for(path: str) -> str:
    """Return the sidecar codec name for a recording file."""
    suffix = path[path.rfind(".") :].lower() if "." in path else ""
    return _CODECS.get(suffix, "unknown")


def media_type(codec: str) -> str:
    """Return the upload Content-Type for a codec."""
    return _MEDIA_TYPES.get(codec, "application/octet-stream")


@dataclass(frozen=True)
class ToneSetFacts:
    """One matched tone set and its agency snapshot."""

    toneset_id: str
    detected_at: datetime
    matched_frequencies_hz: list[float]
    agency_id: str | None = None
    agency_name: str | None = None
    agency_kind: str | None = None


@dataclass(frozen=True)
class RecordingFacts:
    """One uploaded recording file."""

    file: str
    codec: str
    size_bytes: int
    sha256: str
    duration_s: float


@dataclass(frozen=True)
class CallFacts:
    """Everything the sidecar records about one finished call."""

    call_id: str
    source_id: str
    status: str
    drill: bool
    started_at: datetime
    tone_sets: list[ToneSetFacts] = field(default_factory=list)
    cad_incidents: list[dict[str, Any]] = field(default_factory=list)
    transcript: dict[str, Any] | None = None

    @property
    def primary(self) -> ToneSetFacts | None:
        """The earliest tone set, which names the object key."""
        return min(
            self.tone_sets, key=lambda item: (item.detected_at, item.toneset_id), default=None
        )


def _agency(item: ToneSetFacts) -> dict[str, Any] | None:
    if item.agency_id is None:
        return None
    return {"id": item.agency_id, "name": item.agency_name, "kind": item.agency_kind}


def build_sidecar(
    facts: CallFacts, recordings: list[RecordingFacts], config: AppConfig
) -> dict[str, Any]:
    """Build the sidecar document; field order is stable for byte-identical re-runs."""
    started = as_utc(facts.started_at)
    duration = max((item.duration_s for item in recordings), default=0.0)
    source = next((item for item in config.sources if item.id == facts.source_id), None)
    tone_sets: list[dict[str, Any]] = []
    for item in sorted(facts.tone_sets, key=lambda row: (row.detected_at, row.toneset_id)):
        configured = next((tone for tone in config.tone_sets if tone.id == item.toneset_id), None)
        tone_sets.append(
            {
                "id": item.toneset_id,
                "name": configured.name if configured is not None else None,
                "detected_at": as_utc(item.detected_at).isoformat(),
                "tones": [
                    {"freq_hz": tone.freq_hz, "min_s": tone.min_s, "max_s": tone.max_s}
                    for tone in (configured.sequence if configured is not None else [])
                ],
                "matched_frequencies_hz": list(item.matched_frequencies_hz),
                "agency": _agency(item),
            }
        )
    primary = facts.primary
    return {
        "schema": SCHEMA_ID,
        "call_id": facts.call_id,
        "source": {"id": facts.source_id, "name": source.name if source is not None else None},
        "status": facts.status,
        "drill": facts.drill,
        "started_at": started.isoformat(),
        "ended_at": (started + timedelta(seconds=duration)).isoformat(),
        "duration_s": round(duration, 3),
        "agency": _agency(primary) if primary is not None else None,
        "tone_sets": tone_sets,
        "cad_incidents": facts.cad_incidents,
        "transcript": facts.transcript,
        "recordings": [
            {
                "file": item.file,
                "codec": item.codec,
                "size_bytes": item.size_bytes,
                "sha256": item.sha256,
                "duration_s": round(item.duration_s, 3),
            }
            for item in recordings
        ],
        "tonewatch_version": __version__,
    }


def encode_sidecar(document: dict[str, Any]) -> bytes:
    """Serialize a sidecar deterministically."""
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
