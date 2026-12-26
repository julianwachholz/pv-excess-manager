"""
Executes core commands and feeds (4.5, 4.7, 4.8).

Every service call and script run gets its own `Context`, which is remembered so the resulting state changes
are recognised as ours. Commands run as background tasks; their results go back to the engine.

One command task per device: a newer command for the same device cancels one that is still running (a hanging
service call or a script that waits). Service calls time out after `COMMAND_TIMEOUT`. A failure is logged with its
traceback once per streak; repeats of the same failure are logged at debug level until the device works again.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .core import COMMAND_TIMEOUT, Command, CommandKind, Feed

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

    from .inputs import ContextTracker

logger = logging.getLogger(__name__)

NUMBER_DOMAINS = frozenset({"number", "input_number"})


@dataclass(slots=True)
class DeviceActions:
    """Prebuilt scripts and targets of one device."""

    name: str
    entity_id: str | None
    power_entity_id: str | None = None
    divide: float = 1.0
    activate: Script | None = None
    deactivate: Script | None = None
    feed: Script | None = None
    current_power: Callable[[], float | None] = field(default=lambda: None)
    power_warned: bool = False  # the power entity cannot be written (logged once)

    async def async_unload(self) -> None:
        """Stop the scripts' runs and unregister them (device reconfigured or removed)."""
        for script in (self.activate, self.deactivate, self.feed):
            if script is not None:
                await script.async_unload()


async def async_validate_actions(
    hass: HomeAssistant, actions: Sequence[Mapping[str, Any]], name: str
) -> list[dict[str, Any]]:
    """Validate an action list like a script (templates compiled); invalid actions raise `ConfigEntryError`."""
    if not actions:
        return []
    try:
        return await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA([dict(a) for a in actions]))
    except (vol.Invalid, HomeAssistantError) as err:
        msg = f"{name}: invalid actions: {err}"
        raise ConfigEntryError(msg) from err


def build_actions(  # noqa: PLR0913
    hass: HomeAssistant,
    *,
    name: str,
    entity_id: str | None,
    power_entity_id: str | None,
    divide: float,
    activate: Sequence[Mapping[str, Any]],
    deactivate: Sequence[Mapping[str, Any]],
    feed: Sequence[Mapping[str, Any]],
) -> DeviceActions:
    """Compile a device's action lists into `Script` objects once."""

    def script(sequence: Sequence[Mapping[str, Any]], label: str, mode: str, max_exceeded: str) -> Script | None:
        if not sequence:
            return None
        return Script(
            hass,
            list(sequence),
            f"{name} {label}",
            DOMAIN,
            script_mode=mode,
            max_exceeded=max_exceeded,
            logger=logger,
            log_exceptions=False,  # the actuator logs failures, once per streak
        )

    return DeviceActions(
        name=name,
        entity_id=entity_id,
        power_entity_id=power_entity_id,
        divide=divide,
        activate=script(activate, "activate", "queued", "WARNING"),
        deactivate=script(deactivate, "deactivate", "queued", "WARNING"),
        feed=script(feed, "feed", "single", "silent"),
    )


def _finite(value: float | None) -> float:
    return value if value is not None and math.isfinite(value) else 0.0


