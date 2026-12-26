"""Engine API (2.6): determinism, decision log, capture, reconfiguration and service entry points."""

import copy
from datetime import timedelta

from custom_components.pv_excess_manager import core
from custom_components.pv_excess_manager.core.models import (
    LOG_MAXLEN,
    CommandKind,
    DataStatus,
    GoalPhase,
    GoalRuntime,
    Phase,
    Quality,
    Reading,
    Reason,
)
from tests.core.scenario import BATTERY, GRID, SOC, Scenario, basic, goal, selfreg, variable


def _day() -> Scenario:
    sc = Scenario(
        devices=[
            basic("heater", 2000, activate="1m", min_on="5m", priority=10),
            variable("rod", 500, 2000, priority=30),
            selfreg("car", priority=20, car_max=3000),
            basic("dryer", 300, priority=90, goal=goal(True, lambda s: s.on_for("dryer") > 600)),
        ]
    )
    sc.grid(-4000).battery(0, lag="1s").soc(80)
    sc.at("12:10:00").grid(-1500)
    sc.at("12:15:00").drop("grid", until="12:20:00")
    sc.run_until("12:30:00")
    return sc


def _fingerprint(sc: Scenario) -> list[str]:
    return [
        repr((s.at, s.result.commands, s.result.explanations, s.result.budgets, s.result.decisions)) for s in sc.steps
    ]


def test_step_is_deterministic() -> None:
    first, second = _day(), _day()
    assert _fingerprint(first) == _fingerprint(second)
    assert first.engine.export_state() == second.engine.export_state()

    # the same engine state and arguments give the same result
    clone = copy.deepcopy(first.engine)
    now = first.now + timedelta(seconds=5)
    observed, policies = first.observed(), first.policies()
    a = first.engine.step(now, observed, policies)
    b = clone.step(now, observed, policies)
    assert repr(a) == repr(b)


def test_core_exports_engine() -> None:
    assert core.Engine.__name__ == "Engine"
    assert "Engine" in core.__all__


def test_decision_log_records_commands_phases_and_status() -> None:
    sc = _day()
    log = sc.engine.log
    kinds = {d.kind for d in log}
    assert {"command", "phase", "data_status", "goal"} <= kinds
    commands = [d for d in log if d.kind == "command"]
    assert commands[0].message.startswith("Turned on")
    assert commands[0].context["grid_w"] is not None
    statuses = [(sc.local(d.at), d.reason, d.message) for d in log if d.kind == "data_status"]
    # first OK, then the grid dropout of 12:15-12:20: hold, stopped, recovery
    assert statuses[0][0] == "12:00:05"
    assert [s[1] for s in statuses[1:]] == [Reason.DATA_HOLD, Reason.DATA_STOPPED, Reason.DATA_STOPPED]
    assert statuses[1][2].startswith("Holding: input data is unreliable (grid:unavailable)")
    assert statuses[-1][2] == "Input data OK again (was stopped)."
    assert len(log) <= LOG_MAXLEN
    assert all(d.message for d in log)


def test_decision_log_is_bounded() -> None:
    sc = Scenario(devices=[basic("dryer", 300, usable=lambda s: int(s.now.timestamp()) % 20 < 10)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("13:30:00")
    assert len(sc.engine.log) == LOG_MAXLEN


def test_capture_holds_the_last_30_minutes() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:40:00")
    sc.switch("heater", on=False)
    sc.run_until("12:45:00")
    capture = sc.engine.capture()
    types = {item["type"] for item in capture}
    assert types == {"reading", "on_state", "step"}
    readings = [item for item in capture if item["type"] == "reading"]
    oldest = min(item["reported"] for item in readings)
    assert oldest >= sc.t("12:14:59").isoformat()
    assert any(item["entity_id"] == "sensor.grid_power" for item in readings)
    assert capture[-1] == {"type": "step", "at": sc.now.isoformat()}


def test_capture_prunes_past_readings_without_timestamp() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(-500).battery(0, lag="1s").soc(80)
    # the hub ingests every input once at start; a configured entity that does not exist has no timestamp
    sc.engine.ingest(Reading("sensor.missing", None, None, Quality.MISSING))
    assert sc.engine.capture()[-1]["entity_id"] == "sensor.missing"
    sc.run_for("10m")
    assert any(item.get("entity_id") == "sensor.missing" for item in sc.engine.capture())
    sc.run_for("25m")
    after_35 = sc.engine.capture()
    assert all(item.get("entity_id") != "sensor.missing" for item in after_35)
    sc.run_for("35m")
    after_70 = sc.engine.capture()
    assert len(after_70) <= len(after_35) + 5  # steady state: the buffer stops growing
    stamps = [item.get("reported") or item.get("at") for item in after_70]
    assert all(stamp is not None and stamp >= (sc.now - timedelta(minutes=30)).isoformat() for stamp in stamps)


def test_capture_keeps_hub_start_entries_for_30_minutes_after_the_first_step() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])  # ingests the switch's on-state, last changed an hour ago
    sc.engine.ingest(Reading("sensor.missing", None, None, Quality.MISSING))
    sc.grid(-500).battery(0, lag="1s").soc(80)
    sc.run_for("29m")  # the first step was 5 s after the start
    entities = {item.get("entity_id") for item in sc.engine.capture()}
    assert {"switch.heater", "sensor.missing"} <= entities
    sc.run_for("1m10s")
    initial = [item for item in sc.engine.capture() if item.get("entity_id") in ("switch.heater", "sensor.missing")]
    assert initial == []


