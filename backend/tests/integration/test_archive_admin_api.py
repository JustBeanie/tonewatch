"""Archive target admin API, delivery log, health, backfill and offload through the lifespan."""

import asyncio
import json
from datetime import timedelta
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
from tonewatch.settings import Settings
from tonewatch.storage.models import ArchiveJob, AuditEvent, Call, Recording

SECRET = "archive-admin-secret-0001"  # noqa: S105 -- invented test credential.
PASSWORD = "archive-admin-password"  # noqa: S105 -- invented test credential.


def _target_body(**changes: Any) -> dict[str, Any]:
    return {
        "id": "offsite",
        "name": "Offsite",
        "type": "s3",
        "bucket": "calls",
        "endpoint_url": "https://s3.example.test",
        "path_style": True,
        "access_key_id": "ARCHIVEKEYID",
        "secret_access_key": SECRET,
        "allow_private_endpoint": True,
        **changes,
    }


def _headers(root: Path) -> dict[str, str]:
    token = (root / "api_token").read_text(encoding="ascii").strip()
    return {"Authorization": f"Bearer {token}"}


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _wait_for_jobs(app: Any, statuses: set[str]) -> list[ArchiveJob]:
    async with asyncio.timeout(20):
        while True:
            async with app.state.session_factory() as session:
                rows = list((await session.scalars(select(ArchiveJob))).all())
            if rows and {row.status for row in rows} <= statuses:
                return rows
            await asyncio.sleep(0.05)


async def _wait_for_offload(app: Any) -> Recording:
    async with asyncio.timeout(20):
        while True:
            async with app.state.session_factory() as session:
                row = await session.scalar(select(Recording))
            gone = row is not None and not await asyncio.to_thread(Path(row.path).exists)
            if row is not None and row.archived_at is not None and gone:
                return row
            await asyncio.sleep(0.05)


async def _audits(app: Any, event_type: str) -> list[AuditEvent]:
    async with app.state.session_factory() as session:
        return list(
            (
                await session.scalars(select(AuditEvent).where(AuditEvent.event_type == event_type))
            ).all()
        )


