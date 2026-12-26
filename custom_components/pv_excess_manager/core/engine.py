"""
The decision engine (2.6, section 4).

`Engine.step` runs one decision cycle: goal day, runtime accrual, reconciliation of observations, the input
snapshot, battery gates, goals, the allocation cascade, command selection and the optimistic update. It is
deterministic: the same specs, state, ingested samples and arguments give the same result.
"""

import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import state as state_io
from .allocation import (
    DISPLACEMENT_LOCKS,
    Cascade,
    CascadeResult,
    DeviceContext,
    Outcome,
    Pools,
    compute_keep,
    select_commands,
    variable_reference,
)
from .credits import CreditDevice, PowerValue, shared_sensors
from .goal import GoalEvent, update_goal
from .kinds import decide, grow, iso
from .models import (
    CAPTURE_WINDOW,
    CLOCK_STEP_BACK,
    COMMAND_RETRY_MAX,
    COMMAND_TIMEOUT,
    DRAWING_THRESHOLD_W,
    LOG_MAXLEN,
    METER_SETTLE,
    METER_SETTLE_MAX,
    REFUSED_START_LIMIT,
    SOC_HYSTERESIS,
    Command,
    CommandClass,
    CommandKind,
    CycleResult,
    DataStatus,
    Decision,
    DecisionKind,
    DeviceRuntime,
    DeviceSpec,
    EngineState,
    Explanation,
    Feed,
    GoalPhase,
    GoalRuntime,
    Kind,
    LockReason,
    MainSpec,
    Observed,
    Phase,
    PolicyValues,
    PowerSnapshot,
    Quality,
    Reading,
    Reason,
    SurplusUse,
)
from .reasons import format_claimed_by, format_duration, format_reason, format_watts
from .snapshot import SnapshotBuilder
from .timers import accrual, debounce, goal_day, in_window, is_locked, lock_until, override_lock_until

DEFAULT_POLICY = PolicyValues(
    priority=50,
    priority_from_template=False,
    min_soc=0.0,
    min_soc_from_template=False,
    usable=True,
    needed=None,
    done=None,
    force_allowed=True,
    errors=(),
)
NO_OBSERVATION = Observed(managed=False, is_on=None, changed_at=None, changed_by_us=False, power=None, setpoint_w=None)
SWITCH_KINDS = (CommandKind.TURN_ON, CommandKind.TURN_OFF, CommandKind.SET_POWER)
STATUS_REASONS = {
    DataStatus.STARTING: Reason.DATA_STARTING,
    DataStatus.HOLD: Reason.DATA_HOLD,
    DataStatus.STOPPED: Reason.DATA_STOPPED,
}
COMMAND_VERBS = {
    CommandKind.TURN_ON: "Turned on",
    CommandKind.TURN_OFF: "Turned off",
    CommandKind.HOOK_START: "Charging started (start actions)",
    CommandKind.HOOK_STOP: "Charging stopped (stop actions)",
}


@dataclass(slots=True)
class _Cycle:
    """Working data of one step."""

    now: datetime
    observed: Mapping[str, Observed]
    policies: Mapping[str, PolicyValues]
    decisions: list[Decision]
    snapshot: PowerSnapshot | None = None
    stop_now: frozenset[str] = frozenset()
    display_credits: Mapping[str, float] = field(default_factory=dict)


