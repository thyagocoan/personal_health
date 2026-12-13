"""EXAMS-07 interval phrases: the parser, sentences, cues and quote terms (PANEL_EXAM_PLANNING
§5.2, §5.4, L7). Pure functions on synthetic text; nothing is sent anywhere."""

import json
import time
from pathlib import Path

import pytest

from api.clinical_exams import INTERVAL_LIMITS
from api.research import interval_phrases as ip
from api.research.interval_phrases import Interval
from api.research.sources import biorxiv

REPO = Path(__file__).resolve().parents[3]
GOLDEN = REPO / "tests" / "fixtures" / "research" / "intervals" / "golden"

# ---------------------------------------------------------------------- parser


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        # English
        ("every 6 months", (6, None, "months")),
        ("every 3 to 6 months", (3, 6, "months")),
        ("every 3-6 months", (3, 6, "months")),
        ("every 3\u20136 months", (3, 6, "months")),
        ("every three to six months", (3, 6, "months")),
        ("every 12 months", (12, None, "months")),  # kept in months
        ("every 1 to 2 years", (1, 2, "years")),
        ("every 2 to 3 days", (2, 3, "days")),
        ("every 4 weeks", (4, None, "weeks")),
        ("every year", (1, None, "years")),
        ("every other year", (2, None, "years")),
        ("Every 6 Months", (6, None, "months")),
        ("annually", (1, None, "years")),
        ("at least annually", (1, None, "years")),
        ("yearly", (1, None, "years")),
        ("quarterly", (3, None, "months")),
        ("semi-annually", (6, None, "months")),
        ("monthly", (1, None, "months")),
        ("twice a year", (6, None, "months")),
        ("twice yearly", (6, None, "months")),
        ("once a year", (1, None, "years")),
        ("four times a year", (3, None, "months")),
        ("3\u20136-monthly", (3, 6, "months")),
        ("3-monthly", (3, None, "months")),
        ("6 monthly", (6, None, "months")),
        ("3- to 6-monthly", (3, 6, "months")),
        ("6-month intervals", (6, None, "months")),
        ("6- to 12-month intervals", (6, 12, "months")),
        ("at intervals of 3 to 6 months", (3, 6, "months")),
        # Portuguese
        ("a cada 6 meses", (6, None, "months")),
        ("a cada 3 a 6 meses", (3, 6, "months")),
        ("a cada 5 anos", (5, None, "years")),
        ("a cada 12 meses", (12, None, "months")),
        ("de 3 em 3 meses", (3, None, "months")),
        ("anual", (1, None, "years")),
        ("anualmente", (1, None, "years")),
        ("semestral", (6, None, "months")),
        ("trimestral", (3, None, "months")),
        ("uma vez por ano", (1, None, "years")),
        ("duas vezes ao ano", (6, None, "months")),
        ("intervalos de 6 meses", (6, None, "months")),
        # Spanish
        ("cada 6 meses", (6, None, "months")),
        ("cada 6 a 12 meses", (6, 12, "months")),
        ("cada 2 años", (2, None, "years")),
        ("cada año", (1, None, "years")),
        ("cada tres meses", (3, None, "months")),
        ("una vez al año", (1, None, "years")),
        ("dos veces al año", (6, None, "months")),
        ("semestrales", (6, None, "months")),
    ],
)
def test_parser_reads_forms_in_three_languages(phrase, expected):
    assert ip.parse_interval(phrase) == Interval(*expected)


@pytest.mark.parametrize(
    "phrase",
    [
        "at 3 and 6 months",  # a study's measurement times
        "3-month follow-up",
        "a 12-month follow-up visit",
        "6 weeks after starting treatment",  # a time after a single event
        "3 months after a dose change",
        "for 2 years",
        "within 12 months",
        "biannual",  # twice a year or every two years
        "bianual",
        "biennial",
        "bimonthly",
        "biweekly",
        "twice monthly",  # half a month cannot be written in whole months
        "every 6 to 3 months",  # a range must rise
        "every 3 or 6 months",  # two intervals
        "every 1.5 years",  # not a whole number
        "every 0 months",
        "de 3 em 6 meses",
        "every 3 months or annually",  # more than one interval
        "",
        "   ",
    ],
)
def test_parser_reads_no_interval_from_non_intervals(phrase):
    assert ip.parse_interval(phrase) is None


