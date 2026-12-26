"""Migration of version-1 config entries (0.5 and earlier) to version 2 (9.7)."""

import copy
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pv_excess_manager.const import DOMAIN, GOE_FEED_PRESET
from custom_components.pv_excess_manager.migration import MigrationNote, migrate_v1_to_v2

# Version-1 entries shaped like a real installation (same keys and value types, synthetic ids and names).
MAIN_V1: dict[str, Any] = {
    "battery_consumption_entity_id": "sensor.battery_power",
    "battery_soc_entity_id": "sensor.battery_soc",
    "device_type": "main",
    "grid_consumption_entity_id": "sensor.grid_power",
    "name": "Configuration",
    "power_production_entity_id": "sensor.pv_power",
    "refresh_period_sec": 20.0,
    "reset_time": "04:30:00",
    "subscribe_to_events": False,
    "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0001",
}
HEAT_PUMP_V1: dict[str, Any] = {
    "activate_actions": [],
    "check_usable_template": "{{ now().hour >= 11 }}",
    "deactivate_actions": [],
    "delay_activate_min": 3.0,
    "delay_deactivate_min": 10.0,
    "device_type": "basic",
    "entity_id": "switch.heat_pump_pv_contact",
    "min_daily_runtime": 75.0,
    "name": "Heat Pump",
    "nominal_power": 1700.0,
    "offpeak_time": "21:30:00",
    "offtime_duration_min": 10.0,
    "ontime_duration_min": 45.0,
    "power_sensor_entity_id": "sensor.heat_pump_power",
    "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0002",
}
DEHUMIDIFIER_V1: dict[str, Any] = {
    "activate_actions": [],
    "battery_min_soc": 70.0,
    "check_available_template": '{{ is_state("binary_sensor.dehumidifier_tank", "off") }}',
    "check_usable_template": "{{ is_state('binary_sensor.dehumidifier_tank', 'off') }}",
    "deactivate_actions": [],
    "delay_activate_min": 5.0,
    "delay_deactivate_min": 1.0,
    "device_type": "basic",
    "entity_id": "humidifier.dehumidifier",
    "name": "Dehumidifier",
    "nominal_power": 250.0,
    "offtime_duration_min": 20.0,
    "ontime_duration_min": 25.0,
    "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0003",
}
HEATER_ROD_V1: dict[str, Any] = {
    "activate_actions": [],
    "change_power_service": "number/set_value",
    "deactivate_actions": [],
    "device_type": "variable",
    "duration_power_min": 2.0,
    "entity_id": "switch.heater_rod",
    "max_daily_runtime": 1440.0,
    "name": "Heater Rod",
    "nominal_power": 500.0,
    "ontime_duration_min": 10.0,
    "power_divide_factor": 1.0,
    "power_entity_id": "number.heater_rod_power",
    "power_max": 3000.0,
    "power_step": 500.0,
    "priority": 40.0,
    "standby_power": 20.0,
    "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0004",
}
WALLBOX_V1: dict[str, Any] = {
    "activate_actions": [],
    "battery_min_soc": 30.0,
    "check_usable_template": '{{ states("binary_sensor.wallbox_car_connected") | bool(False) }}',
    "current_phases_entity_id": "select.wallbox_phases",
    "deactivate_actions": [],
    "delay_activate_min": 3.0,
    "delay_deactivate_min": 4.0,
    "device_type": "phase_switching_wallbox",
    "duration_power_min": 1.0,
    "entity_id": "switch.wallbox_charging",
    "max_current": 20.0,
    "min_current": 8.0,
    "name": "Wallbox",
    "offtime_duration_min": 3.0,
    "ontime_duration_min": 15.0,
    "power_entity_id": "number.wallbox_current",
    "power_sensor_entity_id": "sensor.wallbox_power",
    "unique_id": "0b9c51b2-1d7e-4a43-9f3c-5a0e2a6f0005",
    "voltage": 235.0,
}
ENTRIES_V1 = (MAIN_V1, HEAT_PUMP_V1, DEHUMIDIFIER_V1, HEATER_ROD_V1, WALLBOX_V1)


