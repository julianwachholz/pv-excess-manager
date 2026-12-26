"""The decision core must not depend on Home Assistant."""

import ast
from pathlib import Path

CORE = Path(__file__).parents[2] / "custom_components" / "pv_excess_manager" / "core"


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                f"{path.name}:{node.lineno} import {alias.name}"
                for alias in node.names
                if alias.name.split(".")[0] == "homeassistant"
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0 and module.split(".")[0] in ("homeassistant", "custom_components"):
                found.append(f"{path.name}:{node.lineno} from {module}")
            if node.level > 1:  # reaches out of core/ into the adapter
                found.append(f"{path.name}:{node.lineno} from {'.' * node.level}{module}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
            found.append(f"{path.name}:{node.lineno} __import__")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            found.extend(f"{path.name}:{node.lineno} {node.name}(hass)" for arg in args if arg.arg == "hass")
    return found


def test_core_has_no_homeassistant_imports() -> None:
    files = sorted(CORE.rglob("*.py"))
    assert files, "core package not found"
    assert {"models.py", "snapshot.py", "credits.py", "timers.py", "reasons.py"} <= {f.name for f in files}
    violations = [v for path in files for v in _violations(path)]
    assert violations == []


def test_purity_check_detects_violations(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import homeassistant.core\n"
        "from homeassistant.helpers import event\n"
        "from ..hub import Hub\n"
        "def f(hass): ...\n",
        encoding="utf-8",
    )
    assert len(_violations(bad)) == 4