def test_parser_refuses_non_strings_and_overlong_phrases():
    assert ip.parse_interval(None) is None
    assert ip.parse_interval(6) is None
    assert ip.parse_interval("every 6 months " + "x" * 300) is None


def test_limits_follow_clinical_exams():
    assert dict(INTERVAL_LIMITS) == {"days": 730, "weeks": 104, "months": 60, "years": 5}
    assert Interval(5, None, "years").within_limits()
    assert Interval(60, None, "months").within_limits()
    assert Interval(1, 730, "days").within_limits()
    for bad in (
        Interval(10, None, "years"),
        Interval(61, None, "months"),
        Interval(0, None, "weeks"),
        Interval(3, 3, "months"),
        Interval(6, 3, "months"),
        Interval(1, 6, "years"),
        Interval(1, None, "decades"),
    ):
        assert not bad.within_limits()
    # The parser reads what is printed; the limit is a separate check.
    assert ip.parse_interval("every 10 years") == Interval(10, None, "years")


def test_find_intervals_lists_every_phrase_once_and_keeps_the_longest_reading():
    text = "HbA1c every 3 to 6 months, TSH annually and ferritin 6 monthly; lipids twice monthly."
    found = ip.find_intervals(text)
    assert [m.interval for m in found] == [
        Interval(3, 6, "months"),
        Interval(1, None, "years"),
        Interval(6, None, "months"),
    ]
    folded = ip.fold(text)
    assert [folded[m.start : m.end] for m in found] == [
        "every 3 to 6 months",
        "annually",
        "6 monthly",
    ]


def test_every_golden_interval_is_read_to_its_stated_bounds():
    seen = 0
    for path in sorted(GOLDEN.glob("*.json")):
        data = json.loads(path.read_text("utf-8"))
        for mention in data["expected"]["mentions"]:
            expected = Interval(mention["every_low"], mention["every_high"], mention["unit"])
            assert ip.parse_interval(mention["interval_as_printed"]) == expected, path.name
            assert expected.within_limits()
            seen += 1
    assert seen == 27


# ---------------------------------------------------------------------- folding and location


def test_fold_matches_the_tagging_fold_and_drops_format_characters():
    for text in ("Hemoglobina Glicada", "3\u20136-monthly", "Proteína C reativa", "año"):
        assert ip.fold(text) == biorxiv.fold(text)
    assert ip.fold("re\u00adcommend  \n every") == "recommend every"
    assert ip.fold("don\u2019t") == "don't"
    assert ip.fold("\ufb01brinogen") == "fibrinogen"


def test_folded_map_points_back_to_whole_source_characters():
    text = "  Cafe\u0301 \u00a0every\u200b 6 meses "
    folded, starts, ends = ip.folded_with_map(text)
    assert folded == "cafe every 6 meses"
    at = folded.index("every")
    assert text[starts[at] : ends[at + len("every") - 1]] == "every"
    assert text[starts[3] : ends[3]] == "e\u0301"  # the base character with its accent


def test_locate_is_the_verbatim_rule_and_keeps_case():
    part = "Background. The panel recommends HbA1c\u00a0every 6 months.  More text."
    start, end = ip.locate("recommends HbA1c every 6 months.", part)
    assert part[start:end] == "recommends HbA1c\u00a0every 6 months."
    assert ip.locate("RECOMMENDS hba1c every 6 months.", part) is None
    assert ip.locate("RECOMMENDS hba1c every 6 months.", part, fold_case=True) is not None
    assert ip.locate("recommends HbA1c every\u200b 6 months", part) is not None
    assert ip.locate("advises HbA1c every 6 months", part) is None
    assert ip.locate("", part) is None


# ---------------------------------------------------------------------- sentences


def test_sentences_split_at_sentence_ends_only():
    text = (
        "HbA1c every 6 months. TSH annually, e.g. in adults. Ferritin? 3 months later. "
        "Values of 5.5 mmol/L were seen.\nNext line"
    )
    assert ip.sentences(text) == [
        "HbA1c every 6 months.",
        "TSH annually, e.g. in adults.",
        "Ferritin?",
        "3 months later.",
        "Values of 5.5 mmol/L were seen.",
        "Next line",
    ]