def _none(_entity_id: str) -> str | None:
    return None


def _goe(entity_id: str) -> str | None:
    return "goecharger_api2" if entity_id == "sensor.wallbox_power" else None


# --- Pure migration --------------------------------------------------------------------------------------------------


def test_migrate_main() -> None:
    """Main: production becomes a list, polling options go, invert and data-quality defaults are added."""
    result = migrate_v1_to_v2(MAIN_V1, platform_of=_none)
    data = result.data
    assert result.notes == []
    assert data["power_production_entity_ids"] == ["sensor.pv_power"]
    for key in ("power_production_entity_id", "refresh_period_sec", "subscribe_to_events"):
        assert key not in data
    assert data["heartbeat_sec"] == 10
    assert data["min_interval_sec"] == 5
    assert data["grid_invert"] is False
    assert data["battery_invert"] is False
    assert data["input_max_age_sec"] == 90
    assert data["soc_max_age_sec"] == 900
    assert data["hold_sec"] == 120
    assert data["smoothing_sec"] == 60
    assert data["production_includes_battery"] is False
    assert data["max_power_w"] == 30000
    assert data["balance_tolerance_w"] == 200
    assert "battery_charge_power_w" not in data
    for key in ("grid_consumption_entity_id", "battery_soc_entity_id", "battery_consumption_entity_id", "reset_time"):
        assert data[key] == MAIN_V1[key]
    assert data["unique_id"] == MAIN_V1["unique_id"]
    assert data["slug"] == "configuration"
    assert "initial_managed" not in data


def test_migrate_main_without_production() -> None:
    """No production entity gives an empty list."""
    data = {k: v for k, v in MAIN_V1.items() if k != "power_production_entity_id"}
    assert migrate_v1_to_v2(data, platform_of=_none).data["power_production_entity_ids"] == []


def test_migrate_runtime_goal() -> None:
    """`min_daily_runtime` + `offpeak_time` become a goal with the same effect and a note."""
    result = migrate_v1_to_v2(HEAT_PUMP_V1, platform_of=_none)
    data = result.data
    assert data["goal_enabled"] is True
    assert data["goal_needed_template"] == "{{ daily_runtime_min < 75 }}"
    assert data["goal_done_template"] == "{{ daily_runtime_min >= 75 }}"
    assert data["goal_latest_start"] == "21:30:00"
    assert data["goal_max_forced_min"] == 75
    assert data["goal_surplus_use"] == "always"
    assert "min_daily_runtime" not in data
    assert "offpeak_time" not in data
    assert data["migrated_from"] == {"min_daily_runtime": 75.0, "offpeak_time": "21:30:00"}
    assert result.notes == [MigrationNote("runtime_goal_migrated", {"name": "Heat Pump"})]
    # the common keys
    assert data["slug"] == "heat_pump"
    assert data["device_identifier"] == "Heat Pump"
    assert data["initial_managed"] is True
    assert data["unique_id"] == HEAT_PUMP_V1["unique_id"]
    assert data["ramp_grace_min"] == 3
    assert data["external_override_min"] == 0
    # empty action lists are dropped, timings kept
    assert "activate_actions" not in data
    assert "deactivate_actions" not in data
    for key in ("delay_activate_min", "delay_deactivate_min", "ontime_duration_min", "offtime_duration_min"):
        assert data[key] == HEAT_PUMP_V1[key]
    assert data["check_usable_template"] == HEAT_PUMP_V1["check_usable_template"]


