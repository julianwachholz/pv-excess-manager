"""Surplus and cascade (4.3-4.5): pools, priority order, reservations, commitments and command selection."""

from datetime import timedelta

import pytest

from custom_components.pv_excess_manager.core.allocation import Outcome, select_commands
from custom_components.pv_excess_manager.core.models import (
    Command,
    CommandClass,
    CommandKind,
    DataStatus,
    Phase,
    Quality,
    Reason,
)
from tests.core.scenario import Scenario, basic, goal, selfreg, variable


def test_pool_invariant_to_own_switching() -> None:
    sc = Scenario(devices=[basic("heater", 2000)])
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    assert sc.commands() == [("12:00:05", "heater", "turn_on")]
    pools = {s.result.snapshot.pool_fast_w for s in sc.steps if s.result.snapshot.status is DataStatus.OK}
    assert pools == {2600}  # the heater's draw is credited back at the meter's time
    assert sc.max_grid("12:00:30") == -600

    # also across a ramp, a stop and variable power steps
    sc = Scenario(
        devices=[
            basic("heater", 2000, ramp="20s", usable=lambda s: s.now < s.t("12:03:00")),
            variable("rod", 500, 2000, step=250, priority=90),
        ]
    )
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:06:00")
    assert sc.commands() == [
        ("12:00:05", "heater", "turn_on"),
        ("12:00:35", "rod", "turn_on"),
        ("12:03:00", "heater", "turn_off"),
        ("12:03:20", "rod", "set_power"),
    ]
    assert len({v for _, v in sc.grid_log}) > 2  # the meter saw the switching
    pools = {s.result.snapshot.pool_fast_w for s in sc.steps if s.result.snapshot.status is DataStatus.OK}
    assert pools == {2600}


def test_start_needs_latest_frame_confirmation() -> None:
    sc = Scenario(devices=[basic("heater", 2000, activate="70s")])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.at("12:01:00").grid(-500)  # the next frame (12:01:06) shows a cloud
    sc.run_until("12:03:00")
    explanation = sc.explain("heater", "12:01:15")  # activation delay complete
    assert explanation.reason is Reason.SURPLUS_NOT_CONFIRMED
    assert explanation.pool_w is not None
    assert explanation.pool_w >= 2000  # the smoothed pool is still high
    assert explanation.pool_fast_w == 500
    assert sc.commands() == []


def test_no_lower_start_on_cloud_edge_after_self_regulating() -> None:
    edge = "12:05:35"
    sc = Scenario(
        devices=[
            selfreg("car", priority=10, usable=lambda s: s.now >= s.t(edge)),
            basic("dryer", 300, priority=50, usable=lambda s: s.now >= s.t(edge)),
        ]
    )
    sc.grid(-4500).battery(0, lag="1s").soc(80)
    sc.at("12:05:00").grid(-1500)  # cloud edge: the frame at 12:05:35 shows 1500 W
    sc.run_until("12:07:00")
    at_edge = sc.result(edge)
    assert at_edge.snapshot.frame_new
    assert at_edge.snapshot.pool_w is not None
    assert at_edge.snapshot.pool_w > 4000
    assert at_edge.snapshot.pool_fast_w == 1500
    assert at_edge.budgets["car"] == 1500
    assert sc.commands("dryer") == []
    assert sc.explain("dryer", edge).reason in (Reason.SURPLUS_INSUFFICIENT, Reason.SURPLUS_NOT_CONFIRMED)


