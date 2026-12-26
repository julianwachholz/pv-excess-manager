"""Config entry migration from version 1 (0.5 and earlier) to version 2 (9.7)."""

import copy
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from . import const as c

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

logger = logging.getLogger(__name__)

MAIN_DEFAULTS: dict[str, Any] = {
    c.CONF_GRID_INVERT: False,
    c.CONF_BATTERY_INVERT: False,
    c.CONF_MIN_INTERVAL_SEC: c.DEFAULT_MIN_INTERVAL_SEC,
    c.CONF_HEARTBEAT_SEC: c.DEFAULT_HEARTBEAT_SEC,
    c.CONF_INPUT_MAX_AGE_SEC: c.DEFAULT_INPUT_MAX_AGE_SEC,
    c.CONF_SOC_MAX_AGE_SEC: c.DEFAULT_SOC_MAX_AGE_SEC,
    c.CONF_HOLD_SEC: c.DEFAULT_HOLD_SEC,
    c.CONF_SMOOTHING_SEC: c.DEFAULT_SMOOTHING_SEC,
    c.CONF_PRODUCTION_INCLUDES_BATTERY: False,
    c.CONF_MAX_POWER_W: c.DEFAULT_MAX_POWER_W,
    c.CONF_BALANCE_TOLERANCE_W: c.DEFAULT_BALANCE_TOLERANCE_W,
}

# Keys of a `phase_switching_wallbox` entry that the self-regulating device keeps; the rest goes to migrated_from.
WALLBOX_KEEP = (
    c.CONF_DEVICE_TYPE,
    c.CONF_NAME,
    c.CONF_UNIQUE_ID,
    c.CONF_SLUG,
    c.CONF_DEVICE_IDENTIFIER,
    c.CONF_INITIAL_MANAGED,
    c.CONF_POWER_SENSOR_ENTITY_ID,
    c.CONF_CHECK_USABLE_TEMPLATE,
    c.CONF_PRIORITY,
    c.CONF_BATTERY_MIN_SOC,
)


# Keys of a `variable` entry that an on/off device does not have.
VARIABLE_KEYS = (
    c.CONF_POWER_ENTITY_ID,
    c.CONF_POWER_MAX,
    c.CONF_POWER_STEP,
    c.CONF_DURATION_POWER_MIN,
    c.CONF_POWER_DIVIDE_FACTOR,
)
# Nominal power given to a version-1 device configured with 0 W (version 2 needs more than 0 W).
MIGRATED_MIN_NOMINAL_W = 1.0


@dataclass(frozen=True, slots=True)
class MigrationNote:
    """A persistent repair issue to create for the migrated entry."""

    key: str
    placeholders: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Version-2 entry data and the notes for the owner."""

    data: dict[str, Any]
    notes: list[MigrationNote]


def _number(value: Any) -> float | None:
    """Return a number from version-1 data (numbers or numeric strings); anything else gives None."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _format(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def _migrate_main(data: dict[str, Any]) -> None:
    production = data.pop(c.CONF_POWER_PRODUCTION_ENTITY_ID, None)
    data.setdefault(c.CONF_POWER_PRODUCTION_ENTITY_IDS, [production] if production else [])
    data.pop(c.CONF_REFRESH_PERIOD_SEC, None)
    data.pop(c.CONF_SUBSCRIBE_TO_EVENTS, None)
    for key, value in MAIN_DEFAULTS.items():
        data.setdefault(key, value)


def _migrate_runtime_goal(data: dict[str, Any], name: str) -> list[MigrationNote]:
    """`min_daily_runtime` + `offpeak_time` become a goal with the same effect (9.7)."""
    migrated = {key: data.pop(key) for key in (c.CONF_MIN_DAILY_RUNTIME, c.CONF_OFFPEAK_TIME) if key in data}
    if not migrated:
        return []
    data[c.CONF_MIGRATED_FROM] = {**(data.get(c.CONF_MIGRATED_FROM) or {}), **migrated}
    raw = migrated.get(c.CONF_MIN_DAILY_RUNTIME)
    offpeak = migrated.get(c.CONF_OFFPEAK_TIME)
    minutes = _number(raw)
    if raw is None or raw == "" or (minutes is not None and minutes <= 0):
        return []
    if minutes is not None and offpeak:
        n = _format(minutes)
        data.update(
            {
                c.CONF_GOAL_ENABLED: True,
                c.CONF_GOAL_NEEDED_TEMPLATE: f"{{{{ daily_runtime_min < {n} }}}}",
                c.CONF_GOAL_DONE_TEMPLATE: f"{{{{ daily_runtime_min >= {n} }}}}",
                c.CONF_GOAL_LATEST_START: offpeak,
                c.CONF_GOAL_MAX_FORCED_MIN: minutes,
                c.CONF_GOAL_SURPLUS_USE: c.DEFAULT_GOAL_SURPLUS_USE,
            }
        )
        return [MigrationNote(c.ISSUE_RUNTIME_GOAL_MIGRATED, {"name": name})]
    return [_incomplete(name, [key for key in (c.CONF_MIN_DAILY_RUNTIME, c.CONF_OFFPEAK_TIME) if migrated.get(key)])]