class Engine:
    """Pure decision engine: ingests readings, decides commands, explains every device."""

    def __init__(self, main: MainSpec, devices: Sequence[DeviceSpec], state: EngineState | None = None) -> None:
        self._main = main
        self._specs: dict[str, DeviceSpec] = {d.uid: d for d in devices}
        self._state = state if state is not None else EngineState()
        for uid in self._specs:
            self._state.devices.setdefault(uid, DeviceRuntime())
        self._builder = SnapshotBuilder(main, list(self._specs.values()))
        self._shared = shared_sensors(list(self._specs.values()))
        self._log: deque[Decision] = deque(maxlen=LOG_MAXLEN)
        self._capture: deque[list[Any]] = deque()  # [recorded at (None before the first step), item]
        self._capture_pending: list[list[Any]] = []  # entries recorded before the first step
        self._capture_step: datetime | None = None  # time of the latest step
        self._capture_clock: datetime | None = None  # latest stamp in the buffer
        self._issued: set[str] = set()  # devices commanded in this run (command-failure detection)
        self._explanations: dict[str, Explanation] = {}
        self._managed: dict[str, bool] = {}
        self._observed_on: dict[str, bool | None] = {}  # controlled entity's on-state at the latest step
        self._last_switch_uid: str | None = None
        self._goal_errors: set[str] = set()  # devices whose goal templates fail (one decision per error streak)
        self._restore_pending: set[str] = set()  # restored devices not observed since the restore (4.9)

    # --- configuration ----------------------------------------------------------------------------------

    @property
    def main(self) -> MainSpec:
        """Current main spec."""
        return self._main

    @property
    def specs(self) -> Mapping[str, DeviceSpec]:
        """Configured devices by uid."""
        return self._specs

    @property
    def state(self) -> EngineState:
        """Mutable engine state (read it, do not change it)."""
        return self._state

    @property
    def builder(self) -> SnapshotBuilder:
        """The input layer (last closed and rejected frames, for diagnostics)."""
        return self._builder

    @property
    def log(self) -> Sequence[Decision]:
        """Decision log, newest last."""
        return self._log

    def reconfigure(self, main: MainSpec | None, devices: Sequence[DeviceSpec]) -> None:
        """Apply new specs; runtime is kept by uid (also for devices that are gone, until `forget`)."""
        if main is not None:
            self._main = main
        self._specs = {d.uid: d for d in devices}
        for uid in self._specs:
            self._state.devices.setdefault(uid, DeviceRuntime())
        self._builder.reconfigure(self._main, list(self._specs.values()))
        self._shared = shared_sensors(list(self._specs.values()))

    def adopt_restored(self, uid: str, runtime: DeviceRuntime) -> None:
        """
        Take the restored runtime of a device configured after the engine was created (its entry set up late).

        The first-step restore rules of 4.9 apply at the device's first real observation, also when the engine
        has stepped before.
        """
        self._state.devices[uid] = runtime
        self._restore_pending.add(uid)

    def forget(self, uid: str) -> None:
        """Drop the runtime of a removed device (its config entry was deleted)."""
        self._state.devices.pop(uid, None)
        self._explanations.pop(uid, None)
        self._managed.pop(uid, None)
        self._observed_on.pop(uid, None)
        self._goal_errors.discard(uid)
        self._restore_pending.discard(uid)

    # --- inputs -----------------------------------------------------------------------------------------

    def ingest(self, reading: Reading) -> None:
        """Record a reading of a main input or device power sensor (by entity id)."""
        self._builder.ingest(reading)
        at = reading.reported
        self._record(
            at,
            {
                "type": "reading",
                "entity_id": reading.entity_id,
                "value": reading.value,
                "reported": iso(reading.reported),
                "quality": reading.quality.value,
                "raw": reading.raw,
            },
        )

    def ingest_on_state(self, entity_id: str, is_on: bool | None, at: datetime) -> None:
        """Record the on-state of a controlled entity (`None`: unavailable, also when no step sees it)."""
        self._builder.ingest_on_state(entity_id, is_on, at)
        if is_on is None:
            for uid, spec in self._specs.items():
                if spec.entity_id == entity_id:
                    self._rt(uid).unobserved = True
        self._record(at, {"type": "on_state", "entity_id": entity_id, "is_on": is_on, "at": iso(at)})

    def _record(self, at: datetime | None, item: dict[str, Any], *, step: bool = False) -> None:
        """
        Append an item to the capture buffer and drop entries recorded more than `CAPTURE_WINDOW` ago.

        Ingest has no clock, so every entry is stamped with a lower bound of the time it was recorded: the later
        of its own time and the latest step. Entries recorded before the first step (the hub ingests every input
        once at start, a `MISSING` reading without any time) get the first step's time. So no entry, with or
        without a timestamp of its own, keeps older ones from being dropped.
        """
        if step:
            self._capture_step = at
            for pending in self._capture_pending:
                pending[0] = at
            self._capture_pending.clear()
        last_step = self._capture_step
        stamp = last_step if at is None or (last_step is not None and last_step > at) else at
        entry: list[Any] = [stamp if last_step is not None else None, item]
        self._capture.append(entry)
        if entry[0] is None:
            self._capture_pending.append(entry)
            return
        if self._capture_clock is None or entry[0] > self._capture_clock:
            self._capture_clock = entry[0]
        cutoff = self._capture_clock - CAPTURE_WINDOW
        while self._capture and self._capture[0][0] is not None and self._capture[0][0] < cutoff:
            self._capture.popleft()

    def capture(self) -> list[dict[str, Any]]:
        """Return the last 30 min of ingested samples and step times (replay input format)."""
        return [item for _, item in self._capture]

    # --- the cycle --------------------------------------------------------------------------------------

    def step(
        self, now: datetime, observed: Mapping[str, Observed], policies: Mapping[str, PolicyValues]
    ) -> CycleResult:
        """Run one decision cycle (4.1)."""
        cycle = _Cycle(now, observed, policies, [])
        state = self._state
        self._check_clock(cycle)
        self._day_change(cycle)
        self._accrue(now)
        self._reconcile_all(cycle)

        previous_status = state.data_status
        previous_untrusted = state.production_untrusted
        credit_devices = self._credit_devices(cycle)
        snapshot = self._builder.build(now, state, credit_devices)
        cycle.snapshot = snapshot
        if snapshot.frame is None:  # starting / stopped: credits of the latest samples, for display
            cycle.display_credits = self._builder.credits_as_of(now, credit_devices).credits
        if snapshot.status is not previous_status:
            self._status_decision(cycle, previous_status, snapshot)
        if state.production_untrusted is not previous_untrusted:
            self._production_decision(cycle, snapshot, untrusted=state.production_untrusted)
        if snapshot.status is not DataStatus.OK:
            for rt in state.devices.values():
                rt.displaced_by = None

        gates = self._gates(cycle)
        self._goals(cycle)
        contexts = self._contexts(cycle, gates)
        pools = self._pools(snapshot, contexts)
        cascade = Cascade(contexts, pools)
        result = cascade.run(decide, grow)
        self._apply_stop_now(cycle, contexts, result)
        settled = self._settled(now, snapshot)
        selection = select_commands(result.outcomes, result.ranked, status=snapshot.status, settled=settled)
        issued_uids = {c.uid for c in selection.issued}
        for uid, outcome in result.outcomes.items():
            if uid in selection.waiting_for_meter:
                outcome.reason = Reason.WAITING_FOR_METER
                last = self._specs.get(self._last_switch_uid or "")
                outcome.params = {"device": last.name if last else None, "at": iso(state.last_switch_at)}
            if uid not in issued_uids:
                outcome.command = None
        for cmd in selection.issued:
            self._optimistic(now, cmd)
            outcome = result.outcomes[cmd.uid]
            if cmd.kind is CommandKind.TURN_ON and outcome.phase is Phase.STARTING:
                outcome.phase = Phase.ON
        self._displacement_decisions(cycle, result)
        explanations = self._explain(cycle, contexts, result)
        for cmd in selection.issued:
            self._command_decision(cycle, cmd, result.outcomes[cmd.uid])
        state.last_step_at = now
        self._record(now, {"type": "step", "at": iso(now)}, step=True)
        self._log.extend(cycle.decisions)
        return CycleResult(
            snapshot=snapshot,
            commands=tuple(selection.issued),
            explanations=explanations,
            goals={uid: replace(self._rt(uid).goal) for uid, s in self._specs.items() if s.goal is not None},
            budgets={
                uid: self._rt(uid).feed.budget_w for uid, s in self._specs.items() if s.kind is Kind.SELF_REGULATING
            },
            unallocated_w=None if snapshot.pool_w is None else result.unallocated_w,
            decisions=tuple(cycle.decisions),
        )

    # --- step 1-2: goal day and runtime accrual -----------------------------------------------------------

    def _check_clock(self, cycle: _Cycle) -> None:
        """
        Restart the input history and the data status when the clock was set back (NTP step, VM restore).

        Readings, frames, `started_at` and `last_ok_at` would otherwise lie in the future and keep the status in
        `starting` (no commands at all) until the clock caught up. Device timestamps after the new time are moved
        back by the step, so locks, timers and `on_since` keep their remaining durations.
        """
        state, now = self._state, cycle.now
        last = state.last_step_at
        if last is None or now >= last - CLOCK_STEP_BACK:
            return
        delta = now - last
        for rt in state.devices.values():
            state_io.shift_future(rt, now, delta)
        if state.last_switch_at is not None and state.last_switch_at > now:
            state.last_switch_at += delta
        state.started_at = state.last_ok_at = state.last_frame = state.balance_failing_since = None
        state.last_step_at = None  # no runtime accrual across the step
        state.data_status = DataStatus.STARTING
        self._builder = SnapshotBuilder(self._main, list(self._specs.values()))
        self._capture.clear()
        self._capture_pending.clear()
        self._capture_step = self._capture_clock = None
        message = f"The clock went back by {format_duration(-delta)}; input data is read again from now."
        cycle.decisions.append(Decision(now, None, "", "data_status", Reason.DATA_STARTING, message, {}))

    def _day_change(self, cycle: _Cycle) -> None:
        state = self._state
        if state.missed_day_reset is not None and state.goal_day is not None:
            # the day changed while Home Assistant was down; import_state reset the daily fields (section 8)
            missed, state.missed_day_reset = state.missed_day_reset, None
            self._day_reset_decisions(cycle, state.goal_day, [uid for uid in missed if uid in self._specs])
        day = goal_day(cycle.now, self._main.tz, self._main.reset_time)
        if state.goal_day is None:
            state.goal_day = day
            return
        if day <= state.goal_day:
            # a goal day only moves forward: local time repeats an hour when the clocks go back, and a reset time in
            # that hour would otherwise reset the day again, once even back to the previous day
            return
        state.goal_day = day
        missed = [uid for uid in self._specs if state_io.reset_daily(self._rt(uid))]
        self._day_reset_decisions(cycle, day, missed)

    def _day_reset_decisions(self, cycle: _Cycle, day: date, missed: Sequence[str]) -> None:
        """Log "goal not met" for every goal that was pending at the reset, and the day reset (4.1 step 1)."""
        for uid in missed:
            spec = self._specs[uid]
            self._decide(cycle, spec, "goal", Reason.GOAL_FAILED, {"detail": "not met by the end of the goal day"})
        message = f"New goal day {day.isoformat()}; daily runtimes reset."
        cycle.decisions.append(Decision(cycle.now, None, "", "day_reset", Reason.GOAL_IDLE, message, {}))

    def _accrue(self, now: datetime) -> None:
        dt = accrual(now, self._state.last_step_at, self._main.heartbeat)
        if dt <= timedelta(0):
            return
        for uid, spec in self._specs.items():
            rt = self._rt(uid)
            on = rt.feed.charging if spec.kind is Kind.SELF_REGULATING else bool(rt.last_seen_on)
            if not on:
                continue
            rt.runtime_today += dt
            if spec.goal is not None and rt.goal.phase is GoalPhase.FORCED:
                rt.goal.forced_runtime += dt

    # --- step 3: observations (4.9) -----------------------------------------------------------------------

    def _reconcile_all(self, cycle: _Cycle) -> None:
        """Reconcile every device; after a restore its rules apply at each device's first real observation."""
        if self._state.restored:
            self._restore_pending = set(self._specs)
            self._state.restored = False
        for uid, spec in self._specs.items():
            self._reconcile(cycle, spec, self._rt(uid), self._observed(cycle, uid))

    def _reconcile(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, obs: Observed) -> None:
        """Compare one device's observation with the runtime (4.9)."""
        now = cycle.now
        power = obs.power
        if power is not None and power.quality is Quality.OK and power.value is not None:
            rt.last_power_w = power.value
            rt.last_power_at = power.reported or now
        self._managed[spec.uid] = obs.managed
        self._observed_on[spec.uid] = obs.is_on
        if spec.kind is Kind.SELF_REGULATING:
            self._restore_pending.discard(spec.uid)
            if not obs.managed:
                self._track_charging(cycle, spec, rt)
            return
        if spec.kind is Kind.VARIABLE and obs.managed:
            self._adopt_setpoint(cycle, spec, rt, obs)
        is_on = obs.is_on
        if rt.in_flight and (rt.last_command_at is None or now - rt.last_command_at >= COMMAND_TIMEOUT):
            rt.in_flight = False  # whatever the observation, also while there is none (4.9)
        if is_on is None:  # no observation: nothing is compared, last_seen_on is kept
            rt.unobserved = True
            return
        returned, rt.unobserved = rt.unobserved, False
        restored = spec.uid in self._restore_pending
        self._restore_pending.discard(spec.uid)
        if rt.in_flight and is_on == rt.commanded_on:
            rt.in_flight = False
            self._command_succeeded(rt)
        if not obs.managed or (rt.last_seen_on is None and rt.commanded_on is None):
            self._adopt_silently(rt, is_on, obs.changed_at or now)
        elif restored:
            self._reconcile_restored(cycle, spec, rt, obs, is_on)
        elif rt.last_seen_on is None or is_on == rt.last_seen_on:
            rt.last_seen_on = is_on
            self._check_command_failed(cycle, spec, rt, is_on)
            self._check_refused_reset(rt, is_on, now)
        else:
            self._observed_change(cycle, spec, rt, obs, is_on, returned=returned)
        if not is_on and not (rt.in_flight and rt.commanded_on):
            # Seen off with no TURN_ON of ours on its way: no-grace has nothing left to end. A forced run that ended
            # while its TURN_ON was in flight sets the flag; if that command never lands, the device is never seen
            # going off and its next surplus run would otherwise lose its minimum on time.
            rt.no_grace = False

    def _track_charging(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime) -> None:
        """
        Charging of an unmanaged self-regulating device, from its power reading (4.8: always tracked).

        Managed devices are tracked by their handler (with hooks); an unmanaged one has no handler, so without this
        a car unplugged while unmanaged would stay `charging` and accrue daily runtime for good. No hooks run.
        """
        selfreg, feed = spec.selfreg, rt.feed
        if selfreg is None:
            return
        if not self._policy(cycle, spec.uid).usable:
            feed.charging, feed.charge_pending_since = False, None
            return
        power = self._builder.power_at(spec.power_sensor, cycle.now) if spec.power_sensor else PowerValue(None)
        drawing = power.value is not None and power.value >= DRAWING_THRESHOLD_W
        delays = (selfreg.hook_start_delay, selfreg.hook_stop_delay)
        feed.charging, feed.charge_pending_since = debounce(
            feed.charging, feed.charge_pending_since, cycle.now, drawing, delays
        )

    def _observed_change(  # noqa: PLR0913
        self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, obs: Observed, is_on: bool, *, returned: bool
    ) -> None:
        """Classify a change of the controlled entity: ours, back from unavailable, a refused start, or external."""
        changed_at = obs.changed_at or cycle.now
        # "within COMMAND_TIMEOUT of our command" is measured at the change, not at the step that sees it: a cycle
        # gap (Home Assistant busy) must not turn our own command into an external change
        recent = rt.last_command_at is not None and changed_at - rt.last_command_at <= COMMAND_TIMEOUT
        ours = obs.changed_by_us or (rt.commanded_on == is_on and recent)
        if returned and not ours:
            self._device_returned(cycle, spec, rt, is_on, changed_at)
            self._transition(rt, is_on)
            return
        refused = (
            not is_on
            and not obs.changed_by_us
            and rt.commanded_on
            and rt.last_command_kind is CommandKind.TURN_ON
            and recent
        )
        if refused:
            self._refused_start(cycle, spec, rt, changed_at)
        elif ours:
            if is_on:
                rt.on_since = changed_at
            else:
                rt.off_since = changed_at
        else:
            self._external_change(cycle, spec, rt, is_on, changed_at)
        self._transition(rt, is_on)

    @staticmethod
    def _transition(rt: DeviceRuntime, is_on: bool) -> None:
        rt.last_seen_on = is_on
        if not is_on:
            rt.no_grace = False
            rt.setpoint_w = 0.0
            rt.displaced_by = None

    def _adopt_silently(self, rt: DeviceRuntime, is_on: bool, changed_at: datetime) -> None:
        """Unmanaged devices and devices seen for the first time: track the state, no locks, no decisions."""
        if rt.last_seen_on != is_on:
            if is_on:
                rt.on_since = changed_at
            else:
                rt.off_since = changed_at
        rt.commanded_on = is_on
        rt.in_flight = False
        self._transition(rt, is_on)

    def _reconcile_restored(
        self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, obs: Observed, is_on: bool
    ) -> None:
        """First step after a restore: equal observations keep stored timestamps and locks (4.9)."""
        if is_on == rt.last_seen_on:
            pending = (
                rt.commanded_on is not None
                and rt.commanded_on != is_on
                and rt.last_command_at is not None
                and cycle.now - rt.last_command_at < COMMAND_TIMEOUT
            )
            if pending:
                # our command was sent shortly before the restart and has not landed yet: it stays pending, so the
                # change it causes counts as ours (min-on/min-off lock, no external change)
                rt.in_flight = True
            elif rt.commanded_on is not None and rt.commanded_on != is_on:
                # our command was lost around the restart (older than COMMAND_TIMEOUT): it did not happen, so its
                # lock goes too (a TURN_ON's min-on lock on a device that is off)
                self._command_did_not_happen(spec, rt, cycle.now)
            else:
                rt.commanded_on = is_on
            return
        if is_on == rt.commanded_on:
            # Our command took effect while Home Assistant was down. 4.9 counts an observation equal to the stored
            # `commanded_on` as ours, however old the command is: after a restart `State.last_changed` is the
            # start time, so it cannot tell when the change happened. The stored lock (from the command) is kept;
            # only the timestamp of the new state is set, since the stored one belongs to the previous state.
            stamps = [t for t in (obs.changed_at, rt.last_command_at) if t is not None]
            at = max(stamps) if stamps else cycle.now
            if is_on:
                rt.on_since = at
            else:
                rt.off_since = at
            self._transition(rt, is_on)
            return
        stamps = [t for t in (obs.changed_at, rt.on_since, rt.off_since, rt.last_command_at) if t is not None]
        changed_at = max(stamps) if stamps else cycle.now
        self._external_change(cycle, spec, rt, is_on, changed_at)
        self._transition(rt, is_on)

    def _external_change(
        self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, is_on: bool, changed_at: datetime
    ) -> None:
        timing = spec.timing
        if is_on:
            at = max(changed_at, rt.off_since) if rt.off_since else changed_at
            rt.on_since = at
            until = override_lock_until(at, timing.external_override, timing.min_on)
        else:
            at = max(changed_at, rt.on_since) if rt.on_since else changed_at
            rt.off_since = at
            until = override_lock_until(at, timing.external_override, timing.min_off)
        rt.locked_until = until
        rt.lock_reason = LockReason.EXTERNAL if until else None
        rt.commanded_on = is_on
        rt.in_flight = False
        self._command_succeeded(rt)  # someone switched it: a failure streak of ours is over
        rt.activate_since = rt.deactivate_since = rt.standby_since = None
        params = {"state": "on" if is_on else "off", "at": iso(at), "until": iso(until)}
        self._decide(cycle, spec, "external_change", Reason.SWITCHED_EXTERNALLY, params)
        if not is_on and spec.goal is not None and rt.goal.phase is GoalPhase.FORCED:
            old = rt.goal.phase
            if rt.goal.carried_over:
                rt.goal = GoalRuntime()
            else:
                rt.goal.phase = GoalPhase.PENDING
                rt.goal.since = cycle.now
                rt.goal.forcing_closed = True
            event = GoalEvent(old, rt.goal.phase, Reason.SWITCHED_EXTERNALLY)
            self._goal_decision(cycle, spec, event, params)

    def _device_returned(
        self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, is_on: bool, changed_at: datetime
    ) -> None:
        """
        Adopt a state the controlled entity came back in from unavailable: a reboot or power loss, not a person.

        No outside-switch lock, forcing stays open and the goal is not touched: the new state is recorded and the
        normal rules decide in this cycle. A device that came back off is held for its minimum off time (a forced
        goal turns it on again after it); one that came back on has no lock and, if surplus does not cover it, goes
        through its deactivation delay.
        """
        if is_on:
            at = max(changed_at, rt.off_since) if rt.off_since else changed_at
            rt.on_since = at
            rt.locked_until = rt.lock_reason = None
        else:
            at = max(changed_at, rt.on_since) if rt.on_since else changed_at
            rt.off_since = at
            rt.locked_until = lock_until(at, spec.timing.min_off)
            rt.lock_reason = LockReason.MIN_OFF if rt.locked_until else None
        rt.commanded_on = is_on
        rt.in_flight = False
        rt.activate_since = rt.deactivate_since = rt.standby_since = None
        params = {"state": "on" if is_on else "off", "at": iso(at)}
        self._decide(cycle, spec, "external_change", Reason.DEVICE_RETURNED, params)

    def _refused_start(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, changed_at: datetime) -> None:
        """Our TURN_ON took effect and the device switched itself off again (4.9)."""
        rt.off_since = changed_at
        rt.commanded_on = False
        rt.in_flight = False
        rt.refused_starts += 1
        until = lock_until(changed_at, spec.timing.min_off)
        rt.locked_until = until
        rt.lock_reason = LockReason.MIN_OFF if until else None
        if rt.refused_starts >= REFUSED_START_LIMIT and not rt.start_blocked:
            rt.start_blocked = True
            params = {"count": rt.refused_starts, "reset": iso(self._next_reset())}
            self._decide(cycle, spec, "external_change", Reason.START_BLOCKED, params)

    @staticmethod
    def _check_refused_reset(rt: DeviceRuntime, is_on: bool, now: datetime) -> None:
        if (
            is_on
            and rt.refused_starts
            and rt.last_command_kind is CommandKind.TURN_ON
            and rt.on_since is not None
            and now - rt.on_since >= COMMAND_TIMEOUT
        ):
            rt.refused_starts = 0

    def _check_command_failed(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, is_on: bool) -> None:
        if (
            rt.commanded_on is None
            or rt.commanded_on == is_on
            or rt.last_command_at is None
            or cycle.now - rt.last_command_at < COMMAND_TIMEOUT
        ):
            return
        if spec.uid not in self._issued:  # a restored command that never landed: not a failure of this run
            self._command_did_not_happen(spec, rt, cycle.now)
            return
        kind = rt.last_command_kind
        params = {"kind": kind.value if kind else None, "at": iso(rt.last_command_at), "error": None}
        self._decide(cycle, spec, "command_failed", Reason.COMMAND_FAILED, params)
        self._command_did_not_happen(spec, rt, cycle.now)
        self._command_failed(rt, cycle.now, None)

    @staticmethod
    def _command_failed(rt: DeviceRuntime, now: datetime, error: str | None) -> None:
        """Count a failed TURN_ON/TURN_OFF and leave the device alone for a growing while (backoff)."""
        rt.failed_commands += 1
        rt.command_error = error
        wait = min(COMMAND_TIMEOUT * 2 ** min(rt.failed_commands - 1, 16), COMMAND_RETRY_MAX)
        rt.retry_at = now + wait

    @staticmethod
    def _command_succeeded(rt: DeviceRuntime) -> None:
        rt.failed_commands = 0
        rt.retry_at = None
        rt.command_error = None

    def _command_did_not_happen(self, spec: DeviceSpec, rt: DeviceRuntime, now: datetime) -> None:
        rt.in_flight = False
        if rt.last_seen_on is not None:
            rt.commanded_on = rt.last_seen_on
        if rt.last_command_kind is CommandKind.TURN_ON:
            until = lock_until(rt.off_since, spec.timing.min_off) if rt.off_since else None
            if until is not None and until > now:
                rt.locked_until, rt.lock_reason = until, LockReason.MIN_OFF
            else:
                rt.locked_until, rt.lock_reason = None, None

    def _adopt_setpoint(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime, obs: Observed) -> None:
        """Variable: adopt a power level set outside the integration (4.7)."""
        variable = spec.variable
        if variable is None or obs.setpoint_w is None or not obs.is_on or not rt.last_seen_on:
            return
        own = (
            rt.last_command_kind in (CommandKind.TURN_ON, CommandKind.SET_POWER)
            and rt.last_command_at is not None
            and cycle.now - rt.last_command_at < COMMAND_TIMEOUT
        )
        if own or abs(obs.setpoint_w - rt.setpoint_w) <= variable.step_w / 2:
            return
        rt.setpoint_w = obs.setpoint_w
        message = f"Power changed outside the integration to {format_watts(obs.setpoint_w)} W."
        cycle.decisions.append(
            Decision(
                cycle.now,
                spec.uid,
                spec.name,
                "external_change",
                Reason.SWITCHED_EXTERNALLY,
                message,
                {"power_w": obs.setpoint_w},
            )
        )

    # --- step 4-6: snapshot, gates, goals -----------------------------------------------------------------

    def _credit_devices(self, cycle: _Cycle) -> dict[str, CreditDevice]:
        devices: dict[str, CreditDevice] = {}
        for uid in self._specs:
            rt = self._rt(uid)
            obs = self._observed(cycle, uid)
            spec = self._specs[uid]
            # a variable device that is on with an unknown setpoint is credited its minimum level, like its keep
            setpoint = variable_reference(spec, rt) if spec.kind is Kind.VARIABLE and rt.last_seen_on else 0.0
            devices[uid] = CreditDevice(
                managed=obs.managed, on=bool(rt.last_seen_on), on_since=rt.on_since, setpoint_w=setpoint
            )
        return devices

    def _status_decision(self, cycle: _Cycle, previous: DataStatus, snapshot: PowerSnapshot) -> None:
        status = snapshot.status
        if status is DataStatus.OK:
            reason = STATUS_REASONS.get(previous, Reason.DATA_STARTING)
            message = f"Input data OK again (was {previous.value})."
        else:
            reason = STATUS_REASONS[status]
            message = format_reason(reason, self._status_params(snapshot), self._main.tz)
        context = self._context(snapshot, None, None)
        cycle.decisions.append(Decision(cycle.now, None, "", "data_status", reason, message, context))

    def _production_decision(self, cycle: _Cycle, snapshot: PowerSnapshot, *, untrusted: bool) -> None:
        """Log that production stopped (or started again) to match the meter (3.5)."""
        if untrusted:
            message = "Production does not match the meter; it is ignored until the energy balance passes again."
        else:
            message = "Production matches the meter again."
        context = self._context(snapshot, None, None)
        cycle.decisions.append(Decision(cycle.now, None, "", "data_status", Reason.DATA_HOLD, message, context))

    def _status_params(self, snapshot: PowerSnapshot) -> dict[str, Any]:
        state = self._state
        return {
            "problems": ", ".join(snapshot.problems) or "no fresh frame",
            "since": iso(state.last_ok_at or state.started_at),
        }

    def _gates(self, cycle: _Cycle) -> dict[str, tuple[bool, Reason | None]]:
        """Battery gate per device (4.1 step 5); an unknown SOC closes it for this cycle only."""
        snapshot = cycle.snapshot
        assert snapshot is not None  # noqa: S101
        gates: dict[str, tuple[bool, Reason | None]] = {}
        for uid in self._specs:
            rt = self._rt(uid)
            min_soc = self._policy(cycle, uid).min_soc
            if min_soc <= 0:
                gates[uid] = (True, None)
            elif snapshot.soc is None:
                gates[uid] = (False, Reason.BATTERY_SOC_UNKNOWN)
            else:
                if rt.soc_gate_open and snapshot.soc < min_soc - SOC_HYSTERESIS:
                    rt.soc_gate_open = False
                elif not rt.soc_gate_open and snapshot.soc >= min_soc:
                    rt.soc_gate_open = True
                gates[uid] = (rt.soc_gate_open, None if rt.soc_gate_open else Reason.BATTERY_BELOW_MIN)
        return gates

    def _goals(self, cycle: _Cycle) -> None:
        """Goal update before allocation (section 5)."""
        stop_now: set[str] = set()
        main = self._main
        for uid, spec in self._specs.items():
            goal = spec.goal
            if goal is None or not self._observed(cycle, uid).managed:
                continue
            rt = self._rt(uid)
            window = goal.latest_start is not None and in_window(
                cycle.now, main.tz, main.reset_time, goal.latest_start, goal.force_until
            )
            policy = self._policy(cycle, uid)
            rt.goal, events = update_goal(
                rt.goal, goal, policy, is_on=bool(rt.last_seen_on), now=cycle.now, in_window=window
            )
            template_error = policy.needed is None or policy.done is None
            if not template_error:
                self._goal_errors.discard(uid)
            for event in events:
                if event.ends_forced_run and self._on_or_turning_on(rt):
                    rt.no_grace = True
                if event.stop_now:
                    stop_now.add(uid)
                params: dict[str, Any] = {"detail": event.detail} if event.detail else {}
                if event.reason is Reason.GOAL_TEMPLATE_ERROR:
                    if event.old is event.new and uid in self._goal_errors:
                        continue  # frozen goal: logged once at the start of the error streak
                    self._goal_errors.add(uid)
                    keys = [key for key in policy.errors if key.startswith("goal_")]
                    params["key"] = ", ".join(keys) or "goal templates"
                self._goal_decision(cycle, spec, event, params)
        cycle.stop_now = frozenset(stop_now)

    def _goal_decision(self, cycle: _Cycle, spec: DeviceSpec, event: GoalEvent, params: Mapping[str, Any]) -> None:
        goal = self._rt(spec.uid).goal
        full: dict[str, Any] = {
            "since": iso(goal.since),
            "at": iso(cycle.now),
            "forced": goal.forced_runtime.total_seconds(),
            "max_forced": spec.goal.max_forced.total_seconds() if spec.goal else None,
            "carried": goal.carried_over,
            "state": "off",
            "until": None,
        }
        full.update(params)
        message = f"Goal {event.old.value} -> {event.new.value}: " + format_reason(event.reason, full, self._main.tz)
        cycle.decisions.append(
            Decision(cycle.now, spec.uid, spec.name, "goal", event.reason, message, {"goal_phase": event.new.value})
        )

    # --- step 7: contexts and pools -----------------------------------------------------------------------

    @staticmethod
    def _on_or_turning_on(rt: DeviceRuntime) -> bool:
        """Tell whether the device is on, or our TURN_ON is on its way."""
        return bool(rt.commanded_on if rt.in_flight else rt.last_seen_on)

    def _while_pending_over(self, cycle: _Cycle, spec: DeviceSpec, rt: DeviceRuntime) -> bool:
        """
        Tell whether a `while_pending` goal is done or failed (or its `done` template true): the device stops at once.

        Unlike `always`, such a device may run only while its goal is pending, so reaching the goal ends its run
        whatever its minimum on time or override lock (5.3; unchanged by the review decision on no-grace).
        """
        goal = spec.goal
        if goal is None or goal.surplus_use is not SurplusUse.WHILE_PENDING:
            return False
        return rt.goal.phase in (GoalPhase.DONE, GoalPhase.FAILED) or self._policy(cycle, spec.uid).done is True

    def _contexts(self, cycle: _Cycle, gates: Mapping[str, tuple[bool, Reason | None]]) -> list[DeviceContext]:
        snapshot = cycle.snapshot
        assert snapshot is not None  # noqa: S101
        frame = snapshot.frame
        next_reset = self._next_reset()
        settled = self._settled(cycle.now, snapshot)
        status_params = self._status_params(snapshot)
        contexts: list[DeviceContext] = []
        for uid, spec in self._specs.items():
            obs = self._observed(cycle, uid)
            if not obs.managed:
                continue
            rt = self._rt(uid)
            is_on = None if spec.kind is Kind.SELF_REGULATING else obs.is_on
            if rt.in_flight and rt.commanded_on is not None:
                on_now = rt.commanded_on
            else:
                on_now = bool(is_on if is_on is not None else rt.last_seen_on)
            if spec.kind is Kind.SELF_REGULATING:
                on_now = True
            credit = frame.credits.get(uid, 0.0) if frame else cycle.display_credits.get(uid, 0.0)
            on_at = frame.on_at.get(uid, on_now) if frame else on_now
            power_unknown = frame is not None and uid in frame.power_unknown
            power_held = frame is not None and uid in frame.power_held
            power_now = self._builder.power_at(spec.power_sensor, cycle.now) if spec.power_sensor else PowerValue(None)
            latest = self._builder.latest(spec.power_sensor) if spec.power_sensor else None
            # Under no-grace only after a forced run ended while the device was on (5.3 as decided after the review).
            # The goal phase and the done template by themselves do not release a surplus or manual run's locks,
            # except with `surplus_use = while_pending`, which stops at once when the goal is done or failed (5.3).
            no_grace = rt.no_grace or self._while_pending_over(cycle, spec, rt)
            forced = spec.goal is not None and rt.goal.phase is GoalPhase.FORCED
            holding = rt.lock_reason in DISPLACEMENT_LOCKS and is_locked(rt.locked_until, cycle.now) and not no_grace
            # A device whose TURN_OFF is in flight stays at its Phase-B position, like a device seen off after the
            # frame: its draw is still in the meter reading and counts as power being freed for higher devices
            # (4.4). Committing it would take that power from them until the observation arrives.
            committed = spec.kind is not Kind.SELF_REGULATING and is_on is not None
            committed = committed and on_now and (rt.in_flight or forced or holding)
            gate_open, gate_reason = gates[uid]
            contexts.append(
                DeviceContext(
                    spec=spec,
                    rt=rt,
                    policy=self._policy(cycle, uid),
                    now=cycle.now,
                    tz=self._main.tz,
                    status=snapshot.status,
                    is_on=is_on,
                    on_now=on_now,
                    on_at=on_at,
                    credit=credit,
                    power_unknown=power_unknown,
                    power_held=power_held,
                    power_known_now=power_now.known,
                    power_ok_now=latest is not None and latest.quality is Quality.OK and latest.value is not None,
                    power_now_w=power_now.value,
                    keep=compute_keep(
                        spec,
                        rt,
                        on_now=on_now,
                        on_at=on_at,
                        credit=credit,
                        power_unknown=power_unknown,
                        now=cycle.now,
                    ),
                    gate_open=gate_open,
                    gate_reason=gate_reason,
                    soc=snapshot.soc,
                    charge_power_w=self._main.battery_charge_power_w,
                    no_grace=no_grace,
                    committed=committed,
                    shared_sensor=spec.power_sensor in self._shared,
                    settled=settled,
                    frame_new=snapshot.frame_new,
                    next_reset=next_reset,
                    status_params=status_params,
                )
            )
        return contexts

    @staticmethod
    def _pools(snapshot: PowerSnapshot, contexts: Sequence[DeviceContext]) -> Pools:
        if snapshot.pool_w is None or snapshot.pool_fast_w is None:
            return Pools(0.0, 0.0, 0.0)
        keeps = sum(c.keep for c in contexts)
        # A device that left management after the frame closed is still credited in the frame's pools, but no
        # longer has a keep: its draw (still in the meter reading) is house load now, so its credit comes off.
        frame = snapshot.frame
        managed = {c.uid for c in contexts}
        gone = sum(w for uid, w in frame.credits.items() if uid not in managed) if frame else 0.0
        pool_fast = snapshot.pool_fast_w - gone
        return Pools(snapshot.pool_w - gone, pool_fast, pool_fast - keeps)

    def _settled(self, now: datetime, snapshot: PowerSnapshot) -> bool:
        """
        Surplus commands only once a meter frame newer than the last switch arrived (4.5), at most METER_SETTLE_MAX.

        Every polled balance input of that frame must have been reported after the switch too: with a fast grid meter
        and a slowly polled battery, a frame closed on the grid alone still holds the battery value from before the
        switch, which (a battery holding the grid at 0) shows the started device's draw as surplus a second time.
        On-change-only inputs are not waited for; they report only when their value changes.
        """
        last = self._state.last_switch_at
        if last is None or now >= last + METER_SETTLE_MAX:
            return True
        frame = snapshot.frame
        if frame is None or frame.as_of < last + METER_SETTLE:
            return False
        on_change = self._main.on_change_only
        return all(
            at is not None and at >= last + METER_SETTLE
            for entity_id, at in frame.reported.items()
            if entity_id not in on_change
        )

    def _apply_stop_now(self, cycle: _Cycle, contexts: Sequence[DeviceContext], result: CascadeResult) -> None:
        """Stop a device at once after a template error during its forced run (5.2)."""
        for ctx in contexts:
            if ctx.uid not in cycle.stop_now or ctx.is_on is not True or ctx.rt.in_flight:
                continue
            outcome = result.outcomes[ctx.uid]
            reason = Reason.GOAL_TEMPLATE_ERROR
            outcome.command = Command(ctx.uid, CommandKind.TURN_OFF, CommandClass.IMMEDIATE, None, reason)
            outcome.phase, outcome.reason = Phase.STOPPING, reason
            outcome.params = {"key": "goal templates"}

    # --- step 9: optimistic update ------------------------------------------------------------------------

    def _optimistic(self, now: datetime, cmd: Command) -> None:
        spec, rt = self._specs[cmd.uid], self._rt(cmd.uid)
        if cmd.kind not in SWITCH_KINDS:
            return
        timing = spec.timing
        hold = spec.variable.power_hold if spec.variable else timedelta(0)
        self._state.last_switch_at = now
        self._last_switch_uid = cmd.uid
        self._issued.add(cmd.uid)
        rt.last_command_at = now
        rt.last_command_kind = cmd.kind
        rt.activate_since = rt.deactivate_since = rt.standby_since = None
        if cmd.kind is CommandKind.TURN_ON:
            rt.commanded_on = True
            rt.in_flight = True
            rt.locked_until = lock_until(now, timing.min_on)
            rt.lock_reason = LockReason.MIN_ON if rt.locked_until else None
            rt.setpoint_w = cmd.power_w if cmd.power_w is not None else spec.nominal_w
            rt.power_locked_until = lock_until(now, hold)
        elif cmd.kind is CommandKind.TURN_OFF:
            rt.commanded_on = False
            rt.in_flight = True
            rt.locked_until = lock_until(now, timing.min_off)
            rt.lock_reason = LockReason.MIN_OFF if rt.locked_until else None
        elif cmd.power_w is not None:
            if cmd.power_w > variable_reference(spec, rt):
                rt.power_locked_until = lock_until(now, hold)
            rt.setpoint_w = cmd.power_w

    # --- step 10: explanations and decisions ----------------------------------------------------------------

    def _explain(
        self, cycle: _Cycle, contexts: Sequence[DeviceContext], result: CascadeResult
    ) -> dict[str, Explanation]:
        snapshot = cycle.snapshot
        assert snapshot is not None  # noqa: S101
        show_pools = snapshot.pool_w is not None
        explanations: dict[str, Explanation] = {}
        by_uid = {c.uid: c for c in contexts}
        for uid, spec in self._specs.items():
            policy = self._policy(cycle, uid)
            ctx = by_uid.get(uid)
            outcome = result.outcomes.get(uid) if ctx else None
            if ctx is None or outcome is None:
                explanation = Explanation(
                    phase=Phase.UNMANAGED,
                    reason=Reason.NOT_MANAGED,
                    params={},
                    until=None,
                    pool_w=None,
                    pool_fast_w=None,
                    free_w=None,
                    claim_w=0.0,
                    keep_w=0.0,
                    credit_w=0.0,
                    budget_w=None,
                    priority=policy.priority,
                    min_soc=policy.min_soc,
                    claimed_by=(),
                    displaced=(),
                )
            else:
                explanation = self._explanation(ctx, outcome, show_pools=show_pools)
            previous = self._explanations.get(uid)
            if previous is None or (previous.phase, previous.reason) != (explanation.phase, explanation.reason):
                self._decide(cycle, spec, "phase", explanation.reason, explanation.params, explanation=explanation)
            explanations[uid] = explanation
        self._explanations = dict(explanations)
        return explanations

    @staticmethod
    def _explanation(ctx: DeviceContext, outcome: Outcome, *, show_pools: bool) -> Explanation:
        params: dict[str, Any] = dict(outcome.params)
        if outcome.reason in (Reason.SURPLUS_INSUFFICIENT, Reason.FEEDING_BUDGET):
            params["claimed_by"] = format_claimed_by(outcome.claimed_by)
        position = outcome.position if show_pools else None
        displaced = outcome.displaced
        if ctx.rt.displaced_by is not None and ctx.displaced_name:
            displaced = (*displaced, ctx.displaced_name)
        return Explanation(
            phase=outcome.phase,
            reason=outcome.reason,
            params=params,
            until=outcome.until,
            pool_w=position.avail_s if position else None,
            pool_fast_w=position.avail_f if position else None,
            free_w=position.free_f if position else None,
            claim_w=outcome.claim,
            keep_w=ctx.keep,
            credit_w=ctx.credit,
            budget_w=outcome.budget,
            priority=ctx.policy.priority,
            min_soc=ctx.policy.min_soc,
            claimed_by=outcome.claimed_by,
            displaced=displaced,
        )

    def _displacement_decisions(self, cycle: _Cycle, result: CascadeResult) -> None:
        for uid, requester in result.new_displacements:
            spec, other = self._specs[uid], self._specs[requester]
            outcome = result.outcomes.get(requester)
            need = outcome.request.need_w if outcome and outcome.request else None
            self._decide(cycle, spec, "displacement", Reason.DISPLACED, {"name": other.name, "need": need})

    def _command_decision(self, cycle: _Cycle, cmd: Command, outcome: Outcome) -> None:
        spec = self._specs[cmd.uid]
        verb = COMMAND_VERBS.get(cmd.kind) or f"Power set to {format_watts(cmd.power_w or 0)} W"
        sentence = format_reason(cmd.reason, outcome.params, self._main.tz)
        if cmd.kind in (CommandKind.HOOK_START, CommandKind.HOOK_STOP):
            message = f"{verb}."
        elif sentence.startswith(verb):  # "Power set to 2,750 W (2,760 W available)." says it already
            message = sentence
        else:
            message = f"{verb}: {sentence}"
        context = self._context(cycle.snapshot, outcome, cmd.power_w)
        cycle.decisions.append(Decision(cycle.now, cmd.uid, spec.name, "command", cmd.reason, message, context))

    def _context(
        self, snapshot: PowerSnapshot | None, outcome: Outcome | None, power_w: float | None
    ) -> dict[str, float | str | None]:
        frame = snapshot.frame if snapshot else None
        position = outcome.position if outcome else None
        return {
            "grid_w": frame.grid_w if frame else None,
            "battery_w": frame.battery_w if frame else None,
            "soc": snapshot.soc if snapshot else None,
            "pool_w": position.avail_s if position else (snapshot.pool_w if snapshot else None),
            "claim_w": outcome.claim if outcome else None,
            "power_w": power_w,
        }

    def _decide(  # noqa: PLR0913
        self,
        cycle: _Cycle,
        spec: DeviceSpec,
        kind: DecisionKind,
        reason: Reason,
        params: Mapping[str, Any],
        *,
        explanation: Explanation | None = None,
    ) -> None:
        message = format_reason(reason, params, self._main.tz)
        snapshot = cycle.snapshot
        frame = snapshot.frame if snapshot else None
        context: dict[str, float | str | None] = {
            "grid_w": frame.grid_w if frame else None,
            "battery_w": frame.battery_w if frame else None,
            "soc": snapshot.soc if snapshot else None,
            "pool_w": explanation.pool_w if explanation else None,
            "claim_w": explanation.claim_w if explanation else None,
            "power_w": explanation.credit_w if explanation else None,
        }
        cycle.decisions.append(Decision(cycle.now, spec.uid, spec.name, kind, reason, message, context))

    # --- helpers ------------------------------------------------------------------------------------------

    def _rt(self, uid: str) -> DeviceRuntime:
        return self._state.devices.setdefault(uid, DeviceRuntime())

    @staticmethod
    def _observed(cycle: _Cycle, uid: str) -> Observed:
        return cycle.observed.get(uid, NO_OBSERVATION)

    @staticmethod
    def _policy(cycle: _Cycle, uid: str) -> PolicyValues:
        return cycle.policies.get(uid, DEFAULT_POLICY)

    def _next_reset(self) -> datetime:
        """Start of the next goal day (UTC)."""
        day = self._state.goal_day
        main = self._main
        if day is None:
            return datetime.now(UTC)  # pragma: no cover - only before the first step
        local = datetime.combine(day + timedelta(days=1), main.reset_time, tzinfo=main.tz)
        return local.astimezone(UTC)

    # --- feeds, manual control, services --------------------------------------------------------------------

    def feed(self, now: datetime, uid: str, draw: Reading | None, managed: bool, usable: bool) -> Feed | None:  # noqa: FBT001
        """Values for a self-regulating device's feed actions (4.8), or `None` if it is not fed now."""
        spec = self._specs.get(uid)
        if spec is None or spec.kind is not Kind.SELF_REGULATING or spec.selfreg is None:
            return None
        if not managed or not usable or not spec.selfreg.has_feed or self._state.data_status is DataStatus.STARTING:
            return None
        # A numeric, available reading is valid whatever its age: a power sensor that only reports changes keeps a
        # steady 0 W for hours. No feed only while the reading is missing, unavailable or not finite (4.8).
        if draw is None or draw.quality is not Quality.OK or draw.value is None or not _finite(draw.value):
            return None
        rt = self._rt(uid)
        rt.feed.last_feed_at = now
        budget = rt.feed.budget_w if _finite(rt.feed.budget_w) else 0.0
        draw_now = max(draw.value, 0.0)
        # production of the latest accepted frame (held in hold); in stopped there are no frame values (3.5)
        state = self._state
        frame = state.last_frame
        production = 0.0
        fresh = state.data_status in (DataStatus.OK, DataStatus.HOLD)
        if fresh and frame is not None and frame.production_w is not None and not state.production_untrusted:
            production = frame.production_w
        ppv = max(round(production), 0) if _finite(production) else 0
        return Feed(
            budget_w=budget,
            pgrid_w=float(round(draw_now - budget)),
            ppv_w=float(ppv),
            pakku_w=0.0,
            draw_w=draw_now,
        )

    def manual(self, now: datetime, uid: str, *, on: bool) -> Command | None:
        """
        Manual on/off from the Active switch: command at once with a manual lock (4.9).

        No command goes to an unmanaged device or to one whose controlled entity had no observation at the
        latest step (4.5).
        """
        spec = self._specs.get(uid)
        if spec is None or spec.kind is Kind.SELF_REGULATING or not self._managed.get(uid, False):
            return None
        if self._observed_on.get(uid) is None:
            return None
        rt = self._rt(uid)
        timing = spec.timing
        kind = CommandKind.TURN_ON if on else CommandKind.TURN_OFF
        power = variable_reference(spec, rt) if on and spec.kind is Kind.VARIABLE else None
        cmd = Command(uid, kind, CommandClass.IMMEDIATE, power, Reason.MANUAL)
        self._optimistic(now, cmd)
        until = override_lock_until(now, timing.external_override, timing.min_on if on else timing.min_off)
        rt.locked_until = until
        rt.lock_reason = LockReason.MANUAL if until else None
        if on:
            rt.no_grace = False  # switched on by hand: from here it is that person's run, not the forced run's rest
        params = {"state": "on" if on else "off", "until": iso(until)}
        message = f"{COMMAND_VERBS[kind]}: " + format_reason(Reason.MANUAL, params, self._main.tz)
        self._log.append(Decision(now, uid, spec.name, "command", Reason.MANUAL, message, {"power_w": power}))
        return cmd

    def command_result(self, uid: str, kind: CommandKind, *, ok: bool, at: datetime, error: str | None) -> None:
        """Record the result of an executed command; a failure clears in-flight and is logged."""
        spec = self._specs.get(uid)
        if spec is None or ok:
            return
        rt = self._rt(uid)
        params = {"kind": kind.value, "at": iso(at), "error": error}
        message = format_reason(Reason.COMMAND_FAILED, params, self._main.tz)
        self._log.append(Decision(at, uid, spec.name, "command_failed", Reason.COMMAND_FAILED, message, {}))
        if kind in (CommandKind.TURN_ON, CommandKind.TURN_OFF) and rt.last_command_kind is kind:
            # counted once: a call that times out together with COMMAND_TIMEOUT was already counted by the step
            pending = rt.in_flight
            self._command_did_not_happen(spec, rt, at)
            if pending:
                self._command_failed(rt, at, error)
            else:
                rt.command_error = error

    def setting_changed(self, now: datetime, uid: str, key: str, value: float, source: str) -> None:
        """Record a write to a number entity (priority, minimum SOC) with its source (6)."""
        spec = self._specs.get(uid)
        name = spec.name if spec else ""
        message = f"{key} set to {value:g} by {source}."
        self._log.append(Decision(now, uid, name, "setting_changed", Reason.MANUAL, message, {"value": value}))

    def set_managed(self, now: datetime, uid: str, managed: bool) -> None:  # noqa: ARG002, FBT001
        """Apply a Managed switch toggle: clears the start block (4.9); unmanaged devices are left alone."""
        rt = self._rt(uid)
        rt.start_blocked = False
        rt.refused_starts = 0
        self._command_succeeded(rt)  # the owner took the device back or handed it over: try again at once
        self._managed[uid] = managed
        if not managed:
            rt.displaced_by = None
            rt.in_flight = False

    def reset_runtime(self, uid: str, now: datetime) -> None:  # noqa: ARG002
        """Service `reset_device_runtime`: runtime 0, standby latch and start block cleared."""
        rt = self._rt(uid)
        rt.runtime_today = timedelta(0)
        rt.standby_latched = False
        rt.start_blocked = False
        rt.refused_starts = 0

    def reset_goal(self, uid: str, now: datetime) -> None:  # noqa: ARG002
        """
        Service `reset_goal`: goal idle, forcing reopened, forced runtime 0.

        A running forced run is not cut off (no no-grace): a goal that is still needed is forced again within two
        cycles, and stopping the device in between would only toggle its relay.
        """
        self._rt(uid).goal = GoalRuntime()

    # --- persistence ----------------------------------------------------------------------------------------

    def export_state(self) -> dict[str, Any]:
        """JSON-safe persisted subset (section 8)."""
        return state_io.export_state(self._state)

    @staticmethod
    def import_state(
        data: Mapping[str, Any], devices: Sequence[DeviceSpec], now: datetime, main: MainSpec
    ) -> EngineState:
        """Restore a persisted state (section 8 restore rules)."""
        return state_io.import_state(data, devices, now, main)


def _finite(value: float) -> bool:
    return math.isfinite(value)