def test_cascade_priority_and_name_tiebreak() -> None:
    sc = Scenario(
        devices=[
            basic("c_dev", 1000, priority=20),
            basic("a_dev", 1000, priority=20),
            basic("b_dev", 1000, priority=10),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:03:00")
    assert [c[1] for c in sc.commands()] == ["b_dev", "a_dev"]
    explanation = sc.explain("c_dev")
    assert explanation.phase is Phase.OFF
    assert explanation.reason is Reason.SURPLUS_INSUFFICIENT
    assert explanation.claimed_by == (("B Dev", 1000.0),)  # A Dev has the same priority
    assert "B Dev took 1,000 W" in str(explanation.params["claimed_by"])


def test_reservation_while_waiting_activation_delay() -> None:
    sc = Scenario(devices=[basic("heater", 2000, activate="2m", priority=10), basic("dryer", 300, priority=50)])
    sc.grid(-2100).battery(0, lag="1s").soc(80)
    sc.run_until("12:04:00")
    waiting = sc.explain("heater", "12:01:00")
    assert waiting.phase is Phase.STARTING
    assert waiting.reason is Reason.WAITING_ACTIVATION_DELAY
    assert waiting.claim_w == 2000
    dryer = sc.explain("dryer", "12:01:00")
    assert dryer.reason is Reason.SURPLUS_INSUFFICIENT
    assert dryer.pool_w == 100
    assert sc.commands() == [("12:02:05", "heater", "turn_on")]


def test_locked_off_device_reserves_only_near_start() -> None:
    far = Scenario(
        devices=[
            basic("heater", 2000, activate="2m", min_off="10m", override="0s", priority=10, initially_on=True),
            basic("dryer", 500, priority=50),
        ]
    )
    far.grid(-2300).battery(0, lag="1s").soc(80)
    far.at("12:00:10").switch("heater", on=False)  # locked off until 12:10:10
    far.run_until("12:02:00")
    heater = far.explain("heater", "12:01:00")
    assert heater.phase is Phase.LOCKED_OFF
    assert heater.reason is Reason.SWITCHED_EXTERNALLY
    assert heater.claim_w == 0
    assert far.commands() == [("12:00:35", "dryer", "turn_on")]  # the frame of 12:00:33 shows the heater off

    near = Scenario(
        devices=[
            basic("heater", 2000, activate="2m", min_off="1m", override="0s", priority=10, initially_on=True),
            basic("dryer", 500, priority=50),
        ]
    )
    near.grid(-2100).battery(0, lag="1s").soc(80)
    near.at("12:00:10").switch("heater", on=False)  # locked off until 12:01:10, inside the activation delay
    near.run_until("12:03:00")
    heater = near.explain("heater", "12:00:30")
    assert heater.phase is Phase.LOCKED_OFF
    assert heater.claim_w == 2000
    assert near.commands("dryer") == []
    assert near.commands("heater") == [("12:02:15", "heater", "turn_on")]


def test_blocked_device_reserves_nothing() -> None:
    sc = Scenario(devices=[basic("heater", 2000, priority=10, usable=False), basic("dryer", 300, priority=50)])
    sc.grid(-500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    heater = sc.explain("heater")
    assert heater.phase is Phase.BLOCKED
    assert heater.reason is Reason.NOT_USABLE
    assert heater.claim_w == 0
    assert sc.commands() == [("12:00:05", "dryer", "turn_on")]


def test_committed_lower_device_prevents_import() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 1000, priority=10, usable=lambda s: s.now >= s.t("12:01:00")),
            basic("dryer", 1000, priority=90, min_on="30m"),
        ]
    )
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:20:00")
    assert sc.commands() == [("12:00:05", "dryer", "turn_on")]
    heater = sc.explain("heater")
    assert heater.reason is Reason.SURPLUS_INSUFFICIENT
    assert heater.pool_w == 500  # the committed dryer is handled first
    assert sc.explain("dryer").phase is Phase.ON
    assert sc.max_grid() <= 0


def test_one_surplus_command_per_cycle_decrease_first() -> None:
    sc = Scenario(devices=[basic("high", 1000, priority=10), basic("low", 1000, priority=90)])
    sc.grid(-2200).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.on("high")
    assert sc.on("low")
    sc.at("12:01:30").grid(500)  # deep cloud: both are uncovered at the frame of 12:01:39
    sc.run_until("12:03:00")
    stops = sc.commands(kinds=[CommandKind.TURN_OFF])
    # the smoothed pool uncovers the lower device first; one surplus command per settled frame
    assert stops == [("12:01:45", "low", "turn_off"), ("12:02:15", "high", "turn_off")]
    assert sc.explain("high", "12:02:10").reason is Reason.WAITING_FOR_METER

    def outcome(uid: str, kind: CommandKind, reason: Reason, *, decrease: bool) -> Outcome:
        cmd = Command(uid, kind, CommandClass.SURPLUS, None, reason)
        return Outcome(Phase.ON, reason, command=cmd, decrease=decrease)

    outcomes = {
        "a": outcome("a", CommandKind.TURN_ON, Reason.SURPLUS_SUFFICIENT, decrease=False),
        "b": outcome("b", CommandKind.TURN_OFF, Reason.SURPLUS_INSUFFICIENT, decrease=True),
        "c": outcome("c", CommandKind.TURN_OFF, Reason.DISPLACED, decrease=True),
        "d": outcome("d", CommandKind.SET_POWER, Reason.POWER_CHANGED, decrease=True),
    }
    order = ["a", "b", "c", "d"]
    issued = select_commands(outcomes, order, status=DataStatus.OK, settled=True).issued
    assert [c.uid for c in issued] == ["c"]  # displacement stop first
    del outcomes["c"]
    issued = select_commands(outcomes, ["a", "b", "d"], status=DataStatus.OK, settled=True).issued
    assert [c.uid for c in issued] == ["d"]  # then decreases from the lowest priority up
    issued = select_commands({"a": outcomes["a"]}, ["a"], status=DataStatus.HOLD, settled=True).issued
    assert issued == []
    waiting = select_commands(outcomes, ["a", "b", "d"], status=DataStatus.OK, settled=False)
    assert waiting.issued == []
    assert waiting.waiting_for_meter == ["a", "b", "d"]


