"""Repeat intervals quoted from test requests, the checklist that follows them, the calendar
export, and number styles on the results view. All text here is synthetic."""

import importlib.util
import json
import secrets
import sqlite3
import sys
from calendar import monthrange
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from test_personal_clinical import PDF, app_for, request, review_of, upload, use_review

from api import clinical_exams, panel_crosscheck
from api.personal_clinical import ClinicalStore, add_interval, fold_line, repeat_rule

BASE = "/v1/clinical"


def interval_of(text, key=None):
    findings = clinical_exams.classify_exam_text(text)
    exams = {exam["key"]: exam for exam in findings["request_exams"]}
    return exams[key or next(iter(exams))]["interval"], findings


# ---------------------------------------------------------------- extraction


@pytest.mark.parametrize(
    ("written", "every", "unit"),
    [
        ("a cada 6 meses", 6, "months"),
        ("A CADA 6 MESES", 6, "months"),
        ("a cada 15 dias", 15, "days"),
        ("a cada 2 semanas", 2, "weeks"),
        ("a cada 1 ano", 1, "years"),
        ("a cada seis meses", 6, "months"),
        ("a cada mês", 1, "months"),
        ("de 3 em 3 meses", 3, "months"),
        ("de quatro em quatro meses", 4, "months"),
        ("6/6 meses", 6, "months"),
        ("12/12 meses", 12, "months"),
        ("repetir em 3 meses", 3, "months"),
        ("Repetir após 3 meses", 3, "months"),
        ("controle em 6 meses", 6, "months"),
        ("retorno em 6 meses", 6, "months"),
        ("mensal", 1, "months"),
        ("bimestral", 2, "months"),
        ("Trimestral", 3, "months"),
        ("quadrimestral", 4, "months"),
        ("SEMESTRAL", 6, "months"),
        ("anual", 1, "years"),
        ("uma vez por ano", 1, "years"),
        ("Uma vez ao ano", 1, "years"),
        ("every 3 months", 3, "months"),
        ("every 10 days", 10, "days"),
        ("every 2 weeks", 2, "weeks"),
        ("every 2 years", 2, "years"),
        ("every six months", 6, "months"),
        ("Every month", 1, "months"),
        ("monthly", 1, "months"),
        ("quarterly", 3, "months"),
        ("annually", 1, "years"),
        ("yearly", 1, "years"),
        ("once a year", 1, "years"),
    ],
)
def test_every_written_interval_form_is_read_with_its_own_spelling(written, every, unit):
    interval, _ = interval_of(f"Pedido de exames\nFerritina - {written}\n")
    assert interval == {
        "every": every,
        "unit": unit,
        "source_text": written,
        "source_page": 1,
        "scope": "exam",
    }


def test_an_english_request_and_a_later_page_keep_the_page_of_the_phrase():
    interval, findings = interval_of(
        "Requested tests\nFull blood count\n\fFerritin every 3 months\n"
    )
    assert findings["language"] == "en"
    assert interval_of(
        "Requested tests\nFull blood count\n\fFerritin every 3 months\n", "ferritin"
    )[0] == {
        "every": 3,
        "unit": "months",
        "source_text": "every 3 months",
        "source_page": 2,
        "scope": "exam",
    }
    assert interval is None and findings["request_interval"] is None


def test_a_header_or_footer_interval_covers_the_whole_request():
    for text, quoted in (
        ("Pedido de exames\nHemograma\nFerritina\nExames a cada 6 meses\n", "a cada 6 meses"),
        ("Pedido de exames\nHemograma\nFerritina\nRepetir todos em 6 meses\n", None),
        ("Solicito os seguintes exames (semestral):\nHemograma\nFerritina\n", "semestral"),
        ("Pedido de exames\nHemograma\nFerritina\nObservações: controle em 6 meses\n", None),
        # Layout indentation does not turn wording about all the tests into an item note.
        ("Pedido de exames\nHemograma\nFerritina\n        Exames a cada 6 meses\n", None),
    ):
        findings = clinical_exams.classify_exam_text(text)
        intervals = [exam["interval"] for exam in findings["request_exams"]]
        assert len(intervals) == 2 and intervals[0] == intervals[1] == findings["request_interval"]
        assert (intervals[0]["every"], intervals[0]["unit"], intervals[0]["scope"]) == (
            6,
            "months",
            "request",
        )
        if quoted:
            assert intervals[0]["source_text"] == quoted
        assert findings["interval_ambiguities"] == []


def test_an_interval_written_for_one_exam_beats_the_one_for_the_request():
    findings = clinical_exams.classify_exam_text(
        "SOLICITAÇÃO DE EXAMES\n"
        "1. Hemograma completo\n"
        "2. Ferritina - a cada 3 meses\n"
        "3. TSH\n"
        "     controle em 12 meses\n"
        "4. Glicemia de jejum\n"
        "Exames a cada 6 meses\n"
    )
    found = {
        exam["key"]: (
            exam["interval"]["every"],
            exam["interval"]["unit"],
            exam["interval"]["scope"],
        )
        for exam in findings["request_exams"]
    }
    assert found == {
        "full_blood_count": (6, "months", "request"),
        "ferritin": (3, "months", "exam"),
        # The indented line belongs to the exam above it only.
        "tsh": (12, "months", "exam"),
        "glucose": (6, "months", "request"),
    }


