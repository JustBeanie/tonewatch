"""Apprise target templating, fallback, SSRF policy, retry, and off-loop delivery."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket
import threading
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import apprise
import pytest
from pydantic import ValidationError

from tonewatch.alerts import apprise_policy
from tonewatch.alerts.apprise_target import (
    QUIET_LOGGERS,
    AppriseMessage,
    AppriseSender,
    check_destination,
    message_for_service,
    render_message,
    template_values,
)
from tonewatch.alerts.dispatcher import AlertDispatcher
from tonewatch.alerts.urlsafety import UnsafeURL
from tonewatch.config.models import AppConfig, AppriseTarget, ToneSet, ToneSpec
from tonewatch.events import EventBus
from tonewatch.settings import Settings

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "invented-apprise-token-7f3a"  # noqa: S105 -- invented test credential.


def target(**kwargs: Any) -> AppriseTarget:
    values: dict[str, Any] = {
        "id": "phones",
        "name": "Phones",
        "url_secrets": [f"ntfys://ntfy.example.test/{TOKEN}"],
    }
    values.update(kwargs)
    return AppriseTarget.model_validate(values)


def payload(phase: str = "pre_alert", **kwargs: object) -> dict[str, object]:
    value: dict[str, object] = {
        "call_id": "0f4c9a2e-1111-4222-8333-944455556666",
        "phase": phase,
        "tone_sets": ["station-1"],
        "tone_set_names": ["Station 1"],
        "agency": {"name": "Lakeside Fire", "short_name": "LFD"},
        "detected_at": "2026-03-04T05:06:00+00:00",
        "source_id": "county-fire",
        "test": False,
    }
    value.update(kwargs)
    return value


class Sink:
    """A minimal 127.0.0.1 HTTP receiver for Apprise json:// deliveries."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.bodies: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.server: asyncio.Server | None = None
        self.port = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.paths.append(lines[0].split(" ")[1])
        headers = {
            key.strip().casefold(): value.strip()
            for key, _, value in (line.partition(":") for line in lines[1:] if ":" in line)
        }
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        self.bodies.append(json.loads(body))
        reason = b"OK" if self.status == 200 else b"Error"
        writer.write(
            b"HTTP/1.1 %d %s\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
            % (self.status, reason)
        )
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

    def url(self, path: str = "hook") -> str:
        return f"json://127.0.0.1:{self.port}/{path}"


def loopback_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        recordings_root=tmp_path,
        zeroconf_enabled=False,
        apprise_allow_loopback=True,
    )


# A: templates per phase, missing fields, and injection attempts.


def test_apprise_templates_render_per_phase_with_safe_defaults() -> None:
    item = target(timezone="UTC")
    pre = render_message(item, payload())
    assert pre.title == "ToneWatch: LFD Station 1"
    assert pre.body == "Lakeside Fire Station 1 paged at 05:06 on county-fire."
    final = render_message(item, payload("recording_ready"))
    assert final.body == "Lakeside Fire Station 1 call from 05:06: recording ready."
    closed = render_message(item, payload("closed"))
    assert closed.body.endswith("call closed.")
    enriched = render_message(
        item,
        payload("call_enriched", type="Structure Fire", address_clean="100 Example Way"),
    )
    assert enriched.body == "Structure Fire at 100 Example Way (Lakeside Fire, 05:06)."
    drill = render_message(item, payload(drill=True))
    assert drill.title.startswith("DRILL ")
    test = render_message(item, payload(test=True))
    assert test.title.startswith("TEST ")


def test_apprise_templates_tolerate_missing_fields() -> None:
    item = target(
        pre_alert_template="{incident_type}|{incident_address}|{municipality}|{recording_link}",
        title_template="{agency} {agency_short}",
    )
    message = render_message(item, {"phase": "pre_alert", "toneset": "page"})
    assert message.body == "|||"
    assert message.title == "page page"
    assert "None" not in message.body
    values = template_values({})
    assert set(values) == apprise_policy.PLACEHOLDERS
    assert values["tone_set"] == ""


