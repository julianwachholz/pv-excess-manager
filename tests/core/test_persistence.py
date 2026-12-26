"""Policies and persistence (sections 6 and 8): templated priority and minimum SOC, export/import, daily fields."""

import json
from datetime import timedelta
from typing import Any

from custom_components.pv_excess_manager.core.engine import Engine
from custom_components.pv_excess_manager.core.models import (
    CommandKind,
    GoalPhase,
    LockReason,
    Phase,
    Reading,
    Reason,
)
from custom_components.pv_excess_manager.core.reasons import format_reason
from tests.core.scenario import Scenario, basic, goal, selfreg, variable


def _priority_race(a_priority: Any) -> Scenario:
    usable = lambda s: s.now >= s.t("12:01:00")  # noqa: E731
    sc = Scenario(
        devices=[
            basic("a", 1000, priority=a_priority, usable=usable),
            basic("b", 1000, priority=50, usable=usable),
        ]
    )
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    return sc.run_until("12:03:00")


def test_priority_template_overrides_and_falls_back() -> None:
    template = {"ok": True}

    def priority(_sc: Scenario) -> int:
        # the adapter renders the template; on an error it falls back to the Priority number entity (90)
        return 10 if template["ok"] else 90

    templated = _priority_race(priority)
    assert templated.commands() == [("12:01:00", "a", "turn_on")]
    assert templated.explain("a").priority == 10
    assert templated.explain("b").claimed_by == (("A", 1000.0),)

    template["ok"] = False
    fallback = _priority_race(priority)
    assert fallback.commands() == [("12:01:00", "b", "turn_on")]
    assert fallback.explain("a").priority == 90
    assert fallback.explain("a").claimed_by == (("B", 1000.0),)


def test_min_soc_template_overrides_and_falls_back() -> None:
    def scenario(min_soc: Any) -> Scenario:
        sc = Scenario(devices=[basic("pump", 1000, min_soc=min_soc)])
        sc.grid(-2000).battery(0, lag="1s").soc(60)
        return sc.run_until("12:01:00")

    templated = scenario(lambda _sc: 70)  # template renders 70 %
    blocked = templated.explain("pump")
    assert blocked.reason is Reason.BATTERY_BELOW_MIN
    assert blocked.min_soc == 70
    assert blocked.params["source"] == "template"
    message = format_reason(blocked.reason, blocked.params, templated.tz)
    assert message == "Battery 60 % is below the minimum 70 % (set by template)."
    assert templated.commands() == []

    fallback = scenario(20)  # template error: the number entity's 20 % applies
    assert fallback.explain("pump").min_soc == 20
    assert fallback.commands() == [("12:00:05", "pump", "turn_on")]

    number = scenario(70)
    assert number.explain("pump").params["source"] == "number"


def test_export_import_round_trip() -> None:
    hp = basic("hp", 2000, min_on="30m", goal=goal(True, False, latest_start="20:00"))
    sc = Scenario(devices=[hp, selfreg("car", car_max=0)], start="2026-07-01 20:00:00")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("20:12:00")
    exported = sc.engine.export_state()
    json.dumps(exported)  # JSON-safe
    assert exported["goal_day"] == "2026-07-01"
    device = exported["devices"]["hp"]
    assert device["commanded_on"] is True
    assert device["last_command_kind"] == "turn_on"
    assert device["lock_reason"] == "min_on"
    assert device["goal"]["phase"] == "forced"
    assert device["goal"]["forced_runtime_s"] >= 11 * 60
    assert set(exported["devices"]["car"]["feed"]) == {"accepting", "charging"}
    expected_keys = {
        "commanded_on",
        "last_command_at",
        "last_command_kind",
        "on_since",
        "off_since",
        "locked_until",
        "lock_reason",
        "power_locked_until",
        "setpoint_w",
        "runtime_today_s",
        "standby_latched",
        "no_grace",
        "soc_gate_open",
        "last_seen_on",
        "refused_starts",
        "start_blocked",
        "goal",
        "feed",
    }
    assert set(device) == expected_keys

    state = Engine.import_state(exported, sc.specs, sc.now, sc.main)
    assert state.restored
    restored = Engine(sc.main, sc.specs, state)
    assert restored.export_state() == exported


