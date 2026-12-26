"""Config flow: the main entry first, then one entry per device kind; validation errors (9.1-9.6)."""

from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import async_mock_service

from custom_components.pv_excess_manager.const import DOMAIN, GOE_FEED_PRESET

from .conftest import (
    BATTERY,
    GRID,
    PV,
    SOC,
    advance,
    device_data,
    hub_of,
    main_data,
    make_entry,
    register_inputs,
    set_meter,
    set_power,
)

MAIN_INPUT: dict[str, Any] = {
    "grid_consumption_entity_id": GRID,
    "grid_invert": True,
    "power_production_entity_ids": [PV],
    "battery_consumption_entity_id": BATTERY,
    "battery_soc_entity_id": SOC,
    "battery_charge_power_w": 1500,
    "reset_time": "04:30:00",
    "data_quality": {"hold_sec": 180, "production_includes_battery": True},
}
BASIC_INPUT: dict[str, Any] = {
    "entity_id": "switch.heat_pump",
    "nominal_power": 1700,
    "power_sensor_entity_id": "sensor.heat_pump_power",
    "policies": {"priority_template": "{{ 10 }}"},
    "goal": {
        "goal_enabled": True,
        "goal_needed_template": "{{ true }}",
        "goal_done_template": "{{ false }}",
        "goal_latest_start": "21:30:00",
    },
}
VARIABLE_INPUT: dict[str, Any] = {
    "entity_id": "switch.heater_rod",
    "nominal_power": 500,
    "power_entity_id": "number.heater_rod_power",
    "power_max": 3000,
    "policies": {},
    "goal": {},
}
SELFREG_INPUT: dict[str, Any] = {
    "power_sensor_entity_id": "sensor.wallbox_power",
    "feed_actions": GOE_FEED_PRESET,
    "policies": {},
}


def _entities(hass: HomeAssistant) -> None:
    """States for every entity the forms refer to."""
    set_meter(hass, -1000)
    set_power(hass, PV, 3000)
    set_power(hass, "sensor.heat_pump_power", 0)
    set_power(hass, "sensor.wallbox_power", 0)
    for entity_id in ("switch.heat_pump", "switch.heater_rod", "switch.dryer"):
        hass.states.async_set(entity_id, "off")
    hass.states.async_set("number.heater_rod_power", "0")
    hass.states.async_set("select.pump_mode", "eco", {"options": ["eco", "boost"]})


async def _with_main(hass: HomeAssistant) -> None:
    """A loaded main entry (set up directly, without the flow)."""
    _entities(hass)
    register_inputs(hass, [GRID, BATTERY, SOC])
    entry = make_entry(main_data())
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})


async def _kind_form(hass: HomeAssistant, name: str, device_type: str) -> dict[str, Any]:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "device"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": name, "device_type": device_type}
    )
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == device_type
    return result


