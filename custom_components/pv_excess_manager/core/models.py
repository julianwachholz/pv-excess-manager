"""
Enums, constants and data types of the pure decision core (no Home Assistant imports).

All datetimes are aware UTC. Power is in W, state of charge in %.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from typing import Literal

# --- Constants (Appendix A) -------------------------------------------------------------------------------------

DRAWING_THRESHOLD_W = 100.0
SUSPECT_ZERO_PREV_W = 300.0
SUSPECT_ZERO_CONFIRM = timedelta(seconds=75)  # bounded by hold / 2
FRAME_WAIT = timedelta(seconds=10)
METER_LAG = timedelta(seconds=2)
SAMPLE_HISTORY = timedelta(seconds=180)
METER_SETTLE = timedelta(seconds=5)
METER_SETTLE_MAX = timedelta(seconds=90)
COMMAND_TIMEOUT = timedelta(seconds=60)
STANDBY_CONFIRM = timedelta(seconds=60)
SOC_HYSTERESIS = 2.0
DISPLACE_MIN_RATIO = 0.5
DISPLACE_MIN_W = 300.0
SATURATION_MARGIN_W = 700.0
SATURATION_RELEASE = timedelta(minutes=10)
REFUSED_START_LIMIT = 3
LOG_MAXLEN = 500
CAPTURE_WINDOW = timedelta(minutes=30)
# A device whose TURN_ON/TURN_OFF failed (raised or had no effect) is left alone before the next attempt:
# COMMAND_TIMEOUT after the first failure, doubling with every further failure in a row, at most COMMAND_RETRY_MAX.
COMMAND_RETRY_MAX = timedelta(minutes=30)
# A step this far before the previous one means the clock was set back: the input history and status restart.
CLOCK_STEP_BACK = timedelta(seconds=30)

# Plausibility bounds of section 3.3 that are not configurable.
PRODUCTION_MIN_W = -100.0  # production readings between this and 0 are clamped to 0
DEVICE_POWER_MIN_W = -50.0  # device power readings between this and 0 are clamped to 0


# --- Enums (2.1) ---------------------------------------------------------------------------------------------


class DataStatus(StrEnum):
    """Status of the main input data."""

    STARTING = "starting"
    OK = "ok"
    HOLD = "hold"
    STOPPED = "stopped"


class Quality(StrEnum):
    """Quality of one reading."""

    OK = "ok"
    HELD = "held"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"
    NOT_NUMERIC = "not_numeric"
    BAD_UNIT = "bad_unit"
    OUT_OF_RANGE = "out_of_range"
    STALE = "stale"
    SUSPECT_ZERO = "suspect_zero"
    OFFLINE_ZERO = "offline_zero"  # production entity unavailable, counted as 0 W


class Kind(StrEnum):
    """Device kind."""

    BASIC = "basic"
    VARIABLE = "variable"
    SELF_REGULATING = "self_regulating"


class Phase(StrEnum):
    """State of the per-device status sensor; never "unavailable"/"unknown"."""

    UNMANAGED = "unmanaged"
    DEVICE_UNAVAILABLE = "device_unavailable"
    BLOCKED = "blocked"
    OFF = "off"
    STARTING = "starting"
    ON = "on"
    STOPPING = "stopping"
    LOCKED_ON = "locked_on"
    LOCKED_OFF = "locked_off"
    FORCED = "forced"
    FEEDING = "feeding"
    IDLE = "idle"
    ERROR = "error"


class GoalPhase(StrEnum):
    """Phase of a device goal."""

    IDLE = "idle"
    PENDING = "pending"
    FORCED = "forced"
    DONE = "done"
    FAILED = "failed"


class SurplusUse(StrEnum):
    """When a goal device may run on surplus."""

    ALWAYS = "always"
    WHILE_PENDING = "while_pending"


class CommandKind(StrEnum):
    """Kind of a command to a device."""

    TURN_ON = "turn_on"
    TURN_OFF = "turn_off"
    SET_POWER = "set_power"
    HOOK_START = "hook_start"
    HOOK_STOP = "hook_stop"


class CommandClass(StrEnum):
    """Immediate commands always pass; surplus commands are rate limited (4.5)."""

    IMMEDIATE = "immediate"
    SURPLUS = "surplus"


class LockReason(StrEnum):
    """Why a device is locked."""

    MIN_ON = "min_on"
    MIN_OFF = "min_off"
    EXTERNAL = "external"
    MANUAL = "manual"


class Reason(StrEnum):
    """Reason codes (7.1); `reasons.format_reason` turns them into English sentences."""

    NOT_MANAGED = "not_managed"
    NOT_CONFIGURED = "not_configured"
    NEEDS_CONFIGURATION = "needs_configuration"
    ENTITY_UNAVAILABLE = "entity_unavailable"
    DATA_STARTING = "data_starting"
    DATA_HOLD = "data_hold"
    DATA_STOPPED = "data_stopped"
    INTERNAL_ERROR = "internal_error"
    NOT_USABLE = "not_usable"
    TEMPLATE_ERROR = "template_error"
    BATTERY_BELOW_MIN = "battery_below_min"
    BATTERY_SOC_UNKNOWN = "battery_soc_unknown"
    MAX_RUNTIME_REACHED = "max_runtime_reached"
    STANDBY_LATCHED = "standby_latched"
    START_BLOCKED = "start_blocked"
    MIN_ON_TIME = "min_on_time"
    MIN_OFF_TIME = "min_off_time"
    POWER_HOLD = "power_hold"
    WAITING_ACTIVATION_DELAY = "waiting_activation_delay"
    WAITING_DEACTIVATION_DELAY = "waiting_deactivation_delay"
    WAITING_FOR_METER = "waiting_for_meter"
    SURPLUS_NOT_CONFIRMED = "surplus_not_confirmed"
    WAITING_FOR_DISPLACED = "waiting_for_displaced"
    DISPLACED = "displaced"
    NOT_DISPLACING = "not_displacing"
    SURPLUS_SUFFICIENT = "surplus_sufficient"
    SURPLUS_INSUFFICIENT = "surplus_insufficient"
    POWER_CHANGED = "power_changed"
    GOAL_IDLE = "goal_idle"
    GOAL_PENDING = "goal_pending"
    GOAL_FORCED = "goal_forced"
    GOAL_FORCE_NOT_ALLOWED = "goal_force_not_allowed"
    GOAL_DONE = "goal_done"
    GOAL_FAILED = "goal_failed"
    GOAL_TEMPLATE_ERROR = "goal_template_error"
    MANUAL = "manual"
    SWITCHED_EXTERNALLY = "switched_externally"
    COMMAND_IN_FLIGHT = "command_in_flight"
    COMMAND_FAILED = "command_failed"
    POWER_UNKNOWN = "power_unknown"
    FEEDING_BUDGET = "feeding_budget"
    SATURATED = "saturated"
    NO_BUDGET = "no_budget"
    NOT_ACCEPTING = "not_accepting"
    DEVICE_OFFLINE = "device_offline"
    DEVICE_RETURNED = "device_returned"


# --- Specs (2.2) ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Limits:
    """Plausibility limits."""

    max_power_w: float = 30000  # |grid|, |battery|, production upper bound
    balance_tolerance_w: float = 200


@dataclass(frozen=True, slots=True)
class MainSpec:
    """Main configuration."""

    tz: tzinfo
    reset_time: time
    grid_entity: str
    grid_invert: bool
    production_entities: tuple[str, ...]
    production_includes_battery: bool
    battery_entity: str | None
    battery_invert: bool
    soc_entity: str | None
    battery_charge_power_w: float | None  # None = gate blocks completely
    min_interval: timedelta  # 5 s
    heartbeat: timedelta  # 10 s
    input_max_age: timedelta | None  # 90 s, grid and battery; None = off
    soc_max_age: timedelta | None  # 900 s; None = off
    on_change_only: frozenset[str]  # entity ids without age check (3.4); set by the hub
    hold: timedelta  # 120 s
    smoothing: timedelta  # 60 s; 0 = off
    limits: Limits


@dataclass(frozen=True, slots=True)
class Timing:
    """Per-device timing."""

    activate_delay: timedelta
    min_on: timedelta
    deactivate_delay: timedelta
    min_off: timedelta
    ramp_grace: timedelta  # default 3 min
    external_override: timedelta  # default 60 min; 0 = only min_on/min_off


@dataclass(frozen=True, slots=True)
class GoalSpec:
    """Goal section of a basic or variable device."""

    latest_start: time | None  # local wall time in the goal day; None = never forced
    force_until: time | None  # end of the forcing window; None = end of goal day
    max_forced: timedelta  # cap on forced runtime per goal day (default 120 min)
    surplus_use: SurplusUse
    has_force_condition: bool


@dataclass(frozen=True, slots=True)
class VariableSpec:
    """Variable-power settings."""

    max_w: float
    step_w: float
    power_hold: timedelta
    divide: float
    has_power_entity: bool


@dataclass(frozen=True, slots=True)
class SelfRegSpec:
    """Self-regulating settings."""

    max_w: float
    feed_interval: timedelta
    idle_release: timedelta
    hook_start_delay: timedelta
    hook_stop_delay: timedelta
    has_feed: bool
    has_hooks: bool


@dataclass(frozen=True, slots=True)
class DeviceSpec:
    """One managed device."""

    uid: str
    slug: str
    name: str
    kind: Kind
    entity_id: str | None  # None for self_regulating
    power_sensor: str | None
    nominal_w: float  # basic: additional draw when on; variable: minimum level; self_regulating: minimum start power
    timing: Timing  # self_regulating: only ramp_grace unused, zeros elsewhere
    standby_w: float  # 0 = off
    max_daily_runtime: timedelta | None
    goal: GoalSpec | None
    variable: VariableSpec | None
    selfreg: SelfRegSpec | None


# --- Per-cycle inputs (2.3) ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reading:
    """One parsed Home Assistant state, produced by the adapter."""

    entity_id: str
    value: float | None  # W or %, sign convention applied; None unless quality OK (or HELD)
    reported: datetime | None  # State.last_reported; None if entity missing
    quality: Quality  # adapter sets OK/MISSING/UNAVAILABLE/NOT_NUMERIC/BAD_UNIT; core adds the rest
    raw: str = ""  # raw state string, for diagnostics


@dataclass(frozen=True, slots=True)
class PolicyValues:
    """Policy values rendered by the adapter (previous-cycle variables)."""

    priority: int  # effective (template if valid, else number entity)
    priority_from_template: bool
    min_soc: float  # effective
    min_soc_from_template: bool
    usable: bool  # template false OR error -> False
    needed: bool | None  # goal templates; None = not configured or error
    done: bool | None
    force_allowed: bool  # True if no template; error -> False
    errors: tuple[str, ...]  # template keys that failed this cycle


@dataclass(frozen=True, slots=True)
class Observed:
    """Observation of one device at cycle time."""

    managed: bool
    is_on: bool | None  # controlled entity; None = no observation; self_regulating: None
    changed_at: datetime | None  # State.last_changed of the controlled entity
    changed_by_us: bool  # context id or parent id is one of ours
    power: Reading | None  # power sensor now; None if none configured
    setpoint_w: float | None  # variable: power entity value x divide, if readable


# --- Frames and outputs (2.5) --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Frame:
    """One meter frame (3.5)."""

    closed_at: datetime  # step time at which it closed
    as_of: datetime  # credit sampling time
    accepted: bool
    problems: tuple[str, ...]
    grid_w: float | None
    battery_w: float | None
    production_w: float | None  # None when production is unknown, untrusted or not configured
    soc: float | None
    credits: Mapping[str, float]  # uid -> credit as of `as_of` (managed devices)
    on_at: Mapping[str, bool]  # uid -> on as of `as_of` (basic/variable)
    power_unknown: frozenset[str]
    surplus_w: float | None  # -grid - battery
    managed_w: float  # sum of credits
    pool_fast_w: float | None  # surplus + managed_w
    power_held: frozenset[str] = frozenset()  # uids whose credit uses a held (not measured) power value
    reported: Mapping[str, datetime | None] = field(default_factory=dict)  # required input -> its value's report time


@dataclass(frozen=True, slots=True)
class PowerSnapshot:
    """Result of the input layer for one step."""

    at: datetime
    status: DataStatus
    frame: Frame | None  # latest accepted frame (held in HOLD, None in STOPPED/STARTING)
    frame_new: bool  # an accepted frame closed in this step
    pool_fast_w: float | None  # from the frame
    pool_w: float | None  # smoothed pool
    soc: float | None
    soc_quality: Quality
    import_w: float | None
    export_w: float | None
    consumption_w: float | None
    managed_now_w: float  # sum of current credits (latest device readings), for display
    inputs: Mapping[str, Reading]  # by role: "grid", "battery", "soc", "pv:<entity>"
    problems: tuple[str, ...]  # e.g. ("battery:stale", "balance", "production_untrusted")


@dataclass(frozen=True, slots=True)
class Feed:
    """Values handed to a self-regulating device's feed actions."""

    budget_w: float
    pgrid_w: float
    ppv_w: float
    pakku_w: float
    draw_w: float


