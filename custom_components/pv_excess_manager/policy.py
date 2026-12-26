"""Device templates, compiled once and rendered every cycle into `core.PolicyValues` (sections 5.5 and 6)."""

import logging
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.template import Template

from . import const as c
from .core import PolicyValues

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

logger = logging.getLogger(__name__)

TRUE_STRINGS = frozenset({"true", "on", "1", "yes"})
PRIORITY_RANGE = (1, 100)
SOC_RANGE = (0.0, 100.0)


class TemplateValueError(ValueError):
    """A template rendered a value outside its allowed range."""


def parse_bool(value: str) -> bool:
    """Strict boolean: `true/on/1/yes` (case-insensitive) is True, everything else False."""
    return value.strip().lower() in TRUE_STRINGS


def parse_priority(value: str) -> int:
    """Priority 1..100, rounded to an integer."""
    number = float(value)
    if not math.isfinite(number):
        raise TemplateValueError(value)
    priority = round(number)
    if not PRIORITY_RANGE[0] <= priority <= PRIORITY_RANGE[1]:
        raise TemplateValueError(value)
    return priority


def parse_min_soc(value: str) -> float:
    """Minimum SOC 0..100 %."""
    number = float(value)
    if not math.isfinite(number) or not SOC_RANGE[0] <= number <= SOC_RANGE[1]:
        raise TemplateValueError(value)
    return number


class PolicyRenderer:
    """Compiles a device's templates once and renders them each cycle with the previous cycle's variables."""

    def __init__(self, hass: HomeAssistant, name: str, data: Mapping[str, Any]) -> None:
        self._hass = hass
        self._name = name
        self._templates: dict[str, Template] = {}
        keys = list(c.TEMPLATE_KEYS)
        if not data.get(c.CONF_GOAL_ENABLED):
            keys = [k for k in keys if not k.startswith("goal_")]
        for key in keys:
            text = data.get(key)
            if isinstance(text, str) and text.strip():
                self._templates[key] = Template(text, hass)
        self._goal = bool(data.get(c.CONF_GOAL_ENABLED))
        self._failing: dict[str, str] = {}  # key -> error text of the current error streak
        self.errors_since: datetime | None = None  # start of the current error streak (any key)
        self.last: PolicyValues | None = None

    @property
    def failing_keys(self) -> tuple[str, ...]:
        """Template keys failing in the latest render."""
        return tuple(self._failing)

    def _render(self, key: str, variables: Mapping[str, Any], errors: list[str]) -> str | None:
        template = self._templates.get(key)
        if template is None:
            return None
        try:
            result = template.async_render(dict(variables), parse_result=False)
        except Exception as err:  # noqa: BLE001 - any template failure falls back
            self._error(key, str(err), errors)
            return None
        return str(result)

    def _error(self, key: str, message: str, errors: list[str]) -> None:
        errors.append(key)
        if key not in self._failing:
            logger.warning("%s: template %s failed: %s", self._name, key, message)
        self._failing[key] = message

    def _parsed[T](self, key: str, raw: str | None, parse: Any, errors: list[str]) -> T | None:
        if raw is None:
            return None
        try:
            return parse(raw)
        except (TypeError, ValueError) as err:
            self._error(key, f"invalid value {raw!r} ({err})", errors)
            return None

    def render(self, variables: Mapping[str, Any], *, priority: int, min_soc: float, now: datetime) -> PolicyValues:
        """Render every template; errors fall back (priority, SOC) or fail closed (usable, goal)."""
        errors: list[str] = []
        priority_raw = self._render(c.CONF_PRIORITY_TEMPLATE, variables, errors)
        priority_t: int | None = self._parsed(c.CONF_PRIORITY_TEMPLATE, priority_raw, parse_priority, errors)
        soc_raw = self._render(c.CONF_BATTERY_MIN_SOC_TEMPLATE, variables, errors)
        soc_t: float | None = self._parsed(c.CONF_BATTERY_MIN_SOC_TEMPLATE, soc_raw, parse_min_soc, errors)

        usable = True
        if c.CONF_CHECK_USABLE_TEMPLATE in self._templates:
            raw = self._render(c.CONF_CHECK_USABLE_TEMPLATE, variables, errors)
            usable = raw is not None and parse_bool(raw)

        needed = done = None
        force_allowed = True
        if self._goal:
            raw = self._render(c.CONF_GOAL_NEEDED_TEMPLATE, variables, errors)
            needed = parse_bool(raw) if raw is not None else None
            raw = self._render(c.CONF_GOAL_DONE_TEMPLATE, variables, errors)
            done = parse_bool(raw) if raw is not None else None
            if c.CONF_GOAL_FORCE_TEMPLATE in self._templates:
                raw = self._render(c.CONF_GOAL_FORCE_TEMPLATE, variables, errors)
                force_allowed = raw is not None and parse_bool(raw)

        for key in list(self._failing):
            if key not in errors:
                logger.info("%s: template %s renders again", self._name, key)
                del self._failing[key]
        if errors:
            if self.errors_since is None:
                self.errors_since = now
        else:
            self.errors_since = None

        values = PolicyValues(
            priority=priority_t if priority_t is not None else int(priority),
            priority_from_template=priority_t is not None,
            min_soc=soc_t if soc_t is not None else float(min_soc),
            min_soc_from_template=soc_t is not None,
            usable=usable,
            needed=needed,
            done=done,
            force_allowed=force_allowed,
            errors=tuple(dict.fromkeys(errors)),
        )
        self.last = values
        return values
