"""Sensors: main power sensors, data status, per-device status, goal, budget and daily runtime (7.2, 9.8)."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower, UnitOfTime
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DurationConverter

from . import const as c
from .core import CycleResult, DataStatus, GoalPhase, Kind, Phase, Reason
from .core.reasons import format_reason
from .entity import PVEMEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .hub import DeviceHandle, Hub

logger = logging.getLogger(__name__)

PLATFORM = "sensor"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors of a main or device entry."""
    hub = hass.data[c.DATA_HUB]
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        async_add_entities(
            [
                ManagedPowerSensor(hub),
                VirtualExcessSensor(hub),
                HouseConsumptionSensor(hub),
                GridImportSensor(hub),
                GridExportSensor(hub),
                SurplusSensor(hub),
                DataStatusSensor(hub),
            ]
        )
        return
    handle = hub.devices.get(entry.data.get(c.CONF_UNIQUE_ID, ""))
    if handle is None:
        return
    entities: list[PVEMSensor] = [DailyRuntimeSensor(hub, handle), StatusSensor(hub, handle)]
    stale: list[str] = []
    if handle.spec.goal is not None:
        entities.append(GoalSensor(hub, handle))
    else:
        stale.append(f"{c.DOMAIN}_{handle.spec.slug}_goal")
    if handle.spec.kind is Kind.SELF_REGULATING:
        entities.append(BudgetSensor(hub, handle))
    else:
        stale.append(f"{c.DOMAIN}_{handle.spec.slug}_budget")
    registry = er.async_get(hass)
    for unique_id in stale:  # entities that no longer apply (9.8)
        if entity_id := registry.async_get_entity_id(PLATFORM, c.DOMAIN, unique_id):
            registry.async_remove(entity_id)
    async_add_entities(entities)


class PVEMSensor(PVEMEntity, SensorEntity):
    """Base sensor; also carries the entity services (they only apply to some sensors)."""

    def __init__(self, hub: Hub, key: str, handle: DeviceHandle | None = None) -> None:
        super().__init__(hub, key, handle=handle, platform=PLATFORM)

    def _write_keys(self) -> tuple[Any, Any]:
        return (self._attr_native_value, None)

    async def async_reset_runtime(self) -> None:
        """Service `reset_device_runtime`: only on a Daily runtime sensor."""
        raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="wrong_service_target")

    async def async_reset_goal(self) -> None:
        """Service `reset_goal`: only on a goal sensor."""
        raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="wrong_service_target")


# --- main sensors -------------------------------------------------------------------------------------------


class _PowerSensor(PVEMSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0


class ManagedPowerSensor(_PowerSensor):
    """Measured, deduplicated draw of the managed devices; always numeric."""

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "managed_power")
        self.entity_id = f"{PLATFORM}.managed_power"
        self._attr_native_value = 0

    def _update(self, result: CycleResult | None) -> None:
        self._attr_native_value = round(result.snapshot.managed_now_w) if result else 0


class VirtualExcessSensor(_PowerSensor):
    """Frame pool (surplus plus managed draw); held in hold, 0 in stopped."""

    _unrecorded_attributes = frozenset({"pool_smoothed_w", "unallocated_w", "data_status"})
    _minor_write_interval = c.STATUS_WRITE_MIN

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "virtual_excess_power")
        self.entity_id = f"{PLATFORM}.virtual_excess_power"
        self._attr_native_value = 0  # numeric from the start: legacy templates read it without a default

    def _update(self, result: CycleResult | None) -> None:
        if result is None:
            return
        snapshot = result.snapshot
        pool = snapshot.pool_fast_w
        # 0 in stopped, and while starting (no accepted frame yet): templates keep a number to work with
        self._attr_native_value = 0 if snapshot.status is DataStatus.STOPPED or pool is None else round(pool)
        self._attr_extra_state_attributes = {
            "pool_smoothed_w": _rounded(snapshot.pool_w),
            "unallocated_w": _rounded(result.unallocated_w),
            "data_status": snapshot.status.value,
        }

    def _write_keys(self) -> tuple[Any, Any]:
        # the value and the data status at once; the drifting smoothed pool only every STATUS_WRITE_MIN
        attrs = self._attr_extra_state_attributes or {}
        return ((self._attr_native_value, attrs.get("data_status")), repr(attrs))


class _FrameSensor(_PowerSensor):
    """New main power sensors: unavailable in stopped, held values in hold, rounded to 1 W."""

    def __init__(self, hub: Hub, key: str) -> None:
        super().__init__(hub, key)
        self._stopped = False

    @property
    def available(self) -> bool:
        """Unavailable while the input data is stopped."""
        return not self._stopped

    def _value(self, result: CycleResult) -> float | None:
        raise NotImplementedError

    def _update(self, result: CycleResult | None) -> None:
        if result is None:
            return
        self._stopped = result.snapshot.status is DataStatus.STOPPED
        self._attr_native_value = None if self._stopped else _rounded(self._value(result))

    def _write_keys(self) -> tuple[Any, Any]:
        return ((self._attr_native_value, self._stopped), None)


