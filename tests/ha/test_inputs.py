"""Input parsing, on-change-only detection, policies and write values (3.2, 3.4, 4.7, 5.5, 6)."""

import asyncio
import math
from datetime import timedelta

from homeassistant.core import Context, HomeAssistant, ServiceCall, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.pv_excess_manager.actuator import build_actions, write_value
from custom_components.pv_excess_manager.const import DOMAIN
from custom_components.pv_excess_manager.core import Quality
from custom_components.pv_excess_manager.inputs import (
    ContextTracker,
    detect_on_change_only,
    on_state,
    parse_power,
    parse_soc,
)
from custom_components.pv_excess_manager.policy import PolicyRenderer

from .conftest import BATTERY, SOC, hub_of, main_data, register_inputs, set_meter, setup_entries

W = {"unit_of_measurement": "W"}


def test_parse_comma_none_kw_and_inverted() -> None:
    """Every state shape becomes a reading with a quality; nothing raises."""
    cases = [
        (State("sensor.p", "1,5", W), False, Quality.NOT_NUMERIC, None),
        (State("sensor.p", "None", W), False, Quality.NOT_NUMERIC, None),
        (State("sensor.p", "nan", W), False, Quality.NOT_NUMERIC, None),
        (State("sensor.p", "inf", W), False, Quality.NOT_NUMERIC, None),
        (State("sensor.p", "unavailable", W), False, Quality.UNAVAILABLE, None),
        (State("sensor.p", "unknown", W), False, Quality.UNAVAILABLE, None),
        (State("sensor.p", "1.5", {"unit_of_measurement": "kW"}), False, Quality.OK, 1500.0),
        (State("sensor.p", "1.5", {"unit_of_measurement": "kW"}), True, Quality.OK, -1500.0),
        (State("sensor.p", "250", {}), False, Quality.OK, 250.0),
        (State("sensor.p", "250", {"unit_of_measurement": "A"}), False, Quality.BAD_UNIT, None),
        (State("sensor.p", "-300", W), True, Quality.OK, 300.0),
    ]
    for state, invert, quality, value in cases:
        reading = parse_power(state, "sensor.p", invert=invert)
        assert reading.quality is quality, (state, invert)
        assert reading.value == value, (state, invert)
        assert reading.raw == state.state
        assert reading.reported == state.last_reported

    missing = parse_power(None, "sensor.p", invert=False)
    assert missing.quality is Quality.MISSING
    assert missing.reported is None

    zero = parse_power(State("sensor.p", "0", W), "sensor.p", invert=True)
    assert zero.value == 0.0
    assert math.copysign(1.0, zero.value) == 1.0  # -0.0 normalised

    assert parse_soc(State("sensor.soc", "55.5", {"unit_of_measurement": "%"}), "sensor.soc").value == 55.5
    assert parse_soc(State("sensor.soc", "55", {}), "sensor.soc").quality is Quality.OK
    assert (
        parse_soc(State("sensor.soc", "5", {"unit_of_measurement": "kWh"}), "sensor.soc").quality is Quality.BAD_UNIT
    )
    assert parse_soc(State("sensor.soc", "abc", {}), "sensor.soc").quality is Quality.NOT_NUMERIC
    assert parse_soc(None, "sensor.soc").quality is Quality.MISSING

    assert on_state(State("switch.a", "on")) is True
    assert on_state(State("switch.a", "off")) is False
    assert on_state(State("input_boolean.a", "on")) is True
    assert on_state(State("humidifier.a", "off")) is False
    assert on_state(State("climate.a", "heat")) is True
    assert on_state(State("climate.a", "off")) is False
    assert on_state(State("select.a", "on")) is True
    assert on_state(State("select.a", "eco")) is False
    assert on_state(State("switch.a", "unavailable")) is None
    assert on_state(State("switch.a", "unknown")) is None
    assert on_state(None) is None


def test_context_tracker_remembers_own_contexts() -> None:
    """Own contexts and their children count as ours for CONTEXT_MEMORY."""
    tracker = ContextTracker()
    now = dt_util.utcnow()
    ours = Context()
    tracker.add(ours, now)
    assert tracker.is_ours(ours, now)
    assert tracker.is_ours(Context(parent_id=ours.id), now)
    assert not tracker.is_ours(Context(), now)
    assert not tracker.is_ours(ours, now + timedelta(seconds=121))


def test_write_value_rounds_to_step_and_clamps() -> None:
    """Power entity writes follow the entity's step, min and max (4.7)."""
    attrs = {"min": 6, "max": 16, "step": 1}
    assert write_value(9.4, attrs) == 9
    assert write_value(9.6, attrs) == 10
    assert write_value(2, attrs) == 6
    assert write_value(40, attrs) == 16
    assert write_value(0.37, {"min": 0, "max": 1, "step": 0.1}) == 0.4
    assert write_value(1234.5, {}) == 1234.5


