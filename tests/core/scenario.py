"""
Scenario DSL for engine tests (10.2): synthetic inputs, a plant model and the invariants of 4.1.

Times in the DSL are local wall times in the scenario's time zone ("12:02:05" on the scenario date, or a full
"2026-07-01 12:02:05"). A scenario ingests synthetic samples with per-input cadence and lag, steps the real
`Engine`, applies its commands to a plant model and checks the invariants after every step:

- grid = load - pv + sum of managed device draws - battery (battery + = discharge); an optional battery model
  holds the grid at 0 within its limits; a fixed battery of 0 W trickles `IDLE_BATTERY_W` when the house is
  exactly balanced, so a long scenario never produces an all-zero (or suspect-zero) frame by accident;
- a device draws after a configurable ramp; variable devices draw their setpoint;
- an optional go-e model moves its draw towards `draw - pgrid` by one 230 W step per 5 s on every feed.
"""

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from custom_components.pv_excess_manager.core.allocation import DISPLACEMENT_LOCKS
from custom_components.pv_excess_manager.core.engine import Engine
from custom_components.pv_excess_manager.core.models import (
    Command,
    CommandClass,
    CommandKind,
    CycleResult,
    DataStatus,
    Decision,
    DeviceSpec,
    EngineState,
    Explanation,
    Feed,
    GoalSpec,
    Kind,
    Limits,
    MainSpec,
    Observed,
    PolicyValues,
    Quality,
    Reading,
    Reason,
    SelfRegSpec,
    SurplusUse,
    Timing,
    VariableSpec,
)
from custom_components.pv_excess_manager.core.timers import is_locked

GRID = "sensor.grid_power"
BATTERY = "sensor.battery_power"
SOC = "sensor.battery_soc"
PV = "sensor.pv_power"
TOLERANCE = 1e-6
GOE_STEP_W = 230.0
IDLE_BATTERY_W = 1.0  # discharge of an idle battery when grid and battery would both be exactly 0 W

Policy = Any  # a constant, or a callable(scenario) -> value evaluated every cycle (template stand-in)


def dur(value: str | float | timedelta | None) -> timedelta:
    """Parse "33s", "2m", "1h30m", "90" (seconds) or a number of seconds."""
    if value is None:
        return timedelta(0)
    if isinstance(value, timedelta):
        return value
    if isinstance(value, int | float):
        return timedelta(seconds=value)
    total = timedelta(0)
    number = ""
    for char in value.strip():
        if char.isdigit() or char == ".":
            number += char
            continue
        unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[char]
        total += timedelta(seconds=float(number) * unit)
        number = ""
    if number:
        total += timedelta(seconds=float(number))
    return total


def _hhmm(value: str | None) -> time | None:
    if value is None:
        return None
    hours, minutes = value.split(":")[:2]
    return time(int(hours), int(minutes))


# --- device definitions -----------------------------------------------------------------------------------------


@dataclass
class GoalDef:
    """Goal section of a device; `needed`, `done` and `force_allowed` are policies (template stand-ins)."""

    needed: Policy
    done: Policy
    latest_start: str | None = None
    force_until: str | None = None
    max_forced: str = "120m"
    surplus_use: str = "always"
    force_allowed: Policy = True


def goal(needed: Policy, done: Policy, **kwargs: Any) -> GoalDef:
    """Build a goal definition."""
    return GoalDef(needed=needed, done=done, **kwargs)


