"""Diagnostics of the main entry and of device entries (7.4)."""

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_dumps
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_mock_service
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from custom_components.pv_excess_manager.const import DOMAIN
from custom_components.pv_excess_manager.diagnostics import async_get_config_entry_diagnostics
from tools.replay.history import load
from tools.replay.sim import Options, Replay, load_setup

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
)

START = "2026-07-01 10:00:00+00:00"
END = "2026-07-01 10:03:00+00:00"  # end of `_setup`: six meter polls 30 s apart
HOOK = [{"action": "script.secret_heater_hook", "data": {"token": "abc"}}]


def _entry(data: dict[str, Any], entry_id: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data=data,
        version=2,
        minor_version=1,
        unique_id=data["unique_id"],
        title=data["name"],
        entry_id=entry_id,
    )


def _without_decision_times(data: dict[str, Any]) -> dict[str, Any]:
    """A copy without the `at` of each decision (a cycle merged with the heartbeat moves them by 5 s)."""
    result = copy.deepcopy(data)
    for key in ("decision_log", "decisions"):
        for decision in result.get(key) or []:
            decision.pop("at", None)
    return result


async def _diagnostics(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Diagnostics as the download serialises them (HA's JSON encoder, so the data must be JSON-safe)."""
    return json.loads(json_dumps(await async_get_config_entry_diagnostics(hass, entry)))


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> dict[str, MockConfigEntry]:
    freezer.move_to(START)
    async_mock_service(hass, "script", "secret_heater_hook")
    async_mock_service(hass, "goecharger_api2", "set_pv_data")
    register_inputs(hass, [GRID, BATTERY, SOC, "sensor.wallbox_power"])
    set_meter(hass, -2500)
    hass.states.async_set("switch.heater", "off")
    set_power(hass, "sensor.heater_power", 0)
    set_power(hass, "sensor.wallbox_power", 0)
    heater = device_data(
        "Heater",
        nominal_power=1500,
        power_sensor_entity_id="sensor.heater_power",
        activate_actions=HOOK,
        migrated_from={"activate_actions": HOOK, "min_daily_runtime": 60},
    )
    entries = {
        "main": _entry(main_data(), "entry_main"),
        "heater": _entry(heater, "entry_heater"),
        "wallbox": _entry(device_data("Wallbox", "self_regulating"), "entry_wallbox"),
    }
    for entry in entries.values():
        entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    for _ in range(4):  # a few meter polls, one with a dropout, so frames and counters have content
        await advance(hass, freezer, 30)
        set_meter(hass, -2500)
    set_power(hass, GRID, "unavailable")
    await advance(hass, freezer, 30)
    set_meter(hass, -2400)
    await advance(hass, freezer, 30)
    return entries


async def test_diagnostics_snapshot(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    snapshot: SnapshotAssertion,
) -> None:
    """Main and device diagnostics match their snapshots; device actions are redacted, also in `migrated_from`."""
    entries = await _setup(hass, freezer)

    main = await _diagnostics(hass, entries["main"])
    heater = await _diagnostics(hass, entries["heater"])
    wallbox = await _diagnostics(hass, entries["wallbox"])
    # the debouncer and the heartbeat may or may not merge one cycle depending on timer order: the step count, the
    # capture (which lists the steps) and the times of the decisions are checked below instead of in the snapshot
    assert _without_decision_times(main) == snapshot(name="main", exclude=props("capture", "cycles"))
    assert _without_decision_times(heater) == snapshot(name="heater")
    assert _without_decision_times(wallbox) == snapshot(name="wallbox")
    for decisions in (main["decision_log"], heater["decisions"], wallbox["decisions"]):
        times = [datetime.fromisoformat(d["at"]) for d in decisions]
        assert times == sorted(times)
        assert all(datetime.fromisoformat(START) <= t <= datetime.fromisoformat(END) for t in times)

    # main: inputs, frames, counters, devices, log, store and the capture in the replay format
    assert set(main["inputs"]) == {"grid", "battery", "soc"}
    grid = main["inputs"]["grid"]
    assert grid["entity_id"] == GRID
    assert grid["raw"] == "-2400"
    assert grid["unit"] == "W"
    assert grid["quality"] == "ok"
    assert grid["on_change_only"] is False
    assert main["frames"]["last_accepted"]["accepted"] is True
    assert main["frames"]["last_rejected"] is not None
    assert main["frames"]["last_rejected"]["accepted"] is False
    assert main["frames"]["last_rejected"]["problems"]
    counters = main["data_status_counters"]
    assert set(counters["minutes"]) == {"starting", "ok", "hold", "stopped"}
    assert counters["minutes"]["ok"] > 0
    assert counters["hold_episodes"] == 1
    assert set(main["devices"]) == {"heater_uid", "wallbox_uid"}
    assert main["decision_log"]
    assert main["store"]["version"] == 1
    assert {item["type"] for item in main["capture"]} >= {"reading", "on_state", "step"}
    steps = [item for item in main["capture"] if item["type"] == "step"]
    assert len(steps) == main["hub"]["cycles"]
    readings = [item for item in main["capture"] if item["type"] == "reading" and item["entity_id"] == GRID]
    assert {"entity_id", "value", "reported", "quality", "raw"} <= set(readings[-1])
    assert readings[-1]["value"] == -2400.0

    # device: spec, runtime, observation, policy, explanation, decisions, migrated_from
    assert heater["spec"]["kind"] == "basic"
    assert heater["runtime"]["goal"]["phase"] == "idle"
    assert heater["observed"]["is_on"] is not None
    assert heater["policy"]["values"]["usable"] is True
    assert heater["explanation"]["message"]
    assert isinstance(heater["decisions"], list)
    assert wallbox["spec"]["selfreg"]["max_w"] == 11000

    assert heater["entry"]["data"]["activate_actions"] == "**REDACTED**"
    assert heater["migrated_from"]["activate_actions"] == "**REDACTED**"
    assert heater["migrated_from"]["min_daily_runtime"] == 60
    assert wallbox["entry"]["data"]["feed_actions"] == "**REDACTED**"
    for data in (main, heater, wallbox):
        text = json.dumps(data)
        assert "secret_heater_hook" not in text
        assert "set_pv_data" not in text


@pytest.mark.parametrize("which", ["main", "heater"])
async def test_diagnostics_without_running_hub(hass: HomeAssistant, which: str) -> None:
    """Diagnostics work before the main entry runs (device entry only) and never raise."""
    datas = {"heater": device_data("Heater"), "main": main_data()}
    entry = _entry(datas[which], f"entry_{which}")
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    data = await _diagnostics(hass, entry)
    assert data["entry"]["title"] == datas[which]["name"]
    if which == "main":
        assert isinstance(data["capture"], list)
        assert data["inputs"]["grid"]["raw"] is None
    else:
        assert data["loaded"] is True
        assert data["explanation"] is None


async def test_capture_of_a_running_hub_replays_steady_devices(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tmp_path: Path
) -> None:
    """
    A capture the hub produced replays with every device known from the start (7.4, 10.4).

    The capture keeps 30 minutes. A heater that stayed on, an on-change-only SOC that never changed and a dryer
    that a person switched on in the window have no item at the window start in the engine's capture; diagnostics
    adds their state there, and the replay of the download uses it.
    """
    freezer.move_to(START)
    register_inputs(hass, [GRID, BATTERY])
    register_inputs(hass, [SOC], platform="template")  # on-change-only: never re-reported while steady
    set_meter(hass, -500, soc=80)
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("switch.dryer", "off")
    set_power(hass, "sensor.heater_power", 1500)
    heater = device_data(
        "Heater", nominal_power=1500, power_sensor_entity_id="sensor.heater_power", battery_min_soc=20
    )
    # more than the pool ever covers: the engine never commands the dryer (its switch would not respond, and a
    # failure streak is not in the capture), so the switch by hand is its only change
    dryer = device_data("Dryer", nominal_power=3000, battery_min_soc=20)
    entries = [_entry(main_data(), "entry_main"), _entry(heater, "entry_heater"), _entry(dryer, "entry_dryer")]
    for entry in entries:
        entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    hub = hub_of(hass)
    assert hub.on_change_only == {SOC}
    for minute in range(36):
        if minute == 20:
            hass.states.async_set("switch.dryer", "on")  # by hand
        for _ in range(2):  # a meter poll every 30 s; the SOC stays as it is
            set_power(hass, GRID, -200 if minute >= 20 else -500)
            set_power(hass, BATTERY, 0)
            set_power(hass, "sensor.heater_power", 1500)
            await advance(hass, freezer, 30, step=5)

    main = await _diagnostics(hass, entries[0])
    capture = main["capture"]
    engine_items = hub.engine.capture()
    assert not any(i["type"] == "on_state" and i["entity_id"] == "switch.heater" for i in engine_items)
    assert not any(i["type"] == "reading" and i["entity_id"] == SOC for i in engine_items)
    initial = [i for i in capture if i.get("initial")]
    assert capture[len(initial) :] == json.loads(json_dumps(engine_items))
    by_entity = {i["entity_id"]: i for i in initial}
    assert set(by_entity) == {SOC, "switch.heater", "switch.dryer"}
    assert by_entity[SOC]["value"] == 80.0
    assert by_entity["switch.heater"]["is_on"] is True
    assert by_entity["switch.heater"]["at"] == datetime.fromisoformat(START).isoformat()
    assert by_entity["switch.dryer"] == {
        "type": "on_state",
        "entity_id": "switch.dryer",
        "is_on": False,
        "at": by_entity["switch.dryer"]["at"],
        "initial": True,
        "inferred": True,
    }

    _replay_matches_hub(tmp_path, main, [dict(e.data) for e in entries[1:]])


def _replay_matches_hub(tmp_path: Path, main: dict[str, Any], devices: list[dict[str, Any]]) -> None:
    """Replay a main diagnostics download: devices and the SOC are known from the start, the end matches the hub."""
    capture = main["capture"]
    download = tmp_path / "diagnostics.json"
    download.write_text(json.dumps({"home_assistant": {}, "data": main}), encoding="utf-8")
    setup = {
        "tz": "UTC",
        "main": main["entry"]["data"],
        "devices": devices,
        "roles": {"soc": {"on_change_only": True}},
    }
    setup_path = tmp_path / "setup.replay.yaml"
    setup_path.write_text(json.dumps(setup), encoding="utf-8")
    replay = Replay(load_setup(setup_path), load([download]), Options(templates=False))
    result = replay.run()

    assert result.recorded_steps
    assert len(result.timeline) == len([i for i in capture if i["type"] == "step"])
    assert not [note for note in result.notes if "has no state" in note]
    for row in result.timeline:
        assert row["heater.phase"] not in {"", "device_unavailable"}
        assert row["dryer.phase"] not in {"", "device_unavailable"}
        assert row["soc"] == 80.0
        assert "battery_soc_unknown" not in {row["heater.reason"], row["dryer.reason"]}
    assert result.timeline[0]["dryer.on"] == 0
    assert result.timeline[-1]["dryer.on"] == 1
    assert result.timeline[-1]["heater.on"] == 1
    for uid, slug in (("heater_uid", "heater"), ("dryer_uid", "dryer")):
        assert result.timeline[-1][f"{slug}.phase"] == main["devices"][uid]["explanation"]["phase"]