def _keep_former(data: dict[str, Any], keys: tuple[str, ...]) -> None:
    """Move `keys` into `migrated_from` (the owner sees the former values in the diagnostics)."""
    former = {key: data.pop(key) for key in keys if key in data}
    if former:
        data[c.CONF_MIGRATED_FROM] = {**(data.get(c.CONF_MIGRATED_FROM) or {}), **former}


def _repair_power(data: dict[str, Any]) -> list[str]:
    """
    Repair power settings that 0.4.x accepted and ran but version 2 refuses; return the changed fields.

    0.4.x allowed 0 W for the nominal power, the maximum power and the power step. It changed the power of a variable
    device only above its nominal power (so one with `power_max <= nominal_power` ran on/off) and stepped by 1 W when
    the step was 0. Version 2 would refuse to set up such an entry, so the device would be gone after the update.
    """
    fields: list[str] = []
    nominal = _number(data.get(c.CONF_NOMINAL_POWER))
    if nominal is not None and nominal <= 0:
        _keep_former(data, (c.CONF_NOMINAL_POWER,))
        data[c.CONF_NOMINAL_POWER] = nominal = MIGRATED_MIN_NOMINAL_W
        fields.append(c.CONF_NOMINAL_POWER)
    if data.get(c.CONF_DEVICE_TYPE) != c.DEVICE_VARIABLE:
        return fields
    power_max = _number(data.get(c.CONF_POWER_MAX))
    if power_max is not None and nominal is not None and power_max <= nominal:
        _keep_former(data, VARIABLE_KEYS)
        data[c.CONF_DEVICE_TYPE] = c.DEVICE_BASIC
        fields.append(c.CONF_POWER_MAX)
        return fields
    step = _number(data.get(c.CONF_POWER_STEP))
    if step is not None and step <= 0:
        _keep_former(data, (c.CONF_POWER_STEP,))
        data[c.CONF_POWER_STEP] = c.DEFAULT_POWER_STEP
        fields.append(c.CONF_POWER_STEP)
    return fields


def _incomplete(name: str, fields: list[str]) -> MigrationNote:
    return MigrationNote(c.ISSUE_MIGRATION_INCOMPLETE, {"name": name, "fields": ", ".join(fields)})


def _merge_notes(notes: list[MigrationNote]) -> list[MigrationNote]:
    """One issue per key (the issue id is the key plus the entry id): the fields of every incomplete note merged."""
    merged: list[MigrationNote] = []
    fields: list[str] = []
    name = ""
    for note in notes:
        if note.key == c.ISSUE_MIGRATION_INCOMPLETE:
            name = note.placeholders.get("name", "")
            fields.extend(f for f in note.placeholders.get("fields", "").split(", ") if f and f not in fields)
        else:
            merged.append(note)
    if fields:
        merged.append(_incomplete(name, fields))
    return merged


def _migrate_switched(data: dict[str, Any], name: str) -> list[MigrationNote]:
    """Migrate a `basic` or `variable` entry."""
    repaired = _repair_power(data)
    notes = [_incomplete(name, repaired)] if repaired else []
    data.setdefault(c.CONF_RAMP_GRACE_MIN, c.DEFAULT_RAMP_GRACE_MIN)
    data.setdefault(c.CONF_EXTERNAL_OVERRIDE_MIN, c.MIGRATED_EXTERNAL_OVERRIDE_MIN)
    if c.CONF_MAX_DAILY_RUNTIME in data:
        limit = _number(data[c.CONF_MAX_DAILY_RUNTIME])
        if limit is None or limit <= 0 or limit >= c.NO_LIMIT_DAILY_RUNTIME_MIN:
            data.pop(c.CONF_MAX_DAILY_RUNTIME)
    for key in (c.CONF_ACTIVATE_ACTIONS, c.CONF_DEACTIVATE_ACTIONS):
        if key in data and not data[key]:
            data.pop(key)
    data.pop(c.CONF_CHANGE_POWER_SERVICE, None)
    return _merge_notes(notes + _migrate_runtime_goal(data, name))