def test_different_intervals_on_one_line_follow_their_own_part_of_it():
    findings = clinical_exams.classify_exam_text(
        "Pedido de exames\nHemograma anual, ferritina semestral\nTSH, zinco\n"
    )
    found = {exam["key"]: exam["interval"] for exam in findings["request_exams"]}
    assert (found["full_blood_count"]["every"], found["full_blood_count"]["unit"]) == (1, "years")
    assert found["full_blood_count"]["source_text"] == "anual"
    assert (found["ferritin"]["every"], found["ferritin"]["unit"]) == (6, "months")
    assert found["tsh"] is None and found["zinc"] is None
    mixed = clinical_exams.classify_exam_text(
        "Pedido de exames\nHemograma, ferritina anual e TSH semestral\n"
    )
    found = {exam["key"]: exam["interval"] for exam in mixed["request_exams"]}
    # A part with two intervals, or none beside two others, gets none.
    assert set(found.values()) == {None}
    assert {item["exam_key"] for item in mixed["interval_ambiguities"]} == {
        "full_blood_count",
        "ferritin",
        "tsh",
    }


def test_conflicting_intervals_are_reported_and_never_chosen_between():
    findings = clinical_exams.classify_exam_text(
        "Pedido de exames\nHemograma\nFerritina\nRepetir todos em 3 meses\nExames semestrais\n"
    )
    assert [exam["interval"] for exam in findings["request_exams"]] == [None, None]
    assert findings["request_interval"] is None
    assert findings["interval_ambiguities"] == [
        {"scope": "request", "phrases": ["Repetir todos em 3 meses", "semestrais"]}
    ]
    # The same length written twice is no conflict: the first phrase is quoted.
    same = clinical_exams.classify_exam_text(
        "Pedido de exames (semestral)\nHemograma\nExames a cada 6 meses\n"
    )
    assert same["request_interval"]["source_text"] == "semestral"
    assert (
        clinical_exams.classify_exam_text(
            "Pedido de exames anual\nHemograma\nExames a cada 12 meses\n"
        )["request_interval"]["source_text"]
        == "anual"
    )
    # Two intervals for one exam cancel each other; the request's interval does not step in.
    item = clinical_exams.classify_exam_text(
        "Pedido de exames\nFerritina a cada 3 meses\n    controle em 6 meses\nHemograma\n"
        "Exames anuais\n"
    )
    found = {exam["key"]: exam["interval"] for exam in item["request_exams"]}
    assert found["ferritin"] is None and found["full_blood_count"]["every"] == 1
    assert item["interval_ambiguities"] == [
        {
            "scope": "exam",
            "exam_key": "ferritin",
            "phrases": ["a cada 3 meses", "controle em 6 meses"],
        }
    ]


def test_a_bare_interval_between_listed_exams_is_left_to_the_owner():
    findings = clinical_exams.classify_exam_text(
        "Pedido de exames\nHemograma\nA cada 6 meses\nFerritina\n"
    )
    assert [exam["interval"] for exam in findings["request_exams"]] == [None, None]
    assert findings["interval_ambiguities"] == [
        {"scope": "position", "phrases": ["A cada 6 meses"]}
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Pedido de exames\nHemograma\nFerritina\n",
        # A return visit alone is an appointment, not a repeat interval for the tests.
        "Pedido de exames\nHemograma\nRetorno em 30 dias\n",
        "Pedido de exames\nHemograma\nNão repetir a cada 6 meses\n",
        "Pedido de exames\nHemograma\nHistórico: hemograma a cada 6 meses\n",
        "Pedido de exames\nHemograma - a cada 90 meses\n",
        "Pedido de exames\nHemograma - a cada 800 dias\n",
        "Pedido de exames\nHemograma - de 3 em 6 meses\n",
        "Pedido de exames\nHemograma - 6/3 meses\n",
        "Pedido de exames\nHemograma\nData: 12/03/2026\n",
        "Pedido de exames\nHemograma manual\n",
    ],
)
def test_without_a_clear_interval_in_the_request_none_is_given(text):
    findings = clinical_exams.classify_exam_text(text)
    assert findings["request_exams"]
    assert {exam["interval"] for exam in findings["request_exams"]} == {None}
    assert findings["request_interval"] is None


def test_a_return_visit_tied_to_the_tests_sets_the_interval():
    interval, _ = interval_of("Pedido de exames\nHemograma\nRetorno com exames em 2 meses\n")
    assert interval["every"] == 2 and interval["scope"] == "request"
    assert interval["source_text"] == "Retorno com exames em 2 meses"


@pytest.mark.parametrize(
    ("language", "printed", "style"),
    [
        ("pt", [], "comma-decimal"),
        ("en", [], "point-decimal"),
        (None, [], None),
        (None, ["13,7", "4.500"], "comma-decimal"),
        (None, ["0.80"], "point-decimal"),
        ("pt", ["0.80"], None),
        ("en", ["13,7"], "comma-decimal"),
        (None, ["13,7", "0.80"], None),
        (None, ["4.500", "250"], None),
        ("pt", ["1.234,56"], "comma-decimal"),
    ],
)
def test_number_style_follows_unambiguous_values_then_the_language(language, printed, style):
    assert clinical_exams.number_style(language, printed) == style