@pytest.mark.parametrize(
    ("changes", "fields"),
    [
        (
            {"min_daily_runtime": "{{ 75 if is_state('input_boolean.x', 'on') else 0 }}"},
            "min_daily_runtime, offpeak_time",
        ),
        ({"offpeak_time": None}, "min_daily_runtime"),
    ],
)
def test_migrate_runtime_goal_incomplete(changes: dict[str, Any], fields: str) -> None:
    """A template runtime or a runtime without off-peak time is dropped with a `migration_incomplete` note."""
    data = HEAT_PUMP_V1 | changes
    if changes.get("offpeak_time", "") is None:
        data.pop("offpeak_time")
    result = migrate_v1_to_v2(data, platform_of=_none)
    assert "goal_enabled" not in result.data
    assert "min_daily_runtime" not in result.data
    assert result.notes == [MigrationNote("migration_incomplete", {"name": "Heat Pump", "fields": fields})]
    assert result.data["migrated_from"]["min_daily_runtime"] == data["min_daily_runtime"]


def test_migrate_zero_runtime_is_no_goal() -> None:
    """A runtime of 0 (the old default) is no goal and no note."""
    result = migrate_v1_to_v2(HEAT_PUMP_V1 | {"min_daily_runtime": 0.0}, platform_of=_none)
    assert result.notes == []
    assert "goal_enabled" not in result.data


def test_migrate_legacy_keys_and_runtime_limit() -> None:
    """Basic/variable keep their keys; `change_power_service` goes; a 1440 or empty limit means no limit."""
    result = migrate_v1_to_v2(HEATER_ROD_V1, platform_of=_none)
    data = result.data
    assert result.notes == []
    assert "change_power_service" not in data
    assert "max_daily_runtime" not in data
    for key in ("power_entity_id", "power_max", "power_step", "duration_power_min", "power_divide_factor", "priority"):
        assert data[key] == HEATER_ROD_V1[key]
    assert data["standby_power"] == 20.0
    assert "migrated_from" not in data
    assert (
        migrate_v1_to_v2(HEATER_ROD_V1 | {"max_daily_runtime": ""}, platform_of=_none).data.get("max_daily_runtime")
        is None
    )
    assert (
        migrate_v1_to_v2(HEATER_ROD_V1 | {"max_daily_runtime": 240.0}, platform_of=_none).data["max_daily_runtime"]
        == 240.0
    )
    actions = [{"action": "switch.turn_on", "target": {"entity_id": "switch.heater_rod"}}]
    kept = migrate_v1_to_v2(HEATER_ROD_V1 | {"activate_actions": actions}, platform_of=_none).data
    assert kept["activate_actions"] == actions


def test_migrate_wallbox_goe() -> None:
    """A `phase_switching_wallbox` on a go-e becomes self-regulating with the go-e preset and a note."""
    result = migrate_v1_to_v2(WALLBOX_V1, platform_of=_goe)
    data = result.data
    assert data["device_type"] == "self_regulating"
    assert data["nominal_power"] == 8.0 * 235.0
    assert data["power_max"] == 20.0 * 235.0 * 3
    assert data["feed_actions"] == GOE_FEED_PRESET
    assert data["feed_interval_sec"] == 5
    assert data["idle_release_min"] == 10
    assert data["delay_activate_min"] == 1
    assert data["delay_deactivate_min"] == 5
    for key in ("name", "unique_id", "power_sensor_entity_id", "check_usable_template", "battery_min_soc"):
        assert data[key] == WALLBOX_V1[key]
    assert data["slug"] == "wallbox"
    assert data["initial_managed"] is True
    moved = data["migrated_from"]
    for key in (
        "entity_id",
        "power_entity_id",
        "current_phases_entity_id",
        "min_current",
        "max_current",
        "voltage",
        "duration_power_min",
        "ontime_duration_min",
        "offtime_duration_min",
        "activate_actions",
        "deactivate_actions",
    ):
        assert moved[key] == WALLBOX_V1[key], key
        assert key not in data, key
    assert moved["delay_activate_min"] == 3.0
    assert result.notes == [MigrationNote("wallbox_migrated", {"name": "Wallbox"})]


