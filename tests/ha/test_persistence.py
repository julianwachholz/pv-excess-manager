"""Persistence through the Store and restore at start (section 8)."""

import copy
from datetime import time, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant import loader
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_mock_service, async_test_home_assistant, mock_restore_cache

from custom_components.pv_excess_manager.const import STORAGE_KEY
from custom_components.pv_excess_manager.core import GoalPhase, LockReason
from custom_components.pv_excess_manager.core.timers import goal_day
from custom_components.pv_excess_manager.hub import Hub

from .conftest import (
    BATTERY,
    GRID,
    SOC,
    advance,
    device_data,
    hub_of,
    main_data,
    make_entry,
    register_inputs,
    set_meter,
    setup_entries,
)

GOAL = {
    "goal_enabled": True,
    "goal_needed_template": "{{ true }}",
    "goal_done_template": "{{ false }}",
    "goal_max_forced_min": 120,
    "goal_surplus_use": "always",
}


def _stored(hass_storage: dict[str, Any], devices: dict[str, Any]) -> None:
    now = dt_util.utcnow()
    day = goal_day(now, dt_util.get_default_time_zone(), time(5))
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORAGE_KEY,
        "data": {"goal_day": day.isoformat(), "devices": devices},
    }


async def _start(hass: HomeAssistant, *datas: dict[str, Any]) -> None:
    """Set the entries up before Home Assistant has started, then start it (the real start order)."""
    hass.set_state(CoreState.not_running)
    register_inputs(hass, [GRID, BATTERY, SOC])
    await setup_entries(hass, *datas)
    assert hub_of(hass).engine is None
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hub_of(hass).engine is not None


async def test_state_written_while_cycling(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """Cycles every 5 s for 2 min still write the state (the delayed save is not pushed back)."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -2000)
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater"))
    calls = async_mock_service(hass, "switch", "turn_on")
    hub = hub_of(hass)
    for i in range(24):
        set_meter(hass, -2000 - i)  # an input change every 5 s keeps the cycles coming
        if calls and hass.states.get("switch.heater").state == "off":
            hass.states.async_set("switch.heater", "on", context=calls[0].context)
        await advance(hass, freezer, 5)
    assert hub.cycles >= 20
    assert hub.store.writes >= 1
    stored = hass_storage[STORAGE_KEY]["data"]
    device = stored["devices"]["heater_uid"]
    assert device["commanded_on"] is True
    assert device["last_seen_on"] is True
    assert device["last_command_kind"] == "turn_on"
    assert device["runtime_today_s"] >= 60


async def test_restart_restores_locks_and_forced_goal(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """A stored min-on lock and a forced goal survive a restart; the device is not switched (4.9, 8)."""
    freezer.move_to("2026-07-01 20:00:00+00:00")  # 13:00 local, inside the forcing window from 12:00
    now = dt_util.utcnow()
    locked_until = now + timedelta(minutes=25)
    _stored(
        hass_storage,
        {
            "heater_uid": {
                "commanded_on": True,
                "last_command_at": (now - timedelta(minutes=5)).isoformat(),
                "last_command_kind": "turn_on",
                "on_since": (now - timedelta(minutes=5)).isoformat(),
                "off_since": None,
                "locked_until": locked_until.isoformat(),
                "lock_reason": "min_on",
                "setpoint_w": 0.0,
                "runtime_today_s": 600,
                "last_seen_on": True,
                "goal": {
                    "phase": "forced",
                    "since": (now - timedelta(minutes=10)).isoformat(),
                    "rearm": True,
                    "forcing_closed": False,
                    "forced_runtime_s": 600,
                    "carried_over": False,
                },
                "feed": {"accepting": True, "charging": False},
            }
        },
    )
    hass.states.async_set("switch.heater", "on")
    set_meter(hass, 1000)  # importing: no surplus
    await _start(
        hass, main_data(), device_data("Heater", ontime_duration_min=30, goal_latest_start="12:00:00", **GOAL)
    )
    calls = async_mock_service(hass, "switch", "turn_off")
    hub = hub_of(hass)
    await advance(hass, freezer, 6)

    assert calls == []
    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert rt.locked_until == locked_until
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.on_since == now - timedelta(minutes=5)
    assert rt.goal.phase is GoalPhase.FORCED
    assert rt.goal.forced_runtime >= timedelta(seconds=600)
    assert rt.runtime_today >= timedelta(seconds=600)
    assert not [d for d in hub.engine.log if d.kind == "external_change"]
    assert hass.states.get("sensor.pv_excess_manager_heater_goal").state == "forced"
    assert hass.states.get("sensor.pv_excess_manager_heater_status").state == "forced"


async def _forced_run(hass: HomeAssistant, freezer: FrozenDateTimeFactory, datas: tuple[dict[str, Any], ...]) -> Hub:
    """Run the heater's forced goal for two minutes on grid power."""
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, 1000)  # importing: the heater runs only because its goal is forced
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, *datas)
    calls = async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 20)  # pending, then forced
    assert len(calls) == 1
    hass.states.async_set("switch.heater", "on", context=calls[0].context)
    for _ in range(24):
        set_meter(hass, 1000)
        await advance(hass, freezer, 5)
    return hub_of(hass)