def test_the_extractor_records_the_language_and_number_style_of_a_report():
    portuguese = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nData da coleta: 11/02/2026\nLeucócitos 6.200 células/mm³\n"
        "Plaquetas 250.000 células/mm³\n"
    )
    assert portuguese["language"] == "pt" and portuguese["number_style"] == "comma-decimal"
    english = clinical_exams.classify_exam_text(
        "Pathology report\nThe results of the tests for the patient\nGlucose 5.4 mmol/L\n"
        "Ferritin 80 ng/mL\n"
    )
    assert english["language"] == "en" and english["number_style"] == "point-decimal"


# ---------------------------------------------------------------- /panels numbers


@pytest.mark.parametrize(
    ("value", "style", "number"),
    [
        ("6.200", "comma-decimal", 6200.0),
        ("250.000", "comma-decimal", 250000.0),
        ("1.250.000", "comma-decimal", 1250000.0),
        ("1.234,56", "comma-decimal", 1234.56),
        ("0.80", "comma-decimal", 0.8),
        ("1,234", "comma-decimal", None),
        ("6.200", "point-decimal", None),
        ("6.200", None, None),
        ("< 6.200", "comma-decimal", None),
    ],
)
def test_a_thousands_point_has_one_meaning_only_in_a_comma_decimal_document(value, style, number):
    assert panel_crosscheck.numeric_value(value, style) == number


def test_the_number_style_never_loosens_the_comparison_of_two_readings():
    assert not panel_crosscheck.values_agree("4.500", "4,5")
    assert panel_crosscheck.values_agree("4.500", "4500")
    bounds = panel_crosscheck.parse_reference("3.500 a 10.000", "/mm³", "comma-decimal")
    assert (bounds["low"], bounds["high"]) == (3500, 10000)
    assert panel_crosscheck.reference_flag("6.200", bounds, "comma-decimal") == "within"
    assert panel_crosscheck.reference_flag("12.000", bounds, "comma-decimal") == "above"
    assert panel_crosscheck.parse_reference("3.500 a 10.000", "/mm³", "point-decimal") is None


def store_for(tmp_path):
    (tmp_path / "store-key").write_bytes(secrets.token_bytes(32))
    return ClinicalStore(tmp_path)


DOCUMENT = {
    "title": "Synthetic title",
    "filename": "synthetic.pdf",
    "media_type": "application/pdf",
}
WHITE_CELLS = (
    "Laudo laboratorial\nData da coleta: 11/02/2026\n"
    "Leucócitos 6.200 células/mm³ 3.500 a 10.000\n"
    "Hemoglobina 13,7 g/dL\n"
)


def test_panels_read_each_result_with_the_number_style_of_its_report(tmp_path):
    store = store_for(tmp_path)
    review = review_of(WHITE_CELLS)
    lab, _ = store.capture_document(
        {**DOCUMENT, "category": "lab", "date": "2026-02-11", "_review": review}, PDF + b"lab"
    )
    assert store.save_review(lab["id"], review["candidates"], "2026-02-11") == 2
    store.save_entry({"date": "2026-03-01", "name": "Leucócitos", "value": "7.100", "unit": ""})
    # A review saved before the style was recorded is read from its own values.
    older = {key: value for key, value in review.items() if key not in {"number_style", "language"}}
    old_lab, _ = store.capture_document(
        {**DOCUMENT, "category": "lab", "date": "2026-01-05", "_review": older}, PDF + b"old"
    )
    assert store.save_review(old_lab["id"], older["candidates"][:1], "2026-01-05") == 1
    view = store.panels()
    rows = {
        (row["date"], row["value"]): row
        for group in view["groups"]
        for test in group["tests"]
        for row in test["results"]
    }
    current = rows[("2026-02-11", "6.200")]
    assert (current["numeric"], current["flag"], current["number_style"]) == (
        6200.0,
        "within",
        "comma-decimal",
    )
    assert (current["reference_low"], current["reference_high"]) == (3500.0, 10000.0)
    assert rows[("2026-01-05", "6.200")]["numeric"] == 6200.0
    # A value typed by the owner has no report to say how it writes numbers.
    typed = rows[("2026-03-01", "7.100")]
    assert typed["numeric"] is None and typed["number_style"] is None
    # Stored values are never rewritten.
    assert {result["value"] for result in store.results()} == {"6.200", "13,7", "7.100"}
    summaries = {document["id"]: document for document in store.status()["documents"]}
    assert summaries[lab["id"]]["number_style"] == "comma-decimal"
    assert summaries[old_lab["id"]]["number_style"] == "comma-decimal"


def test_the_panels_route_uses_the_number_style_of_the_report(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(WHITE_CELLS))
    app = app_for(tmp_path)
    _, record = upload(app)
    assert record["number_style"] == "comma-decimal"
    approval = {"date": "2026-02-11", "indices": [0]}
    review = f"{BASE}/documents/{record['id']}/review"
    assert json.loads(request(app, "POST", review, data=approval)[2]) == {"saved": 1}
    view = json.loads(request(app, "GET", BASE + "/panels")[2])
    row = view["groups"][0]["tests"][0]["results"][0]
    assert (row["value"], row["numeric"], row["number_style"]) == ("6.200", 6200.0, "comma-decimal")


