"""ASKME-08 boundaries: the research package never reaches Ask me or the owner's stores, and
off mode sends the same bytes whoever the owner is (ASK_ME.md §2.2 off mode, C2).

Synthetic data only; the hosted call is a fake transport.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import test_context as tc
import test_turn as tt

REPO = Path(__file__).resolve().parents[3]
RESEARCH = REPO / "src" / "api" / "research"
FORBIDDEN = ("api.askme", "api.localdb")


def _imports(path: Path) -> list[str]:
    package = list(path.relative_to(REPO / "src").parts[:-1])
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            found.append(module)
            found += [f"{module}.{alias.name}" for alias in node.names]
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith(FORBIDDEN)
        ):
            found.append(node.value)  # importlib.import_module("api.askme...") and the like
    return found


def _forbidden(name: str) -> bool:
    return any(name == root or name.startswith(root + ".") for root in FORBIDDEN)


def test_the_research_package_never_imports_askme_or_the_stores():
    files = sorted(RESEARCH.rglob("*.py"))
    assert len(files) > 20
    offending = {
        str(path.relative_to(REPO)): name
        for path in files
        for name in _imports(path)
        if _forbidden(name)
    }
    assert offending == {}


def test_importing_the_research_modules_loads_no_askme_or_store_module():
    modules = sorted(
        "api.research." + path.stem
        for path in RESEARCH.glob("*.py")
        if path.stem != "__init__" and path.stem != "__main__"
    )
    code = (
        "import importlib, json, sys\n"
        f"for name in {modules!r}:\n"
        "    importlib.import_module(name)\n"
        f"print(json.dumps(sorted(m for m in sys.modules if m.startswith({FORBIDDEN!r}))))\n"
    )
    result = subprocess.run(  # this interpreter, fixed code, no shell
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(REPO / 'src')!r})\n"
         + code],
        capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []


def _off_mode_bytes(owner_name: str, *, never_send: list[str], names: list[str]) -> list:
    rig = tt.make_rig(tt.model_reply(tt.research_answer()))
    owner_sources = tc.make_sources(tc.owner(owner_name))
    reads: list[str] = []

    def sources():
        reads.append(owner_name)
        return owner_sources

    rig.engine.sources = sources
    rig.store.settings_row.update(never_send=never_send, name_variants=names)
    cid = tt.new_conversation(rig, own_data=True)  # own data on, but the turn says off
    fixed = tc.CONVERSATION_ID
    rig.store.rows[fixed] = {**rig.store.rows.pop(cid), "id": fixed}
    rig.store.turns[fixed] = rig.store.turns.pop(cid)
    status, body = rig.engine.turn(fixed, {"q": tt.OFF_QUESTION, "own_data": False})
    assert status == 200 and body["turn"]["own_data"] is False
    assert reads == [] and rig.store.share_rows == []
    assert "store.settings" not in rig.store.events  # not even the owner's own word lists
    return [(r.method, r.host, r.path, dict(r.headers), r.body) for r in rig.transport.requests]


def test_two_owners_in_off_mode_produce_identical_traffic():
    first = _off_mode_bytes("owner_a", never_send=["Synthetic Clinic"], names=["Sam Example"])
    second = _off_mode_bytes("owner_b", never_send=[], names=[])
    assert len(first) == 1 and first == second
