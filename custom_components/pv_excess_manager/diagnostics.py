"""
Diagnostics of the main entry and of device entries (7.4).

The main entry shows the inputs, frames, data-status counters, every device, the decision log and the capture of
the last 30 minutes in the replay input format (10.4). A device entry shows its spec, runtime, observation,
policy values, explanation and recent decisions. Device actions are redacted.

The engine's capture holds only what was ingested in the window, and the hub ingests a controlled entity's on-state
and an on-change-only input only when they change. So the capture starts with `initial` items: the state at the
window start of every input and controlled entity that has none in the window (it did not change, so its current
state is that state), and for a controlled entity that switched in the window the state before its first switch.
"""

import dataclasses
import math
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from enum import Enum
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.util import dt as dt_util

from . import const as c
from .core import Frame, Reading
from .core.reasons import format_reason
from .core.snapshot import pv_role
from .inputs import build_observation, on_state, parse_power, parse_soc

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .hub import DeviceHandle, Hub

TO_REDACT = {c.CONF_ACTIVATE_ACTIONS, c.CONF_DEACTIVATE_ACTIONS, c.CONF_FEED_ACTIONS}
DEVICE_DECISIONS = 50


def jsonable(value: Any) -> Any:  # noqa: PLR0911
    """Convert specs, runtimes, frames and explanations into JSON-safe values."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, tzinfo):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, set | frozenset):
        return sorted(jsonable(v) for v in value)
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return repr(value)


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Diagnostics of the main entry or of a device entry."""
    hub: Hub = hass.data[c.DATA_HUB]
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        return _main(hass, hub, entry)
    return _device(hass, hub, entry)


def _entry(entry: ConfigEntry) -> dict[str, Any]:
    return {
        "title": entry.title,
        "version": entry.version,
        "minor_version": entry.minor_version,
        "data": jsonable(dict(entry.data)),
    }


def _frame(frame: Frame | None) -> dict[str, Any] | None:
    return jsonable(frame) if frame is not None else None


