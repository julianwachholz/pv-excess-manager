"""Entities, ids, services, logbook and device repair issues (6, 7.2, 7.3, 7.5, 9.8)."""

from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Context, Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockUser, async_capture_events, async_mock_service

from custom_components.pv_excess_manager import logbook
from custom_components.pv_excess_manager.const import DOMAIN, EVENT_DECISION
from custom_components.pv_excess_manager.core import GoalPhase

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

GOAL = {
    "goal_enabled": True,
    "goal_needed_template": "{{ true }}",
    "goal_done_template": "{{ false }}",
    "goal_latest_start": "20:00:00",
}


async def _setup(hass: HomeAssistant, *devices: dict[str, Any], grid: float = -2000) -> list:
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, grid)
    return await setup_entries(hass, main_data(), *devices)


async def test_entity_ids_and_unique_ids(hass: HomeAssistant) -> None:
    """Entity ids and unique ids follow the table of 9.8 (existing ids unchanged)."""
    set_power(hass, "sensor.wallbox_power", 0)
    hass.states.async_set("switch.heat_pump", "off")
    await _setup(hass, device_data("Heat Pump", **GOAL), device_data("Wallbox", "self_regulating"))
    registry = er.async_get(hass)
    expected = {
        "sensor.managed_power": "pv_excess_manager_managed_power",
        "sensor.virtual_excess_power": "pv_excess_manager_virtual_excess_power",
        "sensor.pv_excess_manager_house_consumption": "pv_excess_manager_house_consumption",
        "sensor.pv_excess_manager_grid_import": "pv_excess_manager_grid_import",
        "sensor.pv_excess_manager_grid_export": "pv_excess_manager_grid_export",
        "sensor.pv_excess_manager_surplus": "pv_excess_manager_surplus",
        "sensor.pv_excess_manager_data_status": "pv_excess_manager_data_status",
        "switch.pv_excess_manager_heat_pump_managed": "pv_excess_manager_heat_pump_managed",
        "switch.pv_excess_manager_pv_excess_manager_heat_pump_active": "pv_excess_manager_heat_pump_active",
        "number.pv_excess_manager_heat_pump_priority": "pv_excess_manager_heat_pump_priority",
        "number.pv_excess_manager_heat_pump_battery_min_soc": "pv_excess_manager_heat_pump_battery_min_soc",
        "sensor.pv_excess_manager_heat_pump_daily_runtime": "pv_excess_manager_heat_pump_daily_runtime",
        "sensor.pv_excess_manager_heat_pump_status": "pv_excess_manager_heat_pump_status",
        "sensor.pv_excess_manager_heat_pump_goal": "pv_excess_manager_heat_pump_goal",
        "switch.pv_excess_manager_wallbox_managed": "pv_excess_manager_wallbox_managed",
        "switch.pv_excess_manager_pv_excess_manager_wallbox_active": "pv_excess_manager_wallbox_active",
        "number.pv_excess_manager_wallbox_priority": "pv_excess_manager_wallbox_priority",
        "number.pv_excess_manager_wallbox_battery_min_soc": "pv_excess_manager_wallbox_battery_min_soc",
        "sensor.pv_excess_manager_wallbox_daily_runtime": "pv_excess_manager_wallbox_daily_runtime",
        "sensor.pv_excess_manager_wallbox_status": "pv_excess_manager_wallbox_status",
        "sensor.pv_excess_manager_wallbox_budget": "pv_excess_manager_wallbox_budget",
    }
    ours = {e.entity_id: e.unique_id for e in registry.entities.values() if e.platform == DOMAIN}
    assert ours == expected
    for entity_id in expected:
        assert hass.states.get(entity_id) is not None, entity_id
    runtime = hass.states.get("sensor.pv_excess_manager_heat_pump_daily_runtime")
    assert runtime.attributes["unit_of_measurement"] == "s"
    assert runtime.attributes["device_class"] == "duration"