# A: CRUD with masked secrets, a GET then PUT round trip, CSRF and audit.
@pytest.mark.asyncio
async def test_a_archive_target_crud_masked_round_trip_csrf_and_audit(
    tmp_path: Path,
) -> None:
    _seed_config(tmp_path, AppConfig(tone_sets=[_tone_set()]))
    app = create_app(
        Settings(
            data_dir=tmp_path,
            recordings_root=tmp_path / "recordings",
            ui_password=PASSWORD,
            zeroconf_enabled=False,
        )
    )
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        assert (await client.get("/api/archive-targets")).status_code == 401
        login = await client.post("/api/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        blocked = await client.post("/api/archive-targets", json=_target_body())
        assert blocked.status_code == 403, "cookie writes need the CSRF token"
        csrf = {"X-CSRF-Token": login.json()["csrf_token"]}
        created = await client.post("/api/archive-targets", headers=csrf, json=_target_body())
        assert created.status_code == 201, created.text
        assert created.json()["secret_access_key"] == "[REDACTED]"  # noqa: S105 -- mask marker.
        placeholder = await client.post(
            "/api/archive-targets",
            headers=headers,
            json=_target_body(id="other", secret_access_key="[REDACTED]"),  # noqa: S106 -- mask marker.
        )
        assert placeholder.status_code == 422
        listed = await client.get("/api/archive-targets", headers=headers)
        assert listed.status_code == 200 and SECRET not in listed.text
        got = (await client.get("/api/archive-targets/offsite", headers=headers)).json()
        assert got["secret_access_key"] == "[REDACTED]"  # noqa: S105 -- mask marker.
        got.update(name="Offsite Archive", enabled=False, retention="offload")
        put = await client.put("/api/archive-targets/offsite", headers=headers, json=got)
        assert put.status_code == 200, put.text
        saved = ConfigStore(tmp_path).load().archive_targets[0]
        assert isinstance(saved, S3ArchiveTarget)
        assert (saved.secret_access_key, saved.name, saved.enabled, saved.retention) == (
            SECRET,
            "Offsite Archive",
            False,
            "offload",
        )
        mismatch = await client.put(
            "/api/archive-targets/offsite", headers=headers, json={**got, "id": "nope"}
        )
        assert mismatch.status_code == 422
        bad = await client.put(
            "/api/archive-targets/offsite",
            headers=headers,
            json={**got, "endpoint_url": "http://s3.example.test"},
        )
        assert bad.status_code == 422 and SECRET not in bad.text
        assert (await client.get("/api/archive-targets/missing", headers=headers)).status_code == (
            404
        )
        deleted = await client.delete("/api/archive-targets/offsite", headers=csrf)
        assert deleted.status_code == 200
        assert ConfigStore(tmp_path).load().archive_targets == []
        changes = await _audits(app, "config_change")
        assert len(changes) >= 3
        assert all(SECRET not in json.dumps([row.before, row.after]) for row in changes)


# B, C, D, G: test connection, health and metrics, delivery log retry and backfill.
@pytest.mark.asyncio
async def test_bcdg_admin_routes_through_lifespan(  # noqa: PLR0915 -- one lifespan covers the admin flow.
    tmp_path: Path, fake_s3: FakeS3
) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    target = S3ArchiveTarget.model_validate(_target_body(max_attempts=1))
    _seed_config(
        tmp_path,
        AppConfig(
            tone_sets=[_tone_set(post_s=1.5)],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            archive_targets=[target],
        ),
    )
    fake_s3.fail_statuses = [403]
    settings = _settings(tmp_path)
    settings.metrics.enabled = True
    app = create_app(settings)
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"failed"})
        job = rows[0]
        # B: test connection.
        probe = await client.post("/api/archive-targets/offsite/test", headers=headers)
        assert probe.status_code == 200 and probe.json()["ok"] is True
        fake_s3.fail_statuses = [403]
        failed = await client.post("/api/archive-targets/offsite/test", headers=headers)
        assert failed.json()["ok"] is False and "HTTP 403" in failed.json()["error"]
        assert SECRET not in failed.text
        assert (
            await client.post("/api/archive-targets/nope/test", headers=headers)
        ).status_code == (404)
        assert len(await _audits(app, "archive_target_test")) == 2
        # C: health and metrics.
        health = (await client.get("/api/admin/health", headers=headers)).json()
        archive = health["archive"][0]
        assert archive["id"] == "offsite" and archive["consecutive_failures"] == 1
        assert archive["queue_depth"] == 0 and "HTTP 403" in archive["last_error"]
        metrics = await client.get("/metrics", headers=headers)
        assert 'tonewatch_archive_consecutive_failures{target_id="offsite"} 1' in metrics.text
        # D: the delivery log lists the attempt, and a terminal job can be retried.
        log = (await client.get("/api/admin/archive-attempts", headers=headers)).json()
        assert [item["status"] for item in log["items"]] == ["failed"]
        assert log["items"][0]["job_id"] == job.id and log["next_cursor"] is None
        filtered = await client.get(
            f"/api/admin/archive-attempts?ok=false&target_id=offsite&call_id={job.call_id}",
            headers=headers,
        )
        assert len(filtered.json()["items"]) == 1
        assert (
            await client.get("/api/admin/archive-attempts?cursor=bad", headers=headers)
        ).status_code == 422
        retried = await client.post(f"/api/admin/archive-jobs/{job.id}/retry", headers=headers)
        assert retried.status_code == 200, retried.text
        rows = await _wait_for_jobs(app, {"done"})
        again = await client.post(f"/api/admin/archive-jobs/{job.id}/retry", headers=headers)
        assert again.status_code == 409
        log = (await client.get("/api/admin/archive-attempts?limit=1", headers=headers)).json()
        assert log["items"][0]["status"] == "done" and log["next_cursor"] is not None
        older = await client.get(
            f"/api/admin/archive-attempts?limit=1&cursor={log['next_cursor']}", headers=headers
        )
        assert [item["status"] for item in older.json()["items"]] == ["failed"]
        assert len(await _audits(app, "archive_job_retried")) == 1
        # G: backfill preview then apply; the archived call already has a job.
        async with app.state.session_factory() as session:
            call = await session.get(Call, job.call_id)
            assert call is not None
            started = call.started_at
        window = {
            "since": (started - timedelta(days=1)).isoformat(),
            "until": (started + timedelta(days=1)).isoformat(),
        }
        preview = await client.post(
            "/api/archive-targets/offsite/backfill/preview", headers=headers, json=window
        )
        assert preview.status_code == 200
        assert preview.json()["calls"] == 0 and preview.json()["existing"] == 1
        applied = await client.post(
            "/api/archive-targets/offsite/backfill", headers=headers, json=window
        )
        assert applied.json()["queued"] == 0
        reversed_window = {"since": window["until"], "until": window["since"]}
        assert (
            await client.post(
                "/api/archive-targets/offsite/backfill/preview",
                headers=headers,
                json=reversed_window,
            )
        ).status_code == 422
        assert {row.event_type for row in await _audits(app, "archive_backfill")} == {
            "archive_backfill"
        }
        # H: the per-call API shows the per-target archive status.
        detail = (await client.get(f"/api/calls/{job.call_id}", headers=headers)).json()
        assert detail["archive"][0]["target_id"] == "offsite"
        assert detail["archive"][0]["target_name"] == "Offsite"
        assert detail["archive"][0]["status"] == "done"
        # Disabling the target leaves backfill unavailable for it.
        body = (await client.get("/api/archive-targets/offsite", headers=headers)).json()
        body["enabled"] = False
        put = await client.put("/api/archive-targets/offsite", headers=headers, json=body)
        assert put.status_code == 200, put.text
        blocked = await client.post(
            "/api/archive-targets/offsite/backfill/preview", headers=headers, json=window
        )
        assert blocked.status_code == 409


