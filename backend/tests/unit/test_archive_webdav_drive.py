"""WebDAV and Google Drive archive backends against in-process fakes."""

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from pydantic import ValidationError
from test_archive import STARTED, Clock, _job, _seed_call, _service

from archive_fakes import FakeDrive, FakeWebDav, fake_archive_getaddrinfo
from conftest import FAKE_WEBDAV_PASSWORD, FAKE_WEBDAV_USER
from tonewatch.archive.backend import ArchiveError, build_backend
from tonewatch.archive.gdrive import (
    FOLDER_MIME,
    SCOPE,
    TOKEN_URL,
    GDriveBackend,
    service_account_assertion,
)
from tonewatch.archive.webdav import WebDavBackend
from tonewatch.config.models import (
    AppConfig,
    FileSource,
    GDriveArchiveTarget,
    ToneSet,
    ToneSpec,
    WebDavArchiveTarget,
)
from tonewatch.storage.db import create_database, upgrade_database

CLIENT_SECRET = "drive-client-secret-0001"  # noqa: S105 -- invented test credential.
REFRESH_TOKEN = "drive-refresh-token-0001"  # noqa: S105 -- invented test credential.


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key: Any) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _account_json(key: Any) -> str:
    return json.dumps(
        {
            "type": "service_account",
            "client_email": "archiver@example-project.iam.gserviceaccount.com",
            "private_key": _pem(key),
        }
    )


def _webdav(**changes: Any) -> WebDavArchiveTarget:
    values: dict[str, Any] = {
        "id": "nas",
        "name": "NAS",
        "url": "https://nas.example.test/dav",
        "username": FAKE_WEBDAV_USER,
        "app_password": FAKE_WEBDAV_PASSWORD,
        "allow_private_endpoint": True,
        **changes,
    }
    return WebDavArchiveTarget.model_validate(values)


def _drive_refresh(**changes: Any) -> GDriveArchiveTarget:
    values: dict[str, Any] = {
        "id": "drive",
        "name": "Drive",
        "auth": "refresh_token",
        "client_id": "client-1.apps.example.test",
        "client_secret": CLIENT_SECRET,
        "refresh_token": REFRESH_TOKEN,
        "folder": "ToneWatch/Calls",
        **changes,
    }
    return GDriveArchiveTarget.model_validate(values)


def _drive_account(key: Any, **changes: Any) -> GDriveArchiveTarget:
    values: dict[str, Any] = {
        "id": "drive",
        "name": "Drive",
        "auth": "service_account",
        "service_account_json": _account_json(key),
        "shared_drive_id": "0AsharedDrive01",
        **changes,
    }
    return GDriveArchiveTarget.model_validate(values)


def _config(target: Any) -> AppConfig:
    return AppConfig(
        tone_sets=[
            ToneSet(id="station-1", name="Station 1", sequence=[ToneSpec(freq_hz=700, min_s=0.5)])
        ],
        sources=[FileSource(id="radio", name="Radio", path="input.wav")],
        archive_targets=[target],
    )


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[Any]:
    engine, factory = create_database(f"sqlite+aiosqlite:///{tmp_path / 'archive.db'}")
    await upgrade_database(engine)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_webdav_and_drive_target_validation(rsa_key: rsa.RSAPrivateKey) -> None:
    assert isinstance(build_backend(_webdav()), WebDavBackend)
    assert isinstance(build_backend(_drive_refresh()), GDriveBackend)
    for bad in ("/abs", "a//b", "a/../b", "a b", "a/"):
        with pytest.raises(ValidationError, match="folder must be relative"):
            _webdav(base_path=bad)
    with pytest.raises(ValidationError, match="url may not contain credentials"):
        _webdav(url="https://user:pw@nas.example.test/dav")
    with pytest.raises(ValidationError, match="refresh_token auth needs") as error:
        _drive_refresh(client_secret=None)
    assert REFRESH_TOKEN not in str(error.value)  # Inputs are never echoed in errors.
    with pytest.raises(ValidationError) as error:
        _webdav(url="https://192.168.1.20/dav", allow_private_endpoint=False)
    assert FAKE_WEBDAV_PASSWORD not in str(error.value)
    masked = _drive_account(rsa_key, service_account_json="[REDACTED]")
    with pytest.raises(ArchiveError, match="key is incomplete") as failure:
        await GDriveBackend(masked).stat("a.json")
    assert failure.value.retryable is False
    with pytest.raises(ValidationError, match="needs service_account_json"):
        _drive_account(rsa_key, service_account_json=None)
    with pytest.raises(ValidationError, match="set shared_drive_id"):
        _drive_account(rsa_key, shared_drive_id=None)
    with pytest.raises(ValidationError, match="not valid JSON"):
        _drive_account(rsa_key, service_account_json="{nope")
    with pytest.raises(ValidationError, match="must be a service account key"):
        _drive_account(rsa_key, service_account_json='{"type": "authorized_user"}')