# ---------------------------------------------------------------- dates


@pytest.mark.parametrize(
    ("start", "every", "unit", "expected"),
    [
        ("2027-01-31", 1, "months", "2027-02-28"),
        ("2028-01-31", 1, "months", "2028-02-29"),
        ("2026-08-31", 6, "months", "2027-02-28"),
        ("2026-11-30", 3, "months", "2027-02-28"),
        ("2026-12-15", 1, "months", "2027-01-15"),
        ("2026-03-31", 1, "months", "2026-04-30"),
        ("2028-02-29", 1, "years", "2029-02-28"),
        ("2028-02-29", 4, "years", "2032-02-29"),
        ("2026-02-11", 12, "months", "2027-02-11"),
        ("2026-12-25", 10, "days", "2027-01-04"),
        ("2028-02-25", 2, "weeks", "2028-03-10"),
    ],
)
def test_next_due_uses_calendar_arithmetic(start, every, unit, expected):
    assert add_interval(date.fromisoformat(start), every, unit).isoformat() == expected


@pytest.mark.parametrize(
    ("start", "every", "unit", "rule"),
    [
        ("2026-08-11", 6, "months", "RRULE:FREQ=MONTHLY;INTERVAL=6"),
        ("2026-08-11", 10, "days", "RRULE:FREQ=DAILY;INTERVAL=10"),
        ("2026-08-11", 2, "weeks", "RRULE:FREQ=WEEKLY;INTERVAL=2"),
        ("2026-08-11", 1, "years", "RRULE:FREQ=YEARLY;INTERVAL=1"),
        (
            "2027-01-31",
            1,
            "months",
            "RRULE:FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30,31;BYSETPOS=-1",
        ),
        (
            "2028-02-29",
            1,
            "years",
            "RRULE:FREQ=YEARLY;INTERVAL=1;BYMONTH=2;BYMONTHDAY=28,29;BYSETPOS=-1",
        ),
    ],
)
def test_repeat_rule_matches_the_calendar_arithmetic(start, every, unit, rule):
    assert repeat_rule(date.fromisoformat(start), every, unit) == rule


@pytest.mark.parametrize(
    ("start", "every", "unit", "anchor_day", "rule"),
    [
        # A 31 January anchor: the next due date is 28 February, the series stays month-end.
        (
            "2027-02-28",
            1,
            "months",
            31,
            "RRULE:FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30,31;BYSETPOS=-1",
        ),
        (
            "2027-02-28",
            1,
            "months",
            30,
            "RRULE:FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30;BYSETPOS=-1",
        ),
        (
            "2029-02-28",
            1,
            "years",
            29,
            "RRULE:FREQ=YEARLY;INTERVAL=1;BYMONTH=2;BYMONTHDAY=28,29;BYSETPOS=-1",
        ),
        ("2027-02-28", 1, "months", None, "RRULE:FREQ=MONTHLY;INTERVAL=1"),
        ("2027-02-28", 1, "months", 28, "RRULE:FREQ=MONTHLY;INTERVAL=1"),
        ("2027-02-28", 10, "days", 31, "RRULE:FREQ=DAILY;INTERVAL=10"),
    ],
)
def test_repeat_rule_follows_the_anchor_day_of_the_interval(start, every, unit, anchor_day, rule):
    assert repeat_rule(date.fromisoformat(start), every, unit, anchor_day) == rule


def expand_month_end(rule_days: list[int], first: date, count: int) -> list[date]:
    """Expand a monthly BYMONTHDAY ... BYSETPOS=-1 rule the way a calendar client would."""
    found, year, month = [], first.year, first.month
    while len(found) < count:
        last = monthrange(year, month)[1]
        days = [day for day in rule_days if day <= last]
        found.append(date(year, month, max(days)))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return found


def test_a_month_end_anchor_keeps_the_calendar_on_month_ends(tmp_path):
    store = store_for(tmp_path)
    save_request(store, "Pedido de exames\nFerritina\n", "2027-01-31", PDF)
    item = checklist(store)["ferritin"]
    store.update_followup(item["id"], override={"every": 1, "unit": "months"})
    assert checklist(store)["ferritin"]["next_due"] == "2027-02-28"
    (event,) = events(store.calendar().encode())
    assert event["DTSTART;VALUE=DATE"] == "20270228"
    assert event["RRULE"] == "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30,31;BYSETPOS=-1"
    # The occurrences match the checklist arithmetic from the 31 January anchor.
    anchor = date(2027, 1, 31)
    expected = [add_interval(anchor, months, "months") for months in range(1, 7)]
    assert expand_month_end([28, 29, 30, 31], date(2027, 2, 28), 6) == expected
    assert expected[1] == date(2027, 3, 31)
    # Exporting again changes nothing; the anchor day is kept with the saved entry.
    assert events(store.calendar().encode()) == [event]
    with closing(store._connect()) as connection:
        saved = store._read_entries(connection, "calendar_events")
    assert [state["event"]["anchor_day"] for state in saved.values()] == [31]


