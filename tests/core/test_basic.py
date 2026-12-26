"""basic (on/off) devices (4.6): delays, locks, ramp, standby, runtime limits, unknown power."""

from datetime import datetime, timedelta

from custom_components.pv_excess_manager.core.models import CommandClass, CommandKind, Phase, Reason
from tests.core.scenario import Scenario, basic


def test_activation_delay_start_reset_complete() -> None:
    sc = Scenario(devices=[basic("heater", 1000, activate="2m")], smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:05")
    assert sc.rt("heater").activate_since == sc.t("12:00:05")  # started with the first frame
    sc.grid(-500).run_until("12:01:40")  # the frame of 12:01:39 shows too little surplus
    assert sc.explain("heater").reason is Reason.SURPLUS_INSUFFICIENT
    assert sc.rt("heater").activate_since is None  # reset
    sc.grid(-1500).run_until("12:05:00")  # back from the frame of 12:02:12 on
    waiting = sc.explain("heater", "12:03:00")
    assert waiting.reason is Reason.WAITING_ACTIVATION_DELAY
    assert waiting.params["remaining"] == 75  # started again at 12:02:15
    assert waiting.until == sc.t("12:04:15")
    assert sc.commands() == [("12:04:15", "heater", "turn_on")]


def test_deactivation_delay_and_min_on_background_timer() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="10m", deactivate="3m")], smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    sc.grid(500).run_until("12:12:00")  # uncovered from the frame of 12:02:12 on
    locked = sc.explain("heater", "12:03:00")
    assert locked.phase is Phase.LOCKED_ON
    assert locked.reason is Reason.MIN_ON_TIME
    assert locked.until == sc.t("12:10:05")
    assert sc.rt("heater").off_since is not None
    # the deactivation timer ran in the background and was complete when the lock ended
    assert sc.commands() == [("12:00:05", "heater", "turn_on"), ("12:10:05", "heater", "turn_off")]


def test_deactivation_delay_resets_when_covered_again() -> None:
    sc = Scenario(devices=[basic("heater", 1000, deactivate="2m")], smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.grid(500).run_until("12:02:00")
    stopping = sc.explain("heater")
    assert stopping.phase is Phase.STOPPING
    assert stopping.reason is Reason.WAITING_DEACTIVATION_DELAY
    sc.grid(-1500).run_until("12:03:00")
    assert sc.explain("heater").reason is Reason.SURPLUS_SUFFICIENT
    assert sc.rt("heater").deactivate_since is None
    assert sc.commands(kinds=[CommandKind.TURN_OFF]) == []


def test_min_off_lock() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_off="5m")], smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    sc.grid(500).run_until("12:01:20")
    sc.grid(-1500).run_until("12:07:00")
    locked = sc.explain("heater", "12:03:00")
    assert locked.phase is Phase.LOCKED_OFF
    assert locked.reason is Reason.MIN_OFF_TIME
    assert locked.until == sc.t("12:06:10")
    assert locked.claim_w == 0  # cannot start within its (zero) activation delay
    assert sc.commands() == [
        ("12:00:05", "heater", "turn_on"),
        ("12:01:10", "heater", "turn_off"),
        ("12:06:10", "heater", "turn_on"),
    ]


def test_ramp_reservation_per_device_grace() -> None:
    def scenario(grace: str) -> Scenario:
        sc = Scenario(
            devices=[
                basic("heat_pump", 2000, priority=10, ramp="5m", ramp_grace=grace),
                basic("dryer", 600, priority=50),
            ]
        )
        sc.grid(-2500).battery(0, lag="1s").soc(80)
        return sc.run_until("12:08:00")

    long_grace = scenario("10m")
    ramping = long_grace.explain("heat_pump", "12:02:00")
    assert ramping.credit_w == 0  # not drawing yet
    assert ramping.keep_w == 2000  # reserved while ramping
    assert long_grace.commands() == [("12:00:05", "heat_pump", "turn_on")]
    assert long_grace.max_grid() <= 0

    short_grace = scenario("1m")
    assert ("dryer", "turn_on") in [(c[1], c[2]) for c in short_grace.commands()]
    assert short_grace.max_grid() > 0  # without the reservation the dryer took the heat pump's power


