"""Pure timer, lock and clock helpers."""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from custom_components.pv_excess_manager.core import timers
from tests.conftest import ZURICH, at

MIN = timedelta(minutes=1)


def test_run_timer_start_keep_reset_and_freeze() -> None:
    since = timers.run_timer(None, at(0), condition=True)
    assert since == at(0)
    assert timers.run_timer(since, at(30), condition=True) == at(0)  # keeps running
    assert timers.run_timer(since, at(40), condition=False) is None  # resets
    assert timers.run_timer(None, at(50), condition=True, frozen=True) is None  # not started while frozen
    assert timers.run_timer(at(0), at(50), condition=False, frozen=True) == at(0)  # not reset while frozen


def test_timer_completion_and_remaining() -> None:
    assert not timers.is_complete(None, at(100), MIN)
    assert not timers.is_complete(at(0), at(59), MIN)
    assert timers.is_complete(at(0), at(60), MIN)
    assert not timers.timer_done(at(0), at(90), MIN, frozen=True)  # frozen timers never complete
    assert timers.timer_done(at(0), at(90), MIN)
    assert timers.remaining(at(0), at(45), MIN) == timedelta(seconds=15)
    assert timers.remaining(at(0), at(90), MIN) == timedelta(0)
    assert timers.remaining(None, at(90), MIN) == MIN
    assert timers.elapsed(at(10), at(25)) == timedelta(seconds=15)
    assert timers.elapsed(None, at(25)) == timedelta(0)
    assert timers.due_at(at(10), MIN) == at(70)
    assert timers.due_at(None, MIN) is None


def test_locks() -> None:
    assert timers.is_locked(at(60), at(59))
    assert not timers.is_locked(at(60), at(60))
    assert not timers.is_locked(None, at(0))
    assert timers.lock_remaining(at(60), at(45)) == timedelta(seconds=15)
    assert timers.lock_remaining(at(60), at(75)) == timedelta(0)
    assert timers.active_lock(at(60), at(30)) == at(60)
    assert timers.active_lock(at(60), at(90)) is None  # past locks are ignored
    assert timers.lock_until(at(0), timedelta(minutes=30)) == at(1800)
    assert timers.lock_until(at(0), timedelta(0)) is None


def test_override_lock_is_max_of_override_and_minimum() -> None:
    assert timers.override_lock_until(at(0), timedelta(minutes=60), timedelta(minutes=30)) == at(3600)
    assert timers.override_lock_until(at(0), timedelta(0), timedelta(minutes=30)) == at(1800)
    assert timers.override_lock_until(at(0), timedelta(0), timedelta(0)) is None


def test_can_start_within_activation_delay() -> None:
    delay = timedelta(minutes=2)
    assert timers.can_start_within_delay(None, at(0), delay, timedelta(0))
    assert timers.can_start_within_delay(at(100), at(0), delay, timedelta(seconds=20))  # 100 <= 120 - 20
    assert not timers.can_start_within_delay(at(101), at(0), delay, timedelta(seconds=20))
    assert timers.can_start_within_delay(at(-1), at(0), delay, timedelta(0))  # lock over


def test_debounce() -> None:
    delays = (timedelta(minutes=1), timedelta(minutes=5))
    state, since = timers.debounce(False, None, at(0), True, delays)
    assert (state, since) == (False, at(0))
    state, since = timers.debounce(state, since, at(59), True, delays)
    assert (state, since) == (False, at(0))
    state, since = timers.debounce(state, since, at(60), True, delays)
    assert (state, since) == (True, None)
    state, since = timers.debounce(state, since, at(100), False, delays)
    assert (state, since) == (True, at(100))
    state, since = timers.debounce(state, since, at(200), True, delays)  # condition back: disagreement over
    assert (state, since) == (True, None)
    state, since = timers.debounce(state, since, at(300), False, delays)
    state, since = timers.debounce(state, since, at(600), False, delays)
    assert (state, since) == (False, None)


def test_accrual_caps_downtime() -> None:
    heartbeat = timedelta(seconds=10)
    assert timers.accrual(at(5), at(0), heartbeat) == timedelta(seconds=5)
    assert timers.accrual(at(3600), at(0), heartbeat) == timedelta(seconds=20)
    assert timers.accrual(at(0), None, heartbeat) == timedelta(0)


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        (datetime(2026, 7, 1, 2, 59, tzinfo=UTC), date(2026, 6, 30)),  # 04:59 local
        (datetime(2026, 7, 1, 3, 0, tzinfo=UTC), date(2026, 7, 1)),  # 05:00 local
        (datetime(2026, 7, 1, 21, 30, tzinfo=UTC), date(2026, 7, 1)),  # 23:30 local
        (datetime(2026, 7, 1, 23, 30, tzinfo=UTC), date(2026, 7, 1)),  # 01:30 local, next calendar day
        (datetime(2026, 3, 29, 3, 59, tzinfo=UTC), date(2026, 3, 29)),  # spring forward: 05:59 CEST
        (datetime(2026, 3, 29, 2, 59, tzinfo=UTC), date(2026, 3, 28)),  # 04:59 CEST
        (datetime(2026, 10, 25, 3, 59, tzinfo=UTC), date(2026, 10, 24)),  # autumn: 04:59 CET
        (datetime(2026, 10, 25, 4, 0, tzinfo=UTC), date(2026, 10, 25)),  # 05:00 CET
    ],
)
def test_goal_day(utc: datetime, expected: date) -> None:
    assert timers.goal_day(utc, ZURICH, time(5, 0)) == expected


def test_goal_day_offset_after_midnight() -> None:
    reset = time(5, 0)
    assert timers.goal_day_offset(time(5, 0), reset) == timedelta(0)
    assert timers.goal_day_offset(time(20, 0), reset) == timedelta(hours=15)
    assert timers.goal_day_offset(time(1, 0), reset) == timedelta(hours=20)  # after midnight, late in the day


def test_in_window() -> None:
    reset = time(5, 0)
    evening = datetime(2026, 7, 1, 18, 30, tzinfo=UTC)  # 20:30 local
    night = datetime(2026, 7, 1, 23, 30, tzinfo=UTC)  # 01:30 local
    assert timers.in_window(evening, ZURICH, reset, time(20, 0), None)
    assert timers.in_window(night, ZURICH, reset, time(20, 0), None)  # until the end of the goal day
    assert timers.in_window(night, ZURICH, reset, time(20, 0), time(2, 0))
    assert not timers.in_window(night, ZURICH, reset, time(20, 0), time(1, 0))
    assert not timers.in_window(evening, ZURICH, reset, time(21, 0), None)
    assert timers.in_window(night, ZURICH, reset, time(0, 30), time(5, 0))  # end == reset: end of the goal day
