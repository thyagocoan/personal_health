"""CONT-18-FIX-E: System page (system_ui.js) follow-ups, checked without a browser.

* a one-shot service (``init``, marked ``one_shot`` by the overview) reads "Finished" once it
  has run, with its finish time, and its old heartbeat is never shown as stale;
* backup sets show their kind in plain words and their size in human units, and a set without
  either shows nothing extra;
* the ``recovery_reset`` outcome code (recovery_admin.CANCEL_CODE) has plain wording;
* POST sharing/stop answering 503 ``stop_not_saved`` has its own wording;
* SYSTEM-TABS: eleven tabs with the Blood panels markup, every section in its tab with its id
  kept, and every in-page link naming an element of the page.

Synthetic values only; the script's own functions run under Node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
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


# --------------------------------------------------------------------------- SYSTEM-TABS

PAGE = (ROOT / "src" / "api" / "system_ui.html").read_text(encoding="utf-8")
# Tab name -> the sections it holds, in page order. The name is also its first section's id.
TAB_SECTIONS = {
    "overview": ["overview"],
    "setup": ["setup-none", "setup"],
    "migration": ["migration-none", "migration"],
    "services": ["services"],
    "jobs": ["jobs"],
    "backups": ["backups"],
    "storage": ["storage"],
    "keys": ["keys", "spend"],
    "askme": ["askme", "sharing"],
    "receiver": ["receiver"],
    "updates": ["updates"],
}
TAB_LABELS = ["Overview", "Set-up", "Data move", "Services", "Jobs", "Backups", "Storage",
              "Keys and spend", "Ask me and sharing", "Receiver", "Updates"]  # fmt: skip


class _Tree(HTMLParser):
    """Each element with an id: its attributes, its ancestors' ids and its own text."""

    VOID = frozenset({"meta", "link", "input", "br", "img", "hr", "source"})

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, str | None]] = []
        self.nodes: dict[str, dict] = {}
        self.order: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        node_id = values.get("id")
        if node_id:
            ancestors = [i for _, i in self.stack if i]
            self.nodes[node_id] = {"tag": tag, "attrs": values, "ancestors": ancestors, "text": ""}
            self.order.append(node_id)
        if tag not in self.VOID:
            self.stack.append((tag, node_id))

    def handle_endtag(self, tag):
        while self.stack:
            open_tag, _ = self.stack.pop()
            if open_tag == tag:
                break

    def handle_data(self, data):
        for _, node_id in self.stack:
            if node_id:
                self.nodes[node_id]["text"] += data


def _tree() -> _Tree:
    tree = _Tree()
    tree.feed(PAGE)
    return tree


def test_tabs_follow_the_blood_panels_pattern():
    tree = _tree()
    tabs = [i for i in tree.order if tree.nodes[i]["attrs"].get("role") == "tab"]
    assert tabs == [f"tab-{name}" for name in TAB_SECTIONS]
    assert "sys-tabs" in tree.nodes[tabs[0]]["ancestors"]
    assert tree.nodes["sys-tabs"]["attrs"]["role"] == "tablist"
    assert tree.nodes["sys-tabs"]["attrs"]["aria-label"] == "System"
    assert [tree.nodes[t]["text"].strip() for t in tabs] == TAB_LABELS
    for index, (name, tab) in enumerate(zip(TAB_SECTIONS, tabs, strict=True)):
        attrs = tree.nodes[tab]["attrs"]
        panel = tree.nodes[f"panel-{name}"]["attrs"]
        assert tree.nodes[tab]["tag"] == "button" and attrs["type"] == "button"
        assert attrs["aria-controls"] == f"panel-{name}"
        assert panel["role"] == "tabpanel" and panel["aria-labelledby"] == tab
        assert panel["tabindex"] == "0"
        # Overview is chosen first; the others are out of the Tab order and hidden.
        assert attrs["aria-selected"] == ("true" if index == 0 else "false")
        assert ("tabindex" in attrs) == (index > 0) and ("hidden" in panel) == (index > 0)
    # Tabs and panels stay hidden until the first status has loaded.
    assert "hidden" in tree.nodes["sys-tabs-area"]["attrs"]
    assert "sys-tabs-area" in tree.nodes["sys-tabs"]["ancestors"]


