"""Base entity: device info, coordinator wiring, explicit entity ids, change-only writes (7.2, 9.8)."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import const as c
from .core import CycleResult

if TYPE_CHECKING:
    from .hub import DeviceHandle, Hub


def main_device_info() -> DeviceInfo:
    """Device of the main entry."""
    return DeviceInfo(
        entry_type=DeviceEntryType.SERVICE,
        identifiers={(c.DOMAIN, c.MAIN_UNIQUE_ID)},
        name=c.NAME,
        manufacturer=c.AUTHOR,
        model=c.NAME,
    )


def device_info(handle: DeviceHandle) -> DeviceInfo:
    """Device of a device entry; the identifier is frozen in the entry data."""
    identifier = handle.data.get(c.CONF_DEVICE_IDENTIFIER) or handle.uid
    return DeviceInfo(
        entry_type=DeviceEntryType.SERVICE,
        identifiers={(c.DOMAIN, str(identifier))},
        name=f"{c.NAME}: {handle.spec.name}",
        manufacturer=c.AUTHOR,
        model=c.NAME,
    )


class PVEMEntity(CoordinatorEntity[DataUpdateCoordinator[CycleResult | None]]):
    """
    Base of every entity of the integration.

    Subclasses set their attributes in `_update(result)` and describe what they show with `_write_keys()`:
    a change of the first key writes the state at once; a change of the second key only every
    `_minor_write_interval` (None = at once as well).
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _minor_write_interval: timedelta | None = None

    def __init__(self, hub: Hub, key: str, *, handle: DeviceHandle | None, platform: str) -> None:
        super().__init__(hub.coordinator)
        self.hub = hub
        self.handle = handle
        self.uid = handle.uid if handle is not None else None
        self._attr_translation_key = key
        if handle is not None:
            self.slug = handle.spec.slug
            self._attr_unique_id = f"{c.DOMAIN}_{c.device_entity_key(self.slug, key)}"
            self._attr_device_info = device_info(handle)
        else:
            self.slug = ""
            self._attr_unique_id = f"{c.DOMAIN}_{key}"
            self._attr_device_info = main_device_info()
        self.entity_id = f"{platform}.{self._attr_unique_id}"
        self._attr_extra_state_attributes = {}
        self._written: tuple[Any, Any] | None = None
        self._written_at: datetime | None = None

    @property
    def available(self) -> bool:
        """Entities never become unavailable because of a refresh."""
        return True

    async def async_added_to_hass(self) -> None:
        """Show the latest result at once."""
        await super().async_added_to_hass()
        self._update(self.hub.result)

    async def async_update(self) -> None:
        """`homeassistant.update_entity`: schedule a cycle, never refresh the coordinator."""
        self.hub.schedule_cycle()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update(self.coordinator.data)
        self._write_if_changed()

    def _update(self, result: CycleResult | None) -> None:
        """Set the entity's attributes from a cycle result."""

    def _write_keys(self) -> tuple[Any, Any]:
        return (None, None)

    @callback
    def _write_if_changed(self) -> None:
        if self.hass is None:
            return
        keys = self._write_keys()
        now = dt_util.utcnow()
        written = self._written
        if written is not None and keys == written:
            return
        minor_only = written is not None and keys[0] == written[0]
        interval = self._minor_write_interval
        recent = self._written_at is not None and interval is not None and now - self._written_at < interval
        if minor_only and recent:
            return
        self.async_write_ha_state()

    @callback
    def async_write_ha_state(self) -> None:
        """Remember what was written, so the next coordinator update writes only on change."""
        self._written = self._write_keys()
        self._written_at = dt_util.utcnow()
        super().async_write_ha_state()
