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
from sqlalchemy import func, select, update

from tonewatch.admin.health import bounded_error
from tonewatch.api.audit import is_secret_key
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
from tonewatch.events import (
    CallArchived,
    CallClosed,
    CallEnriched,
    CallTranscribed,
    EventBus,
    Subscription,
)
from tonewatch.recording.retention import safe_recording_path
from tonewatch.storage.models import (
    ArchiveAttempt,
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
PROBE_TIMEOUT_S = 30.0
FETCH_TIMEOUT_S = 30.0
MAX_BACKFILL_CALLS = 10_000
ACTIVE_STATUSES = ("pending", "running")
RETRYABLE_STATUSES = frozenset({"failed", "cancelled", "skipped"})
MIN_SECRET_LENGTH = 4
_MD5_HEX = re.compile(r"[0-9a-f]{32}")
# Recordings an offload upload verified: (row, object key, sha256).
_Marks = list[tuple[Recording, str, str]]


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
        recordings_root: Path | None = None,
    ) -> None:
        """Create a stopped service; ``start`` subscribes and resumes pending jobs."""
        self.config, self.bus, self.session_factory = config, bus, session_factory
        # Offload deletes only below this root; without one, local files are never deleted.
        self.recordings_root = recordings_root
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
        await self._cancel_inactive_logged()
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
        if self.session_factory is not None:
            await self._cancel_inactive_logged()
        await self._sync_subscription()
        self._wake.set()

    async def _cancel_inactive_logged(self) -> None:
        try:
            await self.cancel_inactive()
        except Exception:
            LOGGER.exception("archive job cleanup failed")

    async def cancel_inactive(self) -> int:
        """Cancel queued jobs whose target was removed or disabled, so none wait forever."""
        now = self.clock()
        async with self.session_factory() as session:
            result = await session.execute(
                update(ArchiveJob)
                .where(
                    ArchiveJob.status == "pending",
                    ArchiveJob.target_id.not_in(list(self._targets())),
                )
                .values(
                    status="cancelled",
                    updated_at=now,
                    last_error="archive target was removed or disabled",
                )
            )
            await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)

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
            # Clear before dispatching: a wake set while dispatch runs (a requeue that
            # landed after its query) must survive, or that job waits a full poll interval.
            self._wake.clear()
            try:
                await self.dispatch()
            except Exception:
                LOGGER.exception("archive dispatch failed")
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
                # Finish offloads that a crash interrupted after the upload verified.
                await session.commit()
                await self._offload_sweep()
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
            uploaded_before = job.bytes_uploaded
            marks: _Marks = []
            if target is None:
                self._finish(job, "cancelled", now, error="archive target was removed or disabled")
            elif now - as_utc(job.created_at) > timedelta(hours=target.max_age_hours):
                self._finish(job, "failed", now, error="job exceeded max_age_hours")
            else:
                try:
                    outcome, marks = await self._upload(session, job, target)
                except ArchiveError as exc:
                    self._fail(job, target, now, exc)
                except OSError as exc:
                    self._fail(job, target, now, ArchiveError(f"local file error: {exc.strerror}"))
                else:
                    if outcome == "not_ready":
                        job.status, job.updated_at = "pending", now
                        job.next_attempt_at = now + timedelta(seconds=NOT_READY_DELAY_S)
                        await session.commit()
                        return
                    self._finish(job, outcome, now)
                    if target.retention == "offload" and outcome == "done":
                        _mark_archived(marks, target.id, now)
            session.add(
                ArchiveAttempt(
                    job_id=job.id,
                    call_id=job.call_id,
                    target_id=job.target_id,
                    object_key=job.object_key,
                    bytes=job.bytes_uploaded - uploaded_before,
                    status="retry" if job.status == "pending" else job.status,
                    ok=job.status in {"done", "skipped"},
                    error=job.last_error if job.status not in {"done", "skipped"} else None,
                    created_at=now,
                )
            )
            # The job settles and offloaded recordings are marked in one commit, so a crash
            # can never leave a recording marked archived without a verified upload.
            await session.commit()
            if job.status == "done" and target is not None:
                self.bus.publish(
                    CallArchived(
                        call_id=job.call_id,
                        target_id=target.id,
                        target_name=target.name,
                        target_type=target.type,
                        object_key=job.object_key or "",
                        bytes_uploaded=job.bytes_uploaded,
                        retention=target.retention,
                        archived_at=now,
                    )
                )
            if job.status != "pending":
                await self._offload_sweep({job.call_id})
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

    async def _upload(
        self, session: Any, job: ArchiveJob, target: ArchiveTarget
    ) -> tuple[str, _Marks]:
        facts = await load_call_facts(session, job.call_id)
        if facts is None:
            # The persistence consumer may still be committing a call that just closed.
            if self.clock() - as_utc(job.created_at) < timedelta(seconds=PERSISTENCE_GRACE_S):
                return "not_ready", []
            raise ArchiveError("call no longer exists", retryable=False)
        if facts.status != "recorded":
            return "not_ready", []
        if not _matches(target, facts):
            return "skipped", []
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
        marks: _Marks = []
        for row in sorted(recordings, key=lambda item: item.id):
            suffix = Path(row.path).suffix.lower() or ".bin"
            key = f"{base}{suffix}"
            codec = codec_for(row.path)
            name = key.rsplit("/", 1)[-1]
            if row.archived_at is not None and not await asyncio.to_thread(Path(row.path).is_file):
                digest = await self._verify_offloaded(backend, target, row, key)
                sidecar_files.append(
                    RecordingFacts(name, codec, row.size_bytes, digest, row.duration_s)
                )
                continue
            body = await asyncio.to_thread(Path(row.path).read_bytes)
            digest = hashlib.sha256(body).hexdigest()
            uploaded += await self._put_verified(
                backend, target, key, body, digest, media_type(codec)
            )
            marks.append((row, key, digest))
            sidecar_files.append(RecordingFacts(name, codec, len(body), digest, row.duration_s))
        sidecar = encode_sidecar(build_sidecar(facts, sidecar_files, self.config))
        sidecar_digest = hashlib.sha256(sidecar).hexdigest()
        uploaded += await self._put_verified(
            backend, target, f"{base}.json", sidecar, sidecar_digest, "application/json"
        )
        job.sidecar_sha256 = sidecar_digest
        if target.index_jsonl:
            await self._append_index(backend, target, facts, base)
        job.bytes_uploaded += uploaded
        return "done", marks

    async def _verify_offloaded(
        self, backend: ArchiveBackend, target: ArchiveTarget, row: Recording, key: str
    ) -> str:
        """Check that an offloaded recording is still stored; it has no local copy to send."""
        if row.archived_target_id != target.id or row.archived_key != key:
            raise ArchiveError(
                f"recording was offloaded to {row.archived_target_id}; no local copy remains",
                retryable=False,
            )
        stored = await backend.stat(key)
        digest = row.archived_sha256
        if (
            stored is None
            or stored.size != row.size_bytes
            or digest is None
            or stored.sha256 != digest
        ):
            raise _VerifyError(f"offloaded {key} is missing or changed in the archive")
        return digest

    async def _offload_sweep(self, call_ids: set[UUID] | None = None) -> int:
        """Delete local files of verified, archived recordings once no job still needs them."""
        root = self.recordings_root
        if root is None:
            return 0
        deleted = 0
        async with self.session_factory() as session:
            statement = select(Recording).where(Recording.archived_at.is_not(None))
            if call_ids is not None:
                statement = statement.where(Recording.call_id.in_(list(call_ids)))
            rows = list((await session.scalars(statement)).all())
            busy = set(
                (
                    await session.scalars(
                        select(ArchiveJob.call_id).where(
                            ArchiveJob.status.in_(ACTIVE_STATUSES),
                            ArchiveJob.call_id.in_({row.call_id for row in rows}),
                        )
                    )
                ).all()
            )
        for row in rows:
            if row.call_id in busy:
                continue
            try:
                path = safe_recording_path(root, Path(row.path))
            except ValueError:
                LOGGER.warning("offload refused a path outside the recordings root", row=row.id)
                continue
            if await asyncio.to_thread(path.is_file):
                await asyncio.to_thread(path.unlink, missing_ok=True)
                deleted += 1
                LOGGER.info("offloaded recording deleted locally", recording_id=row.id)
        return deleted

    async def probe(self, target: ArchiveTarget) -> dict[str, object]:
        """Write, verify and delete a probe object on a fresh backend, within a time bound."""
        started = asyncio.get_running_loop().time()
        backend = self.backend_factory(target)
        error: str | None = None
        try:
            await asyncio.wait_for(backend.probe(), PROBE_TIMEOUT_S)
        except TimeoutError:
            error = f"probe timed out after {PROBE_TIMEOUT_S:.0f} s"
        except ArchiveError as exc:
            error = str(exc)
        except Exception as exc:  # Any backend fault is reported, never raised.
            error = f"probe failed: {type(exc).__name__}"
        finally:
            with suppress(Exception):
                await backend.aclose()
        elapsed_ms = round((asyncio.get_running_loop().time() - started) * 1000)
        return {
            "ok": error is None,
            "error": redact_target(target, error),
            "elapsed_ms": elapsed_ms,
        }

    async def fetch_recording(self, row: Recording) -> bytes | None:
        """Return an offloaded recording from its archive, or ``None`` if it cannot be served."""
        target = next(
            (item for item in self.config.archive_targets if item.id == row.archived_target_id),
            None,
        )
        if target is None or row.archived_key is None:
            return None
        try:
            body = await asyncio.wait_for(
                self._backend(target).get(row.archived_key), FETCH_TIMEOUT_S
            )
        except (TimeoutError, ArchiveError) as exc:
            LOGGER.warning(
                "archived recording fetch failed",
                target_id=target.id,
                error=redact_target(target, str(exc) or type(exc).__name__),
            )
            return None
        if body is None or hashlib.sha256(body).hexdigest() != row.archived_sha256:
            return None
        return body

    async def health(self) -> dict[str, dict[str, object]]:
        """Return queue depth, outcomes and backlog per configured target, read from the outbox."""
        now = self.clock()
        result: dict[str, dict[str, object]] = {}
        if self.session_factory is None:
            return result
        async with self.session_factory() as session:
            queued = dict(
                (
                    await session.execute(
                        select(ArchiveJob.target_id, func.count())
                        .where(ArchiveJob.status.in_(ACTIVE_STATUSES))
                        .group_by(ArchiveJob.target_id)
                    )
                ).all()
            )
            oldest = dict(
                (
                    await session.execute(
                        select(ArchiveJob.target_id, func.min(ArchiveJob.created_at))
                        .where(ArchiveJob.status.in_(ACTIVE_STATUSES))
                        .group_by(ArchiveJob.target_id)
                    )
                ).all()
            )
            pending_bytes = dict(
                (
                    await session.execute(
                        select(ArchiveJob.target_id, func.sum(Recording.size_bytes))
                        .join(Recording, Recording.call_id == ArchiveJob.call_id)
                        .where(ArchiveJob.status.in_(ACTIVE_STATUSES))
                        .group_by(ArchiveJob.target_id)
                    )
                ).all()
            )
            for target in self.config.archive_targets:
                recent = list(
                    (
                        await session.scalars(
                            select(ArchiveAttempt)
                            .where(ArchiveAttempt.target_id == target.id)
                            .order_by(ArchiveAttempt.created_at.desc(), ArchiveAttempt.id.desc())
                            .limit(100)
                        )
                    ).all()
                )
                failure = next((item for item in recent if not item.ok), None)
                failures = next(
                    (index for index, item in enumerate(recent) if item.ok), len(recent)
                )
                last_success = await session.scalar(
                    select(func.max(ArchiveAttempt.created_at)).where(
                        ArchiveAttempt.target_id == target.id, ArchiveAttempt.ok.is_(True)
                    )
                )
                first = oldest.get(target.id)
                result[target.id] = {
                    "id": target.id,
                    "name": target.name,
                    "type": target.type,
                    "enabled": target.enabled,
                    "retention": target.retention,
                    "queue_depth": int(queued.get(target.id, 0)),
                    "bytes_pending": int(pending_bytes.get(target.id) or 0),
                    "oldest_pending_age_s": (
                        max(0.0, (now - as_utc(first)).total_seconds())
                        if first is not None
                        else None
                    ),
                    "last_success_at": as_utc(last_success).isoformat() if last_success else None,
                    "last_error_at": as_utc(failure.created_at).isoformat() if failure else None,
                    "last_error": redact_target(target, failure.error) if failure else None,
                    "consecutive_failures": failures,
                }
        return result

    async def retry_job(self, job_id: int) -> tuple[int, str]:
        """Requeue a failed, cancelled or skipped job; returns an HTTP status and message."""
        now = self.clock()
        async with self.session_factory() as session:
            job = await session.get(ArchiveJob, job_id)
            if job is None:
                return 404, "archive job not found"
            if job.status not in RETRYABLE_STATUSES:
                return 409, f"archive job is {job.status}"
            if job.target_id not in self._targets():
                return 409, "archive target is removed or disabled"
            # The age limit counts from the requeue, so an expired job can run again.
            job.status, job.attempts, job.next_attempt_at = "pending", 0, now
            job.created_at = job.updated_at = now
            job.completed_at, job.last_error = None, None
            target_id = job.target_id
            await session.commit()
        self._wake.set()
        return 200, target_id

    async def backfill(
        self, target_id: str, since: datetime, until: datetime, *, apply: bool
    ) -> dict[str, object]:
        """Preview or queue existing recorded calls in a date range for one target."""
        target = self._targets().get(target_id)
        if target is None:
            raise LookupError("archive target is not configured or is disabled")
        now = self.clock()
        async with self.session_factory() as session:
            statement = (
                select(Call)
                .where(
                    Call.status == "recorded",
                    Call.started_at >= since,
                    Call.started_at <= until,
                )
                .order_by(Call.started_at, Call.id)
                .limit(MAX_BACKFILL_CALLS + 1)
            )
            if target.filters.sources:
                statement = statement.where(Call.source_id.in_(target.filters.sources))
            calls = list((await session.scalars(statement)).all())
            truncated = len(calls) > MAX_BACKFILL_CALLS
            calls = calls[:MAX_BACKFILL_CALLS]
            ids = [call.id for call in calls]
            tones: dict[UUID, list[CallToneSet]] = {}
            for row in (
                await session.scalars(select(CallToneSet).where(CallToneSet.call_id.in_(ids)))
            ).all():
                tones.setdefault(row.call_id, []).append(row)
            sizes: dict[UUID, list[Recording]] = {}
            for recording in (
                await session.scalars(select(Recording).where(Recording.call_id.in_(ids)))
            ).all():
                sizes.setdefault(recording.call_id, []).append(recording)
            existing = set(
                (
                    await session.scalars(
                        select(ArchiveJob.call_id).where(
                            ArchiveJob.target_id == target_id, ArchiveJob.call_id.in_(ids)
                        )
                    )
                ).all()
            )
            selected: list[Call] = []
            counts = {"existing": 0, "filtered": 0, "offloaded": 0}
            total = 0
            for call in calls:
                recordings = sizes.get(call.id, [])
                if not recordings:
                    continue
                if call.id in existing:
                    counts["existing"] += 1
                    continue
                if not _matches(target, _backfill_facts(call, tones.get(call.id, []))):
                    counts["filtered"] += 1
                    continue
                if any(
                    row.archived_at is not None and row.archived_target_id != target_id
                    for row in recordings
                ):
                    counts["offloaded"] += 1
                    continue
                selected.append(call)
                total += sum(row.size_bytes for row in recordings)
            if apply:
                session.add_all(
                    ArchiveJob(
                        call_id=call.id,
                        target_id=target_id,
                        status="pending",
                        attempts=0,
                        next_attempt_at=now,
                        created_at=now,
                        updated_at=now,
                        bytes_uploaded=0,
                    )
                    for call in selected
                )
                await session.commit()
        if apply:
            self._wake.set()
        return {
            "target_id": target_id,
            "calls": len(selected),
            "bytes": total,
            **counts,
            "truncated": truncated,
            "queued": len(selected) if apply else 0,
        }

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


def _mark_archived(marks: _Marks, target_id: str, now: datetime) -> None:
    """Record verified offload uploads; the first offload target to verify a recording wins."""
    for row, key, digest in marks:
        if row.archived_at is None:
            row.archived_target_id, row.archived_key = target_id, key
            row.archived_sha256, row.archived_at = digest, now


def _backfill_facts(call: Call, tones: list[CallToneSet]) -> CallFacts:
    """Return the facts target filters need; CAD and transcript do not affect matching."""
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
                matched_frequencies_hz=[],
                agency_id=row.agency_id,
                agency_name=row.agency_name,
                agency_kind=row.agency_kind,
            )
            for row in tones
        ],
        cad_incidents=[],
        transcript=None,
    )


def redact_target(target: ArchiveTarget, value: str | None) -> str | None:
    """Bound an error and strip every credential of ``target`` from it."""
    text = bounded_error(value)
    if text is None:
        return None
    for name, item in target.model_dump().items():
        if is_secret_key(name) and isinstance(item, str) and len(item) >= MIN_SECRET_LENGTH:
            text = text.replace(item, "[REDACTED]")
    return text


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