def test_every_section_keeps_its_id_and_sits_in_its_tab():
    tree = _tree()
    sections = [i for i in tree.order if tree.nodes[i]["tag"] == "section"]
    assert sections == [s for group in TAB_SECTIONS.values() for s in group]
    for name, group in TAB_SECTIONS.items():
        for section in group:
            assert f"panel-{name}" in tree.nodes[section]["ancestors"], section
            heading = tree.nodes[section]["attrs"]["aria-labelledby"]
            assert tree.nodes[heading]["tag"] == "h2"
            assert section in tree.nodes[heading]["ancestors"]
    # Ids the tests and the script use stay where they were.
    for node_id, tab in [("banners", "overview"), ("setup-steps", "setup"), ("migration-body", "migration"),
                         ("migration-warnings", "migration"), ("services-list", "services"),
                         ("jobs-body", "jobs"), ("backups-body", "backups"), ("storage-body", "storage"),
                         ("keys-list", "keys"), ("caps-form", "keys"), ("velocity-form", "keys"),
                         ("askme-switches", "askme"), ("sharing-stop", "askme"), ("sharing-resume", "askme"),
                         ("receiver-body", "receiver"), ("token-box", "receiver"),
                         ("updates-body", "updates")]:  # fmt: skip
        assert f"panel-{tab}" in tree.nodes[node_id]["ancestors"], node_id
    # Status lines stay above the tabs, so they are seen from every tab.
    for node_id in ("page-status", "page-error", "page-retry", "refresh-note", "announce"):
        assert not any(a.startswith("panel-") for a in tree.nodes[node_id]["ancestors"]), node_id
    # The old "On this page" links are replaced by the tabs.
    assert 'id="jump' not in PAGE and 'byId("jump' not in SCRIPT


def test_the_script_knows_the_same_tabs_and_handles_the_keys():
    names = SCRIPT[SCRIPT.index("const tabNames = [") :].split("\n", 1)[0]
    assert names == "const tabNames = [" + ", ".join(f'"{n}"' for n in TAB_SECTIONS) + "]"
    keys = SCRIPT[SCRIPT.index('byId("sys-tabs").addEventListener("keydown"') :]
    keys = keys[: keys.index("\n})\n")]
    for key in ("ArrowRight", "ArrowLeft", "Home", "End"):
        assert f'event.key === "{key}"' in keys
    assert 'history.pushState(null, "", "#" + entry.hash)' in SCRIPT
    assert 'window.addEventListener("popstate"' in SCRIPT
    assert 'window.addEventListener("hashchange"' in SCRIPT
    # textContent only, and no browser storage.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "localStorage",
                   "sessionStorage", "indexedDB", "document.cookie"):  # fmt: skip
        assert banned not in SCRIPT, banned


def test_every_in_page_link_names_an_element_of_the_page():
    tree = _tree()
    # Ids the script builds: the recovery key card heading, and "job-" + kind for job cards.
    built = {"recovery-card-title", "job-"}
    assert 'heading.id = "recovery-card-title"' in SCRIPT
    assert 'heading.id = "job-" + job.kind.replace(".", "-")' in SCRIPT
    assert '"#job-" + model.kind.replace(".", "-")' in SCRIPT
    targets = set(re.findall(r'"#([a-z][a-z0-9-]*)"', SCRIPT))
    targets |= set(re.findall(r'href="#([a-z][a-z0-9-]*)"', PAGE))
    targets -= {"health-content"}  # the skip link
    assert targets, "no in-page links found"
    missing = sorted(t for t in targets if t not in tree.nodes and t not in built)
    assert missing == []
    for name in TAB_SECTIONS:  # each tab's address is also its first section
        assert tree.nodes[name]["tag"] == "section"


# --------------------------------------------------------------------------- SYSTEM-TABS round 2


