"""Apprise target through the real application lifespan, API, and delivery log."""

from __future__ import annotations

import asyncio
import io
import json
import wave
import zipfile
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import httpx
import numpy as np
import pytest
from sqlalchemy import select

from tonewatch.api.app import create_app
from tonewatch.config.models import (
    AppConfig,
    AppriseTarget,
    FileSource,
    RecordingPolicy,
    ToneSet,
    ToneSpec,
)
from tonewatch.config.store import ConfigStore
from tonewatch.dsp.generator import concat, silence, tone, voice_like
from tonewatch.settings import Settings
from tonewatch.storage.models import AlertAttempt, Call

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "invented-phone-topic-91c2"  # noqa: S105 -- invented test credential.
PUBLIC_BASE = "https://tonewatch.example.test"


class Sink:
    """A 127.0.0.1 HTTP receiver standing in for an Apprise json:// service."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.received = asyncio.Event()
        self.server: asyncio.Server | None = None
        self.port = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        length = next(
            int(line.split(":", 1)[1])
            for line in head.split("\r\n")
            if line.casefold().startswith("content-length:")
        )
        self.bodies.append(json.loads(await reader.readexactly(length)))
        self.received.set()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    async def __aenter__(self) -> Sink:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = cast("tuple[str, int]", self.server.sockets[0].getsockname())[1]
        return self

    async def __aexit__(self, *_args: object) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    def url(self) -> str:
        return f"json://127.0.0.1:{self.port}/{TOKEN}"


def _settings(root: Path) -> Settings:
    return Settings(
        data_dir=root,
        recordings_root=root / "recordings",
        zeroconf_enabled=False,
        public_base_url=PUBLIC_BASE,
        apprise_allow_loopback=True,
    )


def _phones(url: str, **kwargs: Any) -> AppriseTarget:
    return AppriseTarget(
        id="phones",
        name="Phones",
        url_secrets=[url],
        extra_schemes=["json"],
        final_template="{tone_set} recording: {recording_link}",
        **kwargs,
    )


def _write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())


async def _wait_for_rows(app: Any, phases: set[str]) -> list[AlertAttempt]:
    async with asyncio.timeout(15):
        while True:
            async with app.state.session_factory() as session:
                rows = list((await session.scalars(select(AlertAttempt))).all())
            if {row.phase for row in rows if row.ok} >= phases:
                return rows
            await asyncio.sleep(0.05)


# E: real lifespan, real pipeline, Apprise json:// to a local sink, delivery-log rows.


@pytest.mark.asyncio
async def test_apprise_delivers_real_call_through_lifespan_and_logs_attempts(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "page.wav"
    page = concat(tone(700, 0.35, 0.5), silence(0.1), tone(1200, 0.35, 0.5))
    _write_wav(source_path, concat(silence(0.5), page, voice_like(1)))
    async with Sink() as sink:
        config = AppConfig(
            tone_sets=[
                ToneSet(
                    id="page",
                    name="Page",
                    sequence=[ToneSpec(freq_hz=700, min_s=0.2), ToneSpec(freq_hz=1200, min_s=0.2)],
                    cooldown_s=0,
                    alert_targets=["phones"],
                    record=RecordingPolicy(
                        pre_roll_s=0.3, post_s=2, silence_stop_s=8, max_s=12, formats=["mp3"]
                    ),
                )
            ],
            sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
            alert_targets=[_phones(sink.url())],
        )
        ConfigStore(tmp_path).save(config)
        app = create_app(_settings(tmp_path))
        async with app.router.lifespan_context(app):
            await app.state.supervisor.wait()
            await app.state.supervisor.persistence.drain()
            rows = await _wait_for_rows(app, {"pre_alert", "recording_ready"})
    phases = {row.phase for row in rows if row.target_id == "phones" and row.ok}
    assert phases >= {"pre_alert", "recording_ready"}
    pre = next(body for body in sink.bodies if "paged at" in body["message"])
    assert pre["title"] == "ToneWatch: Page Page"
    assert pre["message"].startswith("Page Page paged at ")
    final = next(body for body in sink.bodies if "recording:" in body["message"])
    assert final["message"].startswith(f"Page recording: {PUBLIC_BASE}/api/recordings/")


# C and F: masking, round trips, export, support bundle, send test, and retry via the API.


@pytest.mark.asyncio
async def test_apprise_urls_are_write_only_and_survive_get_put_round_trips(
    tmp_path: Path,
) -> None:
    async with Sink() as sink:
        app = create_app(_settings(tmp_path))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            headers = {"Authorization": f"Bearer {app.state.auth.token}"}
            body = _phones(sink.url()).model_dump(mode="json")
            created = await client.post("/api/alert-targets", headers=headers, json=body)
            assert created.status_code == 201
            assert created.json()["url_secrets"] == "[REDACTED]"
            listed = await client.get("/api/alert-targets", headers=headers)
            config = await client.get("/api/config", headers=headers)
            exported = await client.get("/api/admin/config/export?format=json", headers=headers)
            for text in (created.text, listed.text, config.text, exported.text):
                assert TOKEN not in text
            assert config.json()["alert_targets"][0]["url_secrets"] == "[REDACTED]"

            replaced = await client.put("/api/config", headers=headers, json=config.json())
            assert replaced.status_code == 200, replaced.text
            assert app.state.config.alert_targets[0].url_secrets == [sink.url()]
            fetched = (await client.get("/api/alert-targets/phones", headers=headers)).json()
            renamed = await client.put(
                "/api/alert-targets/phones", headers=headers, json=fetched | {"name": "Pagers"}
            )
            assert renamed.status_code == 200
            assert app.state.config.alert_targets[0].url_secrets == [sink.url()]
            rejected = await client.put(
                "/api/alert-targets/phones",
                headers=headers,
                json=fetched | {"title_template": "{tone_set.__class__}"},
            )
            assert rejected.status_code == 422
            assert TOKEN not in rejected.text
            bad_config = config.json()
            bad_config["alert_targets"][0]["title_template"] = "{x.__init__}"
            rejected = await client.put("/api/config", headers=headers, json=bad_config)
            assert rejected.status_code == 422
            assert TOKEN not in rejected.text

    assert sink.bodies == []


@pytest.mark.asyncio
async def test_apprise_send_test_retry_and_support_bundle_through_real_app(
    tmp_path: Path,
) -> None:
    async with Sink() as sink:
        ConfigStore(tmp_path).save(AppConfig(alert_targets=[_phones(sink.url())]))
        app = create_app(_settings(tmp_path))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            headers = {"Authorization": f"Bearer {app.state.auth.token}"}
            tested = await client.post("/api/alert-targets/phones/test", headers=headers)
            assert tested.json() == {"ok": True, "error": None}
            assert sink.bodies[-1]["title"].startswith("TEST ")

            call_id = uuid4()
            async with app.state.session_factory() as session:
                session.add(Call(id=call_id, source_id="radio", started_at=datetime.now(UTC)))
                failed = AlertAttempt(
                    call_id=call_id,
                    target_id="phones",
                    phase="pre_alert",
                    attempt_no=1,
                    ok=False,
                    error="invented earlier failure",
                    created_at=datetime.now(UTC),
                )
                session.add(failed)
                await session.commit()
                failed_id = failed.id
            retried = await client.post(
                f"/api/admin/alert-attempts/{failed_id}/retry", headers=headers
            )
            assert retried.json() == {"ok": True, "error": None, "target_id": "phones"}
            async with app.state.session_factory() as session:
                rows = list(
                    (
                        await session.scalars(
                            select(AlertAttempt).where(AlertAttempt.retry.is_(True))
                        )
                    ).all()
                )
            assert [(row.target_id, row.ok, row.attempt_no) for row in rows] == [
                ("phones", True, 2)
            ]

            bundle = await client.post("/api/admin/support-bundle", headers=headers)
            assert bundle.status_code == 200
            with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
                content = b"".join(archive.read(name) for name in archive.namelist())
            assert TOKEN.encode() not in content
            logs = await client.get("/api/admin/logs?level=DEBUG&limit=500", headers=headers)
            assert TOKEN not in logs.text
    assert len(sink.bodies) == 2
