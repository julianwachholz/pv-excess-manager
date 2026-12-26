"""Observations, external changes, manual control and data-status effects on running devices (4.2, 4.9)."""

import json
from datetime import timedelta

from custom_components.pv_excess_manager.core.engine import Engine
from custom_components.pv_excess_manager.core.models import (
    CommandClass,
    CommandKind,
    DataStatus,
    GoalPhase,
    LockReason,
    Phase,
    Reason,
)
from tests.core.scenario import Scenario, basic, goal, variable


def test_external_change_adopted_with_override_lock() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="10m")])
    sc.grid(500).battery(0, lag="1s").soc(80)  # no surplus at all
    sc.at("12:00:10").switch("heater", on=True)  # somebody switches it on
    sc.run_until("13:01:00", step="10s")
    rt_lock = sc.explain("heater", "12:30:00")
    assert rt_lock.phase is Phase.LOCKED_ON
    assert rt_lock.reason is Reason.SWITCHED_EXTERNALLY
    assert rt_lock.until == sc.t("13:00:10")  # max(external override 60 min, min on 10 min)
    changes = sc.decisions("external_change", "heater")
    assert len(changes) == 1
    assert changes[0].reason is Reason.SWITCHED_EXTERNALLY
    assert sc.commands() == [("13:00:10", "heater", "turn_off")]


def test_manual_off_not_undone_within_override() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    assert sc.on("heater")
    cmd = sc.manual("heater", on=False)
    assert cmd is not None
    assert cmd.kind is CommandKind.TURN_OFF
    assert cmd.cls is CommandClass.IMMEDIATE
    assert cmd.reason is Reason.MANUAL
    sc.run_until("12:45:00", step="10s")
    assert sc.commands() == [("12:00:05", "heater", "turn_on")]  # never switched back on
    locked = sc.explain("heater")
    assert locked.phase is Phase.LOCKED_OFF
    assert locked.reason is Reason.MANUAL
    assert locked.until == sc.t("13:02:00")
    assert sc.decisions("external_change") == []  # the manual command counts as ours


def test_unavailable_spell_is_not_external_change() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.unavailable("heater").run_until("12:02:00")
    unavailable = sc.explain("heater")
    assert unavailable.phase is Phase.DEVICE_UNAVAILABLE
    assert unavailable.reason is Reason.ENTITY_UNAVAILABLE
    assert unavailable.params["entity"] == "switch.heater"
    assert sc.rt("heater").last_seen_on is True  # kept through the spell
    sc.unavailable("heater", value=False).run_until("12:03:00")
    assert sc.decisions("external_change") == []
    assert sc.explain("heater").phase is Phase.ON
    assert sc.commands() == [("12:00:05", "heater", "turn_on")]


def test_restart_keeps_on_since_and_locks() -> None:
    first = Scenario(devices=[basic("heater", 1000, min_on="30m")])
    first.grid(-2000).battery(0, lag="1s").soc(80)
    first.run_until("12:10:00")
    stored = first.engine.export_state()
    on_since = first.rt("heater").on_since
    assert on_since == first.t("12:00:06")

    restart = first.t("12:12:00")
    specs = first.specs
    state = Engine.import_state(stored, specs, restart, first.main)
    assert state.restored
    second = Scenario(devices=[basic("heater", 1000, min_on="30m", initially_on=True)], state=state)
    second.now = restart
    second.plant["heater"].changed_at = on_since
    second.plant["heater"].on_since = on_since
    second.inputs["grid"].next_at = second.inputs["battery"].next_at = restart
    second.power_next["sensor.heater_power"] = restart
    second.grid(500)  # no surplus after the restart
    second.run_until("12:31:00")
    rt = second.rt("heater")
    assert rt.on_since == on_since  # kept, not the restart time
    assert second.decisions("external_change") == []
    locked = second.explain("heater", "12:20:00")
    assert locked.phase is Phase.LOCKED_ON
    assert locked.until == first.t("12:30:05")
    assert second.commands() == [("12:30:05", "heater", "turn_off")]


