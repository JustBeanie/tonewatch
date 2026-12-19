"""Egress secrets stay masked, and validation errors never echo them, through the real app."""

import io
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_app_wiring import _seed_config, _settings, _tone_set

from tonewatch.api.app import create_app
from tonewatch.config.models import (
    AppConfig,
    AppriseTarget,
    CadFeed,
    GDriveArchiveTarget,
    TranscriptionConfig,
    WebDavArchiveTarget,
)

# Invented test credentials.
STORED = "invented-stored-cad-password-7f3a"
SUBMITTED = "invented-submitted-api-key-52be"
EGRESS_SECRETS = {
    "transcription": "invented-stt-api-key-1d40",
    "webdav": "invented-webdav-app-password-8c21",
    "drive_client": "invented-drive-client-secret-03aa",
    "drive_refresh": "invented-drive-refresh-token-6e9d",
    "apprise": "invented-apprise-topic-token-b7f5",
}


def _headers(root: Path) -> dict[str, str]:
    token = (root / "api_token").read_text(encoding="ascii").strip()
    return {"Authorization": f"Bearer {token}"}


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_cad_feed_validation_error_never_echoes_restored_password(tmp_path: Path) -> None:
    feed = CadFeed(id="county", name="County", host="cad.example.test", password=STORED)
    _seed_config(tmp_path, AppConfig(tone_sets=[_tone_set()], cad_feeds=[feed]))
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        listed = await client.get("/api/cad-feeds", headers=headers)
        assert listed.status_code == 200 and STORED not in listed.text
        # The placeholder comes first, so a dict repr of the restored input would show it.
        body = {
            "password": "[REDACTED]",
            "id": "county",
            "name": "County",
            "host": "cad.example.test",
            "mqtt_target_id": "broker",
        }
        response = await client.put("/api/cad-feeds/county", headers=headers, json=body)
        assert response.status_code == 422
        assert "exactly one of host or mqtt_target_id" in response.text
        assert STORED not in response.text


@pytest.mark.asyncio
async def test_request_body_validation_errors_never_echo_input(tmp_path: Path) -> None:
    _seed_config(tmp_path, AppConfig(tone_sets=[_tone_set()]))
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        current = (await client.get("/api/config", headers=headers)).json()
        current["cad_feeds"] = [
            {"password": SUBMITTED, "id": "county", "name": "County", "port": 0, "host": "x"}
        ]
        current["transcription"]["openai"]["api_key"] = SUBMITTED
        current["transcription"]["timeout_s"] = "not-a-number"
        response = await client.put("/api/config", headers=headers, json=current)
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert isinstance(detail, list) and detail
        assert all("input" not in item for item in detail)
        assert {tuple(item["loc"][-1:]) for item in detail} >= {("port",), ("timeout_s",)}
        assert SUBMITTED not in response.text


def _egress_config() -> AppConfig:
    # Every target is disabled so the lifespan never opens a network connection.
    return AppConfig(
        tone_sets=[_tone_set()],
        transcription=TranscriptionConfig.model_validate(
            {"engine": "openai", "openai": {"api_key": EGRESS_SECRETS["transcription"]}}
        ),
        archive_targets=[
            WebDavArchiveTarget(
                id="nas",
                name="NAS",
                enabled=False,
                url="https://dav.example.test/remote.php/dav/files/station",
                username="station",
                app_password=EGRESS_SECRETS["webdav"],
            ),
            GDriveArchiveTarget(
                id="drive",
                name="Drive",
                enabled=False,
                auth="refresh_token",
                client_id="invented-client-id",
                client_secret=EGRESS_SECRETS["drive_client"],
                refresh_token=EGRESS_SECRETS["drive_refresh"],
            ),
        ],
        alert_targets=[
            AppriseTarget(
                id="phones",
                name="Phones",
                enabled=False,
                url_secrets=[f"ntfys://ntfy.example.test/{EGRESS_SECRETS['apprise']}"],
            )
        ],
    )


@pytest.mark.asyncio
async def test_egress_secrets_are_masked_on_every_read_surface(tmp_path: Path) -> None:
    _seed_config(tmp_path, _egress_config())
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app), _client(app) as client:
        headers = _headers(tmp_path)
        current = await client.get("/api/config", headers=headers)
        assert current.status_code == 200
        # A GET/PUT round trip records a history version and an audit diff.
        saved = await client.put("/api/config", headers=headers, json=current.json())
        assert saved.status_code == 200, saved.text
        assert app.state.config.transcription.openai.api_key == EGRESS_SECRETS["transcription"]
        texts = [current.text, saved.text]
        for path in (
            "/api/admin/config/export?format=json",
            "/api/admin/config/versions",
            "/api/audit",
            "/api/admin/logs?limit=500",
            "/api/archive-targets",
            "/api/alert-targets",
        ):
            response = await client.get(path, headers=headers)
            assert response.status_code == 200, path
            texts.append(response.text)
        versions = (await client.get("/api/admin/config/versions", headers=headers)).json()
        items = versions.get("items", versions) if isinstance(versions, dict) else versions
        assert items
        for version in items:
            path = f"/api/admin/config/versions/{version['id']}"
            detail = await client.get(path, headers=headers)
            assert detail.status_code == 200
            texts.append(detail.text)
        bundle = await client.post("/api/admin/support-bundle", headers=headers)
        assert bundle.status_code == 200
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            texts.append(b"".join(archive.read(name) for name in archive.namelist()).decode())
        assert "[REDACTED]" in current.text
        for secret in EGRESS_SECRETS.values():
            assert all(secret not in text for text in texts), secret