def test_an_entry_whose_anchor_is_not_clamped_is_stored_as_before(tmp_path):
    store = store_for(tmp_path)
    save_request(store, "Pedido de exames\nFerritina a cada 2 semanas\n", "2026-02-11", PDF)
    first = events(store.calendar().encode())[0]
    with closing(store._connect()) as connection:
        (state,) = store._read_entries(connection, "calendar_events").values()
    assert "anchor_day" not in state["event"]
    assert events(store.calendar().encode())[0]["SEQUENCE"] == first["SEQUENCE"] == "0"


@pytest.mark.parametrize(
    "line",
    [
        "SUMMARY:short",
        "DESCRIPTION:" + "a" * 63,
        "DESCRIPTION:" + "a" * 64,
        "DESCRIPTION:" + "a" * 300,
        "DESCRIPTION:" + "\u00e9" * 100,
        "DESCRIPTION:" + "a" + "\u20ac" * 60,
        "DESCRIPTION:" + "ab" + "\U0001f600" * 40,
        "",
    ],
)
def test_calendar_lines_fold_at_75_octets_between_characters(line):
    folded = fold_line(line)
    physical = folded.split("\r\n")
    assert all(len(part.encode()) <= 75 for part in physical)
    assert all(part.startswith(" ") for part in physical[1:])
    # Every physical line is whole UTF-8, and unfolding gives the line back.
    for part in physical:
        part.encode().decode("utf-8")
    assert folded.replace("\r\n ", "") == line
    assert (len(physical) == 1) == (len(line.encode()) <= 75)


def test_every_line_of_the_calendar_file_is_at_most_75_octets(tmp_path):
    store = store_for(tmp_path)
    save_request(store, REQUEST_TEXT, "2026-02-11", PDF)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 28})
    export = store.calendar()
    assert export.endswith("END:VCALENDAR\r\n")
    physical = export.split("\r\n")
    assert max(len(part.encode()) for part in physical) <= 75
    # The description is longer than one line, so the file really folds.
    assert any(part.startswith(" ") for part in physical)
    found = events(export.encode())
    described = next(event["DESCRIPTION"] for event in found if "DESCRIPTION" in event)
    assert described.startswith("Repeat interval taken from a saved test request.")
    assert described.endswith("Open Personal Health for the details.")


# ---------------------------------------------------------------- checklist


REQUEST_TEXT = (
    "Pedido de exames\n1. Hemograma completo\n2. Ferritina - a cada 3 meses\n3. TSH\n"
    "Exames a cada 6 meses\n"
)


def save_request(store, text, day, content):
    saved, _ = store.capture_document(
        {**DOCUMENT, "category": "request", "date": day, "_review": review_of(text)}, content
    )
    return saved["id"]


def checklist(store):
    return {item["exam_key"]: item for item in store.status()["followup"] if item["exam_key"]}


def test_status_lists_each_requested_exam_with_its_quoted_interval(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(REQUEST_TEXT))
    app = app_for(tmp_path)
    _, record = upload(app, category="request", date="2026-02-11")
    plan = json.loads(request(app, "GET", BASE + "/status")[2])["followup"]
    items = {item["exam_key"]: item for item in plan}
    ferritin = items["ferritin"]
    assert ferritin == {
        "id": ferritin["id"],
        "label": "Ferritin",
        "status": "recommended",
        "document_id": record["id"],
        "exam_key": "ferritin",
        "source_document": {"id": record["id"], "title": "Synthetic report", "date": "2026-02-11"},
        "also_requested_in": [],
        "recurrence": {
            "every": 3,
            "unit": "months",
            "source_text": "a cada 3 meses",
            "source_page": 1,
            "scope": "exam",
            "document_id": record["id"],
            "document_date": "2026-02-11",
        },
        "override": None,
        "recurrence_source": "document",
        "next_due": "2026-05-11",
        "last_result_date": None,
    }
    assert items["tsh"]["recurrence"]["scope"] == "request"
    assert items["tsh"]["recurrence"]["source_text"] == "a cada 6 meses"
    assert items["tsh"]["next_due"] == "2026-08-11"


def test_a_saved_result_moves_next_due_and_removing_it_moves_it_back(tmp_path):
    store = store_for(tmp_path)
    save_request(store, REQUEST_TEXT, "2026-02-11", PDF + b"order")
    assert checklist(store)["ferritin"]["next_due"] == "2026-05-11"
    # A result from before the request does not move the date, but is shown.
    older = store.save_entry({"date": "2026-01-02", "name": "Ferritina", "value": "80", "unit": ""})
    item = checklist(store)["ferritin"]
    assert (item["next_due"], item["last_result_date"]) == ("2026-05-11", "2026-01-02")
    newer = store.save_entry({"date": "2026-05-31", "name": "Ferritina", "value": "70", "unit": ""})
    item = checklist(store)["ferritin"]
    assert (item["next_due"], item["last_result_date"]) == ("2026-08-31", "2026-05-31")
    # Results only count for the exam they belong to.
    assert checklist(store)["tsh"]["next_due"] == "2026-08-11"
    assert store.delete_entry(newer["id"], document=False)
    item = checklist(store)["ferritin"]
    assert (item["next_due"], item["last_result_date"]) == ("2026-05-11", "2026-01-02")
    assert store.delete_entry(older["id"], document=False)
    assert checklist(store)["ferritin"]["last_result_date"] is None