# A: WebDAV put/stat/get/delete/probe and MKCOL of nested folders.
@pytest.mark.asyncio
async def test_webdav_put_stat_get_delete_probe_and_nested_mkcol(fake_webdav: FakeWebDav) -> None:
    backend = WebDavBackend(_webdav(base_path="tonewatch/archive"))
    body = b"recorded audio bytes"
    key = "county-fire/2026/03/04/050607_station-1_id.mp3"
    assert await backend.stat(key) is None
    result = await backend.put(key, body, content_type="audio/mpeg", sha256=_sha(body))
    assert result.etag is None  # Opaque WebDAV ETags are never compared to an MD5.
    assert fake_webdav.relative() == {f"tonewatch/archive/{key}": body}
    assert fake_webdav.count("MKCOL") == 6
    assert "/dav/tonewatch/archive/county-fire/2026/03/04" in fake_webdav.collections
    stat = await backend.stat(key)
    assert stat is not None and stat.size == len(body) and stat.sha256 == _sha(body)
    assert await backend.get(key) == body
    newer = b"replacement"
    await backend.put(key, newer, content_type="audio/mpeg", sha256=_sha(newer))
    assert fake_webdav.count("MKCOL") == 6  # Existing folders need no MKCOL.
    assert await backend.get(key) == newer
    # A sibling folder reuses existing parents: one 405 per existing level, one 201.
    await backend.put("county-fire/2026/03/05/x.json", b"{}", content_type="j", sha256=_sha(b"{}"))
    assert fake_webdav.count("MKCOL") == 6 + 6
    await backend.delete(key)
    await backend.delete(key)
    assert await backend.stat(key) is None and await backend.get(key) is None
    await backend.probe()
    assert not any(
        name.split("/")[-1].startswith(".tonewatch-probe") for name in fake_webdav.relative()
    )
    await backend.aclose()
    with pytest.raises(ArchiveError, match="is a collection"):
        await backend.stat("county-fire")


