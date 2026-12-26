"""Persistence of the engine state (section 8): one `Store`, written at most once per pending period."""

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from .const import SAVE_DELAY, STORAGE_KEY, STORAGE_MINOR_VERSION, STORAGE_VERSION

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

logger = logging.getLogger(__name__)

MINUTE_FIELDS = ("runtime_today_s", "forced_runtime_s")


def _comparable(value: Any) -> Any:
    """Return a comparable copy of the exported state with runtimes floored to whole minutes."""
    if isinstance(value, Mapping):
        return tuple(
            sorted(
                (k, (int(v) // 60 if k in MINUTE_FIELDS and isinstance(v, int | float) else _comparable(v)))
                for k, v in value.items()
            )
        )
    if isinstance(value, list | tuple):
        return tuple(_comparable(v) for v in value)
    return value


class StateStore:
    """Wraps `helpers.storage.Store` with dirty-flag scheduling."""

    def __init__(self, hass: HomeAssistant, export: Callable[[], dict[str, Any] | None]) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, minor_version=STORAGE_MINOR_VERSION
        )
        self._export = export
        self._pending = False
        self._last_key: Any = None
        self.data: dict[str, Any] | None = None  # as loaded
        self.writes = 0

    async def async_load(self) -> dict[str, Any] | None:
        """Load the stored state once (in `async_setup`)."""
        try:
            data = await self._store.async_load()
        except Exception:
            logger.exception("Stored state could not be loaded; starting fresh")
            data = None
        self.data = data if isinstance(data, dict) else None
        return self.data

    def mark_dirty_if_changed(self, exported: dict[str, Any]) -> None:
        """Schedule a write if the exported state changed (runtimes compared in whole minutes)."""
        key = _comparable(exported)
        if key == self._last_key:
            return
        self._last_key = key
        if not self._pending:
            self._pending = True
            self._store.async_delay_save(self._data_fn, SAVE_DELAY)

    def _data_fn(self) -> dict[str, Any]:
        self._pending = False
        self.writes += 1
        exported = self._export()
        if exported is not None:
            self.data = exported
        return self.data or {}

    async def async_save_now(self) -> None:
        """Write at once (after a device entry was removed)."""
        self._pending = False
        exported = self._export()
        if exported is not None:
            self.data = exported
        await self._store.async_save(self.data or {})

    def purge(self, uid: str) -> None:
        """Drop a device from the loaded data (used before the engine exists)."""
        if self.data and isinstance(self.data.get("devices"), dict):
            self.data["devices"].pop(uid, None)
