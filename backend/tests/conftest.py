"""Global test safeguards against accidentally opening host audio hardware."""

import asyncio
import gc
import hashlib
import socket
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from archive_fakes import FakeDrive, FakeWebDav, fake_archive_getaddrinfo
from tonewatch.archive import gdrive, httpclient, s3, webdav
from tonewatch.integrations.zeroconf import ZeroconfAdvertiser
from tonewatch.sources import soundcard


@pytest.fixture(autouse=True)
def collect_garbage_after_test() -> Iterator[None]:
    """Finalize abandoned resources while the owning test is reported."""
    yield
    gc.collect()


@pytest.fixture(autouse=True)
def no_real_audio_devices(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Make hardware access opt-in through an explicit pytest marker."""
    if request.node.get_closest_marker("allow_real_audio") is not None:
        yield
        return

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError

    monkeypatch.setattr(soundcard.sd, "InputStream", refuse)
    monkeypatch.setattr(soundcard.sd, "RawInputStream", refuse)
    yield


class ZeroconfTestSafetyError(AssertionError):
    """Raised when a test starts zeroconf without opting in."""

    def __init__(self) -> None:
        super().__init__("real zeroconf requires the real_zeroconf marker")


@pytest.fixture(autouse=True)
def forbid_unmarked_zeroconf(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prevent tests from opening a host mDNS socket accidentally."""
    if request.node.get_closest_marker("real_zeroconf") is not None:
        return

    original_start = ZeroconfAdvertiser.start

    async def fail_if_enabled(advertiser: ZeroconfAdvertiser) -> None:
        if advertiser.enabled:
            raise ZeroconfTestSafetyError
        await original_start(advertiser)

    monkeypatch.setattr(ZeroconfAdvertiser, "start", fail_if_enabled)


FAKE_S3_ADDRESS = "10.0.0.5"


class FakeS3:
    """In-process S3 stand-in behind ``httpx.MockTransport``; never opens a socket."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, str]]] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail_statuses: list[int] = []
        self.corrupt_head_sha256 = False
        self.wrong_etag = False
        self.crash_on_put_suffix: str | None = None

    def _locate(self, request: httpx.Request) -> tuple[str, str]:
        host = request.headers["host"].split(":", 1)[0]
        path = unquote(request.url.raw_path.decode("ascii").split("?", 1)[0]).lstrip("/")
        if host.startswith("s3.") or host == FAKE_S3_ADDRESS:
            bucket, _, key = path.partition("/")
            return bucket, key
        return host.split(".", 1)[0], path

    def handler(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 -- one return per S3 outcome.
        """Serve PUT, HEAD, GET and DELETE with the S3 status codes ToneWatch relies on."""
        bucket, key = self._locate(request)
        body = request.read()
        self.requests.append((request.method, key))
        if not request.headers.get("authorization", "").startswith("AWS4-HMAC-SHA256 "):
            return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        if request.headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
            return httpx.Response(400, text="<Error><Code>XAmzContentSHA256Mismatch</Code></Error>")
        if self.fail_statuses:
            status = self.fail_statuses.pop(0)
            return httpx.Response(status, text="<Error><Code>SlowDown</Code></Error>")
        stored = self.objects.get((bucket, key))
        if request.method == "PUT":
            if self.crash_on_put_suffix is not None and key.endswith(self.crash_on_put_suffix):
                self.crash_on_put_suffix = None
                raise asyncio.CancelledError
            meta = {"sha256": request.headers.get("x-amz-meta-sha256", "")}
            self.objects[(bucket, key)] = (body, meta)
            etag = (
                "0" * 32
                if self.wrong_etag
                else hashlib.md5(body, usedforsecurity=False).hexdigest()
            )
            return httpx.Response(200, headers={"etag": f'"{etag}"'})
        if request.method == "DELETE":
            self.objects.pop((bucket, key), None)
            return httpx.Response(204)
        if stored is None:
            return httpx.Response(404)
        data, meta = stored
        sha = "f" * 64 if self.corrupt_head_sha256 else meta["sha256"]
        headers = {"content-length": str(len(data)), "x-amz-meta-sha256": sha}
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        return httpx.Response(200, content=data, headers={"x-amz-meta-sha256": sha})

    def keys(self) -> set[str]:
        """Return stored keys regardless of bucket."""
        return {key for _bucket, key in self.objects}

    def body(self, key: str) -> bytes:
        """Return one stored object's body."""
        return next(data for (_bucket, name), (data, _meta) in self.objects.items() if name == key)

    def put_count(self, key: str) -> int:
        """Count PUT requests for one key."""
        return sum(1 for method, name in self.requests if method == "PUT" and name == key)


def fake_getaddrinfo(_host: str, port: int | None, **_kwargs: object) -> list[tuple[Any, ...]]:
    """Resolve every name to the fake store's private address without DNS."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (FAKE_S3_ADDRESS, port or 443))]


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    """Route S3Backend traffic to an in-process fake with deterministic DNS."""
    fake = FakeS3()
    original = s3.resolve_and_validate

    async def resolve(value: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("resolver", None)
        if kwargs["resolver"] is None:
            kwargs["resolver"] = fake_getaddrinfo
        return await original(value, **kwargs)

    monkeypatch.setattr(s3, "resolve_and_validate", resolve)
    monkeypatch.setattr(
        s3.S3Backend, "transport_factory", lambda: httpx.MockTransport(fake.handler)
    )
    return fake


def _route_archive_http(monkeypatch: pytest.MonkeyPatch) -> None:
    original = httpclient.resolve_and_validate

    async def resolve(value: Any, **kwargs: Any) -> Any:
        if kwargs.get("resolver") is None:
            kwargs["resolver"] = fake_archive_getaddrinfo
        return await original(value, **kwargs)

    monkeypatch.setattr(httpclient, "resolve_and_validate", resolve)


FAKE_WEBDAV_USER = "archiver"
FAKE_WEBDAV_PASSWORD = "webdav-app-password-0001"  # noqa: S105 -- invented test credential.


@pytest.fixture
def fake_webdav(monkeypatch: pytest.MonkeyPatch) -> FakeWebDav:
    """Route WebDavBackend traffic to an in-process fake rooted at /dav."""
    fake = FakeWebDav("/dav", username=FAKE_WEBDAV_USER, password=FAKE_WEBDAV_PASSWORD)
    _route_archive_http(monkeypatch)
    monkeypatch.setattr(
        webdav.WebDavBackend, "transport_factory", lambda: httpx.MockTransport(fake.handler)
    )
    return fake


@pytest.fixture
def fake_drive(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    """Route GDriveBackend traffic to an in-process Drive v3 fake."""
    fake = FakeDrive()
    _route_archive_http(monkeypatch)
    monkeypatch.setattr(
        gdrive.GDriveBackend, "transport_factory", lambda: httpx.MockTransport(fake.handler)
    )
    return fake