@dataclass
class DeviceDef:
    """A device of a scenario: its spec parameters, its policies and its plant behaviour."""

    uid: str
    kind: Kind
    nominal: float
    sensor: str | None = None
    entity: str | None = None
    draw: float | None = None  # plant draw when on (basic); None = nominal
    ramp: str = "0s"  # plant ramp: draws 0 for this long after switching on
    activate: str = "0s"
    min_on: str = "0s"
    deactivate: str = "0s"
    min_off: str = "0s"
    ramp_grace: str = "3m"
    override: str = "60m"
    standby: float = 0.0
    max_runtime: str | None = None
    priority: Policy = 50
    min_soc: Policy = 0.0
    usable: Policy = True
    errors: Policy = ()
    goal: GoalDef | None = None
    managed: bool = True
    initially_on: bool = False
    # variable
    max_w: float = 0.0
    step: float = 230.0
    power_hold: str = "0s"
    divide: float = 1.0
    # self-regulating
    feed_every: str = "5s"
    idle_release: str = "10m"
    hook_start: str = "1m"
    hook_stop: str = "5m"
    hooks: bool = False
    has_feed: bool = True
    car_max: float = 11000.0  # what the car takes at most (0 = full)
    connected: bool = True  # car plugged in (the plant only charges when connected)
    # plant faults
    refuse: bool = False  # switches itself off 10 s after our TURN_ON
    stuck: bool = False  # ignores commands
    polling: bool = False  # a polling integration: our commands show up later with a foreign context
    report_delay: str = "10s"  # how much later a polling integration shows our commands
    power_on_change: bool = False  # the power sensor reports only when its value changes (never re-reports)

    def spec(self) -> DeviceSpec:
        """Build the device spec."""
        zero = timedelta(0)
        timing = Timing(
            activate_delay=dur(self.activate),
            min_on=dur(self.min_on),
            deactivate_delay=dur(self.deactivate),
            min_off=dur(self.min_off),
            ramp_grace=dur(self.ramp_grace),
            external_override=dur(self.override),
        )
        variable = selfreg = goal_spec = None
        entity = self.entity or f"switch.{self.uid}"
        if self.kind is Kind.VARIABLE:
            variable = VariableSpec(
                max_w=self.max_w or self.nominal * 4,
                step_w=self.step,
                power_hold=dur(self.power_hold),
                divide=self.divide,
                has_power_entity=True,
            )
        if self.kind is Kind.SELF_REGULATING:
            entity = None
            timing = Timing(zero, zero, zero, zero, zero, zero)
            selfreg = SelfRegSpec(
                max_w=self.max_w or 11000.0,
                feed_interval=dur(self.feed_every),
                idle_release=dur(self.idle_release),
                hook_start_delay=dur(self.hook_start),
                hook_stop_delay=dur(self.hook_stop),
                has_feed=self.has_feed,
                has_hooks=self.hooks,
            )
        if self.goal is not None:
            goal_spec = GoalSpec(
                latest_start=_hhmm(self.goal.latest_start),
                force_until=_hhmm(self.goal.force_until),
                max_forced=dur(self.goal.max_forced),
                surplus_use=SurplusUse(self.goal.surplus_use),
                has_force_condition=self.goal.force_allowed is not True,
            )
        return DeviceSpec(
            uid=self.uid,
            slug=self.uid,
            name=self.uid.replace("_", " ").title(),
            kind=self.kind,
            entity_id=entity,
            power_sensor=self.sensor,
            nominal_w=self.nominal,
            timing=timing,
            standby_w=self.standby,
            max_daily_runtime=dur(self.max_runtime) if self.max_runtime else None,
            goal=goal_spec,
            variable=variable,
            selfreg=selfreg,
        )


def _sensor(uid: str, sensor: str | bool | None) -> str | None:
    if sensor is True:
        return f"sensor.{uid}_power"
    if sensor is False or sensor is None:
        return None
    return sensor


def basic(uid: str, nominal: float = 1000.0, *, sensor: str | bool | None = True, **kwargs: Any) -> DeviceDef:
    """A basic (on/off) device; `sensor=True` gives it its own power sensor."""
    return DeviceDef(uid, Kind.BASIC, nominal, sensor=_sensor(uid, sensor), **kwargs)


def variable(uid: str, nominal: float, max_w: float, *, sensor: str | bool | None = True, **kwargs: Any) -> DeviceDef:
    """A variable-power device."""
    return DeviceDef(uid, Kind.VARIABLE, nominal, sensor=_sensor(uid, sensor), max_w=max_w, **kwargs)


def selfreg(uid: str, nominal: float = 1380.0, *, max_w: float = 11000.0, **kwargs: Any) -> DeviceDef:
    """A self-regulating device (go-e model); it always has a power sensor."""
    return DeviceDef(uid, Kind.SELF_REGULATING, nominal, sensor=f"sensor.{uid}_power", max_w=max_w, **kwargs)


# --- plant ------------------------------------------------------------------------------------------------------


@dataclass
class Plant:
    """Plant state of one device."""

    on: bool = False
    on_since: datetime | None = None
    changed_at: datetime | None = None
    changed_by_us: bool = False
    setpoint: float = 0.0
    draw_override: float | None = None
    unavailable: bool = False
    car_draw: float = 0.0


@dataclass
class Input:
    """A periodic input report."""

    entity: str
    every: timedelta
    next_at: datetime
    on_change_only: bool = False
    last_value: float | None = None
    drop_until: datetime | None = None
    drop_quality: Quality = Quality.UNAVAILABLE
    silent_until: datetime | None = None


@dataclass
class Step:
    """One recorded engine step."""

    at: datetime
    result: CycleResult
    commands: tuple[Command, ...]


@dataclass(order=True)
class _Event:
    at: datetime
    order: int
    action: Callable[[], None] = field(compare=False)