def _migrate_wallbox(
    data: dict[str, Any], name: str, platform_of: Callable[[str], str | None]
) -> tuple[dict[str, Any], list[MigrationNote]]:
    """`phase_switching_wallbox` becomes a `self_regulating` device fed with a budget."""
    min_current = _number(data.get(c.CONF_MIN_CURRENT)) or c.DEFAULT_WALLBOX_MIN_CURRENT
    max_current = _number(data.get(c.CONF_MAX_CURRENT)) or c.DEFAULT_WALLBOX_MAX_CURRENT
    voltage = _number(data.get(c.CONF_VOLTAGE)) or c.DEFAULT_WALLBOX_VOLTAGE
    goe = any(
        isinstance(entity_id, str) and entity_id and platform_of(entity_id) == c.GOECHARGER_PLATFORM
        for entity_id in (data.get(c.CONF_POWER_SENSOR_ENTITY_ID), data.get(c.CONF_ENTITY_ID))
    )
    migrated = {key: value for key, value in data.items() if key not in WALLBOX_KEEP}
    result = {key: data[key] for key in WALLBOX_KEEP if key in data}
    result.update(
        {
            c.CONF_DEVICE_TYPE: c.DEVICE_SELF_REGULATING,
            c.CONF_NOMINAL_POWER: min_current * voltage,
            c.CONF_POWER_MAX: max_current * voltage * 3,
            c.CONF_FEED_INTERVAL_SEC: c.DEFAULT_FEED_INTERVAL_SEC,
            c.CONF_IDLE_RELEASE_MIN: c.DEFAULT_IDLE_RELEASE_MIN,
            c.CONF_DELAY_ACTIVATE_MIN: c.DEFAULT_SELFREG_DELAY_ACTIVATE_MIN,
            c.CONF_DELAY_DEACTIVATE_MIN: c.DEFAULT_SELFREG_DELAY_DEACTIVATE_MIN,
            c.CONF_MIGRATED_FROM: migrated,
        }
    )
    if goe:
        result[c.CONF_FEED_ACTIONS] = copy.deepcopy(c.GOE_FEED_PRESET)
    notes = [MigrationNote(c.ISSUE_WALLBOX_MIGRATED, {"name": name})]
    if not result.get(c.CONF_POWER_SENSOR_ENTITY_ID):
        # 0.4.x computed the draw from the current; a self-regulating device needs a power sensor to be set up
        notes.append(_incomplete(name, [c.CONF_POWER_SENSOR_ENTITY_ID]))
    return result, notes


def migrate_v1_to_v2(data: Mapping[str, Any], *, platform_of: Callable[[str], str | None]) -> MigrationResult:
    """
    Convert version-1 entry data to version 2 (pure; `platform_of` looks up an entity's integration).

    Unknown device types only get the common keys; their setup still fails with `ConfigEntryError`.
    """
    result = copy.deepcopy(dict(data))
    name = str(result.get(c.CONF_NAME) or "")
    result[c.CONF_SLUG] = c.slugify_name(name)
    result[c.CONF_DEVICE_IDENTIFIER] = name
    device_type = result.get(c.CONF_DEVICE_TYPE)
    notes: list[MigrationNote] = []
    if device_type == c.DEVICE_MAIN:
        _migrate_main(result)
        return MigrationResult(result, notes)
    result[c.CONF_INITIAL_MANAGED] = True
    if device_type in (c.DEVICE_BASIC, c.DEVICE_VARIABLE):
        notes = _migrate_switched(result, name)
    elif device_type == c.DEVICE_PHASE_SWITCHING_WALLBOX:
        result, notes = _migrate_wallbox(result, name, platform_of)
    return MigrationResult(result, notes)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry; a downgrade (version above 2) is refused."""
    # Home Assistant itself refuses an entry newer than the flow's VERSION before it calls this (9.7 step 1 is kept
    # for completeness and for direct calls).
    if entry.version > c.CONFIG_VERSION:
        logger.error(
            "Config entry %s has version %s, newer than this release supports (%s); restore a backup or update",
            entry.title,
            entry.version,
            c.CONFIG_VERSION,
        )
        return False
    if entry.version == c.CONFIG_VERSION:
        return True

    registry = er.async_get(hass)

    def _platform_of(entity_id: str) -> str | None:
        return e.platform if (e := registry.async_get(entity_id)) else None

    data = {**entry.data, **entry.options}
    if data.get(c.CONF_DEVICE_TYPE) != c.DEVICE_MAIN and not data.get(c.CONF_UNIQUE_ID):
        data[c.CONF_UNIQUE_ID] = entry.entry_id
    result = migrate_v1_to_v2(data, platform_of=_platform_of)
    main = result.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN
    hass.config_entries.async_update_entry(
        entry,
        data=result.data,
        options={},
        version=c.CONFIG_VERSION,
        minor_version=c.CONFIG_MINOR_VERSION,
        unique_id=c.MAIN_UNIQUE_ID if main else result.data[c.CONF_UNIQUE_ID],
    )
    for note in result.notes:
        ir.async_create_issue(
            hass,
            c.DOMAIN,
            c.issue_id(note.key, entry.entry_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=note.key,
            translation_placeholders=note.placeholders,
        )
    logger.info("Migrated config entry %s to version %s", entry.title, c.CONFIG_VERSION)
    return True
