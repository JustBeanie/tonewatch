"""Pure alert routing: the tone set x target matrix and per-tone-set quiet hours.

Nothing here sends, records or detects anything. The dispatcher asks ``plan`` which
targets one call phase goes to, and the replay tool asks the same question for a draft.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from tonewatch.config.models import (
    ALL_WEEKDAYS,
    AlertTarget,
    AppConfig,
    MeshtasticTarget,
    QuietWindow,
    RoutePhase,
    RoutingCell,
    ToneSet,
)

DeliveryMode = Literal["normal", "downgrade"]
ROUTE_PHASES: tuple[RoutePhase, ...] = ("pre_alert", "final", "enriched")
# Recording ready and call closed are both the "final" stage of a call.
PHASE_GROUPS: dict[str, RoutePhase] = {
    "pre_alert": "pre_alert",
    "recording_ready": "final",
    "closed": "final",
    "call_enriched": "enriched",
    # A transcript is a late follow-up to the call, like CAD enrichment.
    "call_transcribed": "enriched",
}


@dataclass(frozen=True, slots=True)
class Delivery:
    """One target that a call phase goes to, and how."""

    target_id: str
    mode: DeliveryMode
    tone_set: str
    reason: Literal["matrix", "quiet_route"]
    window: QuietWindow | None = None


def target_phases(target: AlertTarget) -> list[str]:
    """Return the call phases a target itself subscribes to."""
    return list(target.phases if isinstance(target, MeshtasticTarget) else target.events)


def subscribed_phases(target: AlertTarget) -> list[RoutePhase]:
    subscribed = {PHASE_GROUPS[item] for item in target_phases(target) if item in PHASE_GROUPS}
    return [phase for phase in ROUTE_PHASES if phase in subscribed]


def legacy_matrix(config: AppConfig) -> list[RoutingCell]:
    """Express each tone set's ``alert_targets`` list, today's routing, as matrix cells."""
    targets = {item.id: item for item in config.alert_targets}
    cells: list[RoutingCell] = []
    for toneset in config.tone_sets:
        for target_id in dict.fromkeys(toneset.alert_targets):
            phases = subscribed_phases(targets[target_id])
            if phases:
                cells.append(RoutingCell(tone_set=toneset.id, target=target_id, phases=phases))
    return cells


def effective_matrix(config: AppConfig) -> list[RoutingCell]:
    """Return the explicit matrix, or the legacy routing when none is configured."""
    matrix = config.routing.matrix
    return list(matrix) if matrix is not None else legacy_matrix(config)


def materialize(config: AppConfig) -> AppConfig:
    """Migrate a config without a matrix to one whose matrix is today's routing."""
    if config.routing.matrix is not None:
        return config
    routing = config.routing.model_copy(update={"matrix": legacy_matrix(config)})
    return AppConfig.model_validate({**config.model_dump(), "routing": routing.model_dump()})


def _zone(toneset: ToneSet, config: AppConfig) -> ZoneInfo | None:
    name = toneset.timezone or config.routing.timezone
    return ZoneInfo(name) if name is not None else None


def _parse(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def window_active(window: QuietWindow, local: datetime) -> bool:
    """Test one window against a local wall-clock time.

    Windows use wall-clock time, so a window that starts inside a skipped spring-forward
    hour begins at the first real instant after it, and a repeated fall-back hour matches
    twice. A window that crosses midnight belongs to the day it starts on.
    """
    start, end, now = _parse(window.start), _parse(window.end), local.time()
    today = ALL_WEEKDAYS[local.weekday()]
    if start < end:
        return today in window.days and start <= now < end
    yesterday = ALL_WEEKDAYS[(local - timedelta(days=1)).weekday()]
    return (today in window.days and now >= start) or (yesterday in window.days and now < end)


def active_window(toneset: ToneSet, config: AppConfig, at: datetime) -> QuietWindow | None:
    """Return the first quiet window of a tone set that covers ``at``, if any."""
    if not toneset.quiet_hours:
        return None
    zone = _zone(toneset, config)
    local = at.astimezone(zone) if zone is not None else at.astimezone()
    return next((item for item in toneset.quiet_hours if window_active(item, local)), None)


def _row_targets(matrix: list[RoutingCell], toneset: ToneSet, group: RoutePhase) -> list[str]:
    return list(
        dict.fromkeys(
            cell.target
            for cell in matrix
            if group in cell.phases
            and (
                cell.tone_set == toneset.id
                or (cell.agency is not None and cell.agency == toneset.agency_id)
            )
        )
    )


def plan(
    config: AppConfig, tone_set_ids: list[str], phase: str, at: datetime
) -> dict[str, Delivery]:
    """Return the targets one call phase goes to, keyed by target id.

    Each tone set in the call is routed on its own, then the results are merged; a
    target that one tone set sends normally is never downgraded by another. A target
    only receives phases it subscribes to and only while it is enabled.
    """
    group = PHASE_GROUPS.get(phase)
    if group is None:
        return {}
    targets = {item.id: item for item in config.alert_targets}
    tonesets = {item.id: item for item in config.tone_sets}
    matrix = effective_matrix(config)
    result: dict[str, Delivery] = {}
    for toneset_id in dict.fromkeys(tone_set_ids):
        toneset = tonesets.get(toneset_id)
        if toneset is None:
            continue
        row = _row_targets(matrix, toneset, group)
        if not row:
            continue
        window = active_window(toneset, config, at)
        chosen: list[Delivery]
        if window is None:
            chosen = [Delivery(item, "normal", toneset.id, "matrix") for item in row]
        elif window.action == "suppress":
            chosen = []
        elif window.action == "downgrade":
            chosen = [Delivery(item, "downgrade", toneset.id, "matrix", window) for item in row]
        else:
            chosen = [
                Delivery(item, "normal", toneset.id, "quiet_route", window)
                for item in dict.fromkeys(window.route_targets)
            ]
        for delivery in chosen:
            target = targets.get(delivery.target_id)
            if target is None or not target.enabled or phase not in target_phases(target):
                continue
            current = result.get(delivery.target_id)
            if current is None or (current.mode == "downgrade" and delivery.mode == "normal"):
                result[delivery.target_id] = delivery
    return result