def _main(hass: HomeAssistant, hub: Hub, entry: ConfigEntry) -> dict[str, Any]:
    engine = hub.engine
    state = engine.state if engine is not None else None
    counters = hub.status_counters
    return {
        "entry": _entry(entry),
        "spec": jsonable(hub.main),
        "hub": {
            "started": hub.started,
            "active": hub.main is not None and hub.engine is not None and hub.started and not hub.stopping,
            "stopping": hub.stopping,
            "cycles": hub.cycles,
            "devices": len(hub.devices),
            "data_status": state.data_status.value if state else None,
            "started_at": jsonable(state.started_at) if state else None,
            "last_ok_at": jsonable(state.last_ok_at) if state else None,
            "last_step_at": jsonable(state.last_step_at) if state else None,
            "last_switch_at": jsonable(state.last_switch_at) if state else None,
            "goal_day": jsonable(state.goal_day) if state else None,
            "production_untrusted": state.production_untrusted if state else None,
            "balance_failing_since": jsonable(state.balance_failing_since) if state else None,
            "unallocated_w": jsonable(hub.result.unallocated_w) if hub.result else None,
            "on_change_only": sorted(hub.on_change_only),
            "unknown_source": sorted(hub.unknown_source),
        },
        "inputs": _inputs(hass, hub),
        "frames": {
            "last_accepted": _frame(state.last_frame if state else None),
            "last_rejected": _frame(engine.builder.last_rejected_frame if engine else None),
        },
        "data_status_counters": {
            "since": jsonable(counters.since),
            "minutes": {status: round(seconds / 60, 2) for status, seconds in counters.seconds.items()},
            "hold_episodes": counters.hold_episodes,
        },
        "devices": {uid: _device_summary(hub, handle) for uid, handle in hub.devices.items()},
        "decision_log": hub.decision_log(None, everything=True, limit=c.DECISION_LOG_MAX_LIMIT),
        "store": {
            "key": c.STORAGE_KEY,
            "version": c.STORAGE_VERSION,
            "minor_version": c.STORAGE_MINOR_VERSION,
            "writes": hub.store.writes,
        },
        "capture": _capture(hass, hub),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _item_time(item: Mapping[str, Any]) -> datetime | None:
    stamp = item.get("reported") if item.get("type") == "reading" else item.get("at")
    return dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None


def _reading_item(reading: Reading) -> dict[str, Any]:
    return {
        "type": "reading",
        "entity_id": reading.entity_id,
        "value": reading.value,
        "reported": _iso(reading.reported),
        "quality": reading.quality.value,
        "raw": reading.raw,
        "initial": True,
    }


def _ingested(hub: Hub) -> dict[str, tuple[bool, bool]]:
    """Every entity the hub ingests as a reading: entity id -> (is the SOC, invert), as the hub parses it."""
    main = hub.main
    if main is None:
        return {}
    entities = {main.grid_entity: (False, main.grid_invert)}
    if main.battery_entity:
        entities.setdefault(main.battery_entity, (False, main.battery_invert))
    if main.soc_entity:
        entities.setdefault(main.soc_entity, (True, False))
    for entity_id in main.production_entities:
        entities.setdefault(entity_id, (False, False))
    for handle in hub.devices.values():
        if handle.spec.power_sensor:
            entities.setdefault(handle.spec.power_sensor, (False, False))
    return entities


def _capture(hass: HomeAssistant, hub: Hub) -> list[dict[str, Any]]:
    """
    Return the engine's capture, preceded by the state at the window start of what it does not show (`initial`).

    An input without a reading in the window gets its current reading (with its real `last_reported`, so a stale
    input stays stale). A controlled entity without an on-state in the window gets its current on-state at its
    real `last_changed`. A controlled entity whose first on-state in the window comes after the window start was
    in the other state before (the hub ingests changes only); that item is marked `inferred`.
    """
    engine = hub.engine
    if engine is None:
        return []
    items = engine.capture()
    times = [at for at in map(_item_time, items) if at is not None]
    if not times:
        return items
    start = min(times)
    read = {item["entity_id"] for item in items if item.get("type") == "reading"}
    first_on: dict[str, Mapping[str, Any]] = {}
    for item in items:
        if item.get("type") == "on_state":
            first_on.setdefault(item["entity_id"], item)
    initial: list[dict[str, Any]] = []
    for entity_id, (is_soc, invert) in _ingested(hub).items():
        if entity_id in read:
            continue
        state = hass.states.get(entity_id)
        reading = parse_soc(state, entity_id) if is_soc else parse_power(state, entity_id, invert=invert)
        initial.append(_reading_item(reading))
    controlled = sorted({h.spec.entity_id for h in hub.devices.values() if h.spec.entity_id})
    for entity_id in controlled:
        first = first_on.get(entity_id)
        if first is None:
            state = hass.states.get(entity_id)
            at = state.last_changed if state is not None else start
            item = {"type": "on_state", "entity_id": entity_id, "is_on": on_state(state), "at": _iso(at)}
            initial.append({**item, "initial": True})
            continue
        first_at = _item_time(first)
        if isinstance(first.get("is_on"), bool) and first_at is not None and first_at > start:
            item = {"type": "on_state", "entity_id": entity_id, "is_on": not first["is_on"], "at": _iso(start)}
            initial.append({**item, "initial": True, "inferred": True})
    return initial + items


def _input_roles(hub: Hub) -> dict[str, str]:
    main = hub.main
    if main is None:
        return {}
    roles = {"grid": main.grid_entity}
    if main.battery_entity:
        roles["battery"] = main.battery_entity
    if main.soc_entity:
        roles["soc"] = main.soc_entity
    for entity_id in main.production_entities:
        roles[pv_role(entity_id)] = entity_id
    return roles


def _inputs(hass: HomeAssistant, hub: Hub) -> dict[str, Any]:
    """Every main input: raw state, unit, `last_reported`, the engine's quality and the on-change-only flag."""
    evaluated = hub.result.snapshot.inputs if hub.result is not None else {}
    inputs: dict[str, Any] = {}
    for role, entity_id in _input_roles(hub).items():
        state = hass.states.get(entity_id)
        reading = evaluated.get(role)
        inputs[role] = {
            "entity_id": entity_id,
            "raw": state.state if state is not None else None,
            "unit": state.attributes.get("unit_of_measurement") if state is not None else None,
            "last_reported": jsonable(state.last_reported) if state is not None else None,
            "value": jsonable(reading.value) if reading is not None else None,
            "quality": reading.quality.value if reading is not None else None,
            "on_change_only": entity_id in hub.on_change_only,
        }
    return inputs


def _explanation(hub: Hub, uid: str) -> dict[str, Any] | None:
    result = hub.result
    explanation = result.explanations.get(uid) if result is not None else None
    if explanation is None:
        return None
    tz = hub.main.tz if hub.main is not None else dt_util.get_default_time_zone()
    data = jsonable(explanation)
    data["message"] = format_reason(explanation.reason, explanation.params, tz)
    return data


def _device_summary(hub: Hub, handle: DeviceHandle) -> dict[str, Any]:
    runtime = hub.runtime(handle.uid)
    return {
        "name": handle.spec.name,
        "kind": handle.spec.kind.value,
        "managed": handle.managed,
        "runtime": jsonable(runtime),
        "explanation": _explanation(hub, handle.uid),
    }


def _device(hass: HomeAssistant, hub: Hub, entry: ConfigEntry) -> dict[str, Any]:
    uid = entry.data.get(c.CONF_UNIQUE_ID)
    handle = hub.devices.get(uid) if isinstance(uid, str) else None
    data: dict[str, Any] = {"entry": _entry(entry), "migrated_from": jsonable(entry.data.get(c.CONF_MIGRATED_FROM))}
    if handle is None:
        data["loaded"] = False
        return async_redact_data(data, TO_REDACT)
    policy = handle.policy
    observed = build_observation(
        hass,
        handle.spec,
        managed=bool(handle.managed),
        contexts=hub.contexts,
        now=dt_util.utcnow(),
        power_entity=handle.power_entity,
    )
    data.update(
        {
            "loaded": True,
            "spec": jsonable(handle.spec),
            "managed": handle.managed,
            "number_priority": handle.priority,
            "number_min_soc": handle.min_soc,
            "runtime": jsonable(hub.runtime(handle.uid)),
            "observed": jsonable(observed),
            "policy": {
                "values": jsonable(policy.last),
                "failing": list(policy.failing_keys),
                "errors_since": jsonable(policy.errors_since),
            },
            "budget_w": jsonable(hub.result.budgets.get(handle.uid)) if hub.result is not None else None,
            "explanation": _explanation(hub, handle.uid),
            "decisions": hub.decision_log(handle.uid, everything=False, limit=DEVICE_DECISIONS),
        }
    )
    return async_redact_data(data, TO_REDACT)
