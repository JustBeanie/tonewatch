"""K: S3 contract tests against a real MinIO server (CI service container only)."""

import hashlib
import ipaddress
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from tonewatch.alerts.urlsafety import ResolvedURL
from tonewatch.archive import s3
from tonewatch.archive.backend import ArchiveError
from tonewatch.archive.s3 import S3Backend
from tonewatch.archive.service import ArchiveService
from tonewatch.config.models import AppConfig, S3ArchiveTarget
from tonewatch.events import EventBus
from tonewatch.storage.db import create_database, upgrade_database
from tonewatch.storage.models import ArchiveJob, Call, CallToneSet, Recording

ENDPOINT = os.environ.get("TONEWATCH_TEST_S3_ENDPOINT", "")
pytestmark = pytest.mark.skipif(
    not ENDPOINT, reason="TONEWATCH_TEST_S3_ENDPOINT is not set; MinIO runs in CI only"
)


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> S3ArchiveTarget:
    """Return a validated target pointed at the CI MinIO on loopback.

    Configuration validation always refuses loopback, so the target is validated with a
    private placeholder and then pointed at the CI endpoint, and only that one loopback
    host:port is let through the connect-time SSRF check.
    """
    endpoint = httpx.URL(ENDPOINT)
    original = s3.resolve_and_validate

    async def resolve(value: Any, **kwargs: Any) -> ResolvedURL:
        url = httpx.URL(value)
        if url.host == endpoint.host and url.port == endpoint.port:
            return ResolvedURL(url, ipaddress.ip_address(endpoint.host))
        return await original(value, **kwargs)

    monkeypatch.setattr(s3, "resolve_and_validate", resolve)
    validated = S3ArchiveTarget.model_validate(
        {
            "id": "minio",
            "name": "MinIO",
            "bucket": os.environ.get("TONEWATCH_TEST_S3_BUCKET", "tonewatch"),
            "endpoint_url": "http://10.0.0.9:9000",
            "path_style": True,
            "access_key_id": os.environ.get("TONEWATCH_TEST_S3_ACCESS_KEY", "x"),
            "secret_access_key": os.environ.get("TONEWATCH_TEST_S3_SECRET_KEY", "x"),
            "allow_private_endpoint": True,
            "allow_insecure_http": True,
            "path_template": f"contract-{secrets.token_hex(4)}/{{call_id}}",
        }
    )
    return validated.model_copy(update={"endpoint_url": ENDPOINT})


@pytest.mark.asyncio
async def test_minio_put_head_get_overwrite_delete(target: S3ArchiveTarget) -> None:
    backend = S3Backend(target)
    key = f"contract/{secrets.token_hex(6)}/a b+ü.json"
    body = b'{"ok": true}\n'
    digest = hashlib.sha256(body).hexdigest()
    result = await backend.put(key, body, content_type="application/json", sha256=digest)
    assert result.etag == hashlib.md5(body, usedforsecurity=False).hexdigest()
    stat = await backend.stat(key)
    assert stat is not None and stat.size == len(body) and stat.sha256 == digest
    assert await backend.get(key) == body
    newer = b'{"ok": false}\n'
    await backend.put(
        key, newer, content_type="application/json", sha256=hashlib.sha256(newer).hexdigest()
    )
    assert await backend.get(key) == newer
    await backend.delete(key)
    assert await backend.stat(key) is None
    await backend.delete(key)
    await backend.probe()


@pytest.mark.asyncio
async def test_minio_rejects_a_bad_secret(target: S3ArchiveTarget) -> None:
    wrong = target.model_copy(update={"secret_access_key": "not-the-secret"})
    with pytest.raises(ArchiveError, match="HTTP 403") as error:
        await S3Backend(wrong).probe()
    assert not error.value.retryable and "not-the-secret" not in str(error.value)


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> Any:
    engine, factory = create_database(f"sqlite+aiosqlite:///{tmp_path / 'minio.db'}")
    await upgrade_database(engine)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_minio_outbox_upload_is_idempotent(
    target: S3ArchiveTarget, sessions: Any, tmp_path: Path
) -> None:
    call_id = uuid4()
    started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    audio = tmp_path / f"{call_id}.mp3"
    audio.write_bytes(b"ID3" + bytes(range(256)) * 32)
    async with sessions() as session:
        session.add(Call(id=call_id, started_at=started, source_id="radio", status="recorded"))
        session.add(
            CallToneSet(
                call_id=call_id, toneset_id="page", detected_at=started, matched_segment_freqs=[]
            )
        )
        session.add(
            Recording(
                call_id=call_id,
                format="mp3",
                path=str(audio),
                duration_s=8.0,
                size_bytes=audio.stat().st_size,
            )
        )
        await session.commit()
    # Validate with the private placeholder endpoint, then point it at the CI MinIO (see target).
    placeholder = target.model_copy(update={"endpoint_url": "http://10.0.0.9:9000"})
    config = AppConfig(archive_targets=[placeholder]).model_copy(
        update={"archive_targets": [target]}
    )
    service = ArchiveService(config, EventBus(), sessions)
    assert await service.enqueue(call_id, source_id="radio", drill=False) == 1
    await service.run_once()
    async with sessions() as session:
        job = await session.scalar(select(ArchiveJob))
    assert job is not None and job.status == "done", job.last_error if job else None
    first_bytes = job.bytes_uploaded
    await service.requeue_sidecar(call_id)
    await service.run_once()
    async with sessions() as session:
        job = await session.scalar(select(ArchiveJob))
    assert job is not None and job.status == "done" and job.bytes_uploaded == first_bytes
    backend = S3Backend(target)
    sidecar = await backend.get(f"{job.object_key}.json")
    assert sidecar is not None
    assert (
        json.loads(sidecar)["recordings"][0]["sha256"]
        == hashlib.sha256(audio.read_bytes()).hexdigest()
    )
    for suffix in (".mp3", ".json"):
        await backend.delete(f"{job.object_key}{suffix}")
