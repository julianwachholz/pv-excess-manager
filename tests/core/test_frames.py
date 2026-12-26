"""Meter frames, frame checks and the data status (3.3, 3.5)."""

from datetime import timedelta

import pytest

from custom_components.pv_excess_manager.core.models import DataStatus, Phase, Quality, Reason
from custom_components.pv_excess_manager.core.snapshot import PROBLEM_ALL_ZERO, PROBLEM_BALANCE, pv_role
from tests.conftest import BATTERY, GRID, Rig, at, make_main
from tests.core.scenario import Scenario, basic, goal

PV_ROOF = "sensor.roof_pv_power"
PV_BALCONY = "sensor.balcony_pv_power"


def statuses(rig: Rig) -> dict[float, DataStatus]:
    """Map step second -> status."""
    return {(s.at - at(0)).total_seconds(): s.status for s in rig.history}


def spells(rig: Rig, status: DataStatus) -> list[tuple[float, float]]:
    """(first, last) step seconds of each continuous spell in `status`."""
    result: list[tuple[float, float]] = []
    current: list[float] | None = None
    for second, value in statuses(rig).items():
        if value is status:
            if current is None:
                current = [second, second]
            current[1] = second
        elif current is not None:
            result.append((current[0], current[1]))
            current = None
    if current is not None:
        result.append((current[0], current[1]))
    return result


def test_frame_closes_when_all_required_reported_or_after_wait() -> None:
    rig = Rig(make_main())
    rig.grid(0, -2000)
    snap = rig.step(2)
    assert snap.status is DataStatus.STARTING
    assert rig.builder.last_closed_frame is None  # battery has not reported, wait not over

    rig.battery(3, 0)
    snap = rig.step(4)  # every required input reported: closes at once
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert frame.accepted
    assert snap.frame_new
    assert snap.status is DataStatus.OK
    assert frame.closed_at == at(4)
    assert frame.as_of == at(0) - timedelta(seconds=2)  # min(reported) - METER_LAG
    assert snap.pool_fast_w == 2000

    rig.grid(33, -1500)  # the battery does not report this time
    snap = rig.step(38)
    assert not snap.frame_new
    assert snap.pool_fast_w == 2000  # the previous frame is reused between frames
    snap = rig.step(43)  # FRAME_WAIT (10 s) after the frame opened
    assert snap.frame_new
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert frame.battery_w == 0  # latest battery value
    assert frame.as_of == at(31)  # only the grid reported in this frame
    assert snap.pool_fast_w == 1500


def test_grid_unavailable_holds_then_stops_then_recovers() -> None:
    rig = Rig(make_main())

    def readings(s: float) -> None:
        if s in (0, 33):
            rig.meter(s, -2000, 0)
        elif s == 66:
            rig.grid(s, None, Quality.UNAVAILABLE)
            rig.battery(s, 0)
        elif s in (99, 132, 165, 198):
            rig.battery(s, 0)
        elif s == 231:
            rig.meter(s, -1500, 0)

    rig.run(0, 260, every=1, before=readings)
    status = statuses(rig)
    assert status[65] is DataStatus.OK
    assert all(status[s] is DataStatus.HOLD for s in range(66, 185))  # hold = 120 s after last OK (65 s)
    assert all(status[s] is DataStatus.STOPPED for s in range(185, 231))
    assert status[231] is DataStatus.OK  # recovery on the next accepted frame

    hold = rig.history[100]
    assert hold.status is DataStatus.HOLD
    assert hold.frame is not None
    assert hold.pool_fast_w == 2000  # last accepted frame
    assert hold.inputs["grid"].quality is Quality.HELD
    assert hold.inputs["grid"].value == -2000
    assert "grid:unavailable" in hold.problems

    stopped = rig.history[200]
    assert stopped.status is DataStatus.STOPPED
    assert stopped.frame is None
    assert stopped.pool_fast_w == 0
    assert stopped.pool_w == 0
    assert stopped.import_w is None
    assert stopped.export_w is None

    assert rig.history[231].pool_fast_w == 1500