# J: an offload target uploads, deletes the local file, and playback uses the archive.
@pytest.mark.asyncio
async def test_j_offload_through_lifespan_and_proxied_playback(
    tmp_path: Path, fake_s3: FakeS3
) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    _seed_config(
        tmp_path,
        AppConfig(
            tone_sets=[_tone_set(post_s=1.5)],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            archive_targets=[S3ArchiveTarget.model_validate(_target_body(retention="offload"))],
        ),
    )
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"done"})
        row = await _wait_for_offload(app)
        key = rows[0].object_key
        assert row.archived_key == f"{key}.mp3" and row.archived_target_id == "offsite"
        archived = fake_s3.body(f"{key}.mp3")
        detail = (await client.get(f"/api/calls/{rows[0].call_id}", headers=headers)).json()
        assert detail["recordings"][0]["archived_target_id"] == "offsite"
        assert detail["recordings"][0]["archived_at"] is not None
        played = await client.get(f"/api/recordings/{row.id}", headers=headers)
        assert played.status_code == 200 and played.content == archived
        assert played.headers["content-type"] == "audio/mpeg"
        ranged = await client.get(
            f"/api/recordings/{row.id}", headers={**headers, "Range": "bytes=0-9"}
        )
        assert ranged.status_code == 206 and ranged.content == archived[:10]
        assert (await client.get(f"/api/recordings/{row.id}")).status_code == 401
        # When the archive cannot serve it, the API says where the recording went.
        fake_s3.objects.clear()
        missing = await client.get(f"/api/recordings/{row.id}", headers=headers)
        assert missing.status_code == 409 and "archived to Offsite" in missing.text
