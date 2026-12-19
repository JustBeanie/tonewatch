"""Storage-neutral archive backend contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from tonewatch.config.models import ArchiveTarget


class ArchiveError(Exception):
    """A backend operation failed; ``retryable`` tells the outbox whether to try again."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        """Keep the bounded, already-redacted message and retry hint."""
        super().__init__(message[:500])
        self.retryable = retryable


@dataclass(frozen=True)
class ObjectStat:
    """Facts a backend reports about one stored object."""

    size: int
    sha256: str | None
    etag: str | None = None


@dataclass(frozen=True)
class PutResult:
    """Facts a backend reports right after an upload."""

    etag: str | None


class ArchiveBackend(Protocol):
    """Operations every archive backend provides (S3, WebDAV and Google Drive)."""

    async def put(self, key: str, body: bytes, *, content_type: str, sha256: str) -> PutResult:
        """Create or overwrite ``key`` and record ``sha256`` as object metadata."""

    async def stat(self, key: str) -> ObjectStat | None:
        """Return object facts, or ``None`` when the key does not exist."""

    async def get(self, key: str) -> bytes | None:
        """Return the object body, or ``None`` when the key does not exist."""

    async def delete(self, key: str) -> None:
        """Delete ``key``; deleting a missing key succeeds."""

    async def probe(self) -> None:
        """Write, verify, and delete a small probe object, raising on any failure."""

    async def aclose(self) -> None:
        """Release network resources."""


def build_backend(target: ArchiveTarget) -> ArchiveBackend:
    """Construct the backend for one configured target."""
    # Backends load on demand, so an install without Drive targets never imports its code.
    if target.type == "webdav":
        from tonewatch.archive.webdav import WebDavBackend  # noqa: PLC0415 -- on demand.

        return WebDavBackend(target)
    if target.type == "gdrive":
        from tonewatch.archive.gdrive import GDriveBackend  # noqa: PLC0415 -- on demand.

        return GDriveBackend(target)
    from tonewatch.archive.s3 import S3Backend  # noqa: PLC0415 -- backends load on demand.

    return S3Backend(target)
