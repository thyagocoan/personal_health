"""CHAT-03 privacy (HEALTH_PAGE_AND_CHAT §8 HC1, HC6; §10 privacy row): in Phase A the chat
reads nothing of the owner's. Two synthetic owners produce byte-identical outbound traffic,
canaries planted in each owner's environment appear in no outbound body, ledger row, response or
log, no `phi_local` or SQLite connection is opened, and chat.py has no import path to clinical,
profile or sync modules. Everything is synthetic.
"""

import ast
import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_chat import CONVERSATION, Q1, Q2, Q3, Harness, data_block

from api.research import chat

REPO_ROOT = Path(__file__).resolve().parents[3]
OWNER_CANARIES = {
    "a": ("Quillon Brackenfeld", "Brackenfeld Watch Ultra", "Synthetic lab report Zephyrine",
          "Synthetic-zephyrine-scan.pdf", "47.3 ng/mL"),
    "b": ("Odalys Fennimore", "Fennimore iPhone", "Synthetic lab report Marrowind",
          "Synthetic-marrowind-scan.pdf", "12.9 mmol/L"),
}  # fmt: skip
# Module families that hold or reach the owner's records (HC6).
FORBIDDEN_PREFIXES = (
    "api.personal_clinical", "api.clinical", "api.sync_store", "api.localdb", "api.profile",
    "api.local_sync", "api.mobile", "api.apple", "api.upload", "api.workout", "api.health",
    "api.openrouter_client", "api.panel", "api.maintenance", "psycopg",
)  # fmt: skip


def plant_owner(monkeypatch, tmp_path, name):
    """A synthetic owner's private files where the real ones would live."""
    home = tmp_path / name
    profile = home / "PersonalHealthSync"
    profile.mkdir(parents=True)
    display, device, title, filename, value = OWNER_CANARIES[name]
    (profile / "profile.json").write_text(
        json.dumps({"display_name": display, "device": device, "documents": [
            {"title": title, "filename": filename, "value": value}]}),
        encoding="utf-8",
    )  # fmt: skip
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    return OWNER_CANARIES[name]


def conversation(harness):
    harness.ask(Q1)
    harness.ask("Is my ferritin low?")  # refused locally
    harness.ask(Q2)
    harness.ask(Q3)
    return harness


def test_two_synthetic_owners_produce_identical_chat_traffic(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    traffic = {}
    for name in ("a", "b"):
        canaries = plant_owner(monkeypatch, tmp_path, name)
        harness = conversation(Harness())
        bodies = [request.body for request in harness.router.requests]
        traffic[name] = bodies
        stored = json.dumps([row.to_json() for row in harness.ledger.records])
        for canary in canaries:
            for body in bodies:
                assert canary.encode() not in body
            assert canary not in stored
            assert canary not in caplog.text
    assert traffic["a"] == traffic["b"] and len(traffic["a"]) == 9
    # Headers are fixed too: nothing names the app, the owner or the PC.
    harness = Harness()
    harness.ask(Q1)
    for request in harness.router.requests:
        assert set(request.headers) == {"Accept", "User-Agent", "Connection", "Content-Type",
                                        "Authorization"}  # fmt: skip
        assert request.headers["User-Agent"] == "python-http.client"


def test_nothing_of_the_conversation_is_logged_or_kept(caplog):
    caplog.set_level(logging.DEBUG)
    harness = conversation(Harness())
    for secret in (Q1, Q2, Q3, "Is my ferritin low?", CONVERSATION):
        assert secret not in caplog.text
    # The service keeps no conversation state: no cache, no history, only its signer and config.
    # `listed_terms` (EXT-18) is the dashboard's callable for the medicines list, not a turn's.
    state = {k for k in vars(harness.service) if not k.startswith("__")}
    assert state == {"client", "searcher", "abstracts", "items", "enabled", "models", "prompt",
                     "signer", "_now", "listed_terms"}  # fmt: skip
    assert CONVERSATION not in repr(vars(harness.service))


def test_phase_a_opens_no_local_database(monkeypatch):
    """HC6: no `phi_local` connection (PostgreSQL or SQLite) during a whole conversation."""
    opened = []

    def refuse(*args, **kwargs):
        opened.append(args)
        raise AssertionError("the chat must not open a local database")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    try:
        import psycopg

        monkeypatch.setattr(psycopg, "connect", refuse)
        monkeypatch.setattr(psycopg.Connection, "connect", classmethod(refuse))
    except ImportError:  # pragma: no cover - psycopg is in uv.lock
        pass
    conversation(Harness())
    assert opened == []


def test_chat_module_imports_only_the_research_layer():
    tree = ast.parse((REPO_ROOT / "src/api/research/chat.py").read_text("utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                # Relative to api.research (CR-FIX-1): "." is the package, ".." is api.
                package = "api" if node.level > 1 else "api.research"
                module = f"{package}.{module}" if module else package
            imported.add(module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    internal = {name for name in imported if name.startswith("api")}
    assert internal == {"api.research", "api.research.ask"}


def test_importing_the_chat_reaches_no_clinical_profile_or_sync_module():
    """The whole import graph, in a fresh interpreter, stays inside `api.research`."""
    code = (
        "import sys, json; import api.research.chat; "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith(('api', 'psycopg')))))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'src')!r}); "
         + code],
        capture_output=True, text=True, timeout=120, check=True,
    )  # fmt: skip
    modules = json.loads(result.stdout)
    assert "api.research.chat" in modules
    assert all(m == "api" or m.startswith("api.research") for m in modules if m.startswith("api"))
    for prefix in FORBIDDEN_PREFIXES:
        assert not [m for m in modules if m == prefix or m.startswith(prefix + ".")], prefix


@pytest.mark.parametrize("field", ["owner_data"])
def test_owner_data_cannot_enter_phase_a(field):
    harness = Harness()
    for value in ({"preview_sha256": "0" * 64, "result_ids": []}, [], "x", 0, False):
        body = harness.body(Q1)
        body[field] = value
        with pytest.raises(chat.ChatError) as caught:
            harness.service.chat(body)
        assert caught.value.status == 403 and caught.value.code == "owner_data_off"
    assert harness.router.requests == []
    # The answer data never has a field for owner data.
    harness.ask(Q1)
    answer = harness.router.by_name("chat_answer")[-1]
    assert set(data_block(answer)) == {"question", "earlier_turns", "papers"}
