"""
The replay simulation (10.4): the real `Engine` driven by recorded inputs at simulated times.

Scheduling follows the hub: a cycle `min_interval_sec` of the main entry (or `--step-s`) after an input change
(debounce; changes while a cycle is pending merge into it) and every heartbeat; feeds of self-regulating devices at
their feed interval. A diagnostics capture without history replays its recorded step times instead.

History has no `last_reported`: an unchanged numeric value of a re-reporting input (main inputs and device power
sensors) is re-reported every `--report-interval-s`; inputs marked `on_change_only` in the setup are not, and
recorded `unavailable` states are real dropouts.

Modes:
- `observe` (open loop): recorded device states and powers are the observations; commands are recorded, not applied,
  and compared with the recorded Active switch. Recorded switching counts as the integration's own (it was the
  controller at the time), so it creates no override locks.
- `counterfactual` (rough): commands are applied to simulated devices. A simulated "on" draws the recorded power when
  the device really ran, else its nominal power (variable: its setpoint); the grid becomes
  `grid_rec - sum P_rec + sum P_sim`. The battery is not re-simulated and self-regulating devices keep their recorded
  draw.
"""

import asyncio
import heapq
import itertools
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import State

from custom_components.pv_excess_manager import const as c
from custom_components.pv_excess_manager.core import (
    DRAWING_THRESHOLD_W,
    Command,
    CommandKind,
    CycleResult,
    DataStatus,
    Decision,
    DeviceRuntime,
    DeviceSpec,
    Engine,
    Frame,
    GoalPhase,
    Kind,
    Observed,
    PolicyValues,
    Quality,
    Reading,
)
from custom_components.pv_excess_manager.core.timers import goal_day
from custom_components.pv_excess_manager.inputs import on_state, parse_power, parse_soc
from custom_components.pv_excess_manager.specs import device_spec, main_spec

from .history import Capture, Recording

MODES = ("observe", "counterfactual")
MATCH_WINDOW = timedelta(minutes=5)  # observe: a command matches the recorded Active switch within this window
ROLE_NAMES = ("grid", "battery", "soc", "pv")
ACTION_KEYS = (c.CONF_ACTIVATE_ACTIONS, c.CONF_DEACTIVATE_ACTIONS, c.CONF_FEED_ACTIONS)
# stands in for actions redacted in a diagnostics download: the replay never runs actions, it only needs to know
# whether a device has them
REDACTED_ACTIONS: list[dict[str, Any]] = [{"action": "replay.redacted_action"}]
SWITCHING = (CommandKind.TURN_ON.value, CommandKind.TURN_OFF.value)

# event order at equal times: inputs first, then feeds, then the cycle
INPUT, FEED, CYCLE, HEARTBEAT = 0, 1, 2, 3


class SetupError(ValueError):
    """The setup file is invalid."""


@dataclass(slots=True)
class Options:
    """Command-line options of a replay."""

    start: datetime | None = None
    end: datetime | None = None
    step_s: float | None = None  # cycle delay after an input change; None = the main entry's min_interval_sec
    report_interval_s: float = 33.0
    mode: str = "observe"
    templates: bool = True


@dataclass(slots=True)
class Setup:
    """The local setup file (never committed): entry data, role overrides, assumptions, policies."""

    main: dict[str, Any]
    devices: list[dict[str, Any]]
    tz: tzinfo
    roles: dict[str, dict[str, Any]] = field(default_factory=dict)
    assume: dict[str, float] = field(default_factory=dict)
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    tariff_per_kwh: float | None = None
    notes: list[str] = field(default_factory=list)


