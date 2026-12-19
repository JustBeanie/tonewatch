"""Archive outbox, sidecar, path templates, S3 client and target configuration."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import jsonschema
import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import select, update

from conftest import FakeS3, fake_getaddrinfo
from tonewatch import __version__
from tonewatch.archive.backend import ArchiveError, build_backend
from tonewatch.archive.s3 import EMPTY_SHA256, S3Backend, sign_v4, uri_encode
from tonewatch.archive.service import ArchiveService, backoff_delay, load_call_facts
from tonewatch.archive.sidecar import (
    CallFacts,
    RecordingFacts,
    ToneSetFacts,
    build_sidecar,
    codec_for,
    encode_sidecar,
    media_type,
    render_key,
)
from tonewatch.config.models import (
    Agency,
    AgencyLocation,
    AppConfig,
    ArchiveFilters,
    CadFeed,
    FileSource,
    S3ArchiveTarget,
    ToneSet,
    ToneSpec,
)
from tonewatch.events import CallClosed, CallEnriched, EventBus, ToneDetected
from tonewatch.storage.db import create_database, upgrade_database
from tonewatch.storage.models import (
    ArchiveJob,
    CadIncident,
    Call,
    CallCadIncident,
    CallToneSet,
    Recording,
)

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = ROOT / "docs" / "schemas" / "tonewatch-call-1.schema.json"
GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "archive" / "sidecar-golden.json"
STARTED = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
CALL_ID = UUID("00000000-0000-4000-8000-000000000042")
SECRET = "test-secret-key-0000000000000000"  # noqa: S105 -- invented test credential.


def _target(**changes: Any) -> S3ArchiveTarget:
    values: dict[str, Any] = {
        "id": "bucket-a",
        "name": "Bucket A",
        "bucket": "calls",
        "endpoint_url": "https://s3.example.test",
        "path_style": True,
        "access_key_id": "TESTACCESSKEY",
        "secret_access_key": SECRET,
        "allow_private_endpoint": True,
        **changes,
    }
    return S3ArchiveTarget.model_validate(values)


def _config(*targets: S3ArchiveTarget, cad_window_s: float | None = None) -> AppConfig:
    return AppConfig(
        agencies=[
            Agency(
                id="county-fire",
                name="County Fire",
                short_name="CF",
                kind="fire",
                color="#aa0000",
                location=AgencyLocation(lat=40.0, lon=-75.0),
            )
        ],
        tone_sets=[
            ToneSet(
                id="station-1",
                name="Station 1",
                agency_id="county-fire",
                sequence=[ToneSpec(freq_hz=700, min_s=0.5), ToneSpec(freq_hz=1200, min_s=1)],
            ),
            ToneSet(id="other", name="Other", sequence=[ToneSpec(freq_hz=900, min_s=0.5)]),
        ],
        sources=[FileSource(id="radio", name="Radio", path="input.wav")],
        cad_feeds=(
            [CadFeed(id="cad", name="CAD", host="broker.example.test", window_after_s=cad_window_s)]
            if cad_window_s is not None
            else []
        ),
        archive_targets=list(targets),
    )


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[Any]:
    engine, factory = create_database(f"sqlite+aiosqlite:///{tmp_path / 'archive.db'}")
    await upgrade_database(engine)
    yield factory
    await engine.dispose()


async def _seed_call(  # noqa: PLR0913 -- one keyword per seeded call fact.
    sessions: Any,
    root: Path,
    *,
    call_id: UUID | None = None,
    status: str = "recorded",
    drill: bool = False,
    source_id: str = "radio",
    toneset_id: str = "station-1",
    agency_id: str | None = "county-fire",
    started_at: datetime = STARTED,
) -> UUID:
    call_id = call_id or uuid4()
    audio = root / f"{call_id}.mp3"
    audio.write_bytes(b"ID3" + call_id.bytes * 64)
    async with sessions() as session:
        session.add(
            Call(id=call_id, started_at=started_at, source_id=source_id, status=status, drill=drill)
        )
        session.add(
            CallToneSet(
                call_id=call_id,
                toneset_id=toneset_id,
                detected_at=started_at,
                matched_segment_freqs=[701.5, 1199.0],
                agency_id=agency_id,
                agency_name="County Fire" if agency_id else None,
                agency_kind="fire" if agency_id else None,
            )
        )
        session.add(
            Recording(
                call_id=call_id,
                format="mp3",
                path=str(audio),
                duration_s=12.5,
                size_bytes=audio.stat().st_size,
            )
        )
        await session.commit()
    return call_id


async def _job(sessions: Any, call_id: UUID) -> ArchiveJob:
    async with sessions() as session:
        job = await session.scalar(select(ArchiveJob).where(ArchiveJob.call_id == call_id))
    assert job is not None
    return job


def _service(
    sessions: Any,
    config: AppConfig,
    clock: Callable[[], datetime],
    backend_factory: Any = build_backend,
) -> ArchiveService:
    return ArchiveService(
        config,
        EventBus(),
        sessions,
        clock=clock,
        backend_factory=backend_factory,
        unit_random=lambda: 0.0,
    )


def _facts() -> CallFacts:
    return CallFacts(
        call_id=str(CALL_ID),
        source_id="radio",
        status="recorded",
        drill=False,
        started_at=STARTED,
        tone_sets=[
            ToneSetFacts(
                toneset_id="station-1",
                detected_at=STARTED,
                matched_frequencies_hz=[701.5, 1199.0],
                agency_id="county-fire",
                agency_name="County Fire",
                agency_kind="fire",
            )
        ],
        cad_incidents=[
            {
                "feed_id": "cad",
                "incident_id": "INC-1",
                "agency": {"name": "County Fire", "key": "county fire", "category": "fire"},
                "type": {"raw": "STRUCTURE FIRE", "key": "structure fire", "code": None},
                "address_clean": "100 Example Ave",
                "cross_streets": ["Sample St"],
                "municipality": {"raw": "Exampleton", "name": "Exampleton"},
                "received_at": "2026-03-04T05:07:00+00:00",
                "matched_at": "2026-03-04T05:07:01+00:00",
                "delta_s": 53.0,
            }
        ],
        transcript={
            "text": "Engine 5 respond to 100 Example Ave",
            "engine": "wyoming",
            "model": None,
            "language": "en",
            "created_at": "2026-03-04T05:07:30+00:00",
        },
    )


# A: sidecar golden plus schema validation.
def test_sidecar_matches_golden_and_schema() -> None:
    recording = RecordingFacts(
        file="000000_station-1_x.mp3",
        codec="mp3",
        size_bytes=2048,
        sha256="a" * 64,
        duration_s=12.5,
    )
    document = build_sidecar(_facts(), [recording], _config())
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(document, schema)
    assert document["tonewatch_version"] == __version__
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert {**document, "tonewatch_version": "0.0.0"} == golden
    assert encode_sidecar(document) == encode_sidecar(dict(document))
    assert document["schema"] == "tonewatch.call/1"
    assert document["transcript"] == _facts().transcript
    jsonschema.validate({**document, "transcript": None}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**document, "transcript": {"text": "x"}}, schema)


def test_sidecar_schema_rejects_unknown_versions() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    document = build_sidecar(_facts(), [], AppConfig())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**document, "schema": "tonewatch.call/2"}, schema)
    assert document["source"]["name"] is None and document["tone_sets"][0]["tones"] == []


# B: path template rendering.
def test_path_template_renders_default_layout_in_utc() -> None:
    local = STARTED.astimezone(__import__("zoneinfo").ZoneInfo("America/Chicago"))
    key = render_key(
        _target().path_template,
        call_id=str(CALL_ID),
        started_at=local,
        source="radio",
        tone_set="station-1",
        agency="county-fire",
    )
    assert key == f"county-fire/2026/03/04/050607_station-1_{CALL_ID}"


def test_path_template_handles_missing_and_unsafe_values() -> None:
    key = render_key(
        "{source}/{agency}/{tone_set}/{started_at:%H:%M}/{started_at}/{call_id}",
        call_id="id/../x",
        started_at=STARTED.replace(tzinfo=None),
        source="../etc",
        tone_set=None,
        agency=None,
    )
    assert key == "etc/unassigned/unknown/05_06/2026-03-04T05_06_07_00_00/id_.._x"
    assert ".." not in key.split("/")


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("{agency}/{yyyy}", "must contain {call_id}"),
        ("{call_id}/{secret}", "unsupported path_template placeholder"),
        ("{call_id!r}", "unsupported path_template placeholder"),
        ("{agency:>10}/{call_id}", "only {started_at}"),
        ("/abs/{call_id}", "relative"),
        ("a//{call_id}", "relative"),
        ("../{call_id}", "'..' segments"),
        ("a b/{call_id}", "literal text"),
        ("{call_id", "invalid path_template"),
    ],
)
def test_path_template_validation(template: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _target(path_template=template)


def test_target_config_rules() -> None:
    assert _target(retention="offload").retention == "offload"
    with pytest.raises(ValidationError, match="credentials, a query"):
        _target(endpoint_url="https://user:pw@s3.example.test")
    with pytest.raises(ValidationError, match="allow_insecure_http"):
        _target(endpoint_url="http://s3.example.test")
    assert _target(endpoint_url="http://s3.example.test", allow_insecure_http=True)
    assert _target(endpoint_url=None).endpoint_url is None
    with pytest.raises(ValidationError, match="duplicate archive target id"):
        AppConfig(archive_targets=[_target(), _target()])
    for filters, label in (
        (ArchiveFilters(sources=["nope"]), "source"),
        (ArchiveFilters(tone_sets=["nope"]), "tone set"),
        (ArchiveFilters(agencies=["nope"]), "agency"),
    ):
        with pytest.raises(ValidationError, match=f"missing {label} nope"):
            _config(_target(filters=filters))
    with pytest.raises(ValidationError, match="does not match any of the expected tags"):
        AppConfig.model_validate({"archive_targets": [{"type": "ftp", "id": "x"}]})


def test_codec_and_media_type_helpers() -> None:
    assert codec_for("a/b.MP3") == "mp3" and codec_for("x.ogg") == "opus"
    assert codec_for("noext") == "unknown"
    assert media_type("opus") == "audio/ogg" and media_type("x") == "application/octet-stream"


# I: SSRF policy for endpoints.
@pytest.mark.asyncio
async def test_private_endpoint_needs_explicit_allow(fake_s3: FakeS3) -> None:
    with pytest.raises(ValidationError, match="allow_private_endpoint"):
        _target(endpoint_url="https://192.168.1.20:9000", allow_private_endpoint=False)
    with pytest.raises(ValidationError, match="endpoint_url is not allowed"):
        _target(endpoint_url="https://127.0.0.1:9000", allow_private_endpoint=True)
    assert _target(endpoint_url="https://192.168.1.20:9000", allow_private_endpoint=True)
    # A public name that resolves into a private range is refused at connect time.
    blocked = S3Backend(_target(allow_private_endpoint=False), resolver=fake_getaddrinfo)
    with pytest.raises(ArchiveError, match="blocked") as error:
        await blocked.stat("x")
    assert error.value.retryable is False
    allowed = S3Backend(_target(allow_private_endpoint=True), resolver=fake_getaddrinfo)
    assert await allowed.stat("x") is None
    assert fake_s3.requests == [("HEAD", "x")]


def test_sigv4_matches_the_published_aws_example() -> None:
    headers = sign_v4(
        "GET",
        host="examplebucket.s3.amazonaws.com",
        path="/test.txt",
        query={},
        headers={"Range": "bytes=0-9"},
        payload_sha256=EMPTY_SHA256,
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # noqa: S106 -- AWS example key.
        region="us-east-1",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["authorization"].endswith(
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )
    with_query = sign_v4(
        "GET",
        host="h",
        path="/",
        query={"b": "2 3", "a": "1"},
        headers={},
        payload_sha256=EMPTY_SHA256,
        access_key_id="k",
        secret_access_key="s",  # noqa: S106 -- invented test credential.
        region="us-east-1",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert with_query["authorization"] != headers["authorization"]
    assert uri_encode("a b/ü~", keep_slash=True) == "a%20b/%C3%BC~"


@pytest.mark.asyncio
async def test_s3_backend_virtual_host_put_stat_get_delete_and_probe(fake_s3: FakeS3) -> None:
    backend = S3Backend(
        _target(path_style=False, sse="AES256", storage_class="STANDARD_IA"),
        clock=lambda: STARTED,
    )
    digest = hashlib.sha256(b"abc").hexdigest()
    result = await backend.put("a b/c.json", b"abc", content_type="application/json", sha256=digest)
    assert result.etag == hashlib.md5(b"abc", usedforsecurity=False).hexdigest()
    assert ("calls", "a b/c.json") in fake_s3.objects
    stat = await backend.stat("a b/c.json")
    assert stat is not None and stat.size == 3 and stat.sha256 == digest
    assert await backend.get("a b/c.json") == b"abc"
    assert await backend.get("missing") is None
    await backend.delete("a b/c.json")
    await backend.delete("a b/c.json")
    await backend.probe()
    assert fake_s3.keys() == set()
    await backend.aclose()


@pytest.mark.asyncio
async def test_s3_errors_are_bounded_redacted_and_classified(
    fake_s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = S3Backend(_target())
    fake_s3.fail_statuses = [503, 403]
    with pytest.raises(ArchiveError, match="HTTP 503 SlowDown") as retry:
        await backend.get("k")
    assert retry.value.retryable
    with pytest.raises(ArchiveError, match="HTTP 403") as fatal:
        await backend.put("k", b"x", content_type="text/plain", sha256="0")
    assert not fatal.value.retryable

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connect failed for {SECRET}", request=request)  # noqa: TRY003 -- simulated transport error text.

    monkeypatch.setattr(S3Backend, "transport_factory", lambda: httpx.MockTransport(broken))
    with pytest.raises(ArchiveError) as network:
        await backend.stat("k")
    assert SECRET not in str(network.value) and network.value.retryable

    def huge(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (16 * 1024 * 1024 + 1))

    monkeypatch.setattr(S3Backend, "transport_factory", lambda: httpx.MockTransport(huge))
    with pytest.raises(ArchiveError, match="size limit"):
        await backend.get("k")


@pytest.mark.asyncio
async def test_probe_fails_when_the_object_does_not_verify(fake_s3: FakeS3) -> None:
    fake_s3.corrupt_head_sha256 = True
    with pytest.raises(ArchiveError, match="probe object did not verify"):
        await S3Backend(_target()).probe()
    assert fake_s3.keys() == set()


@pytest.mark.asyncio
async def test_unresolvable_endpoint_is_retryable() -> None:
    def nothing(*_args: object, **_kwargs: object) -> list[Any]:
        return []

    with pytest.raises(ArchiveError, match="did not resolve") as error:
        await S3Backend(_target(), resolver=nothing).stat("k")
    assert error.value.retryable


# C: enqueue only after recording close and the CAD late-enrichment window.
@pytest.mark.asyncio
async def test_job_waits_for_close_and_cad_window(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED + timedelta(seconds=20))
    config = _config(_target(), cad_window_s=300)
    bus = EventBus()
    service = ArchiveService(config, bus, sessions, clock=clock, poll_interval_s=60)
    call_id = await _seed_call(sessions, tmp_path, status="active")
    await service.start()
    try:
        bus.publish(ToneDetected(call_id, "station-1", STARTED, "radio"))
        bus.publish(CallClosed(call_id, "failed", "radio"))
        bus.publish(CallClosed(call_id, "recorded", "radio"))
        async with asyncio.timeout(5):
            while True:
                async with sessions() as session:
                    jobs = (await session.scalars(select(ArchiveJob))).all()
                if jobs:
                    break
                await asyncio.sleep(0.01)
    finally:
        await service.stop()
    assert len(jobs) == 1
    job = await _job(sessions, call_id)
    due = STARTED + timedelta(seconds=330)
    assert job.next_attempt_at.replace(tzinfo=UTC) == due
    async with sessions() as session:
        await session.execute(update(Call).where(Call.id == call_id).values(status="recorded"))
        await session.commit()
    clock.now = due - timedelta(seconds=1)
    await service.run_once()
    assert fake_s3.requests == [] and (await _job(sessions, call_id)).status == "pending"
    clock.now = due
    await service.run_once()
    assert (await _job(sessions, call_id)).status == "done"


@pytest.mark.asyncio
async def test_job_without_cad_feeds_is_due_at_close_and_waits_for_persistence(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED + timedelta(seconds=40))
    service = _service(sessions, _config(_target()), clock)
    call_id = await _seed_call(sessions, tmp_path, status="active")
    assert await service.enqueue(call_id, source_id="radio", drill=False) == 1
    assert await service.enqueue(call_id, source_id="radio", drill=False) == 0
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "pending" and job.attempts == 0
    assert job.next_attempt_at.replace(tzinfo=UTC) == clock.now + timedelta(seconds=1)
    assert fake_s3.requests == []


# D: retry with backoff, terminal failure, and restart resume.
def test_backoff_is_exponential_bounded_and_jittered() -> None:
    assert backoff_delay(1, base_s=30, cap_s=3600, unit=0.0) == 15
    assert backoff_delay(2, base_s=30, cap_s=3600, unit=0.999) == pytest.approx(59.97)
    assert backoff_delay(20, base_s=30, cap_s=3600, unit=1.0) == 3600


@pytest.mark.asyncio
async def test_retry_backoff_then_terminal_failure(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    service = _service(sessions, _config(_target(max_attempts=3)), clock)
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    fake_s3.fail_statuses = [503] * 10
    await service.run_once()
    job = await _job(sessions, call_id)
    assert (job.status, job.attempts) == ("pending", 1)
    assert job.next_attempt_at.replace(tzinfo=UTC) == STARTED + timedelta(seconds=15)
    assert "HTTP 503" in (job.last_error or "")
    await service.run_once()
    assert (await _job(sessions, call_id)).attempts == 1
    clock.now = STARTED + timedelta(seconds=15)
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.next_attempt_at.replace(tzinfo=UTC) == clock.now + timedelta(seconds=30)
    clock.now += timedelta(seconds=30)
    await service.run_once()
    job = await _job(sessions, call_id)
    assert (job.status, job.attempts) == ("failed", 3)
    assert job.completed_at is None


@pytest.mark.asyncio
async def test_restart_resumes_pending_and_interrupted_jobs(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    config = _config(_target())
    first = _service(sessions, config, clock)
    pending = await _seed_call(sessions, tmp_path)
    interrupted = await _seed_call(sessions, tmp_path)
    await first.enqueue(pending, source_id="radio", drill=False)
    await first.enqueue(interrupted, source_id="radio", drill=False)
    fake_s3.fail_statuses = [500]
    await first.run_once()
    async with sessions() as session:
        rows = {row.call_id: row for row in (await session.scalars(select(ArchiveJob))).all()}
        rows[interrupted].status = "running"
        rows[interrupted].attempts = 0
        rows[pending].status = "pending"
        await session.commit()
    second = _service(sessions, config, clock)
    clock.now += timedelta(hours=1)
    await second.run_once()
    assert (await _job(sessions, pending)).status == "done"
    assert (await _job(sessions, interrupted)).status == "done"


@pytest.mark.asyncio
async def test_expired_and_missing_jobs_fail_terminally(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    service = _service(sessions, _config(_target(max_age_hours=1, concurrency=4)), clock)
    old = await _seed_call(sessions, tmp_path)
    gone = await _seed_call(sessions, tmp_path)
    no_audio = await _seed_call(sessions, tmp_path)
    for call_id in (old, gone, no_audio):
        await service.enqueue(call_id, source_id="radio", drill=False)
    async with sessions() as session:
        for row in (await session.scalars(select(Recording))).all():
            if row.call_id == no_audio:
                await session.delete(row)
        job = await session.scalar(select(ArchiveJob).where(ArchiveJob.call_id == gone))
        assert job is not None
        job.call_id = uuid4()
        await session.commit()
    async with sessions() as session:
        await session.execute(
            update(ArchiveJob)
            .where(ArchiveJob.call_id == old)
            .values(created_at=STARTED - timedelta(hours=2))
        )
        await session.commit()
    await service.run_once()
    async with sessions() as session:
        waiting = (await session.scalars(select(ArchiveJob.status))).all()
    assert sorted(waiting) == ["failed", "failed", "pending"]
    clock.now += timedelta(minutes=5)
    await service.run_once()
    assert (await _job(sessions, old)).last_error == "job exceeded max_age_hours"
    assert (await _job(sessions, no_audio)).last_error == "recording is no longer available locally"
    async with sessions() as session:
        errors = {row.last_error for row in (await session.scalars(select(ArchiveJob))).all()}
    assert "call no longer exists" in errors
    assert fake_s3.requests == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_local_file_errors_are_retried(sessions: Any, tmp_path: Path) -> None:
    clock = Clock(STARTED)
    service = _service(sessions, _config(_target()), clock)
    call_id = await _seed_call(sessions, tmp_path)
    (tmp_path / f"{call_id}.mp3").unlink()
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "pending" and "local file error" in (job.last_error or "")


# E: kill mid-upload resumes without duplicates.
@pytest.mark.asyncio
async def test_kill_after_audio_put_resumes_without_duplicates(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    config = _config(_target(index_jsonl=True))
    first = _service(sessions, config, clock)
    call_id = await _seed_call(sessions, tmp_path)
    await first.enqueue(call_id, source_id="radio", drill=False)
    fake_s3.crash_on_put_suffix = ".json"
    with pytest.raises(asyncio.CancelledError):
        await first.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "running" and job.object_key is not None
    audio_key = f"{job.object_key}.mp3"
    assert fake_s3.keys() == {audio_key}
    second = _service(sessions, config, clock)
    await second.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "done" and job.sidecar_sha256 is not None
    index_key = "index/2026-03-04.jsonl"
    assert fake_s3.keys() == {audio_key, f"{job.object_key}.json", index_key}
    assert fake_s3.put_count(audio_key) == 1
    sidecar = json.loads(fake_s3.body(f"{job.object_key}.json"))
    audio = (tmp_path / f"{call_id}.mp3").read_bytes()
    assert sidecar["recordings"][0]["sha256"] == hashlib.sha256(audio).hexdigest()
    assert sidecar["recordings"][0]["file"] == audio_key.rsplit("/", 1)[-1]
    # A full re-run (for example after late CAD enrichment) writes nothing new.
    await second.requeue_sidecar(call_id)
    puts = len([item for item in fake_s3.requests if item[0] == "PUT"])
    await second.run_once()
    assert (await _job(sessions, call_id)).status == "done"
    assert len([item for item in fake_s3.requests if item[0] == "PUT"]) == puts
    assert fake_s3.body(index_key).count(f'"call_id": "{call_id}"'.encode()) == 1


@pytest.mark.asyncio
async def test_a_wake_during_dispatch_is_not_lost(
    sessions: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ArchiveService(
        _config(_target()), EventBus(), sessions, clock=Clock(STARTED), poll_interval_s=60.0
    )
    calls = 0
    second = asyncio.Event()

    async def dispatch() -> list[asyncio.Task[None]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            # A requeue lands after the first dispatch has already queried due jobs.
            service._wake.set()
        else:
            second.set()
        return []

    monkeypatch.setattr(service, "dispatch", dispatch)
    await service.start()
    try:
        async with asyncio.timeout(2):
            await second.wait()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_late_enrichment_overwrites_only_the_sidecar(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    bus = EventBus()
    service = ArchiveService(
        _config(_target()), bus, sessions, clock=clock, unit_random=lambda: 0.0
    )
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    job = await _job(sessions, call_id)
    first_sha = job.sidecar_sha256
    async with sessions() as session:
        session.add(
            CadIncident(
                feed_id="cad",
                incident_id="INC-9",
                agency_name="County Fire",
                agency_key="county fire",
                type_raw="ALARM",
                type_key="alarm",
                address_clean="1 Example Way",
                received_at=STARTED,
                status="open",
                first_seen_at=STARTED,
                last_seen_at=STARTED,
            )
        )
        session.add(
            CallCadIncident(
                call_id=call_id, feed_id="cad", incident_id="INC-9", matched_at=STARTED, delta_s=0
            )
        )
        await session.commit()
    await service.start()
    try:
        bus.publish(
            CallEnriched(call_id, "cad", "INC-9", {}, STARTED),
        )
        async with asyncio.timeout(5):
            while (await _job(sessions, call_id)).sidecar_sha256 == first_sha:  # noqa: ASYNC110 -- polls persisted state, bounded above.
                await asyncio.sleep(0.01)
    finally:
        await service.stop()
    audio_key = f"{job.object_key}.mp3"
    assert fake_s3.put_count(audio_key) == 1
    assert fake_s3.put_count(f"{job.object_key}.json") == 2
    sidecar = json.loads(fake_s3.body(f"{job.object_key}.json"))
    assert sidecar["cad_incidents"][0]["incident_id"] == "INC-9"


# F: hash or size mismatch is not marked done.
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["head_sha256", "etag"])
async def test_verification_mismatch_is_not_done(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3, mode: str
) -> None:
    service = _service(sessions, _config(_target()), Clock(STARTED))
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    if mode == "etag":
        fake_s3.wrong_etag = True
    else:
        fake_s3.corrupt_head_sha256 = True
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "pending" and job.completed_at is None
    assert "ETag" in (job.last_error or "") or "did not verify" in (job.last_error or "")


@pytest.mark.asyncio
async def test_kms_etag_is_not_compared_to_md5(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    service = _service(sessions, _config(_target(sse="aws:kms")), Clock(STARTED))
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    fake_s3.wrong_etag = True
    await service.run_once()
    assert (await _job(sessions, call_id)).status == "done"


# G: filters.
@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_filters_select_calls(sessions: Any, tmp_path: Path) -> None:
    targets = [
        _target(id="all-calls"),
        _target(id="by-source", filters=ArchiveFilters(sources=["radio"])),
        _target(id="by-tone", filters=ArchiveFilters(tone_sets=["other"])),
        _target(id="by-agency", filters=ArchiveFilters(agencies=["county-fire"])),
        _target(id="with-drills", filters=ArchiveFilters(skip_drills=False)),
    ]
    service = _service(sessions, _config(*targets), Clock(STARTED))
    real = await _seed_call(sessions, tmp_path)
    drill = await _seed_call(sessions, tmp_path, drill=True)
    other = await _seed_call(sessions, tmp_path, toneset_id="other", agency_id=None)
    assert await service.enqueue(real, source_id="radio", drill=False) == 5
    assert await service.enqueue(drill, source_id="radio", drill=True) == 1
    assert await service.enqueue(other, source_id="radio", drill=False) == 5
    assert await service.enqueue(uuid4(), source_id="elsewhere", drill=False) == 4
    await service.run_once()
    async with sessions() as session:
        rows = (await session.scalars(select(ArchiveJob))).all()
    status = {(row.call_id, row.target_id): row.status for row in rows}
    assert status[(real, "by-tone")] == "skipped"
    assert status[(other, "by-agency")] == "skipped"
    assert status[(other, "by-tone")] == "done"
    assert status[(real, "by-agency")] == status[(real, "by-source")] == "done"
    assert status[(drill, "with-drills")] == "done"


@pytest.mark.asyncio
async def test_drill_job_is_skipped_if_the_call_turns_out_to_be_a_drill(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    service = _service(sessions, _config(_target()), Clock(STARTED))
    call_id = await _seed_call(sessions, tmp_path, drill=True)
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    assert (await _job(sessions, call_id)).status == "skipped"
    assert fake_s3.requests == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_concurrency_limit_and_disabled_targets(sessions: Any, tmp_path: Path) -> None:
    service = _service(sessions, _config(_target(concurrency=1)), Clock(STARTED))
    first = await _seed_call(sessions, tmp_path)
    second = await _seed_call(sessions, tmp_path)
    await service.enqueue(first, source_id="radio", drill=False)
    await service.enqueue(second, source_id="radio", drill=False)
    started = await service.dispatch()
    assert len(started) == 1
    await asyncio.gather(*started)
    await service.run_once()
    assert {(await _job(sessions, item)).status for item in (first, second)} == {"done"}
    bus_users = service.bus.subscriber_count
    await service.start()
    assert service.bus.subscriber_count == bus_users + 1
    await service.reload(_config(_target(enabled=False)))
    assert service.bus.subscriber_count == bus_users
    await service.reload(_config(_target(enabled=False)))
    await service.stop()
    assert await service.dispatch() == []
    assert await service.enqueue(uuid4(), source_id="radio", drill=False) == 0
    await service.requeue_sidecar(first)
    assert (await _job(sessions, first)).status == "done"


@pytest.mark.asyncio
async def test_backend_is_rebuilt_when_a_target_changes(sessions: Any) -> None:
    built: list[S3ArchiveTarget] = []

    class Backend:
        def __init__(self, target: S3ArchiveTarget) -> None:
            built.append(target)

        async def aclose(self) -> None:
            raise RuntimeError

    service = _service(sessions, _config(_target()), Clock(STARTED), backend_factory=Backend)
    target = _target()
    assert service._backend(target) is service._backend(target)
    await service.reload(_config(_target(concurrency=3)))
    service._backend(_target(concurrency=3))
    assert len(built) == 2
    await service.stop()


@pytest.mark.asyncio
async def test_load_call_facts_missing_call(sessions: Any) -> None:
    async with sessions() as session:
        assert await load_call_facts(session, uuid4()) is None
