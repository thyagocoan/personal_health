"""ASKME-12: the Ask me page (askme_ui.html, askme_ui.js, askme_ui.css) on the owner app.

Modelled on ``tests/unit/test_panels_page.py``. Checked without a browser:

* the owner app serves the three files with the dashboard headers and CSP, on SQLite too, and
  every ``/v1/askme/*`` route there answers 503 ``askme_requires_postgresql``; the receiver
  serves none of them;
* the page and script build text only (no HTML sinks, no ``eval``) and use no browser storage
  (ADR-022: no owner data in browser storage), and load nothing off this origin;
* the page's own copies of the signed texts are word for word those in ``api.askme.texts``,
  including the consent texts whose version it sends, and the System page's copy of the
  global consent dialog is the same;
* missing values, a recorded zero and an out-of-range position render differently, and AI
  answers carry the AI label;
* ASKME-11: **Ask me** follows **Research** in every page's navigation.

Synthetic data only; no network beyond the ephemeral loopback port.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn
from fastapi.testclient import TestClient

from api.askme import context as askme_context
from api.askme import texts
from api.local_sync import DEFAULT_CSP, create_app, create_profile
from api.research import ask

ROOT = Path(__file__).resolve().parents[3]
UI = ROOT / "src" / "api"
PAGE = (UI / "askme_ui.html").read_text(encoding="utf-8")
SCRIPT = (UI / "askme_ui.js").read_text(encoding="utf-8")
STYLE = (UI / "askme_ui.css").read_text(encoding="utf-8")
SYSTEM_SCRIPT = (UI / "system_ui.js").read_text(encoding="utf-8")
NAV_PAGES = sorted(
    path.name
    for path in UI.glob("*.html")
    if 'class="health-category-links"' in path.read_text(encoding="utf-8")
)


@pytest.fixture
def owner_app(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    return create_app(home, config, owner=True)


@contextmanager
def _serve(app):
    """The app on an ephemeral loopback port, shut down afterwards."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error",
                                               lifespan="off"))  # fmt: skip
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(timeout=15)


def _js_object(source: str, name: str) -> dict[str, str]:
    """The string members of `const <name> = Object.freeze({...})` in the page script."""
    start = source.index(f"const {name} = Object.freeze({{")
    end = source.index("\n})\n", start)
    found = {}
    pattern = r'^\s*(\w+): ("(?:[^"\\]|\\.)*"),?\s*$'
    for match in re.finditer(pattern, source[start:end], re.MULTILINE):
        found[match.group(1)] = json.loads(match.group(2))
    return found


def _js_const(source: str, name: str) -> str:
    match = re.search(rf'^const {name} = ("(?:[^"\\]|\\.)*")\s*$', source, re.MULTILINE)
    assert match, name
    return json.loads(match.group(1))


# --------------------------------------------------------------------------- serving


def test_the_page_files_are_served_with_the_dashboard_headers_on_sqlite(owner_app):
    with _serve(owner_app) as port:
        for path, media in (("/askme", "text/html"), ("/askme.js", "text/javascript"),
                            ("/askme.css", "text/css")):  # fmt: skip
            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                assert response.headers.get_content_type() == media, path
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers.get_all("Content-Security-Policy") == [DEFAULT_CSP]
                assert response.read()
        # Without PostgreSQL every Ask me route answers the fixed 503, with no store read.
        for path in ("/v1/askme/status", "/v1/askme/conversations", "/v1/askme/shares?days=1"):
            with pytest.raises(HTTPError) as refused:
                urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
            assert refused.value.code == 503, path
            assert json.loads(refused.value.read()) == {"askme": "askme_requires_postgresql"}
        origin = f"http://127.0.0.1:{port}"
        post = Request(f"{origin}/v1/askme/conversations", data=b"{}", method="POST",
                       headers={"Content-Type": "application/json", "Origin": origin})  # fmt: skip
        with pytest.raises(HTTPError) as refused:
            urlopen(post, timeout=5)
        assert refused.value.code in {403, 503}


def test_the_receiver_serves_no_ask_me_file_or_route(tmp_path):
    home = tmp_path / "sync"
    receiver = create_app(home, create_profile(home, "127.0.0.1/32", 8743))
    with TestClient(receiver, client=("127.0.0.1", 50000), base_url="http://127.0.0.1") as client:
        for path in ("/askme", "/askme.js", "/askme.css", "/v1/askme/status"):
            assert client.get(path).status_code == 404, path


# --------------------------------------------------------------------------- safety of the page


def test_the_script_parses():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    completed = subprocess.run([node, "--check", str(UI / "askme_ui.js")], capture_output=True,
                               text=True, timeout=60, check=False)  # fmt: skip
    assert completed.returncode == 0, completed.stderr