@dataclass(frozen=True, slots=True)
class Command:
    """A command to execute."""

    uid: str
    kind: CommandKind
    cls: CommandClass
    power_w: float | None
    reason: Reason


@dataclass(frozen=True, slots=True)
class Explanation:
    """Why a device is in its phase."""

    phase: Phase
    reason: Reason
    params: Mapping[str, float | str | None]
    until: datetime | None  # lock end / delay end, if any
    pool_w: float | None  # smoothed pool before this device in the cascade
    pool_fast_w: float | None  # fast pool before this device
    free_w: float | None  # unallocated power before this device
    claim_w: float
    keep_w: float
    credit_w: float
    budget_w: float | None
    priority: int
    min_soc: float
    claimed_by: tuple[tuple[str, float], ...]  # higher devices and their claims
    displaced: tuple[str, ...]  # names this device waits for / gives way to


DecisionKind = Literal[
    "command",
    "phase",
    "goal",
    "data_status",
    "external_change",
    "command_failed",
    "setting_changed",
    "day_reset",
    "displacement",
]


@dataclass(frozen=True, slots=True)
class Decision:
    """Decision-log record."""

    at: datetime
    uid: str | None
    name: str
    kind: DecisionKind
    reason: Reason
    message: str
    context: Mapping[str, float | str | None]  # grid_w, battery_w, soc, pool_w, claim_w, power_w


