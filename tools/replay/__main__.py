"""
Replay recorded days through the decision engine (10.4).

    uv run python -m tools.replay --history <file|dir>... --setup <setup.yaml> --out <dir>
        [--from ISO] [--to ISO] [--step-s S] [--report-interval-s 33] [--mode observe|counterfactual]
        [--no-templates]

Recordings, setup files and output stay outside the repository: `--out` inside the git work tree is refused.
"""

import argparse
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


class OutsideRepoError(ValueError):
    """The output directory lies inside the repository's work tree."""


def work_tree() -> Path:
    """Top of the git work tree that contains this tool (the repository root if git is unavailable)."""
    git = shutil.which("git")
    if git is not None:
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments
                [git, "rev-parse", "--show-toplevel"], cwd=PACKAGE_DIR, capture_output=True, text=True, check=True
            )
        except OSError, subprocess.CalledProcessError:
            pass
        else:
            return Path(done.stdout.strip()).resolve()
    return PACKAGE_DIR.parents[1]


def check_out_dir(out: str | Path) -> Path:
    """Return the resolved output directory; refuse one inside the work tree (replay data is never committed)."""
    resolved = Path(out).expanduser().resolve()
    root = work_tree()
    if resolved == root or resolved.is_relative_to(root):
        msg = f"--out {resolved} is inside the repository work tree {root}; choose a directory outside it"
        raise OutsideRepoError(msg)
    return resolved


def _time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        msg = f"{value!r} needs a time zone offset, e.g. 2026-07-01T00:00:00+02:00"
        raise argparse.ArgumentTypeError(msg)
    return at


def parser() -> argparse.ArgumentParser:
    """Command-line interface."""
    p = argparse.ArgumentParser(
        prog="python -m tools.replay",
        description="Replay recorded Home Assistant history (or a diagnostics capture) through the PV Excess "
        "Manager engine. Recordings, setup and output stay outside the repository.",
    )
    p.add_argument("--history", nargs="+", required=True, help="history JSON files or directories, or a capture")
    p.add_argument("--setup", required=True, help="setup YAML: main/devices entry data, roles, assume, tz, policies")
    p.add_argument("--out", required=True, help="output directory (must be outside the git work tree)")
    p.add_argument("--from", dest="start", type=_time, help="start of the replay window (ISO with offset)")
    p.add_argument("--to", dest="end", type=_time, help="end of the replay window (ISO with offset)")
    p.add_argument(
        "--step-s",
        type=float,
        default=None,
        help="delay of a cycle after an input change (default: the main entry's min_interval_sec, 5 if unset)",
    )
    p.add_argument(
        "--report-interval-s",
        type=float,
        default=33.0,
        help="assumed re-report interval of unchanged re-reporting inputs (default 33)",
    )
    p.add_argument("--mode", choices=["observe", "counterfactual"], default="observe")
    p.add_argument("--no-templates", action="store_true", help="use the setup's policy constants, render nothing")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Run a replay; returns the exit code."""
    args = parser().parse_args(argv)
    try:
        out = check_out_dir(args.out)
    except OutsideRepoError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    # imported after the guard: loading Home Assistant takes a moment
    from . import report  # noqa: PLC0415
    from .history import ReplayInputError, load  # noqa: PLC0415
    from .sim import Options, Replay, SetupError, load_setup  # noqa: PLC0415

    options = Options(
        start=args.start,
        end=args.end,
        step_s=args.step_s,
        report_interval_s=args.report_interval_s,
        mode=args.mode,
        templates=not args.no_templates,
    )
    try:
        setup = load_setup(args.setup)
        recording = load(args.history)
        result = Replay(setup, recording, options).run()
    except (ReplayInputError, SetupError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    for path in report.write(result, out):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