def test_text_only_no_storage_and_nothing_off_this_origin():
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "new Function", "DOMParser", "createContextualFragment"):  # fmt: skip
        assert sink not in SCRIPT, sink
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.",
                "serviceWorker"):  # fmt: skip
        assert api not in SCRIPT, api
    # Remote scripts, styles, images and fonts: none. Links to papers go through safeUrl.
    for source in (PAGE, STYLE):
        assert not re.search(r"""(?:src|href)\s*=\s*["']?https?:""", source), "remote asset"
        assert "url(http" not in source.replace(" ", "")
        assert "@import" not in source
    assert "<img" not in PAGE and 'createElement("img")' not in SCRIPT
    assert re.search(r"function safeUrl\(", SCRIPT)
    # Model text reaches the page through textContent (setText / element) only.
    assert "textContent" in SCRIPT
    # The page announces a new turn to screen readers through a polite status region.
    assert '<p class="visually-hidden" id="announce" role="status"></p>' in PAGE


def test_missing_zero_and_out_of_range_look_different():
    """CLAUDE.md health rule: missing, zero and out-of-range values must look different."""
    assert re.search(r"^const missingValue = /\^\(no data\|withheld on this PC\|not saved\)\$/i$",
                     SCRIPT, re.MULTILINE)  # fmt: skip
    # A zero is shown as its number, never matched as missing.
    pattern = re.compile(r"^(no data|withheld on this PC|not saved)$", re.IGNORECASE)
    for zero in ("0", "0.0", "0 ng/mL"):
        assert not pattern.match(zero)
    # HS-BATCH-3 minor 8: the context's `not saved` (askme/context.py NOT_SAVED) is muted too.
    assert pattern.match(askme_context.NOT_SAVED)
    assert ".askme-page .missing { color: var(--text-muted); font-style: italic; }" in STYLE
    # Out of the printed range: a shape and words, not colour alone.
    assert 'element("span", "position-outside")' in SCRIPT
    assert 'element("span", "outside-mark", "◇")' in SCRIPT
    assert re.search(r"\.outside-mark\s*\{", STYLE)


def test_ai_answers_are_labelled_and_the_footer_keeps_flags_to_the_report():
    page = _js_object(SCRIPT, "texts")
    for key in ("askmeLabel", "askmeLabelOne", "askmeLabelRecordsOnly", "answerLabel",
                "answerLabelOne"):  # fmt: skip
        assert page[key].startswith(("AI-written answer", "AI-drafted answer")), key
        assert "Not checked by a person. Not advice." in page[key], key
    assert page["footer"] == texts.FOOTER_LINE
    assert "Ranges and flags come only from your own reports" in page["footer"]
    assert "say when a test is due" in page["pageNotice"]


# --------------------------------------------------------------------------- signed texts


PAIRS = {
    "pageNotice": texts.PAGE_NOTICE,
    "ownDataConsent": texts.OWN_DATA_CONSENT,
    "footer": texts.FOOTER_LINE,
    "diagnosis": texts.ASKME_DIAGNOSIS_TEXT,
    "decision": texts.ASKME_DECISION_TEXT,
    "offPersonal": texts.OFF_PERSONAL_TEXT,
    "noRecords": texts.NO_RECORDS_TEXT,
    "offRange": texts.OFF_RANGE_TEXT,
    "researchSeparator": texts.RESEARCH_SEPARATOR,
    "answerWrittenOn": texts.ANSWER_WRITTEN_ON,
    "recordChanged": texts.RECORD_CHANGED,
    "deleteDialog": texts.DELETE_DIALOG,
    "ocrNote": texts.OCR_NOTE,
    "recordsWithheld": texts.RECORDS_WITHHELD,
    "researchWithheld": texts.RESEARCH_WITHHELD,
    "symptom": texts.SYMPTOM_NOTICE,
    "insufficientRecords": texts.ASKME_INSUFFICIENT_OWN_TEXT,
    "insufficientNoRecords": texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT,
    "insufficientOwnNoPapers": texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT,
    "ownDataOnNotice": texts.OWN_DATA_ON_NOTICE,
    "askmeLabel": texts.ASKME_LABEL,
    "askmeLabelOne": texts.ASKME_LABEL_ONE,
    "askmeLabelRecordsOnly": texts.ASKME_LABEL_RECORDS_ONLY,
    "otherPerson": texts.OTHER_PERSON_REASON,
    "medicine": ask.MEDICINE_NOTICE_TEXT,
    "globalTitle": texts.GLOBAL_CONSENT_DIALOG.heading,
    "globalBody": texts.GLOBAL_CONSENT_DIALOG.body,
}


@pytest.mark.parametrize("key", sorted(PAIRS))
def test_the_page_copy_of_each_signed_text_is_word_for_word(key):
    assert _js_object(SCRIPT, "texts").get(key) == PAIRS[key]