async def test_device_registry_identifiers(hass: HomeAssistant) -> None:
    """The main device keeps ("main"); device entries use their frozen identifier (9.8)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater", device_identifier="Heater"))
    identifiers = {next(iter(d.identifiers)) for d in dr.async_get(hass).devices}
    assert identifiers == {(DOMAIN, "main"), (DOMAIN, "Heater")}


async def test_new_device_starts_unmanaged(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A new device (`initial_managed` False or missing) starts unmanaged and is never switched (9.1)."""
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("switch.dryer", "off")
    dryer = device_data("Dryer")
    del dryer["initial_managed"]
    await _setup(hass, device_data("Heater", initial_managed=False), dryer, grid=-5000)
    calls = async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 12)
    assert calls == []
    for name in ("heater", "dryer"):
        assert hass.states.get(f"switch.pv_excess_manager_{name}_managed").state == "off"
        status = hass.states.get(f"sensor.pv_excess_manager_{name}_status")
        assert status.state == "unmanaged"
        assert status.attributes["reason"] == "not_managed"

    hub_of(hass).set_managed("heater_uid", True, toggled=True)
    await advance(hass, freezer, 6)
    assert [c.data["entity_id"] for c in calls] == ["switch.heater"]


async def test_goal_sensor_removed_when_goal_disabled(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Disabling the goal section removes the goal sensor at the reload; runtime is kept (9.8)."""
    hass.states.async_set("switch.heater", "off")
    entries = await _setup(hass, device_data("Heater", **GOAL), grid=500)
    await advance(hass, freezer, 6)
    registry = er.async_get(hass)
    goal_id = "sensor.pv_excess_manager_heater_goal"
    assert registry.async_get(goal_id) is not None
    assert hass.states.get(goal_id).state == "pending"
    runtime = hub_of(hass).runtime("heater_uid")

    entry = entries[1]
    data = {k: v for k, v in entry.data.items() if not k.startswith("goal_")}
    hass.config_entries.async_update_entry(entry, data=data)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get(goal_id) is None
    assert hass.states.get(goal_id) is None
    assert hass.states.get("sensor.pv_excess_manager_heater_status") is not None
    assert hub_of(hass).runtime("heater_uid") is runtime


async def test_services_reset_runtime_reset_goal_get_decision_log(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The entity services reset runtime and goal; the decision log is filtered by device (7.3, 9.8)."""
    freezer.move_to("2026-06-15 20:00:00+00:00")  # outside the forcing window, whatever the wall clock says
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("switch.dryer", "off")
    await _setup(hass, device_data("Heater", **GOAL), device_data("Dryer", nominal_power=300), grid=-3000)
    hub = hub_of(hass)
    await advance(hass, freezer, 60, step=5)
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.runtime_today.total_seconds() >= 40
    assert rt.goal.phase is GoalPhase.PENDING

    await hass.services.async_call(
        DOMAIN, "reset_device_runtime", {"entity_id": "sensor.pv_excess_manager_heater_daily_runtime"}, blocking=True
    )
    assert rt.runtime_today.total_seconds() == 0
    await hass.services.async_call(
        DOMAIN, "reset_goal", {"entity_id": "sensor.pv_excess_manager_heater_goal"}, blocking=True
    )
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.goal.phase is GoalPhase.IDLE

    response = await hass.services.async_call(
        DOMAIN,
        "get_decision_log",
        {"entity_id": "switch.pv_excess_manager_heater_managed"},
        blocking=True,
        return_response=True,
    )
    decisions = response["decisions"]
    assert decisions
    assert {d["device"] for d in decisions} == {"Heater"}
    assert set(decisions[0]) == {"at", "device", "kind", "reason", "message", "context"}

    response = await hass.services.async_call(
        DOMAIN, "get_decision_log", {"limit": 2}, blocking=True, return_response=True
    )
    assert len(response["decisions"]) == 2

    response = await hass.services.async_call(
        DOMAIN,
        "get_decision_log",
        {"entity_id": "sensor.pv_excess_manager_data_status"},
        blocking=True,
        return_response=True,
    )
    assert response["decisions"]
    assert all(d["device"] == "PV Excess Manager" for d in response["decisions"])

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "get_decision_log", {"entity_id": "switch.heater"}, blocking=True, return_response=True
        )
    assert err.value.translation_key == "unknown_entity"


