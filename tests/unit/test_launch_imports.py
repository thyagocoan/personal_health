"""The real launch path imports `src.api.*` from the checkout (CR-FIX-1, B1).

`python -m scripts.run_local_sync dashboard` runs from the checkout root without `src` on
sys.path, so every module the owner and receiver apps load must import its siblings
relatively. An absolute `api.` import either fails there (`No module named 'api'`) or, with
`src` added to the path, loads a second copy of the module whose exception classes no longer
match. Pytest sets pythonpath=["src"], so only a clean subprocess shows the real behaviour.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "src" / "api"

# Stand-alone command-line tools that keep their own sys.path shim (not on the app path).
SHIMMED = {API / "research" / "ai_eval.py", API / "research" / "benchmark.py"}

LAUNCH_CHECK = """
import sys
import tempfile
from pathlib import Path

from src.api.local_sync import create_app, create_profile

with tempfile.TemporaryDirectory() as folder:
    home = Path(folder) / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    create_app(home, config, owner=True)
    create_app(home, config)

assert "src.api.research.routes" in sys.modules, "the research router was not loaded"
duplicates = sorted(name for name in sys.modules if name == "api" or name.startswith("api."))
assert not duplicates, f"duplicate modules beside src.api: {duplicates}"
print("launch-ok")
"""


def _clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
    }


def test_owner_and_receiver_apps_build_from_the_checkout_without_src_on_the_path():
    result = subprocess.run(
        [sys.executable, "-c", LAUNCH_CHECK],
        cwd=ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert "launch-ok" in result.stdout


def test_launch_module_imports_from_the_checkout():
    result = subprocess.run(
        [sys.executable, "-m", "scripts.run_local_sync", "--help"],
        cwd=ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert "dashboard" in result.stdout


def _absolute_api_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        if any(name == "api" or name.startswith("api.") for name in names):
            found.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    return found


def test_no_absolute_api_imports_under_src_api_including_lazy_ones():
    # A static check too: imports inside functions only run on a request, so the start-up
    # subprocess above cannot see them.
    found = [
        hit
        for path in sorted(API.rglob("*.py"))
        if path not in SHIMMED
        for hit in _absolute_api_imports(path)
    ]
    assert found == []