def test_overview_raises_every_backups_reason_code_and_a_pending_recovery_key():
    alerts = _function("overviewAlerts")
    # M1: all codes, the general sentence with the code when unknown; age and disk codes are left
    # out only when the computed line for the same thing was raised.
    assert "for (const value of list(backups.reason_codes).map(code)) {" in alerts
    assert ('if (!value || (value === "backup_stale" && old) || '
            '(value === "disk_low" && lowBackupDisk)) continue') in alerts  # fmt: skip
    assert ('add("backup-code:" + value, known || general + " (" + value + ")", "#backups", '
            '"Go to Backups")') in alerts  # fmt: skip
    assert "reasonTexts.has(value)" not in alerts
    # L1
    assert ('if (recovery.pending === true) add("recovery-pending", "A new recovery key is pending '
            'until confirmed. A pending key is dropped after 24 hours.", "#recovery-card-title", '
            '"Go to the recovery key under Backups")') in alerts  # fmt: skip


def test_overview_links_are_keyed_by_target_and_condition_and_the_count_skips_notices():
    render = _function("renderOverview")
    # L2: a link keeps focus when its words change; the summary is redrawn at most hourly
    # (and while the newest backup's age is shown in minutes).
    assert '"overview:" + alert.href + ":" + alert.category' in render
    assert '"overview:" + alert.text' not in SCRIPT
    assert "now: Math.floor(serverNow() / 3600000)," in render
    # L3: the notice is marked and the count is of warnings only.
    assert 'box.dataset.notice = "true"' in _function("replacedBanner")
    assert ('byId("banners").querySelectorAll(":scope > :not([data-notice])").length'
            ) in render  # fmt: skip
    assert "showTabCount(alerts.length + banners)" in render


def test_link_texts_name_the_tab_they_open():
    # L4
    assert '["openrouter_keys", ["#keys", "Go to Keys and spend"]],' in SCRIPT
    assert '["spend_caps", ["#spend", "Go to Spend, on the Keys and spend tab"]],' in SCRIPT
    assert '"Go to Ask me sending limits, on the Keys and spend tab"' in SCRIPT
    assert '"Go to OpenRouter keys"' not in SCRIPT and '"Go to Spend"' not in SCRIPT


def test_pause_and_resume_uploads_are_on_the_receiver_tab_with_the_services_handler():
    receiver = _function("renderReceiver")
    # M2: the same rules and handler as the receiver's Services card.
    assert 'for (const action of ["pause_uploads", "resume_uploads"]) {' in receiver
    assert 'if (action === "pause_uploads" && service.uploads_paused === true) continue' in receiver
    assert (
        'if (action === "resume_uploads" && service.uploads_paused !== true) continue' in receiver
    )
    assert (
        'control.addEventListener("click", () => serviceAction(service, action, control))'
        in receiver
    )
    assert '"Receiver service: " + serviceStatus.text' in receiver
    assert 'commandBucket("service:receiver", service.last_command)' in receiver
    build = _function("buildService")
    assert 'if (action === "pause_uploads" && service.uploads_paused === true) continue' in build
    # A refused command is shown on both.
    sender = _function("sendServiceCommand")
    assert "renderServices()" in sender and "renderReceiver()" in sender


def test_focus_after_the_last_step_goes_to_the_set_up_heading():
    # L6: dialogs fall back to the first heading shown on the tab; focusStep to "Set-up".
    close = _function("closeDialog")
    assert 'tabs.find((item) => !item.panel.hidden)?.panel.querySelectorAll("h2")' in close
    step = _function("focusStep")
    assert 'const done = byId("setup-none-title")' in step
    assert 'if (hadFocus) byId("setup-none-title").focus()' in _function("renderSetup")


# --------------------------------------------------------------------------- SYSTEM-LIVE

