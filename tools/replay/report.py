"""Replay output (10.4): `timeline.csv`, `decisions.csv` and `summary.md`."""

import csv
from datetime import datetime
from pathlib import Path
from typing import Any

from custom_components.pv_excess_manager.core import GoalPhase

from .sim import Day, DeviceDay, ReplayResult

DECISION_COLUMNS = ["time", "device", "kind", "command", "repeat", "reason", "message", "recorded_active"]


def write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str] | None = None) -> None:
    """Write rows with the columns of the first row (or the given ones)."""
    fieldnames = columns or (list(rows[0]) if rows else [])
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f}"


def _time(result: ReplayResult, at: datetime | None) -> str:
    return at.astimezone(result.setup.tz).strftime("%H:%M") if at is not None else ""


def _goal(result: ReplayResult, stats: DeviceDay) -> str:
    """Describe the goal's outcome at the end of the day (a goal can be met, needed again and then end unmet)."""
    met = _time(result, stats.goal_met_at) if stats.goal_met_at is not None else None
    if stats.goal_phase is GoalPhase.DONE and met is not None:
        return f"met at {met}"
    if stats.goal_phase is GoalPhase.FAILED:
        return "failed"
    if stats.goal_needed or met is not None:
        return f"not met (met at {met}, then needed again)" if met is not None else "not met"
    return "not needed"


def _device_table(result: ReplayResult, day: Day) -> list[str]:
    observe = result.options.mode == "observe"
    tariff = result.setup.tariff_per_kwh
    header = ["Device", "Switches"] + (["Repeated commands"] if observe else [])
    header += ["On min", "Forced min", "Forced grid kWh"]
    header += ["Forced cost"] if tariff is not None else []
    header += ["Goal", "Displaced", "Feeds"]
    header += ["Commands matching recorded Active"] if observe else []
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for spec in result.devices:
        stats = day.devices.get(spec.uid, DeviceDay())
        cells = [
            spec.name,
            str(stats.switches),
            *([str(stats.repeats)] if observe else []),
            _minutes(stats.on_s),
            _minutes(stats.forced_s),
            f"{stats.forced_grid_kwh:.2f}",
        ]
        if tariff is not None:
            cells.append(f"{stats.forced_grid_kwh * tariff:.2f}")
        cells += [_goal(result, stats) if spec.goal is not None else "", str(stats.displacements), str(stats.feeds)]
        if observe:
            compared = stats.commands_compared
            cells.append(f"{stats.commands_matching} of {compared}" if compared else "no recorded Active switch")
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def summary(result: ReplayResult) -> str:
    """Render the summary per day and device."""
    options = result.options
    tz = result.setup.tz
    lines = [
        "# Replay summary",
        "",
        f"- Window: {result.start.astimezone(tz).isoformat()} to {result.end.astimezone(tz).isoformat()} ({tz})",
        f"- Mode: {options.mode}; templates: {'rendered' if options.templates else 'constants (--no-templates)'}",
        f"- Cycle debounce {result.debounce_s:g} s; assumed re-report interval {options.report_interval_s:g} s"
        if not result.recorded_steps
        else "- Cycles at the capture's recorded cycle times",
    ]
    if options.mode == "counterfactual":
        lines.append(
            "- Counterfactual is rough: grid = recorded grid - recorded device draws + simulated draws; the battery "
            "is not re-simulated and self-regulating devices keep their recorded draw."
        )
    else:
        lines.append(
            "- Observe is open loop: recorded device states are the observations, commands are not applied; recorded "
            "switching counts as the integration's own. A command the recording does not follow times out "
            "(command_failed) and is issued again: such repeats are counted apart from the switches and not compared "
            "with the recorded Active switch."
        )
    lines += [f"- {note}" for note in result.notes]
    for day_key in sorted(result.days):
        day = result.days[day_key]
        status = ", ".join(f"{name} {_minutes(seconds)} min" for name, seconds in day.status_s.items())
        rejected = ", ".join(f"{problem} {count}" for problem, count in sorted(day.rejected.items())) or "none"
        lines += [
            "",
            f"## Goal day {day_key.isoformat()}",
            "",
            f"- Data status: {status}",
            f"- Hold episodes: {day.hold_episodes}",
            f"- Accepted frames: {day.accepted_frames}; rejected frames by problem: {rejected}",
            "",
            *_device_table(result, day),
        ]
    return "\n".join(lines) + "\n"


def write(result: ReplayResult, out: Path) -> list[Path]:
    """Write the three output files into `out` (created if missing)."""
    out.mkdir(parents=True, exist_ok=True)
    timeline, decisions, summary_md = out / "timeline.csv", out / "decisions.csv", out / "summary.md"
    write_csv(timeline, result.timeline)
    write_csv(decisions, result.decisions, DECISION_COLUMNS)
    summary_md.write_text(summary(result), encoding="utf-8")
    return [timeline, decisions, summary_md]