def test_results_of_the_tests_in_a_requested_panel_count_for_the_panel(tmp_path):
    store = store_for(tmp_path)
    save_request(store, REQUEST_TEXT, "2026-02-11", PDF + b"order")
    review = review_of(WHITE_CELLS)
    lab, _ = store.capture_document(
        {**DOCUMENT, "category": "lab", "date": "2026-07-01", "_review": review}, PDF + b"lab"
    )
    store.save_review(lab["id"], review["candidates"], "2026-07-01")
    item = checklist(store)["full_blood_count"]
    assert (item["last_result_date"], item["next_due"]) == ("2026-07-01", "2027-01-01")


def test_without_a_date_or_an_interval_there_is_no_next_due(tmp_path):
    store = store_for(tmp_path)
    save_request(store, "Pedido de exames\nFerritina\n", "2026-02-11", PDF + b"plain")
    save_request(store, "Pedido de exames\nTSH a cada 6 meses\n", None, PDF + b"undated")
    items = checklist(store)
    assert items["ferritin"]["recurrence"] is None and items["ferritin"]["next_due"] is None
    assert items["ferritin"]["recurrence_source"] is None
    assert items["tsh"]["recurrence"]["every"] == 6 and items["tsh"]["next_due"] is None
    assert items["tsh"]["source_document"]["date"] is None
    store.save_entry({"date": "2026-04-01", "name": "TSH", "value": "2,1", "unit": "mUI/L"})
    assert checklist(store)["tsh"]["next_due"] == "2026-10-01"


def test_the_same_exam_in_several_requests_follows_the_newest(tmp_path):
    store = store_for(tmp_path)
    older = save_request(store, "Pedido de exames\nFerritina a cada 3 meses\n", "2026-01-10", PDF)
    newer = save_request(
        store, "Pedido de exames\nFerritina a cada 6 meses\nTSH\n", "2026-03-01", PDF + b"new"
    )
    items = checklist(store)
    ferritin = items["ferritin"]
    assert ferritin["document_id"] == newer and ferritin["also_requested_in"] == [older]
    assert ferritin["recurrence"]["every"] == 6 and ferritin["next_due"] == "2026-09-01"
    assert ferritin["source_document"]["date"] == "2026-03-01"
    assert [item["exam_key"] for item in store.status()["followup"]].count("ferritin") == 1
    # Without the newer request the older one decides again.
    assert store.delete_entry(newer, document=True)
    ferritin = checklist(store)["ferritin"]
    assert ferritin["document_id"] == older and ferritin["also_requested_in"] == []
    assert ferritin["recurrence"]["every"] == 3 and ferritin["next_due"] == "2026-04-10"


def test_items_saved_before_recommendations_read_as_before(tmp_path):
    store = store_for(tmp_path)
    earlier = review_of("Pedido de exames\nFerritina\n", version=2)
    for exam in earlier["request_exams"]:
        exam.pop("interval")
    for field in ("request_interval", "interval_ambiguities", "language", "number_style"):
        earlier.pop(field)
    document, _ = store.capture_document(
        {**DOCUMENT, "category": "request", "date": "2026-02-11", "_review": earlier}, PDF
    )
    item = next(iter(checklist(store).values()))
    # The status saved by the earlier version still means open.
    store.update_followup(item["id"], "requested")
    item = checklist(store)["ferritin"]
    assert item["status"] == "recommended" and item["document_id"] == document["id"]
    assert item["recurrence"] is None and item["next_due"] is None


def patch(app, item, body, **options):
    return request(app, "PATCH", f"{BASE}/followup/{item}", data=body, **options)


