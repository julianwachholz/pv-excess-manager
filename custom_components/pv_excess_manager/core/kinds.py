"""
Per-kind handlers (4.6-4.8): one function per row group of the decision tables.

A handler receives a `DeviceContext` and the pools at its cascade position and returns an `Outcome` (phase,
reason, claim, growth, an optional command candidate and an optional displacement request). Handlers update the
device's timers in the runtime; locks and command bookkeeping are updated by the engine for issued commands.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .allocation import (
    DISPLACEMENT_LOCKS,
    EPSILON,
    DeviceContext,
    Outcome,
    Plan,
    Pools,
    Request,
    command,
    guard_passes,
    level,
    step_down_target,
    variable_reference,
)
from .models import (
    DISPLACE_MIN_W,
    DRAWING_THRESHOLD_W,
    SATURATION_MARGIN_W,
    SATURATION_RELEASE,
    STANDBY_CONFIRM,
    CommandClass,
    CommandKind,
    DataStatus,
    GoalPhase,
    Kind,
    LockReason,
    Phase,
    Reason,
    SurplusUse,
)
from .timers import (
    can_start_within_delay,
    debounce,
    due_at,
    elapsed,
    is_locked,
    remaining,
    run_timer,
    timer_done,
)

USABLE_TEMPLATE = "check_usable_template"

LOCK_REASONS: dict[LockReason, Reason] = {
    LockReason.MIN_ON: Reason.MIN_ON_TIME,
    LockReason.MIN_OFF: Reason.MIN_OFF_TIME,
    LockReason.EXTERNAL: Reason.SWITCHED_EXTERNALLY,
    LockReason.MANUAL: Reason.MANUAL,
}

IMMEDIATE = CommandClass.IMMEDIATE
SURPLUS = CommandClass.SURPLUS


def iso(value: datetime | None) -> str | None:
    """ISO string of a datetime for explanation parameters."""
    return value.isoformat() if value is not None else None


# --- shared outcomes -------------------------------------------------------------------------------------------


def _status_outcome(ctx: DeviceContext, phase: Phase, claim: float = 0.0) -> Outcome:
    """Outcome while the data status pauses surplus decisions."""
    if ctx.status is DataStatus.STARTING:
        return Outcome(phase, Reason.DATA_STARTING, claim=claim)
    if ctx.status is DataStatus.HOLD:
        return Outcome(phase, Reason.DATA_HOLD, {"problems": ctx.status_params.get("problems")}, claim=claim)
    return Outcome(phase, Reason.DATA_STOPPED, {"since": ctx.status_params.get("since")}, claim=claim)


def _unusable(ctx: DeviceContext, phase: Phase = Phase.BLOCKED, **kwargs: Any) -> Outcome:
    if USABLE_TEMPLATE in ctx.policy.errors:
        params = {"key": USABLE_TEMPLATE, "fallback": "not usable"}
        return Outcome(phase, Reason.TEMPLATE_ERROR, params, **kwargs)
    return Outcome(phase, Reason.NOT_USABLE, **kwargs)


def _lock_outcome(ctx: DeviceContext, *, on: bool, claim: float, growth: float = 0.0, short: bool = False) -> Outcome:
    """Explain a locked device: min-on / min-off / external / manual."""
    rt = ctx.rt
    default = Reason.MIN_ON_TIME if on else Reason.MIN_OFF_TIME
    reason = LOCK_REASONS.get(rt.lock_reason, default) if rt.lock_reason is not None else default
    if reason in (Reason.MIN_ON_TIME, Reason.MIN_OFF_TIME):
        reason = default
    params: dict[str, Any] = {"until": iso(rt.locked_until)}
    if reason is Reason.MIN_ON_TIME:
        params["short"] = short
    if reason in (Reason.SWITCHED_EXTERNALLY, Reason.MANUAL):
        params["state"] = "on" if on else "off"
        params["at"] = iso(rt.on_since if on else rt.off_since)
    phase = Phase.LOCKED_ON if on else Phase.LOCKED_OFF
    return Outcome(phase, reason, params, until=rt.locked_until, claim=claim, growth=growth)


def _goal_forced_params(ctx: DeviceContext) -> dict[str, Any]:
    goal, spec = ctx.rt.goal, ctx.spec.goal
    return {
        "since": iso(goal.since),
        "forced": goal.forced_runtime.total_seconds(),
        "max_forced": spec.max_forced.total_seconds() if spec else None,
        "carried": goal.carried_over,
    }


def _unavailable(ctx: DeviceContext) -> Outcome:
    """
    No observation (off table row 1): no command, no reservation, but the device claims its keep.

    A device last seen on is credited from its last on sample, so its draw is inside the pools; claiming 0 would
    hand that draw to lower devices while the house imports it (4.3: a running device claims its keep). A device
    last seen off keeps 0.
    """
    return Outcome(Phase.DEVICE_UNAVAILABLE, Reason.ENTITY_UNAVAILABLE, {"entity": ctx.spec.entity_id}, claim=ctx.keep)


def _in_flight(ctx: DeviceContext) -> Outcome:
    """
    Explain a command on its way: the phase shows what is observed until it lands (`starting`/`stopping`).

    A TURN_OFF that the device ignores must not show `off` while the load keeps drawing.
    """
    rt = ctx.rt
    kind = rt.last_command_kind.value if rt.last_command_kind else None
    if rt.commanded_on:
        phase = Phase.STARTING if ctx.is_on is False else Phase.ON
    else:
        phase = Phase.STOPPING if ctx.is_on is True else Phase.OFF
    return Outcome(phase, Reason.COMMAND_IN_FLIGHT, {"kind": kind, "at": iso(rt.last_command_at)}, claim=ctx.keep)


def _retry_wait(ctx: DeviceContext) -> Outcome:
    """Explain a failed TURN_ON/TURN_OFF: no command to the device until the backoff ends (`error`)."""
    rt = ctx.rt
    kind = rt.last_command_kind.value if rt.last_command_kind else None
    params = {"kind": kind, "at": iso(rt.last_command_at), "error": rt.command_error}
    return Outcome(Phase.ERROR, Reason.COMMAND_FAILED, params, until=rt.retry_at, claim=ctx.keep)


def _reset_activation(ctx: DeviceContext) -> None:
    if not ctx.frozen:
        ctx.rt.activate_since = None


def _goal_forced(ctx: DeviceContext) -> bool:
    return ctx.spec.goal is not None and ctx.rt.goal.phase is GoalPhase.FORCED


def _while_pending_blocks(ctx: DeviceContext) -> Reason | None:
    """Goal with `surplus_use = while_pending` outside a pending goal (4.6 off row 7, on row 1)."""
    goal = ctx.spec.goal
    if goal is None or goal.surplus_use is not SurplusUse.WHILE_PENDING:
        return None
    phase = ctx.rt.goal.phase
    if phase in (GoalPhase.PENDING, GoalPhase.FORCED):
        return None
    return Reason.GOAL_IDLE if phase is GoalPhase.IDLE else Reason.GOAL_DONE


def _max_runtime_reached(ctx: DeviceContext) -> bool:
    limit = ctx.spec.max_daily_runtime
    return limit is not None and ctx.rt.runtime_today >= limit


def _max_params(ctx: DeviceContext) -> dict[str, Any]:
    limit = ctx.spec.max_daily_runtime
    return {"max": limit.total_seconds() if limit else None}


# --- basic and variable: off ---------------------------------------------------------------------------------


def _off_blocked(ctx: DeviceContext) -> Outcome | None:
    """Rows 4-7 of the off table: blocked devices reserve nothing."""
    rt = ctx.rt
    reset = iso(ctx.next_reset)
    outcome: Outcome | None = None
    if _max_runtime_reached(ctx):
        outcome = Outcome(Phase.BLOCKED, Reason.MAX_RUNTIME_REACHED, _max_params(ctx))
    elif rt.standby_latched:
        params = {"power": rt.last_power_w, "standby": ctx.spec.standby_w, "reset": reset}
        outcome = Outcome(Phase.BLOCKED, Reason.STANDBY_LATCHED, params)
    elif rt.start_blocked:
        outcome = Outcome(Phase.BLOCKED, Reason.START_BLOCKED, {"count": rt.refused_starts, "reset": reset})
    elif (reason := _while_pending_blocks(ctx)) is not None:
        outcome = Outcome(Phase.BLOCKED, reason, {"at": iso(rt.goal.since)} if reason is Reason.GOAL_DONE else {})
    if outcome is not None:
        _reset_activation(ctx)
    return outcome


def _forced_start(ctx: DeviceContext) -> Outcome:
    """Off table row 3: a goal that wants forcing starts the device at once (after min-off)."""
    rt = ctx.rt
    rt.standby_latched = False
    nominal = ctx.spec.nominal_w
    if is_locked(rt.locked_until, ctx.now):
        return _lock_outcome(ctx, on=False, claim=0.0)
    power = nominal if ctx.spec.kind is Kind.VARIABLE else None
    cmd = command(ctx.uid, CommandKind.TURN_ON, IMMEDIATE, Reason.GOAL_FORCED, power)
    growth = max(0.0, nominal - ctx.keep)
    return Outcome(
        Phase.FORCED, Reason.GOAL_FORCED, _goal_forced_params(ctx), claim=nominal, growth=growth, command=cmd
    )


def _off_early(ctx: DeviceContext) -> Outcome | None:
    """Off table rows 2-9: unusable, goal forcing, blocked, data hold and stopped."""
    if not ctx.policy.usable:
        _reset_activation(ctx)
        return _unusable(ctx)
    if _goal_forced(ctx):
        return _forced_start(ctx)
    blocked = _off_blocked(ctx)
    if blocked is not None:
        return blocked
    if ctx.status is DataStatus.STOPPED:
        ctx.rt.activate_since = None
    if ctx.frozen or ctx.status is DataStatus.STOPPED:
        return _status_outcome(ctx, Phase.OFF)
    return None


def _off(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Off table (4.6) for basic and variable devices."""
    early = _off_early(ctx)
    if early is not None:
        return early
    if not ctx.gate_open:  # row 10
        if ctx.charge_power_w is None:
            ctx.rt.activate_since = None
            return _gate_blocked(ctx)
        pools = pools.reduced(ctx.charge_power_w)
    return _start_window(ctx, pools)