def test_store_without_goal_met_flag_loads() -> None:
    """A store written before the goal's `met` flag existed loads; the flag is persisted from then on."""
    hp = basic("hp", 2000, goal=goal(True, False))
    sc = Scenario(devices=[hp])
    old = {
        "goal_day": "2026-07-01",
        "devices": {
            "hp": {
                "commanded_on": False,
                "last_seen_on": False,
                "goal": {"phase": "done", "since": "2026-07-01T10:00:00+00:00", "rearm": False, "forced_runtime_s": 0},
            }
        },
    }
    state = Engine.import_state(old, sc.specs, sc.now, sc.main)
    goal_state = state.devices["hp"].goal
    assert goal_state.phase is GoalPhase.DONE
    assert not goal_state.met
    goal_state.met = True
    exported = Engine(sc.main, sc.specs, state).export_state()
    assert exported["devices"]["hp"]["goal"]["met"] is True
    assert Engine.import_state(exported, sc.specs, sc.now, sc.main).devices["hp"].goal.met


def test_day_change_resets_daily_fields() -> None:
    hp = basic("hp", 2000, standby=50, goal=goal(True, False))  # pending all day, never forced
    sc = Scenario(devices=[hp, selfreg("car", car_max=0)], start="2026-07-02 04:50:00")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("04:55:00")
    rt = sc.rt("hp")
    rt.runtime_today = timedelta(minutes=90)
    rt.standby_latched = True
    rt.start_blocked = True
    rt.refused_starts = 3
    car = sc.rt("car").feed
    car.accepting = False
    car.saturated = True
    assert sc.result().goals["hp"].phase is GoalPhase.PENDING
    sc.run_until("05:01:00")
    assert rt.runtime_today < timedelta(minutes=2)
    assert not rt.standby_latched
    assert not rt.start_blocked
    assert rt.refused_starts == 0
    assert car.accepting
    assert not car.saturated
    assert sc.result().goals["hp"].phase in (GoalPhase.IDLE, GoalPhase.PENDING)
    not_met = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_FAILED]
    assert len(not_met) == 1
    assert "not met" in not_met[0].message
    assert [sc.local(d.at) for d in sc.decisions("day_reset")] == ["05:00:00"]


def test_import_on_a_new_goal_day_resets_daily_fields_and_carries_forced() -> None:
    hp = basic("hp", 2000, goal=goal(True, False, latest_start="04:00"))
    sc = Scenario(devices=[hp, basic("dryer", 300, standby=50)], start="2026-07-02 04:00:00")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("04:30:00")
    sc.rt("dryer").standby_latched = True
    exported = sc.engine.export_state()
    later = sc.t("2026-07-02 06:00:00")
    state = Engine.import_state(exported, sc.specs, later, sc.main)
    assert state.goal_day is not None
    assert state.goal_day.isoformat() == "2026-07-02"
    assert state.devices["hp"].runtime_today == timedelta(0)
    assert state.devices["hp"].goal.phase is GoalPhase.FORCED
    assert state.devices["hp"].goal.carried_over
    assert not state.devices["dryer"].standby_latched


def test_future_locks_honoured_past_ignored() -> None:
    sc = Scenario(devices=[basic("hp", 2000), basic("dryer", 300)])
    now = sc.t("12:00:00")
    stored = {
        "goal_day": "2026-07-01",
        "devices": {
            "hp": {
                "commanded_on": True,
                "last_seen_on": True,
                "locked_until": (now + timedelta(minutes=10)).isoformat(),
                "lock_reason": "min_on",
                "on_since": (now - timedelta(minutes=5)).isoformat(),
            },
            "dryer": {
                "commanded_on": False,
                "last_seen_on": False,
                "locked_until": (now - timedelta(minutes=1)).isoformat(),
                "lock_reason": "min_off",
                "power_locked_until": (now - timedelta(minutes=1)).isoformat(),
            },
            "gone": {"commanded_on": True},
        },
    }
    state = Engine.import_state(stored, sc.specs, now, sc.main)
    assert set(state.devices) == {"hp", "dryer"}  # unknown uids dropped
    assert state.devices["hp"].locked_until == now + timedelta(minutes=10)
    assert state.devices["hp"].lock_reason is LockReason.MIN_ON
    assert state.devices["dryer"].locked_until is None
    assert state.devices["dryer"].lock_reason is None
    assert state.devices["dryer"].power_locked_until is None
    broken = Engine.import_state(
        {"devices": {"hp": {"locked_until": "garbage", "lock_reason": "?"}}}, sc.specs, now, sc.main
    )
    assert broken.devices["hp"].locked_until is None
    assert broken.devices["dryer"].commanded_on is None  # missing devices get a fresh runtime


def test_runtime_not_counted_during_downtime() -> None:
    sc = Scenario(devices=[basic("hp", 2000)])
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    before = sc.rt("hp").runtime_today
    assert timedelta(minutes=9, seconds=50) <= before <= timedelta(minutes=10)
    sc.tick(timedelta(hours=1))  # Home Assistant was down for an hour
    assert sc.rt("hp").runtime_today - before == timedelta(seconds=20)  # 2 x heartbeat at most
    assert sc.explain("hp").phase in (Phase.ON, Phase.STOPPING)
    assert sc.commands("hp", kinds=[CommandKind.TURN_ON]) == [("12:00:05", "hp", "turn_on")]


