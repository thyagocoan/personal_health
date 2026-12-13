"""CONT-18-FIX-E: System page (system_ui.js) follow-ups, checked without a browser.

* a one-shot service (``init``, marked ``one_shot`` by the overview) reads "Finished" once it
  has run, with its finish time, and its old heartbeat is never shown as stale;
* backup sets show their kind in plain words and their size in human units, and a set without
  either shows nothing extra;
* the ``recovery_reset`` outcome code (recovery_admin.CANCEL_CODE) has plain wording;
* POST sharing/stop answering 503 ``stop_not_saved`` has its own wording.

Synthetic values only; the script's own functions run under Node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = (ROOT / "src" / "api" / "system_ui.js").read_text(encoding="utf-8")

RECOVERY_RESET_TEXT = (
    "Cancelled because the recovery key was reset. Start again if you still need it."
)
STOP_NOT_SAVED_TEXT = (
    "Sharing is stopped for now, but the stop could not be saved, so it ends when the dashboard "
    "restarts, which can happen after an update or a crash. Try again in a moment. If this keeps "
    "happening, the database that keeps the stop is not available."
)


# The last two init cases: a build that did not drop the stale state for one-shots yet.
SERVICE_CASES = """
const cases = [
  {name: 'init', one_shot: true, state: 'ok', reason_codes: []},
  {name: 'init', state: 'stale', reason_codes: ['heartbeat_stale']},
  {name: 'init', one_shot: true, state: 'degraded', reason_codes: ['store_key_missing']},
  {name: 'init', one_shot: true, state: 'not_reporting', reason_codes: []},
  {name: 'health-worker', state: 'stale', reason_codes: ['heartbeat_stale']},
  {name: 'dashboard', state: 'ok'},
]
console.log(JSON.stringify(cases.map((s) => [serviceState(s), serviceReasons(s)])))
"""
SET_CASES = """
const sets = [
  {id: 'newest', kind: 'scheduled', bytes: 1234567890},
  {id: 'newest', kind: 'manual', bytes: 52400000},
  {id: 'newest', kind: 'pre-migration', bytes: 999},
  {id: 'newest', kind: 'pre-update', bytes: 4500},
  {id: 'newest', kind: 'reset', bytes: null},
  {id: 'newest', kind: null, bytes: null},
  {id: 'newest', kind: 'unheard-of', bytes: -5},
  {id: 'newest'},
  null,
  undefined,
]
console.log(JSON.stringify(sets.map(setDetails)))
"""


def _function(name: str) -> str:
    start = SCRIPT.index("function " + name + "(")
    return SCRIPT[start : SCRIPT.index("\n}\n", start) + 3]


def _block(head: str, end: str = "\n])\n") -> str:
    start = SCRIPT.index(head)
    return SCRIPT[start : SCRIPT.index(end, start) + len(end)]


def _node(source: str) -> object:
    done = subprocess.run(
        ["node", "-e", source], capture_output=True, encoding="utf-8", timeout=30, check=True
    )
    return json.loads(done.stdout)


def _helpers() -> str:
    return "\n".join(
        [
            "const numberFormat = new Intl.NumberFormat('en-GB')",
            _block("const serviceStates = new Map(["),
            _block("const setKindTexts = new Map(["),
            _block("const byteUnits = ", "\n"),
            _block("const byteFormats = ", "\n"),
        ]
        + [
            _function(name)
            for name in (
                "isObject", "list", "count", "formatBytes", "setDetails", "oneShot",
                "oneShotFinished", "serviceReasons", "serviceState",
            )
        ]
    )  # fmt: skip


def test_recovery_reset_has_plain_wording_in_both_code_maps():
    from api.platform import recovery_admin

    assert recovery_admin.CANCEL_CODE == "recovery_reset"
    line = f'  ["recovery_reset", "{RECOVERY_RESET_TEXT}"],'
    recovery_codes = _block("const recoveryCodes = [", "\n]\n")
    assert line in recovery_codes
    # The list feeds both maps, so a rejected command and a run code read the same.
    feed = SCRIPT[SCRIPT.index("for (const [key, text] of recoveryCodes)") :]
    assert "requestTexts.set(key, text)" in feed
    assert "runCodeTexts.set(key, text)" in feed


def test_stop_not_saved_has_its_own_wording_and_other_errors_keep_the_fallback():
    assert f'const sharingStopNotSaved = "{STOP_NOT_SAVED_TEXT}"' in SCRIPT
    start = SCRIPT.index('byId("sharing-stop").addEventListener("click"')
    handler = SCRIPT[start : SCRIPT.index("\n})\n", start)]
    assert 'error?.status === 503 && error.code === "stop_not_saved"' in handler
    assert 'setText(byId("sharing-error"), sharingStopNotSaved)' in handler
    assert ('showError(byId("sharing-error"), error, "Sharing could not be stopped from here. '
            'Try again in a moment.")') in handler  # fmt: skip


def test_set_kinds_cover_every_kind_the_backup_jobs_write():
    from api.platform import backup_jobs

    kinds = _block("const setKindTexts = new Map([")
    for kind in backup_jobs.SET_KINDS:
        assert f'["{kind}", ' in kinds, kind


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_one_shot_services_read_finished_and_never_stale():
    probe = _helpers() + SERVICE_CASES
    assert _node(probe) == [
        [["Finished", "ok"], []],
        [["Finished", "ok"], []],
        [["Needs attention", "attention"], ["store_key_missing"]],
        [["Not reporting", "off"], []],
        [["Not heard from in the last minute", "attention"], ["heartbeat_stale"]],
        [["Running", "ok"], []],
    ]
    build = _function("buildService")
    assert 'rows.push([oneShot(service) ? "Started" : "Since", ' in build
    assert ('if (service.one_shot === true && service.state !== "not_reporting") '
            'rows.push(["Finished", timeNode(service.finished_at) ?? missing("Not recorded")])'
            ) in build  # fmt: skip
    assert "codeList(serviceReasons(service), reasonTexts)" in build


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_backup_set_kind_and_size_in_plain_words_and_nothing_when_missing():
    probe = _helpers() + SET_CASES
    assert _node(probe) == [
        ["scheduled", "1.2 GB"],
        ["made by hand", "52.4 MB"],
        ["made before a database update", "999 bytes"],
        ["made before an update", "4.5 kB"],
        ["made before a data reset"],
        [],
        [],
        [],
        [],
        [],
    ]
    # The Backups card adds them to the newest backup's row; the restore list uses them too.
    assert 'if (details.length) value.append(" · " + details.join(" · "))' in SCRIPT
    assert "bits.push(...setDetails(set))" in _function("openRestoreDialog")
