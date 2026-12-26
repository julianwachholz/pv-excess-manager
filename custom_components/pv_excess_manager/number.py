"""Priority and Minimum battery SOC numbers (section 6, 9.8)."""

import math
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE
from homeassistant.exceptions import ServiceValidationError

from . import const as c
from .entity import PVEMEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .hub import DeviceHandle, Hub

PLATFORM = "number"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the numbers of a device entry."""
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        return
    hub = hass.data[c.DATA_HUB]
    handle = hub.devices.get(entry.data.get(c.CONF_UNIQUE_ID, ""))
    if handle is None:
        return
    async_add_entities([PriorityNumber(hub, handle), MinSocNumber(hub, handle)])


class _PolicyNumber(PVEMEntity, RestoreNumber):
    """Manual base value of a policy; a template may override it (section 6)."""

    _key: str
    _default: float

    def __init__(self, hub: Hub, handle: DeviceHandle) -> None:
        super().__init__(hub, self._key, handle=handle, platform=PLATFORM)
        initial = handle.data.get(self._key)
        try:
            self._attr_native_value = float(initial) if initial is not None else self._default
        except TypeError, ValueError:
            self._attr_native_value = self._default

    async def async_added_to_hass(self) -> None:
        """Restore the last value (initial value from entry data otherwise) and hand it to the hub."""
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = last.native_value
        self.hub.set_number(self.uid or "", self._key, float(self._attr_native_value or 0), None, written=False)
        await super().async_added_to_hass()

    def _write_keys(self) -> tuple[Any, Any]:
        return (self._attr_native_value, None)

    async def async_set_native_value(self, value: float) -> None:
        """Write a new value (by a user, an automation or a script; recorded as `setting_changed`)."""
        if not math.isfinite(value):  # the range check of number.set_value lets NaN through
            raise ServiceValidationError(
                translation_domain=c.DOMAIN,
                translation_key="invalid_number",
                translation_placeholders={"value": str(value)},
            )
        self._attr_native_value = value
        self.async_write_ha_state()
        self.hub.set_number(self.uid or "", self._key, float(value), self._context, written=True)


class PriorityNumber(_PolicyNumber):
    """Priority in the cascade (lower number = higher priority)."""

    _key = c.CONF_PRIORITY
    _default = float(c.DEFAULT_PRIORITY)
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX


class MinSocNumber(_PolicyNumber):
    """Minimum battery SOC for starts and increases."""

    _key = c.CONF_BATTERY_MIN_SOC
    _default = c.DEFAULT_BATTERY_MIN_SOC
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _attr_native_unit_of_measurement = PERCENTAGE