def test_no_sensor_credit_zero_during_ramp() -> None:
    sc = Scenario(devices=[basic("heat_pump", 2000, sensor=None, ramp="3m", ramp_grace="3m")])
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:06:00")
    assert sc.commands() == [("12:00:05", "heat_pump", "turn_on")]
    early = sc.result("12:02:40").snapshot.frame
    assert early is not None
    assert early.credits["heat_pump"] == 0  # as of 12:02:31, not ramped up
    assert sc.explain("heat_pump", "12:02:40").keep_w == 2000
    late = sc.result("12:04:00").snapshot.frame
    assert late is not None
    assert late.credits["heat_pump"] == 2000
    assert sc.result("12:04:00").snapshot.pool_fast_w == 2500
    assert sc.max_grid() <= 0


def test_standby_latch_until_reset() -> None:
    sc = Scenario(devices=[basic("dryer", 300, standby=50, ramp_grace="1m")], start="2026-07-02 04:50:00")
    sc.grid(-1000).battery(0, lag="1s").soc(80)
    sc.run_until("04:53:00")
    assert sc.on("dryer")
    sc.power("dryer", 10).run_until("04:58:00")  # finished: standby draw
    stops = sc.commands("dryer", kinds=[CommandKind.TURN_OFF])
    assert len(stops) == 1
    stop = next(c for _, c in sc.command_objects("dryer") if c.kind is CommandKind.TURN_OFF)
    assert stop.cls is CommandClass.IMMEDIATE
    assert stop.reason is Reason.STANDBY_LATCHED
    latched = sc.explain("dryer", "04:57:00")
    assert latched.phase is Phase.BLOCKED
    assert latched.reason is Reason.STANDBY_LATCHED
    assert datetime.fromisoformat(str(latched.params["reset"])) == sc.t("05:00:00")
    assert sc.rt("dryer").standby_latched
    sc.power("dryer", -1).run_until("05:02:00")  # new goal day at 05:00
    assert not sc.rt("dryer").standby_latched
    assert sc.commands("dryer")[-1] == ("05:00:00", "dryer", "turn_on")


def test_standby_only_after_ramp_grace() -> None:
    sc = Scenario(devices=[basic("heat_pump", 2000, standby=50, ramp_grace="5m", min_on="0s")])
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.power("heat_pump", 5)  # the contact is closed but the heat pump does not draw (yet)
    sc.run_until("12:10:00")
    stops = [(t, c) for t, c in sc.command_objects("heat_pump") if c.kind is CommandKind.TURN_OFF]
    assert len(stops) == 1
    at, cmd = stops[0]
    assert cmd.reason is Reason.STANDBY_LATCHED
    # on at 12:00:06; measured low after the ramp grace (12:05:06) for STANDBY_CONFIRM (60 s)
    assert sc.t("12:06:06") <= at <= sc.t("12:06:15")


def test_standby_disabled_on_shared_sensor() -> None:
    shared = "sensor.heat_pump_power"
    sc = Scenario(
        devices=[
            basic("heat_pump", 2000, sensor=shared, standby=50, ramp_grace="1m", priority=10),
            basic("aux_heater", 3000, sensor=shared, managed=False),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.power("heat_pump", 5)
    sc.run_until("12:10:00")
    assert sc.commands() == [("12:00:05", "heat_pump", "turn_on")]
    assert not sc.rt("heat_pump").standby_latched


def test_max_runtime_stops_after_min_on() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="10m", max_runtime="5m")])
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:12:00")
    locked = sc.explain("heater", "12:07:00")
    assert locked.phase is Phase.LOCKED_ON
    assert locked.reason is Reason.MIN_ON_TIME
    assert locked.params["short"] is True  # stop pending
    off = [(t, c) for t, c in sc.command_objects("heater") if c.kind is CommandKind.TURN_OFF]
    assert [(sc.local(t), c.cls, c.reason) for t, c in off] == [
        ("12:10:05", CommandClass.IMMEDIATE, Reason.MAX_RUNTIME_REACHED)
    ]
    blocked = sc.explain("heater")
    assert blocked.phase is Phase.BLOCKED
    assert blocked.reason is Reason.MAX_RUNTIME_REACHED
    assert sc.rt("heater").runtime_today >= timedelta(minutes=10)