@pytest.mark.parametrize(
    "template",
    [
        "{tone_set.__class__}",
        "{tone_set.__class__.__mro__}",
        "{tone_set[0]}",
        "{tone_set!r}",
        "{tone_set:>99999}",
        "{0}",
        "{}",
        "{__import__}",
    ],
)
def test_apprise_template_injection_is_rejected(template: str) -> None:
    with pytest.raises(ValidationError, match="unsupported Apprise placeholder"):
        target(pre_alert_template=template)
    with pytest.raises(ValidationError, match="unsupported Apprise placeholder"):
        target(title_template=template)


def test_apprise_render_never_evaluates_fields_or_values() -> None:
    values = template_values(payload(source_id="{call_id} {tone_set.__class__}\x00"))
    rendered = apprise_policy.render("{tone_set.__class__} {source} {tone_set}", values)
    assert rendered == "{tone_set.__class__} {call_id} {tone_set.__class__} Station 1"
    assert "<class" not in rendered


# B: attachment versus link versus text-only fallback.


def test_apprise_attachment_link_and_text_only_fallback() -> None:
    clip = ("call.mp3", b"ID3-invented", "audio/mpeg")
    link = "https://tonewatch.example.test/api/recordings/7"
    message = AppriseMessage("t", "body", link=link, attachment=clip)
    body, attachment = message_for_service(message, attachment_support=True)
    assert body == "body"
    assert attachment is not None
    assert attachment.name == "call.mp3"
    body, attachment = message_for_service(message, attachment_support=False)
    assert (body, attachment) == (f"body\nRecording: {link}", None)
    no_link = AppriseMessage("t", "body", attachment=clip)
    assert message_for_service(no_link, attachment_support=False) == ("body", None)
    inline = AppriseMessage("t", f"listen {link}", link=link, link_in_body=True)
    assert message_for_service(inline, attachment_support=False) == (f"listen {link}", None)
    relative = render_message(target(), payload("recording_ready", recording_url="/api/r/7"))
    assert relative.link == ""


@pytest.mark.asyncio
async def test_apprise_sends_recording_as_attachment_to_supporting_service(
    tmp_path: Path,
) -> None:
    recording = tmp_path / "call.mp3"
    recording.write_bytes(b"ID3-invented-audio")
    async with Sink() as sink:
        item = target(url_secrets=[sink.url()], extra_schemes=["json"], include_audio=True)
        sender = AppriseSender(item, loopback_settings(tmp_path))
        result = await sender.send(payload("recording_ready"), local_audio_path=str(recording))
        assert result.ok, result.error
        attachments = sink.bodies[0]["attachments"]
        assert attachments[0]["filename"] == "call.mp3"
        assert base64.b64decode(attachments[0]["base64"]) == b"ID3-invented-audio"
        outside = tmp_path.parent / f"outside-{uuid4().hex}.mp3"
        outside.write_bytes(b"not-a-recording")
        try:
            sender = AppriseSender(
                item.model_copy(update={"id": "other"}),
                Settings(
                    data_dir=tmp_path,
                    recordings_root=tmp_path / "recordings",
                    zeroconf_enabled=False,
                    apprise_allow_loopback=True,
                ),
            )
            link = "https://tonewatch.example.test/api/recordings/9"
            result = await sender.send(
                payload("recording_ready", recording_url=link, call_id="other"),
                local_audio_path=str(outside),
            )
        finally:
            outside.unlink()
        assert result.ok, result.error
        assert "attachments" not in sink.bodies[1] or not sink.bodies[1]["attachments"]
        assert sink.bodies[1]["message"].endswith(f"Recording: {link}")


# D: SSRF policy for the hosts Apprise URLs reach.


def _plugin(url: str) -> Any:
    plugin = apprise.Apprise.instantiate(url)
    assert plugin is not None
    return plugin


def resolver_for(address: str) -> Any:
    def resolve(_host: str, _port: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]

    return resolve