# B: WebDAV error classification and secret redaction.
@pytest.mark.asyncio
async def test_webdav_errors_are_classified_and_redacted(
    fake_webdav: FakeWebDav, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = WebDavBackend(_webdav())
    cases = [(401, False), (403, False), (404, False), (423, True), (429, True), (503, True)]
    for status, retryable in cases:
        fake_webdav.fail_statuses = [status]
        with pytest.raises(ArchiveError, match=f"HTTP {status}") as error:
            await backend.put("a.json", b"{}", content_type="j", sha256=_sha(b"{}"))
        assert error.value.retryable is retryable
    wrong = WebDavBackend(_webdav(app_password="not-the-password"))  # noqa: S106 -- invented.
    with pytest.raises(ArchiveError, match="HTTP 401") as error:
        await wrong.probe()
    assert not error.value.retryable and "not-the-password" not in str(error.value)
    fake_webdav.corrupt_get = True
    await backend.put("b.mp3", b"abc", content_type="audio/mpeg", sha256=_sha(b"abc"))
    stat = await backend.stat("b.mp3")
    assert stat is not None and stat.sha256 != _sha(b"abc")
    with pytest.raises(ArchiveError, match="did not verify"):
        await backend.probe()

    def leaking(_request: httpx.Request) -> httpx.Response:
        auth = _request.headers["authorization"]
        message = f"boom {FAKE_WEBDAV_PASSWORD} {auth.split()[1]}"
        raise httpx.ConnectError(message)

    monkeypatch.setattr(WebDavBackend, "transport_factory", lambda: httpx.MockTransport(leaking))
    with pytest.raises(ArchiveError) as error:
        await backend.get("a.json")
    assert error.value.retryable and "[REDACTED]" in str(error.value)
    assert FAKE_WEBDAV_PASSWORD not in str(error.value) and backend._basic not in str(error.value)

    def huge(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (16 * 1024 * 1024 + 1))

    monkeypatch.setattr(WebDavBackend, "transport_factory", lambda: httpx.MockTransport(huge))
    with pytest.raises(ArchiveError, match="size limit") as error:
        await backend.get("a.json")
    assert error.value.retryable is False


# F: SSRF: a private WebDAV endpoint needs the allow flag.
@pytest.mark.asyncio
async def test_private_webdav_endpoint_needs_allow_flag(fake_webdav: FakeWebDav) -> None:
    with pytest.raises(ValidationError, match="allow_private_endpoint"):
        _webdav(url="https://192.168.1.20/dav", allow_private_endpoint=False)
    with pytest.raises(ValidationError, match="url is not allowed"):
        _webdav(url="https://127.0.0.1/dav")
    with pytest.raises(ValidationError, match="allow_insecure_http"):
        _webdav(url="http://nas.example.test/dav")
    assert _webdav(url="http://192.168.1.20/dav", allow_insecure_http=True)
    blocked = WebDavBackend(
        _webdav(allow_private_endpoint=False), resolver=fake_archive_getaddrinfo
    )
    with pytest.raises(ArchiveError, match="blocked") as error:
        await blocked.stat("x")
    assert error.value.retryable is False and fake_webdav.requests == []
    allowed = WebDavBackend(_webdav(), resolver=fake_archive_getaddrinfo)
    assert await allowed.stat("x") is None
    assert fake_webdav.requests == [("PROPFIND", "/dav/x")]


# C: Drive service-account JWT exchange (signature verified with a test key).
@pytest.mark.asyncio
async def test_drive_service_account_token_exchange_signs_a_valid_jwt(
    fake_drive: FakeDrive, rsa_key: rsa.RSAPrivateKey
) -> None:
    fake_drive.public_key = rsa_key.public_key()
    clock = [1_800_000_000.0]
    backend = GDriveBackend(_drive_account(rsa_key), clock=lambda: clock[0])
    await backend.probe()
    assert len(fake_drive.token_requests) == 1
    assert fake_drive.jwt_claims == [
        {
            "iss": "archiver@example-project.iam.gserviceaccount.com",
            "scope": SCOPE,
            "aud": TOKEN_URL,
            "iat": 1_800_000_000,
            "exp": 1_800_003_600,
        }
    ]
    # The token is reused until shortly before expiry, then exchanged again.
    clock[0] += 3000
    await backend.stat("missing.json")
    assert len(fake_drive.token_requests) == 1
    clock[0] += 560
    await backend.stat("missing.json")
    assert len(fake_drive.token_requests) == 2
    folder = next(item for item in fake_drive.files.values() if item["name"] == "ToneWatch")
    assert folder["parents"] == ["0AsharedDrive01"] and folder["mimeType"] == FOLDER_MIME
    hosts = {request.split("/", 1)[0] for _method, request in fake_drive.requests}
    assert hosts == {"oauth2.googleapis.com", "www.googleapis.com"}


def test_service_account_assertion_rejects_bad_keys() -> None:
    with pytest.raises(ArchiveError, match="could not be loaded") as error:
        service_account_assertion("a@example.test", "not a key", now=0)
    assert error.value.retryable is False
    ec_key = _pem(ec.generate_private_key(ec.SECP256R1()))
    with pytest.raises(ArchiveError, match="not an RSA key"):
        service_account_assertion("a@example.test", ec_key, now=0)


# C: Drive refresh-token exchange, reuse, 401 refresh, and a bad grant.
@pytest.mark.asyncio
async def test_drive_refresh_token_exchange_reuse_and_failures(fake_drive: FakeDrive) -> None:
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, REFRESH_TOKEN)
    backend = GDriveBackend(_drive_refresh())
    body = b'{"a": 1}'
    await backend.put("2026/a.json", body, content_type="application/json", sha256=_sha(body))
    assert await backend.get("2026/a.json") == body
    assert [form["grant_type"] for form in fake_drive.token_requests] == ["refresh_token"]
    folder = next(item for item in fake_drive.files.values() if item["name"] == "ToneWatch")
    assert folder["parents"] == ["root"]
    fake_drive.valid_tokens.clear()  # Revoked early: one 401, then a fresh token.
    assert await backend.get("2026/a.json") == body
    assert len(fake_drive.token_requests) == 2
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, "rotated")
    fake_drive.valid_tokens.clear()
    with pytest.raises(ArchiveError, match="HTTP 400 invalid_grant") as error:
        await backend.get("2026/a.json")
    assert error.value.retryable is False
    for secret in (CLIENT_SECRET, REFRESH_TOKEN):
        assert secret not in str(error.value)


