"""Config flow (main entry, then one entry per device) and options flow (9.1-9.6)."""

import uuid
from collections.abc import Mapping
from datetime import time
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from . import config_schema as cs
from . import const as c

MAIN_ENTITY_KEYS = (
    c.CONF_GRID_CONSUMPTION_ENTITY_ID,
    c.CONF_BATTERY_CONSUMPTION_ENTITY_ID,
    c.CONF_BATTERY_SOC_ENTITY_ID,
)
DEVICE_ENTITY_KEYS = (c.CONF_ENTITY_ID, c.CONF_POWER_SENSOR_ENTITY_ID, c.CONF_POWER_ENTITY_ID)


# --- Helpers ---------------------------------------------------------------------------------------------------------


def main_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the main entry, if one exists."""
    return next(
        (e for e in hass.config_entries.async_entries(c.DOMAIN) if e.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN),
        None,
    )


def _entry_slug(entry: ConfigEntry) -> str:
    slug = entry.data.get(c.CONF_SLUG)
    return slug if isinstance(slug, str) and slug else c.slugify_name(str(entry.data.get(c.CONF_NAME) or ""))


def name_error(hass: HomeAssistant, name: str, *, exclude_entry_id: str | None = None, new: bool = True) -> str | None:
    """
    `name_reserved` / `name_exists` for a device name (9.3).

    A new name must give a usable slug; a rename keeps its frozen slug and is only checked for clashes. A name
    clashes when its slug equals another device's frozen slug (its entity ids) or the slug of another device's
    current name (a renamed device's display name and device name).
    """
    slug = c.slugify_name(name)
    if not slug or (new and slug in c.RESERVED_SLUGS):
        return c.ERROR_NAME_RESERVED
    for entry in hass.config_entries.async_entries(c.DOMAIN):
        if entry.entry_id == exclude_entry_id or entry.data.get(c.CONF_DEVICE_TYPE) == c.DEVICE_MAIN:
            continue
        current = c.slugify_name(str(entry.data.get(c.CONF_NAME) or entry.title or ""))
        if slug in (_entry_slug(entry), current):
            return c.ERROR_NAME_EXISTS
    return None


def _entity_exists(hass: HomeAssistant, entity_id: str) -> bool:
    return hass.states.get(entity_id) is not None or er.async_get(hass).async_get(entity_id) is not None


def _template_ok(hass: HomeAssistant, template: str) -> bool:
    try:
        Template(template, hass).ensure_valid()
    except TemplateError:
        return False
    return True


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _time(value: Any) -> time | None:
    if isinstance(value, time):
        return value
    return dt_util.parse_time(value) if isinstance(value, str) and value else None


def _goal_order(value: time, reset: time, *, end: bool = False) -> int:
    """
    Seconds after the start of the goal day (times before the reset time lie after midnight, 5.1).

    With `end=True` (the end of a window), the reset time itself is the end of the goal day, as in the core's
    `in_window`.
    """
    seconds = value.hour * 3600 + value.minute * 60 + value.second
    start = reset.hour * 3600 + reset.minute * 60 + reset.second
    order = (seconds - start) % 86400
    return 86400 if end and order == 0 else order


def reset_time(hass: HomeAssistant) -> time:
    """Return the goal day's reset time of the main entry."""
    entry = main_entry(hass)
    return (_time(entry.data.get(c.CONF_RESET_TIME)) if entry else None) or c.DEFAULT_RESET_TIME


class FormErrors:
    """
    Collects the errors of a device form.

    Flow errors are flat strings, so an error of a field inside a section is reported on the section (the frontend
    shows it above that section, as core integrations do); the first error per field or section wins. Invalid
    templates are also listed by key, so the message can name them (`{templates}` placeholder).
    """

    def __init__(self, schema: vol.Schema) -> None:
        self.section_of = {key: name for name, keys in cs.sections(schema).items() for key in keys}
        self.errors: dict[str, str] = {}
        self.invalid_templates: list[str] = []

    def add(self, key: str, error: str) -> None:
        self.errors.setdefault(self.section_of.get(key, key), error)
        if error == c.ERROR_INVALID_TEMPLATE:
            self.invalid_templates.append(key)

    async def placeholders(self, hass: HomeAssistant, category: str, step_id: str) -> dict[str, str]:
        """Return the `templates` placeholder: the translated labels of the invalid template fields."""
        if not self.invalid_templates:
            return {}
        translations = await async_get_translations(hass, hass.config.language, category, {c.DOMAIN})
        prefix = f"component.{c.DOMAIN}.{category}.step.{step_id}"
        labels = []
        for key in self.invalid_templates:
            section_name = self.section_of.get(key)
            path = f"{prefix}.sections.{section_name}.data.{key}" if section_name else f"{prefix}.data.{key}"
            labels.append(translations.get(path) or key)
        return {c.PLACEHOLDER_TEMPLATES: ", ".join(labels)}


def validate_main(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    """Return the validation errors of main entry data (9.6)."""
    errors: dict[str, str] = {}
    for key in MAIN_ENTITY_KEYS:
        if (entity_id := data.get(key)) and not _entity_exists(hass, entity_id):
            errors[key] = c.ERROR_ENTITY_NOT_FOUND
    for entity_id in data.get(c.CONF_POWER_PRODUCTION_ENTITY_IDS) or []:
        if not _entity_exists(hass, entity_id):
            errors[c.CONF_POWER_PRODUCTION_ENTITY_IDS] = c.ERROR_ENTITY_NOT_FOUND
    return errors


def _validate_power(errors: FormErrors, device_type: str, data: Mapping[str, Any]) -> None:
    nominal = _number(data.get(c.CONF_NOMINAL_POWER))
    if nominal is None or nominal <= 0:
        errors.add(c.CONF_NOMINAL_POWER, c.ERROR_NOMINAL_POWER_REQUIRED)
    if device_type in (c.DEVICE_VARIABLE, c.DEVICE_SELF_REGULATING):
        power_max = _number(data.get(c.CONF_POWER_MAX))
        if power_max is None or (nominal is not None and power_max <= nominal):
            errors.add(c.CONF_POWER_MAX, c.ERROR_POWER_MAX_LE_NOMINAL)
    if device_type == c.DEVICE_VARIABLE:
        step = _number(data.get(c.CONF_POWER_STEP, c.DEFAULT_POWER_STEP))
        if step is None or step <= 0:
            errors.add(c.CONF_POWER_STEP, c.ERROR_STEP_INVALID)


def _validate_goal(errors: FormErrors, data: Mapping[str, Any], reset: time) -> None:
    if not data.get(c.CONF_GOAL_ENABLED):
        return
    if not data.get(c.CONF_GOAL_NEEDED_TEMPLATE) or not data.get(c.CONF_GOAL_DONE_TEMPLATE):
        errors.add(c.CONF_GOAL_NEEDED_TEMPLATE, c.ERROR_GOAL_CONDITIONS_REQUIRED)
    latest = _time(data.get(c.CONF_GOAL_LATEST_START))
    until = _time(data.get(c.CONF_GOAL_FORCE_UNTIL))
    if latest is not None and until is not None and _goal_order(until, reset, end=True) <= _goal_order(latest, reset):
        errors.add(c.CONF_GOAL_FORCE_UNTIL, c.ERROR_FORCE_UNTIL_INVALID)


def _entity_in_use(hass: HomeAssistant, entity_id: str, exclude_entry_id: str | None) -> bool:
    """Tell whether another device already controls `entity_id` (two devices would switch one load)."""
    return any(
        entry.entry_id != exclude_entry_id and entry.data.get(c.CONF_ENTITY_ID) == entity_id
        for entry in hass.config_entries.async_entries(c.DOMAIN)
        if entry.data.get(c.CONF_DEVICE_TYPE) in (c.DEVICE_BASIC, c.DEVICE_VARIABLE)
    )


def validate_device(  # noqa: PLR0913
    hass: HomeAssistant,
    device_type: str,
    schema: vol.Schema,
    data: Mapping[str, Any],
    *,
    reset: time,
    exclude_entry_id: str | None = None,
) -> FormErrors:
    """Return the validation errors of flat device data against its form (9.6)."""
    errors = FormErrors(schema)
    for key in c.TEMPLATE_KEYS:
        if (template := data.get(key)) and not _template_ok(hass, template):
            errors.add(key, c.ERROR_INVALID_TEMPLATE)
    for key in DEVICE_ENTITY_KEYS:
        if (entity_id := data.get(key)) and not _entity_exists(hass, entity_id):
            errors.add(key, c.ERROR_ENTITY_NOT_FOUND)
    _validate_power(errors, device_type, data)
    entity_id = data.get(c.CONF_ENTITY_ID)
    if (
        device_type != c.DEVICE_SELF_REGULATING
        and isinstance(entity_id, str)
        and entity_id.startswith("select.")
        and not (data.get(c.CONF_ACTIVATE_ACTIONS) and data.get(c.CONF_DEACTIVATE_ACTIONS))
    ):
        errors.add(c.CONF_ENTITY_ID, c.ERROR_NEEDS_ACTIONS)
    if (
        device_type != c.DEVICE_SELF_REGULATING
        and isinstance(entity_id, str)
        and _entity_in_use(hass, entity_id, exclude_entry_id)
    ):
        errors.add(c.CONF_ENTITY_ID, c.ERROR_ENTITY_IN_USE)
    if device_type == c.DEVICE_SELF_REGULATING and not data.get(c.CONF_FEED_ACTIONS):
        errors.add(c.CONF_FEED_ACTIONS, c.ERROR_FEED_ACTIONS_REQUIRED)
    if device_type != c.DEVICE_SELF_REGULATING:
        _validate_goal(errors, data, reset)
    return errors


def _keep_hidden(data: Mapping[str, Any], schema: vol.Schema) -> dict[str, Any]:
    """Entry data that the form does not show (slug, unique id, initial values, migrated_from, ...)."""
    shown = set(cs.fields(schema))
    return {key: value for key, value in data.items() if key not in shown}


# --- Config flow -----------------------------------------------------------------------------------------------------


class PVExcessManagerConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """The first flow creates the main entry; later flows add one device each."""

    VERSION = c.CONFIG_VERSION
    MINOR_VERSION = c.CONFIG_MINOR_VERSION

    def __init__(self) -> None:
        self._name = ""
        self._device_type = c.DEVICE_BASIC

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:  # noqa: ARG004
        """Options flow of an entry."""
        return PVExcessManagerOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the main entry form; once the main entry exists, start a device flow."""
        if user_input is None and main_entry(self.hass) is not None:
            return await self.async_step_device()
        schema = cs.main_schema()
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(c.MAIN_UNIQUE_ID)
            self._abort_if_unique_id_configured()
            flat = cs.flatten(schema, user_input)
            errors = validate_main(self.hass, flat)
            if not errors:
                data = {
                    c.CONF_DEVICE_TYPE: c.DEVICE_MAIN,
                    c.CONF_NAME: c.MAIN_TITLE,
                    c.CONF_UNIQUE_ID: c.MAIN_UNIQUE_ID,
                } | flat
                return self.async_create_entry(title=c.MAIN_TITLE, data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name and kind of a new device."""
        if main_entry(self.hass) is None:
            return self.async_abort(reason=c.ABORT_NOT_CONFIGURED)
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input[c.CONF_NAME]).strip()
            if error := name_error(self.hass, name):
                errors[c.CONF_NAME] = error
            else:
                self._name = name
                self._device_type = user_input[c.CONF_DEVICE_TYPE]
                return await self._async_kind_step(self._device_type, None)
        return self.async_show_form(
            step_id="device",
            data_schema=self.add_suggested_values_to_schema(cs.device_schema(), user_input or {}),
            errors=errors,
        )

    async def async_step_basic(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of an on/off device."""
        return await self._async_kind_step(c.DEVICE_BASIC, user_input)

    async def async_step_variable(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of a variable-power device."""
        return await self._async_kind_step(c.DEVICE_VARIABLE, user_input)

    async def async_step_self_regulating(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of a self-regulating device."""
        return await self._async_kind_step(c.DEVICE_SELF_REGULATING, user_input)

    async def _async_kind_step(self, device_type: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        schema = cs.kind_schema(device_type, with_name=False)
        found = FormErrors(schema)
        if user_input is not None:
            flat = cs.flatten(schema, user_input)
            found = validate_device(self.hass, device_type, schema, flat, reset=reset_time(self.hass))
            if not found.errors:
                if name_error(self.hass, self._name):  # another flow took the name meanwhile
                    return self.async_abort(reason=c.ABORT_ALREADY_CONFIGURED)
                uid = str(uuid.uuid4())
                await self.async_set_unique_id(uid)
                data = {
                    c.CONF_DEVICE_TYPE: device_type,
                    c.CONF_NAME: self._name,
                    c.CONF_UNIQUE_ID: uid,
                    c.CONF_SLUG: c.slugify_name(self._name),
                    c.CONF_DEVICE_IDENTIFIER: uid,
                    c.CONF_INITIAL_MANAGED: False,
                } | flat
                return self.async_create_entry(title=self._name, data=data)
        return self.async_show_form(
            step_id=device_type,
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=found.errors,
            description_placeholders={c.CONF_NAME: self._name}
            | await found.placeholders(self.hass, "config", device_type),
        )


# --- Options flow ----------------------------------------------------------------------------------------------------


class PVExcessManagerOptionsFlow(OptionsFlow):
    """The entry's form, prefilled; the kind cannot change, a rename keeps the slug and the entity ids."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002
        """Route to the form of the entry's kind."""
        device_type = self.config_entry.data.get(c.CONF_DEVICE_TYPE)
        if device_type == c.DEVICE_MAIN:
            return await self.async_step_user()
        if device_type in c.DEVICE_TYPES:
            return await self._async_kind_step(device_type, None)
        return self.async_abort(
            reason="unsupported_device_type", description_placeholders={c.CONF_DEVICE_TYPE: str(device_type)}
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the main entry form."""
        schema = cs.main_schema()
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = cs.flatten(schema, user_input)
            errors = validate_main(self.hass, flat)
            if not errors:
                return self._save(_keep_hidden(self.config_entry.data, schema) | flat, self.config_entry.title)
        suggested = user_input or cs.nest(schema, self.config_entry.data)
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, suggested), errors=errors
        )

    async def async_step_basic(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of an on/off device."""
        return await self._async_kind_step(c.DEVICE_BASIC, user_input)

    async def async_step_variable(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of a variable-power device."""
        return await self._async_kind_step(c.DEVICE_VARIABLE, user_input)

    async def async_step_self_regulating(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Form of a self-regulating device."""
        return await self._async_kind_step(c.DEVICE_SELF_REGULATING, user_input)

    async def _async_kind_step(self, device_type: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        entry = self.config_entry
        schema = cs.kind_schema(device_type, with_name=True)
        found = FormErrors(schema)
        if user_input is not None:
            flat = cs.flatten(schema, user_input)
            flat[c.CONF_NAME] = name = str(flat.get(c.CONF_NAME, "")).strip()
            found = validate_device(
                self.hass,
                device_type,
                schema,
                flat,
                reset=reset_time(self.hass),
                exclude_entry_id=self.config_entry.entry_id,
            )
            if error := name_error(self.hass, name, exclude_entry_id=entry.entry_id, new=False):
                found.errors[c.CONF_NAME] = error
            if not found.errors:
                return self._save(_keep_hidden(entry.data, schema) | flat, name)
        suggested = user_input or cs.nest(schema, entry.data)
        return self.async_show_form(
            step_id=device_type,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=found.errors,
            description_placeholders={c.CONF_NAME: entry.title}
            | await found.placeholders(self.hass, "options", device_type),
        )

    def _save(self, data: dict[str, Any], title: str) -> ConfigFlowResult:
        """Store the form flat in the entry data (options stay empty); the update listener reloads the entry."""
        self.hass.config_entries.async_update_entry(self.config_entry, data=data, title=title)
        return self.async_create_entry(data={})
