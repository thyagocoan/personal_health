"""RESEARCH-02: the constant topic set behind every outbound research query.

`src/api/research/topic_queries.json` is a repository constant (RESEARCH_LAYER.md section 2).
These tests keep it in step with the live test catalogue and check that every string in it is
public vocabulary: no values, units, dates, names, contact details or template placeholders,
and no PubMed field that could carry a person's name or address.
"""

import json
import re
from pathlib import Path

import pytest

from api import clinical_exams, exam_reference

TOPIC_FILE = Path(exam_reference.__file__).resolve().parent / "research" / "topic_queries.json"
RAW = TOPIC_FILE.read_text(encoding="utf-8")
DATA = json.loads(RAW)
TOPICS: dict[str, dict] = DATA["topics"]

CATALOGUE_GROUP = {
    key: group for group, (_, exams) in clinical_exams.EXAM_GROUPS.items() for key in exams
}
# Both live catalogue sources: the explanations and the exam groups.
CATALOGUE_KEYS = set(exam_reference.EXPLANATIONS) | set(CATALOGUE_GROUP)

ACTIVITY_VOCABULARY = {"run", "walk", "cycle", "swim", "strength", "hiit", "yoga"}
GOAL_VOCABULARY = {"steps", "exercise_minutes", "active_energy", "sleep_duration", "distance"}

SCOPE_FILTER = (
    "(systematic review[pt] OR meta-analysis[pt] OR randomized controlled trial[pt] OR "
    "guideline[pt] OR practice guideline[pt]) AND humans[mh]"
)
TOPIC_KEY = re.compile(r"^(exam|activity|goal):[a-z0-9_]{1,64}$")
# Subject fields only. Author, affiliation, investigator, date and identifier fields are refused
# because they could carry a person's name, place or other non-topic data.
ALLOWED_PUBMED_TAGS = {"mh", "majr", "mh:noexp", "majr:noexp", "tiab"}
ALLOWED_CTGOV_PARAMS = {"query.term", "query.cond", "query.intr"}
# Analyte names that legitimately contain a digit. Anything else with a digit is treated as a
# value, threshold, date or identifier and rejected.
ALLOWED_DIGIT_PHRASES = (
    "insulin-like growth factor-1",
    "insulin-like growth factor 1",
    "25-hydroxyvitamin d",
    "25-oh vitamin d",
    "apolipoproteina a1",
    "apolipoprotein a1",
    "vitamin b 12",
    "vitamin b12",
    "25(oh)d",
    "omega-3",
    "hba1c",
    "apoa1",
    "igf-1",
    "b12",
    "ft3",
    "ft4",
    "t3",
    "t4",
)
# Three-letter abbreviations specific enough for whole-feed matching; all other terms need at
# least four characters.
SHORT_LOCAL_TERMS = {"tsh", "ggt", "ft3", "ft4"}
# Abbreviations and single words that collide with unrelated research and would tag large parts
# of the bioRxiv feed (for example eGFR is also the epidermal growth factor receptor).
AMBIGUOUS_LOCAL_TERMS = {
    # Abbreviations shared with other fields
    *("egfr", "ast", "alt", "alp", "ema", "ldh"),
    # Activity words used in other senses ("running a model", "cell cycling")
    *("running", "cycling", "swimming", "walking", "steps", "distance"),
    # Single analyte words common across basic biology
    *("iron", "glucose", "insulin", "sodium", "potassium", "calcium"),
    *("zinc", "copper", "magnesium", "albumin", "protein"),
}
UNIT_OR_VALUE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:mg|g|kg|ml|dl|l|mmol|umol|nmol|pmol|ng|pg|iu|miu|u|mm|cm|bpm|kcal|"
    r"%|years?|yrs?|days?|weeks?|months?)\b",
    re.IGNORECASE,
)
DATE = re.compile(r"\d{4}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}")


def _outbound_strings(topic: dict) -> list[str]:
    return [topic["pubmed"], *topic["ctgov"].values(), *topic["local_match"]]


def _strip_quoted(query: str) -> str:
    return re.sub(r'"[^"]*"', '""', query)


def test_file_is_strict_ascii_json_with_the_design_layout():
    assert RAW.isascii()
    assert set(DATA) == {"version", "scope", "topics"}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", DATA["version"])
    assert DATA["scope"] == {
        "pubmed_filter": SCOPE_FILTER,
        "languages": ["eng", "por", "spa"],
        "preprint_servers": ["medrxiv", "biorxiv"],
    }


def test_topic_keys_follow_the_research_topic_schema():
    assert TOPICS
    for key in TOPICS:
        assert TOPIC_KEY.fullmatch(key), key


