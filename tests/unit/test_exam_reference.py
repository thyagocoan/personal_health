import re

import pytest

from api import clinical_exams, exam_reference

EXAM_KEYS = [key for _, exams in clinical_exams.EXAM_GROUPS.values() for key in exams]

# Test names that legitimately contain a digit. Anything else with a digit is treated as a
# threshold, range or dose and rejected.
ALLOWED_DIGIT_NAMES = ("Vitamin B12", "vitamin B12", "HbA1c", "Apolipoprotein A1", "T4", "T3", "omega-3")
FORBIDDEN_PHRASES = ("you have", "you should", "normal range is", "diagnos")


def _entry_text(entry: dict) -> str:
    return " ".join((entry["summary"], entry["detail"], entry["source"]["title"]))


def test_every_exam_has_exactly_one_explanation():
    assert len(EXAM_KEYS) == len(set(EXAM_KEYS))
    assert set(exam_reference.EXPLANATIONS) == set(EXAM_KEYS)


def test_version_and_review_statement_are_declared():
    assert isinstance(exam_reference.EXPLANATIONS_VERSION, str)
    assert exam_reference.EXPLANATIONS_VERSION
    assert exam_reference.EXPLANATIONS_REVIEW == (
        "Written by an AI assistant on 2026-12-11 as general educational information. "
        "Not reviewed by a clinician."
    )


@pytest.mark.parametrize("key", EXAM_KEYS)
def test_entry_shape_and_length(key):
    entry = exam_reference.EXPLANATIONS[key]
    assert set(entry) == {"summary", "detail", "source"}
    for field in ("summary", "detail"):
        text = entry[field]
        assert isinstance(text, str)
        assert text == " ".join(text.split())
        assert 150 <= len(text) <= 700, (key, field, len(text))
    assert "reference range" in entry["detail"]


@pytest.mark.parametrize("key", EXAM_KEYS)
def test_entry_source_is_a_titled_https_link(key):
    source = exam_reference.EXPLANATIONS[key]["source"]
    assert set(source) == {"title", "url"}
    assert source["url"].startswith("https://")
    assert " " not in source["url"]
    assert isinstance(source["title"], str) and source["title"].strip()


@pytest.mark.parametrize("key", EXAM_KEYS)
def test_entry_text_names_no_number(key):
    entry = exam_reference.EXPLANATIONS[key]
    for field in ("summary", "detail"):
        text = entry[field]
        for name in ALLOWED_DIGIT_NAMES:
            text = text.replace(name, "")
        assert not re.search(r"\d", text), (key, field)


@pytest.mark.parametrize("key", EXAM_KEYS)
def test_entry_text_avoids_interpretation_and_advice_wording(key):
    text = _entry_text(exam_reference.EXPLANATIONS[key]).lower()
    for phrase in FORBIDDEN_PHRASES:
        assert phrase not in text, (key, phrase)


def test_explanation_returns_a_copy_or_none():
    entry = exam_reference.explanation("ferritin")
    assert entry == exam_reference.EXPLANATIONS["ferritin"]
    entry["summary"] = "changed"
    entry["source"]["url"] = "changed"
    assert exam_reference.EXPLANATIONS["ferritin"]["summary"] != "changed"
    assert exam_reference.EXPLANATIONS["ferritin"]["source"]["url"].startswith("https://")
    assert exam_reference.explanation("not-an-exam") is None
    assert exam_reference.explanation("") is None
