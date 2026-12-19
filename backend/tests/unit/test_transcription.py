"""Optional call transcription: engines, queue, storage, fan-out and archive sidecar."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

import httpx
import numpy as np
import pytest
import pytest_asyncio
import structlog
import structlog.testing
from alembic import command
from alembic.config import Config
from pydantic import AnyUrl, ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.engine import URL
from test_archive import STARTED, Clock, _job, _seed_call, _target
from test_archive import _config as _archive_config

from fake_wyoming import FAKE_WYOMING_ADDRESS, TRANSCRIPT, FakeWyoming, fake_getaddrinfo
from tonewatch.alerts import dispatcher as dispatcher_module
from tonewatch.alerts.apprise_target import render_message
from tonewatch.alerts.dispatcher import AlertDispatcher
from tonewatch.alerts.webhook import WebhookResult
from tonewatch.api.audit import mask_secrets, restore_secrets
from tonewatch.api.routes.ws import serialize_event
from tonewatch.archive.service import ArchiveService
from tonewatch.config.models import (
    Agency,
    AgencyLocation,
    AppConfig,
    AppriseTarget,
    MqttTarget,
    ToneSet,
    ToneSpec,
    TranscriptionConfig,
    WebhookTarget,
)
from tonewatch.dsp.generator import voice_like
from tonewatch.events import CallClosed, CallTranscribed, EventBus, RecordingReady
from tonewatch.logging import configure_logging
from tonewatch.recording.encoder import AudioEncoder
from tonewatch.recording.recorder import CallRecorder
from tonewatch.recording.retention import RetentionPolicy, RetentionService
from tonewatch.storage.db import create_database, upgrade_database
from tonewatch.storage.models import Call, CallToneSet, Recording
from tonewatch.transcribe import TranscriptionError, openai_compat, wyoming
from tonewatch.transcribe.audio import SAMPLE_RATE, decode_voice
from tonewatch.transcribe.service import TranscriptionJob, TranscriptionService

if TYPE_CHECKING:
    from conftest import FakeS3

API_KEY = "sk-invented-transcription-key-0001"
ENDPOINT_ADDRESS = "10.0.0.8"
BACKEND = Path(__file__).resolve().parents[2]


def _settings(**changes: Any) -> TranscriptionConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "allow_private_hosts": True,
        **changes,
        "wyoming": {"host": "whisper.example.test", "port": 10300, **changes.get("wyoming", {})},
        "openai": {
            "base_url": "https://stt.example.test",
            "model": "whisper-1",
            **changes.get("openai", {}),
        },
    }
    return TranscriptionConfig.model_validate(values)


def _agency(agency_id: str = "county-fire") -> Agency:
    return Agency(
        id=agency_id,
        name="County Fire",
        short_name="CF",
        kind="fire",
        color="#aa0000",
        location=AgencyLocation(lat=40.0, lon=-75.0),
    )


def _config(**changes: Any) -> AppConfig:
    return AppConfig(agencies=[_agency()], transcription=_settings(**changes))


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> Any:
    engine, factory = create_database(f"sqlite+aiosqlite:///{tmp_path / 'transcribe.db'}")
    await upgrade_database(engine)
    yield factory
    await engine.dispose()


async def _seed(sessions: Any, call_id: UUID | None = None) -> UUID:
    call_id = call_id or uuid4()
    async with sessions() as session:
        session.add(Call(id=call_id, started_at=STARTED, source_id="radio", status="recorded"))
        session.add(
            CallToneSet(
                call_id=call_id,
                toneset_id="station-1",
                detected_at=STARTED,
                matched_segment_freqs=[700.0],
                agency_id="county-fire",
                agency_name="County Fire",
                agency_kind="fire",
            )
        )
        await session.commit()
    return call_id


async def _recording(root: Path, samples: np.ndarray, call_id: UUID) -> str:
    files = await AudioEncoder(root).encode(
        samples,
        call_id=str(call_id),
        call_start=STARTED,
        formats={"mp3"},
        title="test",
        toneset_ids={"station-1"},
        source_id="radio",
    )
    return str(files[0].path)


def _service(
    config: AppConfig, bus: EventBus, sessions: Any, fake: FakeWyoming | None = None
) -> Any:
    return TranscriptionService(
        config,
        bus,
        sessions,
        clock=lambda: STARTED,
        resolver=fake_getaddrinfo,
        wyoming_connect=fake.connect if fake is not None else None,
    )


async def _transcript(sessions: Any, call_id: UUID) -> str | None:
    async with sessions() as session:
        return await session.scalar(select(Call.transcript_text).where(Call.id == call_id))


# A: the Wyoming client speaks the documented event sequence in bounded chunks.
@pytest.mark.asyncio
async def test_a_wyoming_client_event_sequence_and_chunking() -> None:
    pcm = bytes(range(256)) * 80  # 20,480 bytes: two full chunks and one partial chunk.
    async with FakeWyoming() as fake:
        result = await wyoming.transcribe(
            "127.0.0.1", fake.port, pcm, language="en", model="small-int8"
        )
    assert result.text == TRANSCRIPT and result.language == "en" and result.model == "small-int8"
    assert fake.types == ["transcribe", "audio-start", *["audio-chunk"] * 3, "audio-stop"]
    assert fake.received[0][1] == {"name": "small-int8", "language": "en"}
    audio_format = {"rate": 16_000, "width": 2, "channels": 1}
    assert fake.received[1][1] == audio_format
    assert all(data == audio_format for kind, data, _ in fake.received if kind == "audio-chunk")
    chunk_sizes = [len(payload) for kind, _, payload in fake.received if kind == "audio-chunk"]
    assert chunk_sizes == [wyoming.CHUNK_BYTES, wyoming.CHUNK_BYTES, len(pcm) - 2 * 8192]
    assert fake.audio == pcm


# A: malformed, oversized, truncated and error replies fail closed.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("malformed", "not JSON"),
        ("oversized_header", "too large"),
        ("oversized_payload", "payload_length exceeds"),
        ("bad_length", "invalid data_length"),
        ("error", "reported an error"),
        ("no_text", "no text"),
        ("close", "without a transcript"),
        ("truncated", "inside an event header"),
    ],
)
async def test_a_wyoming_client_rejects_malformed_or_oversized_replies(
    mode: str, message: str
) -> None:
    async with FakeWyoming(mode) as fake:
        with pytest.raises(TranscriptionError, match=message):
            await wyoming.transcribe("127.0.0.1", fake.port, b"\x00\x00" * 1600)


@pytest.mark.asyncio
async def test_a_wyoming_connection_refused_is_a_bounded_error() -> None:
    async with FakeWyoming() as fake:
        port = fake.port
    with pytest.raises(TranscriptionError, match="connection failed"):
        await wyoming.transcribe("127.0.0.1", port, b"\x00\x00")


class FakeOpenAI:
    """A fake ``/v1/audio/transcriptions`` endpoint behind ``httpx.MockTransport``."""

    def __init__(self, status: int = 200, body: bytes | None = None, delay_s: float = 0) -> None:
        self.status, self.delay_s = status, delay_s
        self.body = body if body is not None else json.dumps({"text": TRANSCRIPT}).encode()
        self.requests: list[httpx.Request] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return httpx.Response(self.status, content=self.body)

    def transport(self) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(self.handler)


def _endpoint_resolver(_host: str, port: int | None, **_kwargs: object) -> list[Any]:
    return [(2, 1, 6, "", (ENDPOINT_ADDRESS, port or 443))]


# B: the OpenAI-compatible client sends multipart with the vocabulary prompt.
@pytest.mark.asyncio
async def test_b_openai_client_sends_multipart_with_prompt() -> None:
    fake = FakeOpenAI()
    settings = _settings(engine="openai", language="en", openai={"api_key": API_KEY})
    result = await openai_compat.transcribe(
        settings,
        b"RIFF-invented-wav",
        prompt="Medic 12, Example Lane",
        resolver=_endpoint_resolver,
        transport_factory=fake.transport,
    )
    assert result.text == TRANSCRIPT and result.language == "en" and result.model == "whisper-1"
    request = fake.requests[0]
    assert request.method == "POST" and request.url.path == "/v1/audio/transcriptions"
    assert request.url.host == ENDPOINT_ADDRESS and request.headers["host"] == "stt.example.test"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    body = request.content
    for field, value in (
        ("model", b"whisper-1"),
        ("response_format", b"json"),
        ("prompt", b"Medic 12, Example Lane"),
        ("language", b"en"),
    ):
        assert f'name="{field}"'.encode() in body and value in body
    assert b'name="file"; filename="call.wav"' in body and b"RIFF-invented-wav" in body
    assert openai_compat.endpoint("https://x.test/v1/") == "https://x.test/v1/audio/transcriptions"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fake", "message"),
    [
        (FakeOpenAI(500, b'{"error": "boom"}'), "HTTP 500"),
        (FakeOpenAI(302, b""), "HTTP 302"),
        (FakeOpenAI(200, b"not json"), "not JSON"),
        (FakeOpenAI(200, b'{"segments": []}'), "no text"),
        (FakeOpenAI(200, b"x" * (openai_compat.MAX_RESPONSE_BYTES + 10)), "too large"),
    ],
)
async def test_b_openai_client_errors_are_bounded(fake: FakeOpenAI, message: str) -> None:
    settings = _settings(engine="openai", openai={"api_key": API_KEY})
    with pytest.raises(TranscriptionError, match=message) as caught:
        await openai_compat.transcribe(
            settings, b"wav", resolver=_endpoint_resolver, transport_factory=fake.transport
        )
    assert API_KEY not in str(caught.value)


@pytest.mark.asyncio
async def test_b_openai_client_refuses_blocked_destinations() -> None:
    settings = _settings(engine="openai", allow_private_hosts=False)
    with pytest.raises(TranscriptionError, match="not allowed"):
        await openai_compat.transcribe(settings, b"wav", resolver=_endpoint_resolver)
    with pytest.raises(ValidationError, match="allow_private_hosts"):
        _settings(openai={"base_url": "https://192.168.1.20"}, allow_private_hosts=False)
    with pytest.raises(ValidationError, match="allow_insecure_http"):
        _settings(openai={"base_url": "http://stt.example.test"})
    with pytest.raises(ValidationError, match="not allowed"):
        _settings(wyoming={"host": "127.0.0.1"})
    with pytest.raises(ValidationError, match="credentials"):
        _settings(openai={"base_url": "https://user:pw@stt.example.test"})
    assert _settings(openai={"base_url": "http://stt.example.test"}, allow_insecure_http=True)


@pytest.mark.asyncio
async def test_b_openai_transport_errors_and_timeout(sessions: Any, tmp_path: Path) -> None:
    async def fail(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    settings = _settings(engine="openai")
    with pytest.raises(TranscriptionError, match="ConnectError"):
        await openai_compat.transcribe(
            settings,
            b"wav",
            resolver=_endpoint_resolver,
            transport_factory=lambda: httpx.MockTransport(fail),
        )
    slow = FakeOpenAI(delay_s=5)
    config = _config(engine="openai", timeout_s=0.2)
    service = TranscriptionService(
        config,
        EventBus(),
        sessions,
        resolver=_endpoint_resolver,
        http_transport_factory=slow.transport,
    )
    call_id = await _seed(sessions)
    path = await _recording(tmp_path, voice_like(1.0), call_id)
    assert not await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
    assert service.timeouts == 1 and await _transcript(sessions, call_id) is None


@pytest.mark.asyncio
async def test_b_openai_engine_uses_global_and_agency_prompts(
    sessions: Any, tmp_path: Path
) -> None:
    fake = FakeOpenAI()
    config = _config(
        engine="openai",
        prompt="Dispatch",
        agency_prompts={"county-fire": "Engine 5, Medic 12"},
    )
    service = TranscriptionService(
        config,
        EventBus(),
        sessions,
        resolver=_endpoint_resolver,
        http_transport_factory=fake.transport,
    )
    call_id = await _seed(sessions)
    path = await _recording(tmp_path, voice_like(1.0), call_id)
    assert await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
    assert b"Dispatch Engine 5, Medic 12" in fake.requests[0].content
    assert (
        b"RIFF" in fake.requests[0].content and await _transcript(sessions, call_id) == TRANSCRIPT
    )
    with pytest.raises(ValidationError, match="missing agency nope"):
        AppConfig(transcription=_settings(agency_prompts={"nope": "x"}))


# C: the recorder reports where the voice starts after the first tone burst.
def test_c_voice_offset_skips_the_whole_tone_burst() -> None:
    merged = [[4_800, 10_400], [12_000, 17_600], [200_000, 201_000]]
    # Two tones 0.1 s apart form one burst; the later tonal span is in the voice.
    assert CallRecorder._voice_offset_s(merged) == (17_600 - 5_600 - 5_600) / 16_000


@pytest.mark.asyncio
async def test_c_audio_sent_starts_at_the_voice_offset(tmp_path: Path) -> None:
    tone = (0.5 * np.sin(2 * np.pi * 700 * np.arange(8_000) / SAMPLE_RATE)).astype(np.float32)
    voice = voice_like(1.5)
    path = await _recording(tmp_path, np.concatenate([tone, voice]), uuid4())
    pcm = decode_voice(Path(path), offset_s=0.5, max_s=60)
    full = decode_voice(Path(path), offset_s=0.0, max_s=60)
    assert abs(pcm.size - full.size + 8_000) < 400
    spectrum = np.abs(np.fft.rfft(pcm[:4_000].astype(np.float64)))
    tone_bin = round(700 * 4_000 / SAMPLE_RATE)
    assert spectrum[tone_bin - 2 : tone_bin + 3].sum() < 0.05 * spectrum.sum()
    assert decode_voice(Path(path), offset_s=0.0, max_s=0.25).size == 4_000


# D: the call closes first; CallTranscribed follows once the engine answers.
@pytest.mark.asyncio
async def test_d_call_closed_is_published_before_transcription_completes(
    sessions: Any, tmp_path: Path
) -> None:
    gate = asyncio.Event()
    bus = EventBus()
    observer = bus.subscribe()
    async with FakeWyoming(gate=gate) as fake:
        service = _service(_config(), bus, sessions, fake)
        await service.start()
        try:
            call_id = await _seed(sessions)
            path = await _recording(tmp_path, voice_like(1.0), call_id)
            bus.publish(RecordingReady(call_id, path, "mp3", "radio"))
            bus.publish(CallClosed(call_id, "recorded", "radio", voice_offset_s=0.2))
            async with asyncio.timeout(10):
                while "audio-stop" not in fake.types:  # noqa: ASYNC110 -- bounded above.
                    await asyncio.sleep(0.01)
            seen = [type(await observer.__anext__()).__name__ for _ in range(2)]
            assert seen == ["RecordingReady", "CallClosed"] and observer.queue.empty()
            gate.set()
            async with asyncio.timeout(10):
                transcribed = await observer.__anext__()
        finally:
            await service.stop()
    assert isinstance(transcribed, CallTranscribed)
    assert transcribed.text == TRANSCRIPT and transcribed.engine == "wyoming"
    assert transcribed.created_at == STARTED and transcribed.source_id == "radio"
    assert fake.connected_to == (FAKE_WYOMING_ADDRESS, 10300)
    assert await _transcript(sessions, call_id) == TRANSCRIPT


# E: transcription is off by default and does nothing.
@pytest.mark.asyncio
async def test_e_service_off_by_default_does_nothing(sessions: Any) -> None:
    assert AppConfig().transcription.enabled is False
    bus = EventBus()
    service = TranscriptionService(AppConfig(), bus, sessions)
    await service.start()
    assert not service.running and bus.subscriber_count == 0
    await service.reload(_config())
    assert service.running and bus.subscriber_count == 1
    await service.reload(AppConfig())
    assert not service.running and bus.subscriber_count == 0
    await service.stop()


# E: the queue is bounded and drops the oldest waiting call.
@pytest.mark.asyncio
async def test_e_queue_is_bounded_and_drops_oldest(sessions: Any) -> None:
    service = TranscriptionService(_config(queue_size=2), EventBus(), sessions)
    ids = [uuid4() for _ in range(4)]
    for call_id in ids:
        service.enqueue(TranscriptionJob(call_id, (), 0.0))
    assert [job.call_id for job in service.jobs] == ids[2:] and service.dropped == 2
    await service.reload(_config(queue_size=1))
    assert [job.call_id for job in service.jobs] == ids[3:] and service.dropped == 3


@pytest.mark.asyncio
async def test_e_missing_audio_short_voice_and_wyoming_failures(
    sessions: Any, tmp_path: Path
) -> None:
    async with FakeWyoming("error") as fake:
        service = _service(_config(), EventBus(), sessions, fake)
        call_id = await _seed(sessions)
        missing = TranscriptionJob(call_id, (("mp3", str(tmp_path / "gone.mp3")),), 0.0)
        assert not await service.process(missing)
        path = await _recording(tmp_path, voice_like(1.0), call_id)
        short = TranscriptionJob(call_id, (("mp3", path),), 0.9)
        assert not await service.process(short)
        assert not await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
    assert service.failures == 2 and fake.connections == 1
    blocked = TranscriptionService(_config(allow_private_hosts=False), EventBus(), sessions)
    blocked.resolver = fake_getaddrinfo
    assert not await blocked.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
    gone = await _seed(sessions)
    async with FakeWyoming() as fake:
        service = _service(_config(), EventBus(), sessions, fake)
        async with sessions() as session:
            await session.delete(await session.get(Call, gone))
            await session.commit()
        assert not await service.process(TranscriptionJob(gone, (("mp3", path),), 0.0))


# F: migration 0012 adds and removes the transcript columns.
def test_f_migration_0012_upgrade_and_downgrade(tmp_path: Path) -> None:
    database = tmp_path / "migration.sqlite"
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option(
        "script_location", str(BACKEND / "src" / "tonewatch" / "storage" / "migrations")
    )
    config.set_main_option(
        "sqlalchemy.url",
        URL.create("sqlite", database=str(database)).render_as_string(hide_password=False),
    )
    names = {
        "transcript_text",
        "transcript_engine",
        "transcript_model",
        "transcript_language",
        "transcript_created_at",
    }

    def columns() -> set[str]:
        engine = create_engine(f"sqlite:///{database}")
        with engine.connect() as connection:
            found = {column["name"] for column in inspect(connection).get_columns("calls")}
        engine.dispose()
        return found

    command.upgrade(config, "head")
    assert names <= columns()
    command.downgrade(config, "0011_archive_jobs")
    assert not names & columns()
    command.upgrade(config, "0012_call_transcript")
    assert names <= columns()


class _Publisher:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def publish_call(self, payload: dict[str, object]) -> None:
        self.calls.append(payload)


class _AppriseSender:
    def __init__(self, target: AppriseTarget) -> None:
        self.target = target
        self.bodies: list[str] = []

    async def send(self, payload: dict[str, object], **_kwargs: object) -> WebhookResult:
        self.bodies.append(render_message(self.target, payload).body)
        return WebhookResult(True, 200)


def _transcribed(call_id: UUID) -> CallTranscribed:
    return CallTranscribed(call_id, TRANSCRIPT, "wyoming", None, "en", STARTED, "radio")


# G: MQTT, webhook, WS and Apprise payloads carry the transcript.
@pytest.mark.asyncio
async def test_g_fan_out_carries_the_transcript(
    sessions: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    apprise = AppriseTarget(
        id="phones",
        name="Phones",
        url_secrets=["ntfys://ntfy.example.test/invented-topic"],
        events=["call_transcribed"],
    )
    config = AppConfig(
        agencies=[_agency()],
        tone_sets=[
            ToneSet(
                id="station-1",
                name="Station 1",
                agency_id="county-fire",
                sequence=[ToneSpec(freq_hz=700, min_s=0.5)],
                alert_targets=["mqtt", "hook", "phones"],
            )
        ],
        alert_targets=[
            MqttTarget(id="mqtt", name="MQTT", events=["call_transcribed"]),
            WebhookTarget(
                id="hook",
                name="Hook",
                url=AnyUrl("https://hook.example.test"),
                events=["call_transcribed"],
            ),
            apprise,
        ],
    )
    dispatcher = AlertDispatcher(config, EventBus(), sessions, settings=SimpleNamespace())
    publisher = _Publisher()
    dispatcher._mqtt["mqtt"] = cast("Any", publisher)
    sender = _AppriseSender(apprise)
    monkeypatch.setattr(dispatcher, "_apprise_sender", lambda _target: sender)
    webhooks: list[dict[str, Any]] = []

    async def fake_webhook(_target: Any, payload: dict[str, Any], *_a: Any, **_k: Any) -> Any:
        webhooks.append(payload)
        return WebhookResult(True, 200)

    monkeypatch.setattr(dispatcher_module, "send_webhook", fake_webhook)
    call_id = await _seed(sessions)
    await dispatcher.handle(_transcribed(call_id))
    assert call_id not in dispatcher._calls
    for payload in (publisher.calls[0], webhooks[0]):
        assert payload["event"] == "call_transcribed" and payload["phase"] == "call_transcribed"
        assert payload["transcript"] == TRANSCRIPT and payload["transcript_language"] == "en"
        assert payload["tone_sets"] == ["station-1"] and payload["source_id"] == "radio"
        assert cast("dict[str, Any]", payload["agency"])["id"] == "county-fire"
    assert len(sender.bodies) == 1 and sender.bodies[0].startswith("County Fire Station 1 at ")
    assert sender.bodies[0].endswith(f": {TRANSCRIPT}")
    message = serialize_event(_transcribed(call_id))
    assert message["type"] == "call_transcribed"
    assert message["data"]["text"] == TRANSCRIPT and message["data"]["call_id"] == str(call_id)
    with pytest.raises(ValidationError, match="unsupported Apprise placeholder"):
        AppriseTarget.model_validate({**apprise.model_dump(), "transcribed_template": "{nope}"})


# H: a late transcript rewrites the archived sidecar; schema and golden carry it.
@pytest.mark.asyncio
async def test_h_late_transcript_rewrites_the_sidecar(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    bus = EventBus()
    service = ArchiveService(
        _archive_config(_target()), bus, sessions, clock=Clock(STARTED), unit_random=lambda: 0.0
    )
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    job = await _job(sessions, call_id)
    first = json.loads(fake_s3.body(f"{job.object_key}.json"))
    assert first["transcript"] is None
    async with sessions() as session:
        call = await session.get(Call, call_id)
        assert call is not None
        call.transcript_text, call.transcript_engine = TRANSCRIPT, "openai"
        call.transcript_model, call.transcript_language = "whisper-1", "en"
        call.transcript_created_at = STARTED
        await session.commit()
    await service.start()
    try:
        bus.publish(_transcribed(call_id))
        async with asyncio.timeout(5):
            while (await _job(sessions, call_id)).sidecar_sha256 == job.sidecar_sha256:  # noqa: ASYNC110 -- polls persisted state, bounded above.
                await asyncio.sleep(0.01)
    finally:
        await service.stop()
    assert fake_s3.put_count(f"{job.object_key}.mp3") == 1
    sidecar = json.loads(fake_s3.body(f"{job.object_key}.json"))
    assert sidecar["transcript"] == {
        "text": TRANSCRIPT,
        "engine": "openai",
        "model": "whisper-1",
        "language": "en",
        "created_at": STARTED.isoformat(),
    }


# I: transcripts never reach logs, follow retention, and the API key is masked.
@pytest.mark.asyncio
async def test_i_transcript_never_logged_and_api_key_masked(sessions: Any, tmp_path: Path) -> None:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    ring = configure_logging("DEBUG", json=True)
    try:
        with structlog.testing.capture_logs() as records:
            async with FakeWyoming() as fake:
                service = _service(_config(), EventBus(), sessions, fake)
                call_id = await _seed(sessions)
                path = await _recording(tmp_path, voice_like(1.0), call_id)
                assert await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
        async with FakeWyoming("malformed") as fake:
            service = _service(_config(), EventBus(), sessions, fake)
            await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
        async with FakeWyoming() as fake:
            service = _service(_config(), EventBus(), sessions, fake)
            assert await service.process(TranscriptionJob(call_id, (("mp3", path),), 0.0))
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
    rendered = json.dumps(ring.records(limit=2000)) + repr(records)
    assert "call transcribed" in rendered and "transcription failed" in rendered
    assert "aiosqlite" not in rendered
    assert TRANSCRIPT not in rendered and "Example Lane" not in rendered
    raw = _config(engine="openai", openai={"api_key": API_KEY}).model_dump(mode="json")
    masked = mask_secrets(raw)
    assert masked["transcription"]["openai"]["api_key"] == "[REDACTED]"
    restored = restore_secrets(raw, masked)
    assert AppConfig.model_validate(restored).transcription.openai.api_key == API_KEY


@pytest.mark.asyncio
async def test_i_transcript_follows_call_retention(sessions: Any, tmp_path: Path) -> None:
    root = tmp_path / "recordings"
    kept, pruned = uuid4(), uuid4()
    for call_id in (kept, pruned):
        await _seed(sessions, call_id)
        async with sessions() as session:
            call = await session.get(Call, call_id)
            assert call is not None
            call.transcript_text = TRANSCRIPT
            await session.commit()
    path = Path(await _recording(root, voice_like(0.5), pruned))
    async with sessions() as session:
        session.add(
            Recording(call_id=pruned, format="mp3", path=str(path), duration_s=0.5, size_bytes=1)
        )
        await session.commit()
    retention = RetentionService(root, RetentionPolicy(max_age_days=None, max_count=0))
    async with sessions() as session:
        await retention.enforce(session)
    assert await _transcript(sessions, pruned) is None
    assert await _transcript(sessions, kept) == TRANSCRIPT
    async with sessions() as session:
        await session.delete(await session.get(Call, kept))
        await session.commit()
    async with sessions() as session:
        assert await session.get(Call, kept) is None
        remaining = (await session.scalars(select(Call.transcript_text))).all()
    assert TRANSCRIPT not in remaining
