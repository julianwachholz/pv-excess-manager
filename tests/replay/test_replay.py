"""Replay tool (10.4) on generated synthetic days: CLI, path guard, input formats, modes, templates, report."""

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tools.replay import report
from tools.replay.__main__ import OutsideRepoError, check_out_dir, main, work_tree
from tools.replay.history import load, parse_history
from tools.replay.sim import Options, Replay, ReplayResult, load_setup

from .synthetic import (
    BATTERY,
    DAY,
    DRYER,
    GRID,
    HEATER,
    HEATER_POWER,
    PV,
    SOC,
    History,
    local,
    setup_data,
    synthetic_day,
    write_inputs,
)

REPO = Path(__file__).resolve().parents[2]


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _table(summary: str, day: str = "2026-06-15") -> dict[str, dict[str, str]]:
    """Return the device table of a goal day in `summary.md`: device name -> column -> cell."""
    section = summary.split(f"## Goal day {day}\n", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in section.splitlines() if line[:1] == "|"]
    header = rows[0]
    return {cells[0]: dict(zip(header, cells, strict=True)) for cells in rows[2:]}


def _run(tmp_path: Path, history: History, setup: dict[str, Any], *args: str) -> Path:
    history_path, setup_path = write_inputs(tmp_path / "in", history, setup)
    out = tmp_path / "out"
    code = main(["--history", str(history_path), "--setup", str(setup_path), "--out", str(out), *args])
    assert code == 0
    return out


def test_help_lists_every_option(capsys: pytest.CaptureFixture[str]) -> None:
    """`python -m tools.replay --help` documents the options of 10.4."""
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    for option in ("--history", "--setup", "--out", "--from", "--to", "--step-s", "--report-interval-s", "--mode"):
        assert option in text
    assert "--no-templates" in text


@pytest.mark.parametrize("inside", ["replay-out", "tools/replay/out", "."])
def test_out_inside_work_tree_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str], inside: str) -> None:
    """An `--out` inside the git work tree is refused before anything runs or is written."""
    history_path, setup_path = write_inputs(tmp_path / "in", synthetic_day(), setup_data())
    out = REPO / inside
    existed = out.exists()
    code = main(["--history", str(history_path), "--setup", str(setup_path), "--out", str(out), "--no-templates"])
    assert code == 2
    assert "inside the repository work tree" in capsys.readouterr().err
    assert out.exists() == existed
    assert work_tree() == REPO
    with pytest.raises(OutsideRepoError):
        check_out_dir(out)
    assert check_out_dir(tmp_path / "elsewhere") == (tmp_path / "elsewhere").resolve()


