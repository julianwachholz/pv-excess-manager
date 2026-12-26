"""
The hub: the one runtime object of the integration (sections 3.7, 3.8, 7.3, 7.5, Appendix B).

It owns the engine, subscriptions, the debouncer, heartbeat and feed timers, the actuator, persistence
scheduling, the coordinator that feeds the entities, logbook events and the hub-owned repair issues.
"""

import asyncio
import logging
import math
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import const as c
from .actuator import Actuator, DeviceActions, async_validate_actions, build_actions
from .core import (
    CommandKind,
    CycleResult,
    DataStatus,
    Decision,
    DeviceRuntime,
    DeviceSpec,
    Engine,
    Kind,
    MainSpec,
    Phase,
    PolicyValues,
    Reading,
    Reason,
)
from .core.reasons import format_reason
from .core.timers import goal_day
from .inputs import ContextTracker, build_observation, detect_on_change_only, on_state, parse_power, parse_soc
from .policy import PolicyRenderer
from .specs import actions_of, main_spec
from .storage import StateStore

if TYPE_CHECKING:
    from homeassistant.core import Context

logger = logging.getLogger(__name__)

ROLE_POWER = "power"
ROLE_SOC = "soc"


@dataclass(slots=True)
class DeviceHandle:
    """Everything the hub knows about one device entry."""

    entry_id: str
    data: dict[str, Any]
    spec: DeviceSpec
    policy: PolicyRenderer
    actions: DeviceActions
    power_entity: str | None
    managed: bool | None = None  # None until the Managed switch has restored its state
    priority: float = c.DEFAULT_PRIORITY
    min_soc: float = c.DEFAULT_BATTERY_MIN_SOC

    @property
    def uid(self) -> str:
        """Device uid (entry data `unique_id`)."""
        return self.spec.uid

    @property
    def has_feed(self) -> bool:
        """Self-regulating device with feed actions."""
        return self.spec.selfreg is not None and self.spec.selfreg.has_feed


@dataclass(slots=True)
class StatusCounters:
    """Time per data status and hold episodes since the hub started cycling (diagnostics only, 7.4)."""

    since: datetime | None = None
    seconds: dict[str, float] = field(default_factory=lambda: {s.value: 0.0 for s in DataStatus})
    hold_episodes: int = 0
    _status: DataStatus | None = None
    _at: datetime | None = None

    def update(self, status: DataStatus, now: datetime) -> None:
        """Count the time since the previous cycle for the previous status; a change into `hold` starts an episode."""
        if self.since is None:
            self.since = now
        if self._status is not None and self._at is not None and now > self._at:
            self.seconds[self._status.value] += (now - self._at).total_seconds()
        if status is DataStatus.HOLD and self._status is not DataStatus.HOLD:
            self.hold_episodes += 1
        self._status, self._at = status, now


def status_entity_id(slug: str) -> str:
    """Default entity id of a device's status sensor."""
    return f"sensor.{c.DOMAIN}_{c.device_entity_key(slug, 'status')}"


def context_source(context: Context | None) -> str:
    """Who wrote a number entity (6): `user`, `automation/script` (via the parent context) or `unknown`."""
    if context is None:
        return "unknown"
    if context.user_id:
        return "user"
    if context.parent_id:
        return "automation/script"
    return "unknown"


