"""Pydantic models defining the non-OpenAPI WebSocket wire protocol."""

from typing import Literal

from pydantic import BaseModel, Field


class SubscribeMessage(BaseModel):
    type: str = "subscribe"
    topics: list[str] = Field(default_factory=list)


class SubscriptionAck(BaseModel):
    type: str = "subscribed"
    topics: list[str] = Field(default_factory=list)


class ToneDiscoveredMessage(BaseModel):
    """Wire shape for the one-shot discovery notification."""

    type: Literal["tone_discovered"] = "tone_discovered"
    data: dict[str, object] = Field(default_factory=dict)


class CallEnrichedMessage(BaseModel):
    """Wire shape for a CAD-enriched call event."""

    type: Literal["call_enriched"] = "call_enriched"
    data: dict[str, object] = Field(default_factory=dict)


class CallTranscribedMessage(BaseModel):
    """Wire shape for a call transcript that arrives after the call closed."""

    type: Literal["call_transcribed"] = "call_transcribed"
    data: dict[str, object] = Field(default_factory=dict)


class CallArchivedMessage(BaseModel):
    """Wire shape for a call that was uploaded to an archive target and verified."""

    type: Literal["call_archived"] = "call_archived"
    data: dict[str, object] = Field(default_factory=dict)
