"""Call transcription through the real application lifespan and HTTP API."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from sqlalchemy import select
from test_app_wiring import _page, _seed_config, _settings, _tone_set, _write_wav

from fake_wyoming import TRANSCRIPT, FakeWyoming, fake_getaddrinfo
from tonewatch.api.app import create_app
from tonewatch.config.models import AppConfig, FileSource, TranscriptionConfig
from tonewatch.config.store import ConfigStore
from tonewatch.dsp.generator import concat, silence, voice_like
from tonewatch.storage.models import Call, Recording
from tonewatch.transcribe.audio import SAMPLE_RATE, decode_voice
from tonewatch.transcribe.service import TranscriptionService

API_KEY = "sk-invented-transcription-key-0002"


def _transcription(**changes: Any) -> TranscriptionConfig:
    return TranscriptionConfig.model_validate(
        {
            "enabled": True,
            "allow_private_hosts": True,
            "wyoming": {"host": "whisper.example.test", "port": 10300},
            **changes,
        }
    )


def _app_config(source_path: Path, **changes: Any) -> AppConfig:
    return AppConfig(
        tone_sets=[_tone_set(post_s=1.5)],
        sources=[FileSource(id="radio", name="Radio", path=str(source_path), realtime=False)],
        transcription=_transcription(**changes),
    )


def _headers(root: Path) -> dict[str, str]:
    token = (root / "api_token").read_text(encoding="ascii").strip()
    return {"Authorization": f"Bearer {token}"}


async def _wait_for_transcript(app: Any) -> Call:
    async with asyncio.timeout(30):
        while True:
            async with app.state.session_factory() as session:
                call = await session.scalar(select(Call).where(Call.transcript_text.is_not(None)))
            if call is not None:
                return call
            await asyncio.sleep(0.05)


def _tone_ratio(pcm: np.ndarray, freq_hz: float) -> float:
    spectrum = np.abs(np.fft.rfft(pcm.astype(np.float64)))
    index = round(freq_hz * pcm.size / SAMPLE_RATE)
    return float(spectrum[index - 3 : index + 4].sum() / max(spectrum.sum(), 1e-9))


def _use_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeWyoming) -> None:
    monkeypatch.setattr(TranscriptionService, "resolver", staticmethod(fake_getaddrinfo))
    monkeypatch.setattr(TranscriptionService, "wyoming_connect", staticmethod(fake.connect))


# J: the real lifespan builds the service and transcribes a call via the fake server.
# F: the transcript is stored, returned by the call API and searchable.
@pytest.mark.asyncio
async def test_j_lifespan_transcribes_stores_and_searches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(2.0)))
    _seed_config(tmp_path, _app_config(source_path))
    async with FakeWyoming() as fake:
        _use_fake(monkeypatch, fake)
        app = create_app(_settings(tmp_path))
        async with app.router.lifespan_context(app):
            assert app.state.supervisor.transcription.running
            await app.state.supervisor.wait()
            call = await _wait_for_transcript(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                headers = _headers(tmp_path)
                detail = (await client.get(f"/api/calls/{call.id}", headers=headers)).json()
                found = await client.get("/api/calls?q=example%20LANE", headers=headers)
                missed = await client.get("/api/calls?q=Example%25Lane", headers=headers)
                listing = await client.get("/api/calls", headers=headers)
                logs = await client.get("/api/admin/logs?limit=500", headers=headers)
    assert fake.types[:2] == ["transcribe", "audio-start"] and fake.types[-1] == "audio-stop"
    assert detail["transcript"]["text"] == TRANSCRIPT
    assert detail["transcript"]["engine"] == "wyoming"
    assert detail["transcript"]["language"] == "en"
    assert [item["id"] for item in found.json()["items"]] == [str(call.id)]
    assert missed.json()["items"] == []
    assert listing.json()["items"][0]["has_transcript"] is True
    assert logs.status_code == 200 and "call transcribed" in logs.text
    assert TRANSCRIPT not in logs.text and "Example Lane" not in logs.text


# C: only the voice after the tone burst is sent, as 16 kHz mono 16-bit PCM.
@pytest.mark.asyncio
async def test_c_lifespan_sends_only_the_voice_after_the_tones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, concat(silence(0.5), _page(), voice_like(2.0)))
    _seed_config(tmp_path, _app_config(source_path))
    async with FakeWyoming() as fake:
        _use_fake(monkeypatch, fake)
        app = create_app(_settings(tmp_path))
        async with app.router.lifespan_context(app):
            await app.state.supervisor.wait()
            call = await _wait_for_transcript(app)
            async with app.state.session_factory() as session:
                recording = await session.scalar(
                    select(Recording).where(Recording.call_id == call.id)
                )
    assert recording is not None
    sent = np.frombuffer(fake.audio, dtype="<i2")
    full = decode_voice(Path(recording.path), offset_s=0.0, max_s=600)
    head = SAMPLE_RATE * 3 // 10
    # The recording's pre-roll still holds the tail of the first tone; what is sent does not.
    assert _tone_ratio(full[:head], 700) > 0.2
    assert _tone_ratio(sent[:head], 700) < 0.05
    assert _tone_ratio(sent[:head], 1200) < 0.05
    assert 0 < full.size - sent.size < SAMPLE_RATE * 0.6
    assert float(np.sqrt(np.mean(np.square(sent[:head].astype(np.float64))))) > 300


# I: the API key is write-only through the real configuration API.
@pytest.mark.asyncio
async def test_i_lifespan_api_key_is_masked_and_round_trips(tmp_path: Path) -> None:
    source_path = tmp_path / "input.wav"
    _write_wav(source_path, silence(0.5))
    _seed_config(
        tmp_path,
        _app_config(
            source_path,
            engine="openai",
            openai={"base_url": "https://stt.example.test", "api_key": API_KEY},
        ),
    )
    app = create_app(_settings(tmp_path))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        headers = _headers(tmp_path)
        got = await client.get("/api/config", headers=headers)
        assert got.status_code == 200 and API_KEY not in got.text
        section = got.json()["transcription"]
        assert section["openai"]["api_key"] == "[REDACTED]"
        assert section["enabled"] is True and section["engine"] == "openai"
        put = await client.put("/api/config", headers=headers, json=got.json())
        assert put.status_code == 200, put.text
        assert ConfigStore(tmp_path).load().transcription.openai.api_key == API_KEY
        assert app.state.supervisor.transcription.settings.openai.api_key == API_KEY
        exported = await client.get("/api/admin/config/export?format=json", headers=headers)
        logs = await client.get("/api/admin/logs?limit=500", headers=headers)
    assert API_KEY not in exported.text and API_KEY not in logs.text