def test_observe_synthetic_day(tmp_path: Path) -> None:
    """Observe mode: statuses with the injected dropout, rejected frames, commands compared with the Active switch."""
    out = _run(tmp_path, synthetic_day(), setup_data(policies={"Wallbox": {"usable": False}}), "--no-templates")
    timeline = _rows(out / "timeline.csv")
    decisions = _rows(out / "decisions.csv")
    summary = (out / "summary.md").read_text(encoding="utf-8")

    statuses = {row["status"] for row in timeline}
    assert {"starting", "ok", "hold", "stopped"} <= statuses  # the 4 min grid dropout outlasts hold (120 s)
    dropout = [r for r in timeline if "10:01:00" <= r["time"][11:19] < "10:03:30"]
    assert {r["status"] for r in dropout} >= {"hold", "stopped"}
    assert all(r["status"] == "ok" for r in timeline if "10:06" <= r["time"][11:16] < "10:30")  # recovery
    # the heater is observed as recorded (11:30-13:30) and was never switched by the replay
    on_minutes = [r for r in timeline if r["heater.on"] == "1"]
    assert on_minutes[0]["time"][11:16] == "11:30"
    # `error`: a command the recording did not follow failed, and the engine waits before it tries again
    assert all(r["heater.phase"] in {"on", "locked_on", "stopping", "starting", "off", "error"} for r in timeline[1:])
    # commands are recorded, compared with the recorded Active switch
    commands = [d for d in decisions if d["kind"] == "command"]
    assert commands
    assert all(d["command"] in {"turn_on", "turn_off"} for d in commands)
    heater_commands = [d for d in commands if d["device"] == "Heater"]
    assert heater_commands
    assert {d["recorded_active"] for d in heater_commands if d["repeat"] == "0"} <= {"matches", "differs"}
    assert all(d["recorded_active"] == "" for d in commands if d["device"] == "Dryer" or d["repeat"] == "1")

    assert "## Goal day 2026-06-15" in summary
    assert "Mode: observe" in summary
    assert "rejected frames by problem:" in summary
    assert "balance 1" in summary  # the 50 W PV glitch at 11:00 with export breaks the energy balance
    assert "grid:unavailable" in summary
    assert "Commands matching recorded Active" in summary
    line = next(line for line in summary.splitlines() if line.startswith("- Data status:"))
    minutes = [float(part.split()[1]) for part in line.removeprefix("- Data status: ").split(", ")]
    assert sum(minutes) == pytest.approx(14 * 60, abs=2)  # the whole 05:00-19:00 window is accounted
    # hold episodes: the grid dropout, the battery's exact 0 W when it stops charging when full and the PV glitch
    entered_hold = [b for a, b in zip(timeline, timeline[1:], strict=False) if b["status"] == "hold" != a["status"]]
    assert [r["problems"] for r in entered_hold] == ["grid:unavailable", "battery:suspect_zero", "balance"]
    assert "- Hold episodes: 3" in summary
    table = _table(summary)
    assert table["Heater"]["On min"] == "120"  # recorded 11:30-13:30
    assert (table["Heater"]["Forced min"], table["Heater"]["Forced grid kWh"]) == ("0", "0.00")
    assert table["Dryer"]["On min"] == "0"
    # the recording never switched the dryer on: one switch the engine wanted, then open-loop repeats
    dryer = [d for d in commands if d["device"] == "Dryer"]
    assert [d["repeat"] for d in dryer] == ["0"] + ["1"] * (len(dryer) - 1)
    assert table["Dryer"]["Switches"] == "1"
    # repeats wait 1, 2, 4 ... up to 30 min after each failed command: a few dozen over the day, not one a minute
    assert 20 < int(table["Dryer"]["Repeated commands"]) == len(dryer) - 1 < 40
    assert len([d for d in decisions if d["device"] == "Dryer" and d["kind"] == "command_failed"]) >= len(dryer) - 1
    heater_switches = [d for d in heater_commands if d["repeat"] == "0"]
    matching = sum(d["recorded_active"] == "matches" for d in heater_switches)
    assert table["Heater"]["Switches"] == str(len(heater_switches))
    assert table["Heater"]["Commands matching recorded Active"] == f"{matching} of {len(heater_switches)}"


@pytest.mark.parametrize("recorded_off", [None, "12:02"])
def test_observe_repeats_apart_from_switches_and_active_comparison(tmp_path: Path, recorded_off: str | None) -> None:
    """
    A command the recording does not follow is one switch: its open-loop repeats count apart and are not compared.

    The heater runs in the recording while its usable condition is false, so the engine stops it at once. Either the
    recording never stops it (the Active switch stays on: "differs", then a repeat after every command timeout and a
    growing wait) or it stops two minutes later, inside the match window ("matches", before any repeat).
    """
    history = synthetic_day(
        start="12:00", end="12:30", grid_dropout=None, pv_glitch=None, heater=("11:30", recorded_off or "13:30")
    )
    setup = setup_data(policies={"Heater": {"usable": False}, "Wallbox": {"usable": False}})
    out = _run(tmp_path, history, setup, "--no-templates")
    decisions = _rows(out / "decisions.csv")
    row = _table((out / "summary.md").read_text(encoding="utf-8"))["Heater"]
    commands = [d for d in decisions if d["device"] == "Heater" and d["kind"] == "command"]
    first, repeats = commands[0], commands[1:]
    assert (first["time"][11:16], first["command"], first["reason"], first["repeat"]) == (
        "12:00",
        "turn_off",
        "not_usable",
        "0",
    )
    assert row["Switches"] == "1"
    if recorded_off is None:
        assert first["recorded_active"] == "differs"
        assert row["Commands matching recorded Active"] == "0 of 1"
        # the command times out after 1 min and is issued again after waits of 1, 2, 4 and 8 min
        assert [d["time"][11:16] for d in repeats] == ["12:02", "12:05", "12:10", "12:19"]
        assert {(d["command"], d["repeat"], d["recorded_active"]) for d in repeats} == {("turn_off", "1", "")}
        assert row["Repeated commands"] == str(len(repeats))
        failed = [d for d in decisions if d["device"] == "Heater" and d["kind"] == "command_failed"]
        assert len(failed) >= len(repeats)
        assert row["On min"] == "30"
    else:
        assert first["recorded_active"] == "matches"
        assert row["Commands matching recorded Active"] == "1 of 1"
        # the timeout at 12:01 is followed by a 1-minute wait; the recording reached the state before it ended
        assert repeats == []
        assert row["Repeated commands"] == "0"
        assert row["On min"] == "2"


