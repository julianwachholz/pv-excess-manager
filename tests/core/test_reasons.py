"""Reason codes as English sentences (7.1)."""

import math
from datetime import timedelta
from typing import Any

import pytest

from custom_components.pv_excess_manager.core.models import Reason
from custom_components.pv_excess_manager.core.reasons import (
    SENTENCES,
    format_claimed_by,
    format_duration,
    format_reason,
    format_time,
    format_watts,
)
from tests.conftest import ZURICH, at

NEXT_RESET = "2026-07-02T03:00:00+00:00"  # 05:00 local

GOLDEN: dict[Reason, tuple[dict[str, Any], str]] = {
    Reason.NOT_MANAGED: ({}, "Not managed; the integration leaves it alone."),
    Reason.NOT_CONFIGURED: ({}, "Waiting for the main configuration."),
    Reason.NEEDS_CONFIGURATION: ({}, "No feed actions configured."),
    Reason.ENTITY_UNAVAILABLE: ({"entity": "switch.heater"}, "switch.heater is unavailable."),
    Reason.DATA_STARTING: ({}, "Starting up; waiting for fresh input data."),
    Reason.DATA_HOLD: (
        {"problems": ("grid:unavailable", "balance")},
        "Holding: input data is unreliable (grid:unavailable, balance); no surplus decisions.",
    ),
    Reason.DATA_STOPPED: (
        {"since": at(0).isoformat()},
        "Input data missing since 12:00; treating surplus as 0 W.",
    ),
    Reason.INTERNAL_ERROR: ({}, "Internal error in the last cycle; see the log."),
    Reason.NOT_USABLE: ({}, "Not usable (usable condition is false)."),
    Reason.TEMPLATE_ERROR: (
        {"key": "priority_template", "fallback": "50"},
        "Template error in priority_template; treated as 50.",
    ),
    Reason.BATTERY_BELOW_MIN: (
        {"soc": 18.0, "min_soc": 20, "source": "template"},
        "Battery 18 % is below the minimum 20 % (set by template).",
    ),
    Reason.BATTERY_SOC_UNKNOWN: (
        {"min_soc": 20.5},
        "Battery state of charge is unknown; minimum 20.5 % cannot be checked.",
    ),
    Reason.MAX_RUNTIME_REACHED: ({"max": 7200}, "Daily maximum runtime of 2 h reached."),
    Reason.STANDBY_LATCHED: (
        {"power": 4.2, "standby": 30, "reset": NEXT_RESET},
        "Switched off after standby (0 W < 30 W); stays off until 05:00.",
    ),
    Reason.START_BLOCKED: (
        {"count": 3, "reset": NEXT_RESET},
        "Switched itself off after 3 starts; surplus starts blocked until 05:00 or Managed is toggled.",
    ),
    Reason.MIN_ON_TIME: (
        {"until": at(1800).isoformat(), "short": 1},
        "Kept on until 12:30 (minimum on time); not enough surplus, it stops then.",
    ),
    Reason.MIN_OFF_TIME: ({"until": at(300).isoformat()}, "Kept off until 12:05 (minimum off time)."),
    Reason.POWER_HOLD: (
        {"setpoint": 1150, "until": at(120).isoformat()},
        "Holding 1,150 W until 12:02 before increasing.",
    ),
    Reason.WAITING_ACTIVATION_DELAY: (
        {"remaining": 80, "pool": 2604, "need": 2000},
        "Starting in 1 min 20 s: 2,600 W available, needs 2,000 W.",
    ),
    Reason.WAITING_DEACTIVATION_DELAY: (
        {"remaining": 600, "pool": 1234.5, "claim": 2000},
        "Stopping in 10 min unless surplus returns (1,230 W < 2,000 W drawn).",
    ),
    Reason.WAITING_FOR_METER: (
        {"device": "Heater", "at": at(5).isoformat()},
        "Waiting for a new meter reading after switching Heater at 12:00.",
    ),
    Reason.SURPLUS_NOT_CONFIRMED: (
        {"pool": 2500, "pool_fast": 900},
        "Average surplus 2,500 W is enough, but the latest meter reading leaves only 900 W.",
    ),
    Reason.WAITING_FOR_DISPLACED: (
        {"names": ("Dryer", "Plug"), "need": 600},
        "Waiting for Dryer, Plug to stop (600 W) before starting.",
    ),
    Reason.DISPLACED: (
        {"name": "Heat Pump", "need": 2000},
        "Stopping for higher-priority Heat Pump, which needs 2,000 W.",
    ),
    Reason.NOT_DISPLACING: (
        {"need": 2000, "names": "Heat Pump", "claim": 2000, "growth": 300},
        "Needs 2,000 W that Heat Pump use (2,000 W); not stopping them for 300 W.",
    ),
    Reason.SURPLUS_SUFFICIENT: (
        {"pool": 3000, "claim": 2000},
        "Running on surplus (3,000 W available, 2,000 W drawn).",
    ),
    Reason.SURPLUS_INSUFFICIENT: (
        {"pool": 1500, "need": 2000, "claimed_by": (("Wallbox", 4140.0),)},
        "Not enough surplus: 1,500 W available, needs 2,000 W (Wallbox took 4,140 W).",
    ),
    Reason.POWER_CHANGED: ({"setpoint": 1380, "pool": 1500}, "Power set to 1,380 W (1,500 W available)."),
    Reason.GOAL_IDLE: ({}, "Goal not needed."),
    Reason.GOAL_PENDING: (
        {"since": at(0).isoformat(), "forced_from": "2026-07-01T18:00:00+00:00"},
        "Goal needed since 12:00; waiting for surplus, forced from 20:00.",
    ),
    Reason.GOAL_FORCED: (
        {"since": at(0).isoformat(), "forced": 1800, "max_forced": 7200, "carried": True},
        "Forced run for the goal since 12:00 (30 min of max 2 h), carried over from the previous goal day.",
    ),
    Reason.GOAL_FORCE_NOT_ALLOWED: ({}, "Goal forcing not allowed right now (force condition is false)."),
    Reason.GOAL_DONE: ({"at": at(0).isoformat(), "stopped": 1}, "Goal done at 12:00; switched off."),
    Reason.GOAL_FAILED: (
        {"detail": "maximum forced runtime reached"},
        "Goal not met: maximum forced runtime reached.",
    ),
    Reason.GOAL_TEMPLATE_ERROR: (
        {"key": "goal_done_template"},
        "Goal template error in goal_done_template; goal frozen.",
    ),
    Reason.MANUAL: (
        {"state": "on", "until": at(3600).isoformat()},
        "Switched on manually; normal control from 13:00.",
    ),
    Reason.SWITCHED_EXTERNALLY: (
        {"state": "off", "at": at(0).isoformat(), "until": at(3600).isoformat()},
        "Switched off outside the integration at 12:00; left alone until 13:00.",
    ),
    Reason.COMMAND_IN_FLIGHT: (
        {"kind": "turn_on", "at": at(0).isoformat()},
        "Command turn_on sent at 12:00, waiting for the device.",
    ),
    Reason.COMMAND_FAILED: (
        {"kind": "turn_on", "at": at(0).isoformat(), "error": "timeout"},
        "Command turn_on at 12:00 had no effect: timeout.",
    ),
    Reason.POWER_UNKNOWN: ({}, "Power sensor unavailable; its draw is treated as house load."),
    Reason.FEEDING_BUDGET: ({"budget": 4140, "claimed_by": ()}, "Budget 4,140 W = free power."),
    Reason.SATURATED: (
        {"draw": 2300, "budget": 4100, "duration": 600},
        "Drawing 2,300 W, below its budget 4,100 W for 10 min; the rest goes to lower-priority devices.",
    ),
    Reason.NO_BUDGET: ({"budget": 900, "nominal": 1380}, "Budget 900 W is below the start power 1,380 W."),
    Reason.NOT_ACCEPTING: (
        {"idle": 615},
        "Not drawing for 10 min 20 s despite a budget; surplus released to other devices.",
    ),
    Reason.DEVICE_OFFLINE: ({}, "Power reading unavailable; not feeding."),
    Reason.DEVICE_RETURNED: (
        {"state": "off", "at": at(0).isoformat()},
        "Came back from unavailable switched off at 12:00.",
    ),
}


