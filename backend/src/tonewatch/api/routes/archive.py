"""Archive target test connection, backfill and the archive half of the delivery log."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select

from tonewatch.api.audit import record_audit
from tonewatch.api.deps import authenticated, write_auth
from tonewatch.archive.service import ArchiveService, redact_target
from tonewatch.storage.models import ArchiveAttempt

router = APIRouter(prefix="/api", tags=["archive"])


class BackfillRequest(BaseModel):
    """A date range of existing calls to queue for one archive target."""

    model_config = ConfigDict(extra="forbid")
    since: datetime
    until: datetime

    @model_validator(mode="after")
    def ordered(self) -> BackfillRequest:
        if self.until < self.since:
            raise ValueError("until must not be before since")
        return self


class ArchiveAttemptResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    job_id: int
    call_id: UUID
    target_id: str
    object_key: str | None
    bytes: int
    status: str
    ok: bool
    error: str | None
    created_at: datetime


class ArchiveAttemptsResponse(BaseModel):
    items: list[ArchiveAttemptResponse]
    next_cursor: str | None


def _service(request: Request) -> ArchiveService:
    supervisor = getattr(request.app.state, "supervisor", None)
    service = getattr(supervisor, "archive", None)
    if not isinstance(service, ArchiveService):
        raise HTTPException(503, "the archive service is not running")
    return service


def _target(request: Request, target_id: str) -> Any:
    target = next(
        (item for item in request.app.state.config.archive_targets if item.id == target_id), None
    )
    if target is None:
        raise HTTPException(404, "archive target not found")
    return target


async def _audit(request: Request, event_type: str, resource: str, details: dict[str, Any]) -> None:
    await record_audit(
        request.app.state.session_factory,
        actor=getattr(request.state, "auth", "unknown"),
        event_type=event_type,
        resource=resource,
        details=details,
    )


@router.post("/archive-targets/{target_id}/test", dependencies=[Depends(write_auth)])
async def test_archive_target(request: Request, target_id: str) -> dict[str, object]:
    """Write, verify and delete a probe object; errors come back bounded and redacted."""
    target = _target(request, target_id)
    result = await _service(request).probe(target)
    await _audit(request, "archive_target_test", target_id, {"ok": result["ok"]})
    return result


async def _backfill(
    request: Request, target_id: str, body: BackfillRequest, *, apply: bool
) -> dict[str, object]:
    _target(request, target_id)
    try:
        result = await _service(request).backfill(target_id, body.since, body.until, apply=apply)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    await _audit(
        request,
        "archive_backfill" if apply else "archive_backfill_preview",
        target_id,
        {
            "since": body.since.isoformat(),
            "until": body.until.isoformat(),
            "calls": result["calls"],
            "bytes": result["bytes"],
        },
    )
    return result


@router.post("/archive-targets/{target_id}/backfill/preview", dependencies=[Depends(write_auth)])
async def backfill_preview(
    request: Request, target_id: str, body: BackfillRequest
) -> dict[str, object]:
    """Count the calls and bytes a backfill would queue, without queueing anything."""
    return await _backfill(request, target_id, body, apply=False)


@router.post("/archive-targets/{target_id}/backfill", dependencies=[Depends(write_auth)])
async def backfill_apply(
    request: Request, target_id: str, body: BackfillRequest
) -> dict[str, object]:
    """Queue the previewed calls; calls that already have a job for the target are left alone."""
    return await _backfill(request, target_id, body, apply=True)


def _cursor(value: str | None) -> tuple[datetime, int] | None:
    if not value:
        return None
    try:
        stamp, raw_id = value.rsplit("|", 1)
        return datetime.fromisoformat(stamp), int(raw_id)
    except ValueError as exc:
        raise HTTPException(422, "invalid cursor") from exc


@router.get(
    "/admin/archive-attempts",
    response_model=ArchiveAttemptsResponse,
    dependencies=[Depends(authenticated)],
)
async def archive_attempts(
    request: Request,
    call_id: UUID | None = None,
    target_id: str | None = None,
    ok: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """List archive attempts newest first, with the same cursor scheme as alert attempts."""
    statement = select(ArchiveAttempt).order_by(
        ArchiveAttempt.created_at.desc(), ArchiveAttempt.id.desc()
    )
    if call_id is not None:
        statement = statement.where(ArchiveAttempt.call_id == call_id)
    if target_id:
        statement = statement.where(ArchiveAttempt.target_id == target_id)
    if ok is not None:
        statement = statement.where(ArchiveAttempt.ok.is_(ok))
    position = _cursor(cursor)
    if position is not None:
        stamp, row_id = position
        statement = statement.where(
            (ArchiveAttempt.created_at < stamp)
            | ((ArchiveAttempt.created_at == stamp) & (ArchiveAttempt.id < row_id))
        )
    async with request.app.state.session_factory() as session:
        rows = list((await session.scalars(statement.limit(limit + 1))).all())
    page = rows[:limit]
    targets = {item.id: item for item in request.app.state.config.archive_targets}
    next_value = (
        f"{page[-1].created_at.isoformat()}|{page[-1].id}" if len(rows) > limit and page else None
    )
    return {
        "items": [
            {
                "id": row.id,
                "job_id": row.job_id,
                "call_id": row.call_id,
                "target_id": row.target_id,
                "object_key": row.object_key,
                "bytes": row.bytes,
                "status": row.status,
                "ok": row.ok,
                "error": redact_target(targets[row.target_id], row.error)
                if row.target_id in targets
                else row.error,
                "created_at": row.created_at,
            }
            for row in page
        ],
        "next_cursor": next_value,
    }


@router.post("/admin/archive-jobs/{job_id}/retry", dependencies=[Depends(write_auth)])
async def retry_archive_job(request: Request, job_id: int) -> dict[str, object]:
    """Requeue a failed, cancelled or skipped archive job from the start."""
    status, detail = await _service(request).retry_job(job_id)
    if status != 200:
        raise HTTPException(status, detail)
    await _audit(request, "archive_job_retried", str(job_id), {"target_id": detail})
    return {"ok": True, "job_id": job_id, "target_id": detail}