def _gate_blocked(ctx: DeviceContext) -> Outcome:
    reason = ctx.gate_reason or Reason.BATTERY_BELOW_MIN
    params: dict[str, Any] = {"min_soc": ctx.policy.min_soc}
    if reason is Reason.BATTERY_BELOW_MIN:
        params["soc"] = ctx.soc
        params["source"] = "template" if ctx.policy.min_soc_from_template else "number"
    return Outcome(Phase.BLOCKED, reason, params)


def _start_power(ctx: DeviceContext, pools: Pools) -> float:
    """
    Power of a surplus start: basic nominal; variable `level(min(avail_s, avail_f, keep + max(free_f, 0)))`.

    The start's growth is `power - keep` (4.3), so like an increase (4.7) it may use the device's own keep (a
    device switched off after the frame, whose draw is still in the reading) plus the free power. `_start_window`
    only gets here when `keep + free_f` covers `nominal_w`, so a TURN_ON never carries less than the minimum.
    """
    if ctx.spec.kind is not Kind.VARIABLE:
        return ctx.spec.nominal_w
    return level(min(pools.avail_s, pools.avail_f, ctx.keep + max(pools.free_f, 0.0)), ctx.spec)


@dataclass(frozen=True, slots=True)
class _Start:
    """Reservation of an off device in its start window."""

    claim: float
    growth: float
    plan: Plan | None  # lower devices that would give way
    missing: float  # power still used by lower devices
    usable: float  # growth the device would use once they are freed (displacement guard)


