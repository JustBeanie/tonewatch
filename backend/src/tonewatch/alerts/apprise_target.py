"""Apprise delivery with plain templates, attachment fallback, and SSRF checks.

Apprise is synchronous, so plugin parsing and sending run in worker threads behind a
timeout; the event loop never waits on a slow notification service.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import apprise
from apprise.attachment.memory import AttachMemory

from tonewatch.alerts import apprise_policy
from tonewatch.alerts.urlsafety import UnsafeURL, is_blocked_address, parse_ip
from tonewatch.alerts.webhook import WebhookResult, _recording_attachment

if TYPE_CHECKING:
    from collections.abc import Callable

    from tonewatch.config.models import AppriseTarget

LOGGER = logging.getLogger("tonewatch.alerts.apprise")
PHASE_LABELS = {
    "pre_alert": "pre-alert",
    "recording_ready": "recording ready",
    "closed": "call closed",
    "call_enriched": "CAD details",
    "call_transcribed": "transcript",
}
_DELIVERED_KEYS = 512
_CLOUD_MODE_SCHEMES = frozenset({"ntfy", "ntfys"})
# Plugin modes that talk to the vendor's hosted service; None means the plugin has no
# self-hosted mode at all.
_VENDOR_MODES = frozenset({None, "cloud", "official"})


# Apprise and the HTTP stack it alone brings in log request paths and service responses,
# which carry the URL secrets, so their records never reach ToneWatch handlers.
QUIET_LOGGERS = (apprise.LOGGER_NAME, "urllib3", "requests_oauthlib", "oauthlib")


def quiet_apprise_logging() -> None:
    """Keep Apprise and its HTTP stack's log lines out of ToneWatch logs."""
    for name in QUIET_LOGGERS:
        logger = logging.getLogger(name)
        logger.propagate = False
        if not any(isinstance(handler, logging.NullHandler) for handler in logger.handlers):
            logger.addHandler(logging.NullHandler())


def _asset() -> apprise.AppriseAsset:
    asset = apprise.AppriseAsset(storage_mode="memory", secure_logging=True, allow_templates=False)
    asset.http_redirects = False
    return asset


