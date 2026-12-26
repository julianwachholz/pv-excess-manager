"""
Input validation, meter frames, data status and smoothing (3.3, 3.5, 3.6).

The `SnapshotBuilder` receives every reading the adapter ingests (main inputs and device power sensors) and the
on-states of controlled entities. At every engine step it validates the latest readings at `now`, closes a due
meter frame, evaluates the data status and computes the frame credits, pools and the smoothed pool.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from .credits import UNKNOWN, CreditDevice, CreditResult, PowerValue, SampleHistory, compute_credits
from .models import (
    DEVICE_POWER_MIN_W,
    FRAME_WAIT,
    METER_LAG,
    PRODUCTION_MIN_W,
    SUSPECT_ZERO_CONFIRM,
    SUSPECT_ZERO_PREV_W,
    DataStatus,
    DeviceSpec,
    EngineState,
    Frame,
    Kind,
    MainSpec,
    PowerSnapshot,
    Quality,
    Reading,
)

ROLE_GRID = "grid"
ROLE_BATTERY = "battery"
ROLE_SOC = "soc"
ROLE_PV = "pv"
ROLE_DEVICE = "device"

PROBLEM_BALANCE = "balance"
PROBLEM_ALL_ZERO = "all_zero"
PROBLEM_PRODUCTION_UNTRUSTED = "production_untrusted"

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def pv_role(entity_id: str) -> str:
    """Role key of a production entity in `PowerSnapshot.inputs`."""
    return f"{ROLE_PV}:{entity_id}"


def suspect_zero_confirm(main: MainSpec) -> timedelta:
    """How long a suspect zero must persist to be accepted: `min(SUSPECT_ZERO_CONFIRM, hold / 2)`."""
    return min(SUSPECT_ZERO_CONFIRM, main.hold / 2)


@dataclass(slots=True)
class _Track:
    """Per-entity sample history, last valid reading and suspect-zero bookkeeping."""

    history: SampleHistory[Reading] = field(default_factory=SampleHistory)
    last_valid: Reading | None = None  # `reported` is the sample time
    zero_since: datetime | None = None  # first report of a pending suspect zero


@dataclass(frozen=True, slots=True)
class _Step:
    """Arguments of one `build` call."""

    now: datetime
    state: EngineState
    devices: Mapping[str, CreditDevice]


@dataclass(slots=True)
class _FrameInputs:
    """Validated readings of one evaluation, by role."""

    grid: Reading
    battery: Reading | None
    soc: Reading | None  # SOC after the held rule
    production: dict[str, Reading]

    def required(self) -> list[tuple[str, Reading]]:
        roles = [(ROLE_GRID, self.grid)]
        if self.battery is not None:
            roles.append((ROLE_BATTERY, self.battery))
        return roles

    def required_ok(self) -> bool:
        return all(r.quality is Quality.OK for _, r in self.required())


class SnapshotBuilder:
    """Validates readings, groups them into meter frames and evaluates the data status."""

    def __init__(self, main: MainSpec, devices: Sequence[DeviceSpec]) -> None:
        self._tracks: dict[str, _Track] = {}
        self._on: dict[str, SampleHistory[bool]] = {}
        self._clock: datetime | None = None
        self._open_at: datetime | None = None
        self._frame_reports: dict[str, datetime] = {}
        self._smooth: list[Frame] = []  # accepted frames in the smoothing window, by `as_of`
        self._confirmed_now = False
        self.last_closed_frame: Frame | None = None
        self.last_rejected_frame: Frame | None = None
        self._main = main
        self._devices: tuple[DeviceSpec, ...] = ()
        self._roles: dict[str, str] = {}
        self.reconfigure(main, devices)

    # --- configuration ------------------------------------------------------------------------------------

    @property
    def main(self) -> MainSpec:
        """Current main spec."""
        return self._main

    def reconfigure(self, main: MainSpec, devices: Sequence[DeviceSpec]) -> None:
        """Apply new specs; histories, frames and smoothing are kept."""
        self._main = main
        self._devices = tuple(devices)
        roles: dict[str, str] = {}
        for spec in self._devices:
            if spec.power_sensor:
                roles[spec.power_sensor] = ROLE_DEVICE
        for entity_id in main.production_entities:
            roles[entity_id] = ROLE_PV
        if main.soc_entity:
            roles[main.soc_entity] = ROLE_SOC
        if main.battery_entity:
            roles[main.battery_entity] = ROLE_BATTERY
        roles[main.grid_entity] = ROLE_GRID
        self._roles = roles
        required = set(self._required_entities())
        self._frame_reports = {e: t for e, t in self._frame_reports.items() if e in required}
        if not self._frame_reports:
            self._open_at = None

    def _required_entities(self) -> list[str]:
        entities = [self._main.grid_entity]
        if self._main.battery_entity:
            entities.append(self._main.battery_entity)
        return entities

    # --- ingest -------------------------------------------------------------------------------------------

    def ingest(self, reading: Reading) -> None:
        """Record one reading of a main input or device power sensor (unknown entities are ignored)."""
        role = self._roles.get(reading.entity_id)
        if role is None:
            return
        if reading.reported is not None and (self._clock is None or reading.reported > self._clock):
            self._clock = reading.reported
        at = reading.reported or self._clock or EPOCH
        track = self._tracks.setdefault(reading.entity_id, _Track())
        checked = self._check(role, reading, at, track)
        track.history.add(at, checked)
        if checked.quality is Quality.OK:
            track.last_valid = replace(checked, reported=at)
        if role in (ROLE_GRID, ROLE_BATTERY):
            if self._open_at is None:
                self._open_at = at
            previous = self._frame_reports.get(reading.entity_id)
            self._frame_reports[reading.entity_id] = at if previous is None else max(previous, at)

    def ingest_on_state(self, entity_id: str, is_on: bool | None, at: datetime) -> None:
        """Record the on-state of a controlled entity (`None` = no observation, not recorded)."""
        if self._clock is None or at > self._clock:
            self._clock = at
        if is_on is None:
            return
        self._on.setdefault(entity_id, SampleHistory()).add(at, is_on)

    def _check(self, role: str, reading: Reading, at: datetime, track: _Track) -> Reading:
        """Per-reading checks at ingest time: range and suspect zero (3.3 steps 2 and 3)."""
        if role == ROLE_PV and reading.quality in (Quality.MISSING, Quality.UNAVAILABLE):
            return replace(reading, value=0.0, quality=Quality.OFFLINE_ZERO)
        if reading.quality is not Quality.OK or reading.value is None:
            return replace(reading, value=None)
        checked = self._range(role, reading, reading.value)
        if checked.quality is not Quality.OK or role not in (ROLE_GRID, ROLE_BATTERY, ROLE_PV):
            return checked
        return self._suspect_zero(checked, at, track)

    def _range(self, role: str, reading: Reading, value: float) -> Reading:
        limit = self._main.limits.max_power_w
        if role in (ROLE_GRID, ROLE_BATTERY):
            ok = abs(value) <= limit
        elif role == ROLE_PV:
            ok = PRODUCTION_MIN_W <= value <= limit
            value = max(value, 0.0)
        elif role == ROLE_SOC:
            ok = 0.0 <= value <= 100.0  # noqa: PLR2004
        else:
            ok = DEVICE_POWER_MIN_W <= value <= limit
            value = max(value, 0.0)
        if not ok:
            return replace(reading, value=None, quality=Quality.OUT_OF_RANGE)
        return replace(reading, value=value + 0.0)  # + 0.0 normalises -0.0

    @staticmethod
    def _suspect_zero(reading: Reading, at: datetime, track: _Track) -> Reading:
        if reading.value != 0.0:
            track.zero_since = None
            return reading
        if track.zero_since is not None:
            if at > track.zero_since:  # a second report of exactly 0: confirmed
                track.zero_since = None
                return reading
            return replace(reading, value=None, quality=Quality.SUSPECT_ZERO)
        prev = track.last_valid
        if prev is not None and prev.value is not None and abs(prev.value) >= SUSPECT_ZERO_PREV_W:
            track.zero_since = at
            return replace(reading, value=None, quality=Quality.SUSPECT_ZERO)
        return reading

    # --- evaluation ---------------------------------------------------------------------------------------

    def latest(self, entity_id: str) -> Reading | None:
        """Return the newest reading of an entity after the ingest checks (no age check)."""
        track = self._tracks.get(entity_id)
        sample = track.history.latest if track else None
        return sample.value if sample else None

    def last_valid(self, entity_id: str) -> Reading | None:
        """Return the newest valid reading of an entity."""
        track = self._tracks.get(entity_id)
        return track.last_valid if track else None

    def evaluate(self, entity_id: str, now: datetime) -> Reading:
        """Return the newest reading of a main input validated at `now` (suspect-zero persistence and age, 3.3)."""
        role = self._roles.get(entity_id)
        track = self._tracks.get(entity_id)
        sample = track.history.latest if track else None
        if track is None or sample is None or role is None:
            if role == ROLE_PV:
                return Reading(entity_id, 0.0, None, Quality.OFFLINE_ZERO)
            return Reading(entity_id, None, None, Quality.MISSING)
        reading = sample.value
        if (
            reading.quality is Quality.SUSPECT_ZERO
            and track.zero_since is not None
            and now - track.zero_since >= suspect_zero_confirm(self._main)
        ):
            track.zero_since = None
            reading = replace(reading, value=0.0, quality=Quality.OK)
            track.history.add(sample.at, reading)  # supersedes the suspect sample
            track.last_valid = replace(reading, reported=sample.at)
            self._confirmed_now = self._confirmed_now or role in (ROLE_GRID, ROLE_BATTERY)
        if reading.quality is Quality.OK and self._is_stale(entity_id, role, reading, now):
            return replace(reading, value=None, quality=Quality.STALE)
        return reading

    def _is_stale(self, entity_id: str, role: str, reading: Reading, now: datetime) -> bool:
        if entity_id in self._main.on_change_only or reading.reported is None:
            return False
        if role in (ROLE_GRID, ROLE_BATTERY):
            max_age = self._main.input_max_age
        elif role == ROLE_SOC:
            max_age = self._main.soc_max_age
        else:
            return False
        return max_age is not None and now - reading.reported > max_age

    def _soc(self, now: datetime) -> Reading | None:
        entity_id = self._main.soc_entity
        if not entity_id:
            return None
        reading = self.evaluate(entity_id, now)
        if reading.quality is Quality.OK:
            return reading
        valid = self.last_valid(entity_id)
        if valid is not None and valid.reported is not None and now - valid.reported < self._main.hold:
            return replace(valid, quality=Quality.HELD, raw=reading.raw)
        return reading

    def power_at(self, entity_id: str, at: datetime) -> PowerValue:
        """Device power as of `at` (3.6): the latest valid sample, or the last valid one younger than `hold`."""
        track = self._tracks.get(entity_id)
        if track is None:
            return UNKNOWN
        newest = track.history.at_or_before(at)
        if newest is None:
            # The history starts after `at`: the hub ingests every input once at start (with its last report), and
            # a sensor that reports more often than the meter is newer than the first frame's `as_of` (with an
            # on-change-only meter that `as_of` can be minutes old). Nothing older is known, so its first valid
            # value is the one to hold, not "unknown": otherwise every running device would count as house load in
            # the first frame after a restart.
            first = next(iter(track.history), None)
            if first is not None and first.value.quality is Quality.OK:
                return PowerValue(first.value.value, held=True)
            return UNKNOWN
        if newest.value.quality is Quality.OK:
            return PowerValue(newest.value.value)
        valid = next((s.value for s in track.history.backwards_from(at) if s.value.quality is Quality.OK), None)
        if valid is None and track.last_valid is not None:
            last = track.last_valid
            if last.reported is not None and last.reported <= at:
                valid = last
        if valid is None or valid.reported is None or at - valid.reported >= self._main.hold:
            return UNKNOWN
        return PowerValue(valid.value, held=True)

    def on_at(self, entity_id: str | None, at: datetime) -> bool | None:
        """Return the on-state sample of a controlled entity at or before `at` (`None` = no sample)."""
        if not entity_id or entity_id not in self._on:
            return None
        sample = self._on[entity_id].at_or_before(at)
        return sample.value if sample else None

    def _inputs(self, now: datetime) -> _FrameInputs:
        main = self._main
        return _FrameInputs(
            grid=self.evaluate(main.grid_entity, now),
            battery=self.evaluate(main.battery_entity, now) if main.battery_entity else None,
            soc=self._soc(now),
            production={e: self.evaluate(e, now) for e in main.production_entities},
        )

    # --- credits ------------------------------------------------------------------------------------------

    def credits_as_of(
        self, as_of: datetime, devices: Mapping[str, CreditDevice], *, off_by: datetime | None = None
    ) -> CreditResult:
        """
        Credits of the managed devices as of `as_of` from the sample histories (3.6).

        `off_by`: report time of an on-change-only input in this frame. Such an input reports because its value
        changed, so a device that was on at `as_of` but already off when it reported most likely caused that report:
        its draw is no longer in the reading. It is treated as off (no credit) rather than as a phantom credit that
        would last until the next change of the input; if its draw was still in the reading, the pool is only too
        low for one frame (hesitation, never an unfunded start).
        """
        as_of_devices: dict[str, CreditDevice] = {}
        for spec in self._devices:
            device = devices.get(spec.uid)
            if device is None:
                continue
            if spec.kind is not Kind.SELF_REGULATING:
                sampled = self.on_at(spec.entity_id, as_of)
                if sampled and off_by is not None and self.on_at(spec.entity_id, off_by) is False:
                    sampled = False
                if sampled is not None:
                    device = replace(device, on=sampled)
            as_of_devices[spec.uid] = device
        sensors = {spec.power_sensor for spec in self._devices if spec.power_sensor}
        power = {sensor: self.power_at(sensor, as_of) for sensor in sensors}
        return compute_credits(as_of, self._devices, as_of_devices, power)

    # --- frames -------------------------------------------------------------------------------------------

    def _frame_due(self, now: datetime) -> bool:
        if self._open_at is None:
            return False
        if all(e in self._frame_reports for e in self._required_entities()):
            return True
        return now - self._open_at >= FRAME_WAIT

    def _close_frame(
        self, step: _Step, as_of: datetime, inputs: _FrameInputs, *, off_by: datetime | None = None
    ) -> Frame:
        main = self._main
        now, state = step.now, step.state
        problems = [f"{role}:{r.quality}" for role, r in inputs.required() if r.quality is not Quality.OK]
        required_ok = not problems
        grid = inputs.grid.value if required_ok else None
        battery = inputs.battery.value if (required_ok and inputs.battery is not None) else None

        production_known = bool(main.production_entities)
        production_all_ok = production_known
        values: list[float] = []
        for entity_id, reading in inputs.production.items():
            if reading.quality is Quality.OK and reading.value is not None:
                values.append(reading.value)
            elif reading.quality is Quality.OFFLINE_ZERO:
                values.append(0.0)
                production_all_ok = False
            else:
                production_known = production_all_ok = False
                problems.append(f"{pv_role(entity_id)}:{reading.quality}")
        production = sum(values) if production_known else None

        if grid is not None and production is not None and production_all_ok:
            consumption = grid + production + (0.0 if main.production_includes_battery else battery or 0.0)
            self._balance(step, consumption, production, problems)
        else:  # not evaluated: the balance did not fail on this frame, so a failure streak restarts (3.5)
            state.balance_failing_since = None

        if grid is not None and self._all_zero(grid, battery, inputs):
            problems.append(PROBLEM_ALL_ZERO)

        accepted = required_ok and PROBLEM_BALANCE not in problems and PROBLEM_ALL_ZERO not in problems
        result = self.credits_as_of(as_of, step.devices, off_by=off_by)
        surplus = None if grid is None else -grid - (battery or 0.0)
        managed = result.total_w
        return Frame(
            closed_at=now,
            as_of=as_of,
            accepted=accepted,
            problems=tuple(problems),
            grid_w=grid,
            battery_w=battery,
            production_w=None if state.production_untrusted else production,
            soc=inputs.soc.value if inputs.soc is not None else None,
            credits=result.credits,
            on_at=result.on_at,
            power_unknown=result.power_unknown,
            surplus_w=surplus,
            managed_w=managed,
            pool_fast_w=None if surplus is None else surplus + managed,
            power_held=result.power_held,
            reported={r.entity_id: r.reported for _, r in inputs.required()},
        )

    def _balance(self, step: _Step, consumption: float, production: float, problems: list[str]) -> None:
        """Energy balance check and production trust (3.5)."""
        main, state = self._main, step.state
        failed = consumption < -max(main.limits.balance_tolerance_w, 0.05 * production)
        if not failed:
            state.balance_failing_since = None
            state.production_untrusted = False
            return
        if state.balance_failing_since is None:
            state.balance_failing_since = step.now
        if not state.production_untrusted and step.now - state.balance_failing_since >= main.hold / 2:
            state.production_untrusted = True
        if not state.production_untrusted:
            problems.append(PROBLEM_BALANCE)

    def _all_zero(self, grid: float, battery: float | None, inputs: _FrameInputs) -> bool:
        main = self._main
        count = 1 + (1 if main.battery_entity else 0) + len(main.production_entities)
        if count < 2 or grid != 0.0 or (battery is not None and battery != 0.0):  # noqa: PLR2004
            return False
        return all(r.value == 0.0 for r in inputs.production.values())

    # --- smoothing ----------------------------------------------------------------------------------------

    @staticmethod
    def _rebased(sample: Frame, current: Frame) -> float:
        """
        Pool of an earlier frame on the basis of the current frame's credits.

        `pool_fast` is invariant to the integration switching its own devices, but not to a device whose draw is in
        the reading without being credited in one frame and credited in another: power unknown (hub start, a long
        sensor dropout) or not managed. Averaging such frames as they are would make a device that draws steadily
        on steady surplus look uncovered once its credit is back (or let lower devices use its draw once it is
        gone), although the meter shows nothing new. So the earlier frame drops the credits of devices the current
        frame does not credit, and gets the current credit of devices it did not credit while they were on (their
        draw was in its reading as house load). Smoothing then only adds hesitation, as intended (section 0).
        """
        value = sample.pool_fast_w or 0.0
        credited = {uid for uid in current.credits if uid not in current.power_unknown}
        before = {uid for uid in sample.credits if uid not in sample.power_unknown}
        for uid in before - credited:
            value -= sample.credits[uid]
        for uid in credited - before:
            if sample.on_at.get(uid, True):  # self-regulating devices have no on-state: assumed drawing
                value += current.credits[uid]
        return value

    def _smoothed(self, now: datetime, current: Frame | None) -> float | None:
        fallback = current.pool_fast_w if current is not None else None
        window = self._main.smoothing
        if current is None or fallback is None or window <= timedelta(0) or not self._smooth:
            return fallback
        start = now - window
        while len(self._smooth) > 1 and self._smooth[1].as_of <= start:
            self._smooth.pop(0)
        total = weight = 0.0
        count = 0
        for i, sample in enumerate(self._smooth):
            at, value = sample.as_of, self._rebased(sample, current)
            until = self._smooth[i + 1].as_of if i + 1 < len(self._smooth) else now
            seconds = (min(until, now) - max(at, start)).total_seconds()
            if seconds > 0:
                total += value * seconds
                weight += seconds
                count += 1
        if count < 2 or weight <= 0:  # noqa: PLR2004
            return fallback
        return total / weight

    @property
    def smoothing_samples(self) -> tuple[tuple[datetime, float], ...]:
        """`(as_of, pool_fast)` of the accepted frames still in the smoothing history."""
        return tuple((f.as_of, f.pool_fast_w or 0.0) for f in self._smooth)

    # --- step ---------------------------------------------------------------------------------------------

    def build(
        self,
        now: datetime,
        state: EngineState,
        devices: Mapping[str, CreditDevice],
        *,
        started: bool = True,
    ) -> PowerSnapshot:
        """
        Validate inputs, close a due frame, evaluate the data status and compute pools (one engine step).

        `devices` holds every configured device by uid with its current managed flag and on-state (the on-state
        is the fallback when no on-state sample exists at a frame's `as_of`). Mutates the data-status fields of
        `state` (`data_status`, `started_at`, `last_ok_at`, `last_frame`, `production_untrusted`,
        `balance_failing_since`).
        """
        if self._clock is None or now > self._clock:
            self._clock = now
        for track in self._tracks.values():
            track.history.prune(now)
        for history in self._on.values():
            history.prune(now)

        step = _Step(now, state, devices)
        inputs = self._inputs(now)
        frame: Frame | None = None
        if self._frame_due(now):
            as_of = min(self._frame_reports.values(), default=now) - METER_LAG
            changes = [t for e, t in self._frame_reports.items() if e in self._main.on_change_only]
            frame = self._close_frame(step, as_of, inputs, off_by=max(changes, default=None))
        elif self._confirmed_now and self._open_at is None:
            # A suspect zero was confirmed by persistence (an on-change-only input that will not report again):
            # re-evaluate at once instead of waiting for the next poll of another input.
            reported = [r.reported for _, r in inputs.required() if r.reported is not None]
            frame = self._close_frame(step, max(reported, default=now) - METER_LAG, inputs)
        self._confirmed_now = False

        frame_new = False
        if frame is not None:
            self._open_at = None
            self._frame_reports.clear()
            self.last_closed_frame = frame
            if frame.accepted:
                state.last_frame = frame
                frame_new = True
                if frame.pool_fast_w is not None:
                    self._smooth.append(frame)
                    self._smooth.sort(key=lambda f: f.as_of)
            else:
                self.last_rejected_frame = frame

        status = self._status(now, state, inputs, started=started)
        if status is DataStatus.STOPPED and state.data_status is not DataStatus.STOPPED:
            self._smooth.clear()
        state.data_status = status
        return self._snapshot(step, inputs, frame_new=frame_new)

    def _status(self, now: datetime, state: EngineState, inputs: _FrameInputs, *, started: bool) -> DataStatus:
        if not started:
            return DataStatus.STARTING
        if state.started_at is None:
            state.started_at = now
        hold = self._main.hold
        frame = state.last_frame
        if (frame is None or frame.closed_at < state.started_at) and now - state.started_at < hold:
            return DataStatus.STARTING  # no accepted frame since start (3.5 status table, first row)
        last = self.last_closed_frame
        if last is not None and last.accepted and state.last_frame is not None and inputs.required_ok():
            state.last_ok_at = now
            return DataStatus.OK
        if state.last_ok_at is not None and now - state.last_ok_at < hold:
            return DataStatus.HOLD
        return DataStatus.STOPPED

    def _role_readings(
        self, step: _Step, inputs: _FrameInputs, frame: Frame | None
    ) -> tuple[dict[str, Reading], list[str]]:
        """Input readings by role (held values in HOLD) and the current problems."""
        roles: dict[str, Reading] = {ROLE_GRID: inputs.grid}
        if inputs.battery is not None:
            roles[ROLE_BATTERY] = inputs.battery
        if inputs.soc is not None:
            roles[ROLE_SOC] = inputs.soc
        for entity_id, reading in inputs.production.items():
            roles[pv_role(entity_id)] = reading

        problems = [
            f"{role}:{r.quality}" for role, r in roles.items() if r.quality not in (Quality.OK, Quality.OFFLINE_ZERO)
        ]
        last = self.last_closed_frame
        if last is not None and not last.accepted:
            problems.extend(p for p in last.problems if p not in problems)
        if step.state.production_untrusted:
            problems.append(PROBLEM_PRODUCTION_UNTRUSTED)

        if step.state.data_status is DataStatus.HOLD and frame is not None:
            for role, value in ((ROLE_GRID, frame.grid_w), (ROLE_BATTERY, frame.battery_w)):
                reading = roles.get(role)
                if reading is not None and reading.quality is not Quality.OK:
                    roles[role] = replace(reading, value=value, quality=Quality.HELD)
        return roles, problems

    def _energy(self, frame: Frame | None) -> tuple[float | None, float | None, float | None]:
        """Import, export and house consumption of a frame (consumption only with known, trusted production)."""
        if frame is None or frame.grid_w is None:
            return None, None, None
        consumption = None
        if frame.production_w is not None:
            battery = 0.0 if self._main.production_includes_battery else (frame.battery_w or 0.0)
            consumption = max(0.0, frame.grid_w + frame.production_w + battery)
        return max(frame.grid_w, 0.0), max(-frame.grid_w, 0.0), consumption

    def _snapshot(self, step: _Step, inputs: _FrameInputs, *, frame_new: bool) -> PowerSnapshot:
        status = step.state.data_status
        frame = step.state.last_frame if status in (DataStatus.OK, DataStatus.HOLD) else None
        roles, problems = self._role_readings(step, inputs, frame)

        pool_fast: float | None
        pool: float | None
        if frame is not None:
            pool_fast = frame.pool_fast_w
            pool = self._smoothed(step.now, frame)
        elif status is DataStatus.STOPPED:
            pool_fast = pool = 0.0
        else:
            pool_fast = pool = None

        import_w, export_w, consumption = self._energy(frame)
        soc = inputs.soc
        return PowerSnapshot(
            at=step.now,
            status=status,
            frame=frame,
            frame_new=frame_new,
            pool_fast_w=pool_fast,
            pool_w=pool,
            soc=soc.value if soc is not None and soc.quality in (Quality.OK, Quality.HELD) else None,
            soc_quality=soc.quality if soc is not None else Quality.MISSING,
            import_w=import_w,
            export_w=export_w,
            consumption_w=consumption,
            managed_now_w=self.credits_as_of(step.now, step.devices).total_w,
            inputs=roles,
            problems=tuple(problems),
        )
