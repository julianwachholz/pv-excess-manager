"""Adapter wiring that only the engine's inputs show: sign options, template variables, restore, divide factor."""

from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_mock_service, mock_restore_cache, mock_restore_cache_with_extra_data

from custom_components.pv_excess_manager.const import STORAGE_KEY
from custom_components.pv_excess_manager.core import DataStatus, GoalPhase

from .conftest import (
    BATTERY,
    GRID,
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


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def test_inverted_grid_and_battery(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Raw sensors with the other sign: + = export and + = charge, turned around by the invert options."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, 2000, 500)  # exporting 2000 W, charging 500 W
    await setup_entries(hass, main_data(grid_invert=True, battery_invert=True))
    await advance(hass, freezer, 6)
    assert _state(hass, "sensor.pv_excess_manager_surplus") == "2500"
    assert _state(hass, "sensor.pv_excess_manager_grid_export") == "2000"
    assert _state(hass, "sensor.pv_excess_manager_grid_import") == "0"
    snapshot = hub_of(hass).result
    assert snapshot is not None
    assert snapshot.snapshot.inputs["battery"].value == -500  # + = discharge inside


async def test_template_variables_from_the_engine(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """`is_on`, `on_for_s`, `daily_runtime_min` (minutes) and `goal_phase` come from the engine (5.5)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -3000)
    hass.states.async_set("switch.heater", "on")
    heater = device_data(
        "Heater",
        battery_min_soc_template="{{ daily_runtime_min | round(2) }}",
        priority_template="{{ 20 if is_on and goal_phase == 'pending' else 80 }}",
        goal_enabled=True,
        goal_needed_template="{{ on_for_s >= 0 }}",
        goal_done_template="{{ false }}",
    )
    await setup_entries(hass, main_data(), heater)
    for _ in range(5):
        await advance(hass, freezer, 30, step=5)
        set_meter(hass, -3000)
    hub = hub_of(hass)
    assert hub.engine is not None
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.goal.phase is GoalPhase.PENDING
    variables = hub._variables(hub.engine, "heater_uid", dt_util.utcnow())  # noqa: SLF001
    assert variables["is_on"] is True
    assert rt.on_since is not None
    assert variables["on_for_s"] == pytest.approx((dt_util.utcnow() - rt.on_since).total_seconds())
    assert variables["on_for_s"] > 100
    assert variables["daily_runtime_min"] == pytest.approx(rt.runtime_today.total_seconds() / 60)
    assert variables["goal_phase"] == "pending"
    policy = hub.devices["heater_uid"].policy.last
    assert policy is not None
    assert policy.errors == ()
    assert policy.priority == 20
    assert 1.5 < policy.min_soc < 3  # minutes, not seconds


async def test_restored_managed_off_wins_over_migrated_initial_managed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A device the owner left unmanaged stays unmanaged after the update, although its entry says managed."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -3000)
    hass.states.async_set("switch.heater", "off")
    mock_restore_cache(hass, [State("switch.pv_excess_manager_heater_managed", "off")])
    await setup_entries(hass, main_data(), device_data("Heater", initial_managed=True))
    calls = async_mock_service(hass, "switch", "turn_on")  # after setup: the switch platform registers its own
    await advance(hass, freezer, 30, step=5)
    assert hub_of(hass).devices["heater_uid"].managed is False
    assert _state(hass, "switch.pv_excess_manager_heater_managed") == "off"
    assert calls == []


@pytest.mark.parametrize("with_actions", [False, True])
async def test_divide_factor_on_turn_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, *, with_actions: bool
) -> None:
    """A variable device in amperes: the power entity gets watts / 230 before `turn_on`; actions get it divided."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -3200)
    hass.states.async_set("switch.charger", "off")
    hass.states.async_set("number.charger_power", "6", {"min": 0, "max": 16, "step": 1})
    calls: list[tuple[str, dict[str, Any]]] = []

    async def record(call: ServiceCall) -> None:
        calls.append((f"{call.domain}.{call.service}", dict(call.data)))

    extra: dict[str, Any] = {}
    if with_actions:
        extra["activate_actions"] = [{"action": "test.activate", "data": {"amps": "{{ requested_power }}"}}]
    charger = device_data("Charger", "variable", power_divide_factor=230, **extra)
    await setup_entries(hass, main_data(), charger)
    for domain, service in (("number", "set_value"), ("switch", "turn_on"), ("test", "activate")):
        hass.services.async_register(domain, service, record)  # after setup, which loads number and switch
    await advance(hass, freezer, 6)
    # level 3000 W (1000 W minimum + 4 steps of 500 W)
    if with_actions:
        assert calls == [("test.activate", {"amps": pytest.approx(3000 / 230)})]
    else:
        assert calls == [
            ("number.set_value", {"entity_id": "number.charger_power", "value": 13}),
            ("switch.turn_on", {"entity_id": "switch.charger"}),
        ]


async def test_input_max_age_zero_turns_the_age_check_off(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """`input_max_age_sec: 0` means no age check: a grid that stops reporting stays OK (it is not always stale)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -1000)
    await setup_entries(hass, main_data(input_max_age_sec=0))
    await advance(hass, freezer, 6)
    assert hub_of(hass).result is not None
    await advance(hass, freezer, 300, step=10)  # no reports at all
    result = hub_of(hass).result
    assert result is not None
    assert result.snapshot.status is DataStatus.OK


async def test_failing_force_template_does_not_force(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A force condition that fails to render forbids forcing (fail closed, 5.1); a true one forces."""
    freezer.move_to("2026-07-01 20:00:00+00:00")
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, 500)  # no surplus: only a forced run would switch them on
    for name in ("broken", "allowed"):
        hass.states.async_set(f"switch.{name}", "off")
    goal = {
        "goal_enabled": True,
        "goal_needed_template": "{{ true }}",
        "goal_done_template": "{{ false }}",
        "goal_latest_start": (dt_util.as_local(dt_util.utcnow()) - timedelta(hours=1)).strftime("%H:%M:%S"),
    }
    broken = device_data("Broken", **goal, goal_force_template="{{ states('sensor.missing') | float }}")
    allowed = device_data("Allowed", **goal, goal_force_template="{{ true }}")
    await setup_entries(hass, main_data(), broken, allowed)
    calls = async_mock_service(hass, "switch", "turn_on")
    for _ in range(4):
        await advance(hass, freezer, 15, step=5)
        set_power(hass, GRID, 500)
        set_power(hass, BATTERY, 0)
    assert [call.data["entity_id"] for call in calls] == ["switch.allowed"]
    policy = hub_of(hass).devices["broken_uid"].policy.last
    assert policy is not None
    assert policy.force_allowed is False
    assert "goal_force_template" in policy.errors


async def test_restored_entities_are_no_settings_changes_and_keep_a_start_block(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """Restoring the numbers is not a `setting_changed`; restoring Managed is no toggle (a start block stays)."""
    day = dt_util.as_local(dt_util.utcnow() - timedelta(hours=5)).date()  # goal day with the 05:00 reset
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORAGE_KEY,
        "data": {
            "goal_day": day.isoformat(),
            "devices": {"heater_uid": {"start_blocked": True, "refused_starts": 3, "last_seen_on": False}},
        },
    }
    mock_restore_cache(hass, [State("switch.pv_excess_manager_heater_managed", "on")])
    number = {"native_min_value": 0, "native_max_value": 100, "native_step": 1, "native_unit_of_measurement": None}
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State("number.pv_excess_manager_heater_priority", "30"), number | {"native_value": 30}),
            (State("number.pv_excess_manager_heater_battery_min_soc", "15"), number | {"native_value": 15}),
        ],
    )
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -3000)
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    await advance(hass, freezer, 6)
    hub = hub_of(hass)
    assert hub.engine is not None
    assert hub.devices["heater_uid"].priority == 30
    assert [d for d in hub.engine.log if d.kind == "setting_changed"] == []
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.start_blocked
    assert rt.refused_starts == 3


