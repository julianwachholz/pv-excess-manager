"""
Pure timer, lock and clock helpers.

A *timer* is represented by its start time (`since`, `None` = not running). A *lock* by its end time
(`until`, `None` = not locked). Nothing here reads a clock: `now` is always a parameter.
"""

from datetime import date, datetime, time, timedelta, tzinfo

ZERO = timedelta(0)


def elapsed(since: datetime | None, now: datetime) -> timedelta:
    """Time a timer has been running (zero if it is not running or starts in the future)."""
    if since is None or now <= since:
        return ZERO
    return now - since


def is_complete(since: datetime | None, now: datetime, delay: timedelta) -> bool:
    """Whether a running timer has reached `delay`."""
    return since is not None and now - since >= delay


def remaining(since: datetime | None, now: datetime, delay: timedelta) -> timedelta:
    """Time left until a timer completes (the full delay if it is not running)."""
    if since is None:
        return max(delay, ZERO)
    return max(delay - (now - since), ZERO)


def due_at(since: datetime | None, delay: timedelta) -> datetime | None:
    """When a running timer completes."""
    return None if since is None else since + delay


def run_timer(since: datetime | None, now: datetime, condition: bool, *, frozen: bool = False) -> datetime | None:
    """
    Advance a timer that runs while `condition` holds.

    The timer starts at `now` when the condition becomes true and resets when it becomes false. A frozen timer
    (data hold, 4.2) is neither started nor reset.
    """
    if frozen:
        return since
    if not condition:
        return None
    return now if since is None else since


def timer_done(since: datetime | None, now: datetime, delay: timedelta, *, frozen: bool = False) -> bool:
    """Whether a timer completed; a frozen timer never completes (wall time keeps running)."""
    return not frozen and is_complete(since, now, delay)


def is_locked(until: datetime | None, now: datetime) -> bool:
    """Whether a lock is active at `now`."""
    return until is not None and until > now


def lock_remaining(until: datetime | None, now: datetime) -> timedelta:
    """Time left on a lock."""
    if until is None or until <= now:
        return ZERO
    return until - now


def active_lock(until: datetime | None, now: datetime) -> datetime | None:
    """Return the lock end if the lock is still active, else `None` (past locks are ignored)."""
    return until if is_locked(until, now) else None


def lock_until(at: datetime, duration: timedelta) -> datetime | None:
    """End of a lock of `duration` starting at `at`; `None` for a zero or negative duration."""
    if duration <= ZERO:
        return None
    return at + duration


def override_lock_until(at: datetime, external_override: timedelta, minimum: timedelta) -> datetime | None:
    """End of an external or manual lock: `at + max(external_override, min_on/min_off)` (4.9)."""
    return lock_until(at, max(external_override, minimum))


def can_start_within_delay(
    locked_until: datetime | None, now: datetime, activate_delay: timedelta, elapsed_delay: timedelta
) -> bool:
    """
    Whether an off device can start within its activation delay (4.3 claim rule).

    True when it is not locked, or its lock ends no later than the rest of its activation delay:
    `locked_until - now <= activate_delay - elapsed`.
    """
    if locked_until is None or locked_until <= now:
        return True
    return locked_until - now <= activate_delay - elapsed_delay


def debounce(
    state: bool,
    since: datetime | None,
    now: datetime,
    condition: bool,
    delays: tuple[timedelta, timedelta],
) -> tuple[bool, datetime | None]:
    """
    Debounce a boolean: it turns true after `condition` held for `delays[0]`, false after it failed for `delays[1]`.

    `since` is the start of the current disagreement between `state` and `condition` (`None` if they agree).
    Returns `(new_state, new_since)`.
    """
    if condition == state:
        return state, None
    on_delay, off_delay = delays
    started = now if since is None else since
    if now - started >= (on_delay if condition else off_delay):
        return condition, None
    return state, started


def accrual(now: datetime, last_step_at: datetime | None, heartbeat: timedelta) -> timedelta:
    """Runtime to add for one step: `min(now - last_step_at, 2 x heartbeat)` (downtime does not count, 4.1)."""
    if last_step_at is None or now <= last_step_at:
        return ZERO
    return min(now - last_step_at, 2 * heartbeat)


def goal_day(now: datetime, tz: tzinfo, reset: time) -> date:
    """Return the goal day containing `now`: from `reset` local time to the next `reset` (4.1 step 1)."""
    local = now.astimezone(tz).replace(tzinfo=None)
    return (local - timedelta(hours=reset.hour, minutes=reset.minute)).date()


def local_time(at: datetime, tz: tzinfo) -> time:
    """Local wall time of an aware datetime."""
    return at.astimezone(tz).time()


def goal_day_offset(t: time, reset: time) -> timedelta:
    """Position of a local wall time within the goal day (times before `reset` lie after midnight, 5.1)."""
    delta = timedelta(hours=t.hour - reset.hour, minutes=t.minute - reset.minute, seconds=t.second - reset.second)
    return delta if delta >= ZERO else delta + timedelta(days=1)


def in_window(now: datetime, tz: tzinfo, reset: time, start: time, end: time | None) -> bool:
    """Whether `now` lies in the window `[start, end)` in goal-day order; `end=None` = end of the goal day."""
    position = goal_day_offset(local_time(now, tz), reset)
    begin = goal_day_offset(start, reset)
    finish = timedelta(days=1) if end is None else goal_day_offset(end, reset)
    if end is not None and finish == ZERO:
        finish = timedelta(days=1)  # `end == reset` means the end of the goal day
    return begin <= position < finish