# --- Mutable engine state (2.4; "P" = persisted) -----------------------------------------------------------------


@dataclass(slots=True)
class GoalRuntime:
    """Runtime state of a goal."""

    phase: GoalPhase = GoalPhase.IDLE  # P
    since: datetime | None = None  # P
    rearm: bool = True  # P; DONE re-arms only after `needed` was false once
    forcing_closed: bool = False  # P; set when a forced run ends
    forced_runtime: timedelta = timedelta(0)  # P
    carried_over: bool = False  # P; forced run continued past the day reset (5.4)
    met: bool = False  # P; the goal reached done in this goal day (a re-armed goal is not "not met" at the reset)


@dataclass(slots=True)
class FeedRuntime:
    """Runtime state of a self-regulating device."""

    budget_w: float = 0.0  # budget handed to the device now
    frame_budget_w: float = 0.0  # budget computed on the latest accepted frame (cap between frames)
    last_ok_budget_w: float | None = None
    entitled_w: float = 0.0  # what priority would give it (4.8)
    accepting: bool = True  # P
    idle_since: datetime | None = None
    charging: bool = False  # P; always tracked (4.8)
    charge_pending_since: datetime | None = None
    saturated: bool = False
    saturation_since: datetime | None = None  # candidate timer
    saturated_draw_w: float | None = None
    last_usable: bool | None = None
    last_feed_at: datetime | None = None


