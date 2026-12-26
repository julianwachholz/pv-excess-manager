"""Translations are complete and `strings.json` equals `translations/en.json` (7.6)."""

import json
import re
from pathlib import Path

import voluptuous as vol
import yaml
from homeassistant.data_entry_flow import section

from custom_components.pv_excess_manager import config_schema as cs
from custom_components.pv_excess_manager import const as c
from custom_components.pv_excess_manager.core import DataStatus, GoalPhase, Phase

PACKAGE = Path(__file__).parents[2] / "custom_components" / "pv_excess_manager"
ISSUES = {  # 7.5: every key with exactly its placeholders
    "template_sensor_inputs": {"entities"},
    "inputs_unavailable": {"since"},
    "production_untrusted": {"entities"},
    "template_error": {"name", "key"},
    "needs_configuration": {"name"},
    "command_failed": {"name"},  # hub-owned, beyond 7.5: commands that keep failing
    "entity_unavailable": {"name", "entity"},  # hub-owned, beyond 7.5: a controlled entity that stays unavailable
    "internal_error": {"error"},  # hub-owned, beyond 7.5: every cycle fails
    "wallbox_migrated": {"name"},
    "runtime_goal_migrated": {"name"},
    "migration_incomplete": {"name", "fields"},
}
ERRORS = {
    "name_exists",
    "name_reserved",
    "invalid_template",
    "nominal_power_required",
    "power_max_le_nominal",
    "step_invalid",
    "needs_actions",
    "feed_actions_required",
    "goal_conditions_required",
    "force_until_invalid",
    "entity_not_found",
    "entity_in_use",  # beyond 9.6: two devices on one controlled entity
}
CONFIG_STEPS = {
    "user": cs.main_schema(),
    "device": cs.device_schema(),
    "basic": cs.basic_schema(with_name=False),
    "variable": cs.variable_schema(with_name=False),
    "self_regulating": cs.self_regulating_schema(with_name=False),
}
OPTIONS_STEPS = {
    "user": cs.main_schema(),
    "basic": cs.basic_schema(with_name=True),
    "variable": cs.variable_schema(with_name=True),
    "self_regulating": cs.self_regulating_schema(with_name=True),
}
KIND_STEPS = {"basic", "variable", "self_regulating"}


def _load(name: str) -> dict:
    return json.loads((PACKAGE / name).read_text(encoding="utf-8"))


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def _top_fields(schema: vol.Schema) -> set[str]:
    return {str(marker) for marker, value in schema.schema.items() if not isinstance(value, section)}


def _check_fields(where: str, block: dict, keys: set[str]) -> None:
    assert set(block["data"]) == keys, where
    assert set(block["data_description"]) == keys, where
    for key in keys:
        assert block["data"][key].strip(), (where, key)
        assert block["data_description"][key].strip(), (where, key)


def _check_steps(flow: str, steps: dict, schemas: dict[str, vol.Schema]) -> None:
    assert set(steps) == set(schemas), flow
    for step_id, schema in schemas.items():
        step = steps[step_id]
        where = f"{flow}.step.{step_id}"
        assert step["title"].strip(), where
        assert step["description"].strip(), where
        allowed = {"name"} if step_id in KIND_STEPS else set()
        assert _placeholders(step["description"]) <= allowed, where
        _check_fields(where, step, _top_fields(schema))
        expected_sections = cs.sections(schema)
        assert set(step.get("sections", {})) == set(expected_sections), where
        for name, keys in expected_sections.items():
            block = step["sections"][name]
            assert block["name"].strip(), (where, name)
            assert block["description"].strip(), (where, name)
            _check_fields(f"{where}.sections.{name}", block, set(keys))