def test_wait_for_meter_after_switching() -> None:
    sc = Scenario(devices=[basic("a", 1000, priority=10), basic("b", 1000, priority=20)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.commands() == [("12:00:05", "a", "turn_on"), ("12:00:35", "b", "turn_on")]
    waiting = sc.explain("b", "12:00:20")
    assert waiting.reason is Reason.WAITING_FOR_METER
    assert waiting.params["device"] == "A"
    assert waiting.phase is Phase.STARTING


def test_immediate_commands_bypass_limits() -> None:
    sc = Scenario(
        devices=[
            basic("a", 1000, priority=10, usable=lambda s: s.now < s.t("12:00:40")),
            basic("b", 1000, priority=20),
            basic("c", 300, priority=30, deactivate="10m", usable=lambda s: s.now < s.t("12:03:30")),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:40")
    assert sc.commands() == [("12:00:05", "a", "turn_on"), ("12:00:35", "b", "turn_on"), ("12:00:40", "a", "turn_off")]
    assert sc.explain("c", "12:00:40").reason is Reason.WAITING_FOR_METER  # surplus start waits, the stop did not
    sc.run_until("12:02:00")
    assert sc.on("c")
    sc.drop("grid", until="12:10:00")  # data hold from the next poll on
    sc.run_until("12:04:00")
    assert sc.result("12:03:30").snapshot.status is DataStatus.HOLD
    assert ("12:03:30", "c", "turn_off") in sc.commands()  # not usable: immediate, in hold, no deactivation delay
    hold = sc.result("12:03:30")
    assert all(c.cls is CommandClass.IMMEDIATE for c in hold.commands)


def test_stopped_running_device_uncovered() -> None:
    sc = Scenario(devices=[basic("heater", 1000, deactivate="2m")])
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    assert sc.on("heater")
    sc.drop("grid", until="13:00:00")  # last OK at 12:01:05 (the poll of 12:01:06 is unavailable)
    sc.run_until("12:07:00")
    statuses = {s.at: s.result.snapshot.status for s in sc.steps}
    assert statuses[sc.t("12:02:00")] is DataStatus.HOLD
    assert sc.explain("heater", "12:02:00").reason is Reason.DATA_HOLD
    first_stopped = min(t for t, status in statuses.items() if status is DataStatus.STOPPED)
    assert sc.local(first_stopped) == "12:03:05"  # hold lasts 120 s after the last OK step
    stopping = sc.explain("heater", "12:04:00")
    assert stopping.phase is Phase.STOPPING
    assert stopping.reason is Reason.WAITING_DEACTIVATION_DELAY
    assert sc.commands("heater", kinds=[CommandKind.TURN_OFF]) == [("12:05:05", "heater", "turn_off")]
    assert sc.result("12:04:00").snapshot.inputs["grid"].quality is Quality.UNAVAILABLE


def test_select_commands_starting_issues_nothing() -> None:
    cmd = Command("x", CommandKind.TURN_OFF, CommandClass.IMMEDIATE, None, Reason.NOT_USABLE)
    outcomes = {"x": Outcome(Phase.STOPPING, Reason.NOT_USABLE, command=cmd, decrease=True)}
    assert select_commands(outcomes, ["x"], status=DataStatus.STARTING, settled=True).issued == []
    assert select_commands(outcomes, ["x"], status=DataStatus.HOLD, settled=False).issued == [cmd]


def test_unavailable_device_last_seen_on_claims_its_keep() -> None:
    # "big" keeps drawing while its entity is unavailable: its credit stays in the pools, so it must claim it,
    # or "low" would count that draw as surplus while the house imports 1000 W
    sc = Scenario(
        devices=[
            basic("big", 1500, priority=10, initially_on=True),
            basic("low", 1000, priority=50, initially_on=True, deactivate="2m"),
        ]
    )
    sc.grid(-1500).battery(0, lag="1s").soc(80)  # 1000 W import with both on
    sc.run_until("12:01:00")
    sc.unavailable("big")
    sc.run_until("12:06:00")
    big = sc.explain("big")
    assert big.phase is Phase.DEVICE_UNAVAILABLE
    assert big.claim_w == 1500
    assert sc.commands() == [("12:02:05", "low", "turn_off")]  # its deactivation delay ran out
    assert sc.max_grid("12:04:00") <= 0


def test_device_unmanaged_between_frames_keeps_free_power_unchanged() -> None:
    # the pump leaves management between two frames 66 s apart and keeps running: its draw is still in the frame
    # and is house load now, so the rod may not grow into it
    sc = Scenario(devices=[basic("pump", 1000, priority=10), variable("rod", 500, 2500, step=500, priority=50)])
    sc.grid(-2700, every="66s").battery(0, every="66s", lag="1s").soc(80)
    sc.run_until("12:10:00")
    assert sc.rt("rod").setpoint_w == 1500
    sc.manage("pump", managed=False)
    sc.run_until("12:12:30")
    assert sc.commands("rod") == [("12:01:10", "rod", "turn_on")]
    assert sc.explain("rod", "12:10:05").free_w == 200
    assert sc.max_grid("12:10:00") <= 0


def test_surplus_starts_by_priority_whatever_the_phase() -> None:
    # the rod (priority 90) is goal-forced (committed, Phase A); the pump (priority 10) gets the single surplus slot
    sc = Scenario(
        devices=[
            variable("rod", 500, 3000, step=250, priority=90, goal=goal(True, False, latest_start="12:01")),
            basic("pump", 1000, priority=10, usable=False),
        ]
    )
    sc.grid(200).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    sc.grid(-5000).set("pump", usable=True)
    sc.run_until("12:04:00")
    # at 12:02:50 both have a funded surplus command waiting for the meter; the pump comes first
    assert sc.explain("rod", "12:02:45").reason is Reason.WAITING_FOR_METER
    assert sc.explain("pump", "12:02:45").reason is Reason.WAITING_FOR_METER
    surplus = [(sc.local(at), c.uid) for at, c in sc.command_objects() if c.cls is CommandClass.SURPLUS]
    assert surplus[1:] == [("12:02:50", "pump"), ("12:03:20", "rod")]


def test_on_change_only_meter_no_phantom_credit_after_switch_off() -> None:
    # an on-change-only grid meter reports because the boiler was switched off a second earlier: its draw is no
    # longer in that reading, so the frame must not credit it (a phantom credit would last until the meter changes
    # again and fund a restart the surplus does not cover)
    sc = Scenario(
        devices=[basic("boiler", 1000, initially_on=True, override="0s", deactivate="10m")],
        battery=False,
        on_change_only=["grid"],
    )
    sc.grid(-500).soc(80)  # 500 W surplus: the boiler runs partly on the grid, inside its deactivation delay
    sc.run_until("12:02:10")
    sc.tick(timedelta(seconds=1))
    sc.switch("boiler", on=False)  # outside the integration at 12:02:11, no lock; the meter reports at 12:02:12
    sc.run_until("12:06:00")
    frame = sc.result("12:02:16").snapshot.frame
    assert frame is not None
    assert frame.as_of == sc.t("12:02:10")
    assert frame.credits["boiler"] == 0
    assert frame.pool_fast_w == 500
    assert sc.commands() == []  # no restart on 500 W
    assert sc.explain("boiler").reason is Reason.SURPLUS_INSUFFICIENT
    assert sc.max_grid("12:02:12") <= 0


@pytest.mark.parametrize(("battery_every", "smoothing"), [("33s", "0s"), ("66s", "60s")])
def test_fast_grid_with_slow_battery_waits_for_a_battery_reading_after_the_switch(
    battery_every: str, smoothing: str
) -> None:
    # a 1 s grid meter and a battery polled every 33 s that holds the grid at 0: a frame closed on the grid alone
    # still has the battery charging at its rate from before the switch, so it shows the started device's draw a
    # second time. The meter has settled only once the battery reported after the switch too
    devices = [basic("a", 2000, priority=10, min_on="30m"), basic("b", 2000, priority=20, min_on="30m")]
    sc = Scenario(devices=devices, battery_model=(5000, 5000), smoothing=smoothing)
    sc.grid(0, every="1s", lag="0s").battery(0, every=battery_every, lag="0s").soc(80)
    sc.house(load=500, pv=3000)  # 2,500 W surplus, all of it into the battery
    sc.run_until("12:45:00")
    assert sc.commands() == [("12:00:05", "a", "turn_on")]
    if smoothing == "0s":  # the frame of 12:00:20 shows the phantom; it waits for the battery
        assert sc.explain("b", "12:00:20").reason is Reason.WAITING_FOR_METER
    assert sc.explain("b").reason is Reason.SURPLUS_INSUFFICIENT


def test_on_change_only_battery_is_not_waited_for_after_a_switch() -> None:
    # a battery reading that only reports changes and stays at 0 says nothing after a switch; waiting for it would
    # hold every further start for the maximum settle time
    devices = [basic("a", 2000, priority=10), basic("b", 2000, priority=20)]
    sc = Scenario(devices=devices, on_change_only=["battery"], smoothing="0s")
    sc.grid(-5000, every="1s", lag="0s").battery(0, lag="0s").soc(80)
    sc.run_until("12:02:00")
    starts = [(at, uid) for at, uid, kind in sc.commands() if kind == "turn_on"]
    assert [uid for _, uid in starts] == ["a", "b"]
    assert sc.t(starts[1][0]) - sc.t(starts[0][0]) <= timedelta(seconds=30)