@pytest.mark.asyncio
async def test_apprise_private_host_rejected_without_opt_in() -> None:
    plugin = _plugin("jsons://10.20.30.40/hook")
    with pytest.raises(UnsafeURL, match="blocked"):
        await check_destination(plugin, "jsons", allow_private=False)
    await check_destination(plugin, "jsons", allow_private=True)
    named = _plugin("ntfys://ntfy.internal.test/topic")
    with pytest.raises(UnsafeURL, match="blocked"):
        await check_destination(
            named, "ntfys", allow_private=False, resolver=resolver_for("192.168.1.9")
        )
    await check_destination(named, "ntfys", allow_private=False, resolver=resolver_for("1.2.3.4"))
    for url, scheme in (
        ("gotifys://gotify.internal.test/token", "gotifys"),
        ("matrixs://user:pw@matrix.internal.test/#room", "matrixs"),
    ):
        with pytest.raises(UnsafeURL, match="blocked"):
            await check_destination(
                _plugin(url), scheme, allow_private=False, resolver=resolver_for("172.16.0.4")
            )
    smtp = _plugin("mailtos://user:pw@example.test?smtp=smtp.internal.test")
    with pytest.raises(UnsafeURL, match="blocked"):
        await check_destination(
            smtp, "mailtos", allow_private=False, resolver=resolver_for("10.0.0.25")
        )


@pytest.mark.asyncio
async def test_apprise_loopback_and_metadata_hosts_blocked_even_with_private_opt_in() -> None:
    for url in ("jsons://127.0.0.1/x", "jsons://[::1]/x", "jsons://169.254.169.254/x"):
        with pytest.raises(UnsafeURL, match="blocked"):
            await check_destination(_plugin(url), "jsons", allow_private=True)
    with pytest.raises(UnsafeURL, match="blocked"):
        await check_destination(
            _plugin("jsons://rebind.example.test/x"),
            "jsons",
            allow_private=True,
            resolver=resolver_for("127.0.0.1"),
        )
    await check_destination(
        _plugin("jsons://127.0.0.1/x"), "jsons", allow_private=False, allow_loopback=True
    )


