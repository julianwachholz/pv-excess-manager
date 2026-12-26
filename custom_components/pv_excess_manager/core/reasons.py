"""
Reason codes as English sentences (7.1).

Parameters are formatted by name: watts are rounded to 10 W with thousands separators, durations (seconds or
`timedelta`) to 10 s ("1 min 20 s"), times (aware `datetime` or ISO string) as local `HH:MM`. Optional suffix
parameters render as an empty string when absent. A missing required parameter renders as "?"; formatting never
raises.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .models import Reason

SENTENCES: dict[Reason, str] = {
    Reason.NOT_MANAGED: "Not managed; the integration leaves it alone.",
    Reason.NOT_CONFIGURED: "Waiting for the main configuration.",
    Reason.NEEDS_CONFIGURATION: "No feed actions configured.",
    Reason.ENTITY_UNAVAILABLE: "{entity} is unavailable.",
    Reason.DATA_STARTING: "Starting up; waiting for fresh input data.",
    Reason.DATA_HOLD: "Holding: input data is unreliable ({problems}); no surplus decisions.",
    Reason.DATA_STOPPED: "Input data missing since {since}; treating surplus as 0 W.",
    Reason.INTERNAL_ERROR: "Internal error in the last cycle; see the log.",
    Reason.NOT_USABLE: "Not usable (usable condition is false).",
    Reason.TEMPLATE_ERROR: "Template error in {key}; treated as {fallback}.",
    Reason.BATTERY_BELOW_MIN: "Battery {soc} % is below the minimum {min_soc} %{source}.",
    Reason.BATTERY_SOC_UNKNOWN: "Battery state of charge is unknown; minimum {min_soc} % cannot be checked.",
    Reason.MAX_RUNTIME_REACHED: "Daily maximum runtime of {max} reached.",
    Reason.STANDBY_LATCHED: "Switched off after standby ({power} W < {standby} W); stays off until {reset}.",
    Reason.START_BLOCKED: (
        "Switched itself off after {count} starts; surplus starts blocked until {reset} or Managed is toggled."
    ),
    Reason.MIN_ON_TIME: "Kept on until {until} (minimum on time){short}.",
    Reason.MIN_OFF_TIME: "Kept off until {until} (minimum off time).",
    Reason.POWER_HOLD: "Holding {setpoint} W until {until} before increasing.",
    Reason.WAITING_ACTIVATION_DELAY: "Starting in {remaining}: {pool} W available, needs {need} W.",
    Reason.WAITING_DEACTIVATION_DELAY: "Stopping in {remaining} unless surplus returns ({pool} W < {claim} W drawn).",
    Reason.WAITING_FOR_METER: "Waiting for a new meter reading after switching {device} at {at}.",
    Reason.SURPLUS_NOT_CONFIRMED: (
        "Average surplus {pool} W is enough, but the latest meter reading leaves only {pool_fast} W."
    ),
    Reason.WAITING_FOR_DISPLACED: "Waiting for {names} to stop ({need} W) before starting.",
    Reason.DISPLACED: "Stopping for higher-priority {name}, which needs {need} W.",
    Reason.NOT_DISPLACING: "Needs {need} W that {names} use ({claim} W); not stopping them for {growth} W.",
    Reason.SURPLUS_SUFFICIENT: "Running on surplus ({pool} W available, {claim} W drawn).",
    Reason.SURPLUS_INSUFFICIENT: "Not enough surplus: {pool} W available, needs {need} W{claimed_by}.",
    Reason.POWER_CHANGED: "Power set to {setpoint} W ({pool} W available).",
    Reason.GOAL_IDLE: "Goal not needed.",
    Reason.GOAL_PENDING: "Goal needed since {since}; waiting for surplus{forced_from}.",
    Reason.GOAL_FORCED: "Forced run for the goal since {since} ({forced} of max {max_forced}){carried}.",
    Reason.GOAL_FORCE_NOT_ALLOWED: "Goal forcing not allowed right now (force condition is false).",
    Reason.GOAL_DONE: "Goal done at {at}{stopped}.",
    Reason.GOAL_FAILED: "Goal not met{detail}.",
    Reason.GOAL_TEMPLATE_ERROR: "Goal template error in {key}; goal frozen.",
    Reason.MANUAL: "Switched {state} manually; normal control from {until}.",
    Reason.SWITCHED_EXTERNALLY: "Switched {state} outside the integration at {at}; left alone until {until}.",
    Reason.COMMAND_IN_FLIGHT: "Command {kind} sent at {at}, waiting for the device.",
    Reason.COMMAND_FAILED: "Command {kind} at {at} had no effect{error}.",
    Reason.POWER_UNKNOWN: "Power sensor unavailable; its draw is treated as house load.",
    Reason.FEEDING_BUDGET: "Budget {budget} W = free power{claimed_by}.",
    Reason.SATURATED: (
        "Drawing {draw} W, below its budget {budget} W for {duration}; the rest goes to lower-priority devices."
    ),
    Reason.NO_BUDGET: "Budget {budget} W is below the start power {nominal} W.",
    Reason.NOT_ACCEPTING: "Not drawing for {idle} despite a budget; surplus released to other devices.",
    Reason.DEVICE_OFFLINE: "Power reading unavailable; not feeding.",
    Reason.DEVICE_RETURNED: "Came back from unavailable switched {state} at {at}.",
}

MISSING = "?"


def format_watts(value: float) -> str:
    """Round to 10 W with thousands separators: 1234.5 -> "1,230"."""
    rounded = round(float(value) / 10) * 10
    return f"{rounded + 0:,.0f}"


def format_duration(value: float | timedelta) -> str:
    """Round to 10 s: 80 -> "1 min 20 s", 5400 -> "1 h 30 min", 0 -> "0 s"."""
    seconds = value.total_seconds() if isinstance(value, timedelta) else float(value)
    total = int(round(max(seconds, 0.0) / 10) * 10)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((hours, "h"), (minutes, "min"), (secs, "s")) if n]
    return " ".join(parts) or "0 s"


def format_time(value: datetime | str, tz: tzinfo) -> str:
    """Local wall time `HH:MM` of an aware datetime or ISO string (naive values are taken as UTC)."""
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(tz).strftime("%H:%M")


def format_percent(value: float) -> str:
    """Up to one decimal, without trailing zeros: 45.0 -> "45", 45.55 -> "45.6"."""
    return f"{round(float(value), 1) + 0:g}"


def format_claimed_by(claims: Sequence[tuple[str, float]] | str | None) -> str:
    """Render higher devices and their claims: `" (Heater took 2,000 W, Dryer took 300 W)"`, or empty."""
    if not claims:
        return ""
    if isinstance(claims, str):
        return claims
    return " (" + ", ".join(f"{name} took {format_watts(w)} W" for name, w in claims) + ")"


def _join(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence):
        return ", ".join(str(v) for v in value)
    return str(value)


def _flag(text: str) -> Callable[[Any, tzinfo], str]:
    return lambda value, _tz: text if value else ""


# Optional suffix parameters: formatter(value, tz) -> text ("" when absent or false).
SUFFIXES: dict[str, Callable[[Any, tzinfo], str]] = {
    "claimed_by": lambda value, _tz: format_claimed_by(value),
    "short": _flag("; not enough surplus, it stops then"),
    "carried": _flag(", carried over from the previous goal day"),
    "stopped": _flag("; switched off"),
    "source": lambda value, _tz: " (set by template)" if value == "template" else "",
    "forced_from": lambda value, tz: f", forced from {format_time(value, tz)}" if value else "",
    "detail": lambda value, _tz: f": {value}" if value else "",
    "error": lambda value, _tz: f": {value}" if value else "",
}

_WATTS: Callable[[Any, tzinfo], str] = lambda value, _tz: format_watts(value)  # noqa: E731
_DURATION: Callable[[Any, tzinfo], str] = lambda value, _tz: format_duration(value)  # noqa: E731
_TIME: Callable[[Any, tzinfo], str] = format_time
_PERCENT: Callable[[Any, tzinfo], str] = lambda value, _tz: format_percent(value)  # noqa: E731

# Parameters formatted by name; any other parameter is rendered with `str()`.
FORMATTERS: dict[str, Callable[[Any, tzinfo], str]] = {
    **dict.fromkeys(
        ("pool", "pool_fast", "need", "claim", "power", "standby", "setpoint", "budget", "draw", "nominal", "growth"),
        _WATTS,
    ),
    "w": _WATTS,
    **dict.fromkeys(("remaining", "max", "forced", "max_forced", "duration", "idle"), _DURATION),
    **dict.fromkeys(("until", "since", "at", "reset"), _TIME),
    "soc": _PERCENT,
    "min_soc": _PERCENT,
    "count": lambda value, _tz: str(int(value)),
    "names": lambda value, _tz: _join(value),
    "problems": lambda value, _tz: _join(value),
}


def format_param(key: str, value: Any, tz: tzinfo) -> str:
    """Format one parameter by its name; a value the formatter cannot handle falls back to `str()` (or "")."""
    suffix = SUFFIXES.get(key)
    if suffix is not None:
        try:
            return suffix(value, tz)
        except Exception:  # noqa: BLE001 - an explanation must never fail a cycle (3.8)
            return ""
    if value is None:
        return MISSING
    formatter = FORMATTERS.get(key)
    if formatter is None:
        return str(value)
    try:
        return formatter(value, tz)
    except Exception:  # noqa: BLE001 - e.g. OverflowError for inf watts, AttributeError for a non-time value
        return str(value)


class _Params(Mapping[str, str]):
    """Lazily formatted parameters for `str.format_map`."""

    def __init__(self, params: Mapping[str, Any], tz: tzinfo) -> None:
        self._params = params
        self._tz = tz

    def __getitem__(self, key: str) -> str:
        return format_param(key, self._params.get(key), self._tz)

    def __iter__(self) -> Iterator[str]:
        return iter(self._params)

    def __len__(self) -> int:
        return len(self._params)


def format_reason(reason: Reason, params: Mapping[str, Any], tz: tzinfo) -> str:
    """Render a reason code with its parameters as an English sentence (an unknown code renders as itself)."""
    try:
        template = SENTENCES.get(Reason(reason))
    except ValueError:
        template = None
    if template is None:
        return str(reason)
    return template.format_map(_Params(params, tz))