def _replay(tmp_path: Path, history: History, setup: dict[str, Any], **options: Any) -> ReplayResult:
    history_path, setup_path = write_inputs(tmp_path / "in", history, setup)
    return Replay(load_setup(setup_path), load([history_path]), Options(**options)).run()


def _goal_heater(setup: dict[str, Any], **goal: Any) -> dict[str, Any]:
    heater = setup["devices"][0]
    heater.update(goal_enabled=True, goal_needed_template="{{ true }}", goal_done_template="{{ false }}")
    heater.update(goal_latest_start="20:00:00", **goal)
    return setup


def test_counterfactual_forced_goal_run_grid_energy_and_cost(tmp_path: Path) -> None:
    """A goal still needed at its latest start is forced: forced minutes, grid kWh and cost, then it fails."""
    history = synthetic_day(start="19:30", end="21:00", grid_dropout=None, pv_glitch=None)  # no PV after 20:00
    policies = {"Heater": {"needed": True, "done": False}, "Dryer": {"usable": False}, "Wallbox": {"usable": False}}
    setup = _goal_heater(setup_data(policies=policies), goal_max_forced_min=30)
    result = _replay(tmp_path, history, setup, mode="counterfactual", templates=False)
    commands = [(d["time"][11:16], d["command"], d["reason"]) for d in result.decisions if d["kind"] == "command"]
    assert commands[0] == ("20:00", "turn_on", "goal_forced")
    assert commands[1][:2] == ("20:30", "turn_off")
    assert len(commands) == 2

    (day,) = result.days.values()
    heater = day.devices["heater_uid"]
    assert heater.switches == 2
    assert heater.forced_s == pytest.approx(30 * 60, abs=20)
    assert heater.on_s == heater.forced_s  # on only while forced
    # the house imports more than the heater draws: every forced watt comes from the grid (less the first poll)
    assert heater.forced_grid_kwh == pytest.approx(2000 * heater.forced_s / 3_600_000, abs=0.02)
    assert heater.goal_needed
    assert heater.goal_met_at is None
    assert day.devices["dryer_uid"].on_s == day.devices["dryer_uid"].forced_s == 0

    summary = report.summary(result)
    row = _table(summary)["Heater"]
    assert (row["Switches"], row["On min"], row["Forced min"]) == ("2", "30", "30")
    assert row["Forced grid kWh"] == f"{heater.forced_grid_kwh:.2f}" == "1.00"
    assert row["Forced cost"] == f"{heater.forced_grid_kwh * 0.3:.2f}" == "0.30"  # tariff_per_kwh 0.3
    assert row["Goal"] == "failed"
    assert _table(summary)["Dryer"]["Goal"] == ""


def test_observe_forced_goal_counts_only_recorded_running(tmp_path: Path) -> None:
    """
    Observe: forced minutes, on minutes and forced grid energy count only while the recorded device runs.

    The goal is forced from 20:00, but the recording runs the heater only 20:10-20:20. Neither forced command agrees
    with the recorded Active switch: the first comes ten minutes early, the second just after the recording stopped.
    """
    history = synthetic_day(start="19:30", end="21:00", grid_dropout=None, pv_glitch=None, heater=("20:10", "20:20"))
    policies = {"Heater": {"needed": True, "done": False}, "Dryer": {"usable": False}, "Wallbox": {"usable": False}}
    setup = _goal_heater(setup_data(policies=policies), goal_max_forced_min=30)
    result = _replay(tmp_path, history, setup, templates=False)
    switches = [d for d in result.decisions if d["kind"] == "command" and d["repeat"] == 0]
    assert [(d["time"][11:16], d["command"], d["recorded_active"]) for d in switches] == [
        ("20:00", "turn_on", "differs"),
        ("20:20", "turn_on", "differs"),
    ]
    (day,) = result.days.values()
    heater = day.devices["heater_uid"]
    assert heater.on_s == pytest.approx(600, abs=10)
    assert heater.forced_s == heater.on_s
    assert heater.forced_grid_kwh == pytest.approx(2000 * heater.forced_s / 3_600_000, abs=0.02)
    row = _table(report.summary(result))["Heater"]
    assert (row["Switches"], row["On min"], row["Forced min"], row["Forced grid kWh"]) == ("2", "10", "10", "0.33")
    assert row["Commands matching recorded Active"] == "0 of 2"
    assert row["Goal"] == "not met"  # still forced at the end: 10 of 30 forced minutes ran