def test_stale_grid_by_last_reported() -> None:
    rig = Rig(make_main())
    rig.meter(0, -2000, 0)  # never reported again
    rig.run(0, 230, every=5)
    status = statuses(rig)
    assert all(status[s] is DataStatus.OK for s in range(0, 91, 5))  # age 90 s is not older than 90 s
    assert all(status[s] is DataStatus.HOLD for s in range(95, 210, 5))  # last OK at 90 s
    assert status[210] is DataStatus.STOPPED
    held = rig.history[19]  # 95 s
    assert "grid:stale" in held.problems
    assert "battery:stale" in held.problems


def test_max_age_none_disables_the_age_check() -> None:
    rig = Rig(make_main(input_max_age=None, soc_max_age=None))
    rig.meter(0, -2000, 0)  # never reported again
    rig.soc(0, 70)
    rig.run(0, 3600, every=60)
    assert set(statuses(rig).values()) == {DataStatus.OK}  # 3.3: a max age of None disables the check
    last = rig.history[-1]
    assert last.soc == 70
    assert last.soc_quality is Quality.OK
    assert last.pool_fast_w == 2000


def test_state_reports_keep_inputs_fresh() -> None:
    rig = Rig(make_main())

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.meter(s, -2000, 0)  # the same value re-reported with a newer last_reported

    rig.run(0, 600, every=5, before=readings)
    assert set(statuses(rig).values()) == {DataStatus.OK}


def test_on_change_only_input_has_no_age_check() -> None:
    rig = Rig(make_main(on_change_only=frozenset({GRID})))
    rig.grid(0, -2000)  # a template sensor that never changes again

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.battery(s, 0)

    rig.run(0, 600, every=5, before=readings)
    assert set(statuses(rig).values()) == {DataStatus.OK}
    assert rig.history[-1].pool_fast_w == 2000


def test_suspect_zero_confirmed_by_second_report() -> None:
    rig = Rig(make_main())
    rig.meter(0, 1500, 0)
    rig.step(1)
    rig.meter(33, 1500, 0)
    rig.step(34)
    rig.meter(66, 0, 200)
    snap = rig.step(67)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert not frame.accepted
    assert "grid:suspect_zero" in frame.problems
    assert snap.status is DataStatus.HOLD
    assert snap.inputs["grid"].quality is Quality.HELD

    rig.meter(99, 0, 200)  # a second report of exactly 0 confirms it
    snap = rig.step(100)
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.grid_w == 0


@pytest.mark.parametrize("grid_every", [30, 65])
def test_suspect_zero_on_change_only_input_accepted_after_confirm(grid_every: int) -> None:
    rig = Rig(make_main(on_change_only=frozenset({BATTERY})))

    def readings(s: float) -> None:
        if s % grid_every == 0:
            rig.grid(s, -500)
        if s == 0:
            rig.battery(s, -2000)  # charging
        if s == 50:
            rig.battery(s, 0)  # battery full: exactly 0, and it never reports again

    rig.run(0, 400, every=5, before=readings)
    assert DataStatus.STOPPED not in statuses(rig).values()
    hold = spells(rig, DataStatus.HOLD)
    assert len(hold) == 1
    first, last = hold[0]
    assert last + 5 - first <= 75  # at most SUSPECT_ZERO_CONFIRM of hold
    assert statuses(rig)[400] is DataStatus.OK
    frame = rig.history[-1].frame
    assert frame is not None
    assert frame.battery_w == 0


def test_production_suspect_zero_confirmed_by_persistence() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.meter(s, 500, 0)
        if s == 0:
            rig.report(PV_ROOF, 3000, s)
        if s == 30:
            rig.report(PV_ROOF, 0, s)  # an on-change-only inverter sensor drops to 0 and never reports again

    rig.run(0, 150, every=5, before=readings)
    by_second = {(s.at - at(0)).total_seconds(): s for s in rig.history}
    suspect = by_second[60]
    assert suspect.inputs[pv_role(PV_ROOF)].quality is Quality.SUSPECT_ZERO
    assert suspect.status is DataStatus.OK  # production unknown: the frame is accepted, consumption not published
    assert suspect.consumption_w is None
    confirmed = by_second[95]  # suspect_zero_confirm = min(75 s, hold / 2) = 60 s after the zero
    assert confirmed.inputs[pv_role(PV_ROOF)].quality is Quality.OK
    last = rig.history[-1]
    assert last.frame is not None
    assert last.frame.production_w == 0
    assert last.consumption_w == 500
    assert set(statuses(rig).values()) == {DataStatus.OK}


