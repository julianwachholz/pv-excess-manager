"""
Home Assistant states -> core readings and observations (3.2, 3.4, 2.3).

Nothing here raises on bad data: every problem becomes a `Quality`.
"""

import logging
import math
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources
from homeassistant.util.unit_conversion import PowerConverter

from .const import CONTEXT_MEMORY, ON_CHANGE_ONLY_DOMAINS
from .core import DeviceSpec, Kind, Observed, Quality, Reading

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import Context, HomeAssistant, State

logger = logging.getLogger(__name__)

_bad_unit_logged: set[str] = set()

SOC_UNITS = frozenset({"%", None, ""})
NUMERIC_POWER_DOMAINS = frozenset({"number", "input_number"})


def _number(raw: str) -> float | None:
    try:
        value = float(raw)
    except TypeError, ValueError:
        return None
    return value if math.isfinite(value) else None


def _bad_unit(entity_id: str, unit: object) -> None:
    if entity_id not in _bad_unit_logged:
        _bad_unit_logged.add(entity_id)
        logger.warning("%s reports the unsupported unit %r; its readings are ignored", entity_id, unit)


def parse_power(state: State | None, entity_id: str, *, invert: bool) -> Reading:
    """Parse a power state into a reading in W, with the sign convention applied (3.2)."""
    if state is None:
        return Reading(entity_id, None, None, Quality.MISSING, "")
    raw = state.state
    reported = state.last_reported
    if raw in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return Reading(entity_id, None, reported, Quality.UNAVAILABLE, raw)
    value = _number(raw)
    if value is None:
        return Reading(entity_id, None, reported, Quality.NOT_NUMERIC, raw)
    unit = state.attributes.get("unit_of_measurement")
    if unit is not None and unit != "":
        if unit not in PowerConverter.VALID_UNITS:
            _bad_unit(entity_id, unit)
            return Reading(entity_id, None, reported, Quality.BAD_UNIT, raw)
        value = PowerConverter.convert(value, unit, UnitOfPower.WATT)
    if invert:
        value = -value
    return Reading(entity_id, value + 0.0, reported, Quality.OK, raw)  # + 0.0 turns -0.0 into 0.0


def parse_soc(state: State | None, entity_id: str) -> Reading:
    """Parse a state of charge in % (3.2); no conversion, no invert."""
    if state is None:
        return Reading(entity_id, None, None, Quality.MISSING, "")
    raw = state.state
    reported = state.last_reported
    if raw in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return Reading(entity_id, None, reported, Quality.UNAVAILABLE, raw)
    value = _number(raw)
    if value is None:
        return Reading(entity_id, None, reported, Quality.NOT_NUMERIC, raw)
    unit = state.attributes.get("unit_of_measurement")
    if unit not in SOC_UNITS:
        _bad_unit(entity_id, unit)
        return Reading(entity_id, None, reported, Quality.BAD_UNIT, raw)
    return Reading(entity_id, value + 0.0, reported, Quality.OK, raw)


def on_state(state: State | None) -> bool | None:
    """On/off of a controlled entity; `None` = no observation (3.2)."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    domain = state.domain
    if domain == "climate":
        return state.state != "off"
    if domain == "select":
        return state.state == "on"
    if state.state == "on":
        return True
    if state.state == "off":
        return False
    return None


def setpoint_of(state: State | None, divide: float) -> float | None:
    """Power level of a variable device's power entity in W (value x divide), if readable."""
    if state is None or state.domain not in NUMERIC_POWER_DOMAINS:
        return None
    value = _number(state.state)
    return value * divide if value is not None else None


class ContextTracker:
    """Remembers the contexts of our own service calls for `CONTEXT_MEMORY` (bounded set)."""

    def __init__(self, memory: timedelta = CONTEXT_MEMORY, max_size: int = 500) -> None:
        self._memory = memory
        self._max_size = max_size
        self._ids: OrderedDict[str, datetime] = OrderedDict()

    def add(self, context: Context, now: datetime) -> None:
        """Record one of our contexts."""
        self._prune(now)
        self._ids[context.id] = now
        self._ids.move_to_end(context.id)
        while len(self._ids) > self._max_size:
            self._ids.popitem(last=False)

    def is_ours(self, context: Context | None, now: datetime) -> bool:
        """Whether the context, or its parent, is one of ours."""
        if context is None:
            return False
        self._prune(now)
        return context.id in self._ids or (context.parent_id is not None and context.parent_id in self._ids)

    def _prune(self, now: datetime) -> None:
        while self._ids:
            oldest, at = next(iter(self._ids.items()))
            if now - at <= self._memory:
                break
            self._ids.pop(oldest)


def build_observation(  # noqa: PLR0913
    hass: HomeAssistant,
    spec: DeviceSpec,
    *,
    managed: bool,
    contexts: ContextTracker,
    now: datetime,
    power_entity: str | None = None,
) -> Observed:
    """Observation of one device from the state machine at cycle time (2.3)."""
    power = (
        parse_power(hass.states.get(spec.power_sensor), spec.power_sensor, invert=False) if spec.power_sensor else None
    )
    if spec.kind is Kind.SELF_REGULATING or spec.entity_id is None:
        return Observed(
            managed=managed, is_on=None, changed_at=None, changed_by_us=False, power=power, setpoint_w=None
        )
    state = hass.states.get(spec.entity_id)
    setpoint = None
    if spec.variable is not None and power_entity:
        setpoint = setpoint_of(hass.states.get(power_entity), spec.variable.divide)
    return Observed(
        managed=managed,
        is_on=on_state(state),
        changed_at=state.last_changed if state is not None else None,
        changed_by_us=state is not None and contexts.is_ours(state.context, now),
        power=power,
        setpoint_w=setpoint,
    )


def detect_on_change_only(hass: HomeAssistant, entity_ids: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """
    Split inputs by their providing integration (3.4).

    Returns `(on_change_only, unknown_source)`; entities without any source information are in both sets.
    """
    sources = entity_sources(hass)
    registry = er.async_get(hass)
    on_change: set[str] = set()
    unknown: set[str] = set()
    for entity_id in entity_ids:
        domain = sources.get(entity_id, {}).get("domain")
        if domain is None and (entry := registry.async_get(entity_id)) is not None:
            domain = entry.platform
        if domain is None:
            unknown.add(entity_id)
            on_change.add(entity_id)
        elif domain in ON_CHANGE_ONLY_DOMAINS:
            on_change.add(entity_id)
    return frozenset(on_change), frozenset(unknown)
