"""Minimal Google Drive v3 client over the pinned transport, with two headless auth modes.

- ``service_account``: an RS256-signed JWT is exchanged for an access token (RFC 7523),
  for a service account that is a member of a Shared Drive.
- ``refresh_token``: an OAuth installed-app refresh token pasted into the configuration.

Files are addressed by name inside their parent folder. An overwrite uploads new content
to the existing file id, so a key never maps to two files.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlencode

import httpx

from tonewatch.archive import httpclient
from tonewatch.archive.backend import ArchiveError, ObjectStat, PutResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from tonewatch.config.models import GDriveArchiveTarget

TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 -- an endpoint URL, not a secret.
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive"
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
FOLDER_MIME = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,size,md5Checksum,sha256Checksum,appProperties"
TOKEN_LIFETIME_S = 3600
TOKEN_REFRESH_MARGIN_S = 60
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
_ACCOUNT_FIELDS = ("client_email", "private_key")
_RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


def b64url(data: bytes) -> str:
    """Base64url without padding, as JWS requires."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def service_account_assertion(client_email: str, private_key_pem: str, *, now: int) -> str:
    """Return a signed RS256 JWT asking Google's token endpoint for Drive access."""
    # cryptography is imported here so S3 and WebDAV installs never load it.
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: PLC0415

    try:
        key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    except (TypeError, ValueError):
        raise ArchiveError(
            "service account private_key could not be loaded", retryable=False
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ArchiveError("service account private_key is not an RSA key", retryable=False)
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {
        "iss": client_email,
        "scope": SCOPE,
        "aud": TOKEN_URL,
        "iat": now,
        "exp": now + TOKEN_LIFETIME_S,
    }
    payload = b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{b64url(signature)}"


def _quote_query(value: str) -> str:
    """Escape a literal for the Drive ``q`` search syntax."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _json(reply: httpclient.Reply, label: str) -> dict[str, Any]:
    try:
        data = json.loads(reply.content)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ArchiveError(f"Google Drive {label} returned an unexpected body")
    return data


class GDriveBackend:
    """Archive backend for Google Drive (a Shared Drive or a folder in My Drive)."""

    transport_factory: ClassVar[Callable[[], httpx.AsyncBaseTransport]] = httpx.AsyncHTTPTransport

    def __init__(
        self,
        target: GDriveArchiveTarget,
        *,
        resolver: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Parse credentials once; tokens and folder ids are cached per backend."""
        self.target = target
        self._resolver = resolver
        self._clock = clock
        try:
            account = json.loads(target.service_account_json or "{}")
        except ValueError:
            account = {}
        self._account: dict[str, Any] = account if isinstance(account, dict) else {}
        self._root = target.parent_folder_id or target.shared_drive_id or "root"
        self._base = [segment for segment in target.folder.split("/") if segment]
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()
        self._folder_lock = asyncio.Lock()
        self._folders: dict[str, str] = {}

    def _redact(self, value: str) -> str:
        for secret in (
            self.target.service_account_json,
            self._account.get("private_key"),
            self.target.client_secret,
            self.target.refresh_token,
            self._token,
        ):
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[REDACTED]")
        return value[:500]

    async def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        sink: Callable[[bytes], None] | None = None,
    ) -> httpclient.Reply:
        full = f"{url}?{urlencode(params)}" if params else url
        return await httpclient.send(
            method,
            full,
            label="Google Drive",
            redact=self._redact,
            transport_factory=type(self).transport_factory,
            headers=headers,
            content=content,
            resolver=self._resolver,
            sink=sink,
        )

    def _raise_for(self, operation: str, reply: httpclient.Reply) -> None:
        if reply.status_code <= httpclient.HTTP_OK_MAX:
            return
        reason = ""
        try:
            error = json.loads(reply.content[:8192]).get("error")
            if isinstance(error, dict):
                errors = error.get("errors") or [{}]
                reason = str(errors[0].get("reason") or error.get("status") or "")
            elif isinstance(error, str):
                reason = error
        except (ValueError, AttributeError, IndexError, TypeError):
            reason = ""
        retryable = httpclient.is_retryable_status(reply.status_code) or (
            reply.status_code == HTTP_FORBIDDEN and reason in _RATE_LIMIT_REASONS
        )
        detail = f" {reason[:100]}" if reason else ""
        raise ArchiveError(
            self._redact(f"Google Drive {operation} returned HTTP {reply.status_code}{detail}"),
            retryable=retryable,
        )

    async def _access_token(self) -> str:
        async with self._token_lock:
            now = self._clock()
            if self._token is not None and now < self._token_expires - TOKEN_REFRESH_MARGIN_S:
                return self._token
            if self.target.auth == "service_account":
                if not all(isinstance(self._account.get(name), str) for name in _ACCOUNT_FIELDS):
                    raise ArchiveError("service account key is incomplete", retryable=False)
                form = {
                    "grant_type": JWT_BEARER,
                    "assertion": service_account_assertion(
                        str(self._account["client_email"]),
                        str(self._account["private_key"]),
                        now=int(now),
                    ),
                }
            else:
                form = {
                    "grant_type": "refresh_token",
                    "client_id": self.target.client_id or "",
                    "client_secret": self.target.client_secret or "",
                    "refresh_token": self.target.refresh_token or "",
                }
            reply = await self._send(
                "POST",
                TOKEN_URL,
                headers={"content-type": "application/x-www-form-urlencoded"},
                content=urlencode(form).encode("ascii"),
            )
            self._raise_for("token exchange", reply)
            data = _json(reply, "token exchange")
            token, expires_in = data.get("access_token"), data.get("expires_in", 0)
            if not isinstance(token, str) or not token or not isinstance(expires_in, int):
                raise ArchiveError("Google token exchange returned no access token")
            self._token, self._token_expires = token, now + expires_in
            return token

    async def _api(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str],
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        sink: Callable[[bytes], None] | None = None,
    ) -> httpclient.Reply:
        """Send an authorized request, refreshing the token once on HTTP 401."""
        params = {**params, "supportsAllDrives": "true"}
        reply: httpclient.Reply | None = None
        for _attempt in range(2):
            token = await self._access_token()
            reply = await self._send(
                method,
                url,
                params=params,
                headers={"authorization": f"Bearer {token}", **(headers or {})},
                content=content,
                sink=sink,
            )
            if reply.status_code != HTTP_UNAUTHORIZED:
                break
            self._token = None
        assert reply is not None  # noqa: S101 -- the loop always runs at least once.
        return reply

    async def _children(self, parent: str, name: str, *, folder: bool) -> list[dict[str, Any]]:
        kind = "=" if folder else "!="
        params = {
            "q": (
                f"name = '{_quote_query(name)}' and '{_quote_query(parent)}' in parents "
                f"and trashed = false and mimeType {kind} '{FOLDER_MIME}'"
            ),
            "fields": f"files({FILE_FIELDS})",
            "orderBy": "createdTime",
            "pageSize": "10",
            "spaces": "drive",
            "includeItemsFromAllDrives": "true",
        }
        if self.target.shared_drive_id is not None:
            params.update(corpora="drive", driveId=self.target.shared_drive_id)
        reply = await self._api("GET", FILES_URL, params=params)
        self._raise_for("files.list", reply)
        files = _json(reply, "files.list").get("files")
        return [item for item in files if isinstance(item, dict)] if isinstance(files, list) else []

    async def _folder(self, names: list[str], *, create: bool) -> str | None:
        """Return the id of a folder path below the root, creating folders when asked."""
        parent, path = self._root, ""
        for name in names:
            path = f"{path}/{name}"
            async with self._folder_lock:
                folder_id = self._folders.get(path)
                if folder_id is None:
                    found = await self._children(parent, name, folder=True)
                    if found:
                        folder_id = str(found[0]["id"])
                    elif not create:
                        return None
                    else:
                        metadata = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}
                        reply = await self._api(
                            "POST",
                            FILES_URL,
                            params={"fields": "id"},
                            headers={"content-type": "application/json; charset=UTF-8"},
                            content=json.dumps(metadata).encode("utf-8"),
                        )
                        self._raise_for("folder create", reply)
                        folder_id = str(_json(reply, "folder create")["id"])
                    self._folders[path] = folder_id
            parent = folder_id
        return parent

    async def _find(self, key: str, *, create: bool) -> tuple[str | None, dict[str, Any] | None]:
        *folders, name = [*self._base, *key.split("/")]
        parent = await self._folder(folders, create=create)
        if parent is None:
            return None, None
        found = await self._children(parent, name, folder=False)
        return parent, found[0] if found else None

    async def put(self, key: str, body: bytes, *, content_type: str, sha256: str) -> PutResult:
        """Create the file, or upload new content to the existing file id."""
        parent, existing = await self._find(key, create=True)
        md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
        metadata: dict[str, Any] = {
            "mimeType": content_type,
            "appProperties": {"sha256": sha256, "md5": md5},
        }
        if existing is None:
            metadata.update(name=key.rsplit("/", 1)[-1], parents=[parent])
            method, url = "POST", UPLOAD_URL
        else:
            method, url = "PATCH", f"{UPLOAD_URL}/{existing['id']}"
        boundary = f"tonewatch-{secrets.token_hex(16)}"
        while boundary.encode("ascii") in body:  # pragma: no cover -- 128 random bits.
            boundary = f"tonewatch-{secrets.token_hex(16)}"
        payload = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
                json.dumps(metadata).encode("utf-8"),
                f"\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode(),
                body,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        reply = await self._api(
            method,
            url,
            params={"uploadType": "multipart", "fields": FILE_FIELDS},
            headers={"content-type": f"multipart/related; boundary={boundary}"},
            content=payload,
        )
        if reply.status_code == httpclient.HTTP_NOT_FOUND:
            # A cached folder was removed outside ToneWatch; look the path up again.
            self._folders.clear()
            raise ArchiveError(f"Google Drive parent folder for {key} is gone")
        self._raise_for("upload", reply)
        return PutResult(_json(reply, "upload").get("md5Checksum"))

    async def stat(self, key: str) -> ObjectStat | None:
        """Report size and SHA-256 from Drive's own checksums.

        ``sha256Checksum`` is used when Drive reports it. Otherwise the SHA-256 recorded
        at upload is trusted only if Drive's ``md5Checksum`` of the stored content equals
        the MD5 recorded with it, so the hash always describes the bytes Drive holds.
        """
        _parent, item = await self._find(key, create=False)
        if item is None:
            return None
        md5 = item.get("md5Checksum")
        recorded = item.get("appProperties") or {}
        sha = item.get("sha256Checksum")
        if sha is None and md5 is not None and recorded.get("md5") == md5:
            sha = recorded.get("sha256")
        return ObjectStat(size=int(item.get("size", -1)), sha256=sha, etag=md5)

    async def get(self, key: str) -> bytes | None:
        """Download one bounded file body."""
        _parent, item = await self._find(key, create=False)
        if item is None:
            return None
        reply = await self._api("GET", f"{FILES_URL}/{item['id']}", params={"alt": "media"})
        if reply.status_code == httpclient.HTTP_NOT_FOUND:
            return None
        self._raise_for("download", reply)
        return reply.content

    async def delete(self, key: str) -> None:
        """Move the file to the trash (Shared Drive content managers cannot hard-delete)."""
        _parent, item = await self._find(key, create=False)
        if item is None:
            return
        reply = await self._api(
            "PATCH",
            f"{FILES_URL}/{item['id']}",
            params={"fields": "id"},
            headers={"content-type": "application/json; charset=UTF-8"},
            content=b'{"trashed": true}',
        )
        if reply.status_code != httpclient.HTTP_NOT_FOUND:
            self._raise_for("trash", reply)

    async def probe(self) -> None:
        """Write, verify and trash a small probe file in the base folder."""
        body = b"tonewatch archive probe\n"
        digest = hashlib.sha256(body).hexdigest()
        key = f".tonewatch-probe-{secrets.token_hex(8)}"
        await self.put(key, body, content_type="text/plain", sha256=digest)
        try:
            stat = await self.stat(key)
            if stat is None or stat.size != len(body) or stat.sha256 != digest:
                raise ArchiveError("Google Drive probe file did not verify", retryable=False)
        finally:
            await self.delete(key)

    async def aclose(self) -> None:
        """Nothing to release: each request uses its own pinned client."""