class Hub:
    """Runtime of the integration, stored in `hass.data[DATA_HUB]`."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.contexts = ContextTracker()
        self.actuator = Actuator(hass, self.contexts, self._command_result)
        self.store = StateStore(hass, self._export)
        self.debouncer: Debouncer[Any] = Debouncer(
            hass,
            logger,
            cooldown=c.DEFAULT_MIN_INTERVAL_SEC,
            immediate=False,
            function=self._async_cycle,
            background=True,
        )
        self.coordinator: DataUpdateCoordinator[CycleResult | None] = DataUpdateCoordinator(
            hass,
            logger,
            config_entry=None,
            name=c.NAME,
            update_interval=None,
            update_method=self.async_coordinator_update,
        )
        self.main_entry_id: str | None = None
        self.main_data: dict[str, Any] | None = None
        self.main: MainSpec | None = None
        self.devices: dict[str, DeviceHandle] = {}
        self.engine: Engine | None = None
        self.started = False
        self.stopping = False
        self.result: CycleResult | None = None
        self.cycles = 0
        self.status_counters = StatusCounters()
        self.on_change_only: frozenset[str] = frozenset()
        self.unknown_source: frozenset[str] = frozenset()
        self._lock = asyncio.Lock()
        self._input_unsubs: list[CALLBACK_TYPE] = []
        self._heartbeat_unsub: CALLBACK_TYPE | None = None
        self._feed_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._roles: dict[str, tuple[str, bool]] = {}
        self._controlled: frozenset[str] = frozenset()
        self._power_entities: frozenset[str] = frozenset()
        self._ingested: set[str] = set()
        self._seeds: dict[str, tuple[float, datetime]] = {}
        self._stopped_since: datetime | None = None
        self._unavailable_since: dict[str, datetime] = {}  # uid -> start of a spell without observation
        self._internal_errors = 0  # cycles in a row that raised
        self._internal_error_text = ""
        self._issues: dict[str, tuple[str, str, dict[str, str]]] = {}  # issue id -> (key, entry id, placeholders)
        self._active = False  # subscriptions and timers are running

    # --- lifecycle (Appendix B) ---------------------------------------------------------------------------

    @callback
    def configure_main(self, entry_id: str, data: Mapping[str, Any]) -> None:
        """Apply the main entry (raises `ConfigEntryError` on invalid data)."""
        spec = main_spec(data, on_change_only=self.on_change_only)
        self.main = spec
        self.main_data = dict(data)
        self.main_entry_id = entry_id
        self.debouncer.cooldown = spec.min_interval.total_seconds()
        if self.started and not self.stopping:
            self._activate()

    @callback
    def unload_main(self) -> None:
        """Stop cycles, subscriptions and timers when the main entry unloads; devices are left as they are."""
        self.debouncer.async_cancel()
        self._deactivate()
        if self.main_entry_id is not None:
            for key in (
                c.ISSUE_TEMPLATE_SENSOR_INPUTS,
                c.ISSUE_INPUTS_UNAVAILABLE,
                c.ISSUE_PRODUCTION_UNTRUSTED,
                c.ISSUE_INTERNAL_ERROR,
            ):
                self._set_issue(key, self.main_entry_id, active=False)
        self.main = None
        self.main_data = None
        self.main_entry_id = None
        self._internal_errors = 0
        # no more cycles: the status sensors say so ("waiting for the main configuration") instead of keeping the
        # last phase; devices stay as they are
        self.result = None
        self.coordinator.async_set_updated_data(None)

    @callback
    def async_start(self, _hass: HomeAssistant | None = None) -> None:
        """Home Assistant has started (`async_at_started`)."""
        self.started = True
        if self.main is not None and not self.stopping:
            self._activate()

    @callback
    def async_stop(self, _event: Event | None = None) -> None:
        """Home Assistant is stopping: no new commands, the debouncer is shut down for good."""
        self.stopping = True
        self.actuator.stopped = True
        self._deactivate()
        self.debouncer.async_shutdown()

    async def async_upsert_device(self, entry_id: str, data: Mapping[str, Any], spec: DeviceSpec) -> DeviceHandle:
        """Add or update a device (entry setup); runtime is kept by uid. Invalid actions raise `ConfigEntryError`."""
        previous = self.devices.get(spec.uid)
        power_entity = data.get(c.CONF_POWER_ENTITY_ID) or None
        actions = build_actions(
            self.hass,
            name=spec.name,
            entity_id=spec.entity_id,
            power_entity_id=power_entity,
            divide=spec.variable.divide if spec.variable else 1.0,
            activate=await async_validate_actions(self.hass, actions_of(data, c.CONF_ACTIVATE_ACTIONS), spec.name),
            deactivate=await async_validate_actions(self.hass, actions_of(data, c.CONF_DEACTIVATE_ACTIONS), spec.name),
            feed=await async_validate_actions(self.hass, actions_of(data, c.CONF_FEED_ACTIONS), spec.name),
        )
        actions.current_power = lambda uid=spec.uid: self._current_power(uid)
        handle = DeviceHandle(
            entry_id=entry_id,
            data=dict(data),
            spec=spec,
            policy=PolicyRenderer(self.hass, spec.name, data),
            actions=actions,
            power_entity=power_entity,
        )
        if previous is not None:
            handle.managed = previous.managed
            handle.priority = previous.priority
            handle.min_soc = previous.min_soc
        else:
            handle.priority = _float(data.get(c.CONF_PRIORITY), c.DEFAULT_PRIORITY)
            handle.min_soc = _float(data.get(c.CONF_BATTERY_MIN_SOC), c.DEFAULT_BATTERY_MIN_SOC)
            if self._managed_switch_disabled(spec.slug):
                # a disabled Managed switch never restores: entry data decides (9.8), as 0.x's default did
                handle.managed = bool(data.get(c.CONF_INITIAL_MANAGED, False))
        self.devices[spec.uid] = handle
        self._devices_changed()
        if previous is not None:
            await previous.actions.async_unload()
        return handle

    def _managed_switch_disabled(self, slug: str) -> bool:
        registry = er.async_get(self.hass)
        unique_id = f"{c.DOMAIN}_{c.device_entity_key(slug, 'managed')}"
        entity_id = registry.async_get_entity_id("switch", c.DOMAIN, unique_id)
        entry = registry.async_get(entity_id) if entity_id else None
        return entry is not None and entry.disabled

    async def async_remove_device(self, uid: str) -> None:
        """Device entry unloaded: runtime stays in memory (a reload keeps locks); its scripts are unloaded."""
        handle = self.devices.pop(uid, None)
        self._unavailable_since.pop(uid, None)
        if handle is not None:
            for key in (
                c.ISSUE_TEMPLATE_ERROR,
                c.ISSUE_NEEDS_CONFIGURATION,
                c.ISSUE_COMMAND_FAILED,
                c.ISSUE_ENTITY_UNAVAILABLE,
            ):
                self._set_issue(key, handle.entry_id, active=False)
        self._devices_changed()
        if handle is not None:
            await handle.actions.async_unload()

    async def async_purge_device(self, uid: str) -> None:
        """Device entry removed: drop its stored state and save."""
        self._seeds.pop(uid, None)
        self.store.purge(uid)
        if self.engine is not None:
            self.engine.forget(uid)
        await self.store.async_save_now()

    def _devices_changed(self) -> None:
        if self.engine is not None:
            self._adopt_stored_devices()
            self.engine.reconfigure(None, self._specs())
        if self._active:
            self._subscribe()
            self._sync_feeds()
            self.schedule_cycle()

    def _specs(self) -> list[DeviceSpec]:
        return [h.spec for h in self.devices.values()]

    def _activate(self) -> None:
        """Start the runtime: on-change-only detection, engine, subscriptions, heartbeat, feeds."""
        main = self.main
        if main is None:
            return
        entities = [e for e in (main.grid_entity, main.battery_entity, main.soc_entity) if e]
        self.on_change_only, self.unknown_source = detect_on_change_only(self.hass, entities)
        main = replace(main, on_change_only=self.on_change_only)
        self.main = main
        if self.engine is None:
            self.engine = self._create_engine(main)
        else:
            self._adopt_stored_devices()
            self.engine.reconfigure(main, self._specs())
        if self.main_entry_id is not None:
            self._set_issue(
                c.ISSUE_TEMPLATE_SENSOR_INPUTS,
                self.main_entry_id,
                active=bool(self.on_change_only),
                placeholders={"entities": ", ".join(sorted(self.on_change_only))},
            )
        self._active = True
        self._subscribe()
        if self._heartbeat_unsub is not None:
            self._heartbeat_unsub()
        self._heartbeat_unsub = async_track_time_interval(self.hass, self._on_heartbeat, main.heartbeat)
        self._sync_feeds()
        self.schedule_cycle()

    def _deactivate(self) -> None:
        self._active = False
        for unsub in self._input_unsubs:
            unsub()
        self._input_unsubs.clear()
        if self._heartbeat_unsub is not None:
            self._heartbeat_unsub()
            self._heartbeat_unsub = None
        for unsub in self._feed_unsubs.values():
            unsub()
        self._feed_unsubs.clear()
        self._ingested.clear()

    def _create_engine(self, main: MainSpec) -> Engine:
        """Build the engine from the stored state (section 8), seeding runtimes from restored sensors."""
        now = dt_util.utcnow()
        stored = self.store.data or {}
        specs = self._specs()
        state = Engine.import_state(stored, specs, now, main)
        stored_devices = stored.get("devices") if isinstance(stored.get("devices"), Mapping) else {}
        today = goal_day(now, main.tz, main.reset_time)
        for uid, (seconds, changed) in self._seeds.items():
            rt = state.devices.get(uid)
            if rt is None or uid in stored_devices:
                continue
            if goal_day(changed, main.tz, main.reset_time) == today:
                rt.runtime_today = timedelta(seconds=max(seconds, 0.0))
        self._seeds.clear()
        return Engine(main, specs, state)

    def _adopt_stored_devices(self) -> None:
        """Give a device set up after the engine was created its stored runtime (once), with the restore rules."""
        engine, main = self.engine, self.main
        stored = self.store.data or {}
        stored_devices = stored.get("devices")
        if engine is None or main is None or not isinstance(stored_devices, Mapping):
            return
        for handle in self.devices.values():
            uid = handle.uid
            if uid in engine.state.devices or not isinstance(stored_devices.get(uid), Mapping):
                continue
            partial = {"goal_day": stored.get("goal_day"), "devices": {uid: stored_devices[uid]}}
            imported = Engine.import_state(partial, [handle.spec], dt_util.utcnow(), main)
            engine.adopt_restored(uid, imported.devices.get(uid, DeviceRuntime()))

    # --- subscriptions (3.7) ------------------------------------------------------------------------------

    def _subscribe(self) -> None:
        main = self.main
        if main is None:
            return
        for unsub in self._input_unsubs:
            unsub()
        self._input_unsubs.clear()
        roles: dict[str, tuple[str, bool]] = {}
        roles[main.grid_entity] = (ROLE_POWER, main.grid_invert)
        if main.battery_entity:
            roles.setdefault(main.battery_entity, (ROLE_POWER, main.battery_invert))
        if main.soc_entity:
            roles.setdefault(main.soc_entity, (ROLE_SOC, False))
        for entity_id in main.production_entities:
            roles.setdefault(entity_id, (ROLE_POWER, False))
        controlled: set[str] = set()
        power_entities: set[str] = set()
        for handle in self.devices.values():
            if handle.spec.power_sensor:
                roles.setdefault(handle.spec.power_sensor, (ROLE_POWER, False))
            if handle.spec.entity_id:
                controlled.add(handle.spec.entity_id)
            if handle.spec.kind is Kind.VARIABLE and handle.power_entity:
                power_entities.add(handle.power_entity)
        self._roles = roles
        self._controlled = frozenset(controlled)
        self._power_entities = frozenset(power_entities - controlled)
        inputs = list(roles)
        if inputs:
            self._input_unsubs.append(async_track_state_change_event(self.hass, inputs, self._on_input))
            self._input_unsubs.append(async_track_state_report_event(self.hass, inputs, self._on_input))
        watched = sorted(self._controlled | self._power_entities)
        if watched:
            self._input_unsubs.append(async_track_state_change_event(self.hass, watched, self._on_device_entity))
        self._ingest_current()

    def _ingest_current(self) -> None:
        """Ingest every newly subscribed entity once (hub start, reconfigure)."""
        engine = self.engine
        if engine is None:
            return
        now = dt_util.utcnow()
        for entity_id in self._roles:
            if entity_id not in self._ingested:
                self._ingested.add(entity_id)
                engine.ingest(self._parse(entity_id, self.hass.states.get(entity_id)))
        for entity_id in self._controlled:
            if entity_id not in self._ingested:
                self._ingested.add(entity_id)
                state = self.hass.states.get(entity_id)
                engine.ingest_on_state(entity_id, on_state(state), state.last_changed if state else now)

    def _parse(self, entity_id: str, state: State | None) -> Reading:
        role, invert = self._roles.get(entity_id, (ROLE_POWER, False))
        if role == ROLE_SOC:
            return parse_soc(state, entity_id)
        return parse_power(state, entity_id, invert=invert)

    @callback
    def _on_input(self, event: Event[Any]) -> None:
        engine = self.engine
        entity_id = event.data["entity_id"]
        if engine is None or entity_id not in self._roles:
            return
        engine.ingest(self._parse(entity_id, event.data.get("new_state")))
        self.schedule_cycle()

    @callback
    def _on_device_entity(self, event: Event[Any]) -> None:
        engine = self.engine
        if engine is None:
            return
        entity_id = event.data["entity_id"]
        old: State | None = event.data.get("old_state")
        new: State | None = event.data.get("new_state")
        if entity_id in self._controlled:
            before, after = on_state(old), on_state(new)
            if before == after:
                return  # attribute-only churn
            engine.ingest_on_state(entity_id, after, new.last_changed if new is not None else dt_util.utcnow())
        elif (old.state if old else None) == (new.state if new else None):
            return
        self.schedule_cycle()

    @callback
    def _on_heartbeat(self, _now: datetime) -> None:
        self.schedule_cycle()

    @callback
    def schedule_cycle(self) -> None:
        """Ask for a cycle (rate limited by the debouncer)."""
        if not self.stopping:
            self.debouncer.async_schedule_call()

    async def async_coordinator_update(self) -> CycleResult | None:
        """Coordinator refresh: schedule a cycle and return the last result (entities stay available)."""
        self.schedule_cycle()
        return self.result

    # --- feeds (4.8) -------------------------------------------------------------------------------------------

    def _sync_feeds(self) -> None:
        wanted = {
            uid: h
            for uid, h in self.devices.items()
            if h.has_feed and h.managed and self._active and not self.stopping
        }
        for uid in list(self._feed_unsubs):
            if uid not in wanted:
                self._feed_unsubs.pop(uid)()
        for uid, handle in wanted.items():
            if uid in self._feed_unsubs or handle.spec.selfreg is None:
                continue
            self._feed_unsubs[uid] = async_track_time_interval(
                self.hass, self._feed_callback(uid), handle.spec.selfreg.feed_interval
            )

    def _feed_callback(self, uid: str) -> Callable[[datetime], None]:
        @callback
        def _feed(_now: datetime) -> None:
            self.run_feed(uid)

        return _feed

    @callback
    def run_feed(self, uid: str) -> None:
        """Feed one self-regulating device (called by its feed timer)."""
        handle = self.devices.get(uid)
        engine = self.engine
        if handle is None or engine is None or handle.spec.power_sensor is None:
            return
        draw = parse_power(self.hass.states.get(handle.spec.power_sensor), handle.spec.power_sensor, invert=False)
        usable = handle.policy.last.usable if handle.policy.last is not None else False
        feed = engine.feed(dt_util.utcnow(), uid, draw, bool(handle.managed), usable)
        if feed is None:
            return
        self.actuator.feed(feed, handle.actions, self._feed_variables())

    def _feed_variables(self) -> dict[str, Any]:
        snapshot = self.result.snapshot if self.result else None
        frame = snapshot.frame if snapshot else None
        status = self.engine.state.data_status if self.engine else DataStatus.STARTING
        return {
            "grid_w": frame.grid_w if frame else None,
            "pv_w": frame.production_w if frame else None,
            "battery_w": frame.battery_w if frame else None,
            "soc": snapshot.soc if snapshot else None,
            "data_status": status.value,
        }

    # --- the cycle (3.8) -----------------------------------------------------------------------------------

    async def _async_cycle(self) -> None:
        async with self._lock:
            engine = self.engine
            if engine is None or self.main is None or not self.started or self.stopping or not self._active:
                return
            now = dt_util.utcnow()
            try:
                self._run_cycle(engine, now)
            except Exception as err:
                if self._internal_errors:
                    logger.debug("PV Excess Manager cycle failed again", exc_info=True)
                else:
                    logger.exception("PV Excess Manager cycle failed")
                self._internal_error(engine, now, err)
                self._internal_error_issue()
            else:
                if self._internal_errors:
                    logger.info("PV Excess Manager cycles work again")
                self._internal_errors = 0
                if self.main_entry_id is not None:
                    self._set_issue(c.ISSUE_INTERNAL_ERROR, self.main_entry_id, active=False)

    def _run_cycle(self, engine: Engine, now: datetime) -> None:
        observed = {
            uid: build_observation(
                self.hass,
                h.spec,
                managed=bool(h.managed),
                contexts=self.contexts,
                now=now,
                power_entity=h.power_entity,
            )
            for uid, h in self.devices.items()
        }
        policies: dict[str, PolicyValues] = {
            uid: h.policy.render(
                self._variables(engine, uid, now),
                priority=int(_finite(h.priority, c.DEFAULT_PRIORITY)),
                min_soc=_finite(h.min_soc, c.DEFAULT_BATTERY_MIN_SOC),
                now=now,
            )
            for uid, h in self.devices.items()
        }
        result = engine.step(now, observed, policies)
        self.result = result
        self.cycles += 1
        self.status_counters.update(result.snapshot.status, now)
        for command in result.commands:
            handle = self.devices.get(command.uid)
            if handle is not None:
                self.actuator.execute(command, handle.actions)
        self.coordinator.async_set_updated_data(result)
        self._fire(result.decisions)
        self.store.mark_dirty_if_changed(engine.export_state())
        self._update_issues(engine, result, now)

    def _variables(self, engine: Engine, uid: str, now: datetime) -> dict[str, Any]:
        """Template variables from the previous cycle (5.5)."""
        rt = engine.state.devices.get(uid) or DeviceRuntime()
        spec = self.devices[uid].spec
        snapshot = self.result.snapshot if self.result else None
        frame = snapshot.frame if snapshot else None
        if spec.kind is Kind.SELF_REGULATING:
            is_on = rt.feed.charging
            on_for = 0.0
        else:
            is_on = bool(rt.last_seen_on)
            on_for = (now - rt.on_since).total_seconds() if is_on and rt.on_since else 0.0
        return {
            "is_on": is_on,
            "on_for_s": max(on_for, 0.0),
            "measured_w": rt.last_power_w if rt.last_power_w is not None else 0.0,
            "daily_runtime_min": rt.runtime_today.total_seconds() / 60,
            "goal_phase": rt.goal.phase.value,
            "soc": snapshot.soc if snapshot else None,
            "surplus_w": frame.surplus_w if frame else None,
            "grid_w": frame.grid_w if frame else None,
            "pv_w": frame.production_w if frame else None,
            "battery_w": frame.battery_w if frame else None,
            "data_status": (snapshot.status if snapshot else engine.state.data_status).value,
        }

    def _internal_error(self, engine: Engine, now: datetime, err: Exception) -> None:
        """Record a failed cycle; one that keeps failing raises a repair issue (the manager is frozen)."""
        self._internal_errors += 1
        if self._internal_errors > 1:
            return  # logged and fired once per streak
        message = format_reason(Reason.INTERNAL_ERROR, {}, self.main.tz if self.main else dt_util.UTC)
        decision = Decision(now, None, "", "data_status", Reason.INTERNAL_ERROR, message, {})
        log = engine.log
        if isinstance(log, deque):
            log.append(decision)
        self._fire((decision,))
        self._internal_error_text = str(err) or type(err).__name__

    def _internal_error_issue(self) -> None:
        if self.main_entry_id is None or self._internal_errors < c.INTERNAL_ERROR_ISSUE_AFTER:
            return
        placeholders = {"error": self._internal_error_text}
        self._set_issue(c.ISSUE_INTERNAL_ERROR, self.main_entry_id, active=True, placeholders=placeholders)

    # --- decisions, logbook events ------------------------------------------------------------------------

    def status_entity_id(self, uid: str | None) -> str:
        """Entity id of a device's status sensor (registry first), or the data status sensor for main decisions."""
        registry = er.async_get(self.hass)
        if uid is None or uid not in self.devices:
            unique_id = f"{c.DOMAIN}_data_status"
            fallback = f"sensor.{c.DOMAIN}_data_status"
        else:
            slug = self.devices[uid].spec.slug
            unique_id = f"{c.DOMAIN}_{c.device_entity_key(slug, 'status')}"
            fallback = status_entity_id(slug)
        return registry.async_get_entity_id("sensor", c.DOMAIN, unique_id) or fallback

    def _fire(self, decisions: tuple[Decision, ...] | list[Decision]) -> None:
        for decision in decisions:
            if decision.kind in ("command", "data_status"):
                logger.info("%s: %s", decision.name or c.NAME, decision.message)
            if decision.kind not in c.EVENT_DECISION_KINDS:
                continue
            self.hass.bus.async_fire(
                c.EVENT_DECISION,
                {
                    "entity_id": self.status_entity_id(decision.uid),
                    "device": decision.name or c.NAME,
                    "kind": decision.kind,
                    "reason": decision.reason.value,
                    "message": decision.message,
                },
            )

    def _fire_latest(self, kind: str) -> None:
        engine = self.engine
        if engine is not None and engine.log and engine.log[-1].kind == kind:
            self._fire((engine.log[-1],))

    def decision_log(self, uid: str | None, *, everything: bool, limit: int) -> list[dict[str, Any]]:
        """Newest-last decisions of one device (or the main decisions, or all) as JSON-safe dicts."""
        engine = self.engine
        if engine is None:
            return []
        items = [d for d in engine.log if everything or d.uid == uid]
        return [
            {
                "at": d.at.isoformat(),
                "device": d.name or c.NAME,
                "kind": d.kind,
                "reason": d.reason.value,
                "message": d.message,
                "context": dict(d.context),
            }
            for d in items[-limit:]
        ]

    # --- entity hooks ----------------------------------------------------------------------------------------

    @callback
    def set_managed(self, uid: str, managed: bool, *, toggled: bool) -> None:  # noqa: FBT001
        """Apply the Managed switch: restored (`toggled=False`) or toggled by someone."""
        handle = self.devices.get(uid)
        if handle is None:
            return
        handle.managed = managed
        if toggled and self.engine is not None:
            self.engine.set_managed(dt_util.utcnow(), uid, managed)
        self._sync_feeds()
        self.schedule_cycle()

    @callback
    def set_number(self, uid: str, key: str, value: float, context: Context | None, *, written: bool) -> None:
        """Priority or minimum SOC number: restored (`written=False`) or written by someone."""
        handle = self.devices.get(uid)
        if handle is None:
            return
        if not math.isfinite(value):  # the number entity refuses these; never let one reach the cycle
            logger.warning("%s: ignored a non-finite %s (%s)", handle.spec.name, key, value)
            return
        if key == c.CONF_PRIORITY:
            handle.priority = value
        else:
            handle.min_soc = value
        if written and self.engine is not None:
            self.engine.setting_changed(dt_util.utcnow(), uid, key, value, context_source(context))
        self.schedule_cycle()

    @callback
    def seed_runtime(self, uid: str, seconds: float, last_changed: datetime) -> None:
        """Take a restored Daily runtime sensor state (seeds `runtime_today` on the first start after the upgrade)."""
        engine, main = self.engine, self.main
        if engine is None or main is None:
            self._seeds[uid] = (seconds, last_changed)
            return
        # the engine already runs (device set up later): seed only a device it has never seen nor stored
        stored = self.store.data or {}
        stored_devices = stored.get("devices") if isinstance(stored.get("devices"), Mapping) else {}
        rt = engine.state.devices.get(uid)
        fresh = rt is not None and rt.last_seen_on is None and rt.commanded_on is None and not rt.runtime_today
        now = dt_util.utcnow()
        same_day = goal_day(last_changed, main.tz, main.reset_time) == goal_day(now, main.tz, main.reset_time)
        if fresh and same_day and uid not in stored_devices and rt is not None:
            rt.runtime_today = timedelta(seconds=max(seconds, 0.0))

    @callback
    def manual(self, uid: str, *, on: bool) -> bool:
        """Active switch on/off for basic/variable devices; returns whether a command was sent."""
        engine = self.engine
        handle = self.devices.get(uid)
        if engine is None or handle is None or self.stopping:
            return False
        command = engine.manual(dt_util.utcnow(), uid, on=on)
        if command is None:
            return False
        self.actuator.execute(command, handle.actions)
        self._fire_latest("command")
        self.store.mark_dirty_if_changed(engine.export_state())
        self.schedule_cycle()
        return True

    @callback
    def reset_runtime(self, uid: str) -> None:
        """Service `reset_device_runtime`."""
        if self.engine is not None:
            self.engine.reset_runtime(uid, dt_util.utcnow())
            self.store.mark_dirty_if_changed(self.engine.export_state())
        self.schedule_cycle()

    @callback
    def reset_goal(self, uid: str) -> None:
        """Service `reset_goal`."""
        if self.engine is not None:
            self.engine.reset_goal(uid, dt_util.utcnow())
            self.store.mark_dirty_if_changed(self.engine.export_state())
        self.schedule_cycle()

    def runtime(self, uid: str) -> DeviceRuntime | None:
        """Engine runtime of a device (read only)."""
        return self.engine.state.devices.get(uid) if self.engine is not None else None

    def _current_power(self, uid: str) -> float | None:
        rt = self.runtime(uid)
        return rt.last_power_w if rt is not None else None

    def _command_result(self, uid: str, kind: CommandKind, ok: bool, at: datetime, error: str | None) -> None:  # noqa: FBT001
        engine = self.engine
        if engine is None:
            return
        engine.command_result(uid, kind, ok=ok, at=at, error=error)
        if not ok:
            self._fire_latest("command_failed")
            self.schedule_cycle()

    def _export(self) -> dict[str, Any] | None:
        return self.engine.export_state() if self.engine is not None else None

    # --- repair issues (7.5, hub-owned) ------------------------------------------------------------------

    def _set_issue(self, key: str, entry_id: str, *, active: bool, placeholders: dict[str, str] | None = None) -> None:
        issue = c.issue_id(key, entry_id)
        if not active:
            # hub issues are not persistent, so only issues created in this run can exist
            if self._issues.pop(issue, None) is not None:
                ir.async_delete_issue(self.hass, c.DOMAIN, issue)
            return
        values = placeholders or {}
        if self._issues.get(issue) == (key, entry_id, values):
            return
        self._issues[issue] = (key, entry_id, values)
        ir.async_create_issue(
            self.hass,
            c.DOMAIN,
            issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders=values,
        )

    def _update_issues(self, engine: Engine, result: CycleResult, now: datetime) -> None:
        main = self.main
        status = result.snapshot.status
        if status is DataStatus.STOPPED:
            if self._stopped_since is None:
                self._stopped_since = now
        else:
            self._stopped_since = None
        if self.main_entry_id is not None and main is not None:
            since = self._stopped_since
            if since is not None and now - since >= c.INPUTS_UNAVAILABLE_ISSUE_AFTER:
                local = dt_util.as_local(since).strftime("%Y-%m-%d %H:%M")
                self._set_issue(
                    c.ISSUE_INPUTS_UNAVAILABLE, self.main_entry_id, active=True, placeholders={"since": local}
                )
            elif status is DataStatus.OK:
                self._set_issue(c.ISSUE_INPUTS_UNAVAILABLE, self.main_entry_id, active=False)
            self._set_issue(
                c.ISSUE_PRODUCTION_UNTRUSTED,
                self.main_entry_id,
                active=engine.state.production_untrusted,
                placeholders={"entities": ", ".join(main.production_entities)},
            )
        for handle in self.devices.values():
            since = handle.policy.errors_since
            failing = since is not None and now - since >= c.TEMPLATE_ERROR_ISSUE_AFTER
            self._set_issue(
                c.ISSUE_TEMPLATE_ERROR,
                handle.entry_id,
                active=failing,
                placeholders={"name": handle.spec.name, "key": ", ".join(handle.policy.failing_keys)},
            )
            needs_feed = handle.spec.kind is Kind.SELF_REGULATING and not handle.has_feed
            self._set_issue(
                c.ISSUE_NEEDS_CONFIGURATION,
                handle.entry_id,
                active=needs_feed,
                placeholders={"name": handle.spec.name},
            )
            self._device_issues(engine, result, handle, now)

    def _device_issues(self, engine: Engine, result: CycleResult, handle: DeviceHandle, now: datetime) -> None:
        """Commands that keep failing, and a controlled entity that has not been seen for a long time."""
        uid, name = handle.uid, handle.spec.name
        rt = engine.state.devices.get(uid)
        failing = rt is not None and rt.failed_commands >= c.COMMAND_FAILED_ISSUE_AFTER
        self._set_issue(c.ISSUE_COMMAND_FAILED, handle.entry_id, active=failing, placeholders={"name": name})
        explanation = result.explanations.get(uid)
        if explanation is not None and explanation.phase is Phase.DEVICE_UNAVAILABLE:
            since = self._unavailable_since.setdefault(uid, now)
        else:
            self._unavailable_since.pop(uid, None)
            since = None
        missing = since is not None and now - since >= c.ENTITY_UNAVAILABLE_ISSUE_AFTER
        self._set_issue(
            c.ISSUE_ENTITY_UNAVAILABLE,
            handle.entry_id,
            active=missing,
            placeholders={"name": name, "entity": handle.spec.entity_id or ""},
        )


def _finite(value: float, default: float) -> float:
    return value if math.isfinite(value) else default


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except TypeError, ValueError:
        return default