@pytest.mark.parametrize("later", [None, "needed again", "met again"])
def test_goal_met_time_and_final_outcome(tmp_path: Path, later: str | None) -> None:
    """Templates end a forced run at the done time; the report gives the goal's outcome at the end of the day."""
    history = synthetic_day(start="19:30", end="21:00", grid_dropout=None, pv_glitch=None)
    history.set("input_boolean.tank_cold", local("19:30"), "on", {})
    history.set("input_boolean.tank_full", local("19:30"), "off", {})
    history.set("input_boolean.tank_cold", local("20:12"), "off")
    history.set("input_boolean.tank_full", local("20:12"), "on")
    if later is not None:
        history.set("input_boolean.tank_full", local("20:35"), "off")
        history.set("input_boolean.tank_cold", local("20:40"), "on")
    if later == "met again":  # forcing is closed for the day, so the heater stays off; the tank recovers anyway
        history.set("input_boolean.tank_full", local("20:50"), "on")
    setup = setup_data()
    setup["devices"] = setup["devices"][:1]
    _goal_heater(
        setup,
        goal_needed_template="{{ is_state('input_boolean.tank_cold', 'on') }}",
        goal_done_template="{{ is_state('input_boolean.tank_full', 'on') }}",
    )
    out = _run(tmp_path, history, setup, "--mode", "counterfactual")
    row = _table((out / "summary.md").read_text(encoding="utf-8"))["Heater"]
    assert (row["Forced min"], row["On min"], row["Forced grid kWh"], row["Forced cost"]) == (
        "12",
        "12",
        "0.40",
        "0.12",
    )
    expected = {None: "met at 20:12", "needed again": "not met (met at 20:12, then needed again)"}
    assert row["Goal"] == expected.get(later, "met at 20:50")


def test_counterfactual_displacement_is_counted(tmp_path: Path) -> None:
    """A higher-priority device that needs a running lower one's power displaces it (counted on the displaced one)."""
    history = History()
    power = {"unit_of_measurement": "W"}
    start = local("12:00")
    for entity_id, state in ((BATTERY, "0"), (HEATER, "off"), (HEATER_POWER, "0"), (DRYER, "off"), (PV, "3000")):
        history.set(entity_id, start, state, power)
    history.set(SOC, start, "50", {"unit_of_measurement": "%"})
    history.set(GRID, start, "-600", power)  # room for the dryer only
    history.set(GRID, local("12:10"), "-2100", power)  # the heater fits only without the dryer
    history.set(GRID, local("12:40"), "-2101", power)
    setup = setup_data()
    setup["devices"] = setup["devices"][:2]
    setup["devices"][1].update(ontime_duration_min=0, delay_deactivate_min=5)  # not stopped by the cascade first
    result = _replay(tmp_path, history, setup, mode="counterfactual", templates=False)
    events = [(d["device"], d["kind"], d["command"], d["reason"]) for d in result.decisions if d["kind"] != "phase"]
    events = [e for e in events if e[1] != "data_status"]
    assert events == [
        ("Dryer", "command", "turn_on", "surplus_sufficient"),
        ("Dryer", "displacement", "", "displaced"),
        ("Dryer", "command", "turn_off", "displaced"),
        ("Heater", "command", "turn_on", "surplus_sufficient"),
    ]
    (day,) = result.days.values()
    assert day.devices["dryer_uid"].displacements == 1
    assert day.devices["heater_uid"].displacements == 0
    assert (day.devices["dryer_uid"].switches, day.devices["heater_uid"].switches) == (2, 1)
    summary = report.summary(result)
    assert _table(summary)["Dryer"]["Displaced"] == "1"


def test_feeds_counted_with_redacted_actions_from_diagnostics(tmp_path: Path) -> None:
    """Entry data pasted from diagnostics loads (redacted actions); a fed self-regulating device's feeds count."""
    history = synthetic_day(start="12:00", end="12:10", grid_dropout=None, pv_glitch=None)
    setup = setup_data()
    setup["devices"][0]["activate_actions"] = "**REDACTED**"
    setup["devices"][2]["feed_actions"] = "**REDACTED**"
    out = _run(tmp_path, history, setup, "--no-templates")
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "Heater: redacted activate_actions taken as configured" in summary
    assert "Wallbox: redacted feed_actions taken as configured" in summary
    feeds = int(_table(summary)["Wallbox"]["Feeds"])
    assert 110 <= feeds <= 120  # every 5 s once the data status left starting
    assert _table(summary)["Heater"]["Feeds"] == "0"


