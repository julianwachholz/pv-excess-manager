"""Managed and Active switches (4.8, 4.9, 9.8)."""

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import const as c
from .core import CycleResult, Kind
from .core.reasons import format_reason
from .entity import PVEMEntity
from .inputs import on_state

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .hub import DeviceHandle, Hub

logger = logging.getLogger(__name__)

PLATFORM = "switch"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the Managed and Active switches of a device entry."""
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        return
    hub = hass.data[c.DATA_HUB]
    handle = hub.devices.get(entry.data.get(c.CONF_UNIQUE_ID, ""))
    if handle is None:
        return
    async_add_entities([ManagedSwitch(hub, handle), ActiveSwitch(hub, handle)])


class ManagedSwitch(PVEMEntity, SwitchEntity, RestoreEntity):
    """Hands a device to the integration (on) or leaves it alone completely (off)."""

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "managed", handle=handle, platform=PLATFORM)
        self._attr_is_on = bool(handle.data.get(c.CONF_INITIAL_MANAGED, False))

    async def async_added_to_hass(self) -> None:
        """Restore the last state; without one use `initial_managed` (False for new devices)."""
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self._attr_is_on = last.state == STATE_ON
        self.hub.set_managed(self.uid or "", bool(self._attr_is_on), toggled=False)
        await super().async_added_to_hass()

    def _write_keys(self) -> tuple[Any, Any]:
        return (self._attr_is_on, None)

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Manage the device."""
        self._set(on=True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Hand the device over completely."""
        self._set(on=False)

    def _set(self, *, on: bool) -> None:
        self._attr_is_on = on
        self.async_write_ha_state()
        self.hub.set_managed(self.uid or "", on, toggled=True)


class ActiveSwitch(PVEMEntity, SwitchEntity):
    """Shows whether the device runs; on/off switch it manually (basic/variable)."""

    _unrecorded_attributes = frozenset(
        {
            "explanation",
            "effective_priority",
            "is_managed",
            "is_active",
            "is_locked",
            "is_usable",
            "current_power",
            "requested_power",
            "power_nominal",
            "power_max",
            "locked_until",
            "power_locked_until",
            "battery_min_soc",
            "battery_soc",
            "device_name",
            "can_change_power",
        }
    )
    _minor_write_interval = c.STATUS_WRITE_MIN

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, "active", handle=handle, platform=PLATFORM)
        # the 0.x entity id pattern (doubled prefix) is kept
        self.entity_id = f"{PLATFORM}.{c.DOMAIN}_{self._attr_unique_id}"
        self._attr_is_on = False

    def _update(self, result: CycleResult | None) -> None:
        handle = self.hub.devices.get(self.uid or "", self.handle)
        if handle is None:
            return
        spec = handle.spec
        rt = self.hub.runtime(spec.uid)
        if spec.kind is Kind.SELF_REGULATING:
            self._attr_is_on = bool(rt and rt.feed.charging)
        elif spec.entity_id is not None and self.hass is not None:
            observed = on_state(self.hass.states.get(spec.entity_id))
            self._attr_is_on = observed if observed is not None else bool(rt and rt.last_seen_on)
        explanation = result.explanations.get(spec.uid) if result is not None else None
        policy = handle.policy.last
        now = dt_util.utcnow()
        tz = self.hub.main.tz if self.hub.main is not None else dt_util.get_default_time_zone()
        locked = rt is not None and rt.locked_until is not None and rt.locked_until > now
        attrs: dict[str, Any] = {
            "reason": explanation.reason.value if explanation else None,
            "explanation": format_reason(explanation.reason, explanation.params, tz) if explanation else None,
            "effective_priority": explanation.priority if explanation else int(handle.priority),
            "is_managed": bool(handle.managed),
            "is_active": self._attr_is_on,
            "is_locked": locked,
            "is_usable": policy.usable if policy else None,
            "current_power": rt.last_power_w if rt else None,
            "requested_power": rt.setpoint_w if rt and spec.kind is Kind.VARIABLE else spec.nominal_w,
            "power_nominal": spec.nominal_w,
            "locked_until": rt.locked_until.isoformat() if locked and rt and rt.locked_until else None,
            "battery_min_soc": policy.min_soc if policy else handle.min_soc,
            "battery_soc": result.snapshot.soc if result else None,
            "device_name": spec.name,
        }
        if spec.variable is not None:
            attrs["can_change_power"] = True
            attrs["power_max"] = spec.variable.max_w
            hold = rt.power_locked_until if rt else None
            attrs["power_locked_until"] = hold.isoformat() if hold and hold > now else None
        self._attr_extra_state_attributes = attrs

    def _write_keys(self) -> tuple[Any, Any]:
        # state, reason, managed and lock at once; measurements and the explanation only every STATUS_WRITE_MIN
        attrs = self._attr_extra_state_attributes or {}
        main = tuple(attrs.get(key) for key in ("reason", "is_managed", "locked_until", "power_locked_until"))
        return ((self._attr_is_on, *main), repr(attrs))

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Switch the device on manually (lock: max(external override, min on))."""
        self._manual(on=True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Switch the device off manually (lock: max(external override, min off))."""
        self._manual(on=False)

    def _manual(self, *, on: bool) -> None:
        handle = self.hub.devices.get(self.uid or "", self.handle)
        if handle is None:
            return
        if handle.spec.kind is Kind.SELF_REGULATING:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="self_regulating_active")
        if not self.hub.manual(handle.uid, on=on):
            logger.info(
                "%s: not switched %s manually (not managed, unavailable or not running yet)",
                handle.spec.name,
                "on" if on else "off",
            )