@dataclass(slots=True)
class DeviceRuntime:
    """Runtime state of one device."""

    commanded_on: bool | None = None  # P
    last_command_at: datetime | None = None  # P
    last_command_kind: CommandKind | None = None  # P
    on_since: datetime | None = None  # P
    off_since: datetime | None = None  # P
    locked_until: datetime | None = None  # P; min-on / min-off / external / manual lock end
    lock_reason: LockReason | None = None  # P
    power_locked_until: datetime | None = None  # P; variable increase hold
    setpoint_w: float = 0.0  # P; last commanded or adopted power
    runtime_today: timedelta = timedelta(0)  # P
    standby_latched: bool = False  # P
    no_grace: bool = False  # P; set when a forced run ends while the device is on; cleared when it is off
    soc_gate_open: bool = True  # P; hysteresis state
    last_seen_on: bool | None = None  # P; last real observation (never set to None by an observation)
    refused_starts: int = 0  # P; consecutive TURN_ONs the device undid by itself
    start_blocked: bool = False  # P; surplus starts blocked after REFUSED_START_LIMIT
    last_power_w: float | None = None
    last_power_at: datetime | None = None
    activate_since: datetime | None = None
    deactivate_since: datetime | None = None
    standby_since: datetime | None = None
    in_flight: bool = False  # 4.9
    unobserved: bool = False  # the controlled entity had no observation since the latest real one (not persisted)
    displaced_by: str | None = None  # uid of the device this one gives way to (4.4)
    failed_commands: int = 0  # TURN_ON/TURN_OFF failures in a row (not persisted)
    retry_at: datetime | None = None  # no command before this time after a failure (backoff)
    command_error: str | None = None  # error of the latest failed command, if it raised
    goal: GoalRuntime = field(default_factory=GoalRuntime)
    feed: FeedRuntime = field(default_factory=FeedRuntime)


@dataclass(slots=True)
class EngineState:
    """Mutable state of the engine."""

    goal_day: date | None = None  # P
    restored: bool = False  # True until the first step after import_state
    # set by import_state when the goal day changed while Home Assistant was down: uids whose pending goal was not
    # met; the first step logs the day reset and those goals (4.1 step 1, 5.4)
    missed_day_reset: tuple[str, ...] | None = None
    data_status: DataStatus = DataStatus.STARTING
    started_at: datetime | None = None
    last_ok_at: datetime | None = None
    last_step_at: datetime | None = None
    last_switch_at: datetime | None = None  # last TURN_ON/TURN_OFF/SET_POWER
    last_frame: Frame | None = None  # latest accepted frame
    production_untrusted: bool = False
    balance_failing_since: datetime | None = None
    devices: dict[str, DeviceRuntime] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CycleResult:
    """Everything one engine step produced."""

    snapshot: PowerSnapshot
    commands: tuple[Command, ...]
    explanations: Mapping[str, Explanation]
    goals: Mapping[str, GoalRuntime]  # copies
    budgets: Mapping[str, float]  # self-regulating uid -> budget
    unallocated_w: float | None  # free power after the cascade
    decisions: tuple[Decision, ...]  # created in this cycle
