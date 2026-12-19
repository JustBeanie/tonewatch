"""Archive offload, cleanup, health, admin alerts, backfill, attempts and the archived event."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import select
from test_archive import SECRET, STARTED, Clock, _config, _job, _seed_call, _target

from conftest import FakeS3
from tonewatch.admin.alerts import AdminAlertEngine
from tonewatch.alerts.dispatcher import AlertDispatcher
from tonewatch.alerts.mqtt import MqttPublisher
from tonewatch.api.metrics import render_metrics
from tonewatch.api.routes.ws import serialize_event
from tonewatch.archive.backend import ArchiveError
from tonewatch.archive.service import ArchiveService, redact_target
from tonewatch.config.models import AdminAlertsConfig, AppConfig, ArchiveFilters, MqttTarget
from tonewatch.events import CallArchived, EventBus
from tonewatch.recording.retention import RetentionPolicy, RetentionService
from tonewatch.storage.db import create_database, upgrade_database
from tonewatch.storage.models import ArchiveAttempt, ArchiveJob, Recording


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[Any]:
    engine, factory = create_database(f"sqlite+aiosqlite:///{tmp_path / 'admin.db'}")
    await upgrade_database(engine)
    yield factory
    await engine.dispose()


def _offload_config(**changes: Any) -> AppConfig:
    return _config(_target(retention="offload", **changes))


def _make(
    sessions: Any,
    config: AppConfig,
    clock: Clock,
    root: Path | None,
    bus: EventBus | None = None,
    **kwargs: Any,
) -> ArchiveService:
    return ArchiveService(
        config,
        bus or EventBus(),
        sessions,
        clock=clock,
        unit_random=lambda: 0.0,
        recordings_root=root,
        **kwargs,
    )


async def _recording(sessions: Any, call_id: UUID) -> Recording:
    async with sessions() as session:
        row = await session.scalar(select(Recording).where(Recording.call_id == call_id))
    assert row is not None
    return row


async def _attempts(sessions: Any) -> list[ArchiveAttempt]:
    async with sessions() as session:
        return list(
            (await session.scalars(select(ArchiveAttempt).order_by(ArchiveAttempt.id))).all()
        )


# E: offload deletes the local file only after the upload verified.
@pytest.mark.asyncio
async def test_e_offload_deletes_only_after_verified_upload(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    service = _make(sessions, _offload_config(), clock, tmp_path)
    call_id = await _seed_call(sessions, tmp_path)
    audio = tmp_path / f"{call_id}.mp3"
    body = audio.read_bytes()
    await service.enqueue(call_id, source_id="radio", drill=False)
    fake_s3.corrupt_head_sha256 = True
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "pending" and "did not verify" in (job.last_error or "")
    assert audio.is_file(), "a failed verify must never delete the local recording"
    assert (await _recording(sessions, call_id)).archived_at is None
    fake_s3.corrupt_head_sha256 = False
    clock.now += timedelta(hours=2)
    await service.run_once()
    job = await _job(sessions, call_id)
    row = await _recording(sessions, call_id)
    assert job.status == "done"
    assert row.archived_target_id == "bucket-a" and row.archived_key == f"{job.object_key}.mp3"
    assert row.archived_sha256 == hashlib.sha256(body).hexdigest()
    assert not audio.exists()
    assert fake_s3.body(f"{job.object_key}.mp3") == body
    # Proxied playback serves the archived bytes, checked against the recorded hash.
    assert await service.fetch_recording(row) == body
    fake_s3.objects.clear()
    assert await service.fetch_recording(row) is None
    statuses = [item.status for item in await _attempts(sessions)]
    assert statuses == ["retry", "done"]


# E: a crash after the verified commit but before the delete resumes on the next start.
@pytest.mark.asyncio
async def test_e_crash_between_verify_and_delete_resumes(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(STARTED)
    first = _make(sessions, _offload_config(), clock, tmp_path)
    call_id = await _seed_call(sessions, tmp_path)
    audio = tmp_path / f"{call_id}.mp3"
    await first.enqueue(call_id, source_id="radio", drill=False)

    async def crash(call_ids: object = None) -> int:
        # Startup recovery finds nothing to do; the post-upload delete "crashes".
        if call_ids is None:
            return 0
        raise asyncio.CancelledError

    monkeypatch.setattr(first, "_offload_sweep", crash)
    with pytest.raises(asyncio.CancelledError):
        await first.run_once()
    assert (await _job(sessions, call_id)).status == "done"
    assert (await _recording(sessions, call_id)).archived_at is not None
    assert audio.is_file()
    second = _make(sessions, _offload_config(), clock, tmp_path)
    await second.run_once()
    assert not audio.exists()
    puts = len([item for item in fake_s3.requests if item[0] == "PUT"])
    # A later sidecar refresh verifies the remote recording instead of reading a missing file.
    await second.requeue_sidecar(call_id)
    await second.run_once()
    assert (await _job(sessions, call_id)).status == "done"
    assert len([item for item in fake_s3.requests if item[0] == "PUT"]) == puts
    # If the archive lost the recording, the job fails instead of rewriting a wrong sidecar.
    job = await _job(sessions, call_id)
    fake_s3.objects = {
        key: value for key, value in fake_s3.objects.items() if key[1] != f"{job.object_key}.mp3"
    }
    await second.requeue_sidecar(call_id)
    await second.run_once()
    assert "missing or changed" in ((await _job(sessions, call_id)).last_error or "")


# E: offload never touches files outside the recordings root, and waits for other targets.
@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_e_offload_respects_root_and_other_targets(sessions: Any, tmp_path: Path) -> None:
    clock = Clock(STARTED)
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "recordings"
    root.mkdir()
    service = _make(sessions, _offload_config(), clock, root)
    stray = await _seed_call(sessions, outside)
    await service.enqueue(stray, source_id="radio", drill=False)
    await service.run_once()
    assert (await _job(sessions, stray)).status == "done"
    assert (outside / f"{stray}.mp3").is_file()
    assert (await _recording(sessions, stray)).archived_at is not None
    no_root = _make(sessions, _offload_config(), clock, None)
    assert await no_root._offload_sweep() == 0
    # A second, copy target still needs the file, so the offload waits until it settles.
    config = _config(
        _target(retention="offload"), _target(id="copy-b", name="Copy B", concurrency=1)
    )
    both = _make(sessions, config, clock, root)
    call_id = await _seed_call(sessions, root)
    audio = root / f"{call_id}.mp3"
    await both.enqueue(call_id, source_id="radio", drill=False)
    async with sessions() as session:
        jobs = list(
            (await session.scalars(select(ArchiveJob).where(ArchiveJob.call_id == call_id))).all()
        )
        copy_job = next(job for job in jobs if job.target_id == "copy-b")
        copy_job.next_attempt_at = STARTED + timedelta(hours=1)
        await session.commit()
    await both.run_once()
    assert (await _recording(sessions, call_id)).archived_at is not None
    assert audio.is_file()
    clock.now += timedelta(hours=2)
    await both.run_once()
    assert not audio.exists()


# E: retention neither double-deletes nor errors on offloaded recordings.
@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_e_retention_skips_offloaded_files(sessions: Any, tmp_path: Path) -> None:
    clock = Clock(STARTED)
    service = _make(sessions, _offload_config(), clock, tmp_path)
    call_id = await _seed_call(sessions, tmp_path)
    kept = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    assert not (tmp_path / f"{call_id}.mp3").exists()
    retention = RetentionService(
        tmp_path, RetentionPolicy(max_age_days=None, max_total_bytes=None, max_count=1)
    )
    async with sessions() as session:
        plan = await retention.plan(session)
        assert plan.recording_ids == ()
        await retention.apply(session, plan)
    aged = RetentionService(
        tmp_path,
        RetentionPolicy(max_age_days=1, max_total_bytes=None),
        clock=(STARTED + timedelta(days=400)).timestamp,
    )
    offloaded = await _recording(sessions, call_id)
    local = await _recording(sessions, kept)
    async with sessions() as session:
        plan = await aged.plan(session)
        # The offloaded row ages out, but only the local file is in the delete list.
        assert {offloaded.id, local.id} <= set(plan.recording_ids)
        assert plan.recording_paths == (Path(local.path),)
        assert plan.recording_bytes == local.size_bytes
        await aged.apply(session, plan)
    assert not (tmp_path / f"{kept}.mp3").exists()


# F: removed or disabled targets cancel their queued jobs instead of leaving them pending.
@pytest.mark.asyncio
async def test_f_removed_or_disabled_targets_cancel_pending_jobs(
    sessions: Any, tmp_path: Path
) -> None:
    clock = Clock(STARTED)
    config = _config(_target(), _target(id="other-b", name="Other B"))
    service = _make(sessions, config, clock, tmp_path)
    call_id = await _seed_call(sessions, tmp_path)
    assert await service.enqueue(call_id, source_id="radio", drill=False) == 2
    await service.reload(_config(_target(), _target(id="other-b", name="Other", enabled=False)))
    async with sessions() as session:
        jobs = {
            job.target_id: job
            for job in (
                await session.scalars(select(ArchiveJob).where(ArchiveJob.call_id == call_id))
            ).all()
        }
    assert jobs["other-b"].status == "cancelled"
    assert "removed or disabled" in (jobs["other-b"].last_error or "")
    assert jobs["bucket-a"].status == "pending"
    await service.reload(_config())
    assert (await _job(sessions, call_id)).status == "cancelled"
    # A job claimed before the target vanished settles as cancelled, not pending.
    async with sessions() as session:
        job = await session.get(ArchiveJob, jobs["bucket-a"].id)
        assert job is not None
        job.status = "pending"
        await session.commit()
    await service._process(jobs["bucket-a"].id)
    async with sessions() as session:
        job = await session.get(ArchiveJob, jobs["bucket-a"].id)
    assert job is not None and job.status == "cancelled"
    # Retry needs an enabled target.
    assert await service.retry_job(jobs["bucket-a"].id) == (
        409,
        "archive target is removed or disabled",
    )


# D: every settled attempt is logged and a terminal job can be retried.
@pytest.mark.asyncio
async def test_d_attempts_are_logged_and_terminal_jobs_retry(
    sessions: Any, tmp_path: Path, fake_s3: FakeS3
) -> None:
    clock = Clock(STARTED)
    service = _make(sessions, _config(_target(max_attempts=1)), clock, tmp_path)
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    fake_s3.fail_statuses = [403]
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "failed"
    attempts = await _attempts(sessions)
    assert [(item.status, item.ok, item.bytes) for item in attempts] == [("failed", False, 0)]
    assert "HTTP 403" in (attempts[0].error or "")
    assert await service.retry_job(9999) == (404, "archive job not found")
    assert await service.retry_job(job.id) == (200, "bucket-a")
    assert await service.retry_job(job.id) == (409, "archive job is pending")
    await service.run_once()
    job = await _job(sessions, call_id)
    attempts = await _attempts(sessions)
    assert job.status == "done" and job.attempts == 0
    assert attempts[-1].ok and attempts[-1].bytes == job.bytes_uploaded > 0
    assert attempts[-1].object_key == job.object_key
    assert await service.retry_job(job.id) == (409, "archive job is done")


# C: health fields come from the outbox and the attempt log.
@pytest.mark.asyncio
async def test_c_health_fields_and_metrics(sessions: Any, tmp_path: Path, fake_s3: FakeS3) -> None:
    clock = Clock(STARTED)
    service = _make(sessions, _config(_target()), clock, tmp_path)
    assert (await service.health())["bucket-a"]["queue_depth"] == 0
    first = await _seed_call(sessions, tmp_path)
    second = await _seed_call(sessions, tmp_path)
    await service.enqueue(first, source_id="radio", drill=False)
    fake_s3.fail_statuses = [503]
    await service.run_once()
    clock.now += timedelta(hours=1)
    await service.enqueue(second, source_id="radio", drill=False)
    health = (await service.health())["bucket-a"]
    size = (await _recording(sessions, first)).size_bytes
    assert health["queue_depth"] == 2
    assert health["bytes_pending"] == size * 2
    assert health["oldest_pending_age_s"] == pytest.approx(3600.0)
    assert health["consecutive_failures"] == 1
    assert health["last_success_at"] is None
    assert "HTTP 503" in str(health["last_error"])
    assert SECRET not in str(health)
    text = render_metrics(
        {"archive": [health]}, configured_archive_ids=["bucket-a", "unknown-target"]
    )
    assert 'tonewatch_archive_queue_depth{target_id="bucket-a"} 2' in text
    assert 'tonewatch_archive_consecutive_failures{target_id="bucket-a"} 1' in text
    assert 'tonewatch_archive_oldest_pending_seconds{target_id="unknown-target"} 0' in text
    clock.now += timedelta(hours=2)
    await service.run_once()
    health = (await service.health())["bucket-a"]
    assert health["queue_depth"] == 0 and health["consecutive_failures"] == 0
    assert health["last_success_at"] is not None and health["oldest_pending_age_s"] is None
    assert redact_target(_target(), f"failed with {SECRET}") == "failed with [REDACTED]"
    assert redact_target(_target(), None) is None


class _Dispatcher:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.bus = EventBus()

    async def dispatch_admin(self, payload: dict[str, object], _targets: object) -> None:
        self.sent.append(payload)


# C: admin alerts fire on N consecutive failures and on backlog age, then recover.
@pytest.mark.asyncio
async def test_c_admin_alert_on_failures_and_backlog_with_recovery() -> None:
    dispatcher = _Dispatcher()
    now = [1000.0]
    engine = AdminAlertEngine(
        AdminAlertsConfig(enabled=True, archive_failures=3, archive_backlog_hours=2),
        dispatcher,
        clock=lambda: now[0],
    )
    healthy = {"consecutive_failures": 0, "oldest_pending_age_s": None}
    await engine.evaluate({"archive": {"bucket-a": healthy}})
    assert dispatcher.sent == []
    await engine.evaluate(
        {"archive": {"bucket-a": {"consecutive_failures": 3, "oldest_pending_age_s": 60}}}
    )
    assert [(item["condition"], item["state"]) for item in dispatcher.sent] == [
        ("archive_failures:bucket-a", "firing")
    ]
    assert dispatcher.sent[0]["archive_failures"] == 3
    now[0] += 400
    await engine.evaluate(
        {"archive": {"bucket-a": {"consecutive_failures": 0, "oldest_pending_age_s": 7300}}}
    )
    assert [(item["condition"], item["state"]) for item in dispatcher.sent[1:]] == [
        ("archive_failures:bucket-a", "resolved"),
        ("archive_backlog:bucket-a", "firing"),
    ]
    now[0] += 400
    await engine.evaluate({"archive": {"bucket-a": healthy}})
    assert (dispatcher.sent[-1]["condition"], dispatcher.sent[-1]["state"]) == (
        "archive_backlog:bucket-a",
        "resolved",
    )


# G: backfill previews and queues matching calls once, honoring filters.
@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_g_backfill_preview_enqueue_idempotent_and_filtered(
    sessions: Any, tmp_path: Path
) -> None:
    clock = Clock(STARTED + timedelta(days=30))
    config = _config(_target(filters=ArchiveFilters(tone_sets=["station-1"])))
    service = _make(sessions, config, clock, tmp_path)
    matching = [await _seed_call(sessions, tmp_path) for _ in range(2)]
    await _seed_call(sessions, tmp_path, toneset_id="other", agency_id=None)
    await _seed_call(sessions, tmp_path, drill=True)
    await _seed_call(sessions, tmp_path, started_at=STARTED - timedelta(days=10))
    await _seed_call(sessions, tmp_path, status="active")
    since, until = STARTED - timedelta(days=1), STARTED + timedelta(days=1)
    size = (await _recording(sessions, matching[0])).size_bytes
    preview = await service.backfill("bucket-a", since, until, apply=False)
    assert preview == {
        "target_id": "bucket-a",
        "calls": 2,
        "bytes": size * 2,
        "existing": 0,
        "filtered": 2,
        "offloaded": 0,
        "truncated": False,
        "queued": 0,
    }
    async with sessions() as session:
        assert list((await session.scalars(select(ArchiveJob))).all()) == []
    applied = await service.backfill("bucket-a", since, until, apply=True)
    assert applied["queued"] == 2
    again = await service.backfill("bucket-a", since, until, apply=True)
    assert again["queued"] == 0 and again["existing"] == 2
    async with sessions() as session:
        jobs = list((await session.scalars(select(ArchiveJob))).all())
    assert sorted(job.call_id for job in jobs) == sorted(matching)
    await service.run_once()
    assert {(await _job(sessions, item)).status for item in matching} == {"done"}
    with pytest.raises(LookupError):
        await service.backfill("missing", since, until, apply=False)


# H: a settled upload publishes the archived event on the bus.
@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_s3")
async def test_h_archived_event_on_bus(sessions: Any, tmp_path: Path) -> None:
    bus = EventBus()
    subscription = bus.subscribe()
    service = _make(sessions, _config(_target()), Clock(STARTED), tmp_path, bus=bus)
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    await service.run_once()
    event = await asyncio.wait_for(subscription.__anext__(), 5)
    assert isinstance(event, CallArchived)
    job = await _job(sessions, call_id)
    assert (event.call_id, event.target_id, event.target_name) == (call_id, "bucket-a", "Bucket A")
    assert event.object_key == job.object_key and event.bytes_uploaded == job.bytes_uploaded
    assert event.retention == "copy" and event.target_type == "s3"


# B: the probe reports success, redacted failures and timeouts without raising.
@pytest.mark.asyncio
async def test_b_probe_results_are_redacted(sessions: Any, fake_s3: FakeS3) -> None:
    service = _make(sessions, _config(_target()), Clock(STARTED), None)
    ok = await service.probe(_target())
    assert ok["ok"] is True and ok["error"] is None
    assert not fake_s3.keys(), "the probe object is deleted"

    class Broken:
        def __init__(self, error: BaseException) -> None:
            self.error = error

        async def probe(self) -> None:
            raise self.error

        async def aclose(self) -> None:
            raise RuntimeError

    for error, expected in (
        (ArchiveError(f"denied for {SECRET}"), "denied for [REDACTED]"),
        (RuntimeError(SECRET), "probe failed: RuntimeError"),
        (TimeoutError(), "probe timed out after 30 s"),
    ):
        broken: Any = Broken(error)

        def factory(_target: object, backend: Any = broken) -> Any:
            return backend

        service.backend_factory = factory
        result = await service.probe(_target())
        assert result == {"ok": False, "error": expected, "elapsed_ms": result["elapsed_ms"]}


class _Publisher:
    def __init__(self) -> None:
        self.archived: list[dict[str, object]] = []

    async def publish_archived(self, payload: dict[str, object]) -> None:
        self.archived.append(payload)


# H: the archived event reaches MQTT through the dispatcher and WS through serialization.
@pytest.mark.asyncio
async def test_h_archived_event_on_mqtt_and_ws(
    sessions: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventBus()
    config = _config(_target())
    dispatcher = AlertDispatcher(config, bus, sessions, settings=SimpleNamespace())
    publisher = _Publisher()
    dispatcher._mqtt["mqtt"] = cast("Any", publisher)
    dispatcher.subscription = bus.subscribe()
    consumer = asyncio.create_task(dispatcher._consume())
    event = CallArchived(
        call_id=UUID("00000000-0000-4000-8000-000000000077"),
        target_id="bucket-a",
        target_name="Bucket A",
        target_type="s3",
        object_key="county-fire/2026/03/04/050607_station-1_x",
        bytes_uploaded=2048,
        retention="offload",
        archived_at=STARTED,
    )
    try:
        bus.publish(event)
        async with asyncio.timeout(5):
            while not publisher.archived:  # noqa: ASYNC110 -- polls the fake, bounded above.
                await asyncio.sleep(0.01)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
    payload = publisher.archived[0]
    assert payload["event"] == "call_archived" and payload["target_name"] == "Bucket A"
    assert payload["call_id"] == str(event.call_id) and payload["bytes"] == 2048
    assert payload["retention"] == "offload" and payload["archived_at"] == STARTED.isoformat()
    message = serialize_event(event)
    assert message["type"] == "call_archived"
    assert message["data"]["target_id"] == "bucket-a"
    assert message["data"]["call_id"] == str(event.call_id)
    real = MqttPublisher(MqttTarget(id="mqtt", name="MQTT"), "home")
    sent: list[str] = []

    async def capture(topic: str, _payload: object, **_options: object) -> None:
        sent.append(topic)

    monkeypatch.setattr(real, "publish", capture)
    await real.publish_archived(payload)
    assert sent == ["tonewatch/home/archived"]