def test_suspect_zero_confirm_bounded_by_half_hold() -> None:
    rig = Rig(make_main(hold=timedelta(seconds=40), on_change_only=frozenset({BATTERY})))

    def readings(s: float) -> None:
        if s % 10 == 0:
            rig.grid(s, -500)
        if s == 0:
            rig.battery(s, -2000)
        if s == 30:
            rig.battery(s, 0)

    rig.run(0, 120, every=5, before=readings)
    assert DataStatus.STOPPED not in statuses(rig).values()
    assert statuses(rig)[50] is DataStatus.OK  # confirmed after hold / 2 = 20 s


def test_suspect_zero_glitch_rejected() -> None:
    rig = Rig(make_main())

    def readings(s: float) -> None:
        if s in (0, 33, 99, 132):
            rig.meter(s, 1500, 200)
        elif s == 66:
            rig.meter(s, 0, 200)  # one poll reads 0 (Modbus glitch)

    rig.run(0, 140, every=1, before=readings)
    accepted_grid = {s.frame.grid_w for s in rig.history if s.frame is not None}
    assert 0 not in accepted_grid
    assert rig.builder.last_rejected_frame is not None
    assert "grid:suspect_zero" in rig.builder.last_rejected_frame.problems
    assert statuses(rig)[99] is DataStatus.OK  # the non-zero report clears the suspicion
    assert DataStatus.STOPPED not in statuses(rig).values()


def test_small_previous_value_zero_is_not_suspect() -> None:
    rig = Rig(make_main())
    rig.meter(0, 200, 0)
    rig.step(1)
    rig.meter(33, 0, 150)
    snap = rig.step(34)
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.grid_w == 0


def test_pv_zero_with_export_rejected_by_balance() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 0, 0)  # PV reads 0 while the meter exports 2 kW
    rig.meter(0, -2000, 0)
    snap = rig.step(1)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert not frame.accepted
    assert PROBLEM_BALANCE in frame.problems
    assert PROBLEM_BALANCE in snap.problems
    assert snap.status is DataStatus.STARTING

    rig.report(PV_ROOF, 2600, 33)
    rig.meter(33, -2000, 0)
    snap = rig.step(34)
    assert snap.status is DataStatus.OK
    assert snap.consumption_w == 600


def test_balance_within_tolerance_accepted() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 5000, 0)
    rig.meter(0, -5240, 0)  # consumption -240 W, tolerance max(200, 5 % of 5000) = 250 W
    assert rig.step(1).status is DataStatus.OK
    rig.report(PV_ROOF, 5000, 33)
    rig.meter(33, -5260, 0)  # -260 W is beyond it
    rig.step(34)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert not frame.accepted


def test_balance_counts_battery_unless_production_includes_it() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 1000, 0)
    rig.meter(0, -2000, 1500)  # discharging 1.5 kW: consumption 500 W
    snap = rig.step(1)
    assert snap.status is DataStatus.OK
    assert snap.consumption_w == 500

    rig = Rig(make_main(production_entities=(PV_ROOF,), production_includes_battery=True))
    rig.report(PV_ROOF, 1000, 0)
    rig.meter(0, -2000, 1500)
    rig.step(1)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert PROBLEM_BALANCE in frame.problems


def test_balance_skipped_when_production_offline() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF, PV_BALCONY)))
    rig.report(PV_ROOF, 500, 0)
    rig.report(PV_BALCONY, None, 0, Quality.UNAVAILABLE)
    rig.meter(0, -2000, 0)  # would fail the balance; the balcony inverter is offline, so it is not checked
    snap = rig.step(1)
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.production_w == 500
    assert snap.inputs[pv_role(PV_BALCONY)].quality is Quality.OFFLINE_ZERO
    assert PROBLEM_BALANCE not in snap.problems


