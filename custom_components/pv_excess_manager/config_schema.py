"""Config and options flow schemas per kind, with collapsed sections; `flatten()` and `nest()` (9.1-9.5)."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.fan import DOMAIN as FAN_DOMAIN
from homeassistant.components.humidifier import DOMAIN as HUMIDIFIER_DOMAIN
from homeassistant.components.input_boolean import DOMAIN as INPUT_BOOLEAN_DOMAIN
from homeassistant.components.input_number import DOMAIN as INPUT_NUMBER_DOMAIN
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from . import const as c

CONTROLLED_DOMAINS = [
    INPUT_BOOLEAN_DOMAIN,
    SWITCH_DOMAIN,
    HUMIDIFIER_DOMAIN,
    CLIMATE_DOMAIN,
    FAN_DOMAIN,
    LIGHT_DOMAIN,
    SELECT_DOMAIN,
]
POWER_ENTITY_DOMAINS = [INPUT_NUMBER_DOMAIN, NUMBER_DOMAIN, FAN_DOMAIN, LIGHT_DOMAIN]
COLLAPSED = {"collapsed": True}


class TemplateText(selector.TemplateSelector):
    """
    Template selector that leaves validation to the flow.

    The stock selector rejects an invalid template during schema validation, before the flow can report the
    translated `invalid_template` error (9.6); this one only checks that the value is a string.
    """

    def __call__(self, data: Any) -> str:
        """Accept any string."""
        if not isinstance(data, str):
            msg = "template value should be a string"
            raise vol.Invalid(msg)
        return data


def _number(
    minimum: float | None = None, maximum: float | None = None, unit: str | None = None, step: float = 1
) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(mode=selector.NumberSelectorMode.BOX, step=step)
    if minimum is not None:
        config["min"] = minimum
    if maximum is not None:
        config["max"] = maximum
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _minutes(maximum: float) -> selector.NumberSelector:
    return _number(0, maximum, "min")


def _watts(minimum: float | None = 0) -> selector.NumberSelector:
    return _number(minimum, None, "W")


def _power_entity(*, multiple: bool = False) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            multiple=multiple,
            filter=[
                selector.EntityFilterSelectorConfig(domain=SENSOR_DOMAIN, device_class=SensorDeviceClass.POWER),
                selector.EntityFilterSelectorConfig(domain=NUMBER_DOMAIN, device_class=NumberDeviceClass.POWER),
                selector.EntityFilterSelectorConfig(domain=INPUT_NUMBER_DOMAIN),
            ],
        )
    )


def _soc_entity() -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            filter=[
                selector.EntityFilterSelectorConfig(domain=SENSOR_DOMAIN, device_class=SensorDeviceClass.BATTERY),
                selector.EntityFilterSelectorConfig(domain=NUMBER_DOMAIN, device_class=NumberDeviceClass.BATTERY),
                selector.EntityFilterSelectorConfig(domain=INPUT_NUMBER_DOMAIN),
            ]
        )
    )


def _entity(domains: list[str]) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domains))


TEXT = selector.TextSelector()
BOOLEAN = selector.BooleanSelector()
TIME = selector.TimeSelector()
ACTION = selector.ActionSelector()
TEMPLATE = TemplateText()


# --- Main entry (9.2) ------------------------------------------------------------------------------------------------


def main_schema() -> vol.Schema:
    """Form of the main entry."""
    data_quality = vol.Schema(
        {
            vol.Optional(c.CONF_INPUT_MAX_AGE_SEC, default=c.DEFAULT_INPUT_MAX_AGE_SEC): _number(0, 3600, "s"),
            vol.Optional(c.CONF_SOC_MAX_AGE_SEC, default=c.DEFAULT_SOC_MAX_AGE_SEC): _number(0, 86400, "s"),
            vol.Optional(c.CONF_HOLD_SEC, default=c.DEFAULT_HOLD_SEC): _number(10, 3600, "s"),
            vol.Optional(c.CONF_SMOOTHING_SEC, default=c.DEFAULT_SMOOTHING_SEC): _number(0, 600, "s"),
            vol.Optional(c.CONF_PRODUCTION_INCLUDES_BATTERY, default=False): BOOLEAN,
            vol.Optional(c.CONF_MAX_POWER_W, default=c.DEFAULT_MAX_POWER_W): _watts(1),
            vol.Optional(c.CONF_BALANCE_TOLERANCE_W, default=c.DEFAULT_BALANCE_TOLERANCE_W): _watts(),
        }
    )
    return vol.Schema(
        {
            vol.Required(c.CONF_GRID_CONSUMPTION_ENTITY_ID): _power_entity(),
            vol.Optional(c.CONF_GRID_INVERT, default=False): BOOLEAN,
            vol.Optional(c.CONF_POWER_PRODUCTION_ENTITY_IDS, default=[]): _power_entity(multiple=True),
            vol.Optional(c.CONF_BATTERY_CONSUMPTION_ENTITY_ID): _power_entity(),
            vol.Optional(c.CONF_BATTERY_INVERT, default=False): BOOLEAN,
            vol.Optional(c.CONF_BATTERY_SOC_ENTITY_ID): _soc_entity(),
            vol.Optional(c.CONF_BATTERY_CHARGE_POWER_W): _watts(),
            vol.Optional(c.CONF_RESET_TIME, default=c.DEFAULT_RESET_TIME.isoformat()): TIME,
            vol.Optional(c.CONF_MIN_INTERVAL_SEC, default=c.DEFAULT_MIN_INTERVAL_SEC): _number(1, 60, "s"),
            vol.Optional(c.CONF_HEARTBEAT_SEC, default=c.DEFAULT_HEARTBEAT_SEC): _number(5, 60, "s"),
            vol.Required(c.SECTION_DATA_QUALITY): section(data_quality, COLLAPSED),
        }
    )


# --- New device: name and kind (9.1) ---------------------------------------------------------------------------------


def device_schema() -> vol.Schema:
    """First step of a device flow: name and kind."""
    return vol.Schema(
        {
            vol.Required(c.CONF_NAME): TEXT,
            vol.Required(c.CONF_DEVICE_TYPE, default=c.DEVICE_BASIC): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(c.DEVICE_TYPES),
                    translation_key="device_type",
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        }
    )


# --- Device kinds (9.3-9.5) ------------------------------------------------------------------------------------------


def _policies_section() -> section:
    return section(
        vol.Schema(
            {
                vol.Optional(c.CONF_PRIORITY_TEMPLATE): TEMPLATE,
                vol.Optional(c.CONF_BATTERY_MIN_SOC_TEMPLATE): TEMPLATE,
            }
        ),
        COLLAPSED,
    )


def _goal_section() -> section:
    return section(
        vol.Schema(
            {
                vol.Optional(c.CONF_GOAL_ENABLED, default=False): BOOLEAN,
                vol.Optional(c.CONF_GOAL_NEEDED_TEMPLATE): TEMPLATE,
                vol.Optional(c.CONF_GOAL_DONE_TEMPLATE): TEMPLATE,
                vol.Optional(c.CONF_GOAL_LATEST_START): TIME,
                vol.Optional(c.CONF_GOAL_FORCE_UNTIL): TIME,
                vol.Optional(c.CONF_GOAL_FORCE_TEMPLATE): TEMPLATE,
                vol.Optional(c.CONF_GOAL_MAX_FORCED_MIN, default=c.DEFAULT_GOAL_MAX_FORCED_MIN): _number(
                    1, 1440, "min"
                ),
                vol.Optional(c.CONF_GOAL_SURPLUS_USE, default=c.DEFAULT_GOAL_SURPLUS_USE): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(c.GOAL_SURPLUS_USES),
                        translation_key="goal_surplus_use",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        ),
        COLLAPSED,
    )


def _name(*, with_name: bool) -> dict[vol.Marker, Any]:
    return {vol.Required(c.CONF_NAME): TEXT} if with_name else {}


def _switched_fields(*, variable: bool) -> dict[vol.Marker, Any]:
    """Fields shared by `basic` and `variable` (9.3), in form order."""
    fields: dict[vol.Marker, Any] = {
        vol.Required(c.CONF_ENTITY_ID): _entity(CONTROLLED_DOMAINS),
        vol.Required(c.CONF_NOMINAL_POWER): _watts(),
        vol.Optional(c.CONF_POWER_SENSOR_ENTITY_ID): _power_entity(),
    }
    if variable:
        fields |= {
            vol.Optional(c.CONF_POWER_ENTITY_ID): _entity(POWER_ENTITY_DOMAINS),
            vol.Required(c.CONF_POWER_MAX): _watts(),
            vol.Optional(c.CONF_POWER_STEP, default=c.DEFAULT_POWER_STEP): _watts(),
            vol.Optional(c.CONF_DURATION_POWER_MIN, default=0): _minutes(1440),
            vol.Optional(c.CONF_POWER_DIVIDE_FACTOR, default=c.DEFAULT_POWER_DIVIDE_FACTOR): _number(1, None, None),
        }
    fields |= {
        vol.Optional(c.CONF_CHECK_USABLE_TEMPLATE): TEMPLATE,
        vol.Optional(c.CONF_DELAY_ACTIVATE_MIN, default=0): _minutes(1440),
        vol.Optional(c.CONF_ONTIME_DURATION_MIN, default=c.DEFAULT_ONTIME_DURATION_MIN): _minutes(1440),
        vol.Optional(c.CONF_DELAY_DEACTIVATE_MIN, default=0): _minutes(1440),
        vol.Optional(c.CONF_OFFTIME_DURATION_MIN, default=0): _minutes(1440),
        vol.Optional(c.CONF_RAMP_GRACE_MIN, default=c.DEFAULT_RAMP_GRACE_MIN): _minutes(60),
        vol.Optional(c.CONF_EXTERNAL_OVERRIDE_MIN, default=c.DEFAULT_EXTERNAL_OVERRIDE_MIN): _minutes(1440),
        vol.Optional(c.CONF_ACTIVATE_ACTIONS): ACTION,
        vol.Optional(c.CONF_DEACTIVATE_ACTIONS): ACTION,
        vol.Optional(c.CONF_STANDBY_POWER, default=0): _watts(),
        vol.Optional(c.CONF_MAX_DAILY_RUNTIME): _number(1, 1440, "min"),
        vol.Required(c.SECTION_POLICIES): _policies_section(),
        vol.Required(c.SECTION_GOAL): _goal_section(),
    }
    return fields


def basic_schema(*, with_name: bool) -> vol.Schema:
    """Form of an on/off device; the options flow adds the name (a rename keeps the slug)."""
    return vol.Schema(_name(with_name=with_name) | _switched_fields(variable=False))


def variable_schema(*, with_name: bool) -> vol.Schema:
    """Form of a variable-power device."""
    return vol.Schema(_name(with_name=with_name) | _switched_fields(variable=True))


def self_regulating_schema(*, with_name: bool) -> vol.Schema:
    """Form of a self-regulating device; feed actions are suggested with the go-e preset."""
    return vol.Schema(
        _name(with_name=with_name)
        | {
            vol.Required(c.CONF_POWER_SENSOR_ENTITY_ID): _power_entity(),
            vol.Required(c.CONF_NOMINAL_POWER, default=c.DEFAULT_SELFREG_NOMINAL_POWER): _watts(),
            vol.Required(c.CONF_POWER_MAX, default=c.DEFAULT_SELFREG_POWER_MAX): _watts(),
            vol.Optional(c.CONF_CHECK_USABLE_TEMPLATE): TEMPLATE,
            vol.Optional(c.CONF_FEED_ACTIONS, description={"suggested_value": c.GOE_FEED_PRESET}): ACTION,
            vol.Optional(c.CONF_FEED_INTERVAL_SEC, default=c.DEFAULT_FEED_INTERVAL_SEC): _number(2, 60, "s"),
            vol.Optional(c.CONF_IDLE_RELEASE_MIN, default=c.DEFAULT_IDLE_RELEASE_MIN): _number(1, 120, "min"),
            vol.Optional(c.CONF_DELAY_ACTIVATE_MIN, default=c.DEFAULT_SELFREG_DELAY_ACTIVATE_MIN): _minutes(60),
            vol.Optional(c.CONF_DELAY_DEACTIVATE_MIN, default=c.DEFAULT_SELFREG_DELAY_DEACTIVATE_MIN): _minutes(60),
            vol.Optional(c.CONF_ACTIVATE_ACTIONS): ACTION,
            vol.Optional(c.CONF_DEACTIVATE_ACTIONS): ACTION,
            vol.Required(c.SECTION_POLICIES): _policies_section(),
        }
    )


def kind_schema(device_type: str, *, with_name: bool) -> vol.Schema:
    """Form of a device kind."""
    factories = {
        c.DEVICE_BASIC: basic_schema,
        c.DEVICE_VARIABLE: variable_schema,
        c.DEVICE_SELF_REGULATING: self_regulating_schema,
    }
    return factories[device_type](with_name=with_name)


# --- Flat entry data <-> nested form values --------------------------------------------------------------------------


def _key(marker: Any) -> str:
    return str(marker.schema if isinstance(marker, vol.Marker) else marker)


def fields(schema: vol.Schema) -> list[str]:
    """Every stored key of a form, section fields included."""
    keys: list[str] = []
    for marker, value in schema.schema.items():
        if isinstance(value, section):
            keys.extend(fields(value.schema))
        else:
            keys.append(_key(marker))
    return keys


def sections(schema: vol.Schema) -> dict[str, list[str]]:
    """Section name -> its stored keys."""
    return {
        _key(marker): fields(value.schema) for marker, value in schema.schema.items() if isinstance(value, section)
    }


def _empty(value: Any) -> bool:
    return value is None or value in ("", [])


def flatten(schema: vol.Schema, user_input: Mapping[str, Any]) -> dict[str, Any]:
    """
    Flatten validated form input into entry data.

    Section values are lifted to the top level; empty optional values (blank template, no actions) are left out,
    so clearing a field removes it from the entry data.
    """
    flat: dict[str, Any] = {}
    for marker, value in schema.schema.items():
        key = _key(marker)
        if key not in user_input:
            continue
        if isinstance(value, section):
            flat |= flatten(value.schema, user_input[key] or {})
        elif not _empty(user_input[key]) or key == c.CONF_POWER_PRODUCTION_ENTITY_IDS:
            flat[key] = user_input[key]
    return flat


def nest(schema: vol.Schema, data: Mapping[str, Any]) -> dict[str, Any]:
    """Suggested values for a form from flat entry data (the options flow prefills with them)."""
    nested: dict[str, Any] = {}
    for marker, value in schema.schema.items():
        key = _key(marker)
        if isinstance(value, section):
            nested[key] = nest(value.schema, data)
        elif key in data and data[key] is not None:
            nested[key] = data[key]
    return nested
