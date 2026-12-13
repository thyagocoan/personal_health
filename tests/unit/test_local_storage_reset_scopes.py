"""`scripts.local_storage reset --only` for the record extension and planning scopes (EXT-27).

No Docker, no database and no network: the connection and the maintenance calls are replaced
by fakes that record the scopes the command chose. The end-to-end reset is covered by
tests/integration/localdb/test_maintenance.py.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

CHECKOUT = Path(__file__).resolve().parents[2]
NEW_SCOPES = ("medicines", "journal", "planning")


@pytest.fixture
def tool(monkeypatch):
    # The tools import from the checkout root, as `python -m scripts.<name>` does.
    monkeypatch.syspath_prepend(str(CHECKOUT))
    return importlib.import_module("scripts.local_storage")


class FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.fixture
def chosen(tool, monkeypatch, tmp_path):
    """Run `reset` as a dry run against fakes; returns the scopes each run inventoried."""
    _, maintenance, _ = tool._lib()
    seen: list[set[str]] = []
    config = SimpleNamespace(database="phi_local", host="127.0.0.1", port=5442,
                             data_class="test", app_role="phi_app")  # fmt: skip
    ctx = SimpleNamespace(home=tmp_path / "profile", config=config)
    monkeypatch.setattr(tool, "_context", lambda args, need_docker=True: ctx)
    monkeypatch.setattr(tool, "_app_connect", lambda *_: lambda autocommit: FakeConnection())
    monkeypatch.setattr(tool, "_listening", lambda address, port: False)
    monkeypatch.setattr(tool, "_receiver", lambda home: None)
    monkeypatch.setattr(tool, "_backup_root", lambda ctx, create: tmp_path / "backups")
    monkeypatch.setattr(maintenance, "check_identity_present", lambda conn, data_class: None)
    monkeypatch.setattr(maintenance, "egress_titles", lambda conn: (0, 0))
    monkeypatch.setattr(maintenance, "list_backups", lambda root: [])
    monkeypatch.setattr(maintenance, "application_sessions", lambda conn, role: 0)

    def inventory(conn, scopes):
        seen.append(set(scopes))
        return [
            maintenance.ScopeSize(scope, len(maintenance.RESET_SCOPES[scope]), 0, 0)
            for scope in maintenance.RESET_SCOPES
            if scope in scopes
        ]

    monkeypatch.setattr(maintenance, "reset_inventory", inventory)
    return seen


def test_every_only_choice_is_a_closed_reset_scope_with_a_label(tool):
    _, maintenance, _ = tool._lib()
    assert tool.RESET_ONLY == ("apple", "clinical", *NEW_SCOPES)
    for scope in tool.RESET_ONLY:
        assert maintenance.RESET_SCOPES[scope] and maintenance.RESET_LABELS[scope]
    assert set(tool.ENTERED_SCOPES) == set(NEW_SCOPES)


@pytest.mark.parametrize("scope", NEW_SCOPES)
def test_only_clears_one_new_scope_and_names_it(tool, chosen, scope, capsys, tmp_path):
    _, maintenance, _ = tool._lib()
    code = tool.main(["--home", str(tmp_path / "profile"), "reset", "--only", scope])
    out = capsys.readouterr().out
    assert code == tool.EXIT_OK
    assert chosen == [{scope}]
    assert f"  {maintenance.RESET_LABELS[scope]}: " in out
    assert "Dry run: nothing was changed." in out
    kept = [label for name, label in tool.ENTERED_SCOPES.items() if name != scope]
    assert f"Kept: {', '.join(kept)} (use --only to clear one)." in out


def test_the_default_reset_keeps_what_the_owner_entered(tool, chosen, capsys, tmp_path):
    for extra in ((), ("--include-profile",)):
        tool.main(["--home", str(tmp_path / "profile"), "reset", *extra])
        out = capsys.readouterr().out
        assert (
            "Kept: medicines and supplements, journal notes, nutrition planning "
            "(use --only to clear one)." in out
        )
    assert chosen == [{"apple", "clinical"}, {"apple", "clinical", "profile"}]


@pytest.mark.parametrize("arguments", [("--only", "profile"), ("--only", "everything")])
def test_other_only_values_are_refused_by_the_parser(tool, arguments, tmp_path, capsys):
    with pytest.raises(SystemExit) as stopped:
        tool.main(["--home", str(tmp_path / "profile"), "reset", *arguments])
    assert stopped.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_only_a_new_scope_with_include_profile_is_still_refused(tool, chosen, tmp_path, capsys):
    code = tool.main(
        ["--home", str(tmp_path / "profile"), "reset", "--only", "journal", "--include-profile"]
    )
    assert code != tool.EXIT_OK and chosen == []
    assert "Use --include-profile without --only." in capsys.readouterr().err