def test_production_unknown_skips_balance_and_consumption() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, None, 0, Quality.NOT_NUMERIC)
    rig.meter(0, -2000, 0)
    snap = rig.step(1)
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.production_w is None
    assert snap.consumption_w is None
    assert f"{pv_role(PV_ROOF)}:not_numeric" in snap.problems


def test_persistent_balance_failure_marks_production_untrusted() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))

    def readings(s: float) -> None:
        if s % 33 == 0:
            rig.report(PV_ROOF, 1000 if s < 132 else 3500, s)  # a production sensor reading far too low
            rig.meter(s, -3000, 0)

    rig.run(0, 33, every=1, before=readings)
    assert not rig.state.production_untrusted
    assert statuses(rig)[33] is DataStatus.STARTING  # frames 0 and 33 rejected

    rig.run(34, 66, every=1, before=readings)  # failing for hold / 2 = 60 s
    snap = rig.history[-1]
    assert rig.state.production_untrusted
    assert snap.status is DataStatus.OK
    assert "production_untrusted" in snap.problems
    assert snap.consumption_w is None
    assert snap.frame is not None
    assert snap.frame.production_w is None  # ppv = 0 while untrusted

    rig.run(67, 140, every=1, before=readings)  # production plausible again at 132 s
    snap = rig.history[-1]
    assert not rig.state.production_untrusted
    assert snap.consumption_w == 500
    assert "production_untrusted" not in snap.problems


def test_balance_failure_streak_restarts_after_frames_without_balance_check() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF, PV_BALCONY)))
    rig.report(PV_ROOF, 1000, 0)
    rig.report(PV_BALCONY, 0, 0)
    rig.meter(0, -3000, 0)  # fails the balance
    assert PROBLEM_BALANCE in rig.step(1).problems

    def offline(s: float) -> None:  # the balcony inverter is offline: frames accepted, the balance is not checked
        rig.report(PV_BALCONY, None, s, Quality.UNAVAILABLE)
        rig.report(PV_ROOF, 1000, s)
        rig.meter(s, -3000, 0)

    rig.run(33, 33 * 100, every=33, before=offline)  # 55 min
    assert rig.history[-1].status is DataStatus.OK
    rig.report(PV_BALCONY, 0, 3333)
    rig.report(PV_ROOF, 1000, 3333)
    rig.meter(3333, -3000, 0)
    snap = rig.step(3334)
    # one failing frame after the gap: rejected, production still trusted (3.5: failing on every frame for hold/2)
    assert not rig.state.production_untrusted
    assert PROBLEM_BALANCE in snap.problems
    assert "production_untrusted" not in snap.problems


def test_all_zero_frame_rejected() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 0, 0)
    rig.meter(0, 0, 0)
    rig.step(1)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert not frame.accepted
    assert PROBLEM_ALL_ZERO in frame.problems

    rig = Rig(make_main())  # grid and battery only
    rig.meter(0, 0, 0)
    rig.step(1)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert PROBLEM_ALL_ZERO in frame.problems

    rig = Rig(make_main(battery_entity=None, soc_entity=None))  # a single power input: no all-zero check
    rig.grid(0, 0)
    assert rig.step(1).status is DataStatus.OK


def test_out_of_range_rejected() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 1000, 0)
    rig.meter(0, 50000, 0)
    rig.step(1)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert not frame.accepted
    assert "grid:out_of_range" in frame.problems

    rig.meter(33, -500, -40000)
    rig.step(34)
    frame = rig.builder.last_closed_frame
    assert frame is not None
    assert "battery:out_of_range" in frame.problems

    rig.report(PV_ROOF, -500, 66)  # production below -100 W: unknown, the frame itself is fine
    rig.meter(66, -500, 0)
    snap = rig.step(67)
    assert snap.status is DataStatus.OK
    assert f"{pv_role(PV_ROOF)}:out_of_range" in snap.problems