def test_the_resume_dialog_and_the_consent_version_match_the_server():
    page = _js_object(SCRIPT, "texts")
    assert f"{page['resumeTitle']} {page['resumeBody']}" == texts.RESUME_SHARING_DIALOG.body
    assert _js_const(SCRIPT, "shownConsentVersion") == texts.GLOBAL_CONSENT_VERSION
    assert texts.global_consent_sha256() == texts.GLOBAL_CONSENT_SHA256
    # The category names (ticks and banner) and their R9 details, in order.
    words = SCRIPT[SCRIPT.index("const categoryWords") : SCRIPT.index("const allCategories")]
    assert re.findall(r'\["(\w+)", "([^"]+)"\]', words) == [
        ("blood_results", "Blood results"),
        ("activity_sleep", "Activity and sleep"),
        ("medicines_notes", "Medicines and notes"),
        ("profile_documents", "Profile and documents"),
    ]
    details = SCRIPT[SCRIPT.index("const categoryDetails") : SCRIPT.index("// Field classes")]
    assert [d for _, d in re.findall(r'\["(\w+)", "([^"]+)"\]', details)] == [
        texts.CATEGORY_DETAILS[name] for name in texts.CATEGORY_NAMES
    ]


def test_the_system_page_shows_the_same_global_consent_text_and_version():
    assert _js_const(SYSTEM_SCRIPT, "askmeConsentVersion") == texts.GLOBAL_CONSENT_VERSION
    assert _js_const(SYSTEM_SCRIPT, "askmeConsentTitle") == texts.GLOBAL_CONSENT_DIALOG.heading
    assert _js_const(SYSTEM_SCRIPT, "askmeConsentBody") == texts.GLOBAL_CONSENT_DIALOG.body
    assert _js_const(SYSTEM_SCRIPT, "askmeConsentDetail") == texts.GLOBAL_CONSENT_DETAIL


def test_the_state_texts_of_section_8_2_are_on_the_page():
    page = _js_object(SCRIPT, "texts")
    assert page["off"] == (
        "Ask me is switched off. Saved conversations can still be read and deleted. Nothing is "
        "sent while it is off. It can be switched on from the System page."
    )
    assert page["noKey"] == "Ask me needs the OpenRouter key for questions on this PC."
    assert page["spend"] == (
        "Ask me spend: today {today}, this month {month}. No app limit; your OpenRouter key "
        "limit applies."
    )
    assert page["storage"] == "Your saved conversations cannot be read right now. Nothing was sent."
    assert page["sharingStopped"] == "Sharing is stopped on this PC."
    assert page["keyRefusedLast"] == (
        "OpenRouter refused the last question: the key's credit or limit was reached. Nothing "
        "more was sent."
    )


# --------------------------------------------------------------------------- HS-BATCH-3 wording

SYSTEM_PAGE = (UI / "system_ui.html").read_text(encoding="utf-8")
RESUME_LABEL = 'To confirm, type "resume sharing"'


def _js_map(source: str, name: str) -> dict[str, str]:
    """The string entries of `const <name> = new Map([...])`."""
    start = source.index(f"const {name} = new Map([")
    end = source.index("\n])\n", start)
    pattern = r'^\s*\["([\w.:-]+)", ("(?:[^"\\]|\\.)*")\],?\s*$'
    found = re.finditer(pattern, source[start:end], re.MULTILINE)
    return {m.group(1): json.loads(m.group(2)) for m in found}