async def test_restart_from_what_a_running_instance_wrote(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """The Store written while cycling restores locks and a forced goal after a crash (no final write) (4.9, 8)."""
    freezer.move_to("2026-07-01 20:00:00+00:00")  # 13:00 local, inside the forcing window from 12:00
    datas = (main_data(), device_data("Heater", ontime_duration_min=30, goal_latest_start="12:00:00", **GOAL))
    hub = await _forced_run(hass, freezer, datas)
    before = hub.runtime("heater_uid")
    assert before is not None
    assert before.lock_reason is LockReason.MIN_ON
    assert before.goal.phase is GoalPhase.FORCED
    assert hub.store.writes >= 1
    stored = copy.deepcopy(hass_storage[STORAGE_KEY])  # written while cycling, before the crash
    restore = [
        hass.states.get("sensor.pv_excess_manager_heater_daily_runtime"),
        hass.states.get("switch.pv_excess_manager_heater_managed"),
    ]
    locked_until, on_since = before.locked_until, before.on_since
    stored_runtime = stored["data"]["devices"]["heater_uid"]["runtime_today_s"]
    stored_forced = stored["data"]["devices"]["heater_uid"]["goal"]["forced_runtime_s"]
    assert stored_runtime >= 60
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)  # the old instance goes quiet
    await advance(hass, freezer, 15)  # a save still pending in the old instance lands now
    hass_storage[STORAGE_KEY] = stored  # ... and the crash loses it again

    freezer.tick(timedelta(minutes=2))  # downtime
    async with async_test_home_assistant(
        config_dir=hass.config.config_dir, initial_state=CoreState.not_running
    ) as restarted:
        restarted.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
        mock_restore_cache(restarted, restore)
        set_meter(restarted, 1000)
        restarted.states.async_set("switch.heater", "on")
        await _start(restarted, *datas)
        off = async_mock_service(restarted, "switch", "turn_off")
        new_hub = hub_of(restarted)
        assert new_hub is not hub
        await advance(restarted, freezer, 12)

        rt = new_hub.runtime("heater_uid")
        assert rt is not None
        assert off == []
        assert rt.locked_until == locked_until
        assert rt.lock_reason is LockReason.MIN_ON
        assert rt.on_since == on_since
        assert rt.goal.phase is GoalPhase.FORCED
        assert rt.goal.forced_runtime.total_seconds() >= stored_forced
        gained = rt.runtime_today.total_seconds() - stored_runtime
        assert 0 <= gained <= 30  # the downtime is not counted
        assert not [d for d in new_hub.engine.log if d.kind == "external_change"]
        assert restarted.states.get("sensor.pv_excess_manager_heater_status").state == "forced"
        assert restarted.states.get("switch.pv_excess_manager_heater_managed").state == "on"
        await restarted.async_stop(force=True)


