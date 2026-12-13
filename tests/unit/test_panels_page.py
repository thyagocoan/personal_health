"""Synthetic checks for the Blood panels page, its script and the explanation route."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.request import urlopen

import pytest
from test_local_sync import request, service
from test_personal_clinical import request as asgi_request

from api import clinical_exams, exam_reference
from api.local_sync import DEFAULT_CSP, create_app, create_profile

UI = Path(__file__).resolve().parents[2] / "src" / "api"
EXPLANATIONS = "/v1/panels/explanations"


@pytest.fixture
def owner_app(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    return create_app(home, config, owner=True)


def test_page_and_script_are_served_with_the_dashboard_headers(owner_app):
    with service(owner_app) as port:
        for path, media in (("/panels", "text/html"), ("/panels.js", "text/javascript")):
            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                assert response.headers.get_content_type() == media
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers.get_all("Content-Security-Policy") == [DEFAULT_CSP]
                assert response.read()
        with urlopen(f"http://127.0.0.1:{port}/panels", timeout=5) as response:
            page = response.read().decode("utf-8")
        assert '<script src="/panels.js" defer></script>' in page
        assert '<a href="/panels" aria-current="page">Blood panels</a>' in page


def test_explanations_route_returns_the_curated_text(owner_app):
    with service(owner_app) as port:
        status, body, headers = request(f"http://127.0.0.1:{port}{EXPLANATIONS}")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert body == {
        "version": exam_reference.EXPLANATIONS_VERSION,
        "review": exam_reference.EXPLANATIONS_REVIEW,
        "explanations": json.loads(json.dumps(exam_reference.EXPLANATIONS)),
    }
    for entry in body["explanations"].values():
        assert {"summary", "detail", "source"} <= entry.keys()
        assert entry["source"]["url"].startswith("https://")


def test_explanations_route_follows_the_owner_boundary(owner_app):
    with service(owner_app) as port:
        url = f"http://127.0.0.1:{port}{EXPLANATIONS}"
        assert request(url, headers={"Origin": "https://example.invalid"})[0] == 403
        assert request(url, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert request(url, headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 403
    assert asgi_request(owner_app, "GET", EXPLANATIONS)[0] == 200
    assert asgi_request(owner_app, "GET", EXPLANATIONS, peer="192.0.2.10")[0] == 403
    host = {"host": "synthetic.example.invalid:3110"}
    assert asgi_request(owner_app, "GET", EXPLANATIONS, headers=host)[0] == 400
    # Only reads exist on this route.
    assert asgi_request(owner_app, "POST", EXPLANATIONS)[0] == 405


def test_receiver_does_not_serve_the_page(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    receiver = create_app(home, config)
    for path in ("/panels", "/panels.js", EXPLANATIONS):
        assert asgi_request(receiver, "GET", path, headers={"host": "127.0.0.1"})[0] == 404


def test_the_script_names_the_same_panel_keys_as_the_server():
    """Plan next exams says "Results are listed under the panel's tests" only for a panel key."""
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    found = re.search(r"const panelKeys = new Set\(\[([^\]]*)\]\)", script)
    assert found, "panelKeys is missing from panels_ui.js"
    assert set(re.findall(r'"([a-z_]+)"', found.group(1))) == set(clinical_exams.PANEL_MEMBERS)


def test_the_printed_section_is_labelled_as_read_by_ai():
    """The section a test was printed under comes from the AI reading, and says so (N3)."""
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    assert '"Printed under (read by AI): " + section' in script
    assert '"Printed under: "' not in script


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_a_zero_value_reads_as_zero_and_a_missing_one_as_missing():
    """F-m12 (HS-BATCH-2): missing, zero and out-of-range values look different."""
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    start = script.index("function readingPart(part) {")
    end = script.index("\n}\n", script.index("function reading(value, unit) {")) + 3
    cases = [
        [0, "mg/dL"], ["0", "mg/dL"], [0, None], [-0.0, ""], ["0.0", " g/L "], [12.5, "U/L"],
        [None, "mg/dL"], ["", "mg/dL"], ["  ", None], [None, None], [float("nan"), "mg/dL"],
    ]
    # json.dumps writes NaN, which is also the JavaScript literal.
    probe = script[start:end] + "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(([v, u]) => reading(v, u))))\n"
    done = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout) == [
        "0 mg/dL", "0 mg/dL", "0", "0", "0.0 g/L", "12.5 U/L", "", "", "", "", "",
    ]
    # Callers show their own missing text only for an empty reading, never for 0.
    assert 'reading(result.value, result.unit) || "No value saved"' in script
    assert "[value, unit].filter(Boolean)" not in script


PLAN_SCRIPT = "exam_plan_ui.js"
# PANEL_EXAM_PLANNING.md 3.5: words that judge or schedule a test.
PLAN_BANNED = re.compile(
    r"\b(overdue|due|late|missed|behind|urgent|soon|on\s+track|up\s+to\s+date|normal|abnormal|"
    r"healthy|good|bad|better|worse|improving|worsening|concerning|risk|warning|alert|safe|"
    r"should|need\s+to|recommended)\b",
    re.IGNORECASE,
)


def _literals(source: str) -> list[str]:
    without_comments = re.sub(r"(?m)^\s*//.*$", "", source)
    return re.findall(r'"((?:[^"\\\n]|\\.)*)"', without_comments)


def test_the_plan_script_loads_before_the_page_script():
    page = (UI / "panels_ui.html").read_text(encoding="utf-8")
    plan = page.index('<script src="/exam-plan.js" defer></script>')
    assert plan < page.index('<script src="/panels.js" defer></script>')
    # "Tests with a repeat interval" is replaced by the Plan next exams section (EXAMS-11).
    assert "Tests with a repeat interval" not in page
    assert 'id="plan-title" tabindex="-1">Plan next exams</h2>' in page


def test_the_page_has_two_tabs_with_all_tests_first_and_the_plan_second():
    """EXAMS-11b: All tests by panel (selected by default) and Plan next exams, as WAI-ARIA tabs."""
    page = (UI / "panels_ui.html").read_text(encoding="utf-8")
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    tablist = page.index('<div class="panels-tabs" id="panels-tabs" role="tablist" aria-label="Blood panels">')
    first = page.index(
        '<button type="button" class="panels-tab" role="tab" id="tab-all-tests" aria-selected="true" '
        'aria-controls="all-tests">All tests by panel</button>'
    )
    second = page.index(
        '<button type="button" class="panels-tab" role="tab" id="tab-plan" aria-selected="false" '
        'aria-controls="plan" tabindex="-1">Plan next exams</button>'
    )
    all_tests = page.index('<div class="stack" id="all-tests" role="tabpanel" aria-labelledby="tab-all-tests" tabindex="0">')
    plan = page.index('<div id="plan" role="tabpanel" aria-labelledby="tab-plan" tabindex="0" hidden>')
    assert tablist < first < second < all_tests < plan
    # The results, import and send log are in the first tab; the whole plan section in the second.
    for marker in ('id="results-title"', 'id="groups"', 'id="import-title"', 'id="egress-title"'):
        assert all_tests < page.index(marker) < plan, marker
    for marker in ('id="plan-title"', 'id="plan-dates"', 'id="plan-requests"', 'id="questions-title"',
                   'id="calendar-download"', 'id="reminder-title"'):
        assert page.index(marker) > plan, marker
    # The address names the tab, and old addresses of the plan open the Plan tab.
    assert '{ hash: "all-tests", tab: byId("tab-all-tests"), panel: byId("all-tests") }' in script
    assert '{ hash: "plan", tab: byId("tab-plan"), panel: byId("plan") }' in script
    assert '"followup-title"' in script and '"priority-title"' in script
    assert 'history.pushState(null, "", "#" + entry.hash)' in script
    for key in ('"ArrowRight"', '"ArrowLeft"', '"Home"', '"End"'):
        assert key in script, key
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert api not in script, api
    # A failure to load the plan data is reported on the Plan tab only.
    assert "Change figures could not be loaded." not in script


def test_the_plan_script_builds_text_only_and_keeps_its_names_to_itself():
    source = (UI / PLAN_SCRIPT).read_text(encoding="utf-8")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in source, unsafe
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert api not in source, api
    # One function: nothing but window.HealthExamPlan joins the page's shared script scope.
    body = [line for line in source.splitlines() if line and not line.startswith("//")]
    assert body[0] == '"use strict"' and body[1] == "window.HealthExamPlan = (() => {"
    assert body[-1] == "})()"
    # The quote is three text nodes around a <strong> (L7).
    assert 'document.createElement("strong")' in source


def test_the_plan_texts_are_the_reviewed_ones_and_avoid_the_banned_words():
    source = (UI / PLAN_SCRIPT).read_text(encoding="utf-8")
    literals = _literals(source)
    for text in (
        "When to test is your clinician’s decision.",
        "No sample saved yet, so no date can be worked out.",
        "Date passed",
        "Quoted from the publication:",
        ("Change figures are differences between printed numbers. Labs, methods and the "
        "conditions of each sample can differ, and the figures do not say whether a change "
        "matters; that is for your clinician."),
        ("The publication you chose this interval from is now marked retracted. Your interval "
        "has not changed. You can keep it, choose another or remove it."),
        "Found by AI in the abstract. Not checked by a person.",
        "About: not stated in the quote.",
    ):
        assert text in literals, text
    # The fixed notice is the only allow-listed text ("not a recommendation for you").
    notice = next(text for text in literals if text.startswith("These are mentions found by AI"))
    found = sorted(
        {
            match.group(0).lower()
            for text in literals
            if text != notice
            for match in PLAN_BANNED.finditer(text)
        }
    )
    assert found == [], found
    panels = (UI / "panels_ui.js").read_text(encoding="utf-8")
    plan_part = panels[panels.index("// ----- Plan next exams") : panels.index("// ----- Sent off this PC")]
    # "recommended" is the stored status value, kept with its label "In a test request".
    words = {
        match.group(0).lower()
        for text in _literals(plan_part)
        for match in PLAN_BANNED.finditer(text)
        if text != "recommended"
    }
    assert words == set(), words


def test_every_page_links_to_the_blood_panels_page():
    for name in ("sync_ui.html", "clinical_ui.html", "profile_ui.html", "panels_ui.html"):
        page = (UI / name).read_text(encoding="utf-8")
        assert 'href="/panels"' in page, name
        assert '<a href="/#lab-summary">Blood panels</a>' not in page, name
    dashboard = (UI / "sync_ui.html").read_text(encoding="utf-8")
    # The dashboard keeps its starrable lab widget, which links to the full page.
    assert 'id="lab-summary"' in dashboard and 'data-favorite-widget="lab-results"' in dashboard
    assert '<a href="/panels">See all blood panels</a>' in dashboard
    assert 'href="/#lab-summary"' in (UI / "panels_ui.html").read_text(encoding="utf-8")


# ------------------------------------------------ OCR agreement rule (OCR-AGREE-08)

# OCR_AGREEMENT.md section 6, quoted verbatim as signed off in OCR-AGREE-03.
STRICT_INTRO = (
    "For a scanned report, a value is saved only when both readings give the same test, value, "
    "unit, printed range and flag, and the same collection date. Everything else is listed for "
    "you to enter by hand from the report."
)
OFF_STATE = (
    "This scanned report was read on this PC. Readings of scanned pages can be wrong, so no "
    "values are offered here; they are used only to compare with an AI reading. You can run the "
    "AI check on Blood panels (it asks before sending the pages off this PC), then type any "
    "values it does not save. Run the check before typing values, so a result is not saved twice."
)


def _function(script: str, name: str) -> str:
    start = script.index("function " + name + "(")
    return script[start : script.index("\n}\n", start) + 3]


def _node(source: str) -> object:
    done = subprocess.run(
        ["node", "-e", source], capture_output=True, encoding="utf-8", timeout=30, check=True
    )
    return json.loads(done.stdout)


def test_the_agreement_copy_is_the_signed_off_text():
    records = (UI / "clinical_ui.js").read_text(encoding="utf-8")
    panels = (UI / "panels_ui.js").read_text(encoding="utf-8")
    for text in (STRICT_INTRO, OFF_STATE, "Read on this PC by OCR, not checked: ",
                 "Read by the AI model, not checked: ", "Flag as read by AI: ",
                 "Neither reading was saved. Type the value as printed on the report.",
                 "One reading found this test more than once on this page.",
                 "Only the reading on this PC found this row.",
                 "The test name did not match a known test.",
                 ("No pages of this file were read on this PC, so no values read on this PC "
                  "are listed here. Enter them by hand from the report. If you run the AI "
                  "check, it may offer them as AI drafts for you to review."),
                 " · enter by hand from the report.", "Enter by hand"):
        assert text in records, text
    for text in (STRICT_INTRO, "Read on this PC by OCR, not checked: ",
                 "Read by the AI model, not checked: ", "Flag as read by AI: ",
                 "Neither reading was saved. Type the value as printed on the report.",
                 "Range on the report, the same in both readings: ",
                 "Neither reading found a range printed for this result.",
                 "Flag printed on the report: ", "To enter by hand",
                 "Machine-checked, not checked by you. Two readings of ",
                 (" gave the same test, value, unit, printed range and printed flag, or both found "
                  "none: one by OCR on this PC and one by an AI model from the page image."),
                 " Both can make the same mistake, so check it against the report. Source: ",
                 ": one entered by you, one machine-checked. Check them against the report."):
        assert text in panels, text
    # The badge text is unchanged, and each new branch is keyed on a field the old API never sent.
    assert '"Machine-checked: two readings agreed"' in panels
    assert 'result.agreement === "scan-strict"' in panels
    assert 'result?.agreement_rule === "scan-strict"' in panels
    assert "result?.by_hand_required === true" in panels
    assert "item?.by_hand === true && !item.approved" in records
    # The page hashes are counted, never shown.
    assert "send.page_sha256.length" in panels
    assert "page_sha256[" not in panels and "page_sha256.join" not in panels
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "localStorage", "sessionStorage"):
        assert unsafe not in records and unsafe not in panels, unsafe


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_a_by_hand_row_is_never_selectable_and_gets_one_reason():
    script = (UI / "clinical_ui.js").read_text(encoding="utf-8")
    start = script.index("const byHandFields = {")
    fields = script[start : script.index("\n}\n", start) + 3]
    probe = "\n".join(
        [fields]
        + [_function(script, name) for name in (
            "isDraft", "isStale", "isByHand", "isSelectable", "byHandReasonText", "pagesReadText")]
        + [
            "console.log(JSON.stringify({",
            "  selectable: [{by_hand: true}, {by_hand: true, approved: true}, {}, {by_hand: 'true'}].map(isSelectable),",
            "  reasons: ['value_mismatch', 'unit_mismatch', 'range_mismatch', 'flag_mismatch', 'agree',",
            "    'local_only', 'unrecognised', undefined].map((outcome) => byHandReasonText(outcome)),",
            "  duplicate: byHandReasonText('value_mismatch', true),",
            "  pages: [[2, 5], [1, 3], [0, 2], [3, 3], [null, 4], [2, undefined], [1, 2], [4, 5]].map(",
            "    ([read, total]) => pagesReadText({ocr_pages_read: read, ocr_pages_total: total})),",
            "}))",
        ]
    )
    found = _node(probe)
    # An approved row is no longer a by-hand row; anything but `true` is today's row.
    assert found["selectable"] == [False, False, True, True]
    assert found["reasons"] == [
        "The two readings did not agree on the value.",
        "The two readings did not agree on the unit.",
        "The two readings did not agree on the printed range.",
        "The two readings did not agree on the printed flag.",
        "The two readings did not agree on the collection date.",
        "Only the reading on this PC found this row.",
        "The test name did not match a known test.",
        "",
    ]
    assert found["duplicate"] == "One reading found this test more than once on this page."
    assert found["pages"] == [
        # CONT-18-FIX-I: each names the pages this PC has no readings of; AI drafts may follow.
        ("Only the first 2 of 5 pages were read on this PC, so this PC has no readings of its own "
         "for pages 3 to 5. Enter those values by hand from the report. If you run the AI check, "
         "it may offer them as AI drafts for you to review."),
        ("Only page 1 of 3 was read on this PC, so this PC has no readings of its own for pages 2 "
         "to 3. Enter those values by hand from the report. If you run the AI check, it may offer "
         "them as AI drafts for you to review."),
        ("No pages of this file were read on this PC, so no values read on this PC are listed "
         "here. Enter them by hand from the report. If you run the AI check, it may offer them "
         "as AI drafts for you to review."),
        "", "", "",
        # One page left: named on its own.
        ("Only page 1 of 2 was read on this PC, so this PC has no readings of its own for page "
         "2. Enter those values by hand from the report. If you run the AI check, it may offer "
         "them as AI drafts for you to review."),
        ("Only the first 4 of 5 pages were read on this PC, so this PC has no readings of its own "
         "for page 5. Enter those values by hand from the report. If you run the AI check, it may "
         "offer them as AI drafts for you to review."),
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_strict_readings_and_duplicate_dates_on_blood_panels():
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    probe = "\n".join(
        [_function(script, name) for name in (
            "readingPart", "reading", "strictReading", "isStrict", "duplicateDates")]
        + [
            "const strict = {verification: 'machine-checked', agreement: 'scan-strict', date: '2026-03-02'}",
            "console.log(JSON.stringify({",
            "  readings: [",
            "    strictReading({value: '0', unit: 'mmol/L', reference: '135 a 145', flag: 'L'}),",
            "    strictReading({value: '', unit: 'mg/dL', reference: null, flag: null}),",
            "  ],",
            "  strict: [strict, {...strict, agreement: null}, {verification: 'owner', agreement: 'scan-strict'},",
            "    {verification: 'machine-checked'}].map(isStrict),",
            "  duplicates: [",
            "    duplicateDates([strict, {verification: 'owner', date: '2026-03-02'}]),",
            "    duplicateDates([{...strict, agreement: undefined}, {verification: 'owner', date: '2026-03-02'}]),",
            "    duplicateDates([strict, {verification: 'owner', date: '2026-03-01'}]),",
            "  ],",
            "}))",
        ]
    )
    found = _node(probe)
    # A 0 is a value; a missing value says so.
    assert found["readings"] == [
        "0 mmol/L · printed range 135 a 145 · printed flag L",
        "no value · no printed range · no printed flag",
    ]
    assert found["strict"] == [True, False, False, False]
    # Only a result saved under the full rule raises the notice, so today's results never do.
    assert found["duplicates"] == [["2026-03-02"], [], []]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_only_a_by_hand_check_is_worded_as_typed_by_hand():
    """OCR-AGREE-08b: `by_hand_required` (Tesseract) decides the by-hand wording; a Windows OCR
    check is strict but its rows stay offered for review; an older record has neither field."""
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    cases = [
        {"agreement_rule": "scan-strict", "by_hand_required": True},
        {"agreement_rule": "scan-strict", "by_hand_required": False},
        {"agreement_rule": "scan-strict"},
        {"agreement_rule": "value-unit", "by_hand_required": False},
        {},
        {"agreement_rule": "scan-strict", "by_hand_required": "true"},
    ]
    probe = (
        _function(script, "checkMode")
        + "\nconsole.log(JSON.stringify("
        + json.dumps(cases)
        + ".map(checkMode)))\n"
    )
    assert _node(probe) == [
        {"strict": True, "byHand": True},
        {"strict": True, "byHand": False},
        {"strict": True, "byHand": False},
        {"strict": False, "byHand": False},
        {"strict": False, "byHand": False},
        {"strict": True, "byHand": False},
    ]
    # The by-hand texts and the renamed figure follow `byHand`; the intro follows `strict`.
    assert 'figure(byHand ? "To enter by hand" : ' in script
    assert '(byHand ? "To enter by hand" : "Waiting for your review")' in script
    assert "if (byHand && !item.saved && item.outcome !== \"model_only\")" in script
    assert "if (strict) body.push(element(\"p\", \"\", strictIntro))" in script


def test_the_machine_checked_sentence_names_range_and_flag_only_under_the_full_rule():
    """HS-BATCH-3 minor 12: a check under `agreement_rule` "scan-strict" says the range and flag
    agreed too; CONT-18-FIX-G: both sentences name the collection date."""
    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    summary = _function(script, "renderSummary")
    assert ("const agreed = strict\n"
            '    ? " Machine-checked means two separate readings of the page gave the same test, '
            'value, unit, printed range and printed flag, and the same collection date."\n'
            '    : " Machine-checked means two separate readings of the page gave the same value '
            'and unit, and the same collection date."') in summary  # fmt: skip
    assert summary.index("const { strict, byHand } = checkMode(result)") < summary.index("agreed +")


def test_the_plan_history_uses_the_strict_range_and_flag_lines():
    source = (UI / PLAN_SCRIPT).read_text(encoding="utf-8")
    entry = source[source.index("function historyEntry(") : source.index("function historyBlock(")]
    assert 'result.verification === "machine-checked" && result.agreement === "scan-strict"' in entry
    for text in ("Range on the report, the same in both readings",
                 "Neither reading found a range printed for this result.",
                 "Flag printed on the report", "No range was saved from the report.",
                 "Printed after the range"):
        assert text in entry, text


def test_the_sharing_stopped_answers_of_the_check_have_their_own_words():
    """CONT-18-FIX-E: 403 ``sharing_stopped`` (nothing sent) and ``sharing_stopped_during``
    (stopped part-way, no retry, nothing saved); other 403 answers keep the general line."""
    problem = _function((UI / "panels_ui.js").read_text(encoding="utf-8"), "checkProblem")
    assert ('if (error.detail === "sharing_stopped") {\n'
            '        return "Sharing is stopped on this PC, so nothing was sent. The check can run '
            'once sharing is resumed on the Ask me page or the System page."') in problem
    assert ('if (error.detail === "sharing_stopped_during") {\n'
            '        return "Sharing was stopped during the check. The pages may have reached '
            'OpenRouter once; no further attempt was made and no values were saved."') in problem
    assert 'return "Could not complete the check. No values were saved. Try again."' in problem


def test_a_send_closed_by_a_stop_of_sharing_has_its_own_status():
    """CONT-18-FIX-F: the send log status "sharing-stopped" (panel_crosscheck.SHARING_STOPPED)."""
    from api import panel_crosscheck

    script = (UI / "panels_ui.js").read_text(encoding="utf-8")
    statuses = script[script.index("const sendStatuses = new Map([") :]
    statuses = statuses[: statuses.index("\n])\n")]
    assert panel_crosscheck.SHARING_STOPPED == "sharing-stopped"
    assert '["sharing-stopped", "Stopped: sharing was stopped during the check"],' in statuses
    # CONT-18-FIX-G: the report was read again while the check ran, so nothing was saved.
    assert '["review-changed", "Saved nothing: the report was read again during the check"],' in (
        statuses
    )


def test_the_static_machine_checked_notes_name_the_collection_date():
    """CONT-18-FIX-I: the notes in the page HTML match the non-strict sentence in panels_ui.js."""
    sentence = ("Machine-checked means two separate readings of the page gave the same value and "
                "unit, and the same collection date. Both can misread the same line, so check the "
                "original if a value matters to you.")  # fmt: skip
    for name in ("clinical_ui.html", "panels_ui.html"):
        page = (UI / name).read_text(encoding="utf-8")
        assert sentence in page, name
        assert "the same value and unit. Both" not in page, name


def test_the_health_page_names_the_two_new_send_statuses():
    """CONT-18-FIX-I: the AI send log on the Health page, in the style of `save-failed`."""
    script = (UI / "health_page.js").read_text(encoding="utf-8")
    statuses = script[script.index("const sendStatuses = new Map([") :]
    statuses = statuses[: statuses.index("\n])\n")]
    assert ('["review-changed", "Sent; the report was read again during the check, so nothing '
            'was saved"],') in statuses  # fmt: skip
    # CONT-18-FIX-J L1: the first attempt can fail before anything leaves the PC.
    assert ('["sharing-stopped", "The pages may have been sent once; sharing was stopped during '
            'the check, so no further attempt was made and nothing was saved"],') in statuses  # fmt: skip


# CONT-18-FIX-L: the Health page lists Ask me sends from GET /v1/askme/shares.
ASKME_SENDS_FAKE_DOM = r"""
function makeNode(tag) {
  return {
    tag, children: [], dataset: {}, className: "", _text: "", hidden: true, listeners: 0,
    addEventListener() { this.listeners += 1 },
    append(...items) { for (const x of items) this.children.push(typeof x === "string" ? {textContent: x, children: []} : x) },
    replaceChildren(...items) { this.children = []; this._text = ""; this.append(...items) },
    get textContent() { return this._text + this.children.map((c) => c.textContent).join("") },
    set textContent(v) { this._text = String(v); this.children = [] },
  }
}
const document = {
  createElement: makeNode,
  createTextNode: (t) => ({textContent: String(t), children: []}),
}
const nodes = {"askme-sends": makeNode("section"), "askme-sends-body": makeNode("div")}
const byId = (id) => nodes[id]
const numberFormat = new Intl.NumberFormat("en-GB")
const timeFormat = new Intl.DateTimeFormat("en-GB", {dateStyle: "medium", timeStyle: "short", timeZone: "UTC"})
const words = {notRecorded: "Not recorded"}
function walk(node, tag, found = []) {
  for (const child of node.children || []) {
    if (child.tag === tag) found.push(child)
    walk(child, tag, found)
  }
  return found
}
function shown() {
  const body = nodes["askme-sends-body"]
  const rows = walk(body, "tbody").flatMap((tbody) => walk(tbody, "tr"))
  return {
    hidden: nodes["askme-sends"].hidden,
    heads: walk(body, "th").map((th) => th.textContent),
    rows: rows.map((row) => walk(row, "td").map((td) => [td.dataset.label, td.textContent])),
    text: rows.length ? "" : body.textContent,
    older: walk(body, "button").map((b) => ({text: b.textContent, hidden: b.hidden, id: b.id})),
    missing: walk(body, "span").filter((s) => s.className === "hs-missing").map((s) => s.textContent),
  }
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_health_page_lists_ask_me_sends_and_hides_them_when_unavailable():
    """CONT-18-FIX-L and HS-BATCH-4: rows, words for each outcome, missing never as zero, a
    paging button only with `next_before`, hidden on 404 or askme_requires_postgresql only."""
    script = (UI / "health_page.js").read_text(encoding="utf-8")
    start = script.index("const askmeClassWords = new Map([")
    constants = script[start : script.index("\nfunction askmeKind(", start)]
    names = ("element", "isObject", "object", "list", "plain", "count", "counted", "missing",
             "countNode", "timeNode", "micros", "money", "cellRow", "table", "askmeKind",
             "askmeKinds", "askmeOutcome", "askmeAttempts", "askmeRow", "askmeNextToken",
             "renderAskmeSends")  # fmt: skip
    recent = [
        {"at": "2026-12-01T10:00:00Z", "categories": ["lab_result", "medicine", "lab_result"],
         "item_count": 3, "status": "sent", "attempts": 1, "providers": ["ExampleHost"],
         "cost_usd": "0.0012"},
        {"at": "2026-12-01T09:00:00Z", "categories": ["journal_text", "position"],
         "item_count": 2, "status": "failed", "attempts": 0, "providers": [],
         "cost_usd": None},
        {"at": "2026-12-01T08:00:00Z", "categories": [], "item_count": None,
         "status": "failed", "attempts": 2, "providers": None, "cost_usd": None},
        {"at": "bad", "categories": ["apple_sleep"], "item_count": 1, "status": None,
         "attempts": None, "providers": None, "cost_usd": None},
        {"at": "2026-12-01T07:00:00Z", "categories": ["age_sex"], "item_count": 2,
         "status": "provider_mismatch", "attempts": 1, "providers": ["OtherHost"],
         "cost_usd": "0.0001"},
        {"at": "2026-12-01T06:00:00Z", "categories": ["profile"], "item_count": 1,
         "status": "outcome_unknown", "attempts": 0, "providers": [], "cost_usd": None},
        # m3: no record of yours went with it.
        {"at": "2026-12-01T05:00:00Z", "categories": [], "item_count": 0, "status": "sent",
         "attempts": 1, "providers": ["ExampleHost"], "cost_usd": "0.0002"},
        {"at": "2026-12-01T04:00:00Z", "categories": ["question_details"], "item_count": 0,
         "status": "sent", "attempts": 1, "providers": ["ExampleHost"], "cost_usd": "0.0002"},
    ]  # fmt: skip
    cases = {
        "data": ("ok", {"days": [], "recent": recent, "own_data_on_notice": None}),
        "paged": ("ok", {"days": [], "recent": recent[:1], "next_before": "synthetic-token"}),
        "empty": ("ok", {"days": [], "recent": [], "next_before": "ignored"}),
        "old_shape": ("ok", {"days": []}),
        "missing": ("error", {"status": 404}),
        "postgres_only": ("error", {"status": 503, "askme": "askme_requires_postgresql"}),
        "unreadable": ("error", {"status": 503}),
        "ledger": ("error", {"status": 503, "askme": "settings_unreadable"}),
        "offline": ("error", {"status": 0}),
    }
    probe = "\n".join(
        [ASKME_SENDS_FAKE_DOM, constants]
        + [_function(script, name) for name in names]
        + [
            "async " + _function(script, "loadAskmeSends"),
            "async " + _function(script, "loadOlderAskmeSends"),
            f"const cases = {json.dumps(cases)}",
            "async function main() {",
            "  const out = {}",
            "  for (const [name, [kind, value]] of Object.entries(cases)) {",
            "    nodes['askme-sends'].hidden = true",
            "    nodes['askme-sends-body'].replaceChildren()",
            "    globalThis.request = async (url) => {",
            "      if (url !== '/v1/askme/shares?days=30') throw new Error(url)",
            "      if (kind === 'error') throw Object.assign(new Error('x'), value)",
            "      return value",
            "    }",
            "    await loadAskmeSends()",
            "    out[name] = shown()",
            "  }",
            "  console.log(JSON.stringify(out))",
            "}",
            "main()",
        ]
    )
    found = _node(probe)
    heads = ["Time", "Kinds of data", "Items", "Served by", "Attempts", "Cost", "Outcome"]
    data = found["data"]
    assert data["hidden"] is False and data["heads"] == heads
    assert [[text for _label, text in row] for row in data["rows"]] == [
        ["1 Dec 2026, 10:00", "Blood results, Medicines and supplements", "3", "ExampleHost", "1",
         "$0.0012", "Sent"],
        ["1 Dec 2026, 09:00", "Journal notes, Position", "2", "Not recorded", "0", "Not recorded",
         "Not sent; nothing left this PC"],
        ["1 Dec 2026, 08:00", "Not recorded", "Not recorded", "Not recorded", "2", "Not recorded",
         "Did not complete. Your data may have been sent."],
        ["Not recorded", "Sleep", "1", "Not recorded", "Not recorded", "Not recorded",
         "No outcome recorded. Your data may have been sent."],
        ["1 Dec 2026, 07:00", "Age and sex", "2", "OtherHost", "1", "$0.0001",
         ("Sent; the answer's provider or model could not be confirmed as the one asked for, "
          "so it was not used")],
        # m1: an outcome not known never shows 0 attempts.
        ["1 Dec 2026, 06:00", "Profile", "1", "Not recorded", "Not known", "Not recorded",
         "Outcome not known. Your data may have been sent."],
        ["1 Dec 2026, 05:00", "None of your records", "0", "ExampleHost", "1", "$0.0002", "Sent"],
        ["1 Dec 2026, 04:00", "None of your records; Details in your question", "0",
         "ExampleHost", "1", "$0.0002", "Sent"],
    ]  # fmt: skip
    assert "Not known" in data["missing"] and "0" not in data["missing"]
    # Every cell carries its column label for the stacked narrow layout.
    assert all([label for label, _text in row] == heads for row in data["rows"])
    # m5: no next_before (today's backend): the button is there but hidden.
    assert data["older"] == [{"text": "Show older", "hidden": True, "id": "askme-older"}]
    assert found["paged"]["older"] == [{"text": "Show older", "hidden": False, "id": "askme-older"}]
    assert found["empty"]["text"] == (
        "No Ask me question has been asked with Use my health data on from this PC."
    )
    assert found["empty"]["hidden"] is False and found["empty"]["older"] == []
    for name in ("old_shape", "missing", "postgres_only"):
        assert found[name]["hidden"] is True and found[name]["text"] == "", name
    # m4: any other failure shows the card with one line.
    for name in ("unreadable", "ledger", "offline"):
        assert found[name]["hidden"] is False, name
        assert found[name]["text"] == "The Ask me send log cannot be read right now.", name
    assert 'singleFlight("askme-sends", () => loadAskmeSends())' in script
    # The older page is asked for with the token only, and added under the rows shown.
    older = _function(script, "loadOlderAskmeSends")
    assert 'request("/v1/askme/shares?before=" + encodeURIComponent(askmeNext))' in older
    assert 'byId("askme-sends-body").querySelector("tbody")?.append(...rows)' in older
    page = (UI / "health_page.html").read_text(encoding="utf-8")
    assert ('<section class="health-card hs-sends" id="askme-sends" '
            'aria-labelledby="askme-sends-title" hidden>') in page  # fmt: skip
    assert ("Ask me questions asked with Use my health data on, newest first: when, which kinds "
            "of records and how many, and how each send ended. Questions asked with it off are "
            "not listed here; their text is still sent to OpenRouter. Questions and values are "
            "not shown here.") in page  # fmt: skip
    assert '<p class="feedback" id="askme-sends-status" role="status"></p>' in page
    render = _function(script, "renderAskmeSends") + _function(script, "askmeRow")
    assert "question" not in render.replace("Ask me question has been asked", "")


def test_the_interval_search_note_names_the_research_setting():
    """CONT-18-FIX-L: there is no System page switch for the interval search in this build."""
    script = (UI / "exam_plan_ui.js").read_text(encoding="utf-8")
    assert ('turnedOff: "The search for interval statements is turned off. It is turned on in the '
            'research settings (ai.intervals.enabled in research.json).",') in script  # fmt: skip
    assert "can be turned on from the System page" not in script


def test_the_system_page_update_command_is_the_full_line_of_section_10_1():
    """CONT-18-FIX-L: the update command sets APT_REFRESH and PHI_CHECKOUT, as
    CONTAINER_PLATFORM.md 10.1 does (Compose needs ${PHI_CHECKOUT:?})."""
    root = UI.parents[1]
    doc = (root / "docs" / "architecture" / "CONTAINER_PLATFORM.md").read_text(encoding="utf-8")
    row = next(line for line in doc.splitlines()
               if line.startswith("| First start, or apply an update | `"))  # fmt: skip
    line = row.split("`", 2)[1]
    page = (UI / "system_ui.html").read_text(encoding="utf-8")
    assert f"<p><code>{line}</code></p>" in page
    assert "$env:PHI_CHECKOUT = (Get-Location).Path;" in line
    assert "$env:APT_REFRESH = " in line