def test_production_unavailable_counts_zero_at_night() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF, PV_BALCONY)))
    rig.report(PV_ROOF, -20, 0)  # inverter standby reading, clamped to 0
    rig.report(PV_BALCONY, None, 0, Quality.UNAVAILABLE)  # micro-inverter is unavailable at night
    rig.meter(0, 400, 300)
    snap = rig.step(1)
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.production_w == 0
    assert snap.consumption_w == 700  # production known (offline counts as 0 W)
    assert snap.problems == ("soc:missing",)  # offline production is not a problem


def test_soc_dropout_held_gate_unchanged() -> None:
    rig = Rig(make_main())

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.meter(s, -1000, 0)
        if s == 0:
            rig.soc(s, 60)
        if s == 30:
            rig.soc(s, None, Quality.UNAVAILABLE)

    rig.run(0, 180, every=5, before=readings)
    by_second = {(s.at - at(0)).total_seconds(): s for s in rig.history}
    assert by_second[0].soc == 60
    assert by_second[0].soc_quality is Quality.OK
    assert by_second[115].soc == 60  # held while the last valid SOC is younger than hold (120 s)
    assert by_second[115].soc_quality is Quality.HELD
    assert by_second[120].soc is None
    assert by_second[120].soc_quality is Quality.UNAVAILABLE
    assert all(s.status is DataStatus.OK for s in rig.history)  # SOC never affects the data status

    # engine: a held SOC keeps deciding the gate; an unknown SOC closes it for the cycle without changing its state
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50), basic("dryer", 1000, min_soc=40)])
    sc.grid(500).battery(0, lag="1s").soc(45)  # no surplus; 45 % closes the pump's gate, not the dryer's
    sc.run_until("12:00:30")
    sc.drop("soc", until="13:00:00").run_until("12:05:00")  # reports from 12:01 on are unavailable
    held = sc.result("12:01:30")
    assert held.snapshot.soc_quality is Quality.HELD
    assert held.explanations["pump"].reason is Reason.BATTERY_BELOW_MIN
    assert held.explanations["pump"].params["soc"] == 45
    assert held.explanations["dryer"].reason is Reason.SURPLUS_INSUFFICIENT  # its gate is open
    unknown = sc.result("12:03:00")
    assert unknown.snapshot.soc is None
    for uid in ("pump", "dryer"):
        assert unknown.explanations[uid].phase is Phase.BLOCKED
        assert unknown.explanations[uid].reason is Reason.BATTERY_SOC_UNKNOWN
    assert not sc.rt("pump").soc_gate_open  # unchanged: closed before, closed now
    assert sc.rt("dryer").soc_gate_open  # unchanged: open before, open again once the SOC is back
    assert all(s.result.snapshot.status is DataStatus.OK for s in sc.steps)


def test_soc_missing_blocks_only_devices_with_min_soc() -> None:
    rig = Rig(make_main())  # SOC configured but the entity does not exist
    rig.soc(0, None, Quality.MISSING)
    rig.meter(0, -1500, 0)
    snap = rig.step(1)
    assert snap.soc is None
    assert snap.soc_quality is Quality.MISSING
    assert snap.status is DataStatus.OK  # frames and pools do not depend on the SOC
    assert snap.pool_fast_w == 1500

    rig = Rig(make_main(soc_entity=None))  # no SOC configured at all
    rig.meter(0, -1500, 0)
    snap = rig.step(1)
    assert snap.soc is None
    assert snap.soc_quality is Quality.MISSING
    assert "soc" not in snap.inputs
    assert snap.status is DataStatus.OK

    # engine: only the device with a minimum SOC is blocked; the other starts on surplus
    for configured in (True, False):
        sc = Scenario(devices=[basic("pump", 1000, min_soc=30), basic("dryer", 1000)], soc=configured)
        sc.grid(-2500).battery(0, lag="1s")
        if configured:
            sc.silence("soc", until="13:00:00")  # the SOC entity never reports
        sc.run_until("12:02:00")
        pump = sc.explain("pump")
        assert pump.phase is Phase.BLOCKED, configured
        assert pump.reason is Reason.BATTERY_SOC_UNKNOWN, configured
        assert sc.commands() == [("12:00:05", "dryer", "turn_on")], configured