def test_restore_rules_apply_at_first_observation_after_unavailable_start() -> None:
    # our TURN_ON was issued just before the restart; the switch is still unavailable at the first step
    base = Scenario(devices=[basic("heater", 1000, min_on="30m")])
    now = base.t("12:00:00")
    stored = {
        "goal_day": "2026-07-01",
        "devices": {
            "heater": {
                "commanded_on": True,
                "last_seen_on": False,
                "last_command_at": (now - timedelta(minutes=2)).isoformat(),
                "last_command_kind": "turn_on",
                "locked_until": (now + timedelta(minutes=28)).isoformat(),
                "lock_reason": "min_on",
                "off_since": (now - timedelta(hours=1)).isoformat(),
            }
        },
    }
    state = Engine.import_state(stored, base.specs, now, base.main)
    sc = Scenario(devices=[basic("heater", 1000, min_on="30m", initially_on=True)], state=state)
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.unavailable("heater").run_until("12:00:30")
    assert sc.explain("heater").phase is Phase.DEVICE_UNAVAILABLE
    sc.unavailable("heater", value=False).run_until("12:02:00")
    # it shows up on, equal to the stored command: ours, the stored min-on lock is kept (4.9)
    assert sc.decisions("external_change") == []
    rt = sc.rt("heater")
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.locked_until == now + timedelta(minutes=28)
    assert rt.on_since == now - timedelta(minutes=2)
    assert sc.commands() == []


def test_in_flight_clears_on_match_failure_or_timeout() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 1000),
            basic("stuck", 500, stuck=True, priority=90, usable=lambda s: s.now < s.t("12:01:00")),
        ]
    )
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")
    assert sc.rt("heater").in_flight  # optimistic update
    sc.run_until("12:00:10")
    assert not sc.rt("heater").in_flight  # the observation matches the command

    sc.run_until("12:00:35")
    assert ("12:00:35", "stuck", "turn_on") in sc.commands()
    sc.run_until("12:01:30")
    assert sc.rt("stuck").in_flight
    assert sc.explain("stuck", "12:01:00").reason is Reason.COMMAND_IN_FLIGHT
    sc.run_until("12:01:35")
    assert not sc.rt("stuck").in_flight  # COMMAND_TIMEOUT after the command
    assert [sc.local(d.at) for d in sc.decisions("command_failed", "stuck")] == ["12:01:35"]

    other = Scenario(devices=[basic("heater", 1000, stuck=True)])
    other.grid(-2000).battery(0, lag="1s").soc(80)
    other.run_until("12:00:05")
    assert other.rt("heater").in_flight
    other.engine.command_result("heater", CommandKind.TURN_ON, ok=False, at=other.now, error="boom")
    assert not other.rt("heater").in_flight
    assert other.rt("heater").commanded_on is False
    failures = [d for d in other.engine.log if d.kind == "command_failed"]
    assert len(failures) == 1
    assert "boom" in failures[0].message


def test_polling_device_change_matching_command_counts_as_ours() -> None:
    sc = Scenario(devices=[basic("heater", 1000, polling=True)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.on("heater")
    assert not sc.plant["heater"].changed_by_us  # the polling integration reported with its own context
    assert sc.decisions("external_change") == []
    assert sc.rt("heater").lock_reason is None or sc.rt("heater").lock_reason is LockReason.MIN_ON
    assert sc.rt("heater").on_since == sc.t("12:00:15")


def test_command_without_effect_logged_and_lock_cleared() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="30m", stuck=True, usable=lambda s: s.now < s.t("12:00:30"))])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")
    assert sc.rt("heater").locked_until == sc.t("12:30:05")
    sc.run_until("12:02:00")
    failed = sc.decisions("command_failed", "heater")
    assert len(failed) == 1
    assert sc.local(failed[0].at) == "12:01:05"  # COMMAND_TIMEOUT after the command
    assert failed[0].reason is Reason.COMMAND_FAILED
    rt = sc.rt("heater")
    assert rt.commanded_on is False
    assert rt.locked_until is None  # the min-on lock of a TURN_ON that never happened is cleared
    assert sc.decisions("external_change") == []