def test_restart_across_the_day_reset_logs_the_reset_and_missed_goals() -> None:
    devices = [basic("hp", 2000, goal=goal(True, False))]  # pending all day, never forced
    first = Scenario(devices=devices, start="2026-07-01 04:50:00")
    first.grid(300).battery(0, lag="1s").soc(80)
    first.run_until("04:55:00")
    assert first.result().goals["hp"].phase is GoalPhase.PENDING
    stored = first.engine.export_state()
    restart = first.t("05:10:00")
    state = Engine.import_state(stored, first.specs, restart, first.main)
    assert state.devices["hp"].goal.phase is GoalPhase.IDLE  # daily fields reset at import (section 8)
    second = Scenario(devices=devices, start="2026-07-01 05:10:00", state=state)
    second.grid(300).battery(0, lag="1s").soc(80)
    second.run_until("05:11:00")
    assert [second.local(d.at) for d in second.decisions("day_reset")] == ["05:10:05"]
    not_met = [d for d in second.decisions("goal", "hp") if d.reason is Reason.GOAL_FAILED]
    assert len(not_met) == 1
    assert "not met" in not_met[0].message
    second.run_until("05:20:00")
    assert len(second.decisions("day_reset")) == 1


def test_restart_keeps_a_device_on_unchanged_surplus() -> None:
    # after a zero-downtime restart the hub ingests every input once with its last report; the boiler's sensor
    # reports more often than the meter, so its only sample is newer than the first frame's `as_of`
    sc = Scenario(devices=[basic("boiler", 1000, deactivate="0s"), variable("rod", 500, 3000, step=250)])
    last: dict[str, Reading] = {}

    def recording(engine: Engine) -> None:
        ingest = engine.ingest

        def wrapper(reading: Reading) -> None:
            last[reading.entity_id] = reading
            ingest(reading)

        engine.ingest = wrapper  # type: ignore[method-assign]

    recording(sc.engine)
    sc.grid(-2900).battery(0, lag="1s").soc(80)  # the boiler (1000 W) and the rod (1750 W) run on 2900 W export
    sc.run_until("12:30:00")
    before = sc.commands()
    assert sc.rt("rod").setpoint_w == 1750
    data = json.loads(json.dumps(sc.engine.export_state()))
    sc.engine = Engine(sc.main, sc.specs, Engine.import_state(data, sc.specs, sc.now, sc.main))
    recording(sc.engine)
    for reading in list(last.values()):
        sc.engine.ingest(reading)
    for uid, spec in sc.specs_by_uid.items():
        sc.engine.ingest_on_state(spec.entity_id or "", sc.plant[uid].on, sc.now)
    sc.run_until("12:40:00")
    assert sc.commands() == before  # nothing switched off or stepped down
    first = next(s for s in sc.steps if s.at > sc.t("12:30:00") and s.result.snapshot.frame_new)
    frame = first.result.snapshot.frame
    assert frame is not None
    assert frame.credits["boiler"] == 1000
    assert not frame.power_unknown


def test_device_adopted_after_the_first_step_gets_the_restore_rules() -> None:
    # a device entry set up after the engine has stepped (Home Assistant slow to load it) brings its stored runtime:
    # its TURN_ON took effect while Home Assistant was down, so the change is ours, not an external one (4.9)
    sc = Scenario(devices=[basic("hp", 2000, min_on="30m", override="60m")])
    sc.grid(500).battery(0, lag="1s").soc(80)  # importing: nothing starts on its own
    sc.run_until("12:01:00")
    now = sc.now
    locked_until = now + timedelta(minutes=25)
    stored = {
        "goal_day": "2026-07-01",
        "devices": {
            "hp": {
                "commanded_on": True,
                "last_command_at": (now - timedelta(minutes=5)).isoformat(),
                "last_command_kind": "turn_on",
                "off_since": (now - timedelta(hours=1)).isoformat(),
                "locked_until": locked_until.isoformat(),
                "lock_reason": "min_on",
                "last_seen_on": False,
            }
        },
    }
    sc.engine.adopt_restored("hp", Engine.import_state(stored, sc.specs, now, sc.main).devices["hp"])
    sc.switch("hp", on=True)  # what Home Assistant shows when the entry comes up
    sc.run_until("12:03:00")
    assert not sc.decisions("external_change")
    rt = sc.rt("hp")
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.locked_until == locked_until
    assert rt.commanded_on is True
    assert sc.explain("hp").phase is Phase.LOCKED_ON
