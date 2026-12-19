"""WebDAV and Google Drive archive targets through the real application lifespan."""

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from test_app_wiring import _page, _seed_config, _settings, _tone_set, _write_wav
from test_archive_lifespan import _headers, _wait_for_jobs

from archive_fakes import FakeDrive, FakeWebDav
from conftest import FAKE_WEBDAV_PASSWORD, FAKE_WEBDAV_USER
from tonewatch.api.app import create_app
from tonewatch.config.models import AppConfig, FileSource, GDriveArchiveTarget, WebDavArchiveTarget
from tonewatch.config.store import ConfigStore
from tonewatch.dsp.generator import concat, silence, voice_like

CLIENT_SECRET = "lifespan-client-secret-0001"  # noqa: S105 -- invented test credential.
REFRESH_TOKEN = "lifespan-refresh-token-0001"  # noqa: S105 -- invented test credential.
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
ACCOUNT_JSON = json.dumps(
    {
        "type": "service_account",
        "client_email": "archiver@example-project.iam.gserviceaccount.com",
        "private_key": PEM,
    }
)
PEM_LINE = PEM.splitlines()[5]


def _webdav(**changes: Any) -> WebDavArchiveTarget:
    return WebDavArchiveTarget.model_validate(
        {
            "id": "nas",
            "name": "NAS",
            "url": "https://nas.example.test/dav",
            "username": FAKE_WEBDAV_USER,
            "app_password": FAKE_WEBDAV_PASSWORD,
            "base_path": "tonewatch",
            "allow_private_endpoint": True,
            **changes,
        }
    )


def _account(**changes: Any) -> GDriveArchiveTarget:
    return GDriveArchiveTarget.model_validate(
        {
            "id": "drive-sa",
            "name": "Drive (service account)",
            "service_account_json": ACCOUNT_JSON,
            "shared_drive_id": "0AsharedDrive01",
            **changes,
        }
    )


def _refresh(**changes: Any) -> GDriveArchiveTarget:
    return GDriveArchiveTarget.model_validate(
        {
            "id": "drive-user",
            "name": "Drive (user)",
            "auth": "refresh_token",
            "client_id": "client-1.apps.example.test",
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH_TOKEN,
            **changes,
        }
    )


def _seed(root: Path, *targets: Any) -> None:
    source_path = root / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(1)))
    _seed_config(
        root,
        AppConfig(
            tone_sets=[_tone_set(post_s=1.5)],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            archive_targets=list(targets),
        ),
    )


# G: an outbox job through the real lifespan for each new backend.
@pytest.mark.asyncio
async def test_finished_call_is_archived_to_webdav_and_drive(
    tmp_path: Path, fake_webdav: FakeWebDav, fake_drive: FakeDrive
) -> None:
    fake_drive.public_key = KEY.public_key()
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, REFRESH_TOKEN)
    _seed(tmp_path, _webdav(), _account(), _refresh())
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"done"})
    assert sorted(row.target_id for row in rows) == ["drive-sa", "drive-user", "nas"]
    key = rows[0].object_key
    assert key is not None and all(row.object_key == key for row in rows)
    stored = fake_webdav.relative()
    assert set(stored) == {f"tonewatch/{key}.mp3", f"tonewatch/{key}.json"}
    sidecar = json.loads(stored[f"tonewatch/{key}.json"])
    assert sidecar["recordings"][0]["size_bytes"] == len(stored[f"tonewatch/{key}.mp3"])
    paths = sorted(fake_drive.path_of(item) for item in fake_drive.live())
    assert paths == sorted([f"ToneWatch/{key}{suffix}" for suffix in (".mp3", ".json")] * 2)
    grants = sorted(form["grant_type"] for form in fake_drive.token_requests)
    assert grants == ["refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"]


# E: secrets for both types are masked in GET /api/config, export, bundle and logs.
@pytest.mark.asyncio
async def test_webdav_and_drive_secrets_are_masked_everywhere(
    tmp_path: Path, fake_webdav: FakeWebDav, fake_drive: FakeDrive
) -> None:
    fake_webdav.fail_statuses = [403] * 10
    fake_drive.public_key = KEY.public_key()
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, "a-different-token")
    fake_drive.fail_statuses = [(403, "insufficientFilePermissions")] * 10
    _seed(
        tmp_path,
        _webdav(max_attempts=1),
        _account(max_attempts=1),
        _refresh(max_attempts=1),
    )
    secrets = [FAKE_WEBDAV_PASSWORD, CLIENT_SECRET, REFRESH_TOKEN, PEM_LINE]
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        headers = _headers(tmp_path)
        await app.state.supervisor.wait()
        rows = await _wait_for_jobs(app, {"failed"})
        errors = {row.target_id: row.last_error or "" for row in rows}
        assert "HTTP 403" in errors["nas"] and "HTTP 400 invalid_grant" in errors["drive-user"]
        assert "insufficientFilePermissions" in errors["drive-sa"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            got = await client.get("/api/config", headers=headers)
            assert got.status_code == 200
            targets = {item["id"]: item for item in got.json()["archive_targets"]}
            assert targets["nas"]["app_password"] == "[REDACTED]"  # noqa: S105 -- mask marker.
            assert targets["drive-sa"]["service_account_json"] == "[REDACTED]"
            assert targets["drive-user"]["client_secret"] == "[REDACTED]"  # noqa: S105 -- mask.
            assert targets["drive-user"]["refresh_token"] == "[REDACTED]"  # noqa: S105 -- mask.
            assert not any(secret in got.text for secret in secrets)
            put = await client.put("/api/config", headers=headers, json=got.json())
            assert put.status_code == 200, put.text
            stored = {item.id: item for item in ConfigStore(tmp_path).load().archive_targets}
            assert isinstance(stored["nas"], WebDavArchiveTarget)
            assert stored["nas"].app_password == FAKE_WEBDAV_PASSWORD
            assert isinstance(stored["drive-sa"], GDriveArchiveTarget)
            assert stored["drive-sa"].service_account_json == ACCOUNT_JSON
            assert isinstance(stored["drive-user"], GDriveArchiveTarget)
            assert stored["drive-user"].client_secret == CLIENT_SECRET
            assert stored["drive-user"].refresh_token == REFRESH_TOKEN
            exported = await client.get("/api/admin/config/export?format=json", headers=headers)
            assert exported.status_code == 200
            assert not any(secret in exported.text for secret in secrets)
            bundle = await client.post("/api/admin/support-bundle", headers=headers)
            assert bundle.status_code == 200
            with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
                payload = b"".join(archive.read(name) for name in archive.namelist())
            assert b"archive_targets" in payload
            assert not any(secret.encode() in payload for secret in secrets)
            logs = await client.get("/api/admin/logs?limit=500", headers=headers)
            assert logs.status_code == 200 and "archive job settled" in logs.text
            assert not any(secret in logs.text for secret in secrets)
