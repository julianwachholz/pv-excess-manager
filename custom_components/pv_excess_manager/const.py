"""Constants: domain, entry-data keys and defaults (sections 9.2-9.5), adapter constants (Appendix A)."""

from datetime import time, timedelta
from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.util.hass_dict import HassKey
from slugify import slugify

if TYPE_CHECKING:
    from .hub import Hub

NAME = "PV Excess Manager"
AUTHOR = "Julian Wachholz"
DOMAIN = "pv_excess_manager"

DATA_HUB: HassKey[Hub] = HassKey(DOMAIN)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SWITCH, Platform.NUMBER]

CONFIG_VERSION = 2
CONFIG_MINOR_VERSION = 1

# --- Device types ----------------------------------------------------------------------------------------------

CONF_DEVICE_TYPE = "device_type"
DEVICE_MAIN = "main"
DEVICE_BASIC = "basic"
DEVICE_VARIABLE = "variable"
DEVICE_SELF_REGULATING = "self_regulating"
DEVICE_TYPES = (DEVICE_BASIC, DEVICE_VARIABLE, DEVICE_SELF_REGULATING)

MAIN_UNIQUE_ID = "main"  # entry unique id and device identifier of the main entry

# --- Main entry (9.2) ------------------------------------------------------------------------------------------

CONF_GRID_CONSUMPTION_ENTITY_ID = "grid_consumption_entity_id"
CONF_GRID_INVERT = "grid_invert"
CONF_POWER_PRODUCTION_ENTITY_IDS = "power_production_entity_ids"
CONF_BATTERY_CONSUMPTION_ENTITY_ID = "battery_consumption_entity_id"
CONF_BATTERY_INVERT = "battery_invert"
CONF_BATTERY_SOC_ENTITY_ID = "battery_soc_entity_id"
CONF_BATTERY_CHARGE_POWER_W = "battery_charge_power_w"
CONF_RESET_TIME = "reset_time"
CONF_MIN_INTERVAL_SEC = "min_interval_sec"
CONF_HEARTBEAT_SEC = "heartbeat_sec"
CONF_INPUT_MAX_AGE_SEC = "input_max_age_sec"
CONF_SOC_MAX_AGE_SEC = "soc_max_age_sec"
CONF_HOLD_SEC = "hold_sec"
CONF_SMOOTHING_SEC = "smoothing_sec"
CONF_PRODUCTION_INCLUDES_BATTERY = "production_includes_battery"
CONF_MAX_POWER_W = "max_power_w"
CONF_BALANCE_TOLERANCE_W = "balance_tolerance_w"

DEFAULT_RESET_TIME = time(5, 0)
DEFAULT_MIN_INTERVAL_SEC = 5
DEFAULT_HEARTBEAT_SEC = 10
DEFAULT_INPUT_MAX_AGE_SEC = 90
DEFAULT_SOC_MAX_AGE_SEC = 900
DEFAULT_HOLD_SEC = 120
DEFAULT_SMOOTHING_SEC = 60
DEFAULT_MAX_POWER_W = 30000
DEFAULT_BALANCE_TOLERANCE_W = 200

# --- Device entries (9.3-9.5) ----------------------------------------------------------------------------------

CONF_NAME = "name"
CONF_UNIQUE_ID = "unique_id"
CONF_SLUG = "slug"
CONF_DEVICE_IDENTIFIER = "device_identifier"
CONF_INITIAL_MANAGED = "initial_managed"
CONF_MIGRATED_FROM = "migrated_from"

CONF_ENTITY_ID = "entity_id"
CONF_NOMINAL_POWER = "nominal_power"
CONF_POWER_SENSOR_ENTITY_ID = "power_sensor_entity_id"
CONF_CHECK_USABLE_TEMPLATE = "check_usable_template"
CONF_DELAY_ACTIVATE_MIN = "delay_activate_min"
CONF_ONTIME_DURATION_MIN = "ontime_duration_min"
CONF_DELAY_DEACTIVATE_MIN = "delay_deactivate_min"
CONF_OFFTIME_DURATION_MIN = "offtime_duration_min"
CONF_RAMP_GRACE_MIN = "ramp_grace_min"
CONF_EXTERNAL_OVERRIDE_MIN = "external_override_min"
CONF_ACTIVATE_ACTIONS = "activate_actions"
CONF_DEACTIVATE_ACTIONS = "deactivate_actions"
CONF_STANDBY_POWER = "standby_power"
CONF_MAX_DAILY_RUNTIME = "max_daily_runtime"
CONF_PRIORITY = "priority"
CONF_BATTERY_MIN_SOC = "battery_min_soc"

# policies section
CONF_PRIORITY_TEMPLATE = "priority_template"
CONF_BATTERY_MIN_SOC_TEMPLATE = "battery_min_soc_template"

