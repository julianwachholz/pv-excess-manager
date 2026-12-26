"""Entry data -> core specs (`MainSpec`, `DeviceSpec`); invalid data raises `ConfigEntryError`."""

import math
from collections.abc import Mapping
from datetime import time, timedelta
from typing import Any

from homeassistant.exceptions import ConfigEntryError
from homeassistant.util import dt as dt_util

from . import const as c
from .core import (
    DeviceSpec,
    GoalSpec,
    Kind,
    Limits,
    MainSpec,
    SelfRegSpec,
    SurplusUse,
    Timing,
    VariableSpec,
)


def _error(message: str) -> ConfigEntryError:
    return ConfigEntryError(message)


def _number(data: Mapping[str, Any], key: str, default: float | None = None) -> float | None:
    """Return a number from entry data; empty or missing gives `default`; anything else invalid raises."""
    value = data.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise _error(f"{key} must be a number, got {value!r}")
    try:
        number = float(value)
    except TypeError, ValueError:
        raise _error(f"{key} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise _error(f"{key} must be finite, got {value!r}")
    return number


def _required(data: Mapping[str, Any], key: str, default: float | None = None) -> float:
    value = _number(data, key, default)
    if value is None:
        raise _error(f"{key} is required")
    return value


def _seconds(data: Mapping[str, Any], key: str, default: float) -> timedelta:
    return timedelta(seconds=max(_required(data, key, default), 0.0))


def _minutes(data: Mapping[str, Any], key: str, default: float) -> timedelta:
    return timedelta(minutes=max(_required(data, key, default), 0.0))


def _optional_age(data: Mapping[str, Any], key: str, default: float) -> timedelta | None:
    """Return a max age in seconds; 0 turns the check off."""
    value = _required(data, key, default)
    return timedelta(seconds=value) if value > 0 else None


def parse_time(value: Any, key: str, default: time | None = None) -> time | None:
    """Parse a time stored as "HH:MM[:SS]" (or a `time`); empty gives `default`."""
    if value is None or value == "":
        return default
    if isinstance(value, time):
        return value
    if isinstance(value, str) and (parsed := dt_util.parse_time(value)) is not None:
        return parsed
    raise _error(f"{key} must be a time, got {value!r}")


def _entity(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _error(f"{key} must be an entity id, got {value!r}")
    return value


def _template(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise _error(f"{key} must be a template string")
    return value


def _actions(data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    value = data.get(key)
    if not value:
        return []
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, list) and all(isinstance(item, Mapping) for item in value):
        return [dict(item) for item in value]
    raise _error(f"{key} must be a list of actions")


def actions_of(data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """Return the action list stored under `key` (empty when not configured)."""
    return _actions(data, key)


def main_spec(data: Mapping[str, Any], *, on_change_only: frozenset[str] = frozenset()) -> MainSpec:
    """Build the main spec from main entry data (9.2)."""
    grid = _entity(data, c.CONF_GRID_CONSUMPTION_ENTITY_ID)
    if grid is None:
        raise _error(f"{c.CONF_GRID_CONSUMPTION_ENTITY_ID} is required")
    production = data.get(c.CONF_POWER_PRODUCTION_ENTITY_IDS) or []
    if isinstance(production, str):
        production = [production]
    if not isinstance(production, list | tuple) or not all(isinstance(e, str) for e in production):
        raise _error(f"{c.CONF_POWER_PRODUCTION_ENTITY_IDS} must be a list of entity ids")
    charge = _number(data, c.CONF_BATTERY_CHARGE_POWER_W)
    reset = parse_time(data.get(c.CONF_RESET_TIME), c.CONF_RESET_TIME, c.DEFAULT_RESET_TIME)
    return MainSpec(
        tz=dt_util.get_default_time_zone(),
        reset_time=reset or c.DEFAULT_RESET_TIME,
        grid_entity=grid,
        grid_invert=bool(data.get(c.CONF_GRID_INVERT, False)),
        production_entities=tuple(dict.fromkeys(e for e in production if e)),
        production_includes_battery=bool(data.get(c.CONF_PRODUCTION_INCLUDES_BATTERY, False)),
        battery_entity=_entity(data, c.CONF_BATTERY_CONSUMPTION_ENTITY_ID),
        battery_invert=bool(data.get(c.CONF_BATTERY_INVERT, False)),
        soc_entity=_entity(data, c.CONF_BATTERY_SOC_ENTITY_ID),
        battery_charge_power_w=max(charge, 0.0) if charge is not None else None,
        min_interval=timedelta(seconds=max(_required(data, c.CONF_MIN_INTERVAL_SEC, c.DEFAULT_MIN_INTERVAL_SEC), 1)),
        heartbeat=timedelta(seconds=max(_required(data, c.CONF_HEARTBEAT_SEC, c.DEFAULT_HEARTBEAT_SEC), 1)),
        input_max_age=_optional_age(data, c.CONF_INPUT_MAX_AGE_SEC, c.DEFAULT_INPUT_MAX_AGE_SEC),
        soc_max_age=_optional_age(data, c.CONF_SOC_MAX_AGE_SEC, c.DEFAULT_SOC_MAX_AGE_SEC),
        on_change_only=on_change_only,
        hold=_seconds(data, c.CONF_HOLD_SEC, c.DEFAULT_HOLD_SEC),
        smoothing=_seconds(data, c.CONF_SMOOTHING_SEC, c.DEFAULT_SMOOTHING_SEC),
        limits=Limits(
            max_power_w=_required(data, c.CONF_MAX_POWER_W, c.DEFAULT_MAX_POWER_W),
            balance_tolerance_w=_required(data, c.CONF_BALANCE_TOLERANCE_W, c.DEFAULT_BALANCE_TOLERANCE_W),
        ),
    )


def device_uid(data: Mapping[str, Any]) -> str:
    """Storage key of a device entry: its `unique_id`."""
    uid = data.get(c.CONF_UNIQUE_ID)
    if not isinstance(uid, str) or not uid:
        raise _error(f"{c.CONF_UNIQUE_ID} is required")
    return uid


def device_slug(data: Mapping[str, Any]) -> str:
    """Frozen slug of a device entry (computed from the name if it is missing)."""
    slug = data.get(c.CONF_SLUG)
    if isinstance(slug, str) and slug:
        return slug
    return c.slugify_name(str(data.get(c.CONF_NAME) or ""))


def _goal(data: Mapping[str, Any]) -> GoalSpec | None:
    if not data.get(c.CONF_GOAL_ENABLED):
        return None
    if _template(data, c.CONF_GOAL_NEEDED_TEMPLATE) is None or _template(data, c.CONF_GOAL_DONE_TEMPLATE) is None:
        raise _error("a goal needs both the needed and the done template")
    latest = parse_time(data.get(c.CONF_GOAL_LATEST_START), c.CONF_GOAL_LATEST_START)
    until = parse_time(data.get(c.CONF_GOAL_FORCE_UNTIL), c.CONF_GOAL_FORCE_UNTIL)
    surplus_use = data.get(c.CONF_GOAL_SURPLUS_USE) or c.DEFAULT_GOAL_SURPLUS_USE
    try:
        use = SurplusUse(surplus_use)
    except ValueError:
        raise _error(f"{c.CONF_GOAL_SURPLUS_USE} must be always or while_pending") from None
    return GoalSpec(
        latest_start=latest,
        force_until=until,
        max_forced=timedelta(
            minutes=max(_required(data, c.CONF_GOAL_MAX_FORCED_MIN, c.DEFAULT_GOAL_MAX_FORCED_MIN), 0)
        ),
        surplus_use=use,
        has_force_condition=_template(data, c.CONF_GOAL_FORCE_TEMPLATE) is not None,
    )


def _max_runtime(data: Mapping[str, Any]) -> timedelta | None:
    value = _number(data, c.CONF_MAX_DAILY_RUNTIME)
    if value is None or value <= 0:
        return None
    return timedelta(minutes=value)


def device_spec(data: Mapping[str, Any]) -> DeviceSpec:
    """Build a device spec from device entry data (9.3-9.5)."""
    device_type = data.get(c.CONF_DEVICE_TYPE)
    if device_type not in c.DEVICE_TYPES:
        raise _error(f"unknown device type {device_type!r}")
    kind = Kind(device_type)
    uid = device_uid(data)
    name = str(data.get(c.CONF_NAME) or uid)
    selfreg_kind = kind is Kind.SELF_REGULATING
    nominal = _required(data, c.CONF_NOMINAL_POWER, c.DEFAULT_SELFREG_NOMINAL_POWER if selfreg_kind else None)
    if nominal <= 0:
        raise _error(f"{c.CONF_NOMINAL_POWER} must be greater than 0")
    entity_id = None if selfreg_kind else _entity(data, c.CONF_ENTITY_ID)
    if not selfreg_kind and entity_id is None:
        raise _error(f"{c.CONF_ENTITY_ID} is required")
    power_sensor = _entity(data, c.CONF_POWER_SENSOR_ENTITY_ID)
    if selfreg_kind and power_sensor is None:
        raise _error(f"{c.CONF_POWER_SENSOR_ENTITY_ID} is required for a self-regulating device")

    variable = selfreg = None
    zero = timedelta(0)
    if selfreg_kind:
        timing = Timing(zero, zero, zero, zero, zero, zero)
        max_w = _required(data, c.CONF_POWER_MAX, c.DEFAULT_SELFREG_POWER_MAX)
        if max_w <= nominal:
            raise _error(f"{c.CONF_POWER_MAX} must be greater than {c.CONF_NOMINAL_POWER}")
        selfreg = SelfRegSpec(
            max_w=max_w,
            feed_interval=timedelta(seconds=max(_required(data, c.CONF_FEED_INTERVAL_SEC, 5), 1)),
            idle_release=_minutes(data, c.CONF_IDLE_RELEASE_MIN, c.DEFAULT_IDLE_RELEASE_MIN),
            hook_start_delay=_minutes(data, c.CONF_DELAY_ACTIVATE_MIN, c.DEFAULT_SELFREG_DELAY_ACTIVATE_MIN),
            hook_stop_delay=_minutes(data, c.CONF_DELAY_DEACTIVATE_MIN, c.DEFAULT_SELFREG_DELAY_DEACTIVATE_MIN),
            has_feed=bool(_actions(data, c.CONF_FEED_ACTIONS)),
            has_hooks=bool(_actions(data, c.CONF_ACTIVATE_ACTIONS) or _actions(data, c.CONF_DEACTIVATE_ACTIONS)),
        )
    else:
        timing = Timing(
            activate_delay=_minutes(data, c.CONF_DELAY_ACTIVATE_MIN, 0),
            min_on=_minutes(data, c.CONF_ONTIME_DURATION_MIN, c.DEFAULT_ONTIME_DURATION_MIN),
            deactivate_delay=_minutes(data, c.CONF_DELAY_DEACTIVATE_MIN, 0),
            min_off=_minutes(data, c.CONF_OFFTIME_DURATION_MIN, 0),
            ramp_grace=_minutes(data, c.CONF_RAMP_GRACE_MIN, c.DEFAULT_RAMP_GRACE_MIN),
            external_override=_minutes(data, c.CONF_EXTERNAL_OVERRIDE_MIN, c.DEFAULT_EXTERNAL_OVERRIDE_MIN),
        )
    if kind is Kind.VARIABLE:
        max_w = _required(data, c.CONF_POWER_MAX)
        step = _required(data, c.CONF_POWER_STEP, c.DEFAULT_POWER_STEP)
        divide = _required(data, c.CONF_POWER_DIVIDE_FACTOR, c.DEFAULT_POWER_DIVIDE_FACTOR)
        if max_w <= nominal:
            raise _error(f"{c.CONF_POWER_MAX} must be greater than {c.CONF_NOMINAL_POWER}")
        if step <= 0:
            raise _error(f"{c.CONF_POWER_STEP} must be greater than 0")
        if divide < 1:
            raise _error(f"{c.CONF_POWER_DIVIDE_FACTOR} must be at least 1")
        variable = VariableSpec(
            max_w=max_w,
            step_w=step,
            power_hold=_minutes(data, c.CONF_DURATION_POWER_MIN, 0),
            divide=divide,
            has_power_entity=_entity(data, c.CONF_POWER_ENTITY_ID) is not None,
        )

    return DeviceSpec(
        uid=uid,
        slug=device_slug(data),
        name=name,
        kind=kind,
        entity_id=entity_id,
        power_sensor=power_sensor,
        nominal_w=nominal,
        timing=timing,
        standby_w=0.0 if selfreg_kind else max(_required(data, c.CONF_STANDBY_POWER, 0), 0.0),
        max_daily_runtime=None if selfreg_kind else _max_runtime(data),
        goal=None if selfreg_kind else _goal(data),
        variable=variable,
        selfreg=selfreg,
    )