def test_unusable_stops_after_min_on() -> None:
    sc = Scenario(devices=[basic("heater", 1000, min_on="10m", usable=lambda s: s.now < s.t("12:02:00"))])
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:12:00")
    assert sc.explain("heater", "12:05:00").phase is Phase.LOCKED_ON
    off = [(sc.local(t), c.reason) for t, c in sc.command_objects("heater") if c.kind is CommandKind.TURN_OFF]
    assert off == [("12:10:05", Reason.NOT_USABLE)]
    assert sc.explain("heater").reason is Reason.NOT_USABLE


def test_unusable_template_error_blocks() -> None:
    sc = Scenario(devices=[basic("heater", 1000, usable=False, errors=("check_usable_template",))])
    sc.grid(-1500).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    explanation = sc.explain("heater")
    assert explanation.phase is Phase.BLOCKED
    assert explanation.reason is Reason.TEMPLATE_ERROR
    assert explanation.params["key"] == "check_usable_template"


def test_power_unknown_treated_as_house_load() -> None:
    sc = Scenario(devices=[basic("heater", 1000)])
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    sc.drop_power("heater", until="13:00:00").run_until("12:10:00")
    held = sc.result("12:06:00").snapshot.frame
    assert held is not None
    assert held.credits["heater"] == 1000  # last valid value for `hold`
    assert "heater" in held.power_held
    unknown = sc.result("12:09:00").snapshot.frame
    assert unknown is not None
    assert "heater" in unknown.power_unknown
    assert unknown.credits["heater"] == 0
    assert unknown.pool_fast_w == 1500  # its draw counts as house load
    explanation = sc.explain("heater", "12:09:00")
    assert explanation.keep_w == 0
    assert explanation.reason is Reason.SURPLUS_SUFFICIENT  # still covered: no import
    assert sc.on("heater")


def test_power_sensor_back_after_long_dropout_does_not_stop_the_device() -> None:
    # 1000 W drawn steadily on 1400 W of steady export; the sensor is unavailable for longer than `hold`. The frames
    # without its credit must not drag the smoothed pool below its draw once the credit is back (section 0)
    sc = Scenario(devices=[basic("boiler", 1000, deactivate="0s")])
    sc.grid(-1400).battery(0, lag="1s").soc(80)
    sc.run_until("12:30:00")
    sc.drop_power("boiler", until="12:33:00").run_until("12:40:00")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    assert sc.on("boiler")
    for step in sc.steps:
        if step.at >= sc.t("12:30:00"):
            explanation = step.result.explanations["boiler"]
            assert explanation.pool_w is not None
            assert explanation.pool_w >= explanation.keep_w, sc.local(step.at)


def test_on_change_only_power_sensor_keeps_its_constant_reading() -> None:
    # a plug that reports only changes: its latest report, however old, is the draw (credit, keep, standby,
    # measured value), never "unknown" or "held"
    sc = Scenario(
        devices=[
            basic("heater", 1000, power_on_change=True, standby=50, ramp_grace="1m", priority=10),
            basic("plug", 500, draw=20, power_on_change=True, standby=50, ramp_grace="1m", priority=20),
        ]
    )
    sc.reported_once("heater", 0.0, ago="10h").reported_once("plug", 0.0, ago="10h")
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:40:00")
    heater = sc.explain("heater")
    assert heater.phase is Phase.ON
    assert heater.credit_w == 1000  # reported once, at 12:00:07
    assert heater.keep_w == 1000
    frame = sc.result().snapshot.frame
    assert frame is not None
    assert "heater" not in frame.power_unknown
    assert "heater" not in frame.power_held
    assert sc.rt("heater").last_power_w == 1000
    assert sc.rt("heater").last_power_at == sc.t("12:00:07")
    assert not sc.rt("heater").standby_latched
    assert sc.commands("heater") == [("12:00:05", "heater", "turn_on")]
    # the plug's constant 20 W is a real measurement below its standby power: latched after ramp grace + 60 s
    assert sc.rt("plug").standby_latched
    assert sc.commands("plug") == [("12:00:35", "plug", "turn_on"), ("12:02:40", "plug", "turn_off")]