class HouseConsumptionSensor(_FrameSensor):
    """House consumption (only with known, trusted production)."""

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "house_consumption")

    def _value(self, result: CycleResult) -> float | None:
        return result.snapshot.consumption_w


class GridImportSensor(_FrameSensor):
    """Grid import."""

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "grid_import")

    def _value(self, result: CycleResult) -> float | None:
        return result.snapshot.import_w


class GridExportSensor(_FrameSensor):
    """Grid export."""

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "grid_export")

    def _value(self, result: CycleResult) -> float | None:
        return result.snapshot.export_w


class SurplusSensor(_FrameSensor):
    """Surplus `-grid - battery`, signed."""

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "surplus")

    def _value(self, result: CycleResult) -> float | None:
        frame = result.snapshot.frame
        return frame.surplus_w if frame is not None else None


class DataStatusSensor(PVEMSensor):
    """Status of the input data with every input's value, age and quality."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [s.value for s in DataStatus]
    _unrecorded_attributes = frozenset({"inputs", "last_ok_at", "problems"})
    _minor_write_interval = c.STATUS_WRITE_MIN

    def __init__(self, hub: Hub) -> None:
        super().__init__(hub, "data_status")
        self._attr_native_value = DataStatus.STARTING.value

    def _update(self, result: CycleResult | None) -> None:
        if result is None:
            return
        snapshot = result.snapshot
        now = snapshot.at
        on_change = self.hub.on_change_only
        inputs: dict[str, Any] = {}
        for role, reading in snapshot.inputs.items():
            inputs[role] = {
                "entity": reading.entity_id,
                "value": reading.value,
                "age_s": round((now - reading.reported).total_seconds()) if reading.reported else None,
                "quality": reading.quality.value,
                "on_change_only": reading.entity_id in on_change,
            }
        engine = self.hub.engine
        last_ok = engine.state.last_ok_at if engine is not None else None
        self._attr_native_value = snapshot.status.value
        self._attr_extra_state_attributes = {
            "inputs": inputs,
            "last_ok_at": last_ok.isoformat() if last_ok else None,
            "problems": list(snapshot.problems),
        }

    def _write_keys(self) -> tuple[Any, Any]:
        attrs = self._attr_extra_state_attributes or {}
        return ((self._attr_native_value, tuple(attrs.get("problems", ()))), repr(attrs))


# --- device sensors -----------------------------------------------------------------------------------------


class StatusSensor(PVEMSensor):
    """Per-device phase with the reason code (recorded) and the full explanation (unrecorded)."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [p.value for p in Phase]
    _unrecorded_attributes = frozenset(
        {
            "explanation",
            "until",
            "pool_w",
            "pool_fast_w",
            "free_w",
            "claim_w",
            "keep_w",
            "credit_w",
            "budget_w",
            "effective_priority",
            "priority_source",
            "effective_min_soc",
            "min_soc_source",
            "claimed_by",
            "displaced",
            "power_unknown",
        }
    )
    _minor_write_interval = c.STATUS_WRITE_MIN

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "status", handle)
        self._until: str | None = None
        self._update(None)

    def _update(self, result: CycleResult | None) -> None:
        handle = self.hub.devices.get(self.uid or "", self.handle)
        explanation = result.explanations.get(self.uid or "") if result is not None else None
        tz = self.hub.main.tz if self.hub.main is not None else dt_util.get_default_time_zone()
        if result is None or explanation is None:
            reason = Reason.NOT_CONFIGURED if self.hub.main is None else Reason.DATA_STARTING
            self._attr_native_value = Phase.IDLE.value
            self._until = None
            self._attr_extra_state_attributes = {"reason": reason.value, "explanation": format_reason(reason, {}, tz)}
            return
        policy = handle.policy.last if handle is not None else None
        frame = result.snapshot.frame
        self._attr_native_value = explanation.phase.value
        self._until = explanation.until.isoformat() if explanation.until else None
        self._attr_extra_state_attributes = {
            "reason": explanation.reason.value,
            "explanation": format_reason(explanation.reason, explanation.params, tz),
            "until": self._until,
            "pool_w": _rounded(explanation.pool_w),
            "pool_fast_w": _rounded(explanation.pool_fast_w),
            "free_w": _rounded(explanation.free_w),
            "claim_w": _rounded(explanation.claim_w),
            "keep_w": _rounded(explanation.keep_w),
            "credit_w": _rounded(explanation.credit_w),
            "budget_w": _rounded(explanation.budget_w),
            "effective_priority": explanation.priority,
            "priority_source": "template" if policy and policy.priority_from_template else "number",
            "effective_min_soc": explanation.min_soc,
            "min_soc_source": "template" if policy and policy.min_soc_from_template else "number",
            "claimed_by": [[name, _rounded(w)] for name, w in explanation.claimed_by],
            "displaced": list(explanation.displaced),
            "power_unknown": frame is not None and (self.uid or "") in frame.power_unknown,
        }

    def _write_keys(self) -> tuple[Any, Any]:
        attrs = self._attr_extra_state_attributes or {}
        return ((self._attr_native_value, attrs.get("reason"), self._until), repr(attrs))


