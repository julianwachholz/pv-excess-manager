"""Shared test fixtures: spec factories and a rig that drives the input layer with synthetic readings."""

from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.pv_excess_manager.core.credits import CreditDevice
from custom_components.pv_excess_manager.core.models import (
    DeviceSpec,
    EngineState,
    Kind,
    Limits,
    MainSpec,
    PowerSnapshot,
    Quality,
    Reading,
    SelfRegSpec,
    Timing,
    VariableSpec,
)
from custom_components.pv_excess_manager.core.snapshot import SnapshotBuilder

ZURICH = ZoneInfo("Europe/Zurich")
T0 = datetime(2026, 7, 1, 10, 0, tzinfo=UTC)

GRID = "sensor.grid_power"
BATTERY = "sensor.battery_power"
SOC = "sensor.battery_soc"


def make_main(**overrides: Any) -> MainSpec:
    """Build a main spec with the defaults of section 9.2 and synthetic entity ids."""
    values: dict[str, Any] = {
        "tz": ZURICH,
        "reset_time": time(5, 0),
        "grid_entity": GRID,
        "grid_invert": False,
        "production_entities": (),
        "production_includes_battery": False,
        "battery_entity": BATTERY,
        "battery_invert": False,
        "soc_entity": SOC,
        "battery_charge_power_w": None,
        "min_interval": timedelta(seconds=5),
        "heartbeat": timedelta(seconds=10),
        "input_max_age": timedelta(seconds=90),
        "soc_max_age": timedelta(seconds=900),
        "on_change_only": frozenset(),
        "hold": timedelta(seconds=120),
        "smoothing": timedelta(seconds=60),
        "limits": Limits(),
    }
    values.update(overrides)
    return MainSpec(**values)


def make_device(  # noqa: PLR0913
    uid: str,
    *,
    kind: Kind = Kind.BASIC,
    nominal: float = 1000.0,
    sensor: str | None = None,
    entity: str | None = None,
    ramp_grace: timedelta = timedelta(minutes=3),
    **timing: timedelta,
) -> DeviceSpec:
    """Build a device spec with defaults of section 9.3-9.5; extra keyword arguments override `Timing` fields."""
    zero = timedelta(0)
    timing_values = {
        "activate_delay": zero,
        "min_on": zero,
        "deactivate_delay": zero,
        "min_off": zero,
        "ramp_grace": ramp_grace,
        "external_override": timedelta(minutes=60),
    }
    timing_values.update(timing)
    variable = selfreg = None
    entity_id: str | None = entity or f"switch.{uid}"
    if kind is Kind.VARIABLE:
        variable = VariableSpec(max_w=nominal * 4, step_w=230.0, power_hold=zero, divide=1.0, has_power_entity=True)
    if kind is Kind.SELF_REGULATING:
        entity_id = None
        selfreg = SelfRegSpec(
            max_w=11000.0,
            feed_interval=timedelta(seconds=5),
            idle_release=timedelta(minutes=10),
            hook_start_delay=timedelta(minutes=1),
            hook_stop_delay=timedelta(minutes=5),
            has_feed=True,
            has_hooks=False,
        )
    return DeviceSpec(
        uid=uid,
        slug=uid,
        name=uid.replace("_", " ").title(),
        kind=kind,
        entity_id=entity_id,
        power_sensor=sensor,
        nominal_w=nominal,
        timing=Timing(**timing_values),
        standby_w=0.0,
        max_daily_runtime=None,
        goal=None,
        variable=variable,
        selfreg=selfreg,
    )


def at(seconds: float) -> datetime:
    """Return T0 plus `seconds`."""
    return T0 + timedelta(seconds=seconds)


class Rig:
    """Feeds synthetic readings into a `SnapshotBuilder`; times are seconds after `T0`."""

    def __init__(self, main: MainSpec, devices: Iterable[DeviceSpec] = (), *, managed: bool = True) -> None:
        self.main = main
        self.specs = {d.uid: d for d in devices}
        self.builder = SnapshotBuilder(main, list(self.specs.values()))
        self.state = EngineState()
        self.devices = {uid: CreditDevice(managed=managed, on=False) for uid in self.specs}
        self.history: list[PowerSnapshot] = []

    def report(self, entity_id: str, value: float | None, s: float, quality: Quality = Quality.OK) -> None:
        """Ingest one reading reported at `s`."""
        raw = quality.value if quality is not Quality.OK else str(value)
        reported = None if quality is Quality.MISSING else at(s)
        self.builder.ingest(Reading(entity_id, value if quality is Quality.OK else None, reported, quality, raw))

    def grid(self, s: float, value: float | None, quality: Quality = Quality.OK) -> None:
        """Report the grid power."""
        self.report(self.main.grid_entity, value, s, quality)

    def battery(self, s: float, value: float | None, quality: Quality = Quality.OK) -> None:
        """Report the battery power."""
        assert self.main.battery_entity
        self.report(self.main.battery_entity, value, s, quality)

    def soc(self, s: float, value: float | None, quality: Quality = Quality.OK) -> None:
        """Report the battery state of charge."""
        assert self.main.soc_entity
        self.report(self.main.soc_entity, value, s, quality)

    def meter(self, s: float, grid: float, battery: float | None = 0.0) -> None:
        """Report grid and battery of one poll."""
        self.grid(s, grid)
        if battery is not None and self.main.battery_entity:
            self.battery(s, battery)

    def power(self, uid: str, s: float, value: float | None, quality: Quality = Quality.OK) -> None:
        """Report a device's power sensor."""
        sensor = self.specs[uid].power_sensor
        assert sensor
        self.report(sensor, value, s, quality)

    def switch(self, uid: str, s: float, *, on: bool) -> None:
        """Switch a basic/variable device at `s` (on-state sample and current observation)."""
        spec = self.specs[uid]
        assert spec.entity_id
        self.builder.ingest_on_state(spec.entity_id, on, at(s))
        self.devices[uid] = replace(self.devices[uid], on=on, on_since=at(s) if on else None)

    def manage(self, uid: str, *, managed: bool) -> None:
        """Set a device's managed flag."""
        self.devices[uid] = replace(self.devices[uid], managed=managed)

    def step(self, s: float, *, started: bool = True) -> PowerSnapshot:
        """Run one builder step at `s`."""
        snapshot = self.builder.build(at(s), self.state, self.devices, started=started)
        self.history.append(snapshot)
        return snapshot

    def run(self, start: float, end: float, every: float = 5.0, before: Callable[[float], None] | None = None) -> None:
        """Step from `start` to `end` inclusive; `before(s)` may ingest readings before each step."""
        s = start
        while s <= end:
            if before is not None:
                before(s)
            self.step(s)
            s += every


@pytest.fixture
def main_spec() -> Callable[..., MainSpec]:
    """Return the main spec factory."""
    return make_main


@pytest.fixture
def device_spec() -> Callable[..., DeviceSpec]:
    """Return the device spec factory."""
    return make_device


@pytest.fixture
def rig() -> Callable[..., Rig]:
    """Return a factory for input-layer rigs."""
    return Rig
