"""Options flow: the entry's form prefilled; renames keep the slug and ids; sections toggle entities (9.1, 9.8)."""

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pv_excess_manager.const import DOMAIN

from .conftest import BATTERY, GRID, SOC, device_data, hub_of, main_data, register_inputs, set_meter, setup_entries


def form_values(schema: vol.Schema) -> dict[str, Any]:
    """The values a user submits unchanged: every prefilled (suggested) value, sections nested."""
    values: dict[str, Any] = {}
    for marker, value in schema.schema.items():
        if isinstance(value, section):
            values[str(marker)] = form_values(value.schema)
        elif (suggested := (marker.description or {}).get("suggested_value")) is not None:
            values[str(marker)] = suggested
        elif isinstance(marker, vol.Optional) and marker.default is not vol.UNDEFINED:
            values[str(marker)] = marker.default()
    return values


async def _setup(hass: HomeAssistant, *devices: dict[str, Any]) -> list:
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -1000)
    for data in devices:
        if entity_id := data.get("entity_id"):
            hass.states.async_set(entity_id, "off")
        if sensor := data.get("power_sensor_entity_id"):
            hass.states.async_set(sensor, "0", {"unit_of_measurement": "W"})
        if power_entity := data.get("power_entity_id"):
            hass.states.async_set(power_entity, "0")
    return await setup_entries(hass, main_data(), *devices)


async def _open(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry_id)
    assert result["type"] is FlowResultType.FORM
    return result


async def _submit(hass: HomeAssistant, result: dict[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def test_options_flow_rename_keeps_slug_and_ids(hass: HomeAssistant) -> None:
    """A rename changes title and device name only; slug, unique ids and entity ids stay."""
    _, entry = await _setup(hass, device_data("Heat Pump", power_sensor_entity_id="sensor.heat_pump_power"))
    registry = er.async_get(hass)
    before = {e.entity_id: e.unique_id for e in registry.entities.values() if e.config_entry_id == entry.entry_id}
    assert "switch.pv_excess_manager_pv_excess_manager_heat_pump_active" in before

    result = await _open(hass, entry.entry_id)
    assert result["step_id"] == "basic"
    assert result["description_placeholders"] == {"name": "Heat Pump"}
    values = form_values(result["data_schema"])
    assert values["name"] == "Heat Pump"
    assert values["power_sensor_entity_id"] == "sensor.heat_pump_power"
    result = await _submit(hass, result, values | {"name": "Hot Water Pump"})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    assert entry.title == "Hot Water Pump"
    assert entry.data["name"] == "Hot Water Pump"
    assert entry.data["slug"] == "heat_pump"
    assert entry.data["unique_id"] == "heat_pump_uid"
    assert entry.data["device_identifier"] == "heat_pump_uid"
    assert entry.options == {}
    after = {e.entity_id: e.unique_id for e in registry.entities.values() if e.config_entry_id == entry.entry_id}
    assert after == before
    for entity_id in before:
        assert hass.states.get(entity_id) is not None, entity_id
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, "heat_pump_uid"), entry.entry_id)
    assert device is not None
    assert device.name == "PV Excess Manager: Hot Water Pump"
    assert hub_of(hass).devices["heat_pump_uid"].spec.name == "Hot Water Pump"


async def test_options_flow_rename_to_existing_name_rejected(hass: HomeAssistant) -> None:
    """A rename whose slug equals another device's slug is rejected with `name_exists`."""
    _, entry, _ = await _setup(hass, device_data("Heat Pump"), device_data("Dryer"))
    result = await _open(hass, entry.entry_id)
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"name": "dryer"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"name": "name_exists"}
    assert entry.title == "Heat Pump"


