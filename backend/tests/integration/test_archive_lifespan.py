"""Archive outbox through the real application lifespan and configuration API."""

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from test_app_wiring import _page, _seed_config, _settings, _tone_set, _write_wav

from conftest import FakeS3
from tonewatch.api.app import create_app
from tonewatch.config.models import AppConfig, FileSource, S3ArchiveTarget
from tonewatch.config.store import ConfigStore
from tonewatch.dsp.generator import concat, silence, voice_like
from tonewatch.storage.models import ArchiveJob

SECRET = "archive-secret-value-0001"  # noqa: S105 -- invented test credential.


def _target(**changes: Any) -> S3ArchiveTarget:
    return S3ArchiveTarget.model_validate(
        {
            "id": "offsite",
            "name": "Offsite",
            "bucket": "calls",
            "endpoint_url": "https://s3.example.test",
            "path_style": True,
            "access_key_id": "ARCHIVEKEYID",
            "secret_access_key": SECRET,
            "allow_private_endpoint": True,
            **changes,
        }
    )


async def _wait_for_jobs(app: Any, statuses: set[str]) -> list[ArchiveJob]:
    async with asyncio.timeout(20):
        while True:
            async with app.state.session_factory() as session:
                rows = list((await session.scalars(select(ArchiveJob))).all())
            if rows and {row.status for row in rows} <= statuses:
                return rows
            await asyncio.sleep(0.05)


def _headers(root: Path) -> dict[str, str]:
    token = (root / "api_token").read_text(encoding="ascii").strip()
    return {"Authorization": f"Bearer {token}"}


# J: a finished call produces uploaded objects through the real lifespan.
@pytest.mark.asyncio
async def test_finished_call_is_archived_through_lifespan(tmp_path: Path, fake_s3: FakeS3) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    _seed_config(
        tmp_path,
        AppConfig(
            tone_sets=[_tone_set(post_s=1.5)],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            archive_targets=[_target()],
        ),
    )
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"done"})
    assert len(rows) == 1
    key = rows[0].object_key
    assert key is not None and key.startswith("unassigned/") and "_page_" in key
    assert fake_s3.keys() == {f"{key}.mp3", f"{key}.json"}
    sidecar = json.loads(fake_s3.body(f"{key}.json"))
    assert sidecar["schema"] == "tonewatch.call/1"
    assert sidecar["call_id"] == str(rows[0].call_id)
    assert sidecar["recordings"][0]["size_bytes"] == len(fake_s3.body(f"{key}.mp3"))


# H: secrets are masked in GET /api/config, export, support bundle and logs.
@pytest.mark.asyncio
async def test_archive_secret_is_masked_everywhere(tmp_path: Path, fake_s3: FakeS3) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    _seed_config(
        tmp_path,
        AppConfig(
            tone_sets=[_tone_set(post_s=1.5)],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            archive_targets=[_target(max_attempts=1)],
        ),
    )
    fake_s3.fail_statuses = [403]
    app = create_app(_settings(tmp_path))
    headers = _headers(tmp_path) if (tmp_path / "api_token").exists() else None
    async with app.router.lifespan_context(app):
        headers = headers or _headers(tmp_path)
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"failed"})
        assert "HTTP 403" in (rows[0].last_error or "")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            got = await client.get("/api/config", headers=headers)
            assert got.status_code == 200
            target = got.json()["archive_targets"][0]
            assert target["secret_access_key"] == "[REDACTED]"  # noqa: S105 -- mask marker.
            assert SECRET not in got.text
            put = await client.put("/api/config", headers=headers, json=got.json())
            assert put.status_code == 200, put.text
            stored = ConfigStore(tmp_path).load()
            saved = stored.archive_targets[0]
            assert isinstance(saved, S3ArchiveTarget) and saved.secret_access_key == SECRET
            exported = await client.get("/api/admin/config/export?format=json", headers=headers)
            assert exported.status_code == 200 and SECRET not in exported.text
            bundle = await client.post("/api/admin/support-bundle", headers=headers)
            assert bundle.status_code == 200
            with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
                payload = b"".join(archive.read(name) for name in archive.namelist())
            assert SECRET.encode() not in payload
            assert b"archive_targets" in payload
            logs = await client.get("/api/admin/logs?limit=500", headers=headers)
            assert logs.status_code == 200
            assert "archive job settled" in logs.text
            assert SECRET not in logs.text


@pytest.mark.asyncio
async def test_config_round_trip_without_archive_targets_is_unchanged(tmp_path: Path) -> None:
    config = AppConfig(tone_sets=[_tone_set()])
    _seed_config(tmp_path, config)
    app = create_app(_settings(tmp_path))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        headers = _headers(tmp_path)
        got = await client.get("/api/config", headers=headers)
        assert got.json()["archive_targets"] == []
        put = await client.put("/api/config", headers=headers, json=got.json())
        assert put.status_code == 200
        again = await client.get("/api/config", headers=headers)
    assert again.json() == got.json()
    assert ConfigStore(tmp_path).load() == config


@pytest.mark.asyncio
async def test_archive_target_added_at_runtime_is_used(tmp_path: Path, fake_s3: FakeS3) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    _seed_config(tmp_path, AppConfig(tone_sets=[_tone_set()]))
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            headers = _headers(tmp_path)
            body = (await client.get("/api/config", headers=headers)).json()
            body["archive_targets"] = [_target().model_dump(mode="json")]
            body["sources"] = [
                FileSource(
                    id="radio", name="Radio", path=str(source_path), realtime=False
                ).model_dump(mode="json")
            ]
            put = await client.put("/api/config", headers=headers, json=body)
            assert put.status_code == 200, put.text
        assert app.state.supervisor.archive.config.archive_targets[0].id == "offsite"
        rows = await _wait_for_jobs(app, {"done"})
    assert len(rows) == 1 and len(fake_s3.keys()) == 2