def load_setup(path: str | Path) -> Setup:
    """Read the setup YAML (`main:`, `devices:`, `roles:`, `assume:`, `tz`, `policies:`, `tariff_per_kwh`)."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as err:
        msg = f"{path}: {err}"
        raise SetupError(msg) from err
    if not isinstance(data, Mapping) or not isinstance(data.get("main"), Mapping):
        msg = f"{path}: needs a `main:` mapping with the main entry data"
        raise SetupError(msg)
    devices = data.get("devices") or []
    if not isinstance(devices, list) or not all(isinstance(d, Mapping) for d in devices):
        msg = f"{path}: `devices:` must be a list of device entry data"
        raise SetupError(msg)
    main = {c.CONF_DEVICE_TYPE: c.DEVICE_MAIN, **data["main"]}
    prepared = []
    notes = []
    for device in devices:
        item = dict(device)
        item.setdefault(c.CONF_SLUG, c.slugify_name(str(item.get(c.CONF_NAME, ""))))
        item.setdefault(c.CONF_UNIQUE_ID, item[c.CONF_SLUG])
        redacted = [key for key in ACTION_KEYS if item.get(key) == REDACTED]
        for key in redacted:
            item[key] = REDACTED_ACTIONS
        if redacted:
            name = item.get(c.CONF_NAME) or item[c.CONF_SLUG]
            notes.append(f"{name}: redacted {', '.join(redacted)} taken as configured (actions never run here).")
        prepared.append(item)
    tariff = data.get("tariff_per_kwh")
    return Setup(
        main=main,
        devices=prepared,
        tz=ZoneInfo(str(data.get("tz") or "UTC")),
        roles={str(k): dict(v or {}) for k, v in (data.get("roles") or {}).items()},
        assume={str(k): float(v) for k, v in (data.get("assume") or {}).items()},
        policies={str(k): dict(v or {}) for k, v in (data.get("policies") or {}).items()},
        tariff_per_kwh=float(tariff) if tariff is not None else None,
        notes=notes,
    )


# --- results ------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class DeviceDay:
    """Per device and goal day."""

    switches: int = 0  # distinct on/off commands
    repeats: int = 0  # the same command again before the device reached its state (observe: open-loop retries)
    on_s: float = 0.0
    forced_s: float = 0.0
    forced_grid_kwh: float = 0.0
    displacements: int = 0
    feeds: int = 0
    goal_needed: bool = False
    goal_met_at: datetime | None = None  # the latest change to done
    goal_phase: GoalPhase | None = None  # the phase at the end of the day (or of the replay)
    commands_compared: int = 0
    commands_matching: int = 0


@dataclass(slots=True)
class Day:
    """Per goal day."""

    status_s: dict[str, float] = field(default_factory=lambda: {s.value: 0.0 for s in DataStatus})
    hold_episodes: int = 0
    accepted_frames: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    devices: dict[str, DeviceDay] = field(default_factory=dict)


@dataclass(slots=True)
class ReplayResult:
    """Everything the report needs."""

    setup: Setup
    options: Options
    start: datetime
    end: datetime
    devices: list[DeviceSpec]
    notes: list[str]
    timeline: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    days: dict[date, Day]
    debounce_s: float
    recorded_steps: bool  # a capture replayed at its recorded cycle times


@dataclass(slots=True)
class SimDevice:
    """A simulated device (counterfactual mode)."""

    on: bool = False
    changed_at: datetime | None = None
    setpoint: float = 0.0


@dataclass(slots=True)
class _Interval:
    """State after a cycle, accounted until the next cycle."""

    at: datetime
    status: DataStatus
    import_w: float
    devices: dict[str, tuple[bool, bool, float]]  # uid -> (on, forced, draw)


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


class Replay:
    """One replay run over a recording."""

    def __init__(self, setup: Setup, recording: Recording, options: Options) -> None:
        if options.mode not in MODES:
            msg = f"unknown mode {options.mode!r}"
            raise SetupError(msg)
        self.setup, self.recording, self.options = setup, recording, options
        self.cf = options.mode == "counterfactual"
        self.notes: list[str] = list(setup.notes)
        self._roles(setup)
        try:
            main = main_spec(self.main_data, on_change_only=frozenset(self.on_change_only))
            self.specs = [device_spec(d) for d in setup.devices]
        except Exception as err:
            msg = f"invalid entry data in the setup: {err}"
            raise SetupError(msg) from err
        self.main = replace(main, tz=setup.tz)
        self.data = {d[c.CONF_UNIQUE_ID]: d for d in setup.devices}
        self.engine = Engine(self.main, self.specs)
        self.ingested = self._ingested_entities()
        self.controlled: dict[str, str] = {s.entity_id: s.uid for s in self.specs if s.entity_id}
        self.sensor_members: dict[str, list[DeviceSpec]] = {}
        for spec in self.specs:
            if spec.power_sensor:
                self.sensor_members.setdefault(spec.power_sensor, []).append(spec)
        span = recording.span()
        if span is None:
            msg = "the history contains no states"
            raise SetupError(msg)
        self.span_start = span[0]
        self.start = options.start or span[0]
        self.end = options.end or span[1]
        if self.end <= self.start:
            msg = "the replay window is empty (check --from/--to)"
            raise SetupError(msg)
        step = options.step_s if options.step_s is not None else self.main.min_interval.total_seconds()
        self.debounce = timedelta(seconds=max(step, 0.1))
        self.report_interval = timedelta(seconds=max(options.report_interval_s, 1.0))
        self.use_steps = recording.capture is not None and bool(recording.capture.steps) and not recording.records
        self._init_runtime()

    def _init_runtime(self) -> None:
        self._queue: list[tuple[datetime, int, int, str, Any]] = []
        self._seq = itertools.count()
        self._pending: datetime | None = None
        self.current: dict[str, Any] = {}  # entity -> latest record
        self.latest: dict[str, Reading] = {}  # entity -> latest reading as given to the engine
        self.recorded: dict[str, Reading] = {}  # entity -> latest recorded reading (before counterfactual changes)
        self.rec_on: dict[str, tuple[bool | None, datetime]] = {}  # controlled entity -> recorded on-state
        self.sim: dict[str, SimDevice] = {}
        self.policies: dict[str, PolicyValues] = {}
        self.result: CycleResult | None = None
        self.renderers: dict[str, Any] = {}
        self.hass: Any = None
        self.frozen: Any = None
        self.timeline: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.days: dict[date, Day] = {}
        self._interval: _Interval | None = None
        self._last_rejected: Frame | None = None
        self._commands: dict[str, str] = {}  # uid -> command kind issued in the current cycle
        self._switch: dict[str, tuple[str, bool]] = {}  # uid -> (last on/off command, device reached its state)
        self._started = False

    # --- setup ---------------------------------------------------------------------------------------------------

    def _role_entities(self, key: str) -> list[str]:
        main = self.setup.main
        named = {
            "grid": [main.get(c.CONF_GRID_CONSUMPTION_ENTITY_ID)],
            "battery": [main.get(c.CONF_BATTERY_CONSUMPTION_ENTITY_ID)],
            "soc": [main.get(c.CONF_BATTERY_SOC_ENTITY_ID)],
            "pv": list(main.get(c.CONF_POWER_PRODUCTION_ENTITY_IDS) or []),
        }
        return [e for e in named.get(key, [key]) if e]

    def _roles(self, setup: Setup) -> None:
        """Apply `roles:` overrides (invert, unit, on_change_only) by role name or entity id."""
        self.main_data = dict(setup.main)
        self.invert: dict[str, bool] = {}
        self.units: dict[str, str] = {}
        self.on_change_only: set[str] = set()
        for key, override in setup.roles.items():
            for entity_id in self._role_entities(key):
                if "invert" in override:
                    self.invert[entity_id] = bool(override["invert"])
                if override.get("unit") is not None:
                    self.units[entity_id] = str(override["unit"])
                if override.get("on_change_only"):
                    self.on_change_only.add(entity_id)
        grid = self.main_data.get(c.CONF_GRID_CONSUMPTION_ENTITY_ID)
        battery = self.main_data.get(c.CONF_BATTERY_CONSUMPTION_ENTITY_ID)
        if grid in self.invert:
            self.main_data[c.CONF_GRID_INVERT] = self.invert[grid]
        if battery in self.invert:
            self.main_data[c.CONF_BATTERY_INVERT] = self.invert[battery]
        self.invert.setdefault(grid, bool(self.main_data.get(c.CONF_GRID_INVERT)))
        if battery:
            self.invert.setdefault(battery, bool(self.main_data.get(c.CONF_BATTERY_INVERT)))

    def _ingested_entities(self) -> set[str]:
        main = self.main
        entities = {main.grid_entity, *main.production_entities}
        entities.update(e for e in (main.battery_entity, main.soc_entity) if e)
        entities.update(s.power_sensor for s in self.specs if s.power_sensor)
        return entities

    # --- event queue ---------------------------------------------------------------------------------------------

    def _push(self, at: datetime, order: int, kind: str, payload: Any = None) -> None:
        heapq.heappush(self._queue, (at, order, next(self._seq), kind, payload))

    def _seed(self) -> None:
        for records in self.recording.records.values():
            for record in records:
                self._push(record.at, INPUT, "record", record)
        self._seed_capture()
        self._seed_assumed()
        if not self.use_steps:
            self._push(self.start, CYCLE, "cycle")
            self._pending = self.start
            self._push(self.start + self.main.heartbeat, HEARTBEAT, "heartbeat")
        for spec in self.specs:
            if spec.selfreg is not None and spec.selfreg.has_feed:
                self._push(self.start + spec.selfreg.feed_interval, FEED, "feed", spec.uid)

    def _seed_capture(self) -> None:
        capture = self.recording.capture
        if capture is not None:
            # the state at the window start of what did not change in it, before every other item
            origin = min(self.start, self.span_start)
            for reading in capture.initial_readings.values():
                self._push(origin, INPUT, "reading", reading)
            for entity_id, (is_on, at) in capture.initial_on_states.items():
                self._push(origin, INPUT, "initial_on_state", (entity_id, is_on, at))
            self._note_unknown_at_start(capture)
            last = self.start
            for reading in capture.readings:
                last = reading.reported or last
                self._push(last, INPUT, "reading", reading)
            for entity_id, is_on, at in capture.on_states:
                self._push(at, INPUT, "on_state", (entity_id, is_on))
            if self.use_steps:
                for at in capture.steps:
                    if self.start <= at <= self.end:
                        self._push(at, CYCLE, "cycle")

    def _note_unknown_at_start(self, capture: Capture) -> None:
        """Name the inputs and devices of a capture replay whose state at the start is not in the capture."""
        if self.recording.records:
            return
        known_by = self.span_start + self.report_interval
        first: dict[str, datetime] = {}
        for reading in capture.readings:
            if reading.reported is not None:
                first.setdefault(reading.entity_id, reading.reported)
        for entity_id, _, at in capture.on_states:
            first.setdefault(entity_id, at)
        known = set(capture.initial_readings) | set(capture.initial_on_states)
        for entity_id in sorted(self.ingested | set(self.controlled)):
            if entity_id in known or any(entity_id in self._role_entities(k) for k in self.setup.assume):
                continue
            at = first.get(entity_id)
            if at is None or at > known_by:
                since = f"before {at.astimezone(self.setup.tz):%H:%M:%S}" if at is not None else "at all"
                self.notes.append(f"The capture has no state of {entity_id} {since} (unknown until then).")

    def _seed_assumed(self) -> None:
        capture = self.recording.capture
        captured = {r.entity_id for r in capture.readings} if capture is not None else set()
        if capture is not None:
            captured |= set(capture.initial_readings)
        for key, value in self.setup.assume.items():
            for entity_id in self._role_entities(key):
                if entity_id not in self.recording.records and entity_id not in captured:
                    self.notes.append(f"Assumed {key} ({entity_id}) = {value:g} (not in the recording).")
                    self._push(self.start, INPUT, "assume", (entity_id, value))

    def _schedule(self, at: datetime) -> None:
        """Ask for a cycle (debounced like the hub)."""
        if self.use_steps or self._pending is not None or at < self.start:
            return
        self._pending = at + self.debounce
        self._push(self._pending, CYCLE, "cycle")

    def run(self) -> ReplayResult:
        """Run the replay (templates on an in-process Home Assistant unless `--no-templates`)."""
        if self.options.templates:
            asyncio.run(self._run_with_templates())
        else:
            self._loop()
        return ReplayResult(
            setup=self.setup,
            options=self.options,
            start=self.start,
            end=self.end,
            devices=self.specs,
            notes=self.notes,
            timeline=self.timeline,
            decisions=self.decisions,
            days=self.days,
            debounce_s=self.debounce.total_seconds(),
            recorded_steps=self.use_steps,
        )

    async def _run_with_templates(self) -> None:
        # imported here: the Home Assistant test helpers are only needed with templates
        import pytest_homeassistant.patch_time  # noqa: F401, PLC0415 - makes dt_util.utcnow freezable
        from freezegun import freeze_time  # noqa: PLC0415
        from pytest_homeassistant.common import async_test_home_assistant  # noqa: PLC0415

        from custom_components.pv_excess_manager.policy import PolicyRenderer  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as config_dir:
            async with async_test_home_assistant(config_dir=config_dir) as hass:
                await hass.config.async_set_time_zone(str(self.setup.tz))
                self.hass = hass
                self.renderers = {s.uid: PolicyRenderer(hass, s.name, self.data[s.uid]) for s in self.specs}
                with freeze_time(self.start) as frozen:  # the loop below never awaits, so frozen loop time is fine
                    self.frozen = frozen
                    self._loop()
                self.frozen = None
                await hass.async_stop(force=True)

    def _loop(self) -> None:
        self._seed()
        handlers: dict[str, Callable[[datetime, Any], None]] = {
            "record": self._on_record,
            "rereport": self._on_rereport,
            "reading": lambda at, reading: self._arrive(reading, at),
            "on_state": self._on_capture_state,
            "initial_on_state": self._on_initial_state,
            "assume": self._on_assume,
            "heartbeat": self._on_heartbeat,
            "feed": self._on_feed,
            "cycle": self._on_cycle,
        }
        while self._queue:
            at, _, _, kind, payload = heapq.heappop(self._queue)
            if at > self.end:
                break
            handlers[kind](at, payload)
        self._account(self.end)

    # --- inputs --------------------------------------------------------------------------------------------------

    def _state(self, record: Any, reported: datetime) -> State:
        attributes = dict(record.attributes)
        if record.entity_id in self.units:
            attributes["unit_of_measurement"] = self.units[record.entity_id]
        return State(
            record.entity_id,
            record.state,
            attributes,
            last_changed=record.at,
            last_reported=reported,
            last_updated=record.at,
            validate_entity_id=False,
        )

    def _parse(self, record: Any, reported: datetime) -> Reading:
        state = self._state(record, reported)
        if record.entity_id == self.main.soc_entity:
            return parse_soc(state, record.entity_id)
        return parse_power(state, record.entity_id, invert=self.invert.get(record.entity_id, False))

    def _on_record(self, at: datetime, record: Any) -> None:
        entity_id = record.entity_id
        self.current[entity_id] = record
        if entity_id in self.ingested:
            reading = self._parse(record, at)
            self._arrive(reading, at)
            if reading.quality is Quality.OK and entity_id not in self.on_change_only:
                self._push(at + self.report_interval, INPUT, "rereport", record)
        if entity_id in self.controlled:
            self._recorded_on(entity_id, on_state(self._state(record, at)), at)
        elif self.hass is not None:
            self.hass.states.async_set(entity_id, record.state, dict(record.attributes))
        if not self.cf and self._is_power_entity(entity_id):
            self._schedule(at)

    def _is_power_entity(self, entity_id: str) -> bool:
        return any(self.data[s.uid].get(c.CONF_POWER_ENTITY_ID) == entity_id for s in self.specs if s.variable)

    def _on_rereport(self, at: datetime, record: Any) -> None:
        if self.current.get(record.entity_id) is not record:
            return  # the value changed since
        self._arrive(self._parse(record, at), at)
        self._push(at + self.report_interval, INPUT, "rereport", record)

    def _on_assume(self, at: datetime, payload: tuple[str, float]) -> None:
        entity_id, value = payload
        self._arrive(Reading(entity_id, value, at, Quality.OK, f"{value:g}"), at)
        self._push(at + self.report_interval, INPUT, "assume", payload)

    def _on_capture_state(self, at: datetime, payload: tuple[str, bool | None]) -> None:
        entity_id, is_on = payload
        if entity_id in self.controlled:
            self._recorded_on(entity_id, is_on, at)

    def _on_initial_state(self, _at: datetime, payload: tuple[str, bool | None, datetime]) -> None:
        """Take a capture's on-state at the window start, with the time of the entity's last change."""
        entity_id, is_on, changed = payload
        if entity_id in self.controlled:
            self._recorded_on(entity_id, is_on, changed)

    def _recorded_on(self, entity_id: str, is_on: bool | None, at: datetime) -> None:
        previous = self.rec_on.get(entity_id)
        if previous is not None and previous[0] == is_on:
            return
        self.rec_on[entity_id] = (is_on, at)
        if not self.cf:
            self._reach(self.controlled[entity_id], is_on)
        if self.hass is not None and not self.cf:
            self._set_hass_on(entity_id, is_on)
        if not self.cf:
            self.engine.ingest_on_state(entity_id, is_on, at)
            self._schedule(at)

    def _set_hass_on(self, entity_id: str, is_on: bool | None) -> None:
        record = self.current.get(entity_id)
        attributes = dict(record.attributes) if record is not None else {}
        state = "unavailable" if is_on is None else ("on" if is_on else "off")
        self.hass.states.async_set(entity_id, state, attributes)

    def _arrive(self, reading: Reading, at: datetime) -> None:
        """Hand a reading to the engine (an ingested state change or re-report), as the hub does."""
        entity_id = reading.entity_id
        self.recorded[entity_id] = reading
        if self.cf:
            reading = self._counterfactual(reading)
        self.latest[entity_id] = reading
        self.engine.ingest(reading)
        self._schedule(at)

    # --- counterfactual plant ------------------------------------------------------------------------------------

    def _recorded_w(self, entity_id: str) -> float:
        reading = self.recorded.get(entity_id)
        return reading.value if reading is not None and reading.value is not None else 0.0

    def _sim_sensor_w(self, sensor: str) -> float:
        """Return the simulated value of a device power sensor: recorded power if it really ran, else nominal."""
        members = self.sensor_members.get(sensor, [])
        if any(m.kind is Kind.SELF_REGULATING for m in members):
            return self._recorded_w(sensor)
        running = [m for m in members if self._sim(m).on]
        if not running:
            return 0.0
        recorded = self._recorded_w(sensor)
        if recorded >= DRAWING_THRESHOLD_W:
            return recorded
        return sum(self._sim_level(m) for m in running)

    def _sim_level(self, spec: DeviceSpec) -> float:
        sim = self._sim(spec)
        if spec.variable is not None and sim.setpoint > 0:
            return sim.setpoint
        return spec.nominal_w

    def _delta_w(self) -> float:
        """Sum of simulated minus recorded device draws."""
        delta = 0.0
        for sensor in self.sensor_members:
            delta += self._sim_sensor_w(sensor) - self._recorded_w(sensor)
        for spec in self.specs:
            if spec.power_sensor or spec.entity_id is None:
                continue
            recorded_on = bool(self.rec_on.get(spec.entity_id, (False, None))[0])
            delta += (self._sim_level(spec) if self._sim(spec).on else 0.0) - (spec.nominal_w if recorded_on else 0.0)
        return delta

    def _counterfactual(self, reading: Reading) -> Reading:
        if reading.quality is not Quality.OK or reading.value is None:
            return reading
        entity_id = reading.entity_id
        if entity_id == self.main.grid_entity:
            return replace(reading, value=reading.value + self._delta_w())
        if entity_id in self.sensor_members:
            return replace(reading, value=self._sim_sensor_w(entity_id))
        return reading

    def _sim(self, spec: DeviceSpec) -> SimDevice:
        return self.sim.setdefault(spec.uid, SimDevice())

    def _start_sim(self, at: datetime) -> None:
        """Counterfactual: simulated devices start as recorded; the engine sees their states."""
        for spec in self.specs:
            if spec.entity_id is None:
                continue
            is_on, changed = self.rec_on.get(spec.entity_id, (False, at))
            sim = self._sim(spec)
            sim.on, sim.changed_at = bool(is_on), changed
            sim.setpoint = self._recorded_setpoint(spec) or (spec.nominal_w if sim.on else 0.0)
            self.engine.ingest_on_state(spec.entity_id, sim.on, changed)
            if self.hass is not None:
                self._set_hass_on(spec.entity_id, sim.on)

    def _follow_unmanaged(self, at: datetime) -> None:
        """Unmanaged devices are not controlled: they keep their recorded state."""
        for spec in self.specs:
            if spec.entity_id is None or self._managed(spec):
                continue
            is_on, changed = self.rec_on.get(spec.entity_id, (False, at))
            sim = self._sim(spec)
            if bool(is_on) != sim.on:
                sim.on, sim.changed_at = bool(is_on), changed
                self.engine.ingest_on_state(spec.entity_id, sim.on, changed)

    def _apply(self, command: Command, at: datetime) -> None:
        spec = next(s for s in self.specs if s.uid == command.uid)
        if spec.entity_id is None or command.kind in (CommandKind.HOOK_START, CommandKind.HOOK_STOP):
            return
        sim = self._sim(spec)
        if command.kind is CommandKind.TURN_ON:
            sim.on, sim.changed_at = True, at
            sim.setpoint = command.power_w or spec.nominal_w
        elif command.kind is CommandKind.TURN_OFF:
            sim.on, sim.changed_at, sim.setpoint = False, at, 0.0
        elif command.kind is CommandKind.SET_POWER and command.power_w is not None:
            sim.setpoint = command.power_w
        if command.kind is not CommandKind.SET_POWER:
            self._reach(spec.uid, sim.on)
            self.engine.ingest_on_state(spec.entity_id, sim.on, at)
            if self.hass is not None:
                self._set_hass_on(spec.entity_id, sim.on)
        if spec.power_sensor:  # the device's power sensor reports the new draw
            value = self._sim_sensor_w(spec.power_sensor)
            reading = Reading(spec.power_sensor, value, at, Quality.OK, f"{value:g}")
            self.latest[spec.power_sensor] = reading
            self.engine.ingest(reading)

    # --- observations and policies -------------------------------------------------------------------------------

    def _number(self, entity_id: str) -> float | None:
        record = self.current.get(entity_id)
        try:
            return float(record.state) if record is not None else None
        except ValueError:
            return None

    def _managed(self, spec: DeviceSpec) -> bool:
        record = self.current.get(f"switch.{c.DOMAIN}_{spec.slug}_managed")
        if record is not None and record.state in ("on", "off"):
            return record.state == "on"
        return bool(self.data[spec.uid].get("managed", True))

    def _recorded_setpoint(self, spec: DeviceSpec) -> float | None:
        entity_id = self.data[spec.uid].get(c.CONF_POWER_ENTITY_ID)
        if spec.variable is None or not entity_id:
            return None
        value = self._number(entity_id)
        return value * spec.variable.divide if value is not None else None

    def _observe(self, spec: DeviceSpec, at: datetime) -> Observed:
        managed = self._managed(spec)
        power = self.latest.get(spec.power_sensor) if spec.power_sensor else None
        if spec.kind is Kind.SELF_REGULATING or spec.entity_id is None:
            return Observed(managed, None, None, False, power, None)  # noqa: FBT003
        if self.cf:
            sim = self._sim(spec)
            setpoint = sim.setpoint if spec.variable is not None and sim.on else None
            return Observed(managed, sim.on, sim.changed_at, True, power, setpoint)  # noqa: FBT003
        is_on, changed = self.rec_on.get(spec.entity_id, (None, at))
        return Observed(managed, is_on, changed, True, power, self._recorded_setpoint(spec))  # noqa: FBT003

    def _constants(self, spec: DeviceSpec) -> dict[str, Any]:
        policies = self.setup.policies
        for key in (spec.uid, spec.slug, spec.name):
            if key in policies:
                return policies[key]
        return {}

    def _numbers(self, spec: DeviceSpec) -> tuple[int, float]:
        data = self.data[spec.uid]
        priority = self._number(f"number.{c.DOMAIN}_{spec.slug}_priority")
        min_soc = self._number(f"number.{c.DOMAIN}_{spec.slug}_battery_min_soc")
        if priority is None:
            priority = float(data.get(c.CONF_PRIORITY, c.DEFAULT_PRIORITY))
        if min_soc is None:
            min_soc = float(data.get(c.CONF_BATTERY_MIN_SOC, c.DEFAULT_BATTERY_MIN_SOC))
        return round(priority), min_soc

    def _policy(self, spec: DeviceSpec, at: datetime) -> PolicyValues:
        priority, min_soc = self._numbers(spec)
        renderer = self.renderers.get(spec.uid)
        if renderer is not None:
            values = renderer.render(self._variables(spec, at), priority=priority, min_soc=min_soc, now=at)
        else:
            const = self._constants(spec)
            goal = spec.goal is not None
            values = PolicyValues(
                priority=int(const.get("priority", priority)),
                priority_from_template=False,
                min_soc=float(const.get("min_soc", min_soc)),
                min_soc_from_template=False,
                usable=bool(const.get("usable", True)),
                needed=bool(const.get("needed", False)) if goal else None,
                done=bool(const.get("done", False)) if goal else None,
                force_allowed=bool(const.get("force_allowed", True)),
                errors=(),
            )
        self.policies[spec.uid] = values
        return values

    def _variables(self, spec: DeviceSpec, at: datetime) -> dict[str, Any]:
        """Template variables from the previous cycle (5.5), as the hub builds them."""
        rt = self.engine.state.devices.get(spec.uid) or DeviceRuntime()
        snapshot = self.result.snapshot if self.result else None
        frame = snapshot.frame if snapshot else None
        if spec.kind is Kind.SELF_REGULATING:
            is_on, on_for = rt.feed.charging, 0.0
        else:
            is_on = bool(rt.last_seen_on)
            on_for = (at - rt.on_since).total_seconds() if is_on and rt.on_since else 0.0
        return {
            "is_on": is_on,
            "on_for_s": max(on_for, 0.0),
            "measured_w": rt.last_power_w if rt.last_power_w is not None else 0.0,
            "daily_runtime_min": rt.runtime_today.total_seconds() / 60,
            "goal_phase": rt.goal.phase.value,
            "soc": snapshot.soc if snapshot else None,
            "surplus_w": frame.surplus_w if frame else None,
            "grid_w": frame.grid_w if frame else None,
            "pv_w": frame.production_w if frame else None,
            "battery_w": frame.battery_w if frame else None,
            "data_status": (snapshot.status if snapshot else self.engine.state.data_status).value,
        }

    # --- cycles and feeds ----------------------------------------------------------------------------------------

    def _on_heartbeat(self, at: datetime, _payload: Any) -> None:
        self._schedule(at)
        self._push(at + self.main.heartbeat, HEARTBEAT, "heartbeat")

    def _on_feed(self, at: datetime, uid: str) -> None:
        spec = next(s for s in self.specs if s.uid == uid)
        if spec.selfreg is None or spec.power_sensor is None:
            return
        policy = self.policies.get(uid)
        draw = self.latest.get(spec.power_sensor)
        feed = self.engine.feed(at, uid, draw, self._managed(spec), policy.usable if policy else False)
        if feed is not None:
            self._device_day(at, uid).feeds += 1
        self._push(at + spec.selfreg.feed_interval, FEED, "feed", uid)

    def _on_cycle(self, at: datetime, _payload: Any) -> None:
        if not self.use_steps:
            self._pending = None
        if self.frozen is not None:
            self.frozen.move_to(at)
        if self.cf:
            if not self._started:
                self._start_sim(at)
            self._follow_unmanaged(at)
        self._started = True
        observed = {s.uid: self._observe(s, at) for s in self.specs}
        policies = {s.uid: self._policy(s, at) for s in self.specs}
        result = self.engine.step(at, observed, policies)
        self._account(at)
        if self.cf:
            for command in result.commands:
                self._apply(command, at)
        self.result = result
        self._commands = {command.uid: command.kind.value for command in result.commands}
        self._record(at, result)

    # --- accounting and rows -------------------------------------------------------------------------------------

    def _day(self, at: datetime) -> Day:
        return self.days.setdefault(goal_day(at, self.main.tz, self.main.reset_time), Day())

    def _device_day(self, at: datetime, uid: str) -> DeviceDay:
        return self._day(at).devices.setdefault(uid, DeviceDay())

    def _account(self, until: datetime) -> None:
        """Count the time since the previous cycle with the state that cycle left behind."""
        interval = self._interval
        if interval is None or until <= interval.at:
            return
        seconds = (until - interval.at).total_seconds()
        day = self._day(interval.at)
        day.status_s[interval.status.value] += seconds
        for uid, (on, forced, draw) in interval.devices.items():
            stats = self._device_day(interval.at, uid)
            if on:
                stats.on_s += seconds
            if forced and on:
                stats.forced_s += seconds
                stats.forced_grid_kwh += min(draw, interval.import_w) * seconds / 3_600_000

    def _device_state(self, spec: DeviceSpec, result: CycleResult) -> tuple[bool, bool, float]:
        rt = self.engine.state.devices.get(spec.uid) or DeviceRuntime()
        if spec.kind is Kind.SELF_REGULATING:
            on = rt.feed.charging
        elif self.cf:
            on = self._sim(spec).on
        else:
            on = bool(self.rec_on.get(spec.entity_id or "", (False, None))[0])
        if spec.power_sensor:
            reading = self.latest.get(spec.power_sensor)
            draw = reading.value if reading is not None and reading.value is not None else 0.0
        else:
            draw = self._sim_level(spec) if on else 0.0
        goal = result.goals.get(spec.uid)
        return on, goal is not None and goal.phase is GoalPhase.FORCED, draw

    def _record(self, at: datetime, result: CycleResult) -> None:
        snapshot = result.snapshot
        day = self._day(at)
        previous = self._interval.status if self._interval else None
        if snapshot.status is DataStatus.HOLD and previous is not DataStatus.HOLD:
            day.hold_episodes += 1
        if snapshot.frame_new:
            day.accepted_frames += 1
        rejected = self.engine.builder.last_rejected_frame
        if rejected is not None and rejected is not self._last_rejected:
            self._last_rejected = rejected
            self._day(rejected.closed_at).rejected.update(rejected.problems or ("unknown",))
        grid = snapshot.inputs.get("grid")
        grid_w = grid.value if grid is not None and grid.value is not None else None
        self._interval = _Interval(
            at=at,
            status=snapshot.status,
            import_w=max(grid_w or 0.0, 0.0),
            devices={s.uid: self._device_state(s, result) for s in self.specs},
        )
        self._goals(at, result)
        for decision in result.decisions:
            self._decision(decision)
        self.timeline.append(self._row(at, result))

    def _goals(self, at: datetime, result: CycleResult) -> None:
        for uid, goal in result.goals.items():
            stats = self._device_day(at, uid)
            if goal.phase in (GoalPhase.PENDING, GoalPhase.FORCED):
                stats.goal_needed = True
            if goal.phase is GoalPhase.DONE and stats.goal_phase is not GoalPhase.DONE:
                stats.goal_met_at = at
            stats.goal_phase = goal.phase

    def _active_matches(self, decision: Decision, spec: DeviceSpec, kind: str) -> bool | None:
        """
        Tell whether the recorded Active switch agrees with a command (observe).

        It agrees when it is in the commanded state at the command's time or changes to it within the match window
        before or after. A switch that left the commanded state shortly before the command does not agree.
        """
        records = self.recording.records.get(f"switch.{c.DOMAIN}_{c.DOMAIN}_{spec.slug}_active")
        if not records or kind not in SWITCHING:
            return None
        target = "on" if kind == CommandKind.TURN_ON.value else "off"
        at = decision.at
        in_effect = [r for r in records if r.at <= at]
        if in_effect and in_effect[-1].state == target:
            return True
        return any(r.state == target and at - MATCH_WINDOW <= r.at <= at + MATCH_WINDOW for r in records)

    def _reach(self, uid: str, is_on: bool | None) -> None:
        """Note that a device reached the state of its last on/off command."""
        last = self._switch.get(uid)
        if last is not None and not last[1] and is_on == (last[0] == CommandKind.TURN_ON.value):
            self._switch[uid] = (last[0], True)

    def _is_on_now(self, spec: DeviceSpec) -> bool | None:
        if self.cf:
            return self._sim(spec).on
        return self.rec_on.get(spec.entity_id or "", (None, None))[0]

    def _repeat(self, spec: DeviceSpec, command: str) -> bool:
        """
        Tell whether an on/off command repeats the previous one before the device reached that state.

        In observe mode commands are not applied, so a command times out (command_failed) and is issued again about
        every minute. Such repeats are no new switching decision: they count separately and are not compared with
        the recorded Active switch.
        """
        last = self._switch.get(spec.uid)
        if last is not None and last[0] == command and not last[1]:
            return True
        reached = self._is_on_now(spec) == (command == CommandKind.TURN_ON.value)
        self._switch[spec.uid] = (command, reached)
        return False

    def _decision(self, decision: Decision) -> None:
        spec = next((s for s in self.specs if s.uid == decision.uid), None)
        command = ""
        matches = None
        repeat = False
        if decision.kind == "command" and spec is not None:
            command = self._commands.get(spec.uid, "")
            stats = self._device_day(decision.at, spec.uid)
            if command in SWITCHING:
                repeat = self._repeat(spec, command)
                stats.repeats += int(repeat)
                stats.switches += int(not repeat)
            if not self.cf and not repeat:
                matches = self._active_matches(decision, spec, command)
                if matches is not None:
                    stats.commands_compared += 1
                    stats.commands_matching += int(matches)
        if decision.kind == "displacement" and spec is not None:
            self._device_day(decision.at, spec.uid).displacements += 1
        self.decisions.append(
            {
                "time": decision.at.astimezone(self.main.tz).isoformat(),
                "device": decision.name,
                "kind": decision.kind,
                "command": command,
                "repeat": int(repeat) if command in SWITCHING else "",
                "reason": decision.reason.value,
                "message": decision.message,
                "recorded_active": "" if matches is None else ("matches" if matches else "differs"),
            }
        )

    def _row(self, at: datetime, result: CycleResult) -> dict[str, Any]:
        snapshot = result.snapshot
        frame = snapshot.frame

        def value(role: str) -> float | None:
            reading = snapshot.inputs.get(role)
            return _round(reading.value) if reading is not None else None

        row: dict[str, Any] = {
            "time": at.astimezone(self.main.tz).isoformat(),
            "status": snapshot.status.value,
            "frame_new": int(snapshot.frame_new),
            "grid_w": value("grid"),
            "battery_w": value("battery"),
            "soc": value("soc"),
            "production_w": _round(frame.production_w) if frame else None,
            "surplus_w": _round(frame.surplus_w) if frame else None,
            "pool_fast_w": _round(snapshot.pool_fast_w),
            "pool_w": _round(snapshot.pool_w),
            "unallocated_w": _round(result.unallocated_w),
            "problems": ";".join(snapshot.problems),
        }
        interval = self._interval
        for spec in self.specs:
            explanation = result.explanations.get(spec.uid)
            on, _, draw = interval.devices[spec.uid] if interval else (False, False, 0.0)
            row[f"{spec.slug}.phase"] = explanation.phase.value if explanation else ""
            row[f"{spec.slug}.reason"] = explanation.reason.value if explanation else ""
            row[f"{spec.slug}.on"] = int(on)
            row[f"{spec.slug}.draw_w"] = _round(draw)
            row[f"{spec.slug}.budget_w"] = _round(result.budgets.get(spec.uid))
        return row
