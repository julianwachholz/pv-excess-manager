"""Faulty devices, actions and inputs: no flood, no frozen manager, a repair issue when it keeps failing."""

import asyncio
import logging
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.script import DATA_SCRIPTS
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

from custom_components.pv_excess_manager.const import DOMAIN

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
    setup_entries,
)

FEED = [{"action": "test.feed", "data": {"pgrid": "{{ pgrid }}"}}]


async def _run(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int, grid: float) -> None:
    """Let time pass with a meter poll every 30 s."""
    for elapsed in range(0, seconds, 5):
        if elapsed % 30 == 0:
            set_meter(hass, grid)
        await advance(hass, freezer, 5, step=5)


def _issue(hass: HomeAssistant, key: str, entry_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry_id}")


async def test_ignored_turn_off_shows_stopping_and_raises_an_issue(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A relay that ignores `turn_off`: the status shows the running device, retries back off, an issue appears."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "on")
    entries = await setup_entries(hass, main_data(), device_data("Heater"))
    calls = async_mock_service(hass, "switch", "turn_off")  # nothing happens
    await _run(hass, freezer, 30, 500)  # importing: the heater is not covered
    assert len(calls) == 1
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status is not None
    assert (status.state, status.attributes["reason"]) == ("stopping", "command_in_flight")
    await _run(hass, freezer, 15 * 60, 500)
    # each command times out after 1 min; retries follow after 1, 2 and 4 more minutes instead of one a minute
    assert len(calls) == 4
    assert _issue(hass, "command_failed", entries[1].entry_id) is not None
    state = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert state is not None
    assert state.state in ("stopping", "error")

    hass.states.async_set("switch.heater", "off")  # repaired: the next command finds it off
    await _run(hass, freezer, 60, 500)
    assert _issue(hass, "command_failed", entries[1].entry_id) is None


async def test_failing_turn_on_logs_once_per_streak_and_backs_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A `turn_on` that raises is retried with a growing wait; its traceback is logged once, not every attempt."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    attempts: list[Any] = []

    async def fail(_call: ServiceCall) -> None:
        attempts.append(dt_util.utcnow())
        msg = "relay offline"
        raise RuntimeError(msg)

    hass.services.async_register("switch", "turn_on", fail)
    await _run(hass, freezer, 10 * 60, -2000)
    gaps = [(b - a).total_seconds() for a, b in zip(attempts, attempts[1:], strict=False)]
    assert len(attempts) == 4  # waits of 1, 2 and 4 min
    assert gaps == pytest.approx([60, 120, 240], abs=6)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and "turn_on failed" in r.getMessage()]
    assert len(errors) == 1
    status = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert status is not None
    assert status.state == "error"
    assert "relay offline" in status.attributes["explanation"]


async def test_failing_feed_logs_once_per_streak(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A feed script that raises every 5 s logs one error with its traceback, not two per feed."""
    register_inputs(hass, [GRID, BATTERY, SOC, "sensor.wallbox_power"])
    hass.states.async_set("sensor.wallbox_power", "0", {"unit_of_measurement": "W"})
    await setup_entries(hass, main_data(), device_data("Wallbox", "self_regulating", feed_actions=FEED))
    feeds: list[Any] = []

    async def fail(_call: ServiceCall) -> None:
        feeds.append(dt_util.utcnow())
        msg = "charger offline"
        raise RuntimeError(msg)

    hass.services.async_register("test", "feed", fail)
    for _ in range(12):
        hass.states.async_set("sensor.wallbox_power", "0", {"unit_of_measurement": "W"})
        await _run(hass, freezer, 5, -2000)
    assert len(feeds) >= 10
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "feed failed" in errors[0].getMessage()


async def test_hanging_turn_on_does_not_pile_up(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A service call that never returns times out; at most one call per device is waiting at any time."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    pending: list[asyncio.Event] = []
    release = asyncio.Event()

    async def hang(_call: ServiceCall) -> None:
        marker = asyncio.Event()
        pending.append(marker)
        try:
            await release.wait()
        finally:
            marker.set()

    hass.services.async_register("switch", "turn_on", hang)
    most = 0
    for second in range(0, 12 * 60, 5):  # background tasks hang, so the clock is moved without waiting for them
        if second % 30 == 0:
            set_meter(hass, -2000)
        freezer.tick(timedelta(seconds=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        most = max(most, sum(not m.is_set() for m in pending))
    assert len(pending) >= 3  # it is retried
    assert most == 1
    release.set()
    await hass.async_block_till_done()


async def test_reloads_do_not_leak_scripts(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Every reload of a device with actions unloads the scripts of the previous setup."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    hook = [{"action": "test.hook"}]
    entries = await setup_entries(
        hass, main_data(), device_data("Heater", activate_actions=hook, deactivate_actions=hook)
    )
    await advance(hass, freezer, 6)
    scripts = len(hass.data[DATA_SCRIPTS])
    for _ in range(5):
        assert await hass.config_entries.async_reload(entries[1].entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entries[1].state is ConfigEntryState.LOADED
    assert len(hass.data[DATA_SCRIPTS]) == scripts


async def test_variable_device_with_a_fan_power_entity_still_starts(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A `fan` power entity has no watt scale: without activate actions the device is switched on without a level."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("fan.vent", "off")
    vent = device_data(
        "Vent", "variable", entity_id="fan.vent", power_entity_id="fan.vent", nominal_power=500, power_max=2000
    )
    await setup_entries(hass, main_data(), vent)
    turn_on = async_mock_service(hass, "fan", "turn_on")
    await _run(hass, freezer, 30, -3000)
    assert len(turn_on) == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "fan.vent" in r.getMessage()]
    assert len(warnings) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_nan_priority_is_refused_and_cycles_go_on(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """`number.set_value` lets NaN through its range check; the Priority number refuses it."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    await _run(hass, freezer, 10, -2000)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": "number.pv_excess_manager_heater_priority", "value": "nan"},
            blocking=True,
        )
    state = hass.states.get("number.pv_excess_manager_heater_priority")
    assert state is not None
    assert state.state == "50.0"
    hub = hub_of(hass)
    cycles = hub.cycles
    await _run(hass, freezer, 30, -2000)
    assert hub.cycles > cycles