async def test_options_flow_rename_to_renamed_devices_name_rejected(hass: HomeAssistant) -> None:
    """A rename to another device's current (renamed) name is rejected, though its slug differs from the frozen one."""
    _, entry, other = await _setup(hass, device_data("Heat Pump"), device_data("Dryer"))
    result = await _open(hass, other.entry_id)
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"name": "Tumble Dryer"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert other.data["slug"] == "dryer"

    result = await _open(hass, entry.entry_id)
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"name": "Tumble Dryer"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"name": "name_exists"}
    assert entry.title == "Heat Pump"


async def test_options_flow_names_invalid_section_template(hass: HomeAssistant) -> None:
    """An invalid template inside a section is reported on that section and named in the message."""
    _, entry = await _setup(hass, device_data("Heat Pump", priority_template="{{ 10 }}"))
    result = await _open(hass, entry.entry_id)
    values = form_values(result["data_schema"])
    values["policies"]["priority_template"] = "{{ 10"
    result = await _submit(hass, result, values)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"policies": "invalid_template"}
    assert result["description_placeholders"] == {"name": "Heat Pump", "templates": "Priority template"}
    assert entry.data["priority_template"] == "{{ 10 }}"


async def test_options_flow_enable_disable_goal_section(hass: HomeAssistant) -> None:
    """Enabling the goal section adds the goal sensor; disabling it removes the sensor from the registry."""
    _, entry = await _setup(hass, device_data("Heat Pump"))
    registry = er.async_get(hass)
    goal_sensor = "sensor.pv_excess_manager_heat_pump_goal"
    assert registry.async_get(goal_sensor) is None

    result = await _open(hass, entry.entry_id)
    values = form_values(result["data_schema"])
    values["goal"] |= {
        "goal_enabled": True,
        "goal_needed_template": "{{ true }}",
        "goal_done_template": "{{ false }}",
        "goal_latest_start": "21:30:00",
    }
    result = await _submit(hass, result, values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["goal_enabled"] is True
    assert entry.data["goal_latest_start"] == "21:30:00"
    assert registry.async_get(goal_sensor) is not None
    assert hass.states.get(goal_sensor) is not None
    assert hub_of(hass).devices["heat_pump_uid"].spec.goal is not None

    result = await _open(hass, entry.entry_id)
    values = form_values(result["data_schema"])
    assert values["goal"]["goal_needed_template"] == "{{ true }}"
    values["goal"]["goal_enabled"] = False
    result = await _submit(hass, result, values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["goal_enabled"] is False
    assert registry.async_get(goal_sensor) is None
    assert hub_of(hass).devices["heat_pump_uid"].spec.goal is None


async def test_options_flow_clearing_a_field_removes_it(hass: HomeAssistant) -> None:
    """A cleared optional field disappears from the entry data; hidden keys stay."""
    data = device_data(
        "Heat Pump",
        power_sensor_entity_id="sensor.heat_pump_power",
        check_usable_template="{{ true }}",
        max_daily_runtime=120,
        priority=7,
        migrated_from={"offpeak_time": "21:30:00"},
    )
    _, entry = await _setup(hass, data)
    result = await _open(hass, entry.entry_id)
    values = form_values(result["data_schema"])
    for key in ("power_sensor_entity_id", "check_usable_template", "max_daily_runtime"):
        values.pop(key)
    result = await _submit(hass, result, values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    for key in ("power_sensor_entity_id", "check_usable_template", "max_daily_runtime"):
        assert key not in entry.data, key
    assert entry.data["priority"] == 7
    assert entry.data["initial_managed"] is True
    assert entry.data["migrated_from"] == {"offpeak_time": "21:30:00"}
    assert entry.data["device_type"] == "basic"


async def test_options_flow_validation_error(hass: HomeAssistant) -> None:
    """The options flow validates like the config flow."""
    _, entry = await _setup(hass, device_data("Heater Rod", "variable"))
    result = await _open(hass, entry.entry_id)
    assert result["step_id"] == "variable"
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"power_max": 500})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"power_max": "power_max_le_nominal"}
    assert entry.data["power_max"] == 3000