def test_sentences_are_capped_at_1000_characters():
    text = "word " * 500  # 2,500 characters and no sentence end
    spans = ip.sentence_spans(text)
    assert all(end - start <= ip.MAX_SENTENCE_CHARS for start, end in spans)
    assert len(spans) == 3
    assert ip.sentence_spans("") == []


# ---------------------------------------------------------------------- cues


@pytest.mark.parametrize(
    ("text", "cue"),
    [
        ("Annual testing is not recommended", "not"),
        ("No guideline advised it", "no"),
        ("guidelines never advised it", "never"),
        ("the panel advises against it", "against"),
        ("there is insufficient evidence", "insufficient"),
        ("testing is unnecessary", "unnecessary"),
        ("there is no need to repeat", "no need"),
        ("the society discourages it", "discourages"),
        ("the value remains uncertain", "uncertain"),
        ("whether it helps is unclear", "unclear"),
        ("Não há necessidade de repetir", "nao"),
        ("nao se recomenda", "nao"),
        ("nunca indicaram", "nunca"),
        ("foi considerada sem necessidade", "sem necessidade"),
        ("no se recomienda repetir", "no se recomienda"),
        ("es innecesario", "innecesario"),
        ("cannot be justified", "cannot"),
        ("guidelines don't support", "n't"),
        ("guidelines don\u2019t support", "n't"),
    ],
)
def test_every_negation_cue_is_found(text, cue):
    assert cue in ip.negation_cues(ip.fold(text))


def test_negation_cues_are_word_bounded():
    for text in ("a notable panel", "nothing else", "annotation", "nominal", "unclearly"):
        assert ip.negation_cues(ip.fold(text)) == [], text


def test_observed_practice_cues():
    assert ip.observed_practice_cues(ip.fold("most patients were tested twice a year"))
    assert ip.observed_practice_cues(ip.fold("the median time between tests was 14 months"))
    assert ip.observed_practice_cues(ip.fold("62% of patients had a test"))
    assert ip.observed_practice_cues(ip.fold("a maioria dos pacientes foram testados"))
    assert ip.observed_practice_cues(ip.fold("la mayoría de los pacientes"))
    # A review of guidelines is not an observation of people.
    assert not ip.observed_practice_cues(ip.fold("La mayoría de las guías proponían"))
    assert not ip.observed_practice_cues(ip.fold("TSH should be measured every 6 months"))


def test_prefilter_cue_needs_a_cue_word_near_a_number_and_a_time_unit():
    assert ip.has_cue(ip.fold("TSH monitoring was done at 6 months"))
    assert ip.has_cue(ip.fold("seguimiento de la TSH a los 12 meses"))
    assert ip.has_cue(ip.fold("annual review with HbA1c at 3-monthly visits"))
    assert not ip.has_cue(ip.fold("TSH levels at baseline"))
    assert not ip.has_cue(ip.fold("6 months of treatment were given"))
    far = "screening " + "x " * 40 + "6 months"
    assert not ip.has_cue(ip.fold(far))


# ---------------------------------------------------------------------- quote terms


@pytest.fixture(scope="module")
def catalogue():
    return ip.load_catalogue()


def topics_of(catalogue, text):
    return [sorted(match.topics) for match in catalogue.matches(ip.fold(text))]


@pytest.mark.parametrize(
    ("text", "topic"),
    [
        ("A1C", "exam:a1c"),
        ("hemoglobina glicosilada", "exam:a1c"),
        ("eGFR", "exam:egfr"),
        ("filtrado glomerular estimado", "exam:egfr"),
        ("creatinine", "exam:creatinine"),
        ("INR", "exam:inr"),
        ("PSA", "exam:psa"),
        ("recuento de plaquetas", "exam:platelets"),
        ("glucemia en ayunas", "exam:glucose"),
        ("PCR", "exam:crp"),
        ("proteína C reactiva", "exam:crp"),
        ("HbA1c", "exam:a1c"),  # a local_match term is still a quote term
    ],
)
def test_quote_terms_cover_the_forms_local_match_misses(catalogue, text, topic):
    assert catalogue.mentions_topic(ip.fold(f"measure {text} every 6 months"), topic)


