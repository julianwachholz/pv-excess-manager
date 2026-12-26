"""Battery gate (4.1 step 5, 4.6 row 10) and the battery's sign in the surplus."""

import pytest

from custom_components.pv_excess_manager.core import engine as engine_module
from custom_components.pv_excess_manager.core.models import SOC_HYSTERESIS, Phase, Reason
from tests.core.scenario import Scenario, basic


def test_gate_hysteresis_two_percent() -> None:
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50, usable=lambda s: s.now >= s.t("12:03:00"))])
    sc.grid(-2000).battery(0, lag="1s").soc(60, every="10s")
    sc.run_until("12:00:30")
    assert sc.rt("pump").soc_gate_open
    sc.soc(49).run_until("12:01:00")
    assert sc.rt("pump").soc_gate_open  # 49 % is within the 2 % hysteresis
    sc.soc(47.9).run_until("12:01:30")
    assert not sc.rt("pump").soc_gate_open  # below 48 %: closed
    sc.soc(49).run_until("12:03:30")
    assert not sc.rt("pump").soc_gate_open  # stays closed until the minimum is reached again
    blocked = sc.explain("pump")
    assert blocked.phase is Phase.BLOCKED
    assert blocked.reason is Reason.BATTERY_BELOW_MIN
    assert blocked.params["soc"] == 49
    assert blocked.params["min_soc"] == 50
    assert sc.commands() == []
    sc.soc(50).run_until("12:04:00")
    assert sc.rt("pump").soc_gate_open
    assert sc.commands() == [("12:03:40", "pump", "turn_on")]


def test_gate_hysteresis_uses_the_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    assert SOC_HYSTERESIS == 2  # Appendix A
    monkeypatch.setattr(engine_module, "SOC_HYSTERESIS", 5.0)
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50, usable=False)])
    sc.grid(-2000).battery(0, lag="1s").soc(60, every="10s")
    sc.run_until("12:00:30")
    sc.soc(46).run_until("12:01:00")
    assert sc.rt("pump").soc_gate_open  # within a 5 % hysteresis
    sc.soc(44.9).run_until("12:01:30")
    assert not sc.rt("pump").soc_gate_open


def test_gate_does_not_stop_running_device() -> None:
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50)])
    sc.grid(-2000).battery(0, lag="1s").soc(80, every="10s")
    sc.run_until("12:01:00")
    assert sc.on("pump")
    sc.soc(20).run_until("12:05:00")
    assert not sc.rt("pump").soc_gate_open
    assert sc.on("pump")
    assert sc.explain("pump").reason is Reason.SURPLUS_SUFFICIENT
    assert sc.commands() == [("12:00:05", "pump", "turn_on")]


def test_battery_charge_power_allows_excess_beyond_charge_rate() -> None:
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50)], charge_power=1000, smoothing="0s")
    sc.grid(-1500).battery(0, lag="1s").soc(30, every="10s")
    sc.run_until("12:01:00")
    waiting = sc.explain("pump")
    assert waiting.reason is Reason.SURPLUS_INSUFFICIENT  # 1500 W minus the 1000 W charge rate is too little
    assert sc.commands() == []
    sc.grid(-2200).run_until("12:02:00")
    assert sc.commands() == [("12:01:10", "pump", "turn_on")]  # 1200 W beyond the charge rate

    blocked = Scenario(devices=[basic("pump", 1000, min_soc=50)])
    blocked.grid(-5000).battery(0, lag="1s").soc(30, every="10s")
    blocked.run_until("12:01:00")
    assert blocked.explain("pump").reason is Reason.BATTERY_BELOW_MIN  # no charge power: blocked completely
    assert blocked.commands() == []


def test_discharge_counts_as_deficit() -> None:
    sc = Scenario(devices=[basic("pump", 1000)])
    sc.grid(-500).battery(500, lag="1s").soc(80)  # the battery discharges 500 W, the meter shows 1000 W export
    sc.run_until("12:01:00")
    frame = sc.result().snapshot.frame
    assert frame is not None
    assert frame.grid_w == -1000
    assert sc.result().snapshot.pool_fast_w == 500
    assert sc.explain("pump").reason is Reason.SURPLUS_INSUFFICIENT
    assert sc.commands() == []

    charging = Scenario(devices=[basic("pump", 1000)], battery_model=(3000, 3000))
    charging.grid(-1500).battery(0, lag="1s").soc(80)  # the battery absorbs the export: grid reads 0
    charging.run_until("12:01:00")
    frame = charging.result("12:00:05").snapshot.frame
    assert frame is not None
    assert frame.grid_w == 0
    assert frame.battery_w == -1500  # charging counts as surplus
    assert charging.commands() == [("12:00:05", "pump", "turn_on")]


def test_soc_unknown_closes_gate_for_the_cycle_only() -> None:
    sc = Scenario(devices=[basic("pump", 1000, min_soc=50), basic("dryer", 300, priority=90)])
    sc.grid(-2000).battery(0, lag="1s").soc(80, every="10s")
    sc.drop("soc", until="13:00:00")
    sc.run_until("12:10:00", step="10s")
    pump = sc.explain("pump")
    assert pump.phase is Phase.BLOCKED
    assert pump.reason is Reason.BATTERY_SOC_UNKNOWN
    assert sc.rt("pump").soc_gate_open  # hysteresis state untouched
    assert ("dryer", "turn_on") in [(c[1], c[2]) for c in sc.commands()]  # devices without min SOC are unaffected
