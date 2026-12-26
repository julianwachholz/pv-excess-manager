"""
JSON (de)serialisation of the persisted engine state (section 8).

Only the fields marked "P" in section 2.4 are written. Timers, sample histories, frames, smoothing, saturation
and budgets restart after a restore.
"""

from collections.abc import Mapping, Sequence
from dataclasses import fields
from datetime import date, datetime, timedelta
from typing import Any

from .goal import day_reset_goal
from .models import (
    CommandKind,
    DeviceRuntime,
    DeviceSpec,
    EngineState,
    FeedRuntime,
    GoalPhase,
    GoalRuntime,
    LockReason,
    MainSpec,
)
from .timers import goal_day


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _enum[E](cls: type[E], value: Any, default: E) -> E:
    try:
        return cls(value)  # type: ignore[call-arg]
    except ValueError, TypeError:
        return default


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def export_goal(goal: GoalRuntime) -> dict[str, Any]:
    """Return the persisted fields of a goal."""
    return {
        "phase": goal.phase.value,
        "since": _dt(goal.since),
        "rearm": goal.rearm,
        "forcing_closed": goal.forcing_closed,
        "forced_runtime_s": int(goal.forced_runtime.total_seconds()),
        "carried_over": goal.carried_over,
        "met": goal.met,
    }


def export_device(rt: DeviceRuntime) -> dict[str, Any]:
    """Return the persisted fields of a device runtime."""
    return {
        "commanded_on": rt.commanded_on,
        "last_command_at": _dt(rt.last_command_at),
        "last_command_kind": rt.last_command_kind.value if rt.last_command_kind else None,
        "on_since": _dt(rt.on_since),
        "off_since": _dt(rt.off_since),
        "locked_until": _dt(rt.locked_until),
        "lock_reason": rt.lock_reason.value if rt.lock_reason else None,
        "power_locked_until": _dt(rt.power_locked_until),
        "setpoint_w": rt.setpoint_w,
        "runtime_today_s": int(rt.runtime_today.total_seconds()),
        "standby_latched": rt.standby_latched,
        "no_grace": rt.no_grace,
        "soc_gate_open": rt.soc_gate_open,
        "last_seen_on": rt.last_seen_on,
        "refused_starts": rt.refused_starts,
        "start_blocked": rt.start_blocked,
        "goal": export_goal(rt.goal),
        "feed": {"accepting": rt.feed.accepting, "charging": rt.feed.charging},
    }


def export_state(state: EngineState) -> dict[str, Any]:
    """JSON-safe persisted subset of the engine state."""
    return {
        "goal_day": state.goal_day.isoformat() if state.goal_day else None,
        "devices": {uid: export_device(rt) for uid, rt in state.devices.items()},
    }


def import_goal(data: Mapping[str, Any]) -> GoalRuntime:
    """Goal runtime from its persisted form."""
    return GoalRuntime(
        phase=_enum(GoalPhase, data.get("phase"), GoalPhase.IDLE),
        since=_parse_dt(data.get("since")),
        rearm=bool(data.get("rearm", True)),
        forcing_closed=bool(data.get("forcing_closed", False)),
        forced_runtime=timedelta(seconds=_number(data.get("forced_runtime_s"))),
        carried_over=bool(data.get("carried_over", False)),
        met=bool(data.get("met", False)),  # stores written before the flag existed: not met
    )


def import_device(data: Mapping[str, Any], now: datetime) -> DeviceRuntime:
    """Device runtime from its persisted form; locks in the past are dropped."""
    kind = data.get("last_command_kind")
    lock = data.get("lock_reason")
    locked_until = _parse_dt(data.get("locked_until"))
    lock_reason = _enum(LockReason, lock, None) if lock else None  # type: ignore[arg-type]
    if locked_until is None or locked_until <= now:
        locked_until, lock_reason = None, None
    power_locked_until = _parse_dt(data.get("power_locked_until"))
    if power_locked_until is not None and power_locked_until <= now:
        power_locked_until = None
    goal = data.get("goal")
    feed = data.get("feed")
    feed_data = feed if isinstance(feed, Mapping) else {}
    return DeviceRuntime(
        commanded_on=_optional_bool(data.get("commanded_on")),
        last_command_at=_parse_dt(data.get("last_command_at")),
        last_command_kind=_enum(CommandKind, kind, None) if kind else None,  # type: ignore[arg-type]
        on_since=_parse_dt(data.get("on_since")),
        off_since=_parse_dt(data.get("off_since")),
        locked_until=locked_until,
        lock_reason=lock_reason,
        power_locked_until=power_locked_until,
        setpoint_w=_number(data.get("setpoint_w")),
        runtime_today=timedelta(seconds=_number(data.get("runtime_today_s"))),
        standby_latched=bool(data.get("standby_latched", False)),
        no_grace=bool(data.get("no_grace", False)),
        soc_gate_open=bool(data.get("soc_gate_open", True)),
        last_seen_on=_optional_bool(data.get("last_seen_on")),
        refused_starts=int(_number(data.get("refused_starts"))),
        start_blocked=bool(data.get("start_blocked", False)),
        goal=import_goal(goal) if isinstance(goal, Mapping) else GoalRuntime(),
        feed=FeedRuntime(
            accepting=bool(feed_data.get("accepting", True)),
            charging=bool(feed_data.get("charging", False)),
        ),
    )


def shift_future(rt: DeviceRuntime, now: datetime, delta: timedelta) -> None:
    """Move every timestamp of a device's runtime that lies after `now` by `delta` (the clock was set back)."""
    for obj in (rt, rt.goal, rt.feed):
        for item in fields(obj):
            value = getattr(obj, item.name)
            if isinstance(value, datetime) and value > now:
                setattr(obj, item.name, value + delta)


def reset_daily(rt: DeviceRuntime) -> bool:
    """Daily fields at the day change (4.1 step 1); returns whether a pending goal was not met."""
    rt.runtime_today = timedelta(0)
    rt.standby_latched = False
    rt.start_blocked = False
    rt.refused_starts = 0
    rt.feed.accepting = True
    rt.feed.idle_since = None  # the idle-release timer starts again, or it would undo the reset at once
    rt.feed.saturated = False
    rt.feed.saturation_since = None
    rt.feed.saturated_draw_w = None
    rt.goal, missed = day_reset_goal(rt.goal)
    return missed


def import_state(data: Mapping[str, Any], devices: Sequence[DeviceSpec], now: datetime, main: MainSpec) -> EngineState:
    """Restore the engine state (section 8 restore rules); `restored` is set until the first step."""
    stored = data.get("devices")
    stored_devices = stored if isinstance(stored, Mapping) else {}
    day = goal_day(now, main.tz, main.reset_time)
    stored_day: date | None = None
    if isinstance(data.get("goal_day"), str):
        try:
            stored_day = date.fromisoformat(data["goal_day"])
        except ValueError:
            stored_day = None
    state = EngineState(goal_day=day, restored=True)
    missed: list[str] = []
    for spec in devices:
        raw = stored_devices.get(spec.uid)
        if not isinstance(raw, Mapping):
            state.devices[spec.uid] = DeviceRuntime()
            continue
        rt = import_device(raw, now)
        if stored_day != day and reset_daily(rt):
            missed.append(spec.uid)
        state.devices[spec.uid] = rt
    if stored_day is not None and stored_day != day:
        state.missed_day_reset = tuple(missed)
    return state