@pytest.mark.parametrize(("step", "debounce"), [(None, 20.0), ("7", 7.0)])
def test_cycle_debounce_follows_min_interval(tmp_path: Path, step: str | None, debounce: float) -> None:
    """Cycles follow an input change after the main entry's `min_interval_sec` unless `--step-s` overrides it."""
    history = synthetic_day(start="12:00", end="12:10", grid_dropout=None, pv_glitch=None)
    setup = setup_data(policies={"Wallbox": {"usable": False}})
    setup["main"]["min_interval_sec"] = 20
    out = _run(tmp_path, history, setup, "--no-templates", *(["--step-s", step] if step else []))
    times = [datetime.fromisoformat(r["time"]) for r in _rows(out / "timeline.csv")]
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
    assert min(gaps) >= debounce
    assert min(gaps) < debounce + 2
    assert f"Cycle debounce {debounce:g} s" in (out / "summary.md").read_text(encoding="utf-8")


def test_counterfactual_applies_commands_and_rewrites_grid(tmp_path: Path) -> None:
    """Counterfactual: commands switch simulated devices and the grid gains their simulated draw."""
    out = _run(
        tmp_path,
        synthetic_day(grid_dropout=None, pv_glitch=None),
        setup_data(policies={"Wallbox": {"usable": False}}),
        "--no-templates",
        "--mode",
        "counterfactual",
    )
    timeline = _rows(out / "timeline.csv")
    decisions = _rows(out / "decisions.csv")
    turn_ons = [d for d in decisions if d["kind"] == "command" and d["command"] == "turn_on"]
    assert {d["device"] for d in turn_ons} >= {"Heater", "Dryer"}
    first = next(d for d in turn_ons if d["device"] == "Heater")
    assert first["time"][11:16] < "11:30"  # earlier than the previous controller
    # simulated heater on while the recorded heater was off: its sensor shows the nominal draw
    sim_only = [r for r in timeline if r["heater.on"] == "1" and r["time"][11:16] < "11:30"]
    assert sim_only
    assert {float(r["heater.draw_w"]) for r in sim_only[3:]} == {2000.0}
    # never two switches of one device in the same second, and devices stay on between their commands
    times = [(d["device"], d["time"]) for d in decisions if d["kind"] == "command"]
    assert len(times) == len(set(times))
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "Counterfactual is rough" in summary
    assert "Commands matching recorded Active" not in summary


def test_counterfactual_grid_is_recorded_minus_recorded_plus_simulated(tmp_path: Path) -> None:
    """`grid_sim = grid_rec - P_rec + P_sim` at a time the simulated heater runs and the recorded one does not."""
    history, setup = synthetic_day(grid_dropout=None, pv_glitch=None), setup_data()
    history_path, setup_path = write_inputs(tmp_path / "in", history, setup)
    options = Options(mode="counterfactual", templates=False)
    replay = Replay(load_setup(setup_path), load([history_path]), options)
    result = replay.run()
    recorded = {at: float(state) for at, state in history.changes[GRID]}
    checked = 0
    for row in result.timeline:
        if row["heater.on"] != 1 or row["time"][11:16] >= "11:30" or row["grid_w"] is None:
            continue
        candidates = [v for at, v in recorded.items() if at.isoformat() <= row["time"]]
        dryer = 300.0 if row["dryer.on"] == 1 else 0.0
        expected = {round(v + 2000.0 + dryer, 1) for v in candidates[-3:]}
        if row["grid_w"] in expected:
            checked += 1
    assert checked > 10