def _usable_start_growth(ctx: DeviceContext, pools: Pools) -> float:
    """
    Return what an off device would take once the displaced devices are freed (4.4 step 3).

    Basic: `nominal_w`; variable: the level the cascade gives it, `level(min(avail_s, avail_f))`, the same
    measure a running variable device uses for a larger level (4.7).
    """
    if ctx.spec.kind is not Kind.VARIABLE:
        return ctx.spec.nominal_w
    return level(min(pools.avail_s, pools.avail_f), ctx.spec)


def _start_window(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Off table rows 11-12: activation timer, reservation and the displacement guard."""
    rt, spec, now = ctx.rt, ctx.spec, ctx.now
    need = spec.nominal_w
    if pools.avail_s + EPSILON < need:
        rt.activate_since = None
        return Outcome(Phase.OFF, Reason.SURPLUS_INSUFFICIENT, {"pool": pools.avail_s, "need": need})

    rt.activate_since = run_timer(rt.activate_since, now, condition=True)
    plan: Plan | None = None
    missing = max(0.0, need - ctx.keep) - max(pools.free_f, 0.0)  # growth not covered by free power (4.4)
    usable = _usable_start_growth(ctx, pools)
    if missing > EPSILON:
        plan = ctx.plan(missing)
        if plan is None and pools.avail_f + EPSILON >= need:
            # the frame confirms the power, but lower devices use it and together cannot free enough: no
            # displacement, the device is insufficient and claims 0 (4.3, 4.4 step 2), also during its delay
            if is_locked(rt.locked_until, now):
                return _lock_outcome(ctx, on=False, claim=0.0)
            params = {"pool": max(pools.free_f, 0.0), "need": need}
            return Outcome(Phase.OFF, Reason.SURPLUS_INSUFFICIENT, params)
        if plan is not None and not guard_passes(usable, plan):
            params = {"need": missing, "names": ", ".join(plan.names), "claim": plan.keep_w, "growth": usable}
            return Outcome(Phase.OFF, Reason.NOT_DISPLACING, params, displaced=plan.names)
    startable = can_start_within_delay(
        rt.locked_until, now, spec.timing.activate_delay, elapsed(rt.activate_since, now)
    )
    claim = need if startable else 0.0
    return _start_due(ctx, pools, _Start(claim, max(0.0, claim - ctx.keep), plan, missing, usable))


def _start_due(ctx: DeviceContext, pools: Pools, start: _Start) -> Outcome:
    """Off table row 11: lock, activation delay, frame confirmation, displacement, then the surplus start."""
    rt, spec, now = ctx.rt, ctx.spec, ctx.now
    need, delay = spec.nominal_w, spec.timing.activate_delay
    claim, growth = start.claim, start.growth
    if is_locked(rt.locked_until, now):
        return _lock_outcome(ctx, on=False, claim=claim, growth=growth)
    if not timer_done(rt.activate_since, now, delay):
        params = {"remaining": remaining(rt.activate_since, now, delay).total_seconds(), "pool": pools.avail_s}
        params["need"] = need
        until = due_at(rt.activate_since, delay)
        return Outcome(
            Phase.STARTING, Reason.WAITING_ACTIVATION_DELAY, params, until=until, claim=claim, growth=growth
        )
    if pools.avail_f + EPSILON < need:
        params = {"pool": pools.avail_s, "pool_fast": pools.avail_f}
        return Outcome(Phase.STARTING, Reason.SURPLUS_NOT_CONFIRMED, params, claim=claim, growth=growth)
    if start.missing > EPSILON:
        return _start_displacing(ctx, start)
    power = _start_power(ctx, pools)
    power_w = power if spec.kind is Kind.VARIABLE else None
    cmd = command(ctx.uid, CommandKind.TURN_ON, SURPLUS, Reason.SURPLUS_SUFFICIENT, power_w)
    params = {"pool": pools.avail_s, "claim": power}
    growth = max(0.0, power - ctx.keep)
    return Outcome(Phase.STARTING, Reason.SURPLUS_SUFFICIENT, params, claim=power, growth=growth, command=cmd)


def _start_displacing(ctx: DeviceContext, start: _Start) -> Outcome:
    """Ask lower devices that still use the confirmed power to give way (4.4)."""
    plan = start.plan
    assert plan is not None  # noqa: S101 - `_start_window` returned early: confirmed power, nothing can give way
    params = {"names": ", ".join(plan.names), "need": start.missing}
    return Outcome(
        Phase.STARTING,
        Reason.WAITING_FOR_DISPLACED,
        params,
        claim=start.claim,
        growth=start.growth,
        request=Request(plan, start.missing, start.usable),
        displaced=plan.names,
    )


# --- basic and variable: on ----------------------------------------------------------------------------------


def _holding_lock(ctx: DeviceContext) -> bool:
    """Tell whether a min-on / external / manual lock still holds (not under no-grace)."""
    rt = ctx.rt
    locked = rt.lock_reason in DISPLACEMENT_LOCKS and is_locked(rt.locked_until, ctx.now)
    return locked and not ctx.no_grace


def _stop_reason(ctx: DeviceContext) -> Reason | None:
    """On table row 1: not usable, max runtime, or a `while_pending` goal that is not pending."""
    if not ctx.policy.usable:
        return Reason.TEMPLATE_ERROR if USABLE_TEMPLATE in ctx.policy.errors else Reason.NOT_USABLE
    if _max_runtime_reached(ctx):
        return Reason.MAX_RUNTIME_REACHED
    return _while_pending_blocks(ctx)


def _stop_now(ctx: DeviceContext, reason: Reason, params: dict[str, Any] | None = None) -> Outcome:
    cmd = command(ctx.uid, CommandKind.TURN_OFF, IMMEDIATE, reason)
    return Outcome(Phase.STOPPING, reason, params or {}, claim=ctx.keep, command=cmd, decrease=True)


def _standby(ctx: DeviceContext) -> Outcome | None:
    """On table row 2: standby detection after the ramp grace, never on shared sensors."""
    rt, spec, now = ctx.rt, ctx.spec, ctx.now
    measured = (
        spec.power_sensor is not None
        and not ctx.shared_sensor
        and ctx.status in (DataStatus.OK, DataStatus.HOLD)
        and not ctx.power_unknown
        and not ctx.power_held
    )
    ramped = rt.on_since is not None and now - rt.on_since >= spec.timing.ramp_grace
    condition = spec.standby_w > 0 and measured and ramped and ctx.credit < spec.standby_w
    rt.standby_since = run_timer(rt.standby_since, now, condition, frozen=ctx.frozen)
    locked = rt.lock_reason in DISPLACEMENT_LOCKS and is_locked(rt.locked_until, now)
    if not timer_done(rt.standby_since, now, STANDBY_CONFIRM, frozen=ctx.frozen) or locked:
        return None
    rt.standby_latched = True
    params = {"power": ctx.credit, "standby": spec.standby_w, "reset": iso(ctx.next_reset)}
    return _stop_now(ctx, Reason.STANDBY_LATCHED, params)


def _row1_params(ctx: DeviceContext, reason: Reason) -> dict[str, Any]:
    if reason is Reason.MAX_RUNTIME_REACHED:
        return _max_params(ctx)
    if reason is Reason.TEMPLATE_ERROR:
        return {"key": USABLE_TEMPLATE, "fallback": "not usable"}
    if reason is Reason.GOAL_DONE:
        return {"at": iso(ctx.rt.goal.since), "stopped": True}
    return {}


def _on_early(ctx: DeviceContext) -> Outcome | None:
    """On table rows 1-3."""
    reason = _stop_reason(ctx)
    if reason is not None:
        if _holding_lock(ctx):
            return _lock_outcome(ctx, on=True, claim=ctx.keep, short=True)
        return _stop_now(ctx, reason, _row1_params(ctx, reason))
    standby = _standby(ctx)
    if standby is not None:
        return standby
    if ctx.frozen:
        return _status_outcome(ctx, Phase.ON, claim=ctx.keep)
    return None


def _displaced(ctx: DeviceContext) -> Outcome:
    """On table row 4: give way to a higher-priority device (surplus, no deactivation delay)."""
    params = {"name": ctx.displaced_name, "need": ctx.displace_share}
    if ctx.spec.kind is Kind.VARIABLE:
        target = step_down_target(ctx.spec, ctx.rt, ctx.displace_share)
        if target > 0:
            cmd = command(ctx.uid, CommandKind.SET_POWER, SURPLUS, Reason.DISPLACED, target)
            return Outcome(Phase.ON, Reason.DISPLACED, params, claim=ctx.keep, command=cmd, decrease=True)
    cmd = command(ctx.uid, CommandKind.TURN_OFF, SURPLUS, Reason.DISPLACED)
    return Outcome(Phase.STOPPING, Reason.DISPLACED, params, claim=ctx.keep, command=cmd, decrease=True)


def _on_cover(ctx: DeviceContext, pools: Pools) -> Outcome:
    """
    On table rows 5-7: covered, no-grace, deactivation delay.

    A device under no-grace has no locks and no deactivation delay, so it is judged by what the meter shows it
    draw (its frame credit), not by its ramp reservation: it may stay on while the smoothed pool or the latest frame
    covers that draw and is switched off at once when neither does, i.e. when it really runs on the grid (5.3).
    Against the reservation a heat pump that has not ramped up yet (0 W drawn, nominal reserved) would be stopped
    within a minute of a surplus start whenever the pool sits a few watts below its nominal power.
    """
    rt, now, claim = ctx.rt, ctx.now, ctx.keep
    cover = min(claim, ctx.credit) if ctx.no_grace else claim
    covered = pools.avail_s + EPSILON >= cover
    if ctx.no_grace and not covered:
        # Stopping at once is the action here, so the smoothed pool alone must not decide it: a frame read just
        # after the start (the draw already in the grid reading, not yet in the device's power sample) stays in it
        # for a minute after later frames show the draw covered. Off only when the latest frame agrees.
        covered = pools.avail_f + EPSILON >= cover
    if ctx.status is not DataStatus.STOPPED and covered:
        rt.deactivate_since = None
        return Outcome(Phase.ON, Reason.SURPLUS_SUFFICIENT, {"pool": pools.avail_s, "claim": claim}, claim=claim)
    if ctx.no_grace:
        return _no_grace_stop(ctx)
    rt.deactivate_since = run_timer(rt.deactivate_since, now, condition=True)
    if _holding_lock(ctx):
        return _lock_outcome(ctx, on=True, claim=claim, short=True)
    delay = ctx.spec.timing.deactivate_delay
    if timer_done(rt.deactivate_since, now, delay):
        cmd = command(ctx.uid, CommandKind.TURN_OFF, SURPLUS, Reason.SURPLUS_INSUFFICIENT)
        params = {"pool": pools.avail_s, "need": _need(ctx, claim)}
        return Outcome(Phase.STOPPING, Reason.SURPLUS_INSUFFICIENT, params, claim=claim, command=cmd, decrease=True)
    params = {"remaining": remaining(rt.deactivate_since, now, delay).total_seconds(), "pool": pools.avail_s}
    params["claim"] = claim
    until = due_at(rt.deactivate_since, delay)
    return Outcome(Phase.STOPPING, Reason.WAITING_DEACTIVATION_DELAY, params, until=until, claim=claim)


def _need(ctx: DeviceContext, claim: float) -> float:
    """Return what a running device needs to stay on (explanation): its claim, else what it draws when on."""
    if claim > EPSILON:
        return claim
    return variable_reference(ctx.spec, ctx.rt) if ctx.spec.kind is Kind.VARIABLE else ctx.spec.nominal_w


def _no_grace_stop(ctx: DeviceContext) -> Outcome:
    """
    Stop a device under no-grace that surplus no longer covers (5.3), with the reason it is under no-grace.

    Goal done: `goal_done`; goal failed (maximum forced runtime, template error): `goal_failed`; a paused forced run
    (force condition false, window over, carried run ended): the goal is still needed, so `goal_pending`.
    """
    goal = ctx.rt.goal
    if ctx.spec.goal is not None and goal.phase is GoalPhase.FAILED:
        return _stop_now(ctx, Reason.GOAL_FAILED, {"detail": "the forced run ended; switched off without surplus"})
    if ctx.spec.goal is not None and goal.phase is GoalPhase.PENDING and ctx.policy.done is not True:
        return _stop_now(ctx, Reason.GOAL_PENDING, {"since": iso(goal.since)})
    return _stop_now(ctx, Reason.GOAL_DONE, {"at": iso(goal.since), "stopped": True})


def _forced_on(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Keep a goal-forced device on (committed); a variable one may rise with surplus (4.7)."""
    ctx.rt.deactivate_since = None
    outcome = Outcome(Phase.FORCED, Reason.GOAL_FORCED, _goal_forced_params(ctx), claim=ctx.keep)
    if ctx.spec.kind is Kind.VARIABLE and not ctx.frozen:
        adjust = _variable_adjust(ctx, pools, forced=True)
        if adjust.command is not None:
            outcome.command = adjust.command
            outcome.growth = adjust.growth
            outcome.decrease = adjust.decrease
        outcome.may_grow = adjust.may_grow
    return outcome


def _on(ctx: DeviceContext, pools: Pools) -> Outcome:
    """On table (4.6); variable devices continue with steps (4.7)."""
    if _goal_forced(ctx):
        return _forced_on(ctx, pools)
    early = _on_early(ctx)
    if early is not None:
        return early
    if ctx.rt.displaced_by is not None:
        return _displaced(ctx)
    if ctx.spec.kind is Kind.VARIABLE:
        return _variable_adjust(ctx, pools)
    return _on_cover(ctx, pools)


def _set_power(ctx: DeviceContext, target: float, pools: Pools, *, decrease: bool) -> Outcome:
    cmd = command(ctx.uid, CommandKind.SET_POWER, SURPLUS, Reason.POWER_CHANGED, target)
    growth = 0.0 if decrease else max(0.0, target - variable_reference(ctx.spec, ctx.rt))
    params = {"setpoint": target, "pool": pools.avail_s}
    return Outcome(
        Phase.ON, Reason.POWER_CHANGED, params, claim=ctx.keep, growth=growth, command=cmd, decrease=decrease
    )


def _variable_down(ctx: DeviceContext, pools: Pools, *, forced: bool) -> Outcome | None:
    """
    Step down when the smoothed pool no longer covers the setpoint (decreases ignore the power hold).

    `cur` is the device's reference level: its setpoint, or its minimum level when the setpoint is unknown (a
    device switched on outside the integration or adopted while on, without a readable power entity). So a
    device whose `level(avail_s)` is 0 always reaches the basic stop path (4.6 on rows 5-7).
    """
    spec, cur = ctx.spec, variable_reference(ctx.spec, ctx.rt)
    step = spec.variable.step_w if spec.variable else 0.0
    down = 0.0 if ctx.status is DataStatus.STOPPED else level(pools.avail_s, spec)
    if down >= cur - step / 2:
        return None
    if forced or down == 0.0:  # a forced run never goes below the minimum level
        target = max(down, spec.nominal_w)
        if cur > target + step / 2:
            return _set_power(ctx, target, pools, decrease=True)
        return None if forced else _on_cover(ctx, pools)
    return _set_power(ctx, down, pools, decrease=True)


def _variable_adjust(ctx: DeviceContext, pools: Pools, *, forced: bool = False) -> Outcome:
    """Variable on (4.7): decreases, power-held increases, displacement for a larger level."""
    rt, spec = ctx.rt, ctx.spec
    variable = spec.variable
    assert variable is not None  # noqa: S101
    cur, step = variable_reference(spec, rt), variable.step_w
    down = _variable_down(ctx, pools, forced=forced)
    if down is not None:
        return down
    rt.deactivate_since = None
    if ctx.defer_growth:  # committed: claim = keep here, the increase is decided at its priority position
        params = {"pool": pools.avail_s, "claim": ctx.keep}
        return Outcome(Phase.ON, Reason.SURPLUS_SUFFICIENT, params, claim=ctx.keep, may_grow=True)
    up = _variable_up(ctx, pools)
    if up is not None:
        return up
    want = level(min(pools.avail_s, pools.avail_f), spec)
    if ctx.gate_open and want >= cur + step - EPSILON:
        larger = _variable_larger(ctx, pools, cur, want)
        if larger is not None:
            return larger
    return Outcome(Phase.ON, Reason.SURPLUS_SUFFICIENT, {"pool": pools.avail_s, "claim": ctx.keep}, claim=ctx.keep)


def _variable_up(ctx: DeviceContext, pools: Pools) -> Outcome | None:
    """
    Increase of a running variable device (4.7): a power-held candidate, a SET_POWER up, or `None`.

    `up_cap = min(avail_s, avail_f, cur + max(free_f, 0))`, with the device's own keep inside `avail_*`.
    """
    rt, spec = ctx.rt, ctx.spec
    variable = spec.variable
    assert variable is not None  # noqa: S101
    cur = variable_reference(spec, rt)
    up_cap = min(pools.avail_s, pools.avail_f, cur + max(pools.free_f, 0.0))
    if not ctx.gate_open:
        bypass = 0.0 if ctx.charge_power_w is None else max(0.0, pools.free_f - ctx.charge_power_w)
        up_cap = min(up_cap, cur + bypass)
    up = level(up_cap, spec)
    if up < cur + variable.step_w - EPSILON:
        return None
    if is_locked(rt.power_locked_until, ctx.now):
        params = {"setpoint": cur, "until": iso(rt.power_locked_until)}
        return Outcome(Phase.ON, Reason.POWER_HOLD, params, until=rt.power_locked_until, claim=ctx.keep)
    return _set_power(ctx, up, pools, decrease=False)


def grow(ctx: DeviceContext, outcome: Outcome, pools: Pools) -> None:
    """
    Deferred increase of a committed variable device at its priority position (4.4, 4.7).

    `pools` are the pools left after every higher-priority device, with the device's own keep back inside them.
    A goal-forced device stays `forced` and only takes the command; others show the increase or the power hold.
    No displacement: a committed device holds its keep and asks nobody to give way.
    """
    up = _variable_up(ctx, pools)
    if up is None:
        return
    outcome.position = pools
    if up.command is not None:
        outcome.command, outcome.growth, outcome.decrease = up.command, up.growth, False
    if not _goal_forced(ctx):
        outcome.phase, outcome.reason, outcome.params, outcome.until = up.phase, up.reason, up.params, up.until


def _variable_larger(ctx: DeviceContext, pools: Pools, cur: float, want: float) -> Outcome | None:
    """
    Decide a larger level the cascade gives but free power does not cover: displacement request (4.4, 4.7).

    Return `None` when there is nothing to report (the device stays on with `surplus_sufficient`).
    """
    wanted = want - cur
    missing = wanted - max(pools.free_f, 0.0)
    if missing <= EPSILON:
        return None
    plan = ctx.plan(missing)
    if plan is None:
        # lower devices use the power and together cannot free enough: no displacement (4.4 step 2). A device that
        # already draws more than its reference level (unknown setpoint) is not short of anything.
        reachable = max(cur, ctx.keep) + max(pools.free_f, 0.0)
        if want <= reachable + EPSILON:
            return None
        return Outcome(Phase.ON, Reason.SURPLUS_INSUFFICIENT, {"pool": reachable, "need": want}, claim=ctx.keep)
    names = ", ".join(plan.names)
    if not guard_passes(wanted, plan):
        params = {"need": missing, "names": names, "claim": plan.keep_w, "growth": wanted}
        return Outcome(Phase.ON, Reason.NOT_DISPLACING, params, claim=ctx.keep, displaced=plan.names)
    params = {"names": names, "need": missing}
    request = Request(plan, missing, wanted)
    return Outcome(
        Phase.ON, Reason.WAITING_FOR_DISPLACED, params, claim=ctx.keep, request=request, displaced=plan.names
    )


def decide_basic(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Decide a basic (on/off) device (4.6)."""
    if ctx.is_on is None:
        return _unavailable(ctx)
    if ctx.rt.in_flight:
        return _in_flight(ctx)
    if is_locked(ctx.rt.retry_at, ctx.now):
        return _retry_wait(ctx)
    if ctx.on_now:
        return _on(ctx, pools)
    return _off(ctx, pools)


def decide_variable(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Decide a variable-power device (4.7): the basic tables with power steps."""
    return decide_basic(ctx, pools)


# --- self-regulating -----------------------------------------------------------------------------------------


def _selfreg_flags(ctx: DeviceContext) -> Outcome | None:
    """Charging debounce and hooks (always tracked, 4.8); returns a hook command if one is due."""
    spec, rt, now = ctx.spec, ctx.rt, ctx.now
    selfreg = spec.selfreg
    assert selfreg is not None  # noqa: S101
    feed = rt.feed
    usable = ctx.policy.usable
    if feed.last_usable is False and usable:
        feed.accepting = True
        feed.saturated = False
        feed.saturation_since = None
        feed.saturated_draw_w = None
    feed.last_usable = usable
    was = feed.charging
    if not usable:
        feed.charging, feed.charge_pending_since = False, None
    else:
        drawing_now = ctx.power_now_w is not None and ctx.power_now_w >= DRAWING_THRESHOLD_W
        delays = (selfreg.hook_start_delay, selfreg.hook_stop_delay)
        feed.charging, feed.charge_pending_since = debounce(
            feed.charging, feed.charge_pending_since, now, drawing_now, delays
        )
    if feed.charging == was or not selfreg.has_hooks:
        return None
    kind = CommandKind.HOOK_START if feed.charging else CommandKind.HOOK_STOP
    return Outcome(
        Phase.FEEDING, Reason.FEEDING_BUDGET, command=command(ctx.uid, kind, IMMEDIATE, Reason.FEEDING_BUDGET)
    )


def _entitled(ctx: DeviceContext, avail: float, draw: float, *, eligible: bool) -> float:
    """
    Return what priority gives the device out of `avail` (4.8): `avail_f`, or `avail_s` for the confirmation.

    Battery gate closed: no growth. A device that is drawing holds `max(draw, previous budget)`, not its measured
    draw: a charger that draws a little less than the level it sets (efficiency, voltage, whole amperes, a negative
    grid target) would otherwise get a lower budget every frame until it stops. A device that is not drawing gets
    no more than its draw, so it does not start while the gate is closed.
    """
    selfreg = ctx.spec.selfreg
    assert selfreg is not None  # noqa: S101
    if not eligible or ctx.status not in (DataStatus.OK, DataStatus.HOLD):
        return 0.0
    entitled = avail
    if not ctx.gate_open:
        held = max(draw, ctx.rt.feed.budget_w) if draw >= DRAWING_THRESHOLD_W else draw
        if ctx.charge_power_w is not None:
            entitled = max(min(held, entitled), entitled - ctx.charge_power_w)
        else:
            entitled = min(held, entitled)
    return min(max(entitled, 0.0), selfreg.max_w)


def _accepting_and_saturation(ctx: DeviceContext, draw: float, handed: float) -> None:
    """Advance the accepting (idle release) and saturation state machines (4.8)."""
    spec, rt, now = ctx.spec, ctx.rt, ctx.now
    feed = rt.feed
    selfreg = spec.selfreg
    assert selfreg is not None  # noqa: S101
    drawing = draw >= DRAWING_THRESHOLD_W
    if drawing:
        feed.accepting = True
        feed.idle_since = None
    else:
        idle = handed + EPSILON >= spec.nominal_w
        feed.idle_since = run_timer(feed.idle_since, now, idle, frozen=ctx.frozen)
        if timer_done(feed.idle_since, now, selfreg.idle_release, frozen=ctx.frozen):
            feed.accepting = False
    if feed.saturated:
        threshold = (feed.saturated_draw_w or 0.0) + SATURATION_MARGIN_W / 2
        if not drawing or draw > threshold:
            feed.saturated = False
            feed.saturated_draw_w = None
            feed.saturation_since = None
        return
    candidate = drawing and handed - draw > SATURATION_MARGIN_W
    feed.saturation_since = run_timer(feed.saturation_since, now, candidate, frozen=ctx.frozen)
    if timer_done(feed.saturation_since, now, SATURATION_RELEASE, frozen=ctx.frozen):
        feed.saturated = True
        feed.saturated_draw_w = draw


def _budget(ctx: DeviceContext, handed: float, *, eligible: bool) -> float:
    """Budget handed to the device: increases only on frames, decreases at once (4.8)."""
    feed = ctx.rt.feed
    if not eligible or ctx.status in (DataStatus.STOPPED, DataStatus.STARTING):
        feed.frame_budget_w = 0.0
        return 0.0
    if ctx.status is DataStatus.HOLD:
        return feed.last_ok_budget_w or 0.0
    if ctx.frame_new:
        feed.frame_budget_w = handed
        budget = handed
    else:
        budget = min(feed.frame_budget_w, handed)
    feed.last_ok_budget_w = budget
    return budget


def _selfreg_phase(ctx: DeviceContext, outcome: Outcome, draw: float, *, not_displacing: bool) -> None:
    """Phase and reason of a self-regulating device (4.8)."""
    spec, feed = ctx.spec, ctx.rt.feed
    budget = outcome.budget or 0.0
    selfreg = spec.selfreg
    assert selfreg is not None  # noqa: S101
    phase, reason, params = Phase.IDLE, Reason.NO_BUDGET, {"budget": budget, "nominal": spec.nominal_w}
    if not ctx.policy.usable:
        result = _unusable(ctx)
        phase, reason, params = result.phase, result.reason, result.params
    elif not selfreg.has_feed:
        phase, reason, params = Phase.ERROR, Reason.NEEDS_CONFIGURATION, {}
    elif not ctx.power_ok_now:  # missing, unavailable or not numeric: `Engine.feed` sends nothing
        phase, reason, params = Phase.IDLE, Reason.DEVICE_OFFLINE, {}
    elif ctx.status is not DataStatus.OK:
        phase = Phase.FEEDING if budget + EPSILON >= spec.nominal_w else Phase.IDLE
        status = _status_outcome(ctx, phase)
        reason, params = status.reason, status.params
    elif feed.saturated:
        since = feed.saturation_since
        duration = (ctx.now - since).total_seconds() if since else 0.0
        phase, reason, params = Phase.FEEDING, Reason.SATURATED, {"draw": draw, "budget": budget, "duration": duration}
    elif outcome.request is not None:
        names = ", ".join(outcome.request.plan.names)
        phase, reason, params = (
            Phase.FEEDING,
            Reason.WAITING_FOR_DISPLACED,
            {"names": names, "need": outcome.request.need_w},
        )
    elif not_displacing:
        phase, reason = Phase.FEEDING, Reason.NOT_DISPLACING
    elif budget + EPSILON >= spec.nominal_w:
        phase, reason, params = Phase.FEEDING, Reason.FEEDING_BUDGET, {"budget": budget}
    elif not feed.accepting:
        idle = (ctx.now - feed.idle_since).total_seconds() if feed.idle_since else 0.0
        phase, reason, params = Phase.IDLE, Reason.NOT_ACCEPTING, {"idle": idle}
    if reason is not Reason.NOT_DISPLACING:
        outcome.params = params
    outcome.phase, outcome.reason = phase, reason


def decide_self_regulating(ctx: DeviceContext, pools: Pools) -> Outcome:
    """
    Decide a self-regulating device (4.8): entitled power, handed power, budget, claim and growth.

    Starting to reserve against lower devices (while not drawing) and requesting displacement need both the
    latest frame and the smoothed pool to give the device at least its start power (addendum, amendment 1): a
    single poll just above the minimum must not stop a running lower device. A hesitating device that is drawing
    claims only what is free (`max(draw, handed)`), as when no displacement is possible. The budget still follows
    the frame (`handed`), so decreases apply at once.
    """
    spec, rt = ctx.spec, ctx.rt
    selfreg = spec.selfreg
    assert selfreg is not None  # noqa: S101
    hook = None if ctx.status is DataStatus.STARTING else _selfreg_flags(ctx)
    draw = ctx.credit
    eligible = ctx.policy.usable and ctx.power_known_now
    entitled = _entitled(ctx, pools.avail_f, draw, eligible=eligible)
    handed = min(max(min(entitled, draw + max(pools.free_f, 0.0)), 0.0), selfreg.max_w)
    rt.feed.entitled_w = entitled
    _accepting_and_saturation(ctx, draw, handed)
    feed = rt.feed

    drawing = draw >= DRAWING_THRESHOLD_W
    smoothed = _entitled(ctx, pools.avail_s, draw, eligible=eligible)
    confirmed = min(entitled, smoothed) + EPSILON >= spec.nominal_w
    reserving = eligible and feed.accepting and not feed.saturated and (drawing or confirmed)
    outcome = Outcome(Phase.IDLE, Reason.NO_BUDGET, claim=draw)
    not_displacing = False
    if reserving:
        outcome.claim = max(draw, entitled)
        outcome.growth = max(0.0, handed - draw)
        need = entitled - handed
        if ctx.status is DataStatus.OK and need + EPSILON >= DISPLACE_MIN_W:
            plan = ctx.plan(need) if confirmed else None
            if plan is not None and guard_passes(need, plan):
                outcome.request = Request(plan, need, need)
                outcome.displaced = plan.names
            else:
                outcome.claim = max(draw, handed)
                if plan is not None:
                    not_displacing = True
                    outcome.displaced = plan.names
                    outcome.params = {
                        "need": need,
                        "names": ", ".join(plan.names),
                        "claim": plan.keep_w,
                        "growth": need,
                    }
    elif feed.saturated and eligible:
        outcome.claim = min(entitled, draw + SATURATION_MARGIN_W)
        outcome.growth = max(0.0, outcome.claim - draw)

    outcome.budget = _budget(ctx, handed, eligible=eligible)
    feed.budget_w = outcome.budget
    _selfreg_phase(ctx, outcome, draw, not_displacing=not_displacing)
    if hook is not None:
        outcome.command = hook.command
    return outcome


def decide(ctx: DeviceContext, pools: Pools) -> Outcome:
    """Dispatch to the handler of the device's kind."""
    if ctx.spec.kind is Kind.SELF_REGULATING:
        return decide_self_regulating(ctx, pools)
    if ctx.spec.kind is Kind.VARIABLE:
        return decide_variable(ctx, pools)
    return decide_basic(ctx, pools)