# goal section
CONF_GOAL_ENABLED = "goal_enabled"
CONF_GOAL_NEEDED_TEMPLATE = "goal_needed_template"
CONF_GOAL_DONE_TEMPLATE = "goal_done_template"
CONF_GOAL_LATEST_START = "goal_latest_start"
CONF_GOAL_FORCE_UNTIL = "goal_force_until"
CONF_GOAL_FORCE_TEMPLATE = "goal_force_template"
CONF_GOAL_MAX_FORCED_MIN = "goal_max_forced_min"
CONF_GOAL_SURPLUS_USE = "goal_surplus_use"

# variable
CONF_POWER_ENTITY_ID = "power_entity_id"
CONF_POWER_MAX = "power_max"
CONF_POWER_STEP = "power_step"
CONF_DURATION_POWER_MIN = "duration_power_min"
CONF_POWER_DIVIDE_FACTOR = "power_divide_factor"

# self_regulating
CONF_FEED_ACTIONS = "feed_actions"
CONF_FEED_INTERVAL_SEC = "feed_interval_sec"
CONF_IDLE_RELEASE_MIN = "idle_release_min"

DEFAULT_PRIORITY = 100
DEFAULT_BATTERY_MIN_SOC = 0.0
DEFAULT_ONTIME_DURATION_MIN = 30
DEFAULT_RAMP_GRACE_MIN = 3
DEFAULT_EXTERNAL_OVERRIDE_MIN = 60
DEFAULT_GOAL_MAX_FORCED_MIN = 120
DEFAULT_GOAL_SURPLUS_USE = "always"
DEFAULT_POWER_STEP = 230
DEFAULT_POWER_DIVIDE_FACTOR = 1
DEFAULT_SELFREG_NOMINAL_POWER = 1380
DEFAULT_SELFREG_POWER_MAX = 11000
DEFAULT_FEED_INTERVAL_SEC = 5
DEFAULT_IDLE_RELEASE_MIN = 10
DEFAULT_SELFREG_DELAY_ACTIVATE_MIN = 1
DEFAULT_SELFREG_DELAY_DEACTIVATE_MIN = 5

TEMPLATE_KEYS = (
    CONF_CHECK_USABLE_TEMPLATE,
    CONF_PRIORITY_TEMPLATE,
    CONF_BATTERY_MIN_SOC_TEMPLATE,
    CONF_GOAL_NEEDED_TEMPLATE,
    CONF_GOAL_DONE_TEMPLATE,
    CONF_GOAL_FORCE_TEMPLATE,
)

RESERVED_SLUGS = frozenset({"main", "configuration", "data", "managed", "virtual_excess", "house", "grid", "surplus"})

# Integrations whose entities write only when their value changes (3.4).
ON_CHANGE_ONLY_DOMAINS = frozenset(
    {
        "template",
        "min_max",
        "group",
        "filter",
        "statistics",
        "derivative",
        "integration",
        "utility_meter",
        "energy",  # inverted and combined power sensors of the Energy dashboard
    }
)

# --- Adapter constants (Appendix A) ------------------------------------------------------------------------------

CONTEXT_MEMORY = timedelta(seconds=120)
SAVE_DELAY = 10  # seconds
STATUS_WRITE_MIN = timedelta(seconds=60)
INPUTS_UNAVAILABLE_ISSUE_AFTER = timedelta(minutes=10)
TEMPLATE_ERROR_ISSUE_AFTER = timedelta(minutes=10)
COMMAND_FAILED_ISSUE_AFTER = 3  # failed TURN_ON/TURN_OFF of one device in a row
ENTITY_UNAVAILABLE_ISSUE_AFTER = timedelta(minutes=10)  # controlled entity of a managed device without observation
INTERNAL_ERROR_ISSUE_AFTER = 5  # cycles in a row that failed

STORAGE_KEY = f"{DOMAIN}.state"
STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 1

# --- Events, services, repair issues -------------------------------------------------------------------------------

EVENT_DECISION = f"{DOMAIN}_decision"
EVENT_DECISION_KINDS = frozenset(
    {"command", "goal", "data_status", "external_change", "command_failed", "displacement"}
)

SERVICE_RELOAD = "reload"
SERVICE_GET_DECISION_LOG = "get_decision_log"
SERVICE_RESET_DEVICE_RUNTIME = "reset_device_runtime"
SERVICE_RESET_GOAL = "reset_goal"
ATTR_LIMIT = "limit"
DECISION_LOG_DEFAULT_LIMIT = 50
DECISION_LOG_MAX_LIMIT = 500

