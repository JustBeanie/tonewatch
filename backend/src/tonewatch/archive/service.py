"""Durable archive outbox: enqueue finished calls and upload them with bounded retries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select, update

from tonewatch.archive.backend import ArchiveBackend, ArchiveError, build_backend
from tonewatch.archive.sidecar import (
    CallFacts,
    RecordingFacts,
    ToneSetFacts,
    as_utc,
    build_sidecar,
    codec_for,
    encode_sidecar,
    media_type,
    render_key,
)
from tonewatch.cad.correlate import _incident_payload
from tonewatch.events import CallClosed, CallEnriched, CallTranscribed, EventBus, Subscription
from tonewatch.storage.models import (
    ArchiveJob,
    CadIncident,
    Call,
    CallCadIncident,
    CallToneSet,
    Recording,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from tonewatch.config.models import AppConfig, ArchiveTarget

LOGGER = structlog.get_logger("tonewatch.archive")
CAD_GRACE_S = 30.0
NOT_READY_DELAY_S = 1.0
PERSISTENCE_GRACE_S = 300.0
_MD5_HEX = re.compile(r"[0-9a-f]{32}")


class _VerifyError(ArchiveError):
    """An uploaded object did not match the local size or hash."""


def backoff_delay(attempts: int, *, base_s: float, cap_s: float, unit: float) -> float:
    """Return a capped exponential delay with equal jitter; ``unit`` is in [0, 1)."""
    delay = min(cap_s, base_s * 2 ** max(0, attempts - 1))
    return delay / 2 + delay / 2 * unit


def _matches(target: ArchiveTarget, facts: CallFacts) -> bool:
    filters = target.filters
    if filters.skip_drills and facts.drill:
        return False
    if filters.sources and facts.source_id not in filters.sources:
        return False
    if filters.tone_sets and not {item.toneset_id for item in facts.tone_sets} & set(
        filters.tone_sets
    ):
        return False
    return not filters.agencies or bool(
        {item.agency_id for item in facts.tone_sets} & set(filters.agencies)
    )


class ArchiveService:
    """Own the archive outbox: one job per (call, target), processed by a background loop."""

    def __init__(
        self,
        config: AppConfig,
        bus: EventBus,
        session_factory: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        backend_factory: Callable[[ArchiveTarget], ArchiveBackend] = build_backend,
        unit_random: Callable[[], float] | None = None,
        poll_interval_s: float = 5.0,
        base_backoff_s: float = 30.0,
        max_backoff_s: float = 3600.0,
    ) -> None:
        """Create a stopped service; ``start`` subscribes and resumes pending jobs."""
        self.config, self.bus, self.session_factory = config, bus, session_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        self.backend_factory = backend_factory
        self.unit_random = unit_random or secrets.SystemRandom().random
        self.poll_interval_s = poll_interval_s
        self.base_backoff_s, self.max_backoff_s = base_backoff_s, max_backoff_s
        self._backends: dict[str, tuple[ArchiveTarget, ArchiveBackend]] = {}
        self._index_locks: dict[str, asyncio.Lock] = {}
        self._inflight: dict[int, asyncio.Task[None]] = {}
        self._inflight_targets: dict[int, str] = {}
        self._subscription: Subscription | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._recovered = False

    def _targets(self) -> dict[str, ArchiveTarget]:
        return {item.id: item for item in self.config.archive_targets if item.enabled}

    async def start(self) -> None:
        """Subscribe and start the worker loop; the first dispatch resumes interrupted jobs."""
        if self._loop_task is not None or self.session_factory is None:
            return
        self._recovered = False
        self._loop_task = asyncio.create_task(self._loop(), name="tonewatch-archive")
        await self._sync_subscription()

    async def _sync_subscription(self) -> None:
        """Listen to call events only while at least one archive target is enabled."""
        if self._loop_task is None:
            return
        if self._targets() and self._subscription is None:
            self._subscription = self.bus.subscribe()
            self._consumer = asyncio.create_task(self._consume(), name="tonewatch-archive-events")
        elif not self._targets() and self._subscription is not None:
            self.bus.unsubscribe(self._subscription)
            self._subscription = None
            if self._consumer is not None:
                self._consumer.cancel()
                await asyncio.gather(self._consumer, return_exceptions=True)
                self._consumer = None

    async def stop(self) -> None:
        """Stop consuming and cancel uploads; interrupted jobs resume on the next start."""
        if self._subscription is not None:
            self.bus.unsubscribe(self._subscription)
            self._subscription = None
        tasks = [task for task in (self._consumer, self._loop_task) if task is not None]
        tasks.extend(self._inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._consumer = self._loop_task = None
        self._inflight.clear()
        self._inflight_targets.clear()
        await self._close_backends(set(self._backends))

    async def reload(self, config: AppConfig) -> None:
        """Apply new targets; changed targets get a fresh backend on next use."""
        self.config = config
        targets = self._targets()
        await self._close_backends(
            {key for key, (old, _backend) in self._backends.items() if targets.get(key) != old}
        )
        await self._sync_subscription()
        self._wake.set()

    async def _close_backends(self, target_ids: set[str]) -> None:
        for target_id in target_ids:
            _target, backend = self._backends.pop(target_id)
            with suppress(Exception):
                await backend.aclose()

    def _backend(self, target: ArchiveTarget) -> ArchiveBackend:
        cached = self._backends.get(target.id)
        if cached is None or cached[0] != target:
            cached = (target, self.backend_factory(target))
            self._backends[target.id] = cached
        return cached[1]

    async def _consume(self) -> None:
        subscription = self._subscription
        if subscription is None:
            return
        async for event in subscription:
            try:
                if isinstance(event, CallClosed) and event.status == "recorded":
                    await self.enqueue(event.call_id, source_id=event.source_id, drill=event.drill)
                elif isinstance(event, (CallEnriched, CallTranscribed)):
                    await self.requeue_sidecar(event.call_id)
            except Exception:
                LOGGER.exception("archive enqueue failed", call_id=str(event_call_id(event)))

    def _cad_window_s(self) -> float:
        windows = [feed.window_after_s for feed in self.config.cad_feeds if feed.enabled]
        return max(windows) + CAD_GRACE_S if windows else 0.0

    async def enqueue(self, call_id: UUID, *, source_id: str, drill: bool) -> int:
        """Queue one job per eligible target, due after the CAD late-enrichment window."""
        targets = [
            target
            for target in self._targets().values()
            if not (target.filters.skip_drills and drill)
            and (not target.filters.sources or source_id in target.filters.sources)
        ]
        if not targets:
            return 0
        now = self.clock()
        created = 0
        async with self.session_factory() as session:
            started_at = await session.scalar(select(Call.started_at).where(Call.id == call_id))
            window = self._cad_window_s()
            due = now
            if window:
                anchor = as_utc(started_at) if started_at is not None else now
                due = max(now, anchor + timedelta(seconds=window))
            existing = set(
                (
                    await session.scalars(
                        select(ArchiveJob.target_id).where(ArchiveJob.call_id == call_id)
                    )
                ).all()
            )
            for target in targets:
                if target.id in existing:
                    continue
                session.add(
                    ArchiveJob(
                        call_id=call_id,
                        target_id=target.id,
                        status="pending",
                        attempts=0,
                        next_attempt_at=due,
                        created_at=now,
                        updated_at=now,
                        bytes_uploaded=0,
                    )
                )
                created += 1
            await session.commit()
        self._wake.set()
        return created

    async def requeue_sidecar(self, call_id: UUID) -> None:
        """Re-run finished jobs after late enrichment or a transcript; only the sidecar changes."""
        if not self._targets():
            return
        now = self.clock()
        async with self.session_factory() as session:
            await session.execute(
                update(ArchiveJob)
                .where(ArchiveJob.call_id == call_id, ArchiveJob.status == "done")
                .values(status="pending", attempts=0, next_attempt_at=now, updated_at=now)
            )
            await session.commit()
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.dispatch()
            except Exception:
                LOGGER.exception("archive dispatch failed")
            self._wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.poll_interval_s)

    async def dispatch(self) -> list[asyncio.Task[None]]:
        """Claim due jobs up to each target's concurrency limit and start them."""
        targets = self._targets()
        if not targets:
            return []
        started: list[asyncio.Task[None]] = []
        now = self.clock()
        async with self.session_factory() as session:
            if not self._recovered:
                # Jobs left running by a crash or kill resume from the start; uploads are
                # idempotent, so already-stored objects are verified and skipped.
                await session.execute(
                    update(ArchiveJob)
                    .where(ArchiveJob.status == "running")
                    .values(status="pending", updated_at=now)
                )
                self._recovered = True
            rows = (
                await session.scalars(
                    select(ArchiveJob)
                    .where(
                        ArchiveJob.status == "pending",
                        ArchiveJob.next_attempt_at <= now,
                        ArchiveJob.target_id.in_(list(targets)),
                    )
                    .order_by(ArchiveJob.next_attempt_at, ArchiveJob.id)
                    .limit(256)
                )
            ).all()
            claimed: list[int] = []
            for job in rows:
                running = sum(
                    1 for item in self._inflight_targets.values() if item == job.target_id
                )
                if (
                    job.id in self._inflight_targets
                    or running >= targets[job.target_id].concurrency
                ):
                    continue
                job.status, job.updated_at = "running", now
                self._inflight_targets[job.id] = job.target_id
                claimed.append(job.id)
            # Commit the claims before any worker can read or settle its row.
            await session.commit()
        for job_id in claimed:
            task = asyncio.create_task(self._run(job_id), name=f"tonewatch-archive-{job_id}")
            self._inflight[job_id] = task
            started.append(task)
        return started

    async def run_once(self) -> None:
        """Dispatch due jobs and wait for them to settle (used by tests and admin tools)."""
        await asyncio.gather(*await self.dispatch())

    async def _run(self, job_id: int) -> None:
        try:
            await self._process(job_id)
        finally:
            self._inflight.pop(job_id, None)
            self._inflight_targets.pop(job_id, None)

    async def _process(self, job_id: int) -> None:
        async with self.session_factory() as session:
            job = await session.get(ArchiveJob, job_id)
            if job is None:
                return
            target = self._targets().get(job.target_id)
            now = self.clock()
            if target is None:
                job.status, job.updated_at = "pending", now
                await session.commit()
                return
            if now - as_utc(job.created_at) > timedelta(hours=target.max_age_hours):
                self._finish(job, "failed", now, error="job exceeded max_age_hours")
                await session.commit()
                return
            try:
                outcome = await self._upload(session, job, target)
            except ArchiveError as exc:
                self._fail(job, target, now, exc)
            except OSError as exc:
                self._fail(job, target, now, ArchiveError(f"local file error: {exc.strerror}"))
            else:
                if outcome == "not_ready":
                    job.status, job.updated_at = "pending", now
                    job.next_attempt_at = now + timedelta(seconds=NOT_READY_DELAY_S)
                else:
                    self._finish(job, outcome, now)
            await session.commit()
            LOGGER.info(
                "archive job settled",
                job_id=job.id,
                target_id=job.target_id,
                status=job.status,
                attempts=job.attempts,
                error=job.last_error,
            )

    def _finish(
        self, job: ArchiveJob, status: str, now: datetime, *, error: str | None = None
    ) -> None:
        job.status, job.updated_at, job.last_error = status, now, error
        if status in {"done", "skipped"}:
            job.completed_at = now

    def _fail(
        self, job: ArchiveJob, target: ArchiveTarget, now: datetime, exc: ArchiveError
    ) -> None:
        job.attempts += 1
        if not exc.retryable or job.attempts >= target.max_attempts:
            self._finish(job, "failed", now, error=str(exc))
            return
        delay = backoff_delay(
            job.attempts,
            base_s=self.base_backoff_s,
            cap_s=self.max_backoff_s,
            unit=self.unit_random(),
        )
        job.status, job.updated_at, job.last_error = "pending", now, str(exc)
        job.next_attempt_at = now + timedelta(seconds=delay)

    async def _upload(self, session: Any, job: ArchiveJob, target: ArchiveTarget) -> str:
        facts = await load_call_facts(session, job.call_id)
        if facts is None:
            # The persistence consumer may still be committing a call that just closed.
            if self.clock() - as_utc(job.created_at) < timedelta(seconds=PERSISTENCE_GRACE_S):
                return "not_ready"
            raise ArchiveError("call no longer exists", retryable=False)
        if facts.status != "recorded":
            return "not_ready"
        if not _matches(target, facts):
            return "skipped"
        recordings = list(
            (await session.scalars(select(Recording).where(Recording.call_id == job.call_id))).all()
        )
        if not recordings:
            raise ArchiveError("recording is no longer available locally", retryable=False)
        primary = facts.primary
        if job.object_key is None:
            job.object_key = render_key(
                target.path_template,
                call_id=facts.call_id,
                started_at=facts.started_at,
                source=facts.source_id,
                tone_set=primary.toneset_id if primary is not None else None,
                agency=primary.agency_id if primary is not None else None,
            )
            # Persist the key first so a resumed job reuses it even if the template changes.
            await session.commit()
        base = job.object_key
        backend = self._backend(target)
        uploaded = 0
        sidecar_files: list[RecordingFacts] = []
        for row in sorted(recordings, key=lambda item: item.id):
            body = await asyncio.to_thread(Path(row.path).read_bytes)
            digest = hashlib.sha256(body).hexdigest()
            suffix = Path(row.path).suffix.lower() or ".bin"
            key = f"{base}{suffix}"
            codec = codec_for(row.path)
            uploaded += await self._put_verified(
                backend, target, key, body, digest, media_type(codec)
            )
            sidecar_files.append(
                RecordingFacts(key.rsplit("/", 1)[-1], codec, len(body), digest, row.duration_s)
            )
        sidecar = encode_sidecar(build_sidecar(facts, sidecar_files, self.config))
        sidecar_digest = hashlib.sha256(sidecar).hexdigest()
        uploaded += await self._put_verified(
            backend, target, f"{base}.json", sidecar, sidecar_digest, "application/json"
        )
        job.sidecar_sha256 = sidecar_digest
        if target.index_jsonl:
            await self._append_index(backend, target, facts, base)
        job.bytes_uploaded += uploaded
        return "done"

    async def _put_verified(
        self,
        backend: ArchiveBackend,
        target: ArchiveTarget,
        key: str,
        body: bytes,
        digest: str,
        content_type: str,
    ) -> int:
        """Upload unless an identical object exists, then verify size and hash."""
        existing = await backend.stat(key)
        if existing is not None and existing.size == len(body) and existing.sha256 == digest:
            return 0
        result = await backend.put(key, body, content_type=content_type, sha256=digest)
        md5_etag = getattr(target, "sse", None) != "aws:kms"
        if (
            md5_etag
            and result.etag is not None
            and _MD5_HEX.fullmatch(result.etag) is not None
            and result.etag != hashlib.md5(body, usedforsecurity=False).hexdigest()
        ):
            raise _VerifyError(f"uploaded {key} ETag does not match the local MD5")
        stored = await backend.stat(key)
        if stored is None or stored.size != len(body) or stored.sha256 != digest:
            raise _VerifyError(f"uploaded {key} did not verify by size and sha256")
        return len(body)

    async def _append_index(
        self, backend: ArchiveBackend, target: ArchiveTarget, facts: CallFacts, base: str
    ) -> None:
        when = as_utc(facts.started_at)
        key = f"index/{when:%Y-%m-%d}.jsonl"
        lock = self._index_locks.setdefault(target.id, asyncio.Lock())
        async with lock:
            current = await backend.get(key) or b""
            marker = f'"call_id": "{facts.call_id}"'.encode()
            if marker in current:
                return
            primary = facts.primary
            line = json.dumps(
                {
                    "call_id": facts.call_id,
                    "started_at": when.isoformat(),
                    "key": base,
                    "source": facts.source_id,
                    "tone_sets": sorted(item.toneset_id for item in facts.tone_sets),
                    "agency": primary.agency_id if primary is not None else None,
                },
                ensure_ascii=False,
            )
            body = current + line.encode("utf-8") + b"\n"
            await self._put_verified(
                backend,
                target,
                key,
                body,
                hashlib.sha256(body).hexdigest(),
                "application/x-ndjson",
            )