def _js_function(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    return source[start : source.index("\n}\n", start) + 3]


def test_the_ask_me_texts_of_the_health_safety_review_are_in_place():
    page = _js_object(SCRIPT, "texts")
    assert page["stopNotSaved"] == (
        "The stop could not be saved, so it ends when the dashboard restarts. To keep Ask me "
        "from using your health data after that, also switch off Allow Ask me to use your "
        "health data on the System page."
    )
    assert page["resumeTyped"] == RESUME_LABEL
    assert ("from your reports or entered by you; this PC adds no range or flag of its own. "
            "Position places a value against the report's printed range. Apple Health values "
            "are averages or totals worked out on this PC.") in page["recordsUsed"]  # fmt: skip
    assert page["ownDataOffNote"].endswith(
        "personal health details, yours or someone else's; it can miss some."
    )
    assert page["blockedRepeat"] == (
        "A check on this PC stopped a repeat attempt of this question before it was sent. An "
        "earlier attempt reached OpenRouter; what it sent is listed below."
    )
    codes = _js_map(SCRIPT, "codeTexts")
    assert codes["askme_multi_process"] == (
        "Ask me works in one dashboard process only, and more than one is running on this PC. "
        "Restart the dashboard: with Restart beside Dashboard on the System page, or by running "
        ".\\health restart in the project folder."
    )
    assert codes["consent_outdated"] == (
        "The consent text changed since you agreed. Read it and agree again before Ask me uses "
        "your health data."
    )
    assert codes["conversation_changed"] == (
        "This conversation changed while the question was being prepared. Nothing was sent. "
        "Check it and ask again."
    )
    # A code text that says "Nothing was sent." is not given the prefix a second time.
    assert 'say(message.includes("Nothing was sent.") ? message : before + message)' in SCRIPT


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_blocked_retry_names_the_earlier_attempt_only_when_the_receipt_says_sent():
    start = SCRIPT.index("const texts = Object.freeze({")
    block = SCRIPT[start : SCRIPT.index("\n})\n", start) + 4]
    turns = [
        {"state": "failed", "receipt": {"sent": True}},
        {"state": "failed", "receipt": {"sent": False}},
        {"state": "failed", "receipt": {}},
    ]
    show = "[nothingSent(t), blockedWords(t), blockedWords(t, true)]"
    probe = "\n".join(
        [
            block,
            _js_function(SCRIPT, "nothingSent"),
            _js_function(SCRIPT, "blockedWords"),
            f"const turns = {json.dumps(turns)}",
            f"console.log(JSON.stringify(turns.map((t) => {show})))",
        ]
    )
    done = subprocess.run(
        [shutil.which("node"), "-e", probe],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    page = _js_object(SCRIPT, "texts")
    maybe = page["blockedBeforeSend"] + " " + page["mayHaveReached"]
    assert json.loads(done.stdout) == [
        [False, page["blockedRepeat"], page["blockedRepeatAbove"]],
        [True, maybe, maybe],  # not reached: the caller says "Nothing was sent." instead
        [False, maybe, maybe],
    ]
    assert "texts.blockedBeforeSend + (nothingSent(turn)" not in SCRIPT


def test_the_system_page_resume_needs_the_same_typed_words():
    assert f"typed: {{ label: {json.dumps(RESUME_LABEL)}, words: resumeWords }}," in SYSTEM_SCRIPT
    assert 'const resumeWords = "resume sharing"' in SYSTEM_SCRIPT
    post = 'request("/sharing/resume", jsonOptions("POST", { confirm: resumeWords }))'
    assert post in SYSTEM_SCRIPT
    assert '<input type="text" id="confirm-typed"' in SYSTEM_PAGE
    assert '<label for="confirm-typed" id="confirm-typed-label"></label>' in SYSTEM_PAGE
    # The words are checked before the request, and a mismatch sends nothing.
    form = 'byId("confirm-form").addEventListener("submit"'
    submit = SYSTEM_SCRIPT[SYSTEM_SCRIPT.index(form) :]
    submit = submit[: submit.index("\n})\n")]
    assert submit.index("confirming.typed") < submit.index("await confirming.run()")


def test_the_system_page_checks_the_served_consent_version_before_allowing():
    assert 'const askmeStatusPath = "/v1/askme/status"' in SYSTEM_SCRIPT
    check = _js_function(SYSTEM_SCRIPT, "askmeConsentCurrent")
    assert "served !== askmeConsentVersion" in check
    assert ("if (!(await askmeConsentCurrent())) throw Object.assign(new Error(\"Consent text out "
            "of date\"), { code: \"askme_consent_page_outdated\" })") in SYSTEM_SCRIPT  # fmt: skip
    assert _js_map(SYSTEM_SCRIPT, "requestTexts")["askme_consent_page_outdated"] == (
        "Nothing was changed. This page shows an older consent text than the dashboard expects. "
        "Reload the page and read it again."
    )


def test_the_system_page_recovery_and_drill_texts():
    assert "4 weeks" not in SYSTEM_SCRIPT
    assert ("Backups made before then still open only with the old key. Scheduled backups are "
            "removed by retention up to about 5 weeks later; backups made by hand or before an "
            "update stay until you remove them. Keep the old key while any of them "
            "remain.") in SYSTEM_SCRIPT  # fmt: skip
    assert ("After a rotation, older backups still open only with the old key. Keep it while any "
            "of them remain: scheduled ones go up to about 5 weeks later, others only when you "
            "remove them.") in SYSTEM_SCRIPT  # fmt: skip
    reasons = _js_map(SYSTEM_SCRIPT, "reasonTexts")
    assert reasons["drill_not_passed"] == (
        "The last restore drill did not pass. Your data was not changed. Run the restore drill "
        "again under Backups."
    )
    assert reasons["drill_due_after_migration"].startswith(
        "Your data was moved to the new database, so a restore drill runs by itself once the "
        "health worker is running."
    )
    # A step still to do shows its code too, not only a step that did not complete.
    assert 'if (state === "failed" || state === "todo") {' in SYSTEM_SCRIPT


# --------------------------------------------------------------------------- navigation (ASKME-11)


@pytest.mark.parametrize("name", [n for n in NAV_PAGES if n != "askme_ui.html"])
def test_ask_me_follows_research_in_every_navigation(name):
    page = (UI / name).read_text(encoding="utf-8")
    nav = page[page.index('class="health-category-links"') :]
    nav = nav[: nav.index("</nav>")]
    links = re.findall(r'<a href="([^"]+)"', nav)
    assert "/askme" in links, name
    assert links.index("/askme") == links.index("/research") + 1, name


def test_the_ask_me_page_marks_itself_current_after_research():
    nav = PAGE[PAGE.index('class="health-category-links"') :]
    nav = nav[: nav.index("</nav>")]
    assert '<a href="/research">Research</a>\n' in nav
    assert '<a href="/askme" aria-current="page">Ask me</a>' in nav


# --------------------------------------------------------------------------- ASKME-12 QA defect 2


def test_a_saved_turn_makes_the_page_take_the_conversation_revision_again():
    """QA defect 2: the first turn moves the conversation's revision on (the store names the
    conversation), and the turn reply does not carry it, so the page reads the conversation
    again after every turn; a later PATCH then sends the current revision instead of failing
    with 409 revision_conflict. Nothing is retried by itself."""
    refresh = _js_function(SCRIPT, "refreshConversation")
    # One GET of the conversation, taking only its settings: no turn list rebuilt, no focus.
    assert 'request(apiPath + "/conversations/" + encodeURIComponent(conversationId))' in refresh
    assert "normaliseConversation(raw, conversationId)" in refresh
    assert "renderTurns" not in refresh and "focus()" not in refresh
    # Another conversation opened meanwhile, an unreadable one, or an older read changes nothing.
    assert "current?.conversation.id !== conversationId" in refresh
    assert "fresh.revision < known" in refresh
    assert "method" not in refresh  # a read only: nothing is sent again

    send = _js_function(SCRIPT, "sendTurn")
    success = send[send.index("showTurn(conversation.id, turn, data.spend)") :]
    assert "refreshConversation(conversation.id)" in success  # answered and refused turns
    failure = send[send.index("} catch (error) {") : send.index("setBusy(false)\n  const turn")]
    # A failure the dashboard answered may carry a saved turn (key limit, provider errors).
    assert "sendFailed(error, q, conversation.id)" in failure
    assert "refreshConversation(conversation.id)" in failure


def test_changes_wait_for_the_revision_a_finished_turn_brought():
    settled = _js_function(SCRIPT, "settledConversation")
    assert "if (conversationRefresh) await conversationRefresh" in settled
    patch = _js_function(SCRIPT, "patchConversation")
    wait = patch.index("await settledConversation(await ensureConversation())")
    assert wait < patch.index(
        'jsonOptions("PATCH", { revision: conversation.revision, ...changes })'
    )
    delete = _js_function(SCRIPT, "askDelete")
    assert delete.index("await settledConversation(opened)") < delete.index('"?revision="')


def test_a_revision_conflict_reloads_the_conversation_and_retries_nothing():
    patch = _js_function(SCRIPT, "patchConversation")
    conflict = patch[patch.index("} else if (error?.status === 409) {") :]
    conflict = conflict[: conflict.index("} else if (error?.status === 403)")]
    assert "await openConversation(conversation.id, false)" in conflict
    assert "Try again." in conflict
    assert patch.count("request(") == 1  # the PATCH is sent once; the owner clicks again
    assert re.search(
        r'^const reloadCodes = new Set\(\[[^\n]*"revision_conflict"', SCRIPT, re.MULTILINE
    )


# --------------------------------------------------------------------------- ASKME-13-FIX on the page


def test_consent_outdated_opens_the_consent_it_names_and_sends_nothing_again():
    failed = _js_function(SCRIPT, "sendFailed")
    branch = failed[failed.index('if (code === "consent_outdated") {') :]
    branch = branch[: branch.index("\n  }\n") + 4]
    assert "say(before + codeMessage(code))" in branch
    assert 'which === "global") openGlobalConsent(' in branch
    assert 'which === "conversation"' in branch and "askConversationConsent()" in branch
    assert "prepare(" not in branch and "sendTurn(" not in branch  # the owner sends again
    assert _js_map(SCRIPT, "codeTexts")["consent_outdated"] == (
        "The consent text changed since you agreed. Read it and agree again before Ask me uses "
        "your health data."
    )
    # The global dialog keeps its signed texts, after the line saying why it is shown.
    global_dialog = _js_function(SCRIPT, "openGlobalConsent")
    assert "[lead, texts.globalBody, consent].filter(Boolean)" in global_dialog
    assert "consent_version: version" in global_dialog
    # The conversation's re-consent: the current revision, own data on, consent and version.
    again = _js_function(SCRIPT, "askConversationConsent")
    assert "patchConversation({ own_data: true, consent: true, consent_version: version }" in again
    assert "fill(texts.ownDataConsent, { categories })" in again
    patch = _js_function(SCRIPT, "patchConversation")
    assert "await settledConversation(await ensureConversation())" in patch


def test_a_stop_of_sharing_during_a_send_shows_the_saved_turn_and_says_what_went():
    page = _js_object(SCRIPT, "texts")
    assert page["sharingStoppedMid"] == (
        "Sharing was stopped while this question was being sent, so no further attempt was "
        "made. What was sent before the stop is listed below."
    )
    assert page["sharingStoppedBefore"] == (
        "Sharing was stopped before this question was sent, so nothing was sent."
    )
    assert page["sharingStoppedMidAbove"].endswith("listed above, under Sent with this question.")
    words = _js_function(SCRIPT, "stoppedWords")
    assert "if (nothingSent(turn)) return texts.sharingStoppedBefore" in words
    node = _js_function(SCRIPT, "turnNode")
    assert 'turn.failure === "sharing_stopped") words = stoppedWords(turn)' in node
    assert "answer.append(receiptNode(turn))" in node  # the receipt lists what went
    failed = _js_function(SCRIPT, "sendFailed")
    branch = failed[failed.index('if (code === "sharing_stopped" && saved) {') :]
    assert "say(stoppedWords(saved, true))" in branch[: branch.index("return")]
    # The saved turn is added before any message is chosen.
    assert failed.index("showTurn(conversationId, saved, body.spend)") < failed.index(
        'if (code === "sharing_stopped" && saved) {'
    )


# --------------------------------------------------------------------------- CONT-18-FIX-F


def _probe(names: list[str], tail: str) -> object:
    start = SCRIPT.index("const texts = Object.freeze({")
    block = SCRIPT[start : SCRIPT.index("\n})\n", start) + 4]
    outcomes = SCRIPT[SCRIPT.index("const papersOutcomes = ") :]
    outcomes = outcomes[: outcomes.index("\nconst papersNotSent = ")]
    not_sent = SCRIPT[SCRIPT.index("const papersNotSent = ") :]
    not_sent = not_sent[: not_sent.index("\n") + 1]
    probe = "\n".join(
        [block, outcomes, not_sent]
        + [_js_function(SCRIPT, name) for name in names]
        + [tail]
    )
    done = subprocess.run(
        [shutil.which("node"), "-e", probe],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_an_insufficient_turn_names_papers_not_sent_only_when_records_went_without_them():
    records = {"sent": True, "block": "Blood results: synthetic line", "counts": {"blood": 1}}
    cases = [
        # Own data on, records sent, no paper: the new text, for both outcomes.
        {"own_data": True, "papers_outcome": "below_floor", "receipt": records},
        {"own_data": True, "papers_outcome": "relevance_unavailable", "receipt": records},
        # Papers sent, or an older turn without papers_outcome: the text it had.
        {"own_data": True, "papers_outcome": "sent", "receipt": records},
        {"own_data": True, "receipt": records},
        {"own_data": True, "papers_outcome": "something_else", "receipt": records},
        # No records sent, or own data off: unchanged whatever the papers outcome.
        {"own_data": True, "papers_outcome": "below_floor",
         "receipt": {"sent": True, "block": "none", "counts": {}}},
        {"own_data": False, "papers_outcome": "below_floor", "receipt": {"sent": True}},
        # A receipt that cannot tell whether records went: no paper went either (FIX-G m-C).
        {"own_data": True, "papers_outcome": "below_floor", "receipt": {"sent": True}},
        {"own_data": True, "papers_outcome": "sent", "receipt": {"sent": True}},
    ]  # fmt: skip
    tail = "\n".join(
        [
            f"const cases = {json.dumps(cases)}",
            (
                "console.log(JSON.stringify(cases.map((c) => insufficientWords(normaliseTurn("
                "{ordinal: 1, state: 'insufficient', ...c})))))"
            ),
        ]
    )
    names = ["isObject", "object", "text", "list", "count", "sentBlock", "nothingSent",
             "recordsSentState", "insufficientWords", "contextEntries", "normaliseTurn"]  # fmt: skip
    found = _probe(names, "const turnStates = new Set(['insufficient'])\n" + tail)
    assert found == [
        texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_TEXT,
        texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT,
        ask.ABSTAIN_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT,
        texts.ASKME_INSUFFICIENT_OWN_TEXT,
    ]
    assert 'answer.append(element("p", "turn-text", insufficientWords(turn)))' in _js_function(
        SCRIPT, "turnNode"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_local_no_answer_shows_the_dashboards_text_and_reads_as_nothing_sent():
    below = texts.nothing_sent_text(texts.PAPERS_BELOW_FLOOR)
    unavailable = texts.nothing_sent_text(texts.PAPERS_RELEVANCE_UNAVAILABLE)
    turns = [
        {"state": "refused", "verdict": texts.NO_PAPERS_VERDICT, "text": below,
         "papers_outcome": "below_floor", "notices": ["off_range"], "receipt": {"sent": False}},
        {"state": "refused", "verdict": texts.NO_PAPERS_VERDICT, "text": unavailable,
         "papers_outcome": "relevance_unavailable", "receipt": {"sent": False}},
    ]  # fmt: skip
    tail = "\n".join(
        [
            "const turnStates = new Set(['refused'])",
            f"const turns = {json.dumps(turns)}.map((t) => normaliseTurn({{ordinal: 1, ...t}}))",
            (
                "console.log(JSON.stringify(turns.map((t) => [refusalText({code: t.verdict, "
                "text: t.text}, t.notices), nothingSent(t), t.papers_outcome])))"
            ),
        ]
    )
    names = ["isObject", "object", "text", "list", "count", "sentBlock", "nothingSent",
             "refusalText", "contextEntries", "normaliseTurn"]  # fmt: skip
    assert _probe(names, tail) == [
        [below, True, "below_floor"],
        [unavailable, True, "relevance_unavailable"],
    ]
    assert below.startswith("Nothing was sent. ")
    # Prepare's refusal is shown with refusalText, and a refusal offers no send.
    preview = _js_function(SCRIPT, "renderPreview")
    assert 'const refused = data.outcome === "refuse"' in preview
    assert 'byId("preview-send").hidden = refused' in preview
    assert "refusalText(data.refusal, data.notices)" in preview


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_local_no_answer_lists_what_was_withheld_or_not_read_when_reported():
    """CONT-18-FIX-G m-B: entries shaped like `context._notice`, from the receipt, else the
    turn's own objects (its string `withheld` names AI sections and is not one of them)."""
    held = {"kind": "field", "category": "medicine", "reason": "identifier",
            "text": "May hold an identifier, so it was not sent.", "field": "notes"}
    size = {"kind": "item", "category": "medicine", "reason": "size", "what": "Synthetic note",
            "text": "Left out: synthetic size sentence."}
    unread = {"kind": "unavailable", "category": "medicines_notes", "reason": "read_failed",
              "text": "This could not be read on this PC, so nothing from it was sent."}
    turns = [
        {"receipt": {"sent": False, "withheld": [held], "unavailable": [unread],
                     "dropped": [size]}},
        {"receipt": {"sent": False}, "withheld": ["records", held], "unavailable": [unread]},
        {"receipt": {"sent": False}, "withheld": ["records"]},
        # Own data off: all three lists present and empty.
        {"receipt": {"sent": False, "withheld": [], "dropped": [], "unavailable": []}},
        {"receipt": {"sent": False, "withheld": [{"reason": "size"}, "x", None]}},
    ]  # fmt: skip
    tail = "\n".join(
        [
            "const categoryWord = (c) => ({medicine: 'Medicines'})[c] ?? c",
            "const turnStates = new Set(['refused'])",
            f"const raw = {json.dumps(turns)}",
            "const base = {ordinal: 1, state: 'refused', verdict: 'no_papers'}",
            "const turns = raw.map((t) => normaliseTurn({...base, ...t}))",
            "const show = (t) => [contextNoteLines(t.context_withheld), "
            + "contextNoteLines(t.context_unavailable), contextNoteLines(t.context_dropped)]",
            "console.log(JSON.stringify(turns.map(show)))",
        ]
    )
    names = ["isObject", "object", "text", "list", "count", "sentBlock", "contextEntries",
             "contextNoteLines", "normaliseTurn"]  # fmt: skip
    assert _probe(names, tail) == [
        [["Medicines notes: May hold an identifier, so it was not sent."],
         ["medicines_notes: This could not be read on this PC, so nothing from it was sent."],
         ["Synthetic note: Left out: synthetic size sentence."]],
        [["Medicines notes: May hold an identifier, so it was not sent."],
         ["medicines_notes: This could not be read on this PC, so nothing from it was sent."],
         []],
        [[], [], []],
        [[], [], []],
        [["size"], [], []],
    ]  # fmt: skip
    # Shown under the refusal text only for no_papers, and only when there is something to show.
    node = _js_function(SCRIPT, "turnNode")
    assert ('const notes = turn.verdict === "no_papers" ? contextNotesNode(turn.context_withheld, '
            "turn.context_unavailable, turn.context_dropped) : null") in node  # fmt: skip
    preview = _js_function(SCRIPT, "renderPreview")
    assert 'if (text(object(data.refusal).code) === "no_papers") {' in preview
    assert "contextEntries(data.withheld, refusal.withheld, shown.withheld)" in preview
    assert "contextEntries(data.unavailable, refusal.unavailable, shown.unavailable)" in preview
    assert "contextEntries(data.dropped, refusal.dropped, shown.dropped)" in preview
    notes = _js_function(SCRIPT, "contextNotesNode")
    assert "if (!held.length && !unread.length && !left.length) return null" in notes
    assert 'addFact(dl, "Left out for size", textList(left))' in notes
    assert 'addFact(dl, "Withheld on this PC", textList(held))' in notes
    assert 'addFact(dl, "Not read on this PC", textList(unread))' in notes


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_withheld_lines_give_the_dashboards_sentence_and_keep_section_names():
    """CONT-18-FIX-J: "what: text" from the server, else the reason code; AI section names (the
    turn's string entries) stay as they are."""
    items = [
        {"kind": "field", "category": "medicine", "reason": "identifier", "field": "notes",
         "text": "May hold an identifier, so it was not sent."},
        {"kind": "item", "category": "blood result", "reason": "characters",
         "what": "Synthetic test", "text": "This field holds characters this PC does not send."},
        {"category": "medicine", "reason": "identifier"},
        {"ref": "R2", "item": "Synthetic item", "reason": "unit"},
        "records",
        None,
    ]  # fmt: skip
    tail = "\n".join(
        [
            "const categoryWord = (c) => ({medicine: 'Medicines'})[c] ?? c",
            f"console.log(JSON.stringify(withheldLines({json.dumps(items)})))",
        ]
    )
    assert _probe(["isObject", "object", "text", "list", "withheldLines"], tail) == [
        "Medicines notes: May hold an identifier, so it was not sent.",
        "Synthetic test: This field holds characters this PC does not send.",
        "Medicines: identifier",
        "R2 Synthetic item: unit",
        "records",
    ]


def test_the_preview_and_receipt_list_what_was_not_read_or_left_out():
    """CONT-18-FIX-J (HS 2b-1): after "Withheld on this PC", the preview and the receipt add
    "Not read on this PC" and "Left out for size", each only when it has entries."""
    helper = _js_function(SCRIPT, "addContextFacts")
    assert 'if (unread.length) addFact(dl, "Not read on this PC", textList(unread))' in helper
    assert 'if (left.length) addFact(dl, "Left out for size", textList(left))' in helper
    preview = _js_function(SCRIPT, "renderPreview")
    held = preview.index('addFact(dl, "Withheld on this PC", ')
    assert preview.index("addContextFacts(dl, shown.unavailable, shown.dropped)") > held
    receipt = _js_function(SCRIPT, "receiptNode")
    held = receipt.index('addFact(dl, "Withheld on this PC", ')
    assert receipt.index("addContextFacts(dl, receipt.unavailable, receipt.dropped)") > held


def test_the_no_records_preview_says_unread_parts_were_not_checked():
    """CONT-18-FIX-K: with entries under "Not read on this PC" and no record matched, the preview
    says only what this PC could check; otherwise the existing sentence stays."""
    page = _js_object(SCRIPT, "texts")
    assert page["noRecordsPreviewUnread"] == (
        "No records that this PC could check matched this question, so none will be sent. The "
        'parts listed under "Not read on this PC" were not checked.'
    )
    assert page["noRecordsPreview"].startswith("No records on this PC matched this question")
    preview = _js_function(SCRIPT, "renderPreview")
    assert ("const noRecords = contextNoteLines(shown.unavailable).length ? "
            "texts.noRecordsPreviewUnread : texts.noRecordsPreview") in preview  # fmt: skip
    assert ('addFact(dl, "Your health data", block && lines.length ? textList(lines) : '
            'element("span", "", noRecords))') in preview  # fmt: skip


def test_the_receipt_says_the_health_page_lists_only_own_data_sends():
    """HS-BATCH-4 m6: the Health page lists a send only when Use my health data was on."""
    assert _js_object(SCRIPT, "texts")["receiptUnknown"] == (
        "Details of what was sent are not available for this question. It may have reached "
        "OpenRouter. If Use my health data was on, the Health page lists the send."
    )


def test_the_own_data_notice_opens_the_ask_me_tab_of_the_system_page():
    """SYSTEM-TABS L5: the System page is in tabs; the notice opens the Ask me and sharing tab."""
    start = SCRIPT.index('const link = element("a", "", "Open System page")')
    block = SCRIPT[start : start + 120]
    assert 'link.href = "/system#askme"' in block
    assert 'link.href = "/system"\n' not in SCRIPT
    assert 'id="tab-askme"' in SYSTEM_PAGE
    assert 'id="askme" aria-labelledby="askme-title"' in SYSTEM_PAGE
