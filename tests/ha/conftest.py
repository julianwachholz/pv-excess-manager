"""Home Assistant test helpers: synthetic version-2 entries, input entities and a clock."""

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_fire_time_changed_exact

from custom_components.pv_excess_manager.const import DATA_HUB, DOMAIN
from custom_components.pv_excess_manager.hub import Hub

GRID = "sensor.grid_power"
BATTERY = "sensor.battery_power"
SOC = "sensor.battery_soc"
PV = "sensor.pv_power"
INPUT_PLATFORM = "modbus"  # a polling integration: inputs keep their age check


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Use a temporary config directory (integrations like template write files into it)."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration from custom_components."""
    return


def main_data(**overrides: Any) -> dict[str, Any]:
    """Main entry data (9.2) with synthetic entity ids."""
    data: dict[str, Any] = {
        "device_type": "main",
        "name": "Configuration",
        "unique_id": "main",
        "grid_consumption_entity_id": GRID,
        "grid_invert": False,
        "power_production_entity_ids": [],
        "battery_consumption_entity_id": BATTERY,
        "battery_invert": False,
        "battery_soc_entity_id": SOC,
        "reset_time": "05:00:00",
        "min_interval_sec": 5,
        "heartbeat_sec": 10,
        "input_max_age_sec": 90,
        "soc_max_age_sec": 900,
        "hold_sec": 120,
        "smoothing_sec": 60,
        "production_includes_battery": False,
        "max_power_w": 30000,
        "balance_tolerance_w": 200,
    }
    data.update(overrides)
    return data


def device_data(name: str, device_type: str = "basic", **overrides: Any) -> dict[str, Any]:
    """Device entry data (9.3-9.5) for a synthetic device."""
    slug = name.lower().replace(" ", "_")
    data: dict[str, Any] = {
        "device_type": device_type,
        "name": name,
        "unique_id": f"{slug}_uid",
        "slug": slug,
        "device_identifier": f"{slug}_uid",
        "initial_managed": True,
        "nominal_power": 1000,
        "delay_activate_min": 0,
        "ontime_duration_min": 0,
        "delay_deactivate_min": 0,
        "offtime_duration_min": 0,
        "ramp_grace_min": 3,
        "external_override_min": 60,
        "priority": 50,
        "battery_min_soc": 0,
    }
    if device_type != "self_regulating":
        data["entity_id"] = f"switch.{slug}"
    if device_type == "variable":
        data.update(
            {
                "entity_id": f"switch.{slug}",
                "power_entity_id": f"number.{slug}_power",
                "power_max": 3000,
                "power_step": 500,
                "duration_power_min": 0,
                "power_divide_factor": 1,
            }
        )
    if device_type == "self_regulating":
        data.update(
            {
                "nominal_power": 1380,
                "power_max": 11000,
                "power_sensor_entity_id": f"sensor.{slug}_power",
                "feed_actions": [
                    {
                        "action": "goecharger_api2.set_pv_data",
                        "data": {"pgrid": "{{ pgrid }}", "ppv": "{{ ppv }}", "pakku": "{{ pakku }}"},
                    }
                ],
                "feed_interval_sec": 5,
                "idle_release_min": 10,
                "delay_activate_min": 1,
                "delay_deactivate_min": 5,
            }
        )
        for key in ("ontime_duration_min", "offtime_duration_min", "ramp_grace_min", "external_override_min"):
            data.pop(key)
    data.update(overrides)
    return data


def make_entry(data: dict[str, Any]) -> MockConfigEntry:
    """A version-2 config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        data=data,
        version=2,
        minor_version=1,
        unique_id=data["unique_id"],
        title=data["name"],
    )


def register_inputs(hass: HomeAssistant, entity_ids: Iterable[str], platform: str = INPUT_PLATFORM) -> None:
    """Register entities as provided by a polling integration (so they are not on-change-only)."""
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        domain, object_id = entity_id.split(".", 1)
        registry.async_get_or_create(domain, platform, object_id, suggested_object_id=object_id)


def set_power(hass: HomeAssistant, entity_id: str, value: float | str, unit: str = "W") -> None:
    """Write a power state (an unchanged write is a `state_reported`)."""
    hass.states.async_set(entity_id, str(value), {"unit_of_measurement": unit, "device_class": "power"})


def set_meter(hass: HomeAssistant, grid: float | str, battery: float | str = 0, soc: float | str = 80) -> None:
    """Write grid, battery and SOC of one poll."""
    set_power(hass, GRID, grid)
    set_power(hass, BATTERY, battery)
    hass.states.async_set(SOC, str(soc), {"unit_of_measurement": "%"})


async def setup_entries(hass: HomeAssistant, *datas: dict[str, Any]) -> list[MockConfigEntry]:
    """Add the entries and set up the integration (all entries at once)."""
    entries = [make_entry(data) for data in datas]
    for entry in entries:
        entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    return entries


async def advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float, step: float = 1.0, *, exact: bool = False
) -> None:
    """
    Move the clock forward in steps, firing timers and waiting for background tasks.

    `async_fire_time_changed` also fires timers due up to 0.5 s later; scheduling tests that measure intervals
    pass `exact=True` (`async_fire_time_changed_exact`), so a timer fires only once it is due.
    """
    fire = async_fire_time_changed_exact if exact else async_fire_time_changed
    remaining = seconds
    while remaining > 1e-9:
        tick = min(step, remaining)
        freezer.tick(timedelta(seconds=tick))
        fire(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        remaining -= tick


def hub_of(hass: HomeAssistant) -> Hub:
    """The integration's hub."""
    return hass.data[DATA_HUB]