def test_every_reason_has_a_sentence() -> None:
    assert set(SENTENCES) == set(Reason)
    assert set(GOLDEN) == set(Reason)


@pytest.mark.parametrize("reason", list(Reason))
def test_reason_sentences_golden(reason: Reason) -> None:
    params, expected = GOLDEN[reason]
    assert format_reason(reason, params, ZURICH) == expected


def test_optional_suffixes_empty_when_absent() -> None:
    assert format_reason(Reason.MIN_ON_TIME, {"until": at(0)}, ZURICH) == "Kept on until 12:00 (minimum on time)."
    assert format_reason(Reason.SURPLUS_INSUFFICIENT, {"pool": 100, "need": 300}, ZURICH) == (
        "Not enough surplus: 100 W available, needs 300 W."
    )
    assert format_reason(Reason.GOAL_FAILED, {}, ZURICH) == "Goal not met."
    assert format_reason(Reason.BATTERY_BELOW_MIN, {"soc": 10, "min_soc": 20, "source": "number"}, ZURICH) == (
        "Battery 10 % is below the minimum 20 %."
    )


def test_missing_or_odd_params_never_raise() -> None:
    assert format_reason(Reason.WAITING_ACTIVATION_DELAY, {}, ZURICH) == "Starting in ?: ? W available, needs ? W."
    assert format_reason(Reason.POWER_CHANGED, {"setpoint": "lots", "pool": None}, ZURICH) == (
        "Power set to lots W (? W available)."
    )
    assert format_reason("goal_idle", {}, ZURICH) == "Goal not needed."  # plain strings work too
    assert format_reason(Reason.SURPLUS_SUFFICIENT, {"pool": math.inf, "claim": math.nan}, ZURICH) == (
        "Running on surplus (inf W available, nan W drawn)."
    )
    assert format_reason(Reason.MIN_ON_TIME, {"until": 5}, ZURICH) == "Kept on until 5 (minimum on time)."
    assert format_reason(Reason.GOAL_PENDING, {"since": None, "forced_from": 5}, ZURICH) == (
        "Goal needed since ?; waiting for surplus."
    )
    assert format_reason("no_such_reason", {}, ZURICH) == "no_such_reason"  # type: ignore[arg-type]


def test_formatters() -> None:
    assert format_watts(1234.5) == "1,230"
    assert format_watts(-3) == "0"
    assert format_watts(-1500) == "-1,500"
    assert format_duration(0) == "0 s"
    assert format_duration(4) == "0 s"
    assert format_duration(80) == "1 min 20 s"
    assert format_duration(timedelta(hours=1, minutes=30)) == "1 h 30 min"
    assert format_duration(3605) == "1 h"
    assert format_time(at(0), ZURICH) == "12:00"
    assert format_time("2026-01-15T07:45:00", ZURICH) == "08:45"  # naive = UTC; winter time
    assert format_claimed_by([]) == ""
    assert format_claimed_by([("Heater", 2000), ("Dryer", 300)]) == " (Heater took 2,000 W, Dryer took 300 W)"