async def test_entity_service_wrong_target_raises(hass: HomeAssistant) -> None:
    """Reset services on the wrong sensor raise `wrong_service_target` (9.8)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater", **GOAL))
    for service, target in (
        ("reset_goal", "sensor.pv_excess_manager_heater_status"),
        ("reset_goal", "sensor.pv_excess_manager_heater_daily_runtime"),
        ("reset_device_runtime", "sensor.pv_excess_manager_heater_goal"),
        ("reset_device_runtime", "sensor.managed_power"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, service, {"entity_id": target}, blocking=True)
        assert err.value.translation_key == "wrong_service_target", (service, target)


async def test_reset_services_by_device_target(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A device target (what the action editor offers) resets the device; its other sensors are skipped."""
    hass.states.async_set("switch.heater", "on")
    await _setup(hass, device_data("Heater", **GOAL), grid=-3000)
    hub = hub_of(hass)
    await advance(hass, freezer, 60, step=5)
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.runtime_today.total_seconds() >= 40
    status = er.async_get(hass).async_get("sensor.pv_excess_manager_heater_status")
    assert status is not None
    assert status.device_id is not None
    target = {"device_id": status.device_id}
    await hass.services.async_call(DOMAIN, "reset_device_runtime", target, blocking=True)
    assert rt.runtime_today.total_seconds() == 0
    await hass.services.async_call(DOMAIN, "reset_goal", target, blocking=True)
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.goal.phase is GoalPhase.IDLE


async def test_logbook_describes_decision(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Decision events name the device's status sensor; the logbook shows name and message (7.3)."""
    hass.states.async_set("switch.heater", "off")
    events = async_capture_events(hass, EVENT_DECISION)
    await _setup(hass, device_data("Heater"))
    async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 6)
    command = next(e for e in events if e.data["kind"] == "command")
    assert command.data["entity_id"] == "sensor.pv_excess_manager_heater_status"
    status = next(e for e in events if e.data["kind"] == "data_status")
    assert status.data["entity_id"] == "sensor.pv_excess_manager_data_status"
    assert not [e for e in events if e.data["kind"] == "phase"]  # phase changes are not logbook events

    described: dict[str, Any] = {}

    def describe_event(domain: str, event_type: str, describer: Any) -> None:
        described[(domain, event_type)] = describer

    logbook.async_describe_events(hass, describe_event)
    describer = described[(DOMAIN, EVENT_DECISION)]
    entry = describer(Event(EVENT_DECISION, command.data))
    assert entry == {
        "name": "Heater",
        "message": command.data["message"],
        "entity_id": "sensor.pv_excess_manager_heater_status",
    }


async def test_number_write_recorded_as_setting_changed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_admin_user: MockUser
) -> None:
    """Writes to the Priority number are logged with their source and become the effective priority (6)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, device_data("Heater"), grid=500)
    hub = hub_of(hass)
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.pv_excess_manager_heater_priority", "value": 7},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    changed = [d for d in hub.engine.log if d.kind == "setting_changed"]
    assert changed
    assert "by user" in changed[-1].message
    await advance(hass, freezer, 6)
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status.attributes["effective_priority"] == 7
    assert status.attributes["priority_source"] == "number"


async def test_template_error_and_needs_configuration_issues(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A template failing for 10 minutes and a self-regulating device without feed raise repair issues (7.5)."""
    hass.states.async_set("switch.heater", "off")
    set_power(hass, "sensor.wallbox_power", 0)
    entries = await _setup(
        hass,
        device_data("Heater", check_usable_template="{{ states('sensor.x') | float > 1 }}"),
        device_data("Wallbox", "self_regulating", feed_actions=[]),
    )
    registry = ir.async_get(hass)
    heater_issue = f"template_error_{entries[1].entry_id}"
    wallbox_issue = f"needs_configuration_{entries[2].entry_id}"
    await advance(hass, freezer, 6)
    needs = registry.async_get_issue(DOMAIN, wallbox_issue)
    assert needs is not None
    assert needs.translation_placeholders == {"name": "Wallbox"}
    assert registry.async_get_issue(DOMAIN, heater_issue) is None
    status = hass.states.get("sensor.pv_excess_manager_wallbox_status")
    assert status.state == "error"
    assert status.attributes["reason"] == "needs_configuration"

    for _ in range(11):
        set_meter(hass, -2000)
        await advance(hass, freezer, 60, step=10)
    issue = registry.async_get_issue(DOMAIN, heater_issue)
    assert issue is not None
    assert issue.translation_placeholders == {"name": "Heater", "key": "check_usable_template"}
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status.state == "blocked"
    assert status.attributes["reason"] == "template_error"  # not usable because the template fails (4.6)