def test_migrate_wallbox_defaults_without_goe() -> None:
    """Missing currents and voltage use 6 A, 16 A and 230 V; a charger of another integration gets no preset."""
    data = {k: v for k, v in WALLBOX_V1.items() if k not in ("min_current", "max_current", "voltage")}
    result = migrate_v1_to_v2(data, platform_of=_none)
    assert result.data["nominal_power"] == 1380
    assert result.data["power_max"] == 11040
    assert "feed_actions" not in result.data


def test_migrate_wallbox_goe_detected_by_switch() -> None:
    """The go-e is also recognised by its controlled entity."""
    result = migrate_v1_to_v2(
        WALLBOX_V1, platform_of=lambda e: "goecharger_api2" if e == "switch.wallbox_charging" else None
    )
    assert result.data["feed_actions"] == GOE_FEED_PRESET


@pytest.mark.parametrize("power_max", [500.0, 0.0])
def test_migrate_variable_without_power_range_becomes_basic(power_max: float) -> None:
    """0.4.x ran a variable device with `power_max <= nominal_power` on/off; it migrates as an on/off device."""
    result = migrate_v1_to_v2(HEATER_ROD_V1 | {"power_max": power_max}, platform_of=_none)
    data = result.data
    assert data["device_type"] == "basic"
    for key in ("power_entity_id", "power_max", "power_step", "duration_power_min", "power_divide_factor"):
        assert key not in data, key
        assert data["migrated_from"][key] == (HEATER_ROD_V1 | {"power_max": power_max})[key], key
    assert data["nominal_power"] == 500.0
    assert result.notes == [MigrationNote("migration_incomplete", {"name": "Heater Rod", "fields": "power_max"})]


def test_migrate_zero_step_and_zero_nominal_are_repaired() -> None:
    """A step of 0 (0.4.x stepped by 1 W) gets the default step; 0 W nominal power gets 1 W; both are noted."""
    result = migrate_v1_to_v2(HEATER_ROD_V1 | {"power_step": 0.0}, platform_of=_none)
    assert result.data["device_type"] == "variable"
    assert result.data["power_step"] == 230
    assert result.data["migrated_from"] == {"power_step": 0.0}
    assert result.notes == [MigrationNote("migration_incomplete", {"name": "Heater Rod", "fields": "power_step"})]
    result = migrate_v1_to_v2(DEHUMIDIFIER_V1 | {"nominal_power": 0.0}, platform_of=_none)
    assert result.data["nominal_power"] == 1.0
    assert result.data["migrated_from"] == {"nominal_power": 0.0}
    assert result.notes == [MigrationNote("migration_incomplete", {"name": "Dehumidifier", "fields": "nominal_power"})]


def test_migrate_repairs_and_runtime_note_merge_into_one_issue() -> None:
    """Every field that could not be migrated as configured is named in one `migration_incomplete` issue."""
    data = HEAT_PUMP_V1 | {"nominal_power": 0.0}
    data.pop("offpeak_time")
    result = migrate_v1_to_v2(data, platform_of=_none)
    assert result.notes == [
        MigrationNote("migration_incomplete", {"name": "Heat Pump", "fields": "nominal_power, min_daily_runtime"})
    ]


def test_migrate_wallbox_without_power_sensor_is_noted() -> None:
    """A wallbox without a power sensor (0.4.x used the current) needs one: the repair issue names the field."""
    data = {k: v for k, v in WALLBOX_V1.items() if k != "power_sensor_entity_id"}
    result = migrate_v1_to_v2(data, platform_of=_none)
    assert result.notes == [
        MigrationNote("wallbox_migrated", {"name": "Wallbox"}),
        MigrationNote("migration_incomplete", {"name": "Wallbox", "fields": "power_sensor_entity_id"}),
    ]


