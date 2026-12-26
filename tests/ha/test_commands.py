"""Commands, external changes, manual control and feeds through the actuator (4.5, 4.7-4.9)."""

from itertools import pairwise
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events, async_mock_service

from custom_components.pv_excess_manager.const import EVENT_DECISION
from custom_components.pv_excess_manager.core import LockReason, Reason

from .conftest import (
    BATTERY,
    GRID,
    PV,
    SOC,
    advance,
    device_data,
    hub_of,
    main_data,
    register_inputs,
    set_meter,
    set_power,
    setup_entries,
)


async def _setup(hass: HomeAssistant, *devices: dict[str, Any], grid: float = -2000) -> None:
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, grid)
    await setup_entries(hass, main_data(), *devices)


async def test_commands_call_services_with_own_context(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A surplus start calls `turn_on` with a context of ours; the resulting change is ours (4.9)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater", ontime_duration_min=10))
    calls = async_mock_service(hass, "switch", "turn_on")
    events = async_capture_events(hass, EVENT_DECISION)
    hub = hub_of(hass)
    await advance(hass, freezer, 6)

    assert len(calls) == 1
    call = calls[0]
    assert call.data == {"entity_id": "switch.heater"}
    assert hub.contexts.is_ours(call.context, dt_util.utcnow())
    command_events = [e for e in events if e.data["kind"] == "command"]
    assert command_events
    assert command_events[0].data["entity_id"] == "sensor.pv_excess_manager_heater_status"
    assert command_events[0].data["device"] == "Heater"

    hass.states.async_set("switch.heater", "on", context=call.context)
    await advance(hass, freezer, 12)
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.last_seen_on is True
    assert rt.lock_reason is LockReason.MIN_ON
    assert not [d for d in hub.engine.log if d.kind == "external_change"]
    assert hass.states.get("switch.pv_excess_manager_pv_excess_manager_heater_active").state == "on"


async def test_external_change_detected(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A foreign switch-on is adopted with the override lock and logged (4.9)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater"), grid=500)
    events = async_capture_events(hass, EVENT_DECISION)
    hub = hub_of(hass)
    await advance(hass, freezer, 12)

    hass.states.async_set("switch.heater", "on", context=Context())
    await advance(hass, freezer, 6)
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.lock_reason is LockReason.EXTERNAL
    assert rt.locked_until is not None
    assert [d for d in hub.engine.log if d.kind == "external_change" and d.reason is Reason.SWITCHED_EXTERNALLY]
    assert [e for e in events if e.data["kind"] == "external_change"]
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status.state == "locked_on"
    assert status.attributes["reason"] == "switched_externally"


async def test_variable_writes_power_before_turn_on(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A variable start writes the power entity (rounded to its step) before `turn_on` (4.7)."""
    hass.states.async_set("switch.water_heater", "off")
    hass.states.async_set("number.water_heater_power", "0", {"min": 0, "max": 3000, "step": 100})
    await _setup(hass, device_data("Water Heater", "variable"), grid=-2600)
    order: list[tuple[str, dict[str, Any]]] = []

    async def record(call: ServiceCall) -> None:
        order.append((f"{call.domain}.{call.service}", dict(call.data)))

    hass.services.async_register("number", "set_value", record)
    hass.services.async_register("switch", "turn_on", record)
    await advance(hass, freezer, 6)

    assert order == [
        ("number.set_value", {"entity_id": "number.water_heater_power", "value": 2500}),
        ("switch.turn_on", {"entity_id": "switch.water_heater"}),
    ]


FEED_VARIABLES = ("pgrid", "ppv", "pakku", "budget_w", "draw_w", "grid_w", "pv_w", "battery_w", "soc", "data_status")


async def test_feed_script_receives_variables_every_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The feed script runs every feed interval with every documented variable; pgrid = draw - budget (4.8)."""
    register_inputs(hass, [PV, "sensor.wallbox_power"])
    set_power(hass, PV, 3000)
    set_power(hass, "sensor.wallbox_power", 2000)
    feed = [{"action": "goecharger_api2.set_pv_data", "data": {k: f"{{{{ {k} }}}}" for k in FEED_VARIABLES}}]
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -1000)
    await setup_entries(
        hass,
        main_data(power_production_entity_ids=[PV]),
        device_data("Wallbox", "self_regulating", feed_actions=feed, feed_interval_sec=5),
    )
    calls = async_mock_service(hass, "goecharger_api2", "set_pv_data")
    hub = hub_of(hass)
    times = []
    for i in range(60):  # 1 min; the meter reports every 5 s, the car draws 2 kW
        if i % 5 == 0:
            set_meter(hass, -1000)
            set_power(hass, PV, 3000)
            set_power(hass, "sensor.wallbox_power", 2000)
        count = len(calls)
        await advance(hass, freezer, 1, exact=True)
        times.extend([dt_util.utcnow()] * (len(calls) - count))

    assert len(calls) >= 11
    assert [(b - a).total_seconds() for a, b in pairwise(times)] == [5.0] * (len(times) - 1)
    assert hub.result.budgets["wallbox_uid"] == 3000  # 1000 W export + the car's own 2000 W
    data = calls[-1].data
    assert set(data) == set(FEED_VARIABLES)
    assert int(data["pgrid"]) == -1000  # draw 2000 - budget 3000: "you may draw 1000 W more"
    assert int(data["ppv"]) == 3000
    assert int(data["pakku"]) == 0
    assert float(data["budget_w"]) == 3000
    assert float(data["draw_w"]) == 2000
    assert float(data["grid_w"]) == -1000
    assert float(data["pv_w"]) == 3000
    assert float(data["battery_w"]) == 0
    assert float(data["soc"]) == 80
    assert data["data_status"] == "ok"
    assert hub.contexts.is_ours(calls[-1].context, dt_util.utcnow())
    assert hass.states.get("sensor.pv_excess_manager_wallbox_budget").state == "3000"

    count = len(calls)
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.pv_excess_manager_wallbox_managed"}, blocking=True
    )
    await advance(hass, freezer, 15)
    assert len(calls) == count  # unmanaged: no feed


async def test_power_state_written_once_keeps_the_feed_going(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A charger power sensor written once and never re-reported is fed every interval and shows `feeding`."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -4000)
    set_power(hass, "sensor.wallbox_power", 0)  # written once; it only reports changes
    await setup_entries(hass, main_data(), device_data("Wallbox", "self_regulating"))
    calls = async_mock_service(hass, "goecharger_api2", "set_pv_data")
    for i in range(300):  # 5 min; only the meter re-reports
        if i % 30 == 0:
            set_meter(hass, -4000)
        await advance(hass, freezer, 1)

    assert len(calls) >= 58
    assert int(calls[-1].data["pgrid"]) == -4000  # draw 0 - budget 4000
    status = hass.states.get("sensor.pv_excess_manager_wallbox_status")
    assert status.state == "feeding"
    assert status.attributes["reason"] == "feeding_budget"

    set_power(hass, "sensor.wallbox_power", 2000)  # the car starts; again written once
    set_meter(hass, -2000)
    for i in range(180):
        if i % 30 == 0:
            set_meter(hass, -2000)
        await advance(hass, freezer, 1)
    assert int(calls[-1].data["pgrid"]) == 2000 - 4000
    assert hass.states.get("switch.pv_excess_manager_pv_excess_manager_wallbox_active").state == "on"  # charging
    assert hass.states.get("sensor.pv_excess_manager_wallbox_status").state == "feeding"


async def test_active_switch_on_self_regulating_raises(hass: HomeAssistant) -> None:
    """The Active switch of a self-regulating device cannot be switched (4.8)."""
    set_power(hass, "sensor.wallbox_power", 0)
    await _setup(hass, device_data("Wallbox", "self_regulating"))
    for service in ("turn_on", "turn_off"):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "switch",
                service,
                {"entity_id": "switch.pv_excess_manager_pv_excess_manager_wallbox_active"},
                blocking=True,
            )
        assert err.value.translation_key == "self_regulating_active"


async def test_manual_toggle_through_active_switch(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Switching Active off sends `turn_off` at once with a manual lock (4.9)."""
    hass.states.async_set("input_boolean.heater", "on")
    await _setup(hass, device_data("Heater", entity_id="input_boolean.heater", external_override_min=30), grid=-1500)
    calls = async_mock_service(hass, "input_boolean", "turn_off")
    hub = hub_of(hass)
    await advance(hass, freezer, 6)

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.pv_excess_manager_pv_excess_manager_heater_active"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1
    assert calls[0].data == {"entity_id": "input_boolean.heater"}
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.lock_reason is LockReason.MANUAL
    assert rt.locked_until is not None
    assert (rt.locked_until - dt_util.utcnow()).total_seconds() == pytest.approx(30 * 60, abs=5)
    assert hub.engine.log[-1].reason is Reason.MANUAL


async def test_failed_command_is_reported(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A service call that raises is reported back to the engine as `command_failed` (4.9)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater"))

    async def fail(_call: ServiceCall) -> None:
        msg = "relay offline"
        raise RuntimeError(msg)

    hass.services.async_register("switch", "turn_on", fail)
    events = async_capture_events(hass, EVENT_DECISION)
    hub = hub_of(hass)
    await advance(hass, freezer, 6)
    failed = [d for d in hub.engine.log if d.kind == "command_failed"]
    assert failed
    assert "relay offline" in failed[0].message
    assert [e for e in events if e.data["kind"] == "command_failed"]
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert not rt.in_flight


async def test_hooks_run_on_charging_start_and_stop(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Start and stop actions of a self-regulating device run when charging starts and stops (4.8)."""
    set_power(hass, "sensor.wallbox_power", 0)
    hooks = {
        "activate_actions": [{"action": "input_boolean.turn_on", "target": {"entity_id": "input_boolean.limit"}}],
        "deactivate_actions": [{"action": "input_boolean.turn_off", "target": {"entity_id": "input_boolean.limit"}}],
    }
    await _setup(hass, device_data("Wallbox", "self_regulating", **hooks), grid=-3000)
    async_mock_service(hass, "goecharger_api2", "set_pv_data")
    started = async_mock_service(hass, "input_boolean", "turn_on")
    stopped = async_mock_service(hass, "input_boolean", "turn_off")
    hub = hub_of(hass)
    for _ in range(18):  # drawing 2 kW for 90 s
        set_power(hass, "sensor.wallbox_power", 2000)
        set_meter(hass, -1000)
        await advance(hass, freezer, 5)
    assert len(started) == 1
    assert started[0].data == {"entity_id": ["input_boolean.limit"]}
    rt = hub.runtime("wallbox_uid")
    assert rt is not None
    assert rt.feed.charging
    assert hass.states.get("switch.pv_excess_manager_pv_excess_manager_wallbox_active").state == "on"

    for _ in range(66):  # not drawing for 5.5 min
        set_power(hass, "sensor.wallbox_power", 0)
        set_meter(hass, -3000)
        await advance(hass, freezer, 5)
    assert len(stopped) == 1
    assert not rt.feed.charging
    assert hass.states.get("switch.pv_excess_manager_pv_excess_manager_wallbox_active").state == "off"