def test_quote_terms_are_separate_from_local_match_tagging(catalogue):
    topics = json.loads((REPO / "src/api/research/topic_queries.json").read_text("utf-8"))
    for key, extras in ip.QUOTE_TERM_EXTRAS.items():
        assert key in catalogue
        local = topics["topics"][key]["local_match"]
        assert set(local) <= set(catalogue.terms(key))
        assert set(extras) <= set(catalogue.terms(key))
    # Preprint tagging still reads local_match only.
    matcher = biorxiv.TopicMatcher({k: v for k, v in topics["topics"].items()})
    assert "exam:egfr" not in matcher.match("eGFR every 6 months")
    assert len(catalogue.terms_by_topic) == sum(
        1 for k in topics["topics"] if k.startswith("exam:")
    )


def test_term_matches_overlap_so_a_longer_name_is_still_seen(catalogue):
    text = "urine albumin-to-creatinine ratio and glycated hemoglobin"
    found = {match.term: sorted(match.topics) for match in catalogue.matches(ip.fold(text))}
    assert found["urine albumin"] == ["exam:urine_albumin"]
    assert found["albumin-to-creatinine ratio"] == ["exam:urine_acr"]
    assert found["glycated hemoglobin"] == ["exam:a1c"]
    # A term inside a longer one is not a match of its own.
    assert "creatinine" not in found
    # Whole words only.
    assert not catalogue.mentions_topic(ip.fold("ferritinaemia"), "exam:ferritin")
    assert topics_of(catalogue, "non-HDL") == [["exam:non_hdl"]]


def test_catalogue_refuses_bad_terms():
    with pytest.raises(ValueError):
        ip.TermCatalogue.build({"exam:x": ["Not Folded"]}, extras={})
    with pytest.raises(ValueError):
        ip.TermCatalogue.build({"exam:x": ["x" * 81]}, extras={})
    with pytest.raises(ValueError):
        ip.TermCatalogue.build({"exam:x": ["ok"]}, extras={"exam:y": ("y",)})
    with pytest.raises(ValueError):
        ip.TermCatalogue.build({"exam:x": ["(x"]}, extras={})


# ---------------------------------------------------------------------- linear time (L7)

SIZE = 100_000
PATHOLOGICAL = {
    "every": "every ",
    "digits": "9",
    "dashes": "1-",
    "cada": "a cada ",
    "times": "twice a ",
    "monthly": "3-monthly-",
    "range": "every 3 to 3 to ",
    "intervals": "6- to 12-month ",
    "no": "no ",
    "letters": "e",
    "spaces": " ",
    "dots": ". ",
    "terms": "hba1c ",
    "percent": "% ",
    "mixed": "HbA1c every 3 to 6 months. ",
}
BUDGET_SECONDS = 3.0


@pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
def test_every_scan_is_fast_on_pathological_100_kb_input(name, catalogue):
    unit = PATHOLOGICAL[name]
    text = (unit * (SIZE // len(unit) + 1))[:SIZE]
    started = time.perf_counter()
    folded = ip.fold(text)
    scans = (
        lambda: ip.find_intervals_folded(folded),
        lambda: ip.sentence_spans(text),
        lambda: ip.negation_cues(folded),
        lambda: ip.observed_practice_cues(folded),
        lambda: ip.has_cue(folded),
        lambda: catalogue.matches(folded),
        lambda: ip.locate("every 3 months", text),
        lambda: ip.parse_interval(text[:200]),
    )
    for scan in scans:
        began = time.perf_counter()
        scan()
        assert time.perf_counter() - began < BUDGET_SECONDS, name
    assert time.perf_counter() - started < 4 * BUDGET_SECONDS, name


def test_an_unbounded_word_after_a_wildcard_cue_stays_fast():
    text = "discourag" + "a" * SIZE
    began = time.perf_counter()
    assert ip.negation_cues(ip.fold(text)) == []
    assert time.perf_counter() - began < BUDGET_SECONDS