def test_the_owner_can_set_and_clear_a_repeat_interval(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(REQUEST_TEXT))
    app = app_for(tmp_path)
    upload(app, category="request", date="2026-02-11")
    added = json.loads(request(app, "POST", BASE + "/followup", data={"label": "Synthetic"})[2])
    items = {
        item["exam_key"]: item
        for item in json.loads(request(app, "GET", BASE + "/status")[2])["followup"]
    }
    ferritin = items["ferritin"]["id"]
    assert patch(app, ferritin, {"every": 2, "unit": "months"}, origin=None)[0] == 403
    for invalid in (
        {},
        {"every": 0, "unit": "months"},
        {"every": 61, "unit": "months"},
        {"every": 731, "unit": "days"},
        {"every": 105, "unit": "weeks"},
        {"every": 6, "unit": "years"},
        {"every": True, "unit": "months"},
        {"every": "3", "unit": "months"},
        {"every": 2.0, "unit": "months"},
        {"every": 3, "unit": "fortnights"},
        {"every": 3},
        {"unit": "months"},
        {"every": None, "unit": "months"},
        {"every": 3, "unit": "months", "note": "synthetic"},
        {"status": "unknown"},
    ):
        assert patch(app, ferritin, invalid)[0] == 422, invalid
    # Items without an exam cannot repeat.
    assert patch(app, added["id"], {"every": 3, "unit": "months"})[0] == 422
    assert patch(app, "0" * 32, {"every": 3, "unit": "months"})[0] == 404
    for limit in ({"every": 60, "unit": "months"}, {"every": 1, "unit": "days"}):
        assert patch(app, ferritin, limit)[0] == 200

    changed = patch(app, ferritin, {"every": 2, "unit": "weeks"})
    assert changed[0] == 200
    item = json.loads(changed[2])
    assert item["override"] == {"every": 2, "unit": "weeks"}
    assert item["recurrence_source"] == "owner" and item["next_due"] == "2026-02-25"
    # The interval quoted from the request is kept beside the owner's.
    assert item["recurrence"]["source_text"] == "a cada 3 meses"
    # A status change keeps the owner's interval.
    item = json.loads(patch(app, ferritin, {"status": "completed"})[2])
    assert item["status"] == "completed" and item["override"] == {"every": 2, "unit": "weeks"}
    cleared = json.loads(patch(app, ferritin, {"every": None})[2])
    assert cleared["override"] is None and cleared["recurrence_source"] == "document"
    assert cleared["next_due"] == "2026-05-11" and cleared["status"] == "completed"

    # An exam without a quoted interval gets one only from the owner.
    store = ClinicalStore(tmp_path)
    save_request(store, "Pedido de exames\nZinco\n", "2026-03-01", PDF + b"plain")
    zinc = checklist(store)["zinc"]
    assert zinc["recurrence"] is None and zinc["next_due"] is None
    item = json.loads(patch(app, zinc["id"], {"every": 1, "unit": "years"})[2])
    assert item["recurrence_source"] == "owner" and item["next_due"] == "2027-03-01"


def test_the_placeholder_for_an_unread_request_cannot_repeat(tmp_path):
    store = store_for(tmp_path)
    save_request(store, "Pedido de exames\nConforme conversado\n", "2026-02-11", PDF)
    item = store.status()["followup"][0]
    assert item["label"] == "Review this test request" and item["exam_key"] is None
    assert item["status"] == "recommended" and item["recurrence"] is None
    with pytest.raises(Exception) as refused:
        store.update_followup(item["id"], override={"every": 3, "unit": "months"})
    assert refused.value.status_code == 422


def test_refresh_after_the_extractor_change_adds_intervals_and_keeps_owner_choices(tmp_path):
    store = store_for(tmp_path)
    earlier = {
        key: value
        for key, value in review_of("Pedido de exames\nFerritina\nTSH\nVitamina D\n").items()
        if key != "version"
    }
    for exam in earlier["request_exams"]:
        exam.pop("interval")
    store.capture_document(
        {**DOCUMENT, "category": "request", "date": "2026-02-11", "_review": earlier}, PDF
    )
    items = checklist(store)
    store.update_followup(items["ferritin"]["id"], "completed")
    store.update_followup(items["tsh"]["id"], override={"every": 1, "unit": "years"})
    store.update_followup(items["vitamin_d"]["id"], override={"every": 2, "unit": "months"})

    def inspect(raw, *, private_directory):
        return review_of("Pedido de exames\nFerritina\nTSH\nExames a cada 6 meses\n")

    # Vitamin D is no longer listed: its item goes, and the owner's interval with it is counted.
    assert dict(store.refresh_reviews(inspect)) == {
        "pdfs": 1,
        "refreshed": 1,
        "override_dropped": 1,
    }
    items = checklist(store)
    assert set(items) == {"ferritin", "tsh"}
    assert items["ferritin"]["status"] == "completed"
    assert items["ferritin"]["recurrence"]["source_text"] == "a cada 6 meses"
    assert items["tsh"]["override"] == {"every": 1, "unit": "years"}
    assert items["tsh"]["recurrence"]["every"] == 6 and items["tsh"]["next_due"] == "2027-02-11"
    assert dict(store.refresh_reviews(inspect)) == {"pdfs": 1, "current": 1}


# ---------------------------------------------------------------- calendar


def events(export: bytes) -> list[dict]:
    found = []
    # Unfold RFC 5545 continuation lines first.
    for block in export.decode().replace("\r\n ", "").split("BEGIN:VEVENT\r\n")[1:]:
        lines = block.split("END:VEVENT")[0].split("BEGIN:VALARM")[0].split("\r\n")
        found.append(dict(line.split(":", 1) for line in lines if ":" in line))
    return found