async def test_repaired_variable_entries_load(hass: HomeAssistant) -> None:
    """Entries that 0.4.x ran still load after the migration instead of failing with a setup error."""
    _v1_entry(MAIN_V1).add_to_hass(hass)
    on_off = _v1_entry(HEATER_ROD_V1 | {"power_max": 500.0})
    zero_step = _v1_entry(HEATER_ROD_V1 | {"power_step": 0.0, "name": "Rod Two", "unique_id": "rod_two_uid"})
    zero_nominal = _v1_entry(DEHUMIDIFIER_V1 | {"nominal_power": 0.0})
    for entry in (on_off, zero_step, zero_nominal):
        entry.add_to_hass(hass)
    hass.states.async_set("switch.heater_rod", "off")
    hass.states.async_set("humidifier.dehumidifier", "off")
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    issues = ir.async_get(hass)
    for entry in (on_off, zero_step, zero_nominal):
        assert entry.version == 2
        assert entry.state is ConfigEntryState.LOADED, (entry.title, entry.reason)
        assert issues.async_get_issue(DOMAIN, f"migration_incomplete_{entry.entry_id}") is not None, entry.title


def test_migrate_is_pure() -> None:
    """The input data is not modified."""
    original = copy.deepcopy(WALLBOX_V1)
    migrate_v1_to_v2(WALLBOX_V1, platform_of=_goe)
    migrate_v1_to_v2(HEAT_PUMP_V1, platform_of=_none)
    assert original == WALLBOX_V1


# --- async_migrate_entry against a populated registry ----------------------------------------------------------------

REGISTRY_V1 = [
    ("sensor.managed_power", "pv_excess_manager_managed_power", 0),
    ("sensor.virtual_excess_power", "pv_excess_manager_virtual_excess_power", 0),
]
for _index, _slug in ((1, "heat_pump"), (2, "dehumidifier"), (3, "heater_rod"), (4, "wallbox")):
    REGISTRY_V1 += [
        (f"sensor.pv_excess_manager_{_slug}_daily_runtime", f"pv_excess_manager_{_slug}_daily_runtime", _index),
        (f"number.pv_excess_manager_{_slug}_priority", f"pv_excess_manager_{_slug}_priority", _index),
        (f"number.pv_excess_manager_{_slug}_battery_min_soc", f"pv_excess_manager_{_slug}_battery_min_soc", _index),
        (f"switch.pv_excess_manager_pv_excess_manager_{_slug}_active", f"pv_excess_manager_{_slug}_active", _index),
        (f"switch.pv_excess_manager_{_slug}_managed", f"pv_excess_manager_{_slug}_managed", _index),
    ]


def _v1_entry(data: dict[str, Any]) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, data=data, version=1, minor_version=1, unique_id=None, title=data["name"])


def _populate_v1_install(hass: HomeAssistant) -> list[MockConfigEntry]:
    """Version-1 entries with their entity and device registry rows, as an existing installation has them."""
    entries = [_v1_entry(data) for data in ENTRIES_V1]
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    for entry in entries:
        entry.add_to_hass(hass)
        identifier = "main" if entry.data["device_type"] == "main" else entry.data["name"]
        devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, identifier)})
    for entity_id, unique_id, index in REGISTRY_V1:
        domain, object_id = entity_id.split(".", 1)
        row = registry.async_get_or_create(
            domain, DOMAIN, unique_id, suggested_object_id=object_id, config_entry=entries[index]
        )
        assert row.entity_id == entity_id
    registry.async_get_or_create("sensor", "goecharger_api2", "wallbox_power", suggested_object_id="wallbox_power")
    registry.async_get_or_create("sensor", "modbus", "grid_power", suggested_object_id="grid_power")
    hass.states.async_set("switch.heat_pump_pv_contact", "off")
    return entries


def _assert_migration_issues(hass: HomeAssistant, entries: list[MockConfigEntry]) -> None:
    main, heat_pump, dehumidifier, heater_rod, wallbox = entries
    issues = ir.async_get(hass)
    for key, entry in (("runtime_goal_migrated", heat_pump), ("wallbox_migrated", wallbox)):
        issue = issues.async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")
        assert issue is not None, key
        assert issue.is_persistent
        assert issue.translation_key == key
        assert issue.translation_placeholders == {"name": entry.title}
    migration_keys = ("wallbox_migrated", "runtime_goal_migrated", "migration_incomplete")
    for entry in (main, dehumidifier, heater_rod):
        for key in migration_keys:
            assert issues.async_get_issue(DOMAIN, f"{key}_{entry.entry_id}") is None, (entry.title, key)