def _local_time(value: object, zone_name: str | None) -> datetime:
    try:
        zone = ZoneInfo(zone_name or os.environ.get("TZ") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    try:
        return datetime.fromisoformat(str(value)).astimezone(zone)
    except (TypeError, ValueError):
        return datetime.now(zone)


def recording_link(payload: dict[str, object]) -> str:
    """Return an absolute recording URL, which exists only with public_base_url set."""
    url = payload.get("recording_url")
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        return url
    return ""


def template_values(payload: dict[str, object], timezone: str | None = None) -> dict[str, str]:
    """Build the fixed placeholder map from one alert payload."""
    clean = apprise_policy.clean_value
    names = payload.get("tone_set_names") or payload.get("tone_sets") or payload.get("toneset")
    tone_set = clean(names)
    agency = payload.get("agency")
    agency_name = agency.get("name") if isinstance(agency, dict) else agency
    agency_short = agency.get("short_name") if isinstance(agency, dict) else None
    when = _local_time(payload.get("detected_at"), timezone)
    phase = str(payload.get("phase", ""))
    call_id = clean(payload.get("call_id"))
    return {
        "agency": clean(agency_name) or tone_set,
        "agency_short": clean(agency_short) or clean(agency_name) or tone_set,
        "call_id": call_id,
        "call_id_short": call_id[:8],
        "cross_streets": clean(payload.get("cross_streets")),
        "date": when.strftime("%Y-%m-%d"),
        "detected_at": clean(payload.get("detected_at")),
        "incident_address": clean(payload.get("address_clean") or payload.get("cad_address")),
        "incident_id": clean(payload.get("incident_id")),
        "incident_type": clean(payload.get("type") or payload.get("cad_type")),
        "municipality": clean(payload.get("municipality")),
        "phase": PHASE_LABELS.get(phase, clean(phase)),
        "recording_link": recording_link(payload),
        "source": clean(payload.get("source_id") or payload.get("source")),
        "time": when.strftime("%H:%M"),
        "tone_set": tone_set,
        "transcript": clean(payload.get("transcript")),
    }


def body_template(target: AppriseTarget, phase: str) -> str:
    """Select the per-phase body template; recording and close share the final one."""
    if phase == "pre_alert":
        return target.pre_alert_template
    if phase == "call_enriched":
        return target.enriched_template
    if phase == "call_transcribed":
        return target.transcribed_template
    return target.final_template


@dataclass(frozen=True)
class AppriseMessage:
    """One rendered notification and its optional recording."""

    title: str
    body: str
    link: str = ""
    link_in_body: bool = False
    attachment: tuple[str, bytes, str] | None = None


def render_message(
    target: AppriseTarget,
    payload: dict[str, object],
    attachment: tuple[str, bytes, str] | None = None,
) -> AppriseMessage:
    """Render the title and the phase body from plain placeholders."""
    values = template_values(payload, target.timezone)
    template = body_template(target, str(payload.get("phase", "")))
    title = apprise_policy.render(target.title_template, values)
    if payload.get("drill"):
        title = f"DRILL {title}"
    elif payload.get("test"):
        title = f"TEST {title}"
    return AppriseMessage(
        title=title,
        body=apprise_policy.render(template, values),
        link=values["recording_link"],
        link_in_body="{recording_link}" in template,
        attachment=attachment,
    )


def message_for_service(
    message: AppriseMessage, *, attachment_support: bool
) -> tuple[str, AttachMemory | None]:
    """Attach the recording when supported, otherwise link it, otherwise send text only."""
    if message.attachment is not None and attachment_support:
        name, content, media = message.attachment
        return message.body, AttachMemory(content=content, name=name, mimetype=media)
    if message.link and not message.link_in_body:
        return f"{message.body}\nRecording: {message.link}", None
    return message.body, None


def _fixed_endpoint(plugin: Any, scheme: str) -> bool:
    """Return whether the plugin can only reach its vendor's constant HTTPS endpoint."""
    if scheme in apprise_policy.FIXED_ENDPOINT_SCHEMES:
        return True
    mode = getattr(plugin, "mode", None)
    mode_name = None if mode is None else str(mode).casefold()
    if scheme in _CLOUD_MODE_SCHEMES:
        return mode_name == "cloud"
    if scheme in apprise_policy.DEFAULT_SCHEMES:
        return False
    endpoint = getattr(type(plugin), "notify_url", None)
    if not isinstance(endpoint, str):
        return False
    parts = urlsplit(endpoint)
    # A templated host (``https://{host}/...``), a per-instance URL, or a self-hosted
    # mode means the URL chooses the server, so its host goes through the policy.
    return (
        parts.scheme == "https"
        and bool(parts.netloc)
        and "{" not in parts.netloc
        and getattr(plugin, "notify_url", endpoint) == endpoint
        and mode_name in _VENDOR_MODES
    )


def _address_allowed(address: Any, *, allow_private: bool, allow_loopback: bool) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if allow_loopback and (address.is_loopback or (mapped is not None and mapped.is_loopback)):
        return True
    return not is_blocked_address(address, block_private=not allow_private)


async def check_destination(
    plugin: Any,
    scheme: str,
    *,
    allow_private: bool,
    allow_loopback: bool = False,
    resolver: Callable[..., Any] | None = None,
) -> None:
    """Apply the outbound URL policy to the network host an Apprise plugin will contact."""
    if _fixed_endpoint(plugin, scheme):
        return
    host = getattr(plugin, "smtp_host", None) or getattr(plugin, "host", None)
    if not isinstance(host, str) or not host:
        raise UnsafeURL("Apprise URL has no destination host")
    host = host.strip("[]")
    literal = parse_ip(host)
    if literal is not None:
        addresses: list[Any] = [literal]
    else:
        lookup: Callable[..., Any] = resolver or socket.getaddrinfo
        try:
            infos = await asyncio.to_thread(lookup, host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UnsafeURL("hostname did not resolve") from exc
        addresses = [parse_ip(str(info[4][0])) for info in infos]
        addresses = [item for item in addresses if item is not None]
    if not addresses:
        raise UnsafeURL("hostname did not resolve")
    # Apprise connects on its own, so every resolved candidate must be acceptable.
    if not all(
        _address_allowed(item, allow_private=allow_private, allow_loopback=allow_loopback)
        for item in addresses
    ):
        raise UnsafeURL("destination address is blocked")


class AppriseSender:
    """Deliver one Apprise target's notifications with local rate limiting."""

    def __init__(
        self,
        target: AppriseTarget,
        settings: Any = None,
        *,
        resolver: Callable[..., Any] | None = None,
    ) -> None:
        self.target = target
        self.settings = settings
        self.resolver = resolver
        self._sent: deque[float] = deque()
        self._last_sent = float("-inf")
        self._delivered: OrderedDict[tuple[str, str], set[int]] = OrderedDict()
        quiet_apprise_logging()

    def _allowed(self, now: float) -> bool:
        while self._sent and self._sent[0] <= now - 3600:
            self._sent.popleft()
        return (
            now - self._last_sent >= self.target.min_interval_s
            and len(self._sent) < self.target.max_per_hour
        )

    async def send(
        self, payload: dict[str, object], *, local_audio_path: str | None = None
    ) -> WebhookResult:
        """Send one alert phase to every configured URL."""
        now = time.monotonic()
        if not self._allowed(now):
            return WebhookResult(False, error="rate_limited")
        attachment = None
        if self.target.include_audio and local_audio_path and self.settings is not None:
            attachment = _recording_attachment(local_audio_path, self.settings)
        message = render_message(self.target, payload, attachment)
        call_id = str(payload.get("call_id", ""))
        key = (call_id, str(payload.get("phase", ""))) if call_id not in {"", "test"} else None
        result = await self._deliver(message, key)
        if result.ok:
            self._last_sent = now
            self._sent.append(now)
        return result

    async def send_admin(self, payload: dict[str, object]) -> WebhookResult:
        """Send an operational alert; admin alerts carry their own rate limits."""
        clean = apprise_policy.clean_value
        body = f"{clean(payload.get('condition'))}: {clean(payload.get('state'))}"
        detail = clean(payload.get("detail"))
        message = AppriseMessage(
            title="ToneWatch admin alert", body=f"{body}. {detail}" if detail else body
        )
        return await self._deliver(message, None)

    async def _deliver(self, message: AppriseMessage, key: tuple[str, str] | None) -> WebhookResult:
        done = self._delivered.get(key, set()) if key is not None else set()
        pending = [(index, url) for index, url in enumerate(self.target.urls) if index not in done]
        errors = await asyncio.gather(*(self._deliver_one(url, message) for _index, url in pending))
        failures: list[str] = [] if self.target.urls else ["no Apprise URLs configured"]
        for (index, _url), error in zip(pending, errors, strict=True):
            if error is None:
                done.add(index)
            else:
                failures.append(f"url {index + 1}: {error}")
        if key is not None:
            self._delivered[key] = done
            self._delivered.move_to_end(key)
            while len(self._delivered) > _DELIVERED_KEYS:
                self._delivered.popitem(last=False)
        if failures:
            error = "; ".join(failures)[:500]
            LOGGER.warning(
                "apprise delivery failed", extra={"target_id": self.target.id, "error": error}
            )
            return WebhookResult(False, error=error)
        return WebhookResult(True, status_code=0)

    async def _deliver_one(self, url: str, message: AppriseMessage) -> str | None:
        """Return None on success or a bounded error that never contains the URL."""
        try:
            scheme = apprise_policy.check_url(url, set(self.target.extra_schemes))
        except apprise_policy.ApprisePolicyError as exc:
            return str(exc)
        asset = _asset()
        plugin = await asyncio.to_thread(apprise.Apprise.instantiate, url, asset)
        if plugin is None:
            return f"invalid {scheme}:// Apprise URL"
        plugin.redirects = False
        try:
            await check_destination(
                plugin,
                scheme,
                allow_private=self.target.allow_private_hosts,
                allow_loopback=bool(getattr(self.settings, "apprise_allow_loopback", False)),
                resolver=self.resolver,
            )
        except UnsafeURL as exc:
            return str(exc)
        body, attachment = message_for_service(
            message, attachment_support=bool(getattr(plugin, "attachment_support", False))
        )
        notifier = apprise.Apprise(asset=asset)
        notifier.add(plugin)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    notifier.notify,
                    body=body,
                    title=message.title,
                    body_format=apprise.NotifyFormat.TEXT,
                    attach=attachment,
                    interpret_escapes=False,
                ),
                self.target.timeout_s,
            )
        except TimeoutError:
            return f"{scheme}:// timed out"
        except Exception as exc:  # Apprise plugins raise many exception types.
            return f"{scheme}:// failed ({type(exc).__name__})"
        return None if result else f"{scheme}:// delivery failed"
