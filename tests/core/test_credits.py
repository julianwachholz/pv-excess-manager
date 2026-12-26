"""Sample histories and as-of credits (3.6)."""

from datetime import timedelta

import pytest

from custom_components.pv_excess_manager.core.credits import (
    CreditDevice,
    PowerValue,
    SampleHistory,
    compute_credits,
    shared_sensors,
)
from custom_components.pv_excess_manager.core.models import Kind, Quality
from tests.conftest import Rig, at, make_device, make_main

HP_POWER = "sensor.heat_pump_power"


def test_sample_history_keeps_window_plus_newest_older_sample() -> None:
    history: SampleHistory[float] = SampleHistory()
    for s in (0, 50, 100, 150, 200, 250, 300):
        history.add(at(s), float(s))
    history.prune(at(300))  # keeps samples from 120 s on, plus the newest older one (100 s)
    assert [sample.value for sample in history] == [100, 150, 200, 250, 300]
    assert history.at_or_before(at(99)) is None
    sample = history.at_or_before(at(149))
    assert sample is not None
    assert sample.value == 100


def test_sample_history_inserts_out_of_order_samples() -> None:
    history: SampleHistory[str] = SampleHistory()
    history.add(at(10), "b")
    history.add(at(0), "a")
    history.add(at(20), "c")
    assert [sample.value for sample in history] == ["a", "b", "c"]
    latest = history.latest
    assert latest is not None
    assert latest.value == "c"


def test_credits_as_of_frame_time() -> None:
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig = Rig(make_main(), [heater])
    rig.switch("heater", -600, on=False)  # the hub ingests every on-state at start
    rig.power("heater", 0, 0)
    rig.meter(0, -2600, 0)
    rig.step(1)

    rig.meter(33, -2600, 0)  # meter poll
    rig.switch("heater", 34, on=True)  # switched on after the poll
    rig.power("heater", 35, 2000)
    snap = rig.step(36)
    frame = snap.frame
    assert frame is not None
    assert snap.frame_new
    assert frame.as_of == at(31)
    assert frame.on_at["heater"] is False
    assert frame.credits["heater"] == 0
    assert snap.pool_fast_w == 2600  # unchanged by our own switching
    assert snap.managed_now_w == 2000  # display value uses the latest readings

    rig.meter(66, -600, 0)  # the meter now sees the heater
    snap = rig.step(67)
    assert snap.frame is not None
    assert snap.frame.on_at["heater"] is True
    assert snap.frame.credits["heater"] == 2000
    assert snap.pool_fast_w == 2600


def test_shared_sensor_split_by_nominal() -> None:
    a = make_device("heat_pump", nominal=2000, sensor=HP_POWER)
    b = make_device("aux_heater", nominal=1000, sensor=HP_POWER)
    on = {"heat_pump": CreditDevice(managed=True, on=True), "aux_heater": CreditDevice(managed=True, on=True)}
    result = compute_credits(at(0), [a, b], on, {HP_POWER: PowerValue(2400)})
    assert result.credits == pytest.approx({"heat_pump": 1600, "aux_heater": 800})
    assert result.total_w == pytest.approx(2400)
    assert shared_sensors([a, b]) == {HP_POWER}

    only_one_on = {**on, "aux_heater": CreditDevice(managed=True, on=False)}
    result = compute_credits(at(0), [a, b], only_one_on, {HP_POWER: PowerValue(2400)})
    assert result.credits == pytest.approx({"heat_pump": 2400, "aux_heater": 0})


def test_unmanaged_member_nominal_subtracted() -> None:
    hp = make_device("heat_pump", nominal=2000, sensor=HP_POWER)
    aux = make_device("aux_heater", nominal=3300, sensor=HP_POWER)
    devices = {
        "heat_pump": CreditDevice(managed=True, on=True),
        "aux_heater": CreditDevice(managed=False, on=True),
    }
    result = compute_credits(at(0), [hp, aux], devices, {HP_POWER: PowerValue(5000)})
    assert result.credits == pytest.approx({"heat_pump": 1700})  # unmanaged members get no credit
    result = compute_credits(at(0), [hp, aux], devices, {HP_POWER: PowerValue(2500)})
    assert result.credits == pytest.approx({"heat_pump": 0})  # floor 0

    devices["aux_heater"] = CreditDevice(managed=False, on=False)
    result = compute_credits(at(0), [hp, aux], devices, {HP_POWER: PowerValue(2500)})
    assert result.credits == pytest.approx({"heat_pump": 2500})