class Actuator:
    """Runs commands and feeds in the background with our own contexts."""

    def __init__(
        self,
        hass: HomeAssistant,
        contexts: ContextTracker,
        report: Callable[[str, CommandKind, bool, datetime, str | None], None],
    ) -> None:
        self._hass = hass
        self._contexts = contexts
        self._report = report
        self._tasks: dict[str, asyncio.Task[None]] = {}  # running command task per device uid
        self._failing: set[str] = set()  # devices (and feeds) whose latest attempt failed
        self.stopped = False  # Home Assistant is stopping: no new commands

    def _context(self) -> Context:
        context = Context()
        self._contexts.add(context, dt_util.utcnow())
        return context

    def execute(self, command: Command, actions: DeviceActions) -> None:
        """Run one command as a background task; the result is reported to the engine."""
        if self.stopped:
            return
        previous = self._tasks.get(command.uid)
        if previous is not None and not previous.done():
            previous.cancel()  # superseded by this command
        context = self._context()
        task = self._hass.async_create_background_task(
            self._run(command, actions, context), f"{DOMAIN} {command.kind.value} {actions.name}"
        )
        self._tasks[command.uid] = task
        task.add_done_callback(lambda done, uid=command.uid: self._forget(uid, done))

    def _forget(self, uid: str, task: asyncio.Task[None]) -> None:
        if self._tasks.get(uid) is task:
            del self._tasks[uid]

    def _failed(self, key: str, message: str, *args: Any) -> None:
        """Log a failure: with its traceback at the start of a streak, at debug level while it repeats."""
        if key in self._failing:
            logger.debug(message + " (failing again)", *args, exc_info=True)
            return
        self._failing.add(key)
        logger.exception(message, *args)

    def _succeeded(self, key: str, name: str, what: str) -> None:
        if key in self._failing:
            self._failing.discard(key)
            logger.info("%s: %s works again", name, what)

    def feed(self, feed: Feed, actions: DeviceActions, variables: Mapping[str, Any]) -> None:
        """Run a self-regulating device's feed script (single mode; overlapping runs are dropped silently)."""
        if self.stopped or actions.feed is None:
            return
        run_variables = {
            "pgrid": int(round(_finite(feed.pgrid_w))),
            "ppv": max(int(round(_finite(feed.ppv_w))), 0),
            "pakku": int(round(_finite(feed.pakku_w))),
            "budget_w": _finite(feed.budget_w),
            "draw_w": _finite(feed.draw_w),
            **variables,
        }
        script = actions.feed
        self._hass.async_create_background_task(
            self._guard(script.async_run(run_variables=run_variables, context=self._context()), actions.name, "feed"),
            f"{DOMAIN} feed {actions.name}",
        )

    async def _guard(self, awaitable: Awaitable[Any], name: str, what: str) -> None:
        key = f"{name} {what}"
        try:
            await awaitable
        except Exception:
            self._failed(key, "%s: %s failed", name, what)
        else:
            self._succeeded(key, name, what)

    async def _run(self, command: Command, actions: DeviceActions, context: Context) -> None:
        error: str | None = None
        try:
            await self._dispatch(command, actions, context)
        except TimeoutError:
            error = f"no response within {COMMAND_TIMEOUT.total_seconds():.0f} s"
            self._failed(command.uid, "%s: %s failed: %s", actions.name, command.kind.value, error)
        except Exception as err:
            self._failed(command.uid, "%s: %s failed", actions.name, command.kind.value)
            error = str(err) or type(err).__name__
        else:
            self._succeeded(command.uid, actions.name, "commands")
        self._report(command.uid, command.kind, error is None, dt_util.utcnow(), error)

    async def _dispatch(self, command: Command, actions: DeviceActions, context: Context) -> None:
        kind = command.kind
        if kind is CommandKind.HOOK_START:
            await self._script(actions.activate, actions, command, context)
        elif kind is CommandKind.HOOK_STOP:
            await self._script(actions.deactivate, actions, command, context)
        elif kind is CommandKind.TURN_ON:
            if actions.activate is not None:
                await self._script(actions.activate, actions, command, context)
                return
            if command.power_w is not None and self._writable(actions):
                await self._set_power(actions.power_entity_id or "", command.power_w / actions.divide, context)
            await self._switch(actions.entity_id, "turn_on", context)
        elif kind is CommandKind.TURN_OFF:
            if actions.deactivate is not None:
                await self._script(actions.deactivate, actions, command, context)
                return
            await self._switch(actions.entity_id, "turn_off", context)
        elif kind is CommandKind.SET_POWER:
            if actions.activate is not None:
                await self._script(actions.activate, actions, command, context)
            elif command.power_w is not None and self._writable(actions):
                await self._set_power(actions.power_entity_id or "", command.power_w / actions.divide, context)
            elif not actions.power_entity_id:
                msg = "no power entity and no activate actions to set the power"
                raise RuntimeError(msg)

    async def _script(self, script: Script | None, actions: DeviceActions, command: Command, context: Context) -> None:
        if script is None:
            return
        power = command.power_w
        variables = {
            "requested_power": (power / actions.divide) if power is not None else None,
            "current_power": actions.current_power(),
            "power_divide_factor": actions.divide,
        }
        await script.async_run(run_variables=variables, context=context)

    @staticmethod
    def _writable(actions: DeviceActions) -> bool:
        """
        Tell whether the power entity takes a watt value (`number`/`input_number`).

        A `fan` or `light` power entity has no watt scale; only activate actions can set it (4.7). Without them the
        device is still switched, at whatever level the entity has, and that is logged once.
        """
        entity_id = actions.power_entity_id
        if not entity_id:
            return False
        if entity_id.split(".", 1)[0] in NUMBER_DOMAINS:
            return True
        if not actions.power_warned:
            actions.power_warned = True
            logger.warning(
                "%s: cannot write a power level to %s; it is switched without one. Configure activate actions to "
                "set its level",
                actions.name,
                entity_id,
            )
        return False

    async def _call(self, domain: str, service: str, data: dict[str, Any], context: Context) -> None:
        """Call a service and wait for it, at most `COMMAND_TIMEOUT` (service calls have no timeout of their own)."""
        async with asyncio.timeout(COMMAND_TIMEOUT.total_seconds()):
            await self._hass.services.async_call(domain, service, data, blocking=True, context=context)

    async def _switch(self, entity_id: str | None, service: str, context: Context) -> None:
        if not entity_id:
            msg = "no controlled entity"
            raise RuntimeError(msg)
        await self._call(entity_id.split(".", 1)[0], service, {"entity_id": entity_id}, context)

    async def _set_power(self, entity_id: str, value: float, context: Context) -> None:
        domain = entity_id.split(".", 1)[0]
        state = self._hass.states.get(entity_id)
        value = write_value(value, state.attributes if state is not None else {})
        await self._call(domain, "set_value", {"entity_id": entity_id, "value": value}, context)


def write_value(value: float, attributes: Mapping[str, Any]) -> float:
    """Round to the entity's `step` and clamp to its `min`/`max` attributes (4.7)."""
    step = _attr(attributes, "step")
    minimum = _attr(attributes, "min")
    maximum = _attr(attributes, "max")
    if step and step > 0:
        base = minimum if minimum is not None else 0.0
        value = round(base + round((value - base) / step) * step, 6)  # drop float noise
    if minimum is not None:
        value = max(value, minimum)
    if maximum is not None:
        value = min(value, maximum)
    return value


def _attr(attributes: Mapping[str, Any], key: str) -> float | None:
    value = attributes.get(key)
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None
