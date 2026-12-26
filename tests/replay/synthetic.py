"""
A seeded synthetic day in Home Assistant history format (10.4): sine PV, random house load, a battery that soaks up
export, a heater switched by a previous controller, and injected dropouts. Nothing here comes from a real house.
"""

import json
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

TZ = ZoneInfo("Europe/Berlin")
DAY = datetime(2026, 6, 15, tzinfo=TZ)
GRID = "sensor.grid_power"
BATTERY = "sensor.battery_power"
SOC = "sensor.battery_soc"
PV = "sensor.pv_power"
HEATER = "switch.heater"
HEATER_POWER = "sensor.heater_power"
HEATER_ACTIVE = "switch.pv_excess_manager_pv_excess_manager_heater_active"
DRYER = "switch.dryer"
WALLBOX_POWER = "sensor.wallbox_power"
POLL = timedelta(seconds=33)
HEATER_W = 2000.0


def local(hhmm: str) -> datetime:
    """A local time on the synthetic day."""
    hours, minutes = (int(x) for x in hhmm.split(":"))
    return DAY.replace(hour=hours, minute=minutes)


@dataclass
class History:
    """Per-entity state changes, written in `/api/history/period` format (minimal responses after the first)."""

    attributes: dict[str, dict[str, Any]] = field(default_factory=dict)
    changes: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)

    def set(self, entity_id: str, at: datetime, state: str, attributes: dict[str, Any] | None = None) -> None:
        """Record a state; an unchanged state is not a change (history holds changes only)."""
        if attributes is not None:
            self.attributes.setdefault(entity_id, attributes)
        items = self.changes.setdefault(entity_id, [])
        if items and items[-1][1] == state:
            return
        items.append((at, state))

    def to_json(self) -> list[list[dict[str, Any]]]:
        """Return the history response."""
        out = []
        for entity_id, items in self.changes.items():
            first_at, first_state = items[0]
            stamp = first_at.astimezone(ZoneInfo("UTC")).isoformat()
            entity = [
                {
                    "entity_id": entity_id,
                    "state": first_state,
                    "attributes": self.attributes.get(entity_id, {}),
                    "last_changed": stamp,
                    "last_updated": stamp,
                }
            ]
            entity += [
                {"state": state, "last_changed": at.astimezone(ZoneInfo("UTC")).isoformat()} for at, state in items[1:]
            ]
            out.append(entity)
        return out


def pv_w(at: datetime) -> float:
    """Clear-sky-like PV between 06:00 and 20:00, peak 6 kW at 13:00."""
    hours = (at - DAY).total_seconds() / 3600
    if not 6 <= hours <= 20:
        return 0.0
    return 6000.0 * math.sin(math.pi * (hours - 6) / 14) ** 2


def synthetic_day(  # noqa: PLR0913
    start: str = "05:00",
    end: str = "19:00",
    *,
    seed: int = 7,
    battery: bool = True,
    grid_dropout: tuple[str, str] | None = ("10:00", "10:04"),
    pv_glitch: str | None = "11:00",
    heater: tuple[str, str] = ("11:30", "13:30"),
) -> History:
    """Generate the day; the heater runs 11:30-13:30 (or `heater`) under the previous controller."""
    rng = random.Random(seed)  # noqa: S311 - synthetic data, not cryptography
    history = History()
    power = {"unit_of_measurement": "W", "device_class": "power"}
    t, stop = local(start), local(end)
    load, soc = 400.0, 40.0
    heater_on = (local(heater[0]), local(heater[1]))
    dropout = (local(grid_dropout[0]), local(grid_dropout[1])) if grid_dropout else None
    history.set(DRYER, t, "off", {})
    history.set(WALLBOX_POWER, t, "0", power)
    while t <= stop:
        load = min(max(load + rng.uniform(-60, 60), 250.0), 900.0)
        on = heater_on[0] <= t < heater_on[1]
        heater = HEATER_W + rng.uniform(-20, 20) if on else 0.0
        pv = pv_w(t) * rng.uniform(0.97, 1.0)
        battery_w = 0.0
        if battery:
            export = pv - load - heater
            battery_w = -min(max(export, 0.0), 3000.0) if soc < 95 else 0.0
            soc = min(soc - battery_w * POLL.total_seconds() / 3600 / 100, 100.0)  # 10 kWh
        grid = load + heater - pv - battery_w
        if dropout and dropout[0] <= t < dropout[1]:
            history.set(GRID, t, "unavailable", power)
        else:
            history.set(GRID, t, f"{grid:.0f}", power)
        if battery:
            history.set(BATTERY, t + timedelta(seconds=1), f"{battery_w:.0f}", power)
            history.set(SOC, t + timedelta(seconds=1), f"{soc:.0f}", {"unit_of_measurement": "%"})
        glitch = pv_glitch is not None and local(pv_glitch) <= t < local(pv_glitch) + POLL
        history.set(PV, t, "50" if glitch else f"{pv:.0f}", power)
        history.set(HEATER, t, "on" if on else "off", {})
        history.set(HEATER_ACTIVE, t, "on" if on else "off", {})
        history.set(HEATER_POWER, t + timedelta(seconds=2), f"{heater:.0f}", power)
        t += POLL
    return history


def setup_data(*, battery: bool = True, **extra: Any) -> dict[str, Any]:
    """Setup YAML content for the synthetic day (version-2 entry data)."""
    main: dict[str, Any] = {
        "grid_consumption_entity_id": GRID,
        "power_production_entity_ids": [PV],
        "battery_consumption_entity_id": BATTERY,
        "battery_soc_entity_id": SOC,
        "reset_time": "05:00:00",
    }
    if not battery:
        main.pop("battery_soc_entity_id")
    devices = [
        {
            "device_type": "basic",
            "name": "Heater",
            "unique_id": "heater_uid",
            "entity_id": HEATER,
            "power_sensor_entity_id": HEATER_POWER,
            "nominal_power": HEATER_W,
            "ontime_duration_min": 10,
            "delay_activate_min": 1,
            "priority": 10,
        },
        {
            "device_type": "basic",
            "name": "Dryer",
            "unique_id": "dryer_uid",
            "entity_id": DRYER,
            "nominal_power": 300,
            "priority": 50,
        },
        {
            "device_type": "self_regulating",
            "name": "Wallbox",
            "unique_id": "wallbox_uid",
            "power_sensor_entity_id": WALLBOX_POWER,
            "nominal_power": 1380,
            "power_max": 11000,
            "feed_actions": [{"action": "charger.set_pv_data", "data": {"pgrid": "{{ pgrid }}"}}],
            "priority": 30,
        },
    ]
    data: dict[str, Any] = {"tz": "Europe/Berlin", "tariff_per_kwh": 0.3, "main": main, "devices": devices}
    data.update(extra)
    return data


def write_inputs(directory: Path, history: History, setup: dict[str, Any]) -> tuple[Path, Path]:
    """Write `day.history.json` and `setup.replay.yaml` into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    history_path = directory / "day.history.json"
    history_path.write_text(json.dumps(history.to_json()), encoding="utf-8")
    setup_path = directory / "setup.replay.yaml"
    setup_path.write_text(yaml.safe_dump(setup), encoding="utf-8")
    return history_path, setup_path