@pytest.mark.asyncio
async def test_apprise_fixed_vendor_endpoints_skip_dns_and_unresolvable_hosts_fail() -> None:
    def refuse(*_args: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        raise AssertionError

    for url, scheme in (
        ("pover://userkey@apptoken", "pover"),
        ("tgram://123456:ABCdef/987654", "tgram"),
        ("ntfys://my-topic", "ntfys"),
        ("discord://1234/abcd", "discord"),
        ("slack://T1JJ3T3L2/A1BRTD4JD/TIiajkdnlazkcOXrIdevi7FQ", "slack"),
    ):
        await check_destination(_plugin(url), scheme, allow_private=False, resolver=refuse)

    def missing(*_args: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        raise socket.gaierror

    with pytest.raises(UnsafeURL, match="resolve"):
        await check_destination(
            _plugin("jsons://missing.example.test/x"),
            "jsons",
            allow_private=False,
            resolver=missing,
        )


@pytest.mark.asyncio
async def test_apprise_opt_in_plugins_with_url_chosen_hosts_are_checked() -> None:
    """A vendor plugin whose URL picks the server must not skip the SSRF policy."""

    def refuse(*_args: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        raise AssertionError

    for url, scheme in (
        # The endpoint template is https://{host}/..., so the URL host is contacted.
        ("infobip://key@169.254.169.254/15551234567", "infobip"),
        # Self-hosted and private modes of plugins that also have a vendor endpoint.
        ("notica://169.254.169.254/token", "notica"),
        ("notifico://169.254.169.254/1234/abcdefg", "notifico"),
        ("revolt://169.254.169.254/bottoken/channel", "revolt"),
    ):
        with pytest.raises(UnsafeURL, match="blocked"):
            await check_destination(_plugin(url), scheme, allow_private=True, resolver=refuse)

    # The vendor-hosted modes of those plugins and constant endpoints still skip DNS.
    for url, scheme in (
        ("notica://token", "notica"),
        ("notifico://1234/abcdefg", "notifico"),
        ("revolt://bottoken/channel", "revolt"),
        ("signl4://secret", "signl4"),
    ):
        await check_destination(_plugin(url), scheme, allow_private=False, resolver=refuse)


def test_apprise_disallowed_scheme_rejected_unless_opted_in() -> None:
    with pytest.raises(ValidationError, match="not allowed by default") as caught:
        target(url_secrets=[f"json://hooks.example.test/{TOKEN}"])
    assert TOKEN not in str(caught.value)
    allowed = target(url_secrets=["json://hooks.example.test/x"], extra_schemes=["JSON"])
    assert allowed.extra_schemes == ["json"]
    for scheme in sorted(apprise_policy.DEFAULT_SCHEMES):
        assert apprise_policy.check_url(f"{scheme}://example.test/x") == scheme
    with pytest.raises(ValidationError, match="needs a scheme"):
        target(url_secrets=["example.test/no-scheme"])
    with pytest.raises(ValidationError, match="invalid Apprise scheme"):
        target(extra_schemes=["no spaces"])


def test_apprise_local_files_are_impossible() -> None:
    with pytest.raises(ValidationError, match="never allowed"):
        target(url_secrets=["file:///etc/passwd"], extra_schemes=["file"])
    with pytest.raises(ValidationError, match="never allowed"):
        target(url_secrets=["file:///etc/passwd"])
    for argument in ("pgppub", "pgpprv", "attach", "PGP", "+attach"):
        with pytest.raises(ValidationError, match="reads local files"):
            target(url_secrets=[f"mailtos://u:p@example.test?{argument}=/etc/passwd"])


@pytest.mark.asyncio
async def test_apprise_sender_rechecks_policy_for_unvalidated_targets(tmp_path: Path) -> None:
    unsafe = AppriseTarget.model_construct(
        **target().model_dump()
        | {"url_secrets": ["file:///etc/passwd", "mailtos://u:p@x.test?pgppub=/etc/passwd"]}
    )
    result = await AppriseSender(unsafe, loopback_settings(tmp_path)).send(payload())
    assert not result.ok
    assert result.error is not None
    assert "never allowed" in result.error
    assert "reads local files" in result.error
    placeholder = AppriseTarget.model_validate(
        target().model_dump() | {"url_secrets": "[REDACTED]"}
    )
    result = await AppriseSender(placeholder).send(payload())
    assert result.error == "no Apprise URLs configured"


@pytest.mark.asyncio
async def test_apprise_sender_blocks_loopback_without_operator_opt_in(tmp_path: Path) -> None:
    async with Sink() as sink:
        item = target(url_secrets=[sink.url(TOKEN)], extra_schemes=["json"])
        settings = Settings(data_dir=tmp_path, zeroconf_enabled=False)
        result = await AppriseSender(item, settings).send(payload())
    assert not result.ok
    assert result.error == "url 1: destination address is blocked"
    assert sink.bodies == []


# F: send test and retries.


def dispatcher_for(item: AppriseTarget, settings: Settings) -> AlertDispatcher:
    config = AppConfig(
        alert_targets=[item],
        tone_sets=[
            ToneSet(
                id="station-1",
                name="Station 1",
                sequence=[ToneSpec(freq_hz=700, min_s=0.2)],
                alert_targets=[item.id],
            )
        ],
    )

    async def no_sleep(_delay: float) -> None:
        return None

    return AlertDispatcher(config, EventBus(), settings=settings, sleep=no_sleep)


@pytest.mark.asyncio
async def test_apprise_test_target_sends_one_synthetic_message(tmp_path: Path) -> None:
    async with Sink() as sink:
        item = target(url_secrets=[sink.url()], extra_schemes=["json"], enabled=False)
        dispatcher = dispatcher_for(item, loopback_settings(tmp_path))
        result = await dispatcher.test_target("phones")
    assert result == {"ok": True, "error": None}
    assert len(sink.bodies) == 1
    assert sink.bodies[0]["title"].startswith("TEST ToneWatch:")


@pytest.mark.asyncio
async def test_apprise_retry_resends_only_failed_urls(tmp_path: Path) -> None:
    async with Sink() as good, Sink(status=500) as bad:
        item = target(url_secrets=[good.url(), bad.url()], extra_schemes=["json"])
        dispatcher = dispatcher_for(item, loopback_settings(tmp_path))
        await dispatcher.start()
        try:
            call_id = uuid4()
            await dispatcher._dispatch("phones", "pre_alert", call_id, payload(call_id=call_id))
            assert len(bad.bodies) == 5
            assert len(good.bodies) == 1
            assert dispatcher.output_health["phones"].consecutive_failures == 5
            bad.status = 200
            await dispatcher._dispatch(
                "phones", "pre_alert", call_id, payload(call_id=call_id), force=True
            )
        finally:
            await dispatcher.stop()
    assert len(bad.bodies) == 6
    assert len(good.bodies) == 1
    assert dispatcher.output_health["phones"].consecutive_failures == 0


@pytest.mark.asyncio
async def test_apprise_rate_limit_stops_retries_and_admin_alerts_route(
    tmp_path: Path,
) -> None:
    async with Sink() as sink:
        item = target(url_secrets=[sink.url()], extra_schemes=["json"], min_interval_s=3600)
        dispatcher = dispatcher_for(item, loopback_settings(tmp_path))
        await dispatcher.start()
        try:
            first, second = uuid4(), uuid4()
            await dispatcher._dispatch("phones", "pre_alert", first, payload(call_id=first))
            await dispatcher._dispatch("phones", "pre_alert", second, payload(call_id=second))
            assert len(sink.bodies) == 1
            await dispatcher.dispatch_admin(
                {"condition": "feed_unhealthy", "state": "firing", "detail": "radio down"},
                ["phones"],
            )
        finally:
            await dispatcher.stop()
    assert sink.bodies[1]["title"] == "ToneWatch admin alert"
    assert sink.bodies[1]["message"] == "feed_unhealthy: firing. radio down"


# G: Apprise never blocks the event loop.


@pytest.mark.asyncio
async def test_apprise_delivery_times_out_without_blocking_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    entered = threading.Event()

    def stuck_notify(_self: object, **_kwargs: object) -> bool:
        entered.set()
        release.wait(5)
        return True

    monkeypatch.setattr(apprise.Apprise, "notify", stuck_notify)
    item = target(url_secrets=["jsons://1.2.3.4/x"], allow_private_hosts=False, timeout_s=0.2)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    running = asyncio.create_task(ticker())
    try:
        result = await AppriseSender(item, loopback_settings(tmp_path)).send(payload())
    finally:
        running.cancel()
        release.set()
    assert entered.is_set()
    assert result.error == "url 1: jsons:// timed out"
    assert ticks >= 5


# C (unit part): sender failures never log or return the URL secrets.


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name} {record.getMessage()} {record.__dict__}")


@pytest.mark.asyncio
async def test_apprise_failures_never_log_url_secrets(tmp_path: Path) -> None:
    # A root handler stands in for ToneWatch's log ring and console handlers.
    root = logging.getLogger()
    collector = _Collect()
    previous = root.level
    root.addHandler(collector)
    root.setLevel(logging.DEBUG)
    try:
        async with Sink(status=500) as sink:
            item = target(url_secrets=[sink.url(TOKEN)], extra_schemes=["json"])
            result = await AppriseSender(item, loopback_settings(tmp_path)).send(payload())
    finally:
        root.removeHandler(collector)
        root.setLevel(previous)
    text = "\n".join(collector.lines)
    assert sink.paths == [f"/{TOKEN}"]
    assert result.error == "url 1: json:// delivery failed"
    assert "apprise delivery failed" in text
    assert TOKEN not in text
    assert not any(logging.getLogger(name).propagate for name in QUIET_LOGGERS)