@pytest.mark.asyncio
async def test_drive_errors_are_classified_and_redacted(
    fake_drive: FakeDrive, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, REFRESH_TOKEN)
    backend = GDriveBackend(_drive_refresh())
    cases = [
        (403, "rateLimitExceeded", True),
        (403, "insufficientFilePermissions", False),
        (429, "rateLimitExceeded", True),
        (500, "backendError", True),
        (400, "badRequest", False),
    ]
    for status, reason, retryable in cases:
        fake_drive.fail_statuses = [(status, reason)]
        with pytest.raises(ArchiveError, match=f"HTTP {status} {reason}") as error:
            await backend.stat("a.json")
        assert error.value.retryable is retryable

    def leaking(_request: httpx.Request) -> httpx.Response:
        message = f"timeout {REFRESH_TOKEN} {CLIENT_SECRET}"
        raise httpx.ReadTimeout(message)

    monkeypatch.setattr(GDriveBackend, "transport_factory", lambda: httpx.MockTransport(leaking))
    fresh = GDriveBackend(_drive_refresh())
    with pytest.raises(ArchiveError) as error:
        await fresh.stat("a.json")
    assert error.value.retryable
    assert REFRESH_TOKEN not in str(error.value) and CLIENT_SECRET not in str(error.value)

    def garbage(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    monkeypatch.setattr(GDriveBackend, "transport_factory", lambda: httpx.MockTransport(garbage))
    with pytest.raises(ArchiveError, match="unexpected body"):
        await GDriveBackend(_drive_refresh()).stat("a.json")

    def no_token(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "Bearer"})

    monkeypatch.setattr(GDriveBackend, "transport_factory", lambda: httpx.MockTransport(no_token))
    with pytest.raises(ArchiveError, match="no access token"):
        await GDriveBackend(_drive_refresh()).stat("a.json")


@pytest.mark.asyncio
async def test_drive_hosts_still_go_through_the_ssrf_policy(fake_drive: FakeDrive) -> None:
    def private(_host: str, port: int | None, **_kwargs: object) -> list[Any]:
        return fake_archive_getaddrinfo("nas.example.test", port)

    backend = GDriveBackend(_drive_refresh(), resolver=private)
    with pytest.raises(ArchiveError, match="blocked"):
        await backend.stat("a.json")
    assert fake_drive.requests == []