def test_unknown_power_credit_zero_after_hold() -> None:
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig = Rig(make_main(), [heater])
    rig.switch("heater", -600, on=True)
    rig.power("heater", 0, 1900)
    rig.power("heater", 30, None, Quality.UNAVAILABLE)

    value = rig.builder.power_at("sensor.heater_power", at(100))
    assert value == PowerValue(1900, held=True)  # last valid value younger than hold (120 s)
    assert rig.builder.power_at("sensor.heater_power", at(120)).value is None

    rig.meter(100, -500, 0)
    snap = rig.step(101)
    assert snap.frame is not None
    assert snap.frame.credits["heater"] == 1900
    assert snap.frame.power_held == {"heater"}

    rig.meter(140, -500, 0)
    snap = rig.step(141)
    assert snap.frame is not None
    assert snap.frame.credits["heater"] == 0  # unknown: the draw counts as house load
    assert snap.frame.power_unknown == {"heater"}
    assert snap.pool_fast_w == 500


def test_out_of_range_device_power_is_not_valid() -> None:
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig = Rig(make_main(), [heater])
    rig.power("heater", 0, -30)  # small negative: clamped to 0
    assert rig.builder.power_at("sensor.heater_power", at(1)) == PowerValue(0.0)
    rig.power("heater", 10, -80)  # beyond -50 W: out of range, the last valid value is held
    latest = rig.builder.latest("sensor.heater_power")
    assert latest is not None
    assert latest.quality is Quality.OUT_OF_RANGE
    assert rig.builder.power_at("sensor.heater_power", at(11)) == PowerValue(0.0, held=True)


def test_unsensored_credit_after_ramp_grace() -> None:
    basic = make_device("pump", nominal=800, ramp_grace=timedelta(minutes=3))
    variable = make_device("rod", kind=Kind.VARIABLE, nominal=500, ramp_grace=timedelta(minutes=1))
    devices = {
        "pump": CreditDevice(managed=True, on=True, on_since=at(0)),
        "rod": CreditDevice(managed=True, on=True, on_since=at(0), setpoint_w=1420),
    }
    early = compute_credits(at(59), [basic, variable], devices, {})
    assert early.credits == {"pump": 0, "rod": 0}  # not ramped up yet: assumed not drawing
    mid = compute_credits(at(60), [basic, variable], devices, {})
    assert mid.credits == {"pump": 0, "rod": 1420}
    late = compute_credits(at(180), [basic, variable], devices, {})
    assert late.credits == {"pump": 800, "rod": 1420}
    assert late.power_unknown == frozenset()


def test_off_and_unmanaged_devices_have_no_credit() -> None:
    a = make_device("a", sensor="sensor.a_power")
    b = make_device("b", sensor="sensor.b_power")
    devices = {"a": CreditDevice(managed=True, on=False), "b": CreditDevice(managed=False, on=True)}
    power = {"sensor.a_power": PowerValue(150), "sensor.b_power": PowerValue(900)}
    result = compute_credits(at(0), [a, b], devices, power)
    assert result.credits == {"a": 0}  # standby draw of an off device is house load
    assert result.on_at == {"a": False, "b": True}


def test_self_regulating_device_on_when_managed() -> None:
    car = make_device("wallbox", kind=Kind.SELF_REGULATING, nominal=1380, sensor="sensor.wallbox_power")
    devices = {"wallbox": CreditDevice(managed=True, on=False)}
    result = compute_credits(at(0), [car], devices, {"sensor.wallbox_power": PowerValue(4140)})
    assert result.credits == {"wallbox": 4140}
    assert "wallbox" not in result.on_at

    devices = {"wallbox": CreditDevice(managed=False, on=False)}
    result = compute_credits(at(0), [car], devices, {"sensor.wallbox_power": PowerValue(4140)})
    assert result.credits == {}


def test_on_state_sample_before_as_of_wins_over_observation() -> None:
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig = Rig(make_main(), [heater])
    rig.switch("heater", 0, on=True)
    rig.power("heater", 0, 2000)
    rig.switch("heater", 40, on=False)  # switched off after the poll at 33 s
    rig.meter(33, -500, 0)
    snap = rig.step(41)
    assert snap.frame is not None
    assert snap.frame.on_at["heater"] is True
    assert snap.frame.credits["heater"] == 2000  # its draw is still in the meter reading
    assert snap.managed_now_w == 0
