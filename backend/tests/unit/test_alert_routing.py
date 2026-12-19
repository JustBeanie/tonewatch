"""Quiet hours and the tone set x target routing matrix."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import AnyUrl, ValidationError

from tonewatch.alerts.dispatcher import AlertDispatcher
from tonewatch.alerts.routing import (
    PHASE_GROUPS,
    active_window,
    effective_matrix,
    legacy_matrix,
    materialize,
    plan,
    target_phases,
    window_active,
)
from tonewatch.alerts.webhook import WebhookResult
from tonewatch.config.models import (
    Agency,
    AgencyLocation,
    AlertTarget,
    AppConfig,
    AppriseTarget,
    MeshtasticTarget,
    MqttTarget,
    QuietWindow,
    RoutingCell,
    RoutingConfig,
    ScriptTarget,
    ToneSet,
    ToneSpec,
    WebhookTarget,
)
from tonewatch.config.store import ConfigStore, replace_config
from tonewatch.events import CallClosed, EventBus, RecordingReady, RecordingStored, ToneDetected
from tonewatch.settings import Settings

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "config"
CHICAGO = ZoneInfo("America/Chicago")
CALL_PHASES = tuple(PHASE_GROUPS)


def _window(start: str, end: str, action: str = "suppress", **changes: Any) -> QuietWindow:
    return QuietWindow.model_validate({"start": start, "end": end, "action": action, **changes})


def _tone_set(
    identifier: str = "page", *, targets: list[str] | None = None, **changes: Any
) -> ToneSet:
    return ToneSet.model_validate(
        {
            "id": identifier,
            "name": identifier.title(),
            "sequence": [ToneSpec(freq_hz=1000, min_s=1).model_dump()],
            "alert_targets": targets or [],
            **changes,
        }
    )


def _all_targets() -> list[AlertTarget]:
    phases: list[Any] = ["pre_alert", "recording_ready", "closed", "call_enriched"]
    return [
        MqttTarget(id="broker", name="Broker", host="broker.example.test", events=phases),
        MeshtasticTarget(
            id="mesh",
            name="Mesh",
            host="127.0.0.1",
            gateway_node_id="!0a1b2c3d",
            channel_index=2,
            coalesce_s=0,
            phases=phases,
        ),
        AppriseTarget(
            id="phones",
            name="Phones",
            url_secrets=["ntfys://ntfy.example.test/invented-topic"],
            include_audio=True,
            events=phases,
        ),
        WebhookTarget(
            id="hook",
            name="Hook",
            url=AnyUrl("https://hooks.example.test/page"),
            include_audio=True,
            events=phases,
        ),
        ScriptTarget(id="script", name="Script", executable="notify", enabled=True, events=phases),
        WebhookTarget(id="pager", name="Pager", url=AnyUrl("https://pager.example.test/")),
    ]


def _local(month: int, day: int, hour: int, minute: int, fold: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=CHICAGO, fold=fold)


def _minutes(start: datetime, end: datetime) -> list[datetime]:
    count = int((end - start).total_seconds() // 60)
    return [start + timedelta(minutes=index) for index in range(count)]


def _active(window: QuietWindow, instant: datetime) -> bool:
    return window_active(window, instant.astimezone(CHICAGO))


# A: DST boundaries in a US zone, windows crossing midnight, and day-of-week edges.
def test_quiet_hours_spring_forward_missing_hour() -> None:
    day = datetime(2026, 3, 8, 6, 0, tzinfo=UTC)  # 00:00 CST, the night clocks jump to 03:00
    instants = _minutes(day, day + timedelta(hours=4))
    inside_gap = _window("02:00", "02:30", days=["sun"])
    assert not any(_active(inside_gap, instant) for instant in instants)
    straddling = _window("02:30", "04:00", days=["sun"])
    active = [instant for instant in instants if _active(straddling, instant)]
    # 03:00 CDT is the first real instant after 02:30; the window lasts one real hour.
    assert active[0] == datetime(2026, 3, 8, 8, 0, tzinfo=UTC)
    assert len(active) == 60
    assert not _active(straddling, datetime(2026, 3, 8, 7, 59, tzinfo=UTC))


def test_quiet_hours_fall_back_repeated_hour() -> None:
    window = _window("01:00", "02:00", days=["sun"])
    first = _local(11, 1, 1, 30, fold=0)
    second = _local(11, 1, 1, 30, fold=1)
    assert second.astimezone(UTC) - first.astimezone(UTC) == timedelta(hours=1)
    assert _active(window, first) and _active(window, second)
    start = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)  # 00:00 CDT
    active = [m for m in _minutes(start, start + timedelta(hours=4)) if _active(window, m)]
    # The repeated wall-clock hour is covered twice: two real hours.
    assert len(active) == 120
    assert active[0] == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
    assert active[-1] == datetime(2026, 11, 1, 7, 59, tzinfo=UTC)


def test_quiet_hours_cross_midnight_and_day_edges() -> None:
    overnight = _window("22:00", "06:00", days=["fri"])
    assert not _active(overnight, _local(12, 18, 21, 59))  # Friday
    assert _active(overnight, _local(12, 18, 22, 0))
    assert _active(overnight, _local(12, 19, 5, 59))  # Saturday morning
    assert not _active(overnight, _local(12, 19, 6, 0))
    assert not _active(overnight, _local(12, 18, 2, 0))  # Thursday's night
    assert not _active(overnight, _local(12, 19, 22, 0))  # Saturday evening
    whole_monday = _window("00:00", "00:00", days=["mon"])
    assert not _active(whole_monday, _local(12, 20, 23, 59))  # Sunday
    assert _active(whole_monday, _local(12, 21, 0, 0))
    assert _active(whole_monday, _local(12, 21, 23, 59))
    assert not _active(whole_monday, _local(12, 22, 0, 0))  # Tuesday
    weekend = _window("08:00", "17:00", days=["sat", "sun"])
    assert _active(weekend, _local(12, 20, 8, 0))
    assert not _active(weekend, _local(12, 20, 17, 0))
    assert not _active(weekend, _local(12, 21, 12, 0))
    # An overnight window on the spring-forward night still ends at 06:00 local.
    dst_night = _window("22:00", "06:00", days=["sat"])
    assert _active(dst_night, _local(3, 8, 5, 59))
    assert not _active(dst_night, _local(3, 8, 6, 0))


def test_quiet_hours_timezone_precedence_and_validation() -> None:
    at = datetime(2026, 12, 18, 4, 0, tzinfo=UTC)  # 22:00 Chicago, 23:00 New York
    window = _window("22:30", "23:30")
    chicago = _tone_set(quiet_hours=[window.model_dump()], timezone="America/Chicago")
    default_zone = _tone_set(quiet_hours=[window.model_dump()])
    config = AppConfig(tone_sets=[default_zone], routing=RoutingConfig(timezone="America/New_York"))
    assert active_window(chicago, config, at) is None
    assert active_window(default_zone, config, at) == window
    assert active_window(_tone_set(), config, at) is None
    with pytest.raises(ValidationError, match="IANA"):
        _tone_set(timezone="Mars/Olympus")
    with pytest.raises(ValidationError, match="IANA"):
        RoutingConfig(timezone="not a zone")
    with pytest.raises(ValidationError, match="route_targets"):
        _window("01:00", "02:00", "route")
    with pytest.raises(ValidationError, match="route_targets"):
        _window("01:00", "02:00", "suppress", route_targets=["hook"])
    with pytest.raises(ValidationError, match="unique"):
        _window("01:00", "02:00", days=["mon", "mon"])
    with pytest.raises(ValidationError):
        _window("24:00", "02:00")


def _dispatcher(config: AppConfig) -> tuple[AlertDispatcher, list[tuple[str, dict[str, Any], Any]]]:
    sent: list[tuple[str, dict[str, Any], Any]] = []

    async def no_sleep(_delay: float) -> None:
        return None

    dispatcher = AlertDispatcher(config, EventBus(), settings=Settings(), sleep=no_sleep)

    async def send(
        target: AlertTarget, payload: dict[str, Any], *, local_audio_path: str | None = None
    ) -> WebhookResult:
        sent.append((target.id, dict(payload), local_audio_path))
        return WebhookResult(True, status_code=0)

    # Capture every target type uniformly at the sender boundary.
    vars(dispatcher)["_send"] = send
    return dispatcher, sent


async def _run_call(dispatcher: AlertDispatcher, toneset: str, at: datetime, **flags: Any) -> None:
    call_id = uuid4()
    await dispatcher.handle(ToneDetected(call_id, toneset, at, "radio", **flags))
    pending = tuple(dispatcher._coalescing.values())
    await asyncio.gather(*pending)
    await dispatcher.handle(RecordingReady(call_id, "/recordings/call.mp3", "mp3", "radio"))
    await dispatcher.handle(RecordingStored(call_id, 7, "mp3", "radio", **flags))
    await dispatcher.handle(CallClosed(call_id, "closed", "radio", **flags))


QUIET_AT = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)  # 02:00 Saturday in Chicago
LOUD_AT = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)  # 12:00 Saturday in Chicago
TYPES = ["broker", "mesh", "phones", "hook", "script"]


def _quiet_config(window: QuietWindow) -> AppConfig:
    return AppConfig(
        tone_sets=[
            _tone_set(
                targets=TYPES,
                quiet_hours=[window.model_dump()],
                timezone="America/Chicago",
            )
        ],
        alert_targets=_all_targets(),
    )


# B: suppress, downgrade and route actions per target type, including Apprise and Meshtastic.
def test_quiet_suppress_sends_nothing_to_any_target_type() -> None:
    async def run() -> None:
        dispatcher, sent = _dispatcher(_quiet_config(_window("00:00", "06:00")))
        await _run_call(dispatcher, "page", QUIET_AT)
        assert sent == []
        await _run_call(dispatcher, "page", LOUD_AT)
        assert {item[0] for item in sent} == set(TYPES)

    asyncio.run(run())


def test_quiet_downgrade_drops_audio_and_flags_every_target_type() -> None:
    async def run() -> None:
        dispatcher, sent = _dispatcher(_quiet_config(_window("00:00", "06:00", "downgrade")))
        await _run_call(dispatcher, "page", QUIET_AT)
        assert {item[0] for item in sent} == set(TYPES)
        assert all(payload["downgraded"] is True for _id, payload, _audio in sent)
        assert all(audio is None for _id, _payload, audio in sent)
        mesh = [payload for target, payload, _audio in sent if target == "mesh"]
        assert mesh[0]["phase"] == "pre_alert" and mesh[0]["downgraded"] is True
        sent.clear()
        await _run_call(dispatcher, "page", LOUD_AT)
        assert all("downgraded" not in payload for _id, payload, _audio in sent)
        audio = {target: path for target, payload, path in sent if payload["phase"] == "closed"}
        assert audio["hook"] == audio["phones"] == audio["script"] == "/recordings/call.mp3"

    asyncio.run(run())


def test_quiet_route_replaces_targets_per_type() -> None:
    async def run() -> None:
        window = _window("00:00", "06:00", "route", route_targets=["pager", "mesh"])
        dispatcher, sent = _dispatcher(_quiet_config(window))
        await _run_call(dispatcher, "page", QUIET_AT)
        assert {item[0] for item in sent} == {"pager", "mesh"}
        pager_phases = [payload["phase"] for target, payload, _ in sent if target == "pager"]
        # The pager keeps its own event list: it never subscribed to call_enriched.
        assert pager_phases == ["pre_alert", "recording_ready", "closed"]
        assert all("downgraded" not in payload for _id, payload, _audio in sent)

    asyncio.run(run())


def test_quiet_routing_merges_tone_sets_and_skips_disabled_targets() -> None:
    config = AppConfig(
        tone_sets=[
            _tone_set(
                "quiet",
                targets=["hook", "phones"],
                quiet_hours=[_window("00:00", "00:00", "downgrade").model_dump()],
            ),
            _tone_set("loud", targets=["hook"]),
            _tone_set("muted", targets=["broker"], quiet_hours=[_window("00:00", "00:00")]),
        ],
        alert_targets=[
            *_all_targets()[:2],
            _all_targets()[2].model_copy(update={"enabled": False}),
            *_all_targets()[3:],
        ],
    )
    result = plan(config, ["quiet", "loud", "muted", "gone"], "pre_alert", LOUD_AT)
    assert set(result) == {"hook"}
    assert result["hook"].mode == "normal" and result["hook"].tone_set == "loud"
    assert plan(config, ["quiet"], "pre_alert", LOUD_AT)["hook"].mode == "downgrade"
    assert plan(config, ["quiet"], "tone_discovered", LOUD_AT) == {}


def _legacy_plan(config: AppConfig, tone_sets: list[str], phase: str) -> set[str]:
    """Routing exactly as the dispatcher did it before the matrix existed."""
    targets = {item.id: item for item in config.alert_targets}
    return {
        target_id
        for toneset in config.tone_sets
        if toneset.id in tone_sets
        for target_id in toneset.alert_targets
        if targets[target_id].enabled and phase in target_phases(targets[target_id])
    }


def _fixture(name: str) -> tuple[str, AppConfig]:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return text, AppConfig.model_validate(yaml.safe_load(text))


# D: migration round-trips existing configs and keeps the effective routing identical.
@pytest.mark.parametrize("name", ["minimal.yaml", "mixed-targets.yaml", "discovery-only.yaml"])
def test_routing_migration_round_trips_and_preserves_routing(name: str, tmp_path: Path) -> None:
    text, config = _fixture(name)
    assert config.routing.matrix is None
    assert all(not item.quiet_hours for item in config.tone_sets)
    # Loading and saving an existing config changes nothing and invents no matrix.
    store = ConfigStore(tmp_path)
    store.save(config)
    reloaded = store.load()
    assert reloaded == config and reloaded.routing.matrix is None
    assert AppConfig.model_validate(yaml.safe_load(text)) == reloaded
    migrated = materialize(config)
    assert migrated.routing.matrix == legacy_matrix(config) == effective_matrix(config)
    assert materialize(migrated) == migrated
    assert AppConfig.model_validate(migrated.model_dump(mode="json")) == migrated
    assert migrated.model_dump(exclude={"routing"}) == config.model_dump(exclude={"routing"})
    groups = [[item.id] for item in config.tone_sets] + [[item.id for item in config.tone_sets]]
    for tone_sets in groups:
        assert plan(config, tone_sets, "tone_discovered", LOUD_AT) == {}
        for phase in CALL_PHASES:
            before = plan(config, tone_sets, phase, LOUD_AT)
            after = plan(migrated, tone_sets, phase, LOUD_AT)
            assert set(before) == set(after) == _legacy_plan(config, tone_sets, phase)
            assert all(item.mode == "normal" for item in after.values())


def test_mixed_fixture_matrix_shape() -> None:
    _text, config = _fixture("mixed-targets.yaml")
    cells = {(cell.tone_set, cell.target): cell.phases for cell in legacy_matrix(config)}
    assert cells == {
        ("engine-1", "phones"): ["pre_alert", "final", "enriched"],
        ("engine-1", "mesh"): ["pre_alert", "enriched"],
        ("engine-1", "broker"): ["pre_alert", "final"],
        ("medic-2", "phones"): ["pre_alert", "final", "enriched"],
        ("medic-2", "hook"): ["final"],
    }


def test_removing_a_referenced_object_prunes_matrix_cells() -> None:
    _text, config = _fixture("mixed-targets.yaml")
    migrated = materialize(config)
    without_hook = replace_config(
        migrated,
        tone_sets=[
            item.model_copy(update={"alert_targets": ["phones"]}) if item.id == "medic-2" else item
            for item in migrated.tone_sets
        ],
        alert_targets=[item for item in migrated.alert_targets if item.id != "hook"],
    )
    assert all(cell.target != "hook" for cell in without_hook.routing.matrix or [])
    without_medic = replace_config(
        migrated, tone_sets=[item for item in migrated.tone_sets if item.id != "medic-2"]
    )
    assert all(cell.tone_set != "medic-2" for cell in without_medic.routing.matrix or [])
    with pytest.raises(ValidationError, match="missing alert target"):
        replace_config(
            migrated,
            routing={"matrix": [{"tone_set": "engine-1", "target": "nope", "phases": []}]},
        )
    assert replace_config(config, tone_sets=config.tone_sets).routing.matrix is None


def test_routing_config_validation() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        RoutingCell(target="hook")
    with pytest.raises(ValidationError, match="exactly one"):
        RoutingCell(tone_set="a", agency="b", target="hook")
    with pytest.raises(ValidationError, match="unique"):
        RoutingCell(tone_set="a", target="hook", phases=["final", "final"])
    with pytest.raises(ValidationError, match="duplicate routing cell"):
        RoutingConfig(
            matrix=[RoutingCell(tone_set="a", target="hook")] * 2,
        )
    hook = WebhookTarget(id="hook", name="Hook", url=AnyUrl("https://hooks.example.test/"))
    for routing, message in (
        ({"matrix": [{"tone_set": "nope", "target": "hook"}]}, "missing tone set"),
        ({"matrix": [{"agency": "nope", "target": "hook"}]}, "missing agency"),
    ):
        with pytest.raises(ValidationError, match=message):
            AppConfig.model_validate(
                {"tone_sets": [_tone_set()], "alert_targets": [hook], "routing": routing}
            )
    with pytest.raises(ValidationError, match="quiet hours route to missing"):
        AppConfig(
            tone_sets=[
                _tone_set(quiet_hours=[_window("01:00", "02:00", "route", route_targets=["x"])])
            ]
        )


# E: matrix phase selection per cell, including agency rows.
def test_matrix_phase_selection_per_cell() -> None:
    agency = Agency(
        id="county",
        name="County",
        short_name="CO",
        kind="fire",
        color="#112233",
        location=AgencyLocation(lat=40, lon=-105),
    )
    config = AppConfig(
        agencies=[agency],
        tone_sets=[
            _tone_set(targets=TYPES, agency_id="county"),
            _tone_set("other", targets=TYPES),
        ],
        alert_targets=_all_targets(),
        routing=RoutingConfig(
            matrix=[
                RoutingCell(tone_set="page", target="mesh", phases=["pre_alert"]),
                RoutingCell(tone_set="page", target="phones", phases=["final"]),
                RoutingCell(tone_set="page", target="hook", phases=["pre_alert", "enriched"]),
                RoutingCell(tone_set="page", target="script", phases=[]),
                RoutingCell(agency="county", target="broker", phases=["enriched"]),
            ]
        ),
    )
    expected = {
        "pre_alert": {"mesh", "hook"},
        "recording_ready": {"phones"},
        "closed": {"phones"},
        "call_enriched": {"hook", "broker"},
    }
    for phase, targets in expected.items():
        assert set(plan(config, ["page"], phase, LOUD_AT)) == targets
        # With an explicit matrix, a tone set's own alert_targets list no longer routes.
        assert plan(config, ["other"], phase, LOUD_AT) == {}

    async def run() -> None:
        dispatcher, sent = _dispatcher(config)
        await _run_call(dispatcher, "page", LOUD_AT)
        by_phase: dict[str, set[str]] = {}
        for target, payload, _audio in sent:
            by_phase.setdefault(str(payload["phase"]), set()).add(target)
        assert by_phase == {key: value for key, value in expected.items() if key != "call_enriched"}

    asyncio.run(run())


# F: drill calls follow the matrix and stay marked test.
def test_drill_calls_follow_matrix_and_stay_test() -> None:
    config = AppConfig(
        tone_sets=[_tone_set(targets=["hook", "phones"])],
        alert_targets=_all_targets(),
        routing=RoutingConfig(
            matrix=[
                RoutingCell(tone_set="page", target="pager", phases=["pre_alert", "final"]),
                RoutingCell(tone_set="page", target="mesh", phases=["pre_alert"]),
            ]
        ),
    )

    async def run() -> None:
        dispatcher, sent = _dispatcher(config)
        await _run_call(dispatcher, "page", LOUD_AT, test=True, drill=True)
        assert {target for target, _payload, _audio in sent} == {"pager", "mesh"}
        assert all(payload["test"] is True for _target, payload, _audio in sent)
        assert all(payload["drill"] is True for _target, payload, _audio in sent)
        # Drills never touch output health, whatever the matrix says.
        assert not dispatcher.output_health

    asyncio.run(run())


def test_transcribed_phase_routes_with_the_enriched_cell() -> None:
    hook = WebhookTarget(
        id="hook",
        name="Hook",
        url=AnyUrl("https://hooks.example.test/page"),
        events=["pre_alert", "call_transcribed"],
    )
    legacy = AppConfig(tone_sets=[_tone_set(targets=["hook"])], alert_targets=[hook])
    # Without a matrix, a target that opted into transcripts still gets them.
    assert set(plan(legacy, ["page"], "call_transcribed", LOUD_AT)) == {"hook"}
    enriched = legacy.model_copy(
        update={
            "routing": RoutingConfig(
                matrix=[RoutingCell(tone_set="page", target="hook", phases=["enriched"])]
            )
        }
    )
    assert set(plan(enriched, ["page"], "call_transcribed", LOUD_AT)) == {"hook"}
    pre_only = legacy.model_copy(
        update={
            "routing": RoutingConfig(
                matrix=[RoutingCell(tone_set="page", target="hook", phases=["pre_alert"])]
            )
        }
    )
    assert plan(pre_only, ["page"], "call_transcribed", LOUD_AT) == {}