ISSUE_TEMPLATE_SENSOR_INPUTS = "template_sensor_inputs"
ISSUE_INPUTS_UNAVAILABLE = "inputs_unavailable"
ISSUE_PRODUCTION_UNTRUSTED = "production_untrusted"
ISSUE_TEMPLATE_ERROR = "template_error"
ISSUE_NEEDS_CONFIGURATION = "needs_configuration"
ISSUE_COMMAND_FAILED = "command_failed"
ISSUE_ENTITY_UNAVAILABLE = "entity_unavailable"
ISSUE_INTERNAL_ERROR = "internal_error"

# unique-id suffixes of the main entry's entities (`pv_excess_manager_<key>`)
MAIN_ENTITY_KEYS = frozenset(
    {
        "managed_power",
        "virtual_excess_power",
        "house_consumption",
        "grid_import",
        "grid_export",
        "surplus",
        "data_status",
    }
)


def slugify_name(name: str) -> str:
    """Slug of a device name (same output as 0.5's `name_to_unique_id`)."""
    return slugify(name).replace("-", "_")


def device_entity_key(slug: str, key: str) -> str:
    """
    Unique-id suffix of a device entity: `<slug>_<key>`.

    A migrated device may have a slug the flow now rejects (for example `data`, from a device named "Data"); where
    `<slug>_<key>` is the suffix of a main entity, the new device entity gets `<slug>_device_<key>` instead, so it
    does not collide with it.
    """
    plain = f"{slug}_{key}"
    return f"{slug}_device_{key}" if plain in MAIN_ENTITY_KEYS else plain


def issue_id(key: str, entry_id: str) -> str:
    """Repair issue id of `key` for a config entry (7.5)."""
    return f"{key}_{entry_id}"


# --- Config flow, options flow and migration (9.1-9.7) -------------------------------------------------------------

MAIN_TITLE = "Configuration"

SECTION_DATA_QUALITY = "data_quality"
SECTION_POLICIES = "policies"
SECTION_GOAL = "goal"

GOAL_SURPLUS_USES = ("always", "while_pending")

ERROR_NAME_EXISTS = "name_exists"
ERROR_NAME_RESERVED = "name_reserved"
ERROR_INVALID_TEMPLATE = "invalid_template"
ERROR_NOMINAL_POWER_REQUIRED = "nominal_power_required"
ERROR_POWER_MAX_LE_NOMINAL = "power_max_le_nominal"
ERROR_STEP_INVALID = "step_invalid"
ERROR_NEEDS_ACTIONS = "needs_actions"
ERROR_FEED_ACTIONS_REQUIRED = "feed_actions_required"
ERROR_GOAL_CONDITIONS_REQUIRED = "goal_conditions_required"
ERROR_FORCE_UNTIL_INVALID = "force_until_invalid"
ERROR_ENTITY_NOT_FOUND = "entity_not_found"
ERROR_ENTITY_IN_USE = "entity_in_use"

PLACEHOLDER_TEMPLATES = "templates"  # labels of the invalid template fields, named by `invalid_template`

ABORT_ALREADY_CONFIGURED = "already_configured"
ABORT_NOT_CONFIGURED = "not_configured"

# Version-1 keys that version 2 drops or converts (9.7)
CONF_REFRESH_PERIOD_SEC = "refresh_period_sec"
CONF_SUBSCRIBE_TO_EVENTS = "subscribe_to_events"
CONF_POWER_PRODUCTION_ENTITY_ID = "power_production_entity_id"
CONF_MIN_DAILY_RUNTIME = "min_daily_runtime"
CONF_OFFPEAK_TIME = "offpeak_time"
CONF_CHANGE_POWER_SERVICE = "change_power_service"
CONF_MIN_CURRENT = "min_current"
CONF_MAX_CURRENT = "max_current"
CONF_VOLTAGE = "voltage"
DEVICE_PHASE_SWITCHING_WALLBOX = "phase_switching_wallbox"
DEFAULT_WALLBOX_MIN_CURRENT = 6
DEFAULT_WALLBOX_MAX_CURRENT = 16
DEFAULT_WALLBOX_VOLTAGE = 230
MIGRATED_EXTERNAL_OVERRIDE_MIN = 0  # migrated devices: outside switching holds them for min on/off only
NO_LIMIT_DAILY_RUNTIME_MIN = 1440

GOECHARGER_PLATFORM = "goecharger_api2"
GOE_FEED_PRESET: list[dict] = [
    {
        "action": "goecharger_api2.set_pv_data",
        "data": {"pgrid": "{{ pgrid }}", "ppv": "{{ ppv }}", "pakku": "{{ pakku }}"},
    }
]

ISSUE_WALLBOX_MIGRATED = "wallbox_migrated"
ISSUE_RUNTIME_GOAL_MIGRATED = "runtime_goal_migrated"
ISSUE_MIGRATION_INCOMPLETE = "migration_incomplete"