def test_soc_stale_after_max_age() -> None:
    rig = Rig(make_main(soc_max_age=timedelta(seconds=300)))

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.meter(s, -1000, 0)
        if s == 0:
            rig.soc(s, 55)

    rig.run(0, 310, every=5, before=readings)
    assert rig.history[60].soc == 55  # 300 s
    last = rig.history[-1]  # 310 s
    assert last.soc is None
    assert last.soc_quality is Quality.STALE


def test_starting_issues_no_commands() -> None:
    rig = Rig(make_main())
    snap = rig.step(0)
    assert snap.status is DataStatus.STARTING
    assert snap.frame is None
    assert snap.pool_w is None
    assert snap.pool_fast_w is None

    rig = Rig(make_main())
    rig.meter(10, -2000, 0)
    snap = rig.step(11, started=False)  # Home Assistant not started yet
    assert snap.status is DataStatus.STARTING
    assert snap.frame is None
    snap = rig.step(15)  # started: the frame accepted before the start does not count (3.5)
    assert snap.status is DataStatus.STARTING
    rig.meter(20, -2000, 0)
    assert rig.step(21).status is DataStatus.OK

    # engine: no commands at all in starting, not even immediate stops or a forced goal start (4.2, 4.5)
    sc = Scenario(
        devices=[
            basic("heater", 1000, goal=goal(True, False, latest_start="11:00")),  # forced since 11:00
            basic("dryer", 300, usable=False, initially_on=True),  # not usable while on: an immediate stop
        ]
    )
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    for role in ("grid", "battery", "soc"):
        sc.silence(role, until="12:01:00")
    sc.run_until("12:00:55")
    assert all(s.result.snapshot.status is DataStatus.STARTING for s in sc.steps)
    assert sc.commands() == []
    assert sc.explain("heater").reason is Reason.GOAL_FORCED  # wants to start, but nothing is issued
    sc.run_until("12:01:30")  # the first frame closes at 12:01:10 (FRAME_WAIT after the grid report)
    assert sorted(sc.commands()) == [("12:01:10", "dryer", "turn_off"), ("12:01:10", "heater", "turn_on")]


def test_starting_without_frames_stops_after_hold() -> None:
    rig = Rig(make_main())
    rig.run(0, 130, every=5)
    status = statuses(rig)
    assert all(status[s] is DataStatus.STARTING for s in range(0, 120, 5))
    assert status[120] is DataStatus.STOPPED


def test_rejected_latest_frame_holds() -> None:
    rig = Rig(make_main(production_entities=(PV_ROOF,)))
    rig.report(PV_ROOF, 3000, 0)
    rig.meter(0, -2000, 0)
    assert rig.step(1).status is DataStatus.OK
    rig.report(PV_ROOF, 0, 33)  # suspect zero: production unknown, frame still accepted
    rig.meter(33, -2000, 0)
    assert rig.step(34).status is DataStatus.OK
    rig.report(PV_ROOF, 0, 66)  # confirmed zero now fails the balance
    rig.meter(66, -2000, 0)
    snap = rig.step(67)
    assert snap.status is DataStatus.HOLD
    assert PROBLEM_BALANCE in snap.problems
    assert snap.inputs["grid"].quality is Quality.OK  # the grid reading itself is fine


def test_missing_grid_entity() -> None:
    rig = Rig(make_main())
    rig.meter(0, -2000, 0)
    assert rig.step(1).status is DataStatus.OK
    rig.grid(10, None, Quality.MISSING)
    snap = rig.step(11)
    assert snap.status is DataStatus.HOLD
    assert "grid:missing" in snap.problems


def test_no_battery_configured() -> None:
    rig = Rig(make_main(battery_entity=None))
    rig.grid(0, -800)
    snap = rig.step(1)  # the grid is the only required input: closes at once
    assert snap.status is DataStatus.OK
    assert snap.frame is not None
    assert snap.frame.battery_w is None
    assert snap.frame.surplus_w == 800
    assert "battery" not in snap.inputs