async def test_migration_v1_entries(hass: HomeAssistant) -> None:
    """Real-shaped version-1 entries migrate: same entity and unique ids, go-e preset, notes, still managed."""
    entries = _populate_v1_install(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    before = {e.entity_id for e in registry.entities.values() if e.platform == DOMAIN}

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)

    for entry in entries:
        assert entry.state is ConfigEntryState.LOADED, (entry.title, entry.reason)
        assert entry.version == 2
        assert entry.minor_version == 1
        assert entry.options == {}
    main, heat_pump, dehumidifier, heater_rod, wallbox = entries
    assert main.unique_id == "main"
    assert heat_pump.unique_id == HEAT_PUMP_V1["unique_id"]
    assert wallbox.unique_id == WALLBOX_V1["unique_id"]
    assert main.data["power_production_entity_ids"] == ["sensor.pv_power"]
    assert wallbox.data["device_type"] == "self_regulating"
    assert wallbox.data["feed_actions"] == GOE_FEED_PRESET
    assert heat_pump.data["goal_enabled"] is True
    assert "change_power_service" not in heater_rod.data
    assert dehumidifier.data["battery_min_soc"] == 70.0

    for entity_id, unique_id, index in REGISTRY_V1:
        row = registry.async_get(entity_id)
        assert row is not None, entity_id
        assert row.unique_id == unique_id
        assert row.config_entry_id == entries[index].entry_id
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state != "unavailable", entity_id
        if entity_id.endswith("_managed"):
            assert state.state == "on", entity_id
    assert hass.states.get("switch.pv_excess_manager_pv_excess_manager_wallbox_active") is not None
    after = {e.entity_id for e in registry.entities.values() if e.platform == DOMAIN}
    assert before <= after
    assert not [entity_id for entity_id in after if entity_id.endswith("_2")]
    assert "sensor.pv_excess_manager_heat_pump_goal" in after
    assert "sensor.pv_excess_manager_wallbox_budget" in after

    for entry in entries[1:]:  # devices keep their registry entry (identifier = old name)
        assert devices.async_get_device_by_identifier((DOMAIN, entry.data["name"]), entry.entry_id) is not None

    _assert_migration_issues(hass, entries)


async def test_migration_refuses_downgrade(hass: HomeAssistant) -> None:
    """An entry of a newer version is not touched and does not load."""
    entry = MockConfigEntry(domain=DOMAIN, data={"device_type": "main", "name": "Configuration"}, version=3)
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.version == 3
    assert dict(entry.data) == {"device_type": "main", "name": "Configuration"}


async def test_migration_merges_options_and_keeps_unknown_types_failing(hass: HomeAssistant) -> None:
    """Version-1 options are merged into the data; an unknown device type migrates but fails to set up."""
    main = _v1_entry(MAIN_V1)
    main.add_to_hass(hass)
    options_entry = MockConfigEntry(
        domain=DOMAIN,
        data=HEATER_ROD_V1,
        options={"nominal_power": 750.0},
        version=1,
        title="Heater Rod",
    )
    options_entry.add_to_hass(hass)
    unknown = _v1_entry({"device_type": "heat_pump_sg_ready", "name": "Odd", "unique_id": "odd_uid"})
    unknown.add_to_hass(hass)
    hass.states.async_set("switch.heater_rod", "off")
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert options_entry.state is ConfigEntryState.LOADED
    assert options_entry.data["nominal_power"] == 750.0
    assert options_entry.options == {}
    assert unknown.version == 2
    assert unknown.state is ConfigEntryState.SETUP_ERROR