LIVE_CASES = """
let fakeNow = Date.parse("2026-12-12T09:00:00Z")
Date.now = () => fakeNow
function liveNow() { return fakeNow }
const fmt = (o) => new Intl.DateTimeFormat("en-AU", { ...o, timeZone: "UTC" })
const makeFormat = fmt
const dateOnly = fmt({ dateStyle: "medium" })
const dateTime = fmt({ dateStyle: "medium", timeStyle: "short" })
const ago = (s) => new Date(fakeNow - s * 1000).toISOString()
const out = {}
// (a) first step, a done/total pair: the rate since the start, then three more steps alike.
const windows = { id: 1, started_at: ago(600), progress: { step: 0, steps: 4, counts: { windows_done: 10, windows_total: 40 } } }
out.firstStep = finishEstimate({ kind: "research.daily" }, windows)
// (a) a later step: the rate this page saw (10 a second over 20 s), the earlier steps' average.
const later = { id: 2, started_at: ago(610), progress: { step: 2, steps: 4, counts: { bytes_done: 100, bytes_total: 1000, files_done: 1, files_total: 9 } } }
noteProgress(later)
fakeNow += 20000
later.progress = { ...later.progress, counts: { ...later.progress.counts, bytes_done: 300 } }
noteProgress(later)
out.laterStep = finishEstimate({ kind: "x.y" }, later)
// Without samples a later step has no rate yet: (b) the median, then the median passed.
const noSample = { id: 3, started_at: ago(600), progress: { step: 1, steps: 4, counts: { files_done: 2, files_total: 9 } } }
out.median = finishEstimate({ median_seconds: 3600, median_runs: 3, last_run: {} }, noSample)
out.medianPassed = finishEstimate({ median_seconds: 300, median_runs: 1, last_run: {} }, noSample)
// (c) the first run, or earlier runs that never finished.
const plain = { id: 4, started_at: ago(60), progress: { step: 0, steps: 4, counts: { requests: 5 } } }
out.first = finishEstimate({ median_seconds: null, median_runs: 0, last_run: null }, plain)
out.unknown = finishEstimate({ median_seconds: null, median_runs: 0, last_run: { state: "failed_internal" } }, plain)
out.texts = [out.firstStep, out.median, out.medianPassed, out.first, out.unknown, { method: "median", seconds: 45, runs: 1 }, { method: "progress", seconds: 2 * 86400 }].map(estimateTexts)
out.steps = [{ step: 0, steps: 4 }, { step: 3, steps: 4 }, { step: 4, steps: 4 }, { step: 1 }, {}].map(currentStep)
out.pairs = [{ files_done: 2, files_total: 4, bytes_done: 5, bytes_total: 10 }, { a_done: 5, a_total: 0 }, { x_done: 9, x_total: 3 }, null].map(progressPair)
console.log(JSON.stringify(out))
"""


def _live_helpers() -> str:
    blocks = [
        _block("const codePattern = ", "\n"),
        _block("const namePattern = ", "\n"),
        _block("const pairOrder = ", "\n"),
        _block("const rateMinMs = ", "\n"),
        _block("const rateSamples = ", "\n"),
    ]
    names = ("isObject", "object", "list", "count", "code", "instant", "countEntries",
             "progressPair", "currentStep", "noteProgress", "finishEstimate", "spanText",
             "estimateTexts")  # fmt: skip
    return "\n".join(blocks + [_function(name) for name in names])


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_finish_estimates_from_progress_median_and_first_run():
    r = _node(_live_helpers() + LIVE_CASES)
    # 10 of 40 windows in 600 s: 1800 s for this step and 2400 s for each of the 3 after it.
    assert r["firstStep"] == {"method": "progress", "seconds": 1800 + 3 * 2400}
    # 10 bytes a second: 70 s left of this step, 30 s in it so far, so 600 s for the 2 steps
    # before: one more such step of 300 s. Bytes come before files.
    assert r["laterStep"]["method"] == "progress"
    assert abs(r["laterStep"]["seconds"] - (70 + 300)) < 1e-6
    assert r["median"] == {"method": "median", "seconds": 3000, "runs": 3}
    assert r["medianPassed"] == {"method": "median", "seconds": -300, "runs": 1}
    assert r["first"] == {"method": "first"}
    assert r["unknown"] == {"method": "unknown"}
    texts = r["texts"]
    assert texts[0] == ["About 11:30 am, in about 2 h 30 min",
                        "An estimate from the progress so far. It changes as the job goes on."]  # fmt: skip
    assert texts[1] == ["About 9:50 am, in about 50 minutes",
                        "An estimate from the middle time of the last 3 finished runs."]  # fmt: skip
    assert texts[2] == ["Taking longer than estimated",
                        "An estimate from how long the last finished run took."]  # fmt: skip
    assert texts[3] == ["Not known yet: this is the first run", ""]
    assert texts[4] == ["Not known yet: no earlier run of this job finished", ""]
    assert texts[5][0].endswith(", in about less than a minute")
    assert texts[6][0].startswith("About 14 Dec 2026, ")  # another day gives the date
    assert r["steps"] == [
        {"number": 1, "finished": 0, "steps": 4},
        {"number": 4, "finished": 3, "steps": 4},
        {"number": 4, "finished": 4, "steps": 4},
        None,
        None,
    ]
    assert r["pairs"] == [{"base": "bytes", "done": 5, "total": 10}, None,
                          {"base": "x", "done": 3, "total": 3}, None]  # fmt: skip