def test_templates_render_with_frozen_time_and_history_states(tmp_path: Path) -> None:
    """Templates render through PolicyRenderer on a test instance, with history states and the frozen local time."""
    history = synthetic_day(start="13:40", end="14:20", grid_dropout=None, pv_glitch=None)
    history.set("input_boolean.dryer_allowed", local("13:40"), "off", {})
    history.set("input_boolean.dryer_allowed", local("14:05"), "on", {})
    setup = setup_data()
    setup["devices"][0]["check_usable_template"] = "{{ now().hour >= 14 }}"  # local time, Europe/Berlin
    setup["devices"][1]["check_usable_template"] = "{{ is_state('input_boolean.dryer_allowed', 'on') }}"
    setup["devices"][1]["priority_template"] = "{{ 5 if is_on else 60 }}"
    out = _run(tmp_path, history, setup)
    timeline = _rows(out / "timeline.csv")
    before = [r for r in timeline if r["time"][11:16] < "13:59" and r["status"] == "ok"]
    after = [r for r in timeline if "14:01" <= r["time"][11:16] < "14:04"]
    assert before
    assert after
    assert {r["heater.reason"] for r in before} == {"not_usable"}
    assert all(r["heater.reason"] != "not_usable" for r in after)
    assert {r["dryer.reason"] for r in before} == {"not_usable"}
    assert all(r["dryer.reason"] != "not_usable" for r in timeline if r["time"][11:16] >= "14:06")
    assert "templates: rendered" in (out / "summary.md").read_text(encoding="utf-8")


def test_history_minimal_items_and_directory_merge(tmp_path: Path) -> None:
    """Minimal items inherit entity and attributes; day files in a directory merge without duplicates."""
    day1 = [
        [
            {"entity_id": GRID, "state": "100", "attributes": {"unit_of_measurement": "kW"},
             "last_changed": "2026-06-15T10:00:00+00:00", "last_updated": "2026-06-15T10:00:00+00:00"},
            {"state": "200", "last_changed": "2026-06-15T10:01:00+00:00"},
        ]
    ]  # fmt: skip
    day2 = [
        [
            {"entity_id": GRID, "state": "200", "attributes": {"unit_of_measurement": "kW"},
             "last_changed": "2026-06-16T00:00:00+00:00", "last_updated": "2026-06-16T00:00:00+00:00"},
            {"state": "300", "last_changed": "2026-06-16T00:01:00+00:00"},
        ]
    ]  # fmt: skip
    records = parse_history(day1)[GRID]
    assert [(r.state, r.attributes["unit_of_measurement"]) for r in records] == [("100", "kW"), ("200", "kW")]
    directory = tmp_path / "days"
    directory.mkdir()
    (directory / "a.json").write_text(json.dumps(day1), encoding="utf-8")
    (directory / "b.json").write_text(json.dumps(day2), encoding="utf-8")
    (directory / "notes.txt").write_text("ignored", encoding="utf-8")
    recording = load([directory])
    assert [r.state for r in recording.records[GRID]] == ["100", "200", "300"]


def test_rereports_keep_inputs_fresh_unless_on_change_only(tmp_path: Path) -> None:
    """A steady recorded value is re-reported every interval; an on-change-only role is not (and needs no age)."""
    history = History()
    start = DAY.replace(hour=12)
    power = {"unit_of_measurement": "W"}
    history.set(GRID, start, "-1500", power)
    history.set(BATTERY, start, "0", power)
    history.set(PV, start, "1800", power)
    history.set(HEATER, start, "off", {})
    history.set(HEATER_POWER, start, "0", power)
    history.set(GRID, start.replace(minute=10), "-1400", power)  # the end of the window
    setup = setup_data(battery=True)
    setup["main"].pop("battery_soc_entity_id")
    setup["devices"] = setup["devices"][:1]

    def statuses(*args: str, roles: dict[str, Any] | None = None) -> set[str]:
        data = {**setup, "roles": roles or {}}
        directory = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
        out = _run(directory, history, data, "--no-templates", *args)
        return {r["status"] for r in _rows(out / "timeline.csv")[1:] if r["time"][11:16] < "12:09"}

    assert statuses() == {"ok"}
    assert {"hold", "stopped"} <= statuses("--report-interval-s", "600")  # no re-reports: grid goes stale
    assert statuses("--report-interval-s", "600", roles={"grid": {"on_change_only": True}, BATTERY: {
        "on_change_only": True}}) == {"ok"}  # fmt: skip


def test_assumed_battery_is_flagged(tmp_path: Path) -> None:
    """`assume:` stands in for a role absent from the recording and is flagged in the report."""
    history = synthetic_day(start="11:00", end="11:30", battery=False, grid_dropout=None, pv_glitch=None)
    setup = setup_data(battery=False, assume={"battery": 0}, policies={"Wallbox": {"usable": False}})
    out = _run(tmp_path, history, setup, "--no-templates")
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert f"Assumed battery ({BATTERY}) = 0" in summary
    timeline = _rows(out / "timeline.csv")
    assert {r["status"] for r in timeline[3:]} == {"ok"}
    assert {r["battery_w"] for r in timeline[3:]} == {"0.0"}