def test_calendar_repeats_each_exam_on_its_interval_without_naming_it(tmp_path, monkeypatch):
    use_review(monkeypatch, review_of(REQUEST_TEXT))
    app = app_for(tmp_path)
    ics = BASE + "/reminder.ics"
    assert request(app, "GET", ics)[0] == 404
    upload(app, category="request", date="2026-02-11", title="Synthetic private title")
    export = request(app, "GET", ics)
    assert export[0] == 200 and export[1][b"content-type"].startswith(b"text/calendar")
    found = events(export[2])
    assert len(found) == 3
    by_start = {event["DTSTART;VALUE=DATE"]: event for event in found}
    ferritin = by_start["20260511"]
    assert ferritin["RRULE"] == "FREQ=MONTHLY;INTERVAL=3"
    assert ferritin["SEQUENCE"] == "0" and ferritin["CLASS"] == "PRIVATE"
    assert ferritin["SUMMARY"] == "Test checklist reminder"
    assert {event["SUMMARY"] for event in found} == {"Test checklist reminder"}
    for private in (b"Synthetic", b"Ferritin", b"Ferritina", b"TSH", b"Hemograma", b"blood"):
        assert private not in export[2]
    # Exporting again changes nothing.
    assert request(app, "GET", ics)[2] == export[2]

    # A newer result moves the entry and bumps its sequence under the same identity.
    store = ClinicalStore(tmp_path)
    store.save_entry({"date": "2026-06-30", "name": "Ferritina", "value": "70", "unit": ""})
    moved = {event["UID"]: event for event in events(request(app, "GET", ics)[2])}
    assert moved[ferritin["UID"]]["DTSTART;VALUE=DATE"] == "20260930"
    assert moved[ferritin["UID"]]["SEQUENCE"] == "1"
    # From the 30th, shorter months repeat on their last day, as the checklist counts.
    assert moved[ferritin["UID"]]["RRULE"] == (
        "FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=28,29,30;BYSETPOS=-1"
    )
    unchanged = [uid for uid in moved if uid != ferritin["UID"]]
    assert {moved[uid]["SEQUENCE"] for uid in unchanged} == {"0"}

    # The appointment reminder and the checklist share the file.
    reminder = {"next_date": "2027-01-15", "interval_days": None}
    assert request(app, "PUT", BASE + "/reminder", data=reminder)[0] == 200
    together = events(request(app, "GET", ics)[2])
    assert [event["SUMMARY"] for event in together].count("Appointment reminder") == 1
    assert len(together) == 4


def test_calendar_cancels_an_entry_whose_exam_no_longer_repeats(tmp_path):
    store = store_for(tmp_path)
    order = save_request(store, "Pedido de exames\nFerritina a cada 2 semanas\n", "2026-02-11", PDF)
    first = events(store.calendar().encode())
    assert first[0]["RRULE"] == "FREQ=WEEKLY;INTERVAL=2"
    assert first[0]["DTSTART;VALUE=DATE"] == "20260225"
    item = checklist(store)["ferritin"]
    store.update_followup(item["id"], override={"every": 1, "unit": "years"})
    owner = events(store.calendar().encode())[0]
    assert owner["UID"] == first[0]["UID"] and owner["SEQUENCE"] == "1"
    assert owner["RRULE"] == "FREQ=YEARLY;INTERVAL=1" and "you set" in owner["DESCRIPTION"]
    store.update_document(order, "other", "2026-02-11")
    cancelled = events(store.calendar().encode())[0]
    assert cancelled["UID"] == first[0]["UID"] and cancelled["SEQUENCE"] == "2"
    assert cancelled["STATUS"] == "CANCELLED" and "RRULE" not in cancelled
    # The cancellation is stable, and the entry comes back when the exam repeats again.
    assert events(store.calendar().encode())[0]["SEQUENCE"] == "2"
    store.update_document(order, "request", "2026-02-11")
    restored = events(store.calendar().encode())[0]
    assert restored["SEQUENCE"] == "3" and "STATUS" not in restored


@pytest.fixture
def command(monkeypatch):
    """Load the import script the way `python -m scripts.import_clinical_folder` runs it."""
    checkout = Path(__file__).resolve().parents[2]
    loaded = set(sys.modules)
    monkeypatch.syspath_prepend(str(checkout))
    spec = importlib.util.spec_from_file_location(
        "synthetic_recurrence_command", checkout / "scripts" / "import_clinical_folder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    for name in set(sys.modules) - loaded:
        if name.split(".")[0] == "src":
            del sys.modules[name]


def test_folder_review_counts_requested_exams_with_an_interval(tmp_path, monkeypatch, command):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "synthetic-order.pdf").write_bytes(PDF + b"order")
    (folder / "synthetic-plain.pdf").write_bytes(PDF + b"plain")
    reviews = {
        "synthetic-order": review_of(REQUEST_TEXT),
        "synthetic-plain": review_of("Pedido de exames\nFerritina\n"),
    }
    monkeypatch.setattr(command, "inspect_pdf_path", lambda path: reviews[path.stem])
    counts = command.import_pdfs(folder)
    assert counts["request"] == 2 and counts["requested_with_interval"] == 3


def test_an_existing_store_gains_the_calendar_table_without_losing_rows(tmp_path):
    store = store_for(tmp_path)
    save_request(store, REQUEST_TEXT, "2026-02-11", PDF)
    store.save_reminder({"next_date": "2027-01-15", "interval_days": 28})
    before = store.status()
    with closing(sqlite3.connect(tmp_path / "clinical.sqlite3")) as connection, connection:
        connection.execute("DROP TABLE calendar_events")
    reopened = ClinicalStore(tmp_path)
    assert reopened.status() == before
    assert "RRULE:FREQ=DAILY;INTERVAL=28" in reopened.calendar()
    ClinicalStore(tmp_path)
    assert ClinicalStore(tmp_path).status() == before
