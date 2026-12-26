"""PV Excess Manager: runs surplus-powered devices by priority (setup and services, Appendix B)."""

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service
from homeassistant.helpers.start import async_at_started

from . import const as c
from .hub import Hub
from .migration import async_migrate_entry
from .specs import device_spec, device_uid

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.typing import ConfigType

logger = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(c.DOMAIN)

DECISION_LOG_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.entity_id,
        vol.Optional(c.ATTR_LIMIT, default=c.DECISION_LOG_DEFAULT_LIMIT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=c.DECISION_LOG_MAX_LIMIT)
        ),
    }
)

__all__ = ["async_migrate_entry", "async_remove_entry", "async_setup", "async_setup_entry", "async_unload_entry"]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:  # noqa: ARG001
    """Create the hub, load the stored state and register the services."""
    hub = Hub(hass)
    await hub.store.async_load()
    hass.data[c.DATA_HUB] = hub

    async def _reload(_call: ServiceCall) -> None:
        await _reload_entries(hass)

    service.async_register_admin_service(hass, c.DOMAIN, c.SERVICE_RELOAD, _reload)

    async def _decision_log(call: ServiceCall) -> ServiceResponse:
        return _get_decision_log(hass, call)

    hass.services.async_register(
        c.DOMAIN,
        c.SERVICE_GET_DECISION_LOG,
        _decision_log,
        schema=DECISION_LOG_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    service.async_register_platform_entity_service(
        hass,
        c.DOMAIN,
        c.SERVICE_RESET_DEVICE_RUNTIME,
        entity_domain=SENSOR_DOMAIN,
        func=_where_it_applies("async_reset_runtime"),
        schema=None,
    )
    service.async_register_platform_entity_service(
        hass,
        c.DOMAIN,
        c.SERVICE_RESET_GOAL,
        entity_domain=SENSOR_DOMAIN,
        func=_where_it_applies("async_reset_goal"),
        schema=None,
    )
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, hub.async_stop)
    async_at_started(hass, hub.async_start)
    return True


def _explicit_entity_ids(call: ServiceCall) -> set[str]:
    value = call.data.get(ATTR_ENTITY_ID)
    if isinstance(value, str):
        return {part.strip() for part in value.split(",")}
    return {str(item) for item in value} if isinstance(value, list | tuple | set) else set()


def _where_it_applies(method: str) -> Callable[[Entity, ServiceCall], Awaitable[None]]:
    """
    Run an entity service only on the sensors it applies to (reset runtime: Daily runtime; reset goal: Goal).

    A device or area target reaches every sensor of the device; the others are skipped. A sensor named explicitly
    as the target that does not apply still raises `wrong_service_target`.
    """

    async def run(entity: Entity, call: ServiceCall) -> None:
        try:
            await getattr(entity, method)()
        except ServiceValidationError:
            if entity.entity_id in _explicit_entity_ids(call):
                raise

    return run


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the main entry or a device entry."""
    hub = hass.data[c.DATA_HUB]
    device_type = entry.data.get(c.CONF_DEVICE_TYPE)
    if device_type == c.DEVICE_MAIN:
        hub.configure_main(entry.entry_id, entry.data)
    elif device_type in c.DEVICE_TYPES:
        await hub.async_upsert_device(entry.entry_id, entry.data, device_spec(entry.data))
    else:
        msg = f"Unknown device type {device_type!r}"
        raise ConfigEntryError(msg)
    entry.async_on_unload(entry.add_update_listener(_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, c.PLATFORMS)
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after its options were saved; the hub keeps runtime by uid."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an entry; device runtime stays in memory."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, c.PLATFORMS)
    if not unloaded:
        return False
    hub = hass.data[c.DATA_HUB]
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        hub.unload_main()
    elif isinstance(uid := entry.data.get(c.CONF_UNIQUE_ID), str):
        await hub.async_remove_device(uid)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Purge the stored state of a deleted device entry."""
    if entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
        return
    hub = hass.data.get(c.DATA_HUB)
    if hub is None:
        return
    try:
        uid = device_uid(entry.data)
    except ConfigEntryError:
        return
    await hub.async_purge_device(uid)


async def _reload_entries(hass: HomeAssistant) -> None:
    failed: list[str] = []
    for entry in hass.config_entries.async_entries(c.DOMAIN):
        try:
            await hass.config_entries.async_reload(entry.entry_id)
        except HomeAssistantError:
            logger.exception("Failed to reload config entry %s", entry.entry_id)
            failed.append(entry.entry_id)
    if failed:
        msg = f"Failed to reload config entries: {', '.join(failed)}"
        raise HomeAssistantError(msg)


def _get_decision_log(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    hub = hass.data[c.DATA_HUB]
    limit: int = call.data[c.ATTR_LIMIT]
    entity_id: str | None = call.data.get(ATTR_ENTITY_ID)
    if entity_id is None:
        return {"decisions": hub.decision_log(None, everything=True, limit=limit)}
    entry = er.async_get(hass).async_get(entity_id)
    config_entry = (
        hass.config_entries.async_get_entry(entry.config_entry_id) if entry and entry.config_entry_id else None
    )
    if entry is None or entry.platform != c.DOMAIN or config_entry is None:
        raise ServiceValidationError(
            translation_domain=c.DOMAIN,
            translation_key="unknown_entity",
            translation_placeholders={"entity_id": entity_id},
        )
    uid = (
        None if config_entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN else config_entry.data.get(c.CONF_UNIQUE_ID)
    )
    return {"decisions": hub.decision_log(uid, everything=False, limit=limit)}