async def test_templates_render_with_previous_cycle_variables(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Priority and minimum SOC templates see the previous cycle's variables (5.5, 6)."""
    hass.states.async_set("switch.heater", "off")
    await _setup(
        hass,
        device_data(
            "Heater",
            priority_template="{{ 10 if data_status == 'ok' and soc > 50 else 90 }}",
            battery_min_soc_template="{{ 20 if grid_w < 0 and surplus_w > 0 else 30 }}",
        ),
        grid=500,
    )
    await advance(hass, freezer, 6)
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status.attributes["effective_priority"] == 90  # first cycle: no previous data yet
    set_meter(hass, -200)
    await advance(hass, freezer, 12)
    policy = hub_of(hass).devices["heater_uid"].policy.last
    assert policy is not None
    assert policy.priority == 10
    assert policy.priority_from_template
    await advance(hass, freezer, 60)  # attribute-only changes are written at most every 60 s (7.2)
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status.attributes["effective_priority"] == 10
    assert status.attributes["priority_source"] == "template"
    assert status.attributes["effective_min_soc"] == 20
    assert status.attributes["min_soc_source"] == "template"


async def test_status_like_entities_write_at_most_every_minute(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Status, goal, Active and legacy excess entities write on main changes, else every 60 s (7.2, 11.7)."""
    freezer.move_to("2026-07-01 20:00:00+00:00")  # 13:00 local: the goal is forced from 12:00
    register_inputs(hass, [GRID, BATTERY, SOC, "sensor.heater_power"])
    set_meter(hass, 1000)  # importing: the heater runs only because its goal is forced
    set_power(hass, "sensor.heater_power", 0)
    hass.states.async_set("switch.heater", "off")
    goal = {**GOAL, "goal_latest_start": "12:00:00", "goal_max_forced_min": 120}
    await setup_entries(hass, main_data(), device_data("Heater", power_sensor_entity_id="sensor.heater_power", **goal))
    calls = async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 20)  # pending, then forced
    assert len(calls) == 1
    hass.states.async_set("switch.heater", "on", context=calls[0].context)
    for _ in range(6):
        set_meter(hass, 1000)
        set_power(hass, "sensor.heater_power", 2000)
        await advance(hass, freezer, 5)
    assert hass.states.get("sensor.pv_excess_manager_heater_goal").state == "forced"

    writes: dict[str, int] = {}

    def count(event: Event) -> None:
        entity_id = event.data["entity_id"]
        writes[entity_id] = writes.get(entity_id, 0) + 1

    unsub = hass.bus.async_listen("state_changed", count)
    for i in range(60):  # 5 min of a steady forced run with readings wobbling by a few watts
        set_meter(hass, 1000 + (i % 2) * 7)
        set_power(hass, "sensor.heater_power", 2000 + (i % 2) * 9)
        await advance(hass, freezer, 5)
    for entity_id in (
        "switch.pv_excess_manager_pv_excess_manager_heater_active",
        "sensor.pv_excess_manager_heater_goal",
        "sensor.pv_excess_manager_heater_status",
        "sensor.pv_excess_manager_heater_daily_runtime",
        "sensor.pv_excess_manager_data_status",
    ):
        assert writes.get(entity_id, 0) <= 7, (entity_id, writes)
    forced = hass.states.get("sensor.pv_excess_manager_heater_goal").attributes["forced_runtime_min"]
    assert forced >= 4  # the attribute still follows the run (at most a minute behind)

    writes.clear()
    for _ in range(36):  # 3 min of identical reports: the frame value stays, the smoothed pool drifts
        set_meter(hass, -500)
        set_power(hass, "sensor.heater_power", 2000)
        await advance(hass, freezer, 5)
    unsub()
    assert writes.get("sensor.virtual_excess_power", 0) <= 5, writes
