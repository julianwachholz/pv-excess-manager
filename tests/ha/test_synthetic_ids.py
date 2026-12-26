"""
The repository is public: tests and code use synthetic entity ids only (10.3, the privacy gate of 12 WP5).

The patterns that must not appear are private themselves (they would tell how a real installation names its
entities), so they are not stored here. Point `PVEM_PRIVATE_PATTERNS_FILE` at a file outside the repository with
one regular expression per line to run the gate; without it the gate is skipped.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PATTERNS_ENV = "PVEM_PRIVATE_PATTERNS_FILE"


def _tracked_files() -> list[Path]:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("not a git work tree")
    out = subprocess.run([git, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout  # noqa: S603
    return [ROOT / name for name in out.decode().split("\0") if name and name != "uv.lock"]


def _hits(pattern: re.Pattern[str]) -> list[str]:
    """Lines of tracked files (except uv.lock) that match `pattern`, like `git grep -i -E`."""
    hits = []
    for path in _tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError, FileNotFoundError, IsADirectoryError:
            continue
        hits.extend(
            f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
            for number, line in enumerate(text.splitlines(), 1)
            if pattern.search(line)
        )
    return hits


def _private_pattern() -> re.Pattern[str]:
    name = os.environ.get(PATTERNS_ENV)
    if not name:
        pytest.skip(f"{PATTERNS_ENV} is not set")
    path = Path(name).resolve()
    if path.is_relative_to(ROOT):
        pytest.fail(f"{PATTERNS_ENV} must point outside the repository")
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    patterns = [line for line in lines if line and not line.startswith("#")]
    if not patterns:
        pytest.fail(f"{path} has no patterns")
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


async def test_no_private_entity_ids_in_the_repository() -> None:
    """`git grep -i -E "<patterns>" -- . ':!uv.lock'` must print nothing."""
    assert _hits(_private_pattern()) == []


async def test_gate_finds_matches() -> None:
    """The scan itself works: a pattern that occurs in this file is found."""
    hits = _hits(re.compile("PVEM_PRIVATE" + "_PATTERNS_FILE"))
    assert any(hit.startswith("tests/ha/test_synthetic_ids.py:") for hit in hits)
