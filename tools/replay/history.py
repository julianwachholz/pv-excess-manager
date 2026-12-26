"""
Replay input (10.4): Home Assistant history JSON or a diagnostics capture.

History is the `/api/history/period` format: a list of per-entity lists, ordered by time. The first item of a list
carries `entity_id` and `attributes`; later items (minimal responses) may carry only `state` and `last_changed`.
History has no `last_reported`, so re-reports are added by the simulation (sim.py), not here.

A diagnostics capture is the `capture` list of the main entry's diagnostics (`reading`, `on_state` and `step`
items, see `Engine.capture`); a whole diagnostics download is accepted too. Items marked `initial` give the state at
the window start of inputs and controlled entities that did not change in the window (diagnostics.py); they do not
count for the window's time span.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from custom_components.pv_excess_manager.core import Quality, Reading


class ReplayInputError(ValueError):
    """The input files cannot be read as history or capture."""


@dataclass(frozen=True, slots=True)
class Record:
    """One recorded state of an entity."""

    entity_id: str
    at: datetime  # last_changed (history has no last_reported)
    state: str
    attributes: Mapping[str, Any]


@dataclass(slots=True)
class Capture:
    """Items of a diagnostics capture, in their recorded order."""

    readings: list[Reading] = field(default_factory=list)
    on_states: list[tuple[str, bool | None, datetime]] = field(default_factory=list)
    steps: list[datetime] = field(default_factory=list)
    # the state at the window start of what the window does not show (`initial` items), by entity
    initial_readings: dict[str, Reading] = field(default_factory=dict)
    initial_on_states: dict[str, tuple[bool | None, datetime]] = field(default_factory=dict)

    def times(self) -> list[datetime]:
        """Every timestamp in the capture."""
        times = [r.reported for r in self.readings if r.reported is not None]
        return times + [at for _, _, at in self.on_states] + self.steps


@dataclass(slots=True)
class Recording:
    """Everything loaded from the input files."""

    records: dict[str, list[Record]] = field(default_factory=dict)  # per entity, by time
    capture: Capture | None = None

    def span(self) -> tuple[datetime, datetime] | None:
        """First and last timestamp of the recording."""
        times = [r.at for records in self.records.values() for r in records]
        if self.capture is not None:
            times += self.capture.times()
        return (min(times), max(times)) if times else None


def parse_time(value: Any) -> datetime:
    """Parse an ISO timestamp (aware)."""
    if not isinstance(value, str):
        msg = f"not a timestamp: {value!r}"
        raise ReplayInputError(msg)
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        msg = f"timestamp without a time zone: {value!r}"
        raise ReplayInputError(msg)
    return at


def json_files(paths: Iterable[str | Path]) -> list[Path]:
    """Expand directories to their `*.json` files (sorted); files are taken as given."""
    files: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(p for p in path.iterdir() if p.suffix == ".json" and p.is_file()))
        elif path.is_file():
            files.append(path)
        else:
            msg = f"no such file or directory: {path}"
            raise ReplayInputError(msg)
    return files


def parse_history(data: Sequence[Any]) -> dict[str, list[Record]]:
    """Parse one history response into records per entity (attributes carried forward)."""
    records: dict[str, list[Record]] = {}
    for items in data:
        if not isinstance(items, list) or not items:
            continue
        entity_id = items[0].get("entity_id") if isinstance(items[0], Mapping) else None
        if not isinstance(entity_id, str):
            msg = "history list without an entity_id in its first item"
            raise ReplayInputError(msg)
        attributes: Mapping[str, Any] = {}
        out = records.setdefault(entity_id, [])
        for item in items:
            if not isinstance(item, Mapping) or "state" not in item:
                continue
            if isinstance(item.get("attributes"), Mapping):
                attributes = item["attributes"]
            stamp = item.get("last_changed") or item.get("last_updated")
            out.append(Record(entity_id, parse_time(stamp), str(item["state"]), attributes))
    return records


def parse_capture(items: Sequence[Any]) -> Capture:
    """Parse the items of a diagnostics capture."""
    capture = Capture()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        initial = bool(item.get("initial"))
        if kind == "reading":
            reported = item.get("reported")
            value = item.get("value")
            reading = Reading(
                entity_id=str(item["entity_id"]),
                value=float(value) if value is not None else None,
                reported=parse_time(reported) if reported else None,
                quality=Quality(item.get("quality", Quality.OK.value)),
                raw=str(item.get("raw", "")),
            )
            if initial:
                capture.initial_readings[reading.entity_id] = reading
            else:
                capture.readings.append(reading)
        elif kind == "on_state":
            entity_id, is_on, at = str(item["entity_id"]), item.get("is_on"), parse_time(item["at"])
            if initial:
                capture.initial_on_states[entity_id] = (is_on, at)
            else:
                capture.on_states.append((entity_id, is_on, at))
        elif kind == "step":
            capture.steps.append(parse_time(item["at"]))
    return capture


def _capture_items(data: Any) -> list[Any] | None:
    """Return the capture list of a diagnostics download, of its `data` dict, or of a bare capture list."""
    if isinstance(data, Mapping):
        inner = data.get("data", data)
        if isinstance(inner, Mapping) and isinstance(inner.get("capture"), list):
            return inner["capture"]
        return None
    if isinstance(data, list) and data and all(isinstance(i, Mapping) and "type" in i for i in data):
        return data
    return None


def _merge_captures(captures: list[Capture]) -> Capture | None:
    """
    Merge captures of several files into one, sorted by time.

    A reading without a timestamp (a missing input at start) keeps its place after the reading recorded before it
    in its own file. The `initial` items of the earliest capture stay initial. A later capture's initial on-states
    become on-states at that capture's start; its initial readings are dropped (the input did not change in that
    window, so its value comes from the earlier captures; what happened in a gap between them is unknown).
    """
    if not captures:
        return None
    if len(captures) == 1:
        return captures[0]
    readings: list[tuple[datetime, int, Reading]] = []
    merged = Capture()
    earliest_first = sorted(
        captures, key=lambda capture: min(capture.times(), default=datetime.max.replace(tzinfo=UTC))
    )
    for index, capture in enumerate(earliest_first):
        times = capture.times()
        last = min(times) if times else datetime.min.replace(tzinfo=UTC)
        for reading in capture.readings:
            last = reading.reported or last
            readings.append((last, len(readings), reading))
        if index == 0:
            merged.initial_readings = dict(capture.initial_readings)
            merged.initial_on_states = dict(capture.initial_on_states)
        else:
            merged.on_states += [
                (e, is_on, max(at, min(times, default=at))) for e, (is_on, at) in capture.initial_on_states.items()
            ]
        merged.on_states += capture.on_states
        merged.steps += capture.steps
    merged.readings = [reading for _, _, reading in sorted(readings, key=lambda item: item[:2])]
    merged.on_states.sort(key=lambda item: item[2])
    return merged


def load(paths: Iterable[str | Path]) -> Recording:
    """Load history files and captures into one recording (records and capture items merged and sorted by time)."""
    recording = Recording()
    captures: list[Capture] = []
    for path in json_files(paths):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            msg = f"{path}: {err}"
            raise ReplayInputError(msg) from err
        items = _capture_items(data)
        if items is not None:
            captures.append(parse_capture(items))
            continue
        if not isinstance(data, list):
            msg = f"{path}: neither history (a list of lists) nor a diagnostics capture"
            raise ReplayInputError(msg)
        for entity_id, records in parse_history(data).items():
            recording.records.setdefault(entity_id, []).extend(records)
    for entity_id, records in recording.records.items():
        records.sort(key=lambda r: r.at)
        deduped: list[Record] = []
        for record in records:  # consecutive files repeat the state at the period start; history holds changes only
            if deduped and deduped[-1].state == record.state:
                continue
            deduped.append(record)
        recording.records[entity_id] = deduped
    recording.capture = _merge_captures(captures)
    if recording.capture is not None:
        recording.capture.steps.sort()
    return recording
