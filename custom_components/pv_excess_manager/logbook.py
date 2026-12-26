"""Logbook descriptions for `pv_excess_manager_decision` events (7.3)."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.components.logbook import (
    LOGBOOK_ENTRY_ENTITY_ID,
    LOGBOOK_ENTRY_MESSAGE,
    LOGBOOK_ENTRY_NAME,
)
from homeassistant.core import Event, callback

from .const import DOMAIN, EVENT_DECISION, NAME

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@callback
def async_describe_events(
    hass: HomeAssistant,  # noqa: ARG001
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, Any]]], None],
) -> None:
    """Describe decision events in the logbook."""

    @callback
    def async_describe(event: Event) -> dict[str, Any]:
        data = event.data
        return {
            LOGBOOK_ENTRY_NAME: data.get("device") or NAME,
            LOGBOOK_ENTRY_MESSAGE: data.get("message", ""),
            LOGBOOK_ENTRY_ENTITY_ID: data.get("entity_id"),
        }

    async_describe_event(DOMAIN, EVENT_DECISION, async_describe)