def test_refused_starts_block_surplus_starts() -> None:
    sc = Scenario(devices=[basic("dryer", 500, refuse=True)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:06:00")
    starts = sc.commands("dryer", kinds=[CommandKind.TURN_ON])
    assert len(starts) == 3
    rt = sc.rt("dryer")
    assert rt.start_blocked
    assert rt.refused_starts == 3
    blocked = sc.explain("dryer")
    assert blocked.phase is Phase.BLOCKED
    assert blocked.reason is Reason.START_BLOCKED
    assert [d.reason for d in sc.decisions("external_change", "dryer")] == [Reason.START_BLOCKED]
    sc.manage("dryer", managed=False).run_for("10s")
    sc.manage("dryer", managed=True).run_for("10s")
    assert not sc.rt("dryer").start_blocked  # a Managed toggle clears the block
    assert len(sc.commands("dryer", kinds=[CommandKind.TURN_ON])) == 4


def test_manual_toggle_locks() -> None:
    sc = Scenario(devices=[basic("heater", 1000, override="30m")])
    sc.grid(500).battery(0, lag="1s").soc(80)  # no surplus
    sc.run_until("12:01:00")
    cmd = sc.manual("heater", on=True)
    assert cmd is not None
    assert cmd.kind is CommandKind.TURN_ON
    rt = sc.rt("heater")
    assert rt.lock_reason is LockReason.MANUAL
    assert rt.locked_until == sc.t("12:31:00")
    sc.run_until("12:33:00", step="10s")
    committed = sc.explain("heater", "12:20:00")
    assert committed.phase is Phase.LOCKED_ON
    assert committed.reason is Reason.MANUAL
    assert sc.commands() == [("12:31:00", "heater", "turn_off")]  # normal rules after the lock
    assert sc.manual("unknown", on=True) is None
    sc.manage("heater", managed=False)
    sc.run_for("5s")
    assert sc.manual("heater", on=True) is None  # unmanaged devices are not switched


def test_hold_freezes_timers() -> None:
    sc = Scenario(devices=[basic("heater", 1000, activate="2m")], smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    started = sc.rt("heater").activate_since
    assert started == sc.t("12:00:05")
    sc.drop("grid", until="12:02:30")  # polls of 12:01:06, 12:01:39 and 12:02:12 are unavailable
    sc.run_until("12:02:35")
    hold = sc.explain("heater", "12:02:20")
    assert sc.result("12:02:20").snapshot.status is DataStatus.HOLD
    assert hold.reason is Reason.DATA_HOLD
    assert sc.rt("heater").activate_since == started  # neither reset nor completed in hold
    assert sc.commands() == []
    sc.run_until("12:03:00")
    assert sc.commands() == [("12:02:50", "heater", "turn_on")]  # completes on the first OK step (frame 12:02:45)


def test_stopped_takes_normal_stop_path() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230, min_on="10m")], smoothing="0s")
    sc.grid(-1700).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.rt("rod").setpoint_w == 1650
    sc.drop("grid", until="14:00:00")
    sc.run_until("12:12:00", step="5s")
    after = [(sc.local(t), c.kind, c.power_w) for t, c in sc.command_objects("rod") if t > sc.t("12:01:00")]
    statuses = {sc.local(s.at): s.result.snapshot.status for s in sc.steps}
    assert after[0][1] is CommandKind.SET_POWER
    assert after[0][2] == 500  # stepped down to the minimum first
    assert statuses[after[0][0]] is DataStatus.STOPPED
    assert after[1] == ("12:10:05", CommandKind.TURN_OFF, None)  # min on respected, then the stop
    assert sc.result("12:10:05").snapshot.status is DataStatus.STOPPED
    assert sc.explain("rod", "12:06:00").phase is Phase.LOCKED_ON
    assert sc.result("12:06:00").snapshot.pool_fast_w == 0
    assert sc.rt("rod").runtime_today > timedelta(minutes=9)