async def _configure(hass: HomeAssistant, result: dict[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


async def test_config_flow_main_then_each_kind(hass: HomeAssistant) -> None:
    """The first flow creates the main entry; later flows create one device entry per kind, stored flat."""
    _entities(hass)
    register_inputs(hass, [GRID, BATTERY, SOC, PV])
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    result = await _configure(hass, result, MAIN_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Configuration"
    main = result["result"]
    assert main.unique_id == "main"
    assert main.version == 2
    assert main.minor_version == 1
    data = dict(main.data)
    # the data-quality section is stored flat, with its defaults
    expected_main = {
        "device_type": "main",
        "grid_invert": True,
        "power_production_entity_ids": [PV],
        "battery_charge_power_w": 1500,
        "reset_time": "04:30:00",
        "hold_sec": 180,
        "production_includes_battery": True,
        "input_max_age_sec": 90,
        "smoothing_sec": 60,
        "min_interval_sec": 5,
        "heartbeat_sec": 10,
    }
    assert {key: data.get(key) for key in expected_main} == expected_main
    assert "data_quality" not in data

    created = {}
    for name, device_type, user_input in (
        ("Heat Pump", "basic", BASIC_INPUT),
        ("Heater Rod", "variable", VARIABLE_INPUT),
        ("Wallbox", "self_regulating", SELFREG_INPUT),
    ):
        form = await _kind_form(hass, name, device_type)
        assert form["description_placeholders"] == {"name": name}
        result = await _configure(hass, form, user_input)
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
        assert result["title"] == name
        created[device_type] = result["result"]

    heat_pump = created["basic"].data
    assert heat_pump["unique_id"] == created["basic"].unique_id
    assert heat_pump["device_identifier"] == heat_pump["unique_id"]
    expected_heat_pump = {
        "slug": "heat_pump",
        "initial_managed": False,
        "nominal_power": 1700,
        "ontime_duration_min": 30,
        "ramp_grace_min": 3,
        "external_override_min": 60,
        "priority_template": "{{ 10 }}",
        "goal_enabled": True,
        "goal_latest_start": "21:30:00",
        "goal_max_forced_min": 120,
        "goal_surplus_use": "always",
    }
    assert {key: heat_pump.get(key) for key in expected_heat_pump} == expected_heat_pump
    for key in ("policies", "goal", "check_usable_template"):
        assert key not in heat_pump

    rod = created["variable"].data
    assert (rod["power_step"], rod["power_divide_factor"], rod["power_max"]) == (230, 1, 3000)

    wallbox = created["self_regulating"].data
    expected_wallbox = {
        "nominal_power": 1380,
        "power_max": 11000,
        "feed_actions": GOE_FEED_PRESET,
        "feed_interval_sec": 5,
        "idle_release_min": 10,
        "delay_activate_min": 1,
        "delay_deactivate_min": 5,
    }
    assert {key: wallbox.get(key) for key in expected_wallbox} == expected_wallbox
    assert "entity_id" not in wallbox

    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 4
    assert all(entry.state is config_entries.ConfigEntryState.LOADED for entry in entries)
    assert hass.states.get("sensor.pv_excess_manager_heat_pump_goal") is not None
    assert hass.states.get("sensor.pv_excess_manager_wallbox_budget") is not None


async def test_self_regulating_form_suggests_go_e_preset(hass: HomeAssistant) -> None:
    """The feed actions field of a new self-regulating device is prefilled with the go-e preset."""
    await _with_main(hass)
    form = await _kind_form(hass, "Wallbox", "self_regulating")
    suggested = {
        str(marker): (marker.description or {}).get("suggested_value") for marker in form["data_schema"].schema
    }
    assert suggested["feed_actions"] == GOE_FEED_PRESET


async def test_new_device_starts_unmanaged(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A device created by the flow starts with Managed off and gets no commands, even with surplus."""
    await _with_main(hass)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    form = await _kind_form(hass, "Dryer", "basic")
    result = await _configure(
        hass, form, {"entity_id": "switch.dryer", "nominal_power": 300, "policies": {}, "goal": {}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["result"].data
    assert data["initial_managed"] is False
    assert hass.states.get("switch.pv_excess_manager_dryer_managed").state == "off"
    assert hub_of(hass).devices[data["unique_id"]].managed is False
    for _ in range(6):
        set_meter(hass, -3000)
        await advance(hass, freezer, 10)
    assert hass.states.get("sensor.pv_excess_manager_dryer_status").state == "unmanaged"
    assert turn_on == []


async def test_device_flow_without_main_entry_starts_with_main_form(hass: HomeAssistant) -> None:
    """Without a main entry, the first flow is the main form."""
    result = await _start(hass)
    assert result["step_id"] == "user"
    assert "grid_consumption_entity_id" in [str(marker) for marker in result["data_schema"].schema]


async def test_second_main_entry_aborts(hass: HomeAssistant) -> None:
    """A main form submitted after another main entry was created aborts with `already_configured`."""
    _entities(hass)
    first = await _start(hass)
    second = await _start(hass)
    result = await _configure(hass, first, {"grid_consumption_entity_id": GRID, "data_quality": {}})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    result = await _configure(hass, second, {"grid_consumption_entity_id": GRID, "data_quality": {}})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_device_step_without_main_entry_aborts(hass: HomeAssistant) -> None:
    """A device flow whose main entry disappeared aborts with `not_configured`."""
    await _with_main(hass)
    result = await _start(hass)
    assert result["step_id"] == "device"
    main = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_remove(main.entry_id)
    result = await _configure(hass, result, {"name": "Dryer", "device_type": "basic"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_configured"


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("Existing Device", "name_exists"),
        ("existing-device", "name_exists"),
        ("Main", "name_reserved"),
        ("Virtual Excess", "name_reserved"),
        ("Surplus", "name_reserved"),
        ("!!!", "name_reserved"),
    ],
)
async def test_device_name_errors(hass: HomeAssistant, name: str, error: str) -> None:
    """Names whose slug collides with another device or is reserved are rejected (9.3)."""
    hass.states.async_set("switch.existing_device", "off")
    make_entry(device_data("Existing Device")).add_to_hass(hass)
    await _with_main(hass)
    result = await _start(hass)
    result = await _configure(hass, result, {"name": name, "device_type": "basic"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "device"
    assert result["errors"] == {"name": error}


async def test_device_name_of_renamed_device_rejected(hass: HomeAssistant) -> None:
    """A renamed device's current name is taken too: a new device must not repeat its display name."""
    hass.states.async_set("switch.old_name", "off")
    make_entry(device_data("Old Name") | {"name": "New Name"}).add_to_hass(hass)  # slug stays old_name
    await _with_main(hass)
    for name in ("New Name", "Old Name"):
        result = await _start(hass)
        result = await _configure(hass, result, {"name": name, "device_type": "basic"})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"name": "name_exists"}, name


BASIC_OK: dict[str, Any] = {"entity_id": "switch.dryer", "nominal_power": 300, "policies": {}, "goal": {}}
GOAL_ON = {"goal_enabled": True, "goal_needed_template": "{{ true }}", "goal_done_template": "{{ false }}"}


@pytest.mark.parametrize(
    ("device_type", "user_input", "errors"),
    [
        (
            "basic",
            BASIC_OK | {"check_usable_template": "{{ states('x') "},
            {"check_usable_template": "invalid_template"},
        ),
        ("basic", BASIC_OK | {"policies": {"priority_template": "{% if %}"}}, {"policies": "invalid_template"}),
        ("basic", BASIC_OK | {"nominal_power": 0}, {"nominal_power": "nominal_power_required"}),
        ("basic", BASIC_OK | {"entity_id": "switch.missing"}, {"entity_id": "entity_not_found"}),
        (
            "basic",
            BASIC_OK | {"power_sensor_entity_id": "sensor.missing"},
            {"power_sensor_entity_id": "entity_not_found"},
        ),
        ("basic", BASIC_OK | {"entity_id": "select.pump_mode"}, {"entity_id": "needs_actions"}),
        (
            "basic",
            BASIC_OK | {"goal": {"goal_enabled": True, "goal_needed_template": "{{ true }}"}},
            {"goal": "goal_conditions_required"},
        ),
        (
            "basic",
            BASIC_OK | {"goal": GOAL_ON | {"goal_latest_start": "20:00:00", "goal_force_until": "19:00:00"}},
            {"goal": "force_until_invalid"},
        ),
        (
            "basic",
            BASIC_OK | {"goal": GOAL_ON | {"goal_latest_start": "20:00:00", "goal_force_until": "20:00:00"}},
            {"goal": "force_until_invalid"},
        ),
        (
            "basic",
            BASIC_OK | {"goal": GOAL_ON | {"goal_latest_start": "02:00:00", "goal_force_until": "23:00:00"}},
            {"goal": "force_until_invalid"},
        ),
        (
            "basic",
            BASIC_OK | {"goal": GOAL_ON | {"goal_needed_template": "{{ true"}},
            {"goal": "invalid_template"},
        ),
        ("variable", VARIABLE_INPUT | {"power_max": 500}, {"power_max": "power_max_le_nominal"}),
        ("variable", VARIABLE_INPUT | {"power_step": 0}, {"power_step": "step_invalid"}),
        ("self_regulating", SELFREG_INPUT | {"feed_actions": []}, {"feed_actions": "feed_actions_required"}),
        ("self_regulating", SELFREG_INPUT | {"power_max": 1000}, {"power_max": "power_max_le_nominal"}),
    ],
)
async def test_device_validation_errors(
    hass: HomeAssistant, device_type: str, user_input: dict[str, Any], errors: dict[str, str]
) -> None:
    """Every validation error of 9.6 is reported on its field (section fields on their section); nothing is created."""
    await _with_main(hass)
    form = await _kind_form(hass, "New Device", device_type)
    result = await _configure(hass, form, user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == device_type
    assert result["errors"] == errors
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_second_device_on_the_same_entity_rejected(hass: HomeAssistant) -> None:
    """Two devices on one controlled entity would switch one load: the second is rejected with `entity_in_use`."""
    await _with_main(hass)
    existing = make_entry(device_data("Dryer"))
    existing.add_to_hass(hass)
    form = await _kind_form(hass, "Dryer Two", "basic")
    result = await _configure(hass, form, BASIC_OK)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"entity_id": "entity_in_use"}
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


@pytest.mark.parametrize(
    ("latest_start", "force_until"),
    [
        ("20:00:00", "02:00:00"),  # across midnight, within one goal day
        ("20:00:00", "05:00:00"),  # the reset time is the end of the goal day, as in the core's window
        ("05:00:00", "05:00:00"),  # the whole goal day
        ("04:59:00", "05:00:00"),  # the last minute of the goal day
    ],
)
async def test_force_window_valid(hass: HomeAssistant, latest_start: str, force_until: str) -> None:
    """With the reset at 05:00, these windows lie in one goal day and are accepted."""
    await _with_main(hass)
    form = await _kind_form(hass, "Dryer", "basic")
    goal = GOAL_ON | {"goal_latest_start": latest_start, "goal_force_until": force_until}
    result = await _configure(hass, form, BASIC_OK | {"goal": goal})
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    assert result["result"].data["goal_force_until"] == force_until


async def test_invalid_templates_are_named(hass: HomeAssistant) -> None:
    """The `invalid_template` message names every invalid template field, also those inside sections."""
    await _with_main(hass)
    form = await _kind_form(hass, "Dryer", "basic")
    user_input = BASIC_OK | {
        "policies": {"battery_min_soc_template": "{{ 20"},
        "goal": GOAL_ON | {"goal_done_template": "{% if %}"},
    }
    result = await _configure(hass, form, user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"policies": "invalid_template", "goal": "invalid_template"}
    assert result["description_placeholders"] == {
        "name": "Dryer",
        "templates": "Minimum battery SOC template, Done condition",
    }
    result = await _configure(hass, result, BASIC_OK)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result


async def test_select_with_actions_is_accepted(hass: HomeAssistant) -> None:
    """A select entity is fine once activation and deactivation actions are configured."""
    await _with_main(hass)
    form = await _kind_form(hass, "Pump", "basic")
    actions = {
        "activate_actions": [
            {
                "action": "select.select_option",
                "target": {"entity_id": "select.pump_mode"},
                "data": {"option": "boost"},
            }
        ],
        "deactivate_actions": [
            {"action": "select.select_option", "target": {"entity_id": "select.pump_mode"}, "data": {"option": "eco"}}
        ],
    }
    result = await _configure(hass, form, BASIC_OK | {"entity_id": "select.pump_mode"} | actions)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"grid_consumption_entity_id": "sensor.missing"}, "grid_consumption_entity_id"),
        ({"battery_consumption_entity_id": "sensor.missing"}, "battery_consumption_entity_id"),
        ({"battery_soc_entity_id": "sensor.missing"}, "battery_soc_entity_id"),
        ({"power_production_entity_ids": [PV, "sensor.missing"]}, "power_production_entity_ids"),
    ],
)
async def test_main_entity_not_found(hass: HomeAssistant, override: dict[str, Any], field: str) -> None:
    """Main inputs must exist (in the state machine or the entity registry)."""
    _entities(hass)
    result = await _start(hass)
    result = await _configure(hass, result, MAIN_INPUT | override)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: "entity_not_found"}


async def test_registered_entity_without_state_is_found(hass: HomeAssistant) -> None:
    """An entity known to the registry but without a state yet (integration still starting) is accepted."""
    register_inputs(hass, [GRID])
    result = await _start(hass)
    result = await _configure(hass, result, {"grid_consumption_entity_id": GRID, "data_quality": {}})
    assert result["type"] is FlowResultType.CREATE_ENTRY