def event_call_id(event: object) -> object:
    """Return an event's call id for log context."""
    return getattr(event, "call_id", None)


async def load_call_facts(session: Any, call_id: UUID) -> CallFacts | None:
    """Read the persisted call, tone sets and CAD enrichment used by the sidecar."""
    call = await session.get(Call, call_id)
    if call is None:
        return None
    tone_rows = (
        await session.scalars(select(CallToneSet).where(CallToneSet.call_id == call_id))
    ).all()
    links = (
        await session.scalars(select(CallCadIncident).where(CallCadIncident.call_id == call_id))
    ).all()
    incidents: list[dict[str, Any]] = []
    for link in sorted(links, key=lambda item: (item.feed_id, item.incident_id)):
        row = await session.scalar(
            select(CadIncident).where(
                CadIncident.feed_id == link.feed_id, CadIncident.incident_id == link.incident_id
            )
        )
        if row is not None:
            incidents.append(
                {
                    **_incident_payload(row),
                    "received_at": as_utc(row.received_at).isoformat(),
                    "matched_at": as_utc(link.matched_at).isoformat(),
                    "delta_s": link.delta_s,
                }
            )
    return CallFacts(
        call_id=str(call.id),
        source_id=call.source_id,
        status=call.status,
        drill=bool(call.drill),
        started_at=as_utc(call.started_at),
        tone_sets=[
            ToneSetFacts(
                toneset_id=row.toneset_id,
                detected_at=as_utc(row.detected_at),
                matched_frequencies_hz=list(row.matched_segment_freqs or []),
                agency_id=row.agency_id,
                agency_name=row.agency_name,
                agency_kind=row.agency_kind,
            )
            for row in tone_rows
        ],
        cad_incidents=incidents,
        transcript=transcript_document(call),
    )


def transcript_document(call: Call) -> dict[str, Any] | None:
    """Return the sidecar ``transcript`` object for a call, or ``None`` without one."""
    if call.transcript_text is None:
        return None
    created = call.transcript_created_at
    return {
        "text": call.transcript_text,
        "engine": call.transcript_engine,
        "model": call.transcript_model,
        "language": call.transcript_language,
        "created_at": as_utc(created).isoformat() if created is not None else None,
    }