def test_manual_needs_an_observation() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.unavailable("heater").run_for("10s")
    assert sc.explain("heater").phase is Phase.DEVICE_UNAVAILABLE
    assert sc.manual("heater", on=True) is None  # no command to a device without observation (4.5)
    sc.unavailable("heater", value=False).run_for("10s")
    assert sc.manual("heater", on=True) is not None


def _restart_in_place(sc: Scenario) -> None:
    """Export and import the state at `sc.now` and continue with a fresh engine (zero downtime)."""
    data = json.loads(json.dumps(sc.engine.export_state()))
    sc.engine = Engine(sc.main, sc.specs, Engine.import_state(data, sc.specs, sc.now, sc.main))
    for uid, spec in sc.specs_by_uid.items():  # the hub ingests the current on-states at start
        sc.engine.ingest_on_state(spec.entity_id or "", sc.plant[uid].on, sc.now)


def test_command_in_flight_at_a_restart_still_counts_as_ours() -> None:
    # a polling integration shows our TURN_ON 20 s later; the restart comes in between
    sc = Scenario(devices=[basic("boiler", 1000, polling=True, report_delay="20s", min_on="5m", override="60m")])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:10")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    _restart_in_place(sc)
    sc.run_until("12:02:00")
    assert sc.decisions("external_change") == []
    rt = sc.rt("boiler")
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.locked_until == sc.t("12:05:05")
    assert rt.on_since == sc.t("12:00:25")


def test_turn_off_in_flight_at_a_restart_still_counts_as_ours() -> None:
    sc = Scenario(devices=[basic("boiler", 1000, polling=True, report_delay="20s", min_off="5m", initially_on=True)])
    sc.grid(1500).battery(0, lag="1s").soc(80)  # importing: the boiler is stopped at the first frame
    sc.run_until("12:00:10")
    assert sc.commands() == [("12:00:05", "boiler", "turn_off")]
    _restart_in_place(sc)
    sc.run_until("12:02:00")
    assert sc.decisions("external_change") == []
    rt = sc.rt("boiler")
    assert rt.lock_reason is LockReason.MIN_OFF
    assert rt.locked_until == sc.t("12:05:05")