def _reading(entity_id: str, value: float, stamp: str) -> dict[str, Any]:
    return {"type": "reading", "entity_id": entity_id, "value": value, "reported": stamp, "quality": "ok", "raw": ""}


def test_capture_replays_recorded_steps(tmp_path: Path) -> None:
    """A diagnostics download is replayed from its capture, one cycle per recorded step."""
    start = DAY.replace(hour=12)
    items: list[dict[str, Any]] = [{"type": "on_state", "entity_id": HEATER, "is_on": False, "at": start.isoformat()}]
    steps = 0
    for i in range(40):
        at = start + timedelta(seconds=5 * i)
        stamp = at.isoformat()
        items += [
            _reading(GRID, -2500.0, stamp),
            _reading(BATTERY, 0.0, stamp),
            _reading(PV, 3000.0, stamp),
            _reading(HEATER_POWER, 0.0, stamp),
        ]
        if i % 2:
            items.append({"type": "step", "at": stamp})
            steps += 1
    capture = tmp_path / "in" / "diagnostics.json"
    capture.parent.mkdir()
    capture.write_text(json.dumps({"home_assistant": {}, "data": {"capture": items}}), encoding="utf-8")
    setup = setup_data()
    setup["main"].pop("battery_soc_entity_id")
    setup["devices"] = setup["devices"][:1]
    setup_path = tmp_path / "in" / "setup.replay.yaml"
    setup_path.write_text(json.dumps(setup), encoding="utf-8")  # JSON is valid YAML
    out = tmp_path / "out"
    assert main(["--history", str(capture), "--setup", str(setup_path), "--out", str(out), "--no-templates"]) == 0
    timeline = _rows(out / "timeline.csv")
    assert len(timeline) == steps
    assert "Cycles at the capture's recorded cycle times" in (out / "summary.md").read_text(encoding="utf-8")
    assert timeline[-1]["status"] == "ok"
    assert any(r["heater.reason"] in {"waiting_activation_delay", "surplus_sufficient"} for r in timeline)


def test_capture_initial_items_give_the_state_at_the_window_start(tmp_path: Path) -> None:
    """
    `initial` items seed the state of what did not change in the capture window (diagnostics adds them).

    The heater is on since before the window (its initial on-state carries its real last change), the on-change-only
    SOC never changed; the dryer has no item at all, which the report names.
    """
    start = DAY.replace(hour=12)
    items: list[dict[str, Any]] = [
        {**_reading(SOC, 70.0, (start - timedelta(hours=2)).isoformat()), "initial": True},
        {
            "type": "on_state",
            "entity_id": HEATER,
            "is_on": True,
            "at": (start - timedelta(hours=1)).isoformat(),
            "initial": True,
        },  # fmt: skip
    ]
    for i in range(40):
        stamp = (start + timedelta(seconds=5 * i)).isoformat()
        items += [_reading(GRID, -300.0, stamp), _reading(BATTERY, 0.0, stamp), _reading(PV, 3000.0, stamp)]
        items += [_reading(HEATER_POWER, 2000.0, stamp), {"type": "step", "at": stamp}]
    path = tmp_path / "diagnostics.json"
    path.write_text(json.dumps({"data": {"capture": items}}), encoding="utf-8")
    recording = load([path])
    assert recording.capture is not None
    assert recording.span() == (start, start + timedelta(seconds=195))  # initial items are not part of the window
    setup = setup_data(roles={"soc": {"on_change_only": True}})
    setup["devices"] = setup["devices"][:2]
    for device in setup["devices"]:
        device["battery_min_soc"] = 20
    setup_path = tmp_path / "setup.replay.yaml"
    setup_path.write_text(json.dumps(setup), encoding="utf-8")
    replay = Replay(load_setup(setup_path), recording, Options(templates=False))
    result = replay.run()

    assert replay.rec_on[HEATER] == (True, start - timedelta(hours=1))
    assert all(row["heater.phase"] != "device_unavailable" and row["heater.on"] == 1 for row in result.timeline)
    assert all(row["soc"] == 70.0 for row in result.timeline)
    assert all(row["dryer.phase"] == "device_unavailable" for row in result.timeline)
    assert any(f"no state of {DRYER} at all" in note for note in result.notes)
    assert not any(HEATER in note or SOC in note for note in result.notes)