def test_running_now_is_at_the_top_of_overview_and_in_each_running_job_card():
    assert PAGE.index('id="running-now"') < PAGE.index('id="banners"')
    assert 'id="running-now" hidden' in PAGE
    assert "renderJobs()\n  renderRunning()\n" in _function("render")
    draw = _function("drawRun")
    assert "liveModel(job, { ...active, ...run })" in draw and "liveFacts(model)" in draw
    assert "renderRunning()" in draw
    # Research counts in the owner's words; a count not reported is said so, never zero.
    counts = _block('  ["research.daily", [\n', "\n  ]],\n")
    labels = re.findall(r'\["(\w+)", "([^"]+)"\]', counts)
    assert labels == [("requests", "Requests"), ("fetched", "Downloaded"),
                      ("new_items", "New papers"), ("chunks_written", "Chunks"),
                      ("vectors_upserted", "Vectorised"), ("summaries_written", "Summaries"),
                      ("sources_ok", "Sources OK"), ("sources_failed", "Sources failed")]  # fmt: skip
    assert '[label, text ?? missing("Not reported yet")]' in _function("liveFacts")
    # Every research.daily phase code has words.
    from api.platform import research_jobs

    for phase in research_jobs.DAILY_STEP:
        assert f'  ["{phase}", ' in SCRIPT, phase
    # Polling: the overview every 4 s while a job runs, each run every 2 s, never while hidden.
    assert "const overviewBusyMs = 4000" in SCRIPT and "const runPollMs = 2000" in SCRIPT
    assert "if (isObject(job.active_run)) return true" in _function("busy")
    assert "if (document.hidden) return" in _function("loadOverview")
    assert "if (document.hidden) return" in _function("pollRun")


def test_run_dialog_limits_are_optional_and_sent_only_when_filled():
    assert '["max_new_items", "Most new papers this run"],' in SCRIPT
    assert '["max_vectorise", "Most text chunks to vectorise this run"],' in SCRIPT
    # RESEARCH-BATCH-2 added max_enrich to the optional limits.
    assert (
        'const optionalParams = new Set(["max_new_items", "max_vectorise", "max_enrich"])'
        in SCRIPT
    )
    fields = _function("paramFields")
    assert 'value: optional ? "" : fallback, optional' in fields
    submit = SCRIPT[SCRIPT.index('byId("run-form").addEventListener("submit"') :]
    submit = submit[: submit.index("\n})\n")]
    # A blank limit is skipped before anything is added to params.
    blank = submit.index('field.optional && input.value.trim() === ""')
    assert submit.index("continue", blank) < submit.index("params[field.name] = number")
    assert 'error?.status === 422 && error.code === "invalid_params" && limits.length' in submit
    assert 'setText(byId("run-error"), runLimitsRefused)' in submit
    assert SCRIPT.count("const runLimitsRefused = ") == 1
    # Running now shows a cap beside its count only when the run was started with one.
    assert '["max_new_items", "new_items", "Papers this run"],' in SCRIPT
    assert '["max_vectorise", "vectors_upserted", "Chunks vectorised this run"],' in SCRIPT
    model = _function("liveModel")
    assert ".filter(([param]) => count(params[param]) !== null)" in model
    assert '" of " + numberFormat.format(params[param])' in model
