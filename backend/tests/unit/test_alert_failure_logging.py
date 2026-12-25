"""An alert failure is logged once, without its message, and doesn't stop other alerts."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import uuid4

import pytest
from pydantic import AnyUrl

from tonewatch.alerts.dispatcher import AlertDispatcher
from tonewatch.alerts.mqtt import MqttPublisher
from tonewatch.config.models import AppConfig, MqttTarget, WebhookTarget
from tonewatch.events import CallClosed, EventBus
from tonewatch.settings import Settings

PRIVATE = "12 Fictional Avenue"


def _failures(caplog: pytest.LogCaptureFixture, message: str) -> list[Any]:
    return [record for record in caplog.records if record.getMessage() == message]


@pytest.mark.asyncio
async def test_failed_event_is_logged_and_the_next_event_still_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bus = EventBus()
    dispatcher = AlertDispatcher(AppConfig(), bus, settings=Settings())
    handled = asyncio.Event()
    calls = 0

    async def handle(_event: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(PRIVATE)
        handled.set()

    monkeypatch.setattr(dispatcher, "handle", handle)
    call_id = uuid4()
    await dispatcher.start()
    try:
        with caplog.at_level(logging.ERROR, logger="tonewatch.alerts"):
            bus.publish(CallClosed(call_id=call_id, status="closed"))
            bus.publish(CallClosed(call_id=call_id, status="closed"))
            await asyncio.wait_for(handled.wait(), 5)
    finally:
        await dispatcher.stop()

    records = _failures(caplog, "alert operation failed")
    assert [(item.operation, item.error_type) for item in records] == [
        ("handle_event", "RuntimeError")
    ]
    assert PRIVATE not in str(records[0].__dict__)


@pytest.mark.asyncio
async def test_failed_target_is_logged_and_the_other_targets_still_send(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    targets = [
        WebhookTarget(id=name, name=name, url=AnyUrl("https://example.com"))
        for name in ("broken", "working")
    ]
    dispatcher = AlertDispatcher(
        AppConfig(alert_targets=list(targets)), EventBus(), settings=Settings()
    )
    sent: list[str] = []

    async def send_one(target_id: str, _payload: dict[str, object]) -> None:
        if target_id == "broken":
            raise RuntimeError(PRIVATE)
        sent.append(target_id)

    monkeypatch.setattr(dispatcher, "_dispatch_admin_one", send_one)
    with caplog.at_level(logging.ERROR, logger="tonewatch.alerts"):
        await dispatcher.dispatch_admin({}, {"broken", "working"})

    assert sent == ["working"]
    records = _failures(caplog, "alert operation failed")
    assert [item.operation for item in records] == ["dispatch_admin"]
    assert PRIVATE not in str(records[0].__dict__)


@pytest.mark.asyncio
async def test_mqtt_connection_cause_is_logged_once_until_it_changes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    publisher = MqttPublisher(MqttTarget(id="broker", name="Broker", host="127.0.0.1"), "test")
    stop = asyncio.Event()
    errors = [OSError("refused"), OSError("refused"), OSError("mqtt://user:hunter2@host failed")]

    async def connect(_stop: object) -> None:
        raise errors.pop(0)

    async def backoff(_delay: float, _stop: object) -> None:
        if not errors:
            stop.set()

    monkeypatch.setattr(publisher, "_connect_once", connect)
    monkeypatch.setattr(publisher, "_backoff", backoff)
    with caplog.at_level(logging.WARNING, logger="tonewatch.alerts.mqtt"):
        await publisher._run_client(stop)

    records = _failures(caplog, "mqtt connection failed")
    assert [item.reason for item in records] == ["refused", "mqtt://[redacted]@host failed"]
    assert all(item.target_id == "broker" for item in records)
