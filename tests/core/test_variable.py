"""variable devices (4.7): quantised levels, power hold, step-down before stop, external setpoints."""

from custom_components.pv_excess_manager.core.kinds import level
from custom_components.pv_excess_manager.core.models import CommandClass, CommandKind, Phase, Reason
from tests.core.scenario import Scenario, basic, goal, variable


def _levels(sc: Scenario, uid: str = "rod") -> list[tuple[str, str, float | None]]:
    return [(sc.local(t), c.kind.value, c.power_w) for t, c in sc.command_objects(uid)]


def test_variable_quantization_and_divide_factor() -> None:
    rod = variable("rod", 500, 2000, step=230, divide=2).spec()
    assert level(499, rod) == 0
    assert level(500, rod) == 500
    assert level(1300, rod) == 500 + 3 * 230
    assert level(5000, rod) == 500 + 6 * 230  # capped at the maximum, whole steps only
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230, divide=2)], smoothing="0s")
    sc.grid(-1300).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    # commands carry watts; the adapter divides by the factor when it writes the power entity
    assert _levels(sc) == [("12:00:05", "turn_on", 1190)]
    assert sc.rt("rod").setpoint_w == 1190


def test_variable_decrease_ignores_power_hold() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230, power_hold="10m")], smoothing="0s")
    sc.grid(-1300).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.grid(-500).run_until("12:02:00")  # the frame of 12:01:06 leaves 500 W for the rod
    assert sc.rt("rod").power_locked_until is not None
    assert sc.rt("rod").power_locked_until > sc.t("12:02:00")  # the hold is still running
    assert _levels(sc) == [("12:00:05", "turn_on", 1190), ("12:01:10", "set_power", 500)]
    decrease = sc.command_objects("rod")[-1][1]
    assert decrease.cls is CommandClass.SURPLUS
    assert sc.explain("rod", "12:01:10").reason is Reason.POWER_CHANGED


def test_variable_increase_respects_power_hold() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230, power_hold="2m")], smoothing="0s")
    sc.grid(-800).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:30")
    sc.grid(-2000).run_until("12:03:00")
    held = sc.explain("rod", "12:01:00")
    assert held.phase is Phase.ON
    assert held.reason is Reason.POWER_HOLD
    assert held.until == sc.t("12:02:05")
    assert _levels(sc) == [("12:00:05", "turn_on", 730), ("12:02:05", "set_power", 1880)]


def test_variable_steps_down_to_minimum_before_stop() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230)], smoothing="0s")
    sc.grid(-1700).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.grid(300).run_until("12:03:00")  # importing even without the rod
    assert _levels(sc) == [
        ("12:00:05", "turn_on", 1650),
        ("12:01:10", "set_power", 500),  # first down to the minimum
        ("12:01:40", "turn_off", None),  # then the normal stop path on the next settled frame
    ]
    assert sc.command_objects("rod")[-1][1].reason is Reason.SURPLUS_INSUFFICIENT


def test_variable_external_setpoint_adopted() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230)], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    assert sc.rt("rod").setpoint_w == 1880
    sc.plant["rod"].setpoint = 1190  # somebody turned the knob
    sc.run_until("12:05:05")
    adopted = [d for d in sc.decisions("external_change", "rod") if d.context.get("power_w") == 1190]
    assert len(adopted) == 1
    # adopted first, so the increase is computed from 1190 W: free power 2500 - 1880 (frame credit) = 620 W
    assert _levels(sc)[-1] == ("12:05:05", "set_power", 1650)
    sc.run_until("12:08:00")
    current = sc.rt("rod").setpoint_w
    sc.plant["rod"].setpoint = current + 50  # within half a step: no change
    sc.run_until("12:08:05")
    assert sc.rt("rod").setpoint_w == current


def test_variable_start_uses_free_power_and_rises_in_steps() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230)], smoothing="0s")
    sc.grid(-800).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:30")
    sc.grid(-1400).run_until("12:02:00")
    assert _levels(sc) == [("12:00:05", "turn_on", 730), ("12:00:35", "set_power", 1190)]
    increase = sc.command_objects("rod")[-1][1]
    assert increase.kind is CommandKind.SET_POWER
    assert increase.cls is CommandClass.SURPLUS


def test_forced_variable_starts_at_minimum_and_rises_with_surplus() -> None:
    rod = variable("rod", 500, 2000, step=230, goal=goal(True, False, latest_start="20:00"))
    sc = Scenario(devices=[rod], start="2026-07-01 19:59:00", smoothing="0s")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("20:05:00")
    sc.grid(-1500).run_until("20:10:00")
    sc.grid(300).run_until("20:15:00")
    commands = _levels(sc)
    assert commands[0] == ("20:00:00", "turn_on", 500)  # forced at the minimum level
    assert commands[1][1:] == ("set_power", 1420)  # rises with the 1500 W surplus by the normal rules
    assert commands[2][1:] == ("set_power", 500)  # back to the minimum, never off while forced
    assert len(commands) == 3
    assert sc.explain("rod").phase is Phase.FORCED


def test_variable_on_with_unknown_setpoint_stops_under_deficit() -> None:
    # switched on outside the integration without a readable power entity: the setpoint is unknown (0)
    sc = Scenario(devices=[variable("rod", 500, 2000, step=500, override="0s", deactivate="1m")])
    sc.grid(500).battery(0, lag="1s").soc(80)  # importing, no surplus
    sc.run_until("12:00:30")
    sc.power("rod", 1000).switch("rod", on=True)
    sc.run_until("12:05:00")
    assert sc.rt("rod").setpoint_w == 0
    waiting = sc.explain("rod", "12:01:00")
    assert waiting.phase is Phase.STOPPING
    assert waiting.reason is Reason.WAITING_DEACTIVATION_DELAY
    # the minimum level is the reference: level(avail_s) is 0, so the device takes the basic stop path
    assert sc.commands("rod") == [("12:01:35", "rod", "turn_off")]
    assert not sc.on("rod")
    assert sc.max_grid("12:02:00") == 500