class GoalSensor(PVEMSensor):
    """Goal phase of a goal device."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [p.value for p in GoalPhase]
    _minor_write_interval = c.STATUS_WRITE_MIN

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "goal", handle)
        self._attr_native_value = GoalPhase.IDLE.value

    def _update(self, result: CycleResult | None) -> None:
        goal = result.goals.get(self.uid or "") if result is not None else None
        if goal is None:
            rt = self.hub.runtime(self.uid or "")
            goal = rt.goal if rt is not None else None
        spec = self.handle.spec.goal if self.handle is not None else None
        if goal is None or spec is None:
            return
        self._attr_native_value = goal.phase.value
        self._attr_extra_state_attributes = {
            "since": goal.since.isoformat() if goal.since else None,
            "latest_start": spec.latest_start.strftime("%H:%M") if spec.latest_start else None,
            "force_until": spec.force_until.strftime("%H:%M") if spec.force_until else None,
            "forced_runtime_min": round(goal.forced_runtime.total_seconds() / 60, 1),
            "max_forced_min": round(spec.max_forced.total_seconds() / 60),
            "forcing_closed": goal.forcing_closed,
            "carried_over": goal.carried_over,
        }

    def _write_keys(self) -> tuple[Any, Any]:
        # the forced runtime grows every cycle of a forced run: written with the rest, else every STATUS_WRITE_MIN
        attrs = dict(self._attr_extra_state_attributes or {})
        attrs.pop("forced_runtime_min", None)
        return ((self._attr_native_value, repr(attrs)), repr(self._attr_extra_state_attributes))

    async def async_reset_goal(self) -> None:
        """Service `reset_goal`."""
        self.hub.reset_goal(self.uid or "")


class BudgetSensor(_PowerSensor):
    """Budget handed to a self-regulating device."""

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "budget", handle)
        self._attr_native_value = 0

    def _update(self, result: CycleResult | None) -> None:
        if result is not None:
            self._attr_native_value = round(result.budgets.get(self.uid or "", 0.0))


class DailyRuntimeSensor(PVEMSensor, RestoreEntity):
    """View of the engine's `runtime_today` (s); restores for display and to seed the first start."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _minor_write_interval = timedelta(seconds=60)

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "daily_runtime", handle)
        self._attr_native_value = 0
        self._on = False

    async def async_added_to_hass(self) -> None:
        """Restore the last value and hand it to the hub as a runtime seed."""
        last = await self.async_get_last_state()
        if last is not None and last.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            seconds = _duration_seconds(last.state, last.attributes.get("unit_of_measurement"))
            if seconds is not None:
                self._attr_native_value = round(seconds)
                self.hub.seed_runtime(self.uid or "", seconds, last.last_changed)
        await super().async_added_to_hass()

    def _update(self, result: CycleResult | None) -> None:  # noqa: ARG002
        rt = self.hub.runtime(self.uid or "")
        if rt is None:
            return
        kind = self.handle.spec.kind if self.handle is not None else Kind.BASIC
        self._on = rt.feed.charging if kind is Kind.SELF_REGULATING else bool(rt.last_seen_on)
        self._attr_native_value = round(rt.runtime_today.total_seconds())

    def _write_keys(self) -> tuple[Any, Any]:
        value = self._attr_native_value
        written = self._written[1] if self._written else None
        reset = isinstance(value, int | float) and isinstance(written, int | float) and value < written
        return ((self._on, reset), value)

    async def async_reset_runtime(self) -> None:
        """Service `reset_device_runtime`."""
        self.hub.reset_runtime(self.uid or "")


def _rounded(value: float | None) -> float | None:
    return round(value) if value is not None else None


def _duration_seconds(state: str, unit: Any) -> float | None:
    try:
        value = float(state)
    except TypeError, ValueError:
        return None
    try:
        return DurationConverter.convert(value, unit or UnitOfTime.SECONDS, UnitOfTime.SECONDS)
    except Exception:  # noqa: BLE001 - an unknown unit is not restored
        logger.debug("Daily runtime state %s %s could not be converted", state, unit)
        return None
