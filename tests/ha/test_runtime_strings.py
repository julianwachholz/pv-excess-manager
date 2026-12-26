"""Translations owned by the runtime: entities, exceptions, services and hub-owned repair issues (7.6)."""

import json
import re
from pathlib import Path

import yaml

from custom_components.pv_excess_manager.core import DataStatus, GoalPhase, Phase

PACKAGE = Path(__file__).parents[2] / "custom_components" / "pv_excess_manager"
HUB_ISSUES = {
    "template_sensor_inputs": {"entities"},
    "inputs_unavailable": {"since"},
    "production_untrusted": {"entities"},
    "template_error": {"name", "key"},
    "needs_configuration": {"name"},
}
ENTITY_KEYS = {
    "sensor": {
        "managed_power",
        "virtual_excess_power",
        "house_consumption",
        "grid_import",
        "grid_export",
        "surplus",
        "data_status",
        "status",
        "goal",
        "budget",
        "daily_runtime",
    },
    "switch": {"active", "managed"},
    "number": {"priority", "battery_min_soc"},
}


def _load(name: str) -> dict:
    return json.loads((PACKAGE / name).read_text(encoding="utf-8"))


def test_runtime_translation_keys() -> None:
    """Every entity, state, exception, service and hub issue the runtime uses is translated."""
    en = _load("translations/en.json")
    strings = _load("strings.json")
    for section in ("entity", "exceptions", "services"):
        assert strings[section] == en[section], section
    for key in HUB_ISSUES:
        assert strings["issues"][key] == en["issues"][key], key

    for platform, keys in ENTITY_KEYS.items():
        for key in keys:
            assert en["entity"][platform][key]["name"], (platform, key)
    states = en["entity"]["sensor"]
    assert set(states["status"]["state"]) == {p.value for p in Phase}
    assert set(states["goal"]["state"]) == {p.value for p in GoalPhase}
    assert set(states["data_status"]["state"]) == {s.value for s in DataStatus}

    assert set(en["exceptions"]) >= {"self_regulating_active", "wrong_service_target", "unknown_entity"}
    assert re.findall(r"\{(\w+)\}", en["exceptions"]["unknown_entity"]["message"]) == ["entity_id"]

    for key, placeholders in HUB_ISSUES.items():
        issue = en["issues"][key]
        found = set(re.findall(r"\{(\w+)\}", issue["title"] + issue["description"]))
        assert found == placeholders, key

    services = yaml.safe_load((PACKAGE / "services.yaml").read_text(encoding="utf-8"))
    assert set(services) == {"reload", "reset_device_runtime", "reset_goal", "get_decision_log"}
    for name, service in services.items():
        assert en["services"][name]["name"]
        assert en["services"][name]["description"]
        for field in (service or {}).get("fields", {}):
            assert en["services"][name]["fields"][field]["name"], (name, field)
            assert en["services"][name]["fields"][field]["description"], (name, field)