async def test_late_device_entry_gets_its_stored_state(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """A device set up after the engine started (entries in creation order) still gets its stored state."""
    now = dt_util.utcnow()
    _stored(
        hass_storage,
        {
            "heater_uid": {
                "commanded_on": False,
                "off_since": (now - timedelta(minutes=2)).isoformat(),
                "locked_until": (now + timedelta(minutes=8)).isoformat(),
                "lock_reason": "min_off",
                "runtime_today_s": 900,
                "last_seen_on": False,
            }
        },
    )
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, -3000)
    hass.states.async_set("switch.heater", "off")
    await setup_entries(hass, main_data(), device_data("Heater", offtime_duration_min=10))
    calls = async_mock_service(hass, "switch", "turn_on")
    await advance(hass, freezer, 12)
    rt = hub_of(hass).runtime("heater_uid")
    assert rt is not None
    assert rt.lock_reason is LockReason.MIN_OFF
    assert rt.runtime_today >= timedelta(seconds=900)
    assert calls == []  # still locked off despite the surplus
    assert hass.states.get("sensor.pv_excess_manager_heater_status").state == "locked_off"


async def test_runtime_seeded_from_restored_sensor(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """Without stored runtime, today's restored Daily runtime state seeds `runtime_today` (8)."""
    now = dt_util.utcnow()
    _stored(hass_storage, {"dryer_uid": {"runtime_today_s": 300, "last_seen_on": False, "commanded_on": False}})
    old = now - timedelta(days=2)
    mock_restore_cache(
        hass,
        [
            State("sensor.pv_excess_manager_heater_daily_runtime", "0.5", {"unit_of_measurement": "h"}),
            State("sensor.pv_excess_manager_dryer_daily_runtime", "1200", {"unit_of_measurement": "s"}),
            State(
                "sensor.pv_excess_manager_fan_daily_runtime",
                "700",
                {"unit_of_measurement": "s"},
                last_changed=old,
                last_reported=old,
                last_updated=old,
            ),
        ],
    )
    for name in ("heater", "dryer", "fan"):
        hass.states.async_set(f"switch.{name}", "off")
    set_meter(hass, 1000)
    await _start(hass, main_data(), device_data("Heater"), device_data("Dryer"), device_data("Fan"))
    hub = hub_of(hass)
    await advance(hass, freezer, 6)

    def runtime(uid: str) -> float:
        rt = hub.runtime(uid)
        assert rt is not None
        return rt.runtime_today.total_seconds()

    assert runtime("heater_uid") == pytest.approx(1800)
    assert runtime("dryer_uid") == pytest.approx(300)  # stored runtime wins
    assert runtime("fan_uid") == 0  # restored state from an earlier goal day
    assert hass.states.get("sensor.pv_excess_manager_heater_daily_runtime").state == "1800"


async def test_device_entry_set_up_after_cycles_gets_the_restore_rules(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """A device entry set up after the hub has cycled still gets the first-step restore rules (4.9, 8)."""
    now = dt_util.utcnow()
    locked_until = now + timedelta(minutes=25)
    _stored(
        hass_storage,
        {
            "heater_uid": {
                "commanded_on": True,
                "last_command_at": (now - timedelta(minutes=5)).isoformat(),
                "last_command_kind": "turn_on",
                "off_since": (now - timedelta(hours=1)).isoformat(),
                "locked_until": locked_until.isoformat(),
                "lock_reason": "min_on",
                "last_seen_on": False,
            }
        },
    )
    register_inputs(hass, [GRID, BATTERY, SOC])
    set_meter(hass, 1000)  # importing: no surplus
    hass.states.async_set("switch.heater", "on")  # our TURN_ON took effect while Home Assistant was down
    await setup_entries(hass, main_data())
    hub = hub_of(hass)
    await advance(hass, freezer, 12)
    assert hub.cycles >= 1

    entry = make_entry(device_data("Heater", ontime_duration_min=30))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    calls = async_mock_service(hass, "switch", "turn_off")
    await advance(hass, freezer, 12)

    rt = hub.runtime("heater_uid")
    assert rt is not None
    assert not [d for d in hub.engine.log if d.kind == "external_change"]
    assert rt.lock_reason is LockReason.MIN_ON
    assert rt.locked_until == locked_until
    assert calls == []
    assert hass.states.get("sensor.pv_excess_manager_heater_status").state == "locked_on"