def test_merged_captures_keep_the_earliest_initial_items(tmp_path: Path) -> None:
    """Initial items of the earliest capture stay initial; a later one's on-states start its window."""
    start = DAY.replace(hour=12)
    paths = []
    for index, offset in enumerate((timedelta(hours=1), timedelta(0))):
        at = start + offset
        items = [
            {**_reading(SOC, 60.0 + index, (at - timedelta(hours=3)).isoformat()), "initial": True},
            {
                "type": "on_state",
                "entity_id": DRYER,
                "is_on": bool(index),
                "at": (at - timedelta(hours=2)).isoformat(),
                "initial": True,
            },  # fmt: skip
            _reading(GRID, -100.0, at.isoformat()),
            {"type": "step", "at": at.isoformat()},
        ]
        path = tmp_path / f"capture{index}.json"
        path.write_text(json.dumps({"data": {"capture": items}}), encoding="utf-8")
        paths.append(path)
    capture = load(paths).capture
    assert capture is not None
    assert capture.initial_readings[SOC].value == 61.0  # the second file holds the earlier window
    assert capture.initial_on_states == {DRYER: (True, start - timedelta(hours=2))}
    assert capture.on_states == [(DRYER, False, start + timedelta(hours=1))]


def test_captures_of_several_files_merge_in_time_order(tmp_path: Path) -> None:
    """Captures given out of order are merged by time (a reading without a time stays after its predecessor)."""
    start = DAY.replace(hour=12)
    late, early = [], []
    for i in range(3):
        stamp = (start + timedelta(minutes=30, seconds=10 * i)).isoformat()
        late += [_reading(GRID, -100.0 - i, stamp), {"type": "on_state", "entity_id": HEATER, "is_on": bool(i % 2),
                 "at": stamp}, {"type": "step", "at": stamp}]  # fmt: skip
        stamp = (start + timedelta(seconds=10 * i)).isoformat()
        early += [_reading(GRID, -200.0 - i, stamp), {"type": "on_state", "entity_id": HEATER, "is_on": bool(i % 2),
                  "at": stamp}, {"type": "step", "at": stamp}]  # fmt: skip
    early.insert(1, {**_reading(PV, 0.0, ""), "reported": None, "quality": "missing"})
    paths = []
    for name, items in (("late.json", late), ("early.json", early)):
        path = tmp_path / name
        path.write_text(json.dumps({"data": {"capture": items}}), encoding="utf-8")
        paths.append(path)
    capture = load(paths).capture
    assert capture is not None
    assert [r.value for r in capture.readings] == [-200.0, 0.0, -201.0, -202.0, -100.0, -101.0, -102.0]
    times = [at for _, _, at in capture.on_states]
    assert times == sorted(times)
    assert times[0] == start
    assert capture.steps == sorted(capture.steps)


def test_setup_defaults_and_recorded_entities_of_the_integration(tmp_path: Path) -> None:
    """
    What the README promises about the setup: `tz` defaults to UTC; recorded priority, minimum SOC and Managed
    states of the integration's entities replace the setup's; `managed: false` is honoured, `initial_managed` is
    not; `policies:` may be keyed by slug and wins with `--no-templates`.
    """
    history = synthetic_day(start="11:00", end="11:10")
    history.set("number.pv_excess_manager_heater_priority", local("11:00"), "90")
    history.set("number.pv_excess_manager_heater_battery_min_soc", local("11:00"), "35")
    history.set("switch.pv_excess_manager_heater_managed", local("11:00"), "off")
    setup = setup_data(policies={"dryer": {"priority": 7}})
    setup.pop("tz")
    setup["devices"][1]["initial_managed"] = False
    setup["devices"][2]["managed"] = False
    history_path, setup_path = write_inputs(tmp_path / "in", history, setup)
    loaded = load_setup(setup_path)
    assert str(loaded.tz) == "UTC"
    replay = Replay(loaded, load([history_path]), Options(templates=False))
    replay.run()
    heater, dryer, wallbox = replay.specs
    assert (replay.policies[heater.uid].priority, replay.policies[heater.uid].min_soc) == (90, 35.0)
    assert replay.policies[dryer.uid].priority == 7
    assert [replay._managed(spec) for spec in replay.specs] == [False, True, False]  # noqa: SLF001
    assert wallbox.uid == "wallbox_uid"


def test_bad_setup_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An invalid setup ends with an error message and exit code 1."""
    history_path, setup_path = write_inputs(tmp_path / "in", synthetic_day(), {"devices": []})
    code = main(["--history", str(history_path), "--setup", str(setup_path), "--out", str(tmp_path / "out")])
    assert code == 1
    assert "main" in capsys.readouterr().err