def test_variable_adopted_with_unknown_setpoint_stops_in_stopped() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=500, managed=False, deactivate="1m")])
    sc.grid(-1700).battery(0, lag="1s").soc(80)  # house without the rod; with it the meter shows 200 W export
    sc.run_until("12:00:20")
    sc.power("rod", 1500).switch("rod", on=True)
    sc.run_until("12:01:00")
    sc.manage("rod", managed=True)  # already on when it becomes managed: adopted silently, no lock
    sc.run_until("12:03:00")
    running = sc.explain("rod")
    assert running.phase is Phase.ON
    assert running.reason is Reason.SURPLUS_SUFFICIENT  # 200 W export + its own 1500 W cover it
    assert sc.commands("rod") == []
    sc.drop("grid", until="13:00:00")
    sc.run_until("12:10:00")
    stopping = sc.explain("rod", "12:06:00")
    assert stopping.reason is Reason.WAITING_DEACTIVATION_DELAY  # uncovered in `stopped` (4.2)
    assert [(c[1], c[2]) for c in sc.commands("rod")] == [("rod", "turn_off")]
    assert sc.result().snapshot.status.value == "stopped"
    assert not sc.on("rod")


def test_variable_without_sensor_and_unknown_setpoint_credited_minimum() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=500, sensor=False, override="30m")])
    sc.grid(-100).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:30")
    sc.switch("rod", on=True)  # the plant draws its unknown setpoint (0 W); credit uses the minimum level
    sc.run_until("12:05:00")
    explanation = sc.explain("rod")
    assert sc.rt("rod").setpoint_w == 0
    assert explanation.credit_w == 500  # after the ramp grace, like its keep
    assert explanation.keep_w == 500


def test_variable_restart_after_external_off_carries_its_own_keep() -> None:
    # switched off outside the integration between frames, no override lock: its draw is still in the latest
    # frame (keep = credit), so the restart may use that keep plus the free power, and never goes below the minimum
    sc = Scenario(devices=[variable("rod", 500, 2800, step=500, override="0s")])
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:52")
    sc.switch("rod", on=False)
    sc.run_until("12:04:00")
    assert _levels(sc) == [("12:00:05", "turn_on", 2500), ("12:01:55", "turn_on", 2500)]
    assert sc.rt("rod").setpoint_w == 2500


def test_variable_increase_blocked_by_locked_lower_device_is_insufficient() -> None:
    sc = Scenario(
        devices=[
            variable("rod", 500, 2800, step=500, priority=10, usable=lambda s: s.now >= s.t("12:01:00")),
            # under no-grace (a forced run of it ended) its min-on lock does not commit it, but it protects it from
            # displacement
            basic("boiler", 1500, priority=90, min_on="30m", goal=goal(False, True)),
        ]
    )
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")  # the boiler is switched on
    sc.rt("boiler").no_grace = True
    sc.run_until("12:05:00")
    assert sc.rt("boiler").no_grace
    assert _levels(sc) == [("12:01:00", "turn_on", 1000)]
    # the cascade would give the rod 2500 W, but the boiler holds 1500 W of it and cannot give way (4.4 step 2)
    rod = sc.explain("rod")
    assert rod.phase is Phase.ON
    assert rod.reason is Reason.SURPLUS_INSUFFICIENT
    assert rod.params["need"] == 2500
    assert rod.claim_w == 1000
    assert sc.decisions("displacement") == []
    assert sc.explain("boiler").reason is Reason.SURPLUS_SUFFICIENT


def test_committed_variable_grows_only_from_power_left_after_higher_devices() -> None:
    """A lower variable device inside its minimum on time grows at its priority position, not before the cascade."""
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, ramp_grace="0s"),  # deactivation delay 0
            variable("rod", 500, 3000, priority=20, step=250, min_on="30m", ramp_grace="0s"),
        ]
    )
    sc.grid(-2400, every="10s").battery(0, every="10s", lag="1s").soc(80)
    sc.run_until("12:05:00")  # heater on, 400 W left: rod off
    sc.grid(-4900)  # 2500 W more: 2900 W left after the heater, level 2750 for the rod
    sc.run_until("12:10:00")
    assert sc.commands("heater") == [("12:00:05", "heater", "turn_on")]
    assert sc.max_grid() <= 0
    levels = _levels(sc)
    assert levels[0][1] == "turn_on"
    assert len(levels) > 1  # the rod still rises during its minimum on time
    assert all(kind != "turn_off" for _, kind, _ in levels)
    assert max(power or 0 for _, _, power in levels) <= 2750
    assert sc.rt("rod").setpoint_w == 2750


def test_power_step_message_does_not_repeat_itself() -> None:
    sc = Scenario(devices=[variable("rod", 500, 2000, step=230)], smoothing="0s")
    sc.grid(-700).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.grid(-1700).run_until("12:02:00")
    steps = [d.message for d in sc.decisions("command", "rod") if d.reason is Reason.POWER_CHANGED]
    assert steps
    assert all(m.startswith("Power set to") and m.count("Power set to") == 1 for m in steps), steps