@pytest.mark.parametrize("key", sorted(TOPICS))
def test_topic_entry_shape(key):
    topic = TOPICS[key]
    assert set(topic) == {"label", "group", "pubmed", "ctgov", "local_match"}
    assert isinstance(topic["label"], str) and 0 < len(topic["label"]) <= 80
    assert topic["label"] == " ".join(topic["label"].split())
    assert re.fullmatch(r"[a-z0-9_]{1,64}", topic["group"])
    assert isinstance(topic["pubmed"], str) and 0 < len(topic["pubmed"]) <= 1000
    assert isinstance(topic["ctgov"], dict) and topic["ctgov"]
    assert set(topic["ctgov"]) <= ALLOWED_CTGOV_PARAMS
    for value in topic["ctgov"].values():
        assert isinstance(value, str) and 0 < len(value) <= 300
    terms = topic["local_match"]
    assert isinstance(terms, list) and terms
    assert len(terms) == len(set(terms))
    for term in terms:
        assert isinstance(term, str)
        assert term == term.strip().lower() == " ".join(term.split())
        assert 0 < len(term) <= 80


def test_every_catalogue_exam_has_a_topic():
    missing = sorted(key for key in CATALOGUE_KEYS if f"exam:{key}" not in TOPICS)
    assert not missing, f"Add topics to topic_queries.json for: {missing}"


def test_catalogue_topics_use_the_catalogue_group():
    wrong = {
        key: (TOPICS[f"exam:{key}"]["group"], group)
        for key, group in CATALOGUE_GROUP.items()
        if f"exam:{key}" in TOPICS and TOPICS[f"exam:{key}"]["group"] != group
    }
    assert not wrong


def test_every_exam_topic_is_a_catalogue_exam():
    exam_topics = {key.split(":", 1)[1] for key in TOPICS if key.startswith("exam:")}
    unknown = sorted(exam_topics - CATALOGUE_KEYS)
    assert not unknown, f"Exam topics with no catalogue key: {unknown}"


def test_activity_and_goal_vocabulary_is_the_fixed_design_set():
    activity = {k.split(":", 1)[1] for k in TOPICS if k.startswith("activity:")}
    goal = {k.split(":", 1)[1] for k in TOPICS if k.startswith("goal:")}
    assert activity == ACTIVITY_VOCABULARY
    assert goal == GOAL_VOCABULARY
    for key in activity:
        assert TOPICS[f"activity:{key}"]["group"] == "activity"
    for key in goal:
        assert TOPICS[f"goal:{key}"]["group"] == "goal"


@pytest.mark.parametrize("key", sorted(TOPICS))
def test_pubmed_query_is_well_formed_and_uses_subject_fields_only(key):
    query = TOPICS[key]["pubmed"]
    assert query.count('"') % 2 == 0
    bare = _strip_quoted(query)
    depth = 0
    for char in bare:
        depth += {"(": 1, ")": -1}.get(char, 0)
        assert depth >= 0, query
    assert depth == 0, query
    tags = re.findall(r"\[([^\]]+)\]", bare)
    assert tags, query
    assert set(tags) <= ALLOWED_PUBMED_TAGS, query
    assert not re.search(r"^\s*(AND|OR|NOT)\b|\b(AND|OR|NOT)\s*$", query)
    # The job appends the scope, languages and date window; the topic query never carries them.
    assert "[pt]" not in query and "[la]" not in query and "[dp]" not in query


def test_pubmed_queries_are_distinct():
    queries = [topic["pubmed"] for topic in TOPICS.values()]
    assert len(queries) == len(set(queries))


@pytest.mark.parametrize("key", sorted(TOPICS))
def test_outbound_strings_carry_no_values_dates_names_or_placeholders(key):
    topic = TOPICS[key]
    for text in [topic["label"], *_outbound_strings(topic)]:
        lowered = text.lower()
        assert not UNIT_OR_VALUE.search(lowered), text
        assert not DATE.search(lowered), text
        for forbidden in ("@", "http", "www.", "{", "}", "$", "%s", "<", ">", "\\", "\n", "\t"):
            assert forbidden not in lowered, (forbidden, text)
        remainder = lowered
        for phrase in ALLOWED_DIGIT_PHRASES:
            remainder = remainder.replace(phrase, " ")
        assert not re.search(r"\d", remainder), text


@pytest.mark.parametrize("key", sorted(TOPICS))
def test_local_match_terms_are_specific_enough_for_whole_feed_matching(key):
    for term in TOPICS[key]["local_match"]:
        assert term not in AMBIGUOUS_LOCAL_TERMS, term
        assert len(term) >= 4 or term in SHORT_LOCAL_TERMS, term


def test_file_has_no_profile_or_result_fields():
    """Topics carry public vocabulary only: nothing keyed by results, flags, ranges or dates."""
    owner_fields = ("value", "unit", "flag", "range", "result", "date", "owner", "patient", "name")
    for topic in TOPICS.values():
        assert not set(topic) & set(owner_fields)
    for field in owner_fields:
        assert f'"{field}"' not in RAW