async def test_options_flow_entity_of_another_device_rejected(hass: HomeAssistant) -> None:
    """A device cannot be moved onto another device's controlled entity; keeping its own entity is fine."""
    _, heat_pump, _ = await _setup(hass, device_data("Heat Pump"), device_data("Dryer"))
    result = await _open(hass, heat_pump.entry_id)
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"entity_id": "switch.dryer"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"entity_id": "entity_in_use"}
    result = await _submit(hass, result, form_values(result["data_schema"]) | {"entity_id": "switch.heat_pump"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert heat_pump.data["entity_id"] == "switch.heat_pump"


async def test_options_flow_self_regulating(hass: HomeAssistant) -> None:
    """A self-regulating device opens its own form; the kind cannot change."""
    _, entry = await _setup(hass, device_data("Wallbox", "self_regulating"))
    result = await _open(hass, entry.entry_id)
    assert result["step_id"] == "self_regulating"
    values = form_values(result["data_schema"])
    assert "entity_id" not in values
    result = await _submit(hass, result, values | {"feed_interval_sec": 10})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["feed_interval_sec"] == 10
    assert entry.data["device_type"] == "self_regulating"


async def test_options_flow_main_entry(hass: HomeAssistant) -> None:
    """The main entry's options show its form prefilled (sections nested) and store it flat."""
    main, *_ = await _setup(hass)
    result = await _open(hass, main.entry_id)
    assert result["step_id"] == "user"
    values = form_values(result["data_schema"])
    assert values["grid_consumption_entity_id"] == GRID
    assert values["data_quality"]["hold_sec"] == 120
    values["heartbeat_sec"] = 20
    values["data_quality"]["hold_sec"] = 300
    result = await _submit(hass, result, values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert main.data["heartbeat_sec"] == 20
    assert main.data["hold_sec"] == 300
    assert main.data["device_type"] == "main"
    assert main.data["unique_id"] == "main"
    assert "data_quality" not in main.data
    assert main.title == "Configuration"


async def test_options_flow_on_migrated_entry(hass: HomeAssistant) -> None:
    """A migrated version-1 entry opens in the options flow and saves unchanged, keeping its legacy keys."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -1000)
    hass.states.async_set("humidifier.dehumidifier", "off")
    main = MockConfigEntry(
        domain=DOMAIN,
        data={
            "device_type": "main",
            "name": "Configuration",
            "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0001",
            "grid_consumption_entity_id": GRID,
            "battery_consumption_entity_id": BATTERY,
            "battery_soc_entity_id": SOC,
            "power_production_entity_id": "",
            "refresh_period_sec": 20.0,
            "reset_time": "04:30:00",
            "subscribe_to_events": False,
        },
        version=1,
        title="Configuration",
    )
    device = MockConfigEntry(
        domain=DOMAIN,
        data={
            "activate_actions": [],
            "battery_min_soc": 70.0,
            "check_available_template": "{{ true }}",
            "check_usable_template": "{{ true }}",
            "deactivate_actions": [],
            "delay_activate_min": 5.0,
            "device_type": "basic",
            "entity_id": "humidifier.dehumidifier",
            "name": "Dehumidifier",
            "nominal_power": 250.0,
            "ontime_duration_min": 25.0,
            "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0003",
        },
        version=1,
        title="Dehumidifier",
    )
    main.add_to_hass(hass)
    device.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert device.version == 2

    for entry in (main, device):
        result = await _open(hass, entry.entry_id)
        result = await _submit(hass, result, form_values(result["data_schema"]))
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
    assert main.data["power_production_entity_ids"] == []
    assert device.data["external_override_min"] == 0
    assert device.data["ramp_grace_min"] == 3
    assert device.data["check_available_template"] == "{{ true }}"
    assert device.data["battery_min_soc"] == 70.0
    assert device.data["initial_managed"] is True
    assert device.data["device_identifier"] == "Dehumidifier"
    assert device.state is ConfigEntryState.LOADED
    assert hass.states.get("switch.pv_excess_manager_dehumidifier_managed").state == "on"