def test_restored_command_that_never_lands_is_adopted_silently() -> None:
    sc = Scenario(devices=[basic("boiler", 1000, stuck=True)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:10")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    _restart_in_place(sc)
    sc.set("boiler", usable=False)  # no new command in this run
    sc.run_until("12:01:00")
    assert sc.rt("boiler").commanded_on is True  # still pending
    sc.run_until("12:02:00")
    rt = sc.rt("boiler")
    assert rt.commanded_on is False
    assert not rt.in_flight
    assert sc.decisions("command_failed") == []
    assert sc.decisions("external_change") == []


def test_turn_on_lost_around_a_restart_leaves_no_min_on_lock() -> None:
    # the TURN_ON at 12:00:05 never lands, and Home Assistant is down from 12:00:20 to 12:01:30 (longer than
    # COMMAND_TIMEOUT after the command): the device is off, so the command's min-on lock must not hold it off
    sc = Scenario(devices=[basic("boiler", 1000, stuck=True, min_on="30m")])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:20")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    data = json.loads(json.dumps(sc.engine.export_state()))
    back = sc.t("12:01:30")
    sc._process_until(back)  # noqa: SLF001 - inputs keep arriving while the engine is down
    sc.now = back
    sc.engine = Engine(sc.main, sc.specs, Engine.import_state(data, sc.specs, sc.now, sc.main))
    for spec in sc.specs:
        sc.engine.ingest_on_state(spec.entity_id or "", sc.plant[spec.uid].on, sc.now)
    sc.set("boiler", stuck=False)
    sc.run_until("12:01:35")
    rt = sc.rt("boiler")
    assert rt.commanded_on is False
    assert rt.lock_reason is not LockReason.MIN_ON
    assert sc.explain("boiler").phase is not Phase.LOCKED_OFF
    sc.run_until("12:03:00")
    assert sc.commands()[1:2] == [("12:01:40", "boiler", "turn_on")]  # at the first frame after the restart
    assert sc.on("boiler")
    assert sc.decisions("external_change") == []


def test_cycle_gap_does_not_turn_our_command_into_an_external_change() -> None:
    # the device shows our TURN_ON 10 s later (polling, foreign context); the next cycle comes only 90 s later
    sc = Scenario(devices=[basic("boiler", 1000, polling=True, report_delay="10s", min_on="5m", override="60m")])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    sc.tick(timedelta(seconds=90))
    sc.run_until("12:02:00")
    assert sc.decisions("external_change") == []
    rt = sc.rt("boiler")
    assert rt.on_since == sc.t("12:00:15")
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.locked_until == sc.t("12:05:05")


def test_in_flight_clears_after_timeout_while_unavailable() -> None:
    # the heater ignores our TURN_ON and its entity becomes unavailable: after COMMAND_TIMEOUT it no longer keeps
    # its nominal power reserved, so the dryer can start
    sc = Scenario(devices=[basic("heater", 2000, priority=10, stuck=True), basic("dryer", 1500, priority=50)])
    sc.set("dryer", usable=False)
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")
    assert sc.commands() == [("12:00:05", "heater", "turn_on")]
    sc.unavailable("heater")
    sc.set("dryer", usable=True)
    sc.run_until("12:05:00")
    heater = sc.rt("heater")
    assert not heater.in_flight
    assert sc.explain("heater").keep_w == 0
    assert ("dryer", "turn_on") in [(c[1], c[2]) for c in sc.commands()]


def test_ignored_stop_shows_the_running_device_and_backs_off() -> None:
    """A TURN_OFF the relay ignores: `stopping` while in flight, then retries with a growing wait (no flood)."""
    sc = Scenario(devices=[basic("heater", 1000, stuck=True, initially_on=True, min_on="0s")])
    sc.grid(500).battery(0, lag="1s").soc(80)
    sc.run_until("12:20:00")
    # timeout 60 s, then waits of 1, 2, 4, 8 min
    assert sc.commands("heater") == [
        ("12:00:05", "heater", "turn_off"),
        ("12:02:05", "heater", "turn_off"),
        ("12:05:05", "heater", "turn_off"),
        ("12:10:05", "heater", "turn_off"),
        ("12:19:05", "heater", "turn_off"),
    ]
    in_flight = sc.explain("heater", "12:00:30")
    assert (in_flight.phase, in_flight.reason) == (Phase.STOPPING, Reason.COMMAND_IN_FLIGHT)
    waiting = sc.explain("heater", "12:01:30")
    assert (waiting.phase, waiting.reason) == (Phase.ERROR, Reason.COMMAND_FAILED)
    assert waiting.until == sc.t("12:02:05")
    assert sc.rt("heater").failed_commands == 4
    assert len(sc.decisions("command_failed", "heater")) == 4


def test_failed_turn_on_backs_off_and_success_ends_the_streak() -> None:
    """A TURN_ON that raises is not repeated every cycle; a command that lands resets the streak."""
    sc = Scenario(devices=[basic("heater", 1000, min_on="0s", stuck=True)])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    while sc.now < sc.t("12:10:00"):
        if sc.now >= sc.t("12:06:00"):
            sc.defs["heater"].stuck = False  # the service works again
        step = sc.tick(timedelta(seconds=5))
        for cmd in step.commands:
            if cmd.kind is CommandKind.TURN_ON and sc.defs["heater"].stuck:  # the call raised: nothing happened
                sc.engine.command_result("heater", cmd.kind, ok=False, at=sc.now, error="boom")
    starts = [t for t, _, kind in sc.commands("heater") if kind == "turn_on"]
    assert starts[:3] == ["12:00:05", "12:01:05", "12:03:05"]  # waits of 1 and 2 min, not every cycle
    explanation = sc.explain("heater", "12:00:30")
    assert explanation.phase is Phase.ERROR
    assert explanation.params["error"] == "boom"
    assert sc.rt("heater").failed_commands == 0  # the start after 12:06 landed
    assert sc.rt("heater").retry_at is None
    assert sc.plant["heater"].on


def _returned(sc: Scenario, uid: str) -> list[str]:
    return [d.message for d in sc.decisions(uid=uid) if d.reason is Reason.DEVICE_RETURNED]


def test_relay_back_from_unavailable_switched_off_resumes_the_forced_run() -> None:
    # a power blip during the forced run: the relay reboots, is unavailable for 40 s and comes back with its relay
    # off. Nobody switched it: forcing stays open and the run resumes after the minimum off time
    hp = basic("hp", 2000, min_on="60m", min_off="5m", goal=goal(True, False, latest_start="20:00"))
    sc = Scenario(devices=[hp], start="2026-07-01 19:50:00", smoothing="0s")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("20:20:00")
    assert sc.explain("hp").phase is Phase.FORCED
    sc.unavailable("hp").switch("hp", on=False)
    sc.run_until("20:20:40")
    assert sc.explain("hp").phase is Phase.DEVICE_UNAVAILABLE
    sc.unavailable("hp", value=False)
    sc.engine.ingest_on_state("switch.hp", False, sc.now)
    sc.run_until("20:30:00")
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.FORCED
    assert not goal_state.forcing_closed
    assert [d for d in sc.decisions(uid="hp") if d.reason is Reason.SWITCHED_EXTERNALLY] == []
    assert _returned(sc, "hp") == ["Came back from unavailable switched off at 20:20."]
    waiting = sc.explain("hp", "20:22:00")
    assert waiting.phase is Phase.LOCKED_OFF
    assert waiting.reason is Reason.MIN_OFF_TIME
    starts = [(sc.local(t), c.reason) for t, c in sc.command_objects("hp") if c.kind is CommandKind.TURN_ON]
    assert starts == [("20:00:00", Reason.GOAL_FORCED), ("20:25:00", Reason.GOAL_FORCED)]
    assert sc.on("hp")


def test_device_back_from_unavailable_switched_on_takes_the_normal_stop_path() -> None:
    # off on insufficient surplus, then it reboots and comes back on (its power-on default): no outside-switch lock,
    # it is stopped after its deactivation delay
    sc = Scenario(devices=[basic("heater", 1000, min_on="30m", deactivate="2m", override="60m")], smoothing="0s")
    sc.grid(500).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    sc.unavailable("heater").switch("heater", on=True)
    sc.run_until("12:05:30")
    sc.unavailable("heater", value=False)
    sc.engine.ingest_on_state("switch.heater", True, sc.now)
    sc.run_until("12:10:00")
    assert [d for d in sc.decisions(uid="heater") if d.reason is Reason.SWITCHED_EXTERNALLY] == []
    assert _returned(sc, "heater") == ["Came back from unavailable switched on at 12:05."]
    assert sc.rt("heater").lock_reason is not LockReason.EXTERNAL
    stopping = sc.explain("heater", "12:06:00")
    assert stopping.reason is Reason.WAITING_DEACTIVATION_DELAY
    offs = [(sc.local(t), c.cls, c.reason) for t, c in sc.command_objects("heater") if c.kind is CommandKind.TURN_OFF]
    assert offs == [("12:07:35", CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)]


def test_short_unavailable_spell_between_cycles_counts_as_returned() -> None:
    # the entity was unavailable for a moment between two cycles: no step saw it, the ingested state did
    hp = basic("hp", 2000, min_off="5m", goal=goal(True, False, latest_start="20:00"))
    sc = Scenario(devices=[hp], start="2026-07-01 19:50:00", smoothing="0s")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("20:20:00")
    sc.engine.ingest_on_state("switch.hp", None, sc.t("20:20:01"))
    sc.at("20:20:02").switch("hp", on=False)
    sc.run_until("20:21:00")
    assert _returned(sc, "hp") == ["Came back from unavailable switched off at 20:20."]
    assert not sc.result().goals["hp"].forcing_closed
