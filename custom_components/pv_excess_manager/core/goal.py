"""
Goal state machine (section 5).

`update_goal` is evaluated once per cycle, before allocation. It never touches the device runtime: side effects
(the end of a forced run, which gives a device that is on no-grace, and an immediate stop) are reported as
`GoalEvent`s and applied by the engine. The day change (5.4 and 4.1
step 1) is handled by `day_reset_goal`.
"""

from dataclasses import dataclass, replace
from datetime import datetime

from .models import GoalPhase, GoalRuntime, GoalSpec, PolicyValues, Reason

PHASE_REASONS: dict[GoalPhase, Reason] = {
    GoalPhase.IDLE: Reason.GOAL_IDLE,
    GoalPhase.PENDING: Reason.GOAL_PENDING,
    GoalPhase.FORCED: Reason.GOAL_FORCED,
    GoalPhase.DONE: Reason.GOAL_DONE,
    GoalPhase.FAILED: Reason.GOAL_FAILED,
}


@dataclass(frozen=True, slots=True)
class GoalEvent:
    """One goal transition and the side effects the engine applies."""

    old: GoalPhase
    new: GoalPhase
    reason: Reason
    detail: str = ""
    stop_now: bool = False  # the device is switched off at once (template error during a forced run)
    carried_exit: bool = False  # a carried-over run ended: goal reset for the new day

    @property
    def ends_forced_run(self) -> bool:
        """
        A forced run ended (done, failed, paused, template error, or a carried-over run's exit).

        A device that is on then gets no-grace: it may run on as long as surplus covers it, but not on the grid for its
        minimum on time (5.3 as decided after the review: no-grace applies only to forced runs).
        """
        return self.old is GoalPhase.FORCED and self.new is not GoalPhase.FORCED


def force_wanted(goal: GoalRuntime, spec: GoalSpec, policy: PolicyValues, *, in_window: bool) -> bool:
    """Whether a pending goal should be forced now (5.1)."""
    return (
        goal.phase is GoalPhase.PENDING
        and spec.latest_start is not None
        and in_window
        and policy.force_allowed
        and policy.usable
        and not goal.forcing_closed
        and goal.forced_runtime < spec.max_forced
    )


def _leave_forced(  # noqa: PLR0913
    goal: GoalRuntime,
    new: GoalPhase,
    now: datetime,
    reason: Reason,
    *,
    detail: str = "",
    stop_now: bool = False,
) -> GoalEvent:
    """End a forced run; a carried-over run resets the goal for the new day (5.4)."""
    old = goal.phase
    if goal.carried_over:
        fresh = GoalRuntime()
        for name in GoalRuntime.__slots__:
            setattr(goal, name, getattr(fresh, name))
        return GoalEvent(old, GoalPhase.IDLE, reason, detail, stop_now=stop_now, carried_exit=True)
    goal.phase = new
    goal.since = now
    if new is GoalPhase.DONE:
        goal.met = True
    return GoalEvent(old, new, reason, detail, stop_now=stop_now)


def _update_forced(
    goal: GoalRuntime, spec: GoalSpec, policy: PolicyValues, now: datetime, *, in_window: bool
) -> GoalEvent | None:
    if policy.done:
        goal.forcing_closed = True
        goal.rearm = False
        return _leave_forced(goal, GoalPhase.DONE, now, Reason.GOAL_DONE)
    if goal.forced_runtime >= spec.max_forced:
        goal.forcing_closed = True
        return _leave_forced(goal, GoalPhase.FAILED, now, Reason.GOAL_FAILED, detail="maximum forced runtime reached")
    window_over = not goal.carried_over and not in_window
    if not policy.force_allowed or not policy.usable or window_over:
        reason = Reason.GOAL_FORCE_NOT_ALLOWED if not policy.force_allowed else Reason.GOAL_PENDING
        return _leave_forced(goal, GoalPhase.PENDING, now, reason)
    return None


def _transition(goal: GoalRuntime, new: GoalPhase, now: datetime) -> GoalEvent:
    old = goal.phase
    goal.phase = new
    goal.since = now
    if new is GoalPhase.DONE:
        goal.met = True
    return GoalEvent(old, new, PHASE_REASONS[new])


def _update_idle(goal: GoalRuntime, policy: PolicyValues, now: datetime, *, is_on: bool) -> GoalEvent | None:
    if policy.done and is_on:
        goal.rearm = False  # a surplus run reached the goal; it keeps its minimum on time and delays
        return _transition(goal, GoalPhase.DONE, now)
    if policy.needed and not policy.done:
        return _transition(goal, GoalPhase.PENDING, now)
    return None


def _update_pending(  # noqa: PLR0913
    goal: GoalRuntime, spec: GoalSpec, policy: PolicyValues, now: datetime, *, is_on: bool, in_window: bool
) -> GoalEvent | None:
    if policy.done:
        goal.rearm = False
        return _transition(goal, GoalPhase.DONE, now)
    if not policy.needed and not is_on:
        return _transition(goal, GoalPhase.IDLE, now)
    if force_wanted(goal, spec, policy, in_window=in_window):
        return _transition(goal, GoalPhase.FORCED, now)
    return None


def _update_done(goal: GoalRuntime, policy: PolicyValues, now: datetime) -> GoalEvent | None:
    if not policy.needed:
        goal.rearm = True
        return None
    if goal.rearm and not policy.done:
        return _transition(goal, GoalPhase.PENDING, now)
    return None


def update_goal(  # noqa: PLR0913 - signature of section 5.2
    goal: GoalRuntime,
    spec: GoalSpec,
    policy: PolicyValues,
    *,
    is_on: bool,
    now: datetime,
    in_window: bool,
) -> tuple[GoalRuntime, list[GoalEvent]]:
    """
    Advance a goal by one cycle (5.2); the first matching row wins. Returns a new `GoalRuntime` and the events.

    `in_window` is whether `now` lies in the forcing window `[latest_start, force_until)` of the goal day.
    """
    goal = replace(goal)
    event: GoalEvent | None = None
    if policy.needed is None or policy.done is None:  # template error: frozen; a forced run fails and stops
        reason = Reason.GOAL_TEMPLATE_ERROR
        if goal.phase is GoalPhase.FORCED:
            goal.forcing_closed = True
            event = _leave_forced(goal, GoalPhase.FAILED, now, reason, detail="template error", stop_now=True)
        else:  # phase unchanged; the event carries the reason (the engine logs it once per error streak)
            event = GoalEvent(goal.phase, goal.phase, reason, "template error")
    elif goal.phase is GoalPhase.IDLE:
        event = _update_idle(goal, policy, now, is_on=is_on)
    elif goal.phase is GoalPhase.PENDING:
        event = _update_pending(goal, spec, policy, now, is_on=is_on, in_window=in_window)
    elif goal.phase is GoalPhase.FORCED:
        event = _update_forced(goal, spec, policy, now, in_window=in_window)
    elif goal.phase is GoalPhase.DONE:
        event = _update_done(goal, policy, now)
    # FAILED: stays failed for the rest of the goal day
    return goal, [event] if event is not None else []


def day_reset_goal(goal: GoalRuntime) -> tuple[GoalRuntime, bool]:
    """
    Goal at the day change (4.1 step 1, 5.4): a forced run is carried over, everything else starts fresh.

    Returns the new goal and whether a pending goal was not met: a goal that was met earlier in the goal day and is
    needed again (re-armed) is not reported as not met.
    """
    if goal.phase is GoalPhase.FORCED:
        return replace(goal, carried_over=True), False
    return GoalRuntime(), goal.phase is GoalPhase.PENDING and not goal.met
