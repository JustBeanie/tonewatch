"""Quiet hours and the routing matrix through the real application lifespan."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import AnyUrl
from sqlalchemy import select
from test_app_wiring import _page, _seed_config, _settings, _tone_set, _write_wav

from tonewatch.alerts.routing import plan
from tonewatch.api.app import create_app
from tonewatch.config.models import (
    AppConfig,
    FileSource,
    S3ArchiveTarget,
    ToneSet,
    WebhookTarget,
)
from tonewatch.config.store import ConfigStore
from tonewatch.dsp.generator import concat, silence, voice_like
from tonewatch.settings import Settings
from tonewatch.storage.models import AlertAttempt, ArchiveJob, Call, CallToneSet, Recording

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import FakeS3

PASSWORD = "routing-password"  # noqa: S105 -- invented test credential.


def _hook(identifier: str = "hook") -> WebhookTarget:
    return WebhookTarget(
        id=identifier, name=identifier.title(), url=AnyUrl("https://hooks.example.test/page")
    )


def _archive() -> S3ArchiveTarget:
    return S3ArchiveTarget.model_validate(
        {
            "id": "offsite",
            "name": "Offsite",
            "bucket": "calls",
            "endpoint_url": "https://s3.example.test",
            "path_style": True,
            "access_key_id": "ARCHIVEKEYID",
            "secret_access_key": "archive-secret-value-0002",
            "allow_private_endpoint": True,
        }
    )


def quiet_tone_set(
    toneset: ToneSet,
    *,
    action: str,
    start: str = "00:00",
    end: str = "00:00",
    route_targets: list[str] | None = None,
) -> ToneSet:
    """Add one Chicago quiet window; equal start and end cover the whole day."""
    window = {"start": start, "end": end, "action": action, "route_targets": route_targets or []}
    return ToneSet.model_validate(
        {**toneset.model_dump(), "quiet_hours": [window], "timezone": "America/Chicago"}
    )


def _bearer(root: Path) -> dict[str, str]:
    token = (root / "api_token").read_text(encoding="ascii").strip()
    return {"Authorization": f"Bearer {token}"}


# C: recording, detection and archive still happen during a suppress window.
@pytest.mark.asyncio
async def test_suppress_window_keeps_detection_recording_and_archive(
    tmp_path: Path, fake_s3: FakeS3
) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    routed = _tone_set(post_s=1.5, alert_targets=["hook"])
    config = AppConfig(
        tone_sets=[quiet_tone_set(routed, action="suppress")],
        sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
        alert_targets=[_hook()],
        archive_targets=[_archive()],
    )
    _seed_config(tmp_path, config)
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        await app.state.supervisor.wait()
        async with asyncio.timeout(20):
            while True:
                async with app.state.session_factory() as session:
                    jobs = list((await session.scalars(select(ArchiveJob))).all())
                if jobs and {job.status for job in jobs} == {"done"}:
                    break
                await asyncio.sleep(0.05)
        await app.state.supervisor.alerts.stop()
        async with app.state.session_factory() as session:
            calls = list((await session.scalars(select(Call))).all())
            tone_rows = list((await session.scalars(select(CallToneSet))).all())
            recordings = list((await session.scalars(select(Recording))).all())
            attempts = list((await session.scalars(select(AlertAttempt))).all())
    assert len(calls) == 1 and [row.toneset_id for row in tone_rows] == ["page"]
    assert len(recordings) == 1 and len(jobs) == 1
    assert len(fake_s3.keys()) == 2
    assert attempts == []
    # Without the window the same call would have paged the webhook.
    loud = AppConfig(tone_sets=[routed], alert_targets=[_hook()])
    assert set(plan(loud, ["page"], "pre_alert", calls[0].started_at)) == {"hook"}


async def _client(root: Path, config: AppConfig, **settings: Any) -> tuple[Any, Any]:
    ConfigStore(root).save(config)
    app = create_app(Settings(data_dir=root, zeroconf_enabled=False, **settings))
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, (client, lifespan)


# G: replay shows would-fire targets for a draft and sends nothing.
@pytest.mark.asyncio
async def test_replay_shows_would_fire_targets_for_a_draft_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[object] = []

    async def forbidden(*args: object, **_kwargs: object) -> None:
        sent.append(args)

    monkeypatch.setattr("tonewatch.alerts.dispatcher.send_webhook", forbidden)
    page = _tone_set(alert_targets=["hook"])
    config = AppConfig(tone_sets=[page], alert_targets=[_hook(), _hook("night")])
    app, (client, lifespan) = await _client(tmp_path, config)
    headers = _bearer(tmp_path)
    try:
        wav = tmp_path / "page.wav"
        _write_wav(wav, concat(silence(0.2), _page(), silence(0.2)))
        upload = await client.post(
            "/api/admin/replay/uploads",
            files={"file": ("page.wav", wav.read_bytes(), "audio/wav")},
            headers=headers,
        )
        assert upload.status_code == 200, upload.text
        draft_tone_set = quiet_tone_set(
            page, action="route", start="20:00", end="06:00", route_targets=["night"]
        )
        draft = {
            "tone_sets": [draft_tone_set.model_dump(mode="json")],
            "routing": {
                "matrix": [
                    {"tone_set": "page", "target": "hook", "phases": ["pre_alert"]},
                ]
            },
        }

        async def replay(at: datetime, body: dict[str, Any]) -> dict[str, Any]:
            response = await client.post(
                "/api/admin/replay",
                json={
                    "draft": body,
                    "uploads": [upload.json()["id"]],
                    "routing_at": at.isoformat(),
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            return response.json()

        quiet = await replay(datetime(2026, 12, 19, 3, 0, tzinfo=UTC), draft)
        item = quiet["items"][0]
        assert [row["toneset_id"] for row in item["draft"]] == ["page"]
        assert item["would_fire"]["pre_alert"] == [
            {"target": "night", "mode": "normal", "tone_set": "page", "reason": "quiet_route"}
        ]
        assert item["would_fire"]["recording_ready"] == []
        assert datetime.fromisoformat(quiet["routing_at"]) == datetime(2026, 12, 19, 3, tzinfo=UTC)
        loud = await replay(datetime(2026, 12, 19, 18, 0, tzinfo=UTC), draft)
        assert loud["items"][0]["would_fire"]["pre_alert"] == [
            {"target": "hook", "mode": "normal", "tone_set": "page", "reason": "matrix"}
        ]
        legacy = await replay(datetime(2026, 12, 19, 18, 0, tzinfo=UTC), {})
        assert [row["target"] for row in legacy["items"][0]["would_fire"]["closed"]] == ["hook"]
        routing = await client.get("/api/routing", headers=headers)
        assert routing.json()["matrix"] is None
        await app.state.supervisor.alerts.stop()
        async with app.state.session_factory() as session:
            assert list((await session.scalars(select(AlertAttempt))).all()) == []
            assert list((await session.scalars(select(Call))).all()) == []
        assert sent == []
    finally:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)


# H: the new writes need CSRF for cookie sessions and are audited.
@pytest.mark.asyncio
async def test_routing_writes_require_csrf_and_are_audited(tmp_path: Path) -> None:
    page = _tone_set(alert_targets=["hook"])
    config = AppConfig(
        tone_sets=[page, page.model_copy(update={"id": "spare", "alert_targets": []})],
        alert_targets=[_hook()],
    )
    app, (client, lifespan) = await _client(tmp_path, config, ui_password=PASSWORD)
    try:
        matrix = {"matrix": [{"tone_set": "page", "target": "hook", "phases": ["final"]}]}
        quiet = {
            "timezone": "America/Chicago",
            "quiet_hours": [{"start": "22:00", "end": "06:00", "action": "downgrade"}],
        }
        assert (await client.get("/api/routing")).status_code == 401
        assert (await client.put("/api/routing", json=matrix)).status_code == 401
        login = await client.post("/api/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        csrf = {"X-CSRF-Token": login.json()["csrf_token"]}
        view = (await client.get("/api/routing")).json()
        assert view["matrix"] is None
        assert (
            view["effective_matrix"]
            == view["legacy_matrix"]
            == [
                {
                    "tone_set": "page",
                    "agency": None,
                    "target": "hook",
                    "phases": ["pre_alert", "final"],
                }
            ]
        )
        assert view["targets"][0]["phases"] == ["pre_alert", "final"]
        assert (await client.put("/api/routing", json=matrix)).status_code == 403
        assert (await client.put("/api/tonesets/page/quiet-hours", json=quiet)).status_code == 403
        saved = await client.put("/api/routing", json=matrix, headers=csrf)
        assert saved.status_code == 200, saved.text
        assert saved.json()["matrix"][0]["phases"] == ["final"]
        assert saved.headers["ETag"] == app.state.config_etag
        quiet_saved = await client.put("/api/tonesets/page/quiet-hours", json=quiet, headers=csrf)
        assert quiet_saved.status_code == 200, quiet_saved.text
        assert [item["id"] for item in quiet_saved.json()["tone_sets"]] == ["page", "spare"]
        assert quiet_saved.json()["tone_sets"][0]["quiet_hours"][0]["action"] == "downgrade"
        missing = await client.put("/api/tonesets/nope/quiet-hours", json=quiet, headers=csrf)
        assert missing.status_code == 404
        bad_route = {
            "quiet_hours": [
                {"start": "01:00", "end": "02:00", "action": "route", "route_targets": ["nope"]}
            ]
        }
        bad = await client.put("/api/tonesets/page/quiet-hours", json=bad_route, headers=csrf)
        assert bad.status_code == 422
        bad_matrix = {"matrix": [{"tone_set": "page", "target": "nope", "phases": []}]}
        assert (await client.put("/api/routing", json=bad_matrix, headers=csrf)).status_code == 422
        audit = (await client.get("/api/audit?event_type=config_change")).json()["items"]
        assert len(audit) >= 2
        assert app.state.supervisor.alerts.config.routing.matrix is not None
        stored = ConfigStore(tmp_path).load()
        assert stored.routing.matrix is not None and stored.tone_sets[0].quiet_hours
        # GET then PUT of the whole config round-trips the new fields unchanged.
        got = await client.get("/api/config")
        put = await client.put("/api/config", json=got.json(), headers=csrf)
        assert put.status_code == 200, put.text
        assert (await client.get("/api/config")).json() == got.json()
        assert ConfigStore(tmp_path).load() == stored
        reset = await client.put("/api/routing", json={"matrix": None}, headers=csrf)
        assert reset.json()["matrix"] is None
    finally:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_config_without_matrix_round_trips_unchanged(tmp_path: Path) -> None:
    config = AppConfig(tone_sets=[_tone_set(alert_targets=["hook"])], alert_targets=[_hook()])
    _app, (client, lifespan) = await _client(tmp_path, config)
    headers = _bearer(tmp_path)
    try:
        got = await client.get("/api/config", headers=headers)
        assert got.json()["routing"] == {"timezone": None, "matrix": None}
        put = await client.put("/api/config", json=got.json(), headers=headers)
        assert put.status_code == 200, put.text
        assert (await client.get("/api/config", headers=headers)).json() == got.json()
        assert ConfigStore(tmp_path).load() == config
    finally:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)
