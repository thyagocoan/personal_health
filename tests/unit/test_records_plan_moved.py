"""EXAMS-12: Medical records hands exam planning and the appointment reminder to Blood panels.

PANEL_EXAM_PLANNING.md section 2 and decision ED1: the "Plan next exams" checklist card and the
"Blood-test reminder" card leave the records sidebar; a link card names where they are now, the
old addresses open the Plan next exams tab, and the code that only served the cards is gone.
The browser side is in tests/integration/test_nav_records_browser.py.
"""

from __future__ import annotations

import re
from pathlib import Path

UI = Path(__file__).resolve().parents[2] / "src" / "api"
PAGE = (UI / "clinical_ui.html").read_text(encoding="utf-8")
SCRIPT = (UI / "clinical_ui.js").read_text(encoding="utf-8")
PANELS = (UI / "panels_ui.html").read_text(encoding="utf-8")


def _sidebar() -> str:
    start = PAGE.index('<div class="sidebar">')
    return PAGE[start : PAGE.index("</main>", start)]


def test_the_sidebar_links_to_plan_next_exams_on_blood_panels():
    sidebar = _sidebar()
    card = sidebar[: sidebar.index('<section class="health-card coverage"')]
    assert '<h2 id="plan-moved-title">Plan next exams</h2>' in card
    assert '<a href="/panels#plan">Plan next exams is on Blood panels</a>' in card
    assert (
        '<p class="hint">Test requests you save here still add their tests to it. Your '
        "appointment reminder is set there too.</p>"
    ) in card
    # The card takes the checklist's place, above Exam coverage, which stays.
    assert sidebar.count('<section class="health-card') == 2
    assert 'id="coverage-title">Exam coverage</h2>' in sidebar
    # The in-page link goes to the tab too.
    assert '<a href="/panels#plan">Plan next exams (Blood panels)</a>' in PAGE
    assert "Exam checklist" not in PAGE


def test_nothing_of_the_old_cards_is_left_on_the_page():
    for marker in (
        'id="followup"', 'id="followup-title"', 'id="followup-form"', 'id="booking-note"',
        'id="followup-calendar"', 'id="plan-title"', 'id="reminder-form"', 'id="reminder-entry"',
        'id="next-test"', 'id="next-date"', 'id="remove-reminder"', 'id="calendar-link"',
        "/v1/clinical/reminder.ics", "Blood-test reminder", "Add to checklist",
        ".checklist", ".calendar-link", ".reminder-actions", "#followup-calendar",
    ):  # fmt: skip
        assert marker not in PAGE, marker


def test_the_script_keeps_no_code_that_only_served_the_cards():
    for name in (
        "renderFollowup", "renderReminder", "loadBooking", "bookingNode", "intervalForm",
        "updateInterval", "toggleFollowup", "replaceFollowup", "openInterval", "intervalUnits",
        "millisecondsPerDay", "/v1/panels/booking", '"/followup', '"/reminder', "followup-form",
        "reminder-form", "next-date",
    ):  # fmt: skip
        assert name not in SCRIPT, name
    # Removing a request still names the plan items it takes with it (read from /status).
    assert '" it added to Plan next exams on Blood panels "' in SCRIPT
    assert "clinicalRecords.followup" in SCRIPT
    assert (
        "You can set the interval agreed with your clinician on Blood panels, under Plan next "
        "exams."
    ) in SCRIPT
    assert "refresh the checklist" not in SCRIPT
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert unsafe not in SCRIPT, unsafe


def test_old_addresses_open_the_plan_tab_and_replace_the_address():
    moved = SCRIPT[SCRIPT.index("const movedAddresses = new Map([") :]
    moved = moved[: moved.index("])\n") + 3]
    assert dict(re.findall(r'\["([\w-]+)", "([^"]+)"\]', moved)) == {
        "followup-title": "/panels#plan",
        "plan-title": "/panels#reminder-title",
    }
    follow = SCRIPT[SCRIPT.index("function followMovedAddress() {") :]
    follow = follow[: follow.index("\n}\n")]
    assert "location.replace(target)" in follow
    # At load, before the records are asked for, and on every later hash change.
    assert SCRIPT.rstrip().endswith("if (!followMovedAddress()) loadRecords()")
    assert 'window.addEventListener("hashchange", () => {\n  if (followMovedAddress()) return' in (
        SCRIPT
    )
    # Both targets exist on Blood panels, inside the Plan next exams tab.
    plan = PANELS.index('<div id="plan" role="tabpanel"')
    assert PANELS.index('id="reminder-title"') > plan
    assert '{ hash: "plan", tab: byId("tab-plan"), panel: byId("plan") }' in (
        UI / "panels_ui.js"
    ).read_text(encoding="utf-8")