def test_reconfigure_keeps_runtime_by_uid() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="30m")])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    lock = sc.rt("heater").locked_until
    assert lock is not None
    changed = [basic("heater", 1200, min_on="30m").spec(), basic("dryer", 300).spec()]
    sc.engine.reconfigure(None, changed)
    assert sc.rt("heater").locked_until == lock
    assert "dryer" in sc.engine.state.devices
    sc.engine.reconfigure(None, [changed[1]])  # heater entry unloaded: runtime kept for a reload
    assert sc.engine.state.devices["heater"].locked_until == lock
    sc.engine.forget("heater")
    assert "heater" not in sc.engine.state.devices
    assert "heater" not in sc.engine.export_state()["devices"]


def test_service_entry_points() -> None:
    sc = Scenario(devices=[basic("hp", 2000, standby=50, goal=goal(True, False, latest_start="12:01"))])
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    rt = sc.rt("hp")
    assert rt.goal.phase is GoalPhase.FORCED
    rt.standby_latched = True
    rt.start_blocked = True
    sc.engine.reset_runtime("hp", sc.now)
    assert rt.runtime_today == timedelta(0)
    assert not rt.standby_latched
    assert not rt.start_blocked
    sc.engine.reset_goal("hp", sc.now)
    assert rt.goal == GoalRuntime()
    assert not rt.no_grace  # a reset does not cut the run off; a goal that is still needed is forced again
    sc.engine.setting_changed(sc.now, "hp", "priority", 20, "automation")
    changed = sc.engine.log[-1]
    assert changed.kind == "setting_changed"
    assert changed.message == "priority set to 20 by automation."
    sc.engine.set_managed(sc.now, "hp", False)
    assert sc.engine.manual(sc.now, "hp", on=False) is None
    sc.engine.command_result("hp", CommandKind.TURN_OFF, ok=True, at=sc.now, error=None)  # success: nothing to do


def test_unmanaged_devices_are_left_alone() -> None:
    sc = Scenario(devices=[basic("heater", 1000, managed=False), selfreg("car", managed=False)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    assert sc.commands() == []
    for uid in ("heater", "car"):
        explanation = sc.explain(uid)
        assert explanation.phase is Phase.UNMANAGED
        assert explanation.reason is Reason.NOT_MANAGED
        assert explanation.claim_w == 0
    assert sc.result().budgets["car"] == 0
    sc.switch("heater", on=True).run_for("10s")
    assert sc.decisions("external_change") == []  # unmanaged devices are tracked silently
    assert sc.rt("heater").last_seen_on is True


def test_starting_status_explains_and_issues_nothing() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.silence("grid", until="12:01:00")
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:30")
    result = sc.result()
    assert result.snapshot.status is DataStatus.STARTING
    assert result.explanations["heater"].reason is Reason.DATA_STARTING
    assert result.explanations["heater"].pool_w is None
    assert result.unallocated_w is None
    assert result.commands == ()


def test_production_untrusted_logged() -> None:
    sc = Scenario(devices=[basic("heater", 1000)], production=True)
    sc.house(load=500, pv=3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.decisions("data_status")[0].message == "Input data OK again (was starting)."
    sc.house(load=-2500, pv=0)  # the inverter reads 0 W while the meter shows export: the balance fails
    sc.run_until("12:05:00")
    assert sc.engine.state.production_untrusted
    messages = [d.message for d in sc.decisions("data_status")]
    assert any(m.startswith("Production does not match the meter") for m in messages)
    assert sc.result().snapshot.status is DataStatus.OK  # frames are accepted without the balance check


def test_clock_set_back_restarts_the_input_data() -> None:
    """After the clock steps back an hour the status recovers on the next frame and stops still go out."""
    usable = lambda s: not (s.t("11:31:00") <= s.now < s.t("12:00:00"))  # noqa: E731
    sc = Scenario(devices=[basic("heater", 1000, min_on="10m", usable=usable)])
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:30:00")
    rt = sc.rt("heater")
    assert rt.last_seen_on
    on_for = sc.now - rt.on_since
    start = sc.now - timedelta(hours=1)  # 11:30; inputs keep reporting with the new clock
    statuses: dict[str, DataStatus] = {}
    commands: list[tuple[str, str]] = []
    for second in range(120):
        sc.now = start + timedelta(seconds=second)
        if second % 10 == 0:
            grid = -2500 + (1000 if sc.plant["heater"].on else 0)
            sc.engine.ingest(Reading(GRID, grid, sc.now, Quality.OK))
            sc.engine.ingest(Reading(BATTERY, 0.0, sc.now + timedelta(seconds=1), Quality.OK))
            sc.engine.ingest(Reading(SOC, 80.0, sc.now, Quality.OK))
        if second % 5 == 0:
            result = sc.engine.step(sc.now, sc.observed(), sc.policies())
            statuses[sc.local(sc.now)] = result.snapshot.status
            commands += [(sc.local(sc.now), c.kind.value) for c in result.commands]
    assert statuses["11:30:00"] is DataStatus.STARTING
    assert statuses["11:30:15"] is DataStatus.OK  # the first frame after the step
    clock = [d for d in sc.engine.log if d.kind == "data_status" and "clock went back" in d.message]
    assert len(clock) == 1
    assert sc.now - rt.on_since == on_for + (sc.now - start)  # on_since moved back with the clock
    assert commands == [("11:31:00", "turn_off")]  # not usable from 11:31: stopped at once