def test_translations_complete() -> None:
    """Every step, section, field, error, abort, selector, ENUM state, issue, exception and service is translated."""
    en = _load("translations/en.json")
    assert _load("strings.json") == en

    _check_steps("config", en["config"]["step"], CONFIG_STEPS)
    _check_steps("options", en["options"]["step"], OPTIONS_STEPS)
    for flow in ("config", "options"):
        assert set(en[flow]["error"]) == ERRORS, flow
        assert all(text.strip() for text in en[flow]["error"].values()), flow
        for key, text in en[flow]["error"].items():  # only `invalid_template` names its fields
            assert _placeholders(text) == ({"templates"} if key == "invalid_template" else set()), (flow, key)
    assert {"already_configured", "not_configured"} <= set(en["config"]["abort"])
    assert "unsupported_device_type" in en["options"]["abort"]
    assert _placeholders(en["options"]["abort"]["unsupported_device_type"]) == {"device_type"}
    # every error the flow can produce is one of them
    assert {value for name, value in vars(c).items() if name.startswith("ERROR_")} == ERRORS

    assert set(en["selector"]["device_type"]["options"]) == set(c.DEVICE_TYPES)
    assert set(en["selector"]["goal_surplus_use"]["options"]) == set(c.GOAL_SURPLUS_USES)

    sensor = en["entity"]["sensor"]
    assert set(sensor["status"]["state"]) == {p.value for p in Phase}
    assert set(sensor["goal"]["state"]) == {p.value for p in GoalPhase}
    assert set(sensor["data_status"]["state"]) == {s.value for s in DataStatus}

    assert set(en["issues"]) == set(ISSUES)
    for key, placeholders in ISSUES.items():
        issue = en["issues"][key]
        assert issue["title"].strip(), key
        assert issue["description"].strip(), key
        assert _placeholders(issue["title"] + issue["description"]) == placeholders, key

    for key in ("self_regulating_active", "wrong_service_target", "unknown_entity", "invalid_number"):
        assert en["exceptions"][key]["message"].strip(), key

    services = yaml.safe_load((PACKAGE / "services.yaml").read_text(encoding="utf-8"))
    assert set(services) == {"reload", "reset_device_runtime", "reset_goal", "get_decision_log"}
    for name, service in services.items():
        assert en["services"][name]["name"].strip(), name
        assert en["services"][name]["description"].strip(), name
        for field in (service or {}).get("fields", {}):
            assert en["services"][name]["fields"][field]["name"].strip(), (name, field)
            assert en["services"][name]["fields"][field]["description"].strip(), (name, field)


def test_migration_issue_texts() -> None:
    """The migration issues say what the owner has to do (9.7)."""
    issues = _load("translations/en.json")["issues"]
    wallbox = issues["wallbox_migrated"]["description"]
    # the confirmed charger settings (addendum): a negative grid target, and the old charging switch is not switched
    assert "a negative grid target such as -500 W" in wallbox
    assert "grid target 0" not in wallbox
    assert "no longer switches the charger" in wallbox
    assert "turn it off yourself" in wallbox
    assert "goal with the same effect" in issues["runtime_goal_migrated"]["description"]
    incomplete = issues["migration_incomplete"]["description"]
    assert incomplete.startswith("{name}: {fields} could not be migrated")
    assert "Goal section" in incomplete


def test_option_descriptions_match_the_engine() -> None:
    """No promise the code does not keep: settling uses a fixed delay; a done forced run may go on on surplus only."""
    en = _load("translations/en.json")
    for flow in ("config", "options"):
        assert "settle" not in en[flow]["step"]["user"]["data_description"]["min_interval_sec"]
        for step_id in ("basic", "variable"):
            text = en[flow]["step"][step_id]["sections"]["goal"]["data_description"]["goal_done_template"]
            assert "The device then stops" not in text
            assert "only while surplus covers it" in text
            assert "Runs started on surplus or by hand keep their minimum on time" in text


def test_new_device_step_says_it_starts_unmanaged() -> None:
    """The final step of a new device tells that it starts unmanaged (9.1)."""
    steps = _load("translations/en.json")["config"]["step"]
    for step_id in KIND_STEPS:
        assert "unmanaged" in steps[step_id]["description"], step_id
