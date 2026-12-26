"""Event-driven scheduling, data status and entity availability (3.5, 3.7, 3.8, 7.5, 9.8)."""

from datetime import timedelta
from itertools import pairwise

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events

from custom_components.pv_excess_manager.const import DOMAIN, EVENT_DECISION
from custom_components.pv_excess_manager.core import DataStatus, Reason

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

QUIET = {"heartbeat_sec": 60}  # no heartbeat cycles during the short scheduling tests


async def _setup(hass: HomeAssistant, *devices: dict, **main: object) -> list:
    register_inputs(hass, [GRID, BATTERY, SOC, PV])
    set_meter(hass, 500)
    hass.states.async_set("switch.heater", "off")
    return await setup_entries(hass, main_data(**main), *devices)


async def test_events_trigger_debounced_cycles(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A burst of 20 input events in 4 s runs one cycle, exactly one cooldown after the first event (3.7)."""
    await _setup(hass, device_data("Heater"), **QUIET)
    hub = hub_of(hass)
    await advance(hass, freezer, 6, exact=True)
    assert hub.cycles == 1
    await advance(hass, freezer, 6, exact=True)
    base = hub.cycles

    for i in range(20):
        set_power(hass, GRID, 400 + i)
        freezer.tick(timedelta(seconds=0.2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hub.cycles == base
    await advance(hass, freezer, 0.9, step=0.1, exact=True)  # 4.9 s after the first event
    assert hub.cycles == base
    await advance(hass, freezer, 0.1, step=0.1, exact=True)
    assert hub.cycles == base + 1
    await advance(hass, freezer, 8, exact=True)
    assert hub.cycles == base + 1


async def test_steady_events_run_one_cycle_per_min_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Input events every 0.5 s run cycles exactly `min_interval_sec` apart (3.7)."""
    await _setup(hass, device_data("Heater"), **QUIET)
    hub = hub_of(hass)
    await advance(hass, freezer, 12, exact=True)
    times = []
    for i in range(120):  # 60 s
        set_power(hass, GRID, 400 + i % 7)
        cycles = hub.cycles
        await advance(hass, freezer, 0.5, step=0.5, exact=True)
        if hub.cycles != cycles:
            times.append(dt_util.utcnow())
    gaps = [(b - a).total_seconds() for a, b in pairwise(times)]
    assert len(times) == 12
    assert gaps == [5.0] * 11


async def test_attribute_only_changes_do_not_trigger_cycles(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Controlled and power entities trigger only on a changed on-state or value (3.7)."""
    hass.states.async_set("number.water_heater_power", "1000")
    hass.states.async_set("switch.water_heater", "off")
    await _setup(hass, device_data("Heater"), device_data("Water Heater", "variable"), **QUIET)
    hub = hub_of(hass)
    await advance(hass, freezer, 12, exact=True)
    base = hub.cycles

    for i in range(5):
        hass.states.async_set("switch.heater", "off", {"friendly_name": f"Heater {i}"})
        hass.states.async_set("number.water_heater_power", "1000", {"friendly_name": f"Water heater power {i}"})
    await advance(hass, freezer, 12, exact=True)
    assert hub.cycles == base

    hass.states.async_set("number.water_heater_power", "1500")
    await advance(hass, freezer, 6, exact=True)
    assert hub.cycles == base + 1
    await advance(hass, freezer, 6, exact=True)
    hass.states.async_set("switch.heater", "on")
    await advance(hass, freezer, 6, exact=True)
    assert hub.cycles == base + 2


async def test_state_reported_keeps_input_fresh(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Unchanged re-reports refresh the input age; silence makes the data stale (3.3, 3.7)."""
    await _setup(hass, device_data("Heater"))
    hub = hub_of(hass)
    for _ in range(6):  # 180 s of identical reports every 30 s
        await advance(hass, freezer, 30, step=5)
        set_meter(hass, 500)
    await advance(hass, freezer, 5)
    assert hub.result is not None
    assert hub.result.snapshot.status is DataStatus.OK
    assert hass.states.get("sensor.pv_excess_manager_data_status").state == "ok"

    await advance(hass, freezer, 100, step=5)  # no reports: older than 90 s
    assert hub.result.snapshot.status is DataStatus.HOLD
    assert "grid:stale" in hub.result.snapshot.problems


async def test_heartbeat_runs_without_events(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Cycles run every heartbeat while the inputs are silent (3.7)."""
    await _setup(hass, device_data("Heater"))
    hub = hub_of(hass)
    await advance(hass, freezer, 6, exact=True)
    first = hub.cycles
    assert hub.result is not None
    at = hub.result.snapshot.at
    await advance(hass, freezer, 31, exact=True)
    assert hub.cycles >= first + 3
    assert hub.result.snapshot.at >= at + timedelta(seconds=25)


async def test_main_reload_keeps_debouncer_working(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """After a reload of the main entry an input event still produces a cycle; runtime is kept (3.7)."""
    entries = await _setup(hass, device_data("Heater"), **QUIET)
    hub = hub_of(hass)
    await advance(hass, freezer, 12, exact=True)
    engine = hub.engine
    runtime = hub.runtime("heater_uid")

    assert await hass.config_entries.async_reload(entries[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await advance(hass, freezer, 12, exact=True)
    base = hub.cycles
    set_power(hass, GRID, 300)
    await advance(hass, freezer, 6, exact=True)
    assert hub.cycles == base + 1
    assert hub.engine is engine
    assert hub.runtime("heater_uid") is runtime


async def test_update_entity_service_keeps_entities_available(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """`homeassistant.update_entity` schedules a cycle and never marks entities unavailable (3.8)."""
    await _setup(hass, device_data("Heater"), **QUIET)
    assert await async_setup_component(hass, "homeassistant", {})
    hub = hub_of(hass)
    await advance(hass, freezer, 12)
    base = hub.cycles
    targets = [
        "sensor.managed_power",
        "sensor.virtual_excess_power",
        "sensor.pv_excess_manager_heater_status",
        "switch.pv_excess_manager_heater_managed",
        "number.pv_excess_manager_heater_priority",
    ]
    await hass.services.async_call("homeassistant", "update_entity", {"entity_id": targets}, blocking=True)
    await advance(hass, freezer, 6)
    assert hub.cycles == base + 1
    for entity_id in targets:
        assert hass.states.get(entity_id).state not in ("unavailable", "unknown"), entity_id
    assert hub.coordinator.last_update_success


async def test_non_numeric_input_keeps_entities_available(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A non-numeric grid state is a reading quality, not an exception (3.2, 3.8)."""
    await _setup(hass, device_data("Heater"))
    hub = hub_of(hass)
    await advance(hass, freezer, 12)
    set_power(hass, GRID, "1,234")
    await advance(hass, freezer, 30, step=5)
    assert hub.result is not None
    assert hub.result.snapshot.status is DataStatus.HOLD
    assert "grid:not_numeric" in hub.result.snapshot.problems
    assert not [d for d in hub.engine.log if d.reason is Reason.INTERNAL_ERROR]
    assert hass.states.get("sensor.managed_power").state == "0"
    assert hass.states.get("sensor.pv_excess_manager_heater_status").state not in ("unavailable", "unknown")
    data_status = hass.states.get("sensor.pv_excess_manager_data_status")
    assert data_status.state == "hold"
    assert data_status.attributes["inputs"]["grid"]["quality"] == "held"  # last accepted frame's value
    assert "grid:not_numeric" in data_status.attributes["problems"]


async def test_stopped_new_power_sensors_unavailable_legacy_numeric(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """In stopped the new power sensors are unavailable, the legacy ones numeric; the repair issue follows (9.8)."""
    entries = await _setup(hass, device_data("Heater"))
    set_meter(hass, -1500)
    hub = hub_of(hass)
    await advance(hass, freezer, 12)
    assert hass.states.get("sensor.pv_excess_manager_grid_export").state == "1500"
    assert hass.states.get("sensor.virtual_excess_power").state == "1500"

    set_power(hass, GRID, "unavailable")
    await advance(hass, freezer, 60, step=5)
    assert hub.result.snapshot.status is DataStatus.HOLD
    assert hass.states.get("sensor.pv_excess_manager_grid_export").state == "1500"  # held
    assert hass.states.get("sensor.virtual_excess_power").state == "1500"

    await advance(hass, freezer, 70, step=5)
    assert hub.result.snapshot.status is DataStatus.STOPPED
    for key in ("grid_export", "grid_import", "surplus", "house_consumption"):
        assert hass.states.get(f"sensor.pv_excess_manager_{key}").state == "unavailable", key
    assert hass.states.get("sensor.virtual_excess_power").state == "0"
    assert hass.states.get("sensor.managed_power").state == "0"
    assert hass.states.get("sensor.pv_excess_manager_data_status").state == "stopped"

    issue_id = f"inputs_unavailable_{entries[0].entry_id}"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    await advance(hass, freezer, 600, step=10)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert set(issue.translation_placeholders) == {"since"}

    set_meter(hass, -1500)
    await advance(hass, freezer, 12)
    assert hub.result.snapshot.status is DataStatus.OK
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get("sensor.pv_excess_manager_grid_export").state == "1500"


async def test_production_untrusted_issue(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A balance that keeps failing marks production untrusted with a repair issue (3.5, 7.5)."""
    set_power(hass, PV, 0)
    entries = await _setup(hass, device_data("Heater"), power_production_entity_ids=[PV])
    hub = hub_of(hass)
    issue_id = f"production_untrusted_{entries[0].entry_id}"
    registry = ir.async_get(hass)
    for _ in range(12):  # export 2000 W with PV 0 W: consumption -2000 W
        set_meter(hass, -2000)
        set_power(hass, PV, 0)
        await advance(hass, freezer, 10, step=5)
    assert hub.engine.state.production_untrusted
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"entities": PV}

    for _ in range(3):  # PV matches again
        set_meter(hass, -2000)
        set_power(hass, PV, 2500)
        await advance(hass, freezer, 10, step=5)
    assert not hub.engine.state.production_untrusted
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_cycle_exception_recorded_as_internal_error(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception inside a cycle is logged as `internal_error`; entities stay available (3.8)."""
    await _setup(hass, device_data("Heater"))
    hub = hub_of(hass)
    await advance(hass, freezer, 6)
    events = async_capture_events(hass, EVENT_DECISION)

    def broken(*_args: object) -> None:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(hub.engine, "step", broken)
    await advance(hass, freezer, 11)
    assert [d for d in hub.engine.log if d.reason is Reason.INTERNAL_ERROR]
    assert [e for e in events if e.data["reason"] == "internal_error"]
    assert hass.states.get("sensor.pv_excess_manager_heater_status").state not in ("unavailable", "unknown")
    monkeypatch.undo()
    base = hub.cycles
    await advance(hass, freezer, 11)
    assert hub.cycles > base


async def test_legacy_excess_numeric_while_starting(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """`sensor.virtual_excess_power` is 0, not unknown, until the first accepted frame (9.8, legacy templates)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_power(hass, GRID, "unavailable")
    set_power(hass, BATTERY, 0)
    hass.states.async_set(SOC, "80", {"unit_of_measurement": "%"})
    await setup_entries(hass, main_data())
    hub = hub_of(hass)
    assert hass.states.get("sensor.virtual_excess_power").state == "0"
    await advance(hass, freezer, 30, step=5)
    assert hub.result is not None
    assert hub.result.snapshot.status is DataStatus.STARTING
    assert hass.states.get("sensor.virtual_excess_power").state == "0"
    assert hass.states.get("sensor.managed_power").state == "0"

    set_meter(hass, -1200)
    await advance(hass, freezer, 6)
    assert hub.result.snapshot.status is DataStatus.OK
    assert hass.states.get("sensor.virtual_excess_power").state == "1200"