class Scenario:
    """Drives an `Engine` with synthetic inputs and a plant model; see the module docstring."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        devices: Iterable[DeviceDef] = (),
        tz: str = "Europe/Zurich",
        reset: str = "05:00",
        start: str = "2026-07-01 12:00:00",
        battery: bool = True,
        soc: bool = True,
        production: bool = False,
        battery_model: tuple[float, float] | None = None,  # (max charge W, max discharge W)
        charge_power: float | None = None,
        on_change_only: Iterable[str] = (),
        state: EngineState | None = None,
        **main: Any,
    ) -> None:
        self.tz = ZoneInfo(tz)
        self.now = self._parse(start, datetime.fromisoformat("2000-01-01 00:00:00").replace(tzinfo=self.tz))
        self.defs: dict[str, DeviceDef] = {d.uid: d for d in devices}
        self.specs = [d.spec() for d in self.defs.values()]
        roles = {"grid": GRID, "battery": BATTERY, "soc": SOC, "pv": PV}
        self.main = MainSpec(
            tz=self.tz,
            reset_time=_hhmm(reset) or time(5),
            grid_entity=GRID,
            grid_invert=False,
            production_entities=(PV,) if production else (),
            production_includes_battery=False,
            battery_entity=BATTERY if battery else None,
            battery_invert=False,
            soc_entity=SOC if soc else None,
            battery_charge_power_w=charge_power,
            min_interval=timedelta(seconds=5),
            heartbeat=dur(main.pop("heartbeat", "10s")),
            input_max_age=dur(main.pop("input_max_age", "90s")),
            soc_max_age=dur(main.pop("soc_max_age", "900s")),
            on_change_only=frozenset(roles[r] for r in on_change_only),
            hold=dur(main.pop("hold", "120s")),
            smoothing=dur(main.pop("smoothing", "60s")),
            limits=Limits(**main.pop("limits", {})),
        )
        assert not main, f"unknown main options {main}"
        self.engine = Engine(self.main, self.specs, state)
        self.load = 0.0
        self.pv_w = 0.0
        self.battery_w = 0.0
        self.battery_model = battery_model
        self.soc_value: float = 80.0
        self.inputs: dict[str, Input] = {}
        self.power_every = timedelta(seconds=5)
        self.power_next: dict[str, datetime] = {}
        self.power_drop: dict[str, datetime] = {}
        self.power_last: dict[str, tuple[float, datetime]] = {}  # latest report of every power sensor
        self.plant: dict[str, Plant] = {}
        self.managed: dict[str, bool] = {uid: d.managed for uid, d in self.defs.items()}
        self.steps: list[Step] = []
        self.feeds: list[tuple[datetime, str, Feed | None]] = []
        self.feed_frame_budgets: list[float] = []  # frame budget in force at each entry of `feeds`
        self.feed_next: dict[str, datetime] = {}
        self.grid_log: list[tuple[datetime, float]] = []
        self._events: list[_Event] = []
        self.manual_commands: list[tuple[datetime, Command]] = []
        self._order = 0
        self._origin = self.now
        for role in ("grid", "battery", "soc", "pv"):
            entity = roles[role]
            if role == "battery" and not battery:
                continue
            if role == "soc" and not soc:
                continue
            if role == "pv" and not production:
                continue
            every = timedelta(seconds=60 if role == "soc" else 33)
            self.inputs[role] = Input(entity, every, self.now, on_change_only=entity in self.main.on_change_only)
        for uid, d in self.defs.items():
            plant = Plant(on=d.initially_on, changed_at=self.now - timedelta(hours=1))
            if d.initially_on:
                plant.on_since = plant.changed_at
                plant.setpoint = d.nominal
            self.plant[uid] = plant
            if d.sensor:  # the hub ingests every current state at start: first samples a little earlier
                self.power_next.setdefault(d.sensor, self.now - timedelta(seconds=5))
            if d.kind is Kind.SELF_REGULATING:
                self.feed_next[uid] = self.now
            else:
                self.engine.ingest_on_state(self.specs_by_uid[uid].entity_id or "", plant.on, plant.changed_at)

    # --- time ---------------------------------------------------------------------------------------------

    @property
    def specs_by_uid(self) -> dict[str, DeviceSpec]:
        """Device specs by uid."""
        return {s.uid: s for s in self.specs}

    def _parse(self, value: str, base: datetime | None = None) -> datetime:
        """Local wall time -> aware UTC (the engine works in UTC; local arithmetic would break across DST)."""
        reference = base or self.now
        local_ref = reference.astimezone(self.tz)
        text = value.strip()
        if " " in text or "T" in text:
            parsed = datetime.fromisoformat(text)
            local = parsed.replace(tzinfo=self.tz) if parsed.tzinfo is None else parsed
            return local.astimezone(UTC)
        parts = [int(p) for p in text.split(":")]
        while len(parts) < 3:  # noqa: PLR2004
            parts.append(0)
        local = local_ref.replace(hour=parts[0], minute=parts[1], second=parts[2], microsecond=0, fold=0)
        return local.astimezone(UTC)

    def t(self, value: str) -> datetime:
        """Parse a scenario time (local)."""
        return self._parse(value)

    def local(self, at: datetime) -> str:
        """Local `HH:MM:SS` of a time."""
        return at.astimezone(self.tz).strftime("%H:%M:%S")

    def at(self, value: str) -> Scenario:
        """Run until `value` (if later) and continue configuring from there."""
        target = self._parse(value)
        if target > self.now:
            self.run_until(value)
        return self

    # --- inputs -------------------------------------------------------------------------------------------

    def _input(self, role: str, value: float | None, every: str | None, lag: str | None) -> Scenario:
        source = self.inputs[role]
        if every is not None or lag is not None:
            if every is not None:
                source.every = dur(every)
            source.next_at = self.now + dur(lag)
        if role == "soc" and value is not None:
            self.soc_value = value
        return self

    def grid(self, base: float, *, every: str | None = None, lag: str | None = None) -> Scenario:
        """Set the grid power without managed devices (load - pv) and optionally the grid cadence."""
        self.load = base
        self.pv_w = 0.0
        return self._input("grid", None, every, lag)

    def house(self, *, load: float | None = None, pv: float | None = None) -> Scenario:
        """Set house load and production separately."""
        if load is not None:
            self.load = load
        if pv is not None:
            self.pv_w = pv
        return self

    def pv(self, value: float, *, every: str | None = None, lag: str | None = None) -> Scenario:
        """Set the production and optionally its cadence."""
        self.pv_w = value
        return self._input("pv", None, every, lag)

    def battery(self, value: float, *, every: str | None = None, lag: str | None = None) -> Scenario:
        """Set the battery power (+ = discharge) and optionally its cadence."""
        self.battery_w = value
        return self._input("battery", None, every, lag)

    def soc(self, value: float, *, every: str | None = None, lag: str | None = None) -> Scenario:
        """Set the battery state of charge and optionally its cadence."""
        return self._input("soc", value, every, lag)

    def power(self, uid: str, value: float) -> Scenario:
        """Override a device's plant draw (W) while it is on (None-like reset with `power(uid, -1)`)."""
        self.plant[uid].draw_override = None if value < 0 else value
        self._report_change(uid, self.now)
        return self

    def drop(self, role: str, until: str, quality: Quality = Quality.UNAVAILABLE) -> Scenario:
        """Reports of an input carry `quality` from now until `until`."""
        self.inputs[role].drop_until = self._parse(until)
        self.inputs[role].drop_quality = quality
        return self

    def silence(self, role: str, until: str) -> Scenario:
        """An input does not report from now until `until`."""
        self.inputs[role].silent_until = self._parse(until)
        return self

    def reported_once(self, uid: str, value: float, ago: str) -> Scenario:
        """
        A device's power sensor last wrote `value` this long ago (an on-change-only sensor that stays at it).

        The hub ingests every input once at start with its `last_reported`; this stands in for that report.
        """
        sensor = self.defs[uid].sensor
        assert sensor
        at = self.now - dur(ago)
        self.power_last[sensor] = (value, at)
        self.engine.ingest(Reading(sensor, value, at, Quality.OK, str(value)))
        return self

    def drop_power(self, uid: str, until: str) -> Scenario:
        """A device's power sensor is unavailable until `until`."""
        sensor = self.defs[uid].sensor
        assert sensor
        self.power_drop[sensor] = self._parse(until)
        return self

    # --- devices and policies -----------------------------------------------------------------------------

    def set(self, uid: str, **policies: Any) -> Scenario:
        """Change policy constants of a device (priority, usable, min_soc, ...)."""
        d = self.defs[uid]
        for key, value in policies.items():
            assert hasattr(d, key), key
            setattr(d, key, value)
        return self

    def manage(self, uid: str, *, managed: bool) -> Scenario:
        """Toggle a device's Managed switch."""
        self.managed[uid] = managed
        self.engine.set_managed(self.now, uid, managed)
        return self

    def switch(self, uid: str, *, on: bool, by_us: bool = False) -> Scenario:
        """Switch a device in the plant now (outside the integration unless `by_us`)."""
        self._apply_switch(uid, on=on, at=self.now, by_us=by_us)
        return self

    def unavailable(self, uid: str, *, value: bool = True) -> Scenario:
        """The controlled entity becomes unavailable (or available again)."""
        self.plant[uid].unavailable = value
        return self

    def plug(self, uid: str, *, connected: bool) -> Scenario:
        """Plug a car in or out (self-regulating plant)."""
        self.defs[uid].connected = connected
        if not connected:
            self.plant[uid].car_draw = 0.0
        return self

    def car(self, uid: str, *, max_w: float) -> Scenario:
        """Limit what the car takes (0 = full)."""
        self.defs[uid].car_max = max_w
        return self

    def manual(self, uid: str, *, on: bool) -> Command | None:
        """Use the Active switch now."""
        cmd = self.engine.manual(self.now, uid, on=on)
        if cmd is not None:
            self._apply_commands((cmd,))
            self.manual_commands.append((self.now, cmd))
        return cmd

    def _apply_switch(self, uid: str, *, on: bool, at: datetime, by_us: bool) -> None:
        plant = self.plant[uid]
        if plant.on == on:
            return
        plant.on = on
        plant.changed_at = at
        plant.changed_by_us = by_us
        plant.on_since = at if on else None
        if not on:
            plant.setpoint = 0.0
        spec = self.specs_by_uid[uid]
        if spec.entity_id and not plant.unavailable:
            self.engine.ingest_on_state(spec.entity_id, on, at)
        self._report_change(uid, at)
        ramp = dur(self.defs[uid].ramp)
        if on and ramp > timedelta(0):
            self._report_change(uid, at + ramp)
        if on and self.defs[uid].refuse:
            later = at + timedelta(seconds=10)
            self._schedule(later, lambda: self._apply_switch(uid, on=False, at=later, by_us=False))

    def _report_change(self, uid: str, at: datetime) -> None:
        """Smart plugs report a change of their power within about a second."""
        sensor = self.defs[uid].sensor
        if sensor and self.defs[uid].kind is not Kind.SELF_REGULATING:
            later = at + timedelta(seconds=1)
            self._schedule(later, lambda: self._report_power(sensor, later))

    def draw(self, uid: str, at: datetime | None = None) -> float:
        """Plant draw of a device at `at`."""
        at = at or self.now
        d, plant = self.defs[uid], self.plant[uid]
        if d.kind is Kind.SELF_REGULATING:
            return plant.car_draw
        if not plant.on or plant.on_since is None or at - plant.on_since < dur(d.ramp):
            return 0.0
        if plant.draw_override is not None:
            return plant.draw_override
        if d.kind is Kind.VARIABLE:
            return plant.setpoint
        return d.draw if d.draw is not None else d.nominal

    def grid_value(self, at: datetime) -> float:
        """Grid power the meter would show at `at`."""
        raw = self.load - self.pv_w + sum(self.draw(uid, at) for uid in self.defs)
        return raw - self.battery_value(raw)

    def battery_value(self, raw: float) -> float:
        """Battery power for a raw grid value (fixed, or the battery model holding the grid at 0)."""
        if self.battery_model is None:
            if self.battery_w == 0 and raw == 0 and self.main.battery_entity is not None:
                return IDLE_BATTERY_W  # pools are unchanged: the grid shows the same watts exported
            return self.battery_w
        charge, discharge = self.battery_model
        return min(max(raw, -charge), discharge)

    # --- running ------------------------------------------------------------------------------------------

    def _schedule(self, at: datetime, action: Callable[[], None]) -> None:
        self._order += 1
        self._events.append(_Event(at, self._order, action))
        self._events.sort()

    def _report(self, role: str, source: Input, at: datetime) -> None:
        if source.silent_until is not None and at < source.silent_until:
            return
        if role == "grid":
            value = self.grid_value(at)
        elif role == "battery":
            value = self.battery_value(self.load - self.pv_w + sum(self.draw(uid, at) for uid in self.defs))
        elif role == "soc":
            value = self.soc_value
        else:
            value = self.pv_w
        if source.drop_until is not None and at < source.drop_until:
            self.engine.ingest(Reading(source.entity, None, at, source.drop_quality, source.drop_quality.value))
            source.last_value = None
            return
        if source.on_change_only and value == source.last_value:
            return
        source.last_value = value
        if role == "grid":
            self.grid_log.append((at, value))
        self.engine.ingest(Reading(source.entity, value + 0.0, at, Quality.OK, str(value)))

    def _report_power(self, sensor: str, at: datetime) -> None:
        drop = self.power_drop.get(sensor)
        if drop is not None and at < drop:
            self.engine.ingest(Reading(sensor, None, at, Quality.UNAVAILABLE, "unavailable"))
            return
        value = sum(self.draw(uid, at) for uid, d in self.defs.items() if d.sensor == sensor)
        last = self.power_last.get(sensor)
        if self._on_change(sensor) and last is not None and last[0] == value:
            return
        self.power_last[sensor] = (value, at)
        self.engine.ingest(Reading(sensor, value, at, Quality.OK, str(value)))

    def _on_change(self, sensor: str) -> bool:
        return any(d.power_on_change for d in self.defs.values() if d.sensor == sensor)

    def _power_reading(self, uid: str) -> Reading:
        """The power sensor's state now, as Home Assistant shows it (with its latest report time)."""
        sensor = self.defs[uid].sensor
        assert sensor
        drop = self.power_drop.get(sensor)
        if drop is not None and self.now < drop:
            return Reading(sensor, None, self.now, Quality.UNAVAILABLE)
        if self._on_change(sensor) and sensor in self.power_last:
            value, at = self.power_last[sensor]
            return Reading(sensor, value, at, Quality.OK)
        return Reading(sensor, self.draw(uid), self.now, Quality.OK)

    def _process_until(self, until: datetime) -> None:
        while True:
            candidates: list[tuple[datetime, int, Callable[[], None]]] = []
            if self._events and self._events[0].at <= until:
                event = self._events[0]
                candidates.append((event.at, 0, lambda: self._events.pop(0).action()))
            for role, source in self.inputs.items():
                if source.next_at <= until:
                    candidates.append((source.next_at, 1, lambda r=role, s=source: self._fire_input(r, s)))
            for sensor, next_at in self.power_next.items():
                if next_at <= until:
                    candidates.append((next_at, 2, lambda sen=sensor: self._fire_power(sen)))
            if not candidates:
                return
            candidates.sort(key=lambda c: (c[0], c[1]))
            candidates[0][2]()

    def _fire_input(self, role: str, source: Input) -> None:
        at = source.next_at
        source.next_at = at + source.every
        self._report(role, source, at)

    def _fire_power(self, sensor: str) -> None:
        at = self.power_next[sensor]
        self.power_next[sensor] = at + self.power_every
        self._report_power(sensor, at)

    def observed(self) -> dict[str, Observed]:
        """Observations of every device now."""
        result: dict[str, Observed] = {}
        for uid, d in self.defs.items():
            plant = self.plant[uid]
            power = self._power_reading(uid) if d.sensor else None
            is_on = None if d.kind is Kind.SELF_REGULATING or plant.unavailable else plant.on
            result[uid] = Observed(
                managed=self.managed[uid],
                is_on=is_on,
                changed_at=plant.changed_at,
                changed_by_us=plant.changed_by_us,
                power=power,
                setpoint_w=plant.setpoint if d.kind is Kind.VARIABLE else None,
            )
        return result

    def _value(self, policy: Policy) -> Any:
        return policy(self) if callable(policy) else policy

    def policies(self) -> dict[str, PolicyValues]:
        """Policy values of every device now (callables stand in for templates)."""
        result: dict[str, PolicyValues] = {}
        for uid, d in self.defs.items():
            needed = done = None
            force_allowed = True
            if d.goal is not None:
                needed = self._value(d.goal.needed)
                done = self._value(d.goal.done)
                force_allowed = bool(self._value(d.goal.force_allowed))
            priority = self._value(d.priority)
            min_soc = self._value(d.min_soc)
            result[uid] = PolicyValues(
                priority=int(priority),
                priority_from_template=callable(d.priority),
                min_soc=float(min_soc),
                min_soc_from_template=callable(d.min_soc),
                usable=bool(self._value(d.usable)),
                needed=needed,
                done=done,
                force_allowed=force_allowed,
                errors=tuple(self._value(d.errors)),
            )
        return result

    def tick(self, step: timedelta) -> Step:
        """Advance by `step`: inputs and plant events up to the new time, one engine step, commands, feeds."""
        target = self.now + step
        self._process_until(target)
        self.now = target
        before = {uid: replace(rt) for uid, rt in self.engine.state.devices.items()}
        result = self.engine.step(self.now, self.observed(), self.policies())
        record = Step(self.now, result, result.commands)
        self.steps.append(record)
        self._check_invariants(result, before)
        self._apply_commands(result.commands)
        self._feeds()
        return record

    def run_until(self, value: str, step: str = "5s") -> Scenario:
        """Step until `value` (inclusive) every `step`."""
        target = self._parse(value)
        delta = dur(step)
        while self.now + delta <= target + timedelta(microseconds=1):
            self.tick(delta)
        return self

    def run_for(self, duration: str, step: str = "5s") -> Scenario:
        """Step for `duration`."""
        target = self.now + dur(duration)
        delta = dur(step)
        while self.now + delta <= target:
            self.tick(delta)
        return self

    def _apply_commands(self, commands: Iterable[Command]) -> None:
        for cmd in commands:
            d = self.defs[cmd.uid]
            if d.stuck or cmd.kind in (CommandKind.HOOK_START, CommandKind.HOOK_STOP):
                continue
            plant = self.plant[cmd.uid]
            at = self.now + (dur(d.report_delay) if d.polling else timedelta(seconds=1))
            ours = not d.polling
            if cmd.kind is CommandKind.SET_POWER and cmd.power_w is not None:
                plant.setpoint = cmd.power_w
                self._report_change(cmd.uid, self.now)
            elif cmd.kind is CommandKind.TURN_ON:
                if cmd.power_w is not None:
                    plant.setpoint = cmd.power_w
                self._schedule(at, lambda uid=cmd.uid, a=at, o=ours: self._apply_switch(uid, on=True, at=a, by_us=o))
            elif cmd.kind is CommandKind.TURN_OFF:
                self._schedule(at, lambda uid=cmd.uid, a=at, o=ours: self._apply_switch(uid, on=False, at=a, by_us=o))

    def _feeds(self) -> None:
        for uid, next_at in list(self.feed_next.items()):
            if next_at > self.now:
                continue
            d = self.defs[uid]
            self.feed_next[uid] = self.now + dur(d.feed_every)
            reading = self._power_reading(uid)
            usable = bool(self._value(d.usable))
            feed = self.engine.feed(self.now, uid, reading, self.managed[uid], usable)
            self.feeds.append((self.now, uid, feed))
            self.feed_frame_budgets.append(self.engine.state.devices[uid].feed.frame_budget_w)
            if feed is None or not d.connected:
                continue
            self._goe(uid, feed)

    def _goe(self, uid: str, feed: Feed) -> None:
        """go-e model: move the draw towards `draw - pgrid` by one 230 W step per 5 s, in whole steps."""
        d, plant = self.defs[uid], self.plant[uid]
        steps = max(1, round(dur(d.feed_every).total_seconds() / 5))
        target = min(feed.draw_w - feed.pgrid_w, d.car_max)
        if target + TOLERANCE < d.nominal:
            target = 0.0
        draw = plant.car_draw
        if draw == 0.0:
            plant.car_draw = d.nominal if target > 0 else 0.0
            return
        level = math.floor((target - d.nominal) / GOE_STEP_W + TOLERANCE) if target > 0 else -1
        wanted = d.nominal + level * GOE_STEP_W if level >= 0 else 0.0
        if wanted > draw:
            draw = min(wanted, draw + GOE_STEP_W * steps)
        elif wanted < draw:
            draw = max(wanted, draw - GOE_STEP_W * steps)
            if draw + TOLERANCE < d.nominal:
                draw = 0.0
        plant.car_draw = draw

    # --- invariants (4.1) ---------------------------------------------------------------------------------

    def _check_invariants(self, result: CycleResult, before: Mapping[str, Any]) -> None:  # noqa: PLR0912
        status = result.snapshot.status
        surplus = [c for c in result.commands if c.cls is CommandClass.SURPLUS]
        assert len(surplus) <= 1, f"{self.local(self.now)}: two surplus commands {surplus}"
        if status in (DataStatus.HOLD, DataStatus.STARTING):
            assert not surplus, f"{self.local(self.now)}: surplus command in {status}"
        uids = [c.uid for c in result.commands]
        assert len(uids) == len(set(uids)), f"{self.local(self.now)}: two commands for one device {uids}"
        observed = self.observed()
        frame_new = result.snapshot.frame_new
        for cmd in result.commands:
            if cmd.kind is CommandKind.TURN_ON and status is not DataStatus.OK:
                assert cmd.reason is Reason.GOAL_FORCED, f"{self.local(self.now)}: TURN_ON in {status}"
            obs = observed[cmd.uid]
            assert obs.managed, f"{self.local(self.now)}: command to unmanaged {cmd.uid}"
            if self.defs[cmd.uid].kind is not Kind.SELF_REGULATING:
                assert obs.is_on is not None, f"{self.local(self.now)}: command without observation {cmd.uid}"
            explanation = result.explanations[cmd.uid]
            growth = 0.0
            if cmd.cls is CommandClass.SURPLUS and cmd.kind is CommandKind.TURN_ON:
                growth = cmd.power_w if cmd.power_w is not None else self.specs_by_uid[cmd.uid].nominal_w
                growth -= explanation.keep_w
            if cmd.cls is CommandClass.SURPLUS and cmd.kind is CommandKind.SET_POWER and cmd.power_w is not None:
                growth = cmd.power_w - before[cmd.uid].setpoint_w
            if growth > TOLERANCE:
                assert explanation.free_w is not None
                assert explanation.free_w + TOLERANCE >= growth, f"{self.local(self.now)}: unfunded growth {cmd}"
            if cmd.reason is Reason.DISPLACED:
                rt = before[cmd.uid]
                locked = rt.lock_reason in DISPLACEMENT_LOCKS and is_locked(rt.locked_until, self.now)
                assert not locked, f"{self.local(self.now)}: displaced under a lock {cmd}"
        for uid, budget in result.budgets.items():
            max_w = self.specs_by_uid[uid].selfreg.max_w  # type: ignore[union-attr]
            assert -TOLERANCE <= budget <= max_w + TOLERANCE, f"budget {budget} out of range"
            rt = self.engine.state.devices[uid]
            if status is DataStatus.OK and not frame_new:
                assert budget <= rt.feed.frame_budget_w + TOLERANCE, f"{self.local(self.now)}: budget above frame"
            explanation = result.explanations[uid]
            if status is DataStatus.OK and explanation.free_w is not None and budget > TOLERANCE:
                limit = explanation.credit_w + max(explanation.free_w, 0.0)
                assert budget <= limit + TOLERANCE, f"{self.local(self.now)}: budget {budget} > {limit}"

    # --- queries ------------------------------------------------------------------------------------------

    def commands(
        self, uid: str | None = None, *, kinds: Iterable[CommandKind] | None = None
    ) -> list[tuple[str, str, str]]:
        """Issued commands as `(HH:MM:SS, uid, kind)` (manual commands excluded)."""
        wanted = set(kinds) if kinds is not None else None
        return [
            (self.local(s.at), c.uid, c.kind.value)
            for s in self.steps
            for c in s.commands
            if (uid is None or c.uid == uid) and (wanted is None or c.kind in wanted)
        ]

    def command_objects(self, uid: str | None = None) -> list[tuple[datetime, Command]]:
        """Issued commands with their step times."""
        return [(s.at, c) for s in self.steps for c in s.commands if uid is None or c.uid == uid]

    def step_at(self, value: str | None = None) -> Step:
        """The last step at or before `value` (default: the latest step)."""
        if value is None:
            return self.steps[-1]
        target = self._parse(value)
        found = [s for s in self.steps if s.at <= target]
        assert found, f"no step at or before {value}"
        return found[-1]

    def explain(self, uid: str, at: str | None = None) -> Explanation:
        """Explanation of a device at a step."""
        return self.step_at(at).result.explanations[uid]

    def result(self, at: str | None = None) -> CycleResult:
        """Cycle result at a step."""
        return self.step_at(at).result

    def reasons(self, uid: str) -> list[Reason]:
        """Distinct reasons of a device in order of appearance."""
        seen: list[Reason] = []
        for s in self.steps:
            reason = s.result.explanations[uid].reason
            if not seen or seen[-1] is not reason:
                seen.append(reason)
        return seen

    def decisions(self, kind: str | None = None, uid: str | None = None) -> list[Decision]:
        """Decisions of every step."""
        return [
            d
            for s in self.steps
            for d in s.result.decisions
            if (kind is None or d.kind == kind) and (uid is None or d.uid == uid)
        ]

    def rt(self, uid: str) -> Any:
        """Engine runtime of a device."""
        return self.engine.state.devices[uid]

    def on(self, uid: str) -> bool:
        """Plant on-state of a device."""
        return self.plant[uid].on

    def on_for(self, uid: str) -> float:
        """Seconds the plant device has been on (0 when off)."""
        plant = self.plant[uid]
        if not plant.on or plant.on_since is None:
            return 0.0
        return (self.now - plant.on_since).total_seconds()

    def runtime_min(self, uid: str) -> float:
        """Daily runtime of a device in minutes (engine state)."""
        return self.rt(uid).runtime_today.total_seconds() / 60

    def max_grid(self, start: str | None = None, end: str | None = None) -> float:
        """Highest reported grid power (W, + = import) in a time range."""
        lo = self._parse(start) if start else self._origin
        hi = self._parse(end) if end else self.now
        values = [v for t, v in self.grid_log if lo <= t <= hi]
        return max(values) if values else 0.0