async def test_on_change_only_detection_via_entity_sources(hass: HomeAssistant) -> None:
    """A YAML template sensor without unique id is on-change-only; a repair issue names it (3.4)."""
    assert await async_setup_component(
        hass,
        "template",
        {"template": [{"sensor": [{"name": "grid_template", "state": "{{ -1500 }}", "unit_of_measurement": "W"}]}]},
    )
    await hass.async_block_till_done()
    grid = "sensor.grid_template"
    assert hass.states.get(grid) is not None
    register_inputs(hass, [BATTERY, SOC])
    set_meter(hass, -1500)

    on_change, unknown = detect_on_change_only(hass, [grid, BATTERY, SOC, "sensor.nowhere"])
    assert on_change == {grid, "sensor.nowhere"}
    assert unknown == {"sensor.nowhere"}

    entries = await setup_entries(hass, main_data(grid_consumption_entity_id=grid))
    hub = hub_of(hass)
    assert hub.on_change_only == {grid}
    assert hub.engine is not None
    assert hub.engine.main.on_change_only == {grid}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"template_sensor_inputs_{entries[0].entry_id}")
    assert issue is not None
    assert issue.translation_placeholders == {"entities": grid}
    assert issue.is_persistent is False


async def test_policy_renderer_overrides_and_falls_back(hass: HomeAssistant) -> None:
    """Templates override the number entities when valid, fall back or fail closed on errors (6)."""
    now = dt_util.utcnow()
    renderer = PolicyRenderer(
        hass,
        "Heater",
        {
            "priority_template": "{{ 10 if goal_phase == 'pending' else 'abc' }}",
            "battery_min_soc_template": "{{ soc + 10 }}",
            "check_usable_template": "{{ is_on or measured_w > 5 }}",
            "goal_enabled": True,
            "goal_needed_template": "{{ daily_runtime_min < 60 }}",
            "goal_done_template": "{{ states('sensor.missing') | float + 1 }}",
            "goal_force_template": "Yes",
        },
    )
    variables = {"goal_phase": "pending", "soc": 50.0, "is_on": False, "measured_w": 10.0, "daily_runtime_min": 20}
    values = renderer.render(variables, priority=70, min_soc=20.0, now=now)
    assert values.priority == 10
    assert values.priority_from_template
    assert values.min_soc == 60.0
    assert values.min_soc_from_template
    assert values.usable is True
    assert values.needed is True
    assert values.done is None  # float filter without default fails
    assert values.force_allowed is True
    assert values.errors == ("goal_done_template",)
    assert renderer.errors_since == now

    variables = {"goal_phase": "idle", "soc": 95.0, "is_on": False, "measured_w": 0.0, "daily_runtime_min": 90}
    values = renderer.render(variables, priority=70, min_soc=20.0, now=now + timedelta(seconds=5))
    assert values.priority == 70  # 'abc' falls back to the number
    assert not values.priority_from_template
    assert values.min_soc == 20.0  # 105 is out of range
    assert values.usable is False
    assert values.needed is False
    assert set(values.errors) == {"priority_template", "battery_min_soc_template", "goal_done_template"}
    assert renderer.errors_since == now  # the streak continues

    plain = PolicyRenderer(hass, "Dryer", {"goal_needed_template": "{{ true }}"})
    values = plain.render({}, priority=50, min_soc=0.0, now=now)
    assert values.usable is True
    assert values.needed is None  # goal not enabled
    assert values.force_allowed is True
    assert values.errors == ()
    assert plain.errors_since is None


async def test_energy_dashboard_sensors_are_on_change_only(hass: HomeAssistant) -> None:
    """The inverted power sensors created by the Energy dashboard write only on change (3.4)."""
    entry = er.async_get(hass).async_get_or_create("sensor", "energy", "battery_inverted")
    assert detect_on_change_only(hass, [entry.entity_id]) == ({entry.entity_id}, frozenset())


async def test_overlapping_feed_run_is_skipped_quietly(hass: HomeAssistant) -> None:
    """A feed that is due while the previous one still runs is skipped without an exception (4.8)."""
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[ServiceCall] = []

    async def slow_feed(call: ServiceCall) -> None:
        calls.append(call)
        started.set()
        await release.wait()

    hass.services.async_register("test", "feed", slow_feed)
    actions = build_actions(
        hass,
        name="Wallbox",
        entity_id=None,
        power_entity_id=None,
        divide=1.0,
        activate=[],
        deactivate=[],
        feed=[{"action": "test.feed"}],
    )
    assert actions.feed is not None
    first = hass.async_create_task(actions.feed.async_run({}, Context()))
    await started.wait()
    try:
        assert await actions.feed.async_run({}, Context()) is None
    finally:
        release.set()
        await first
    assert len(calls) == 1