async def test_feed_follows_the_usable_condition(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A self-regulating device is fed only while its usable condition is true (the policy's value)."""
    register_inputs(hass, [GRID, BATTERY, SOC, "sensor.wallbox_power"])
    set_meter(hass, -3000)
    hass.states.async_set("sensor.wallbox_power", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("binary_sensor.car", "off")
    wallbox = device_data(
        "Wallbox", "self_regulating", check_usable_template="{{ is_state('binary_sensor.car', 'on') }}"
    )
    await setup_entries(hass, main_data(), wallbox)
    feeds = async_mock_service(hass, "goecharger_api2", "set_pv_data")
    for _ in range(4):
        hass.states.async_set("sensor.wallbox_power", "0", {"unit_of_measurement": "W"})
        await advance(hass, freezer, 5, step=5)
    assert feeds == []
    hass.states.async_set("binary_sensor.car", "on")
    for _ in range(4):
        hass.states.async_set("sensor.wallbox_power", "0", {"unit_of_measurement": "W"})
        set_meter(hass, -3000)
        await advance(hass, freezer, 5, step=5)
    assert feeds


async def test_manual_command_is_saved(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """A manual switch and its lock reach the Store within the save delay, without waiting for a change in a cycle."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, 500)
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 30, step=5)
    hub = hub_of(hass)
    assert not hub.store._pending  # noqa: SLF001 - everything written, nothing changes while it is off
    assert hub.manual("heater_uid", on=True)  # what the Active switch calls
    assert hub.store._pending  # noqa: SLF001 - scheduled by the manual command itself, before any cycle
    await advance(hass, freezer, 12)
    stored = hass_storage[STORAGE_KEY]["data"]["devices"]["heater_uid"]
    assert stored["lock_reason"] == "manual"
    assert stored["commanded_on"] is True


async def test_actions_replace_the_services(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """With actions, a power step runs the activate actions and a stop only the deactivate actions (4.7)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -1200)
    hass.states.async_set("switch.rod", "off")
    hass.states.async_set("number.rod_power", "0")
    rod = device_data(
        "Rod",
        "variable",
        ontime_duration_min=0,
        activate_actions=[{"action": "test.level", "data": {"w": "{{ requested_power }}"}}],
        deactivate_actions=[{"action": "test.stop"}],
    )
    await setup_entries(hass, main_data(), rod)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def record(call: ServiceCall) -> None:
        calls.append((f"{call.domain}.{call.service}", dict(call.data)))
        if call.service == "level":
            hass.states.async_set("switch.rod", "on", context=call.context)
        elif call.service == "stop":
            hass.states.async_set("switch.rod", "off", context=call.context)

    for domain, service in (("test", "level"), ("test", "stop"), ("switch", "turn_off"), ("number", "set_value")):
        hass.services.async_register(domain, service, record)
    await advance(hass, freezer, 6)
    assert calls == [("test.level", {"w": 1000})]  # start at the minimum level
    for _ in range(4):
        set_meter(hass, -2300)  # 1000 W more surplus while it draws nothing it is credited (no sensor, ramping)
        await advance(hass, freezer, 30, step=5)
    assert ("test.level", {"w": 2000}) in calls  # the increase also runs the activate actions
    calls.clear()
    for _ in range(4):
        set_meter(hass, 3000)
        await advance(hass, freezer, 30, step=5)
    assert ("test.stop", {}) in calls
    assert not [name for name, _ in calls if name in ("switch.turn_off", "number.set_value")]