# D: folder creation, overwrite keeps one file id, verify mismatch is not done.
@pytest.mark.asyncio
async def test_drive_folders_and_overwrite_keep_one_file_id(fake_drive: FakeDrive) -> None:
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, REFRESH_TOKEN)
    backend = GDriveBackend(_drive_refresh(parent_folder_id="folderParent01"))
    key = "county-fire/2026/03/04/050607_station-1_o'brien.json"
    first, second = b"first", b"second version"
    await backend.put(key, first, content_type="application/json", sha256=_sha(first))
    await backend.put(key, second, content_type="application/json", sha256=_sha(second))
    files = fake_drive.live()
    assert len(files) == 1
    assert fake_drive.path_of(files[0]) == f"ToneWatch/Calls/{key}"
    folders = [item for item in fake_drive.files.values() if item["mimeType"] == FOLDER_MIME]
    assert len(folders) == 6
    assert next(item for item in folders if item["name"] == "ToneWatch")["parents"] == [
        "folderParent01"
    ]
    stat = await backend.stat(key)
    assert stat is not None and stat.size == len(second) and stat.sha256 == _sha(second)
    # Without Drive's sha256Checksum, the recorded hash counts only if Drive's MD5 agrees.
    fake_drive.report_sha256 = False
    stat = await backend.stat(key)
    assert stat is not None and stat.sha256 == _sha(second)
    files[0]["appProperties"]["md5"] = "0" * 32
    stat = await backend.stat(key)
    assert stat is not None and stat.sha256 is None
    # A fresh backend (cold folder cache) finds the same folders and file.
    other = GDriveBackend(_drive_refresh(parent_folder_id="folderParent01"))
    await other.put(key, first, content_type="application/json", sha256=_sha(first))
    assert len(fake_drive.live()) == 1 and len(fake_drive.files) == 7
    await other.delete(key)
    await other.delete(key)
    assert fake_drive.live() == [] and await other.get(key) is None
    assert await other.stat("nowhere/else.json") is None
    # A folder removed outside ToneWatch is looked up again on the next attempt.
    parent = files[0]["parents"][0]
    fake_drive.remove(parent)
    with pytest.raises(ArchiveError, match="parent folder") as error:
        await other.put(key, first, content_type="application/json", sha256=_sha(first))
    assert error.value.retryable
    await other.put(key, first, content_type="application/json", sha256=_sha(first))
    assert len(fake_drive.live()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["webdav", "gdrive"])
async def test_outbox_verify_mismatch_is_not_done(
    sessions: Any, tmp_path: Path, fake_drive: FakeDrive, fake_webdav: FakeWebDav, kind: str
) -> None:
    fake_drive.refresh = ("client-1.apps.example.test", CLIENT_SECRET, REFRESH_TOKEN)
    target = _webdav() if kind == "webdav" else _drive_refresh()
    service = _service(sessions, _config(target), Clock(STARTED))
    call_id = await _seed_call(sessions, tmp_path)
    await service.enqueue(call_id, source_id="radio", drill=False)
    fake_webdav.corrupt_get = True
    fake_drive.corrupt_sha256 = True
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "pending" and job.completed_at is None
    assert "did not verify" in (job.last_error or "")
    fake_webdav.corrupt_get = False
    fake_drive.corrupt_sha256 = False
    service.clock = Clock(STARTED + timedelta(hours=2))
    await service.run_once()
    job = await _job(sessions, call_id)
    assert job.status == "done", job.last_error
    stored = (
        fake_webdav.relative()
        if kind == "webdav"
        else {item["name"]: item["content"] for item in fake_drive.live()}
    )
    assert len(stored) == 2
    await service.stop()