async def test_cycles_that_keep_failing_raise_an_issue(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    """Every cycle raising freezes the manager: one logged traceback and one decision, then a repair issue."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    entries = await setup_entries(hass, main_data(), device_data("Heater"))
    hub = hub_of(hass)
    assert hub.engine is not None
    step = hub.engine.step

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        msg = "broken"
        raise ValueError(msg)

    monkeypatch.setattr(hub.engine, "step", broken)
    await _run(hass, freezer, 60, -2000)
    assert _issue(hass, "internal_error", entries[0].entry_id) is not None
    tracebacks = [r for r in caplog.records if r.levelno >= logging.ERROR and "cycle failed" in r.getMessage()]
    assert len(tracebacks) == 1
    assert len([d for d in hub.engine.log if d.reason.value == "internal_error"]) == 1

    monkeypatch.setattr(hub.engine, "step", step)
    await _run(hass, freezer, 15, -2000)
    assert _issue(hass, "internal_error", entries[0].entry_id) is None


async def test_controlled_entity_missing_for_long_raises_an_issue(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A renamed or dead controlled entity shows as `device_unavailable`, and after 10 minutes as a repair issue."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    entries = await setup_entries(hass, main_data(), device_data("Heater"))  # switch.heater does not exist
    await _run(hass, freezer, 5 * 60, -2000)
    assert _issue(hass, "entity_unavailable", entries[1].entry_id) is None
    await _run(hass, freezer, 6 * 60, -2000)
    issue = _issue(hass, "entity_unavailable", entries[1].entry_id)
    assert issue is not None
    assert issue.translation_placeholders == {"name": "Heater", "entity": "switch.heater"}
    hass.states.async_set("switch.heater", "off")
    await _run(hass, freezer, 15, -2000)
    assert _issue(hass, "entity_unavailable", entries[1].entry_id) is None


async def test_disabled_managed_switch_keeps_the_device_managed(hass: HomeAssistant) -> None:
    """A Managed switch the owner disabled never restores: the entry's `initial_managed` decides (as in 0.x)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch",
        DOMAIN,
        "pv_excess_manager_heater_managed",
        suggested_object_id="pv_excess_manager_heater_managed",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await setup_entries(hass, main_data(), device_data("Heater", initial_managed=True))
    assert hub_of(hass).devices["heater_uid"].managed is True


async def test_status_after_the_main_entry_is_removed(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Without the main entry no cycles run, and the device status says so instead of keeping its last phase."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.heater", "off")
    entries = await setup_entries(hass, main_data(), device_data("Heater"))
    async_mock_service(hass, "switch", "turn_on")
    await _run(hass, freezer, 10, -2000)
    state = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert state is not None
    assert state.attributes["reason"] == "command_in_flight"
    assert await hass.config_entries.async_remove(entries[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get("sensor.pv_excess_manager_heater_status")
    assert state is not None
    assert state.attributes["reason"] == "not_configured"


async def test_migrated_device_named_data_keeps_its_status_sensor(hass: HomeAssistant) -> None:
    """A device slug `data` (the flow rejects it, migration cannot): its status sensor does not collide."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    hass.states.async_set("switch.data", "off")
    await setup_entries(hass, main_data(), device_data("Data"))
    registry = er.async_get(hass)
    main_status = registry.async_get("sensor.pv_excess_manager_data_status")
    device_status = registry.async_get("sensor.pv_excess_manager_data_device_status")
    assert main_status is not None
    assert device_status is not None
    assert main_status.config_entry_id != device_status.config_entry_id
    assert hub_of(hass).status_entity_id("data_uid") == "sensor.pv_excess_manager_data_device_status"
