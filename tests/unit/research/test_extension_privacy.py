"""EXT-18 privacy: the research layer receives the medicines list only as an opaque callable
(ADR-018 HC6, HEALTH_RECORD_EXTENSIONS.md 3.6, EX1 and EX4).

- No `api.research` module imports the medicines or journal code or a local store.
- The owner app hands its `MedicineTerms` snapshot to the research routes, and nothing else.
Synthetic profiles only.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from api import local_sync
from api.local_sync import create_app, create_profile
from api.research import routes

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH = REPO_ROOT / "src" / "api" / "research"
FORBIDDEN = (
    "api.medicines",
    "api.journal",
    "api.record_timeline",
    "api.localdb",
    "api.personal_profile",
    "api.sync_store",
    "api.personal_clinical",
    "api.local_sync",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text("utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                # Relative to api.research: "..medicines" would leave the package.
                base = ("api" if node.level > 1 else "api.research") + (f".{base}" if base else "")
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def test_no_research_module_imports_medicines_journal_or_a_local_store():
    for path in sorted(RESEARCH.glob("*.py")):
        for name in _imports(path):
            for prefix in FORBIDDEN:
                assert not (name == prefix or name.startswith(prefix + ".")), (path.name, name)
            assert "medicine" not in name and "journal" not in name, (path.name, name)


def test_importing_the_research_routes_reaches_no_medicines_or_journal_module():
    code = (
        "import sys, json; import api.research.routes, api.research.ask, api.research.chat; "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('api'))))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c",
         f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'src')!r}); " + code],
        capture_output=True, text=True, timeout=120, check=True,
    )  # fmt: skip
    modules = json.loads(result.stdout)
    assert "api.research.routes" in modules
    for prefix in ("api.medicines", "api.journal", "api.localdb", "api.record_timeline"):
        assert not [m for m in modules if m == prefix or m.startswith(prefix + ".")], prefix


def test_the_owner_app_hands_its_medicine_snapshot_to_the_research_routes(tmp_path, monkeypatch):
    built = []

    def factory(profile):
        runtime = routes.ResearchRuntime(profile)
        built.append(runtime)
        return runtime

    monkeypatch.setattr(routes, "RUNTIME_FACTORY", factory)
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(home, config, owner=True)
    (runtime,) = built
    assert app.state.medicine_terms is not None
    assert runtime.medicine_terms is app.state.medicine_terms
    # Only the callable: nothing else in the research runtime comes from the medicines code.
    assert not [name for name, value in vars(runtime).items()
                if name != "medicine_terms"
                and type(value).__module__ in {"api.medicines", "api.localdb.medicine_store"}]  # fmt: skip
    # Not loaded until start-up runs: Ask AI and chat would refuse (503), never skip the check.
    assert app.state.medicine_terms() is None


def test_the_receiver_app_has_no_research_routes_or_snapshot(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(routes, "RUNTIME_FACTORY", lambda profile: built.append(profile))
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    local_sync.create_app(home, config)
    assert built == []
