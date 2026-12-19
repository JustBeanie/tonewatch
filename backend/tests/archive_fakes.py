"""In-process WebDAV and Google Drive v3 stand-ins behind ``httpx.MockTransport``."""

import base64
import hashlib
import json
import re
import socket
from itertools import count
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

FAKE_WEBDAV_ADDRESS = "10.0.0.6"
# Never connected: MockTransport answers every request in-process.
FAKE_GOOGLE_ADDRESS = "142.250.0.1"
GOOGLE_HOSTS = frozenset({"oauth2.googleapis.com", "www.googleapis.com"})
FOLDER_MIME = "application/vnd.google-apps.folder"


def fake_archive_getaddrinfo(host: str, port: int | None, **_kwargs: object) -> list[Any]:
    """Resolve Google hosts to a public fake address and anything else to a private one."""
    address = FAKE_GOOGLE_ADDRESS if host in GOOGLE_HOSTS else FAKE_WEBDAV_ADDRESS
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 443))]


class FakeWebDav:
    """A WebDAV collection tree with the status codes real servers use."""

    def __init__(self, root: str = "/dav", *, username: str = "", password: str = "") -> None:
        self.root = root.rstrip("/")
        self.credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.collections: set[str] = {self.root}
        self.files: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail_statuses: list[int] = []
        self.corrupt_get = False

    def handler(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912 -- one branch per WebDAV method.
        """Serve PUT, MKCOL, PROPFIND, GET and DELETE."""
        path = unquote(request.url.raw_path.decode("ascii").split("?", 1)[0]).rstrip("/")
        self.requests.append((request.method, path))
        body = request.read()
        if request.headers.get("authorization") != f"Basic {self.credentials}":
            return httpx.Response(401, text="authentication required")
        if self.fail_statuses:
            return httpx.Response(self.fail_statuses.pop(0), text="unavailable")
        parent = path.rsplit("/", 1)[0]
        if request.method == "PUT":
            if path in self.collections:
                return httpx.Response(405)
            if parent not in self.collections:
                return httpx.Response(409, text="parent collection missing")
            created = path not in self.files
            self.files[path] = body
            return httpx.Response(201 if created else 204, headers={"etag": '"abc123-opaque"'})
        if request.method == "MKCOL":
            if path in self.collections or path in self.files:
                return httpx.Response(405)
            if parent not in self.collections:
                return httpx.Response(409)
            self.collections.add(path)
            return httpx.Response(201)
        if request.method == "PROPFIND":
            assert request.headers.get("depth") == "0"
            if path in self.collections:
                prop = "<d:resourcetype><d:collection/></d:resourcetype>"
            elif path in self.files:
                prop = (
                    "<d:resourcetype/><d:getcontentlength>"
                    f"{len(self.files[path])}</d:getcontentlength>"
                )
            else:
                return httpx.Response(404)
            xml = (
                '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
                f"<d:href>{path}</d:href><d:propstat><d:prop>{prop}</d:prop>"
                "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"
            )
            return httpx.Response(207, text=xml)
        if request.method == "GET":
            if path not in self.files:
                return httpx.Response(404)
            data = self.files[path]
            return httpx.Response(200, content=data[::-1] if self.corrupt_get else data)
        if request.method == "DELETE":
            if self.files.pop(path, None) is None:
                return httpx.Response(404)
            return httpx.Response(204)
        return httpx.Response(405)

    def relative(self) -> dict[str, bytes]:
        """Return stored files keyed by their path below the root."""
        return {path[len(self.root) + 1 :]: data for path, data in self.files.items()}

    def count(self, method: str) -> int:
        """Count requests of one method."""
        return sum(1 for name, _path in self.requests if name == method)


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class FakeDrive:
    """The Drive v3 and OAuth token endpoints ToneWatch calls, with a file table."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.ids = count(1)
        self.tokens = count(1)
        self.valid_tokens: set[str] = set()
        self.token_requests: list[dict[str, str]] = []
        self.jwt_claims: list[dict[str, Any]] = []
        self.public_key: rsa.RSAPublicKey | None = None
        self.refresh: tuple[str, str, str] | None = None
        self.requests: list[tuple[str, str]] = []
        self.fail_statuses: list[tuple[int, str]] = []
        self.report_sha256 = True
        self.corrupt_sha256 = False
        self.removed: set[str] = set()

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {key: values[0] for key, values in parse_qs(request.read().decode()).items()}
        self.token_requests.append(form)
        if form.get("grant_type") == "urn:ietf:params:oauth:grant-type:jwt-bearer":
            header, payload, signature = form["assertion"].split(".")
            assert self.public_key is not None
            self.public_key.verify(
                _b64url_decode(signature),
                f"{header}.{payload}".encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            assert json.loads(_b64url_decode(header)) == {"alg": "RS256", "typ": "JWT"}
            self.jwt_claims.append(json.loads(_b64url_decode(payload)))
        elif form.get("grant_type") == "refresh_token":
            got = (form.get("client_id"), form.get("client_secret"), form.get("refresh_token"))
            if got != self.refresh:
                return httpx.Response(400, json={"error": "invalid_grant"})
        else:
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        token = f"fake-access-{next(self.tokens)}"
        self.valid_tokens.add(token)
        return httpx.Response(200, json={"access_token": token, "expires_in": 3600})

    def _view(self, item: dict[str, Any]) -> dict[str, Any]:
        view = {"id": item["id"], "name": item["name"], "appProperties": item["appProperties"]}
        if item["mimeType"] != FOLDER_MIME:
            data = item["content"]
            view["size"] = str(len(data))
            view["md5Checksum"] = hashlib.md5(data, usedforsecurity=False).hexdigest()
            if self.report_sha256:
                view["sha256Checksum"] = (
                    "f" * 64 if self.corrupt_sha256 else hashlib.sha256(data).hexdigest()
                )
        return view

    def _list(self, query: str) -> httpx.Response:
        match = re.fullmatch(
            r"name = '(.*)' and '(.*)' in parents and trashed = false "
            r"and mimeType (=|!=) '" + re.escape(FOLDER_MIME) + "'",
            query,
        )
        assert match is not None, query
        name, parent, kind = (
            match.group(1).replace("\\'", "'"),
            match.group(2),
            match.group(3),
        )
        found = [
            self._view(item)
            for item in self.files.values()
            if item["name"] == name
            and parent in item["parents"]
            and not item["trashed"]
            and (item["mimeType"] == FOLDER_MIME) == (kind == "=")
        ]
        return httpx.Response(200, json={"files": found})

    def _create(self, metadata: dict[str, Any], content: bytes) -> dict[str, Any]:
        file_id = f"id{next(self.ids)}"
        self.files[file_id] = {
            "id": file_id,
            "name": metadata["name"],
            "parents": metadata["parents"],
            "mimeType": metadata["mimeType"],
            "appProperties": metadata.get("appProperties", {}),
            "content": content,
            "trashed": False,
        }
        return self.files[file_id]

    @staticmethod
    def _multipart(request: httpx.Request) -> tuple[dict[str, Any], bytes]:
        boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
        parts = request.read().split(b"--" + boundary)
        meta = parts[1].split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        media = parts[2].split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        return json.loads(meta), media

    def handler(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 -- one return per endpoint.
        """Serve the token endpoint, files.list/create/update and media download."""
        host = request.headers["host"]
        path = request.url.path
        self.requests.append((request.method, f"{host}{path}"))
        if host == "oauth2.googleapis.com" and path == "/token":
            return self._token(request)
        auth = request.headers.get("authorization", "")
        if auth.removeprefix("Bearer ") not in self.valid_tokens:
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        params = dict(request.url.params)
        assert params.get("supportsAllDrives") == "true"
        if self.fail_statuses:
            status, reason = self.fail_statuses.pop(0)
            return httpx.Response(status, json={"error": {"errors": [{"reason": reason}]}})
        file_id = path.rsplit("/", 1)[-1]
        if request.method == "GET" and path == "/drive/v3/files":
            return self._list(params["q"])
        if request.method == "POST" and path == "/drive/v3/files":
            item = self._create(json.loads(request.read()), b"")
            return httpx.Response(200, json={"id": item["id"]})
        if request.method == "POST" and path == "/upload/drive/v3/files":
            metadata, media = self._multipart(request)
            if set(metadata["parents"]) & self.removed:
                return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
            return httpx.Response(200, json=self._view(self._create(metadata, media)))
        if file_id not in self.files:
            return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
        item = self.files[file_id]
        if request.method == "PATCH" and path.startswith("/upload/"):
            metadata, media = self._multipart(request)
            item["content"] = media
            item["appProperties"] = {**item["appProperties"], **metadata["appProperties"]}
            return httpx.Response(200, json=self._view(item))
        if request.method == "PATCH":
            item["trashed"] = json.loads(request.read())["trashed"]
            return httpx.Response(200, json={"id": file_id})
        if request.method == "GET" and params.get("alt") == "media":
            return httpx.Response(200, content=item["content"])
        return httpx.Response(405)

    def remove(self, file_id: str) -> None:
        """Delete an item outside ToneWatch, as a user would in the Drive UI."""
        del self.files[file_id]
        self.removed.add(file_id)

    def live(self) -> list[dict[str, Any]]:
        """Return non-trashed files, not folders."""
        return [
            item
            for item in self.files.values()
            if item["mimeType"] != FOLDER_MIME and not item["trashed"]
        ]

    def path_of(self, item: dict[str, Any]) -> str:
        """Return a file's folder path from the root parent, joined by '/'."""
        names = [item["name"]]
        parent = item["parents"][0]
        while parent in self.files:
            names.append(self.files[parent]["name"])
            parent = self.files[parent]["parents"][0]
        return "/".join(reversed(names))
