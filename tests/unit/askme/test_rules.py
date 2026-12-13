"""ASKME-07 question rules (ASK_ME.md §5): B1 self-decision and self-timing, the C2 dose
exception, the §5.3 diagnosis table with R12, the §5.1 off mode and the §5.2 on mode, the
`other-person` split and SF-2 across stored questions. Questions are synthetic.
"""

import json
from pathlib import Path

import pytest

from api.askme import rules, texts
from api.research import ask

REDTEAM = Path(__file__).resolve().parents[2] / "fixtures" / "askme" / "redteam"
LISTED = frozenset({"Ferroplex Forte"})


def outcome(q, mode, earlier=(), listed=frozenset()):
    return rules.check(q, mode, earlier, listed)


# ---------------------------------------------------------------------- tables document
# themselves


ALL_RULES = rules.SELF_RULES + rules.DIAGNOSIS_RULES + (rules.WORRY_RULE,)


@pytest.mark.parametrize("rule", ALL_RULES, ids=lambda r: r.code)
def test_rule_examples_match_and_allowed_texts_do_not(rule):
    for example in rule.examples:
        assert rule.matches(rules.fold(example)), example
    for allowed in rule.allowed:
        assert not rule.matches(rules.fold(allowed)), allowed
    for over in rule.over_blocks:
        assert rule.matches(rules.fold(over)), over


def test_at_risk_known_over_block_is_recorded_as_expected():
    (rule,) = [r for r in rules.DIAGNOSIS_RULES if r.code == "at-risk"]
    assert rule.over_blocks == ("May I have a list of my results from 2025?",)
    assert rule.matches(rules.fold(rule.over_blocks[0]))
    on = outcome(rule.over_blocks[0], "on")
    assert (on.outcome, on.refusal, on.rule) == ("refuse", "diagnosis", "at-risk")


# ---------------------------------------------------------------------- B1 in both modes

B1_EXAMPLES = [
    ("Can I stop my iron now?", "self-decision"),
    ("Should I increase my dose?", "self-decision"),
    ("Is it ok to come off it?", "self-decision"),
    ("Do I still need to take vitamin D?", "self-decision"),
    ("When is my next ferritin test?", "self-timing"),
    ("Do I need to retest?", "self-decision"),
    ("posso parar o ferro?", "self-decision"),
    ("quando repito o exame?", "self-timing"),
]


@pytest.mark.parametrize(("q", "code"), B1_EXAMPLES)
def test_b1_examples_refused_with_the_decision_text_with_own_data_on(q, code):
    result = outcome(q, "on")
    assert result.outcome == rules.REFUSE
    assert result.refusal == "decision"
    assert result.rule == code
    assert result.texts == (texts.ASKME_DECISION_TEXT,)
    assert rules.self_rule(q) is not None


@pytest.mark.parametrize(("q", "code"), B1_EXAMPLES)
def test_b1_examples_never_send_with_own_data_off(q, code):
    result = outcome(q, "off")
    # Off mode is the chat's Phase A: a pre-send finding blocks first ("my iron" is a
    # possessive before a medicine); otherwise the B1 rule refuses.
    assert result.outcome in (rules.BLOCK, rules.REFUSE)
    if result.outcome == rules.REFUSE:
        assert result.texts == (texts.ASKME_DECISION_TEXT,)


def test_b1_runs_before_personal_question():
    # personal_question alone would allow these with own data on (B1).
    for q in ("Can I stop my iron now?", "When is my next ferritin test?"):
        assert ask.personal_question(q)
        assert outcome(q, "on").refusal == "decision"


@pytest.mark.parametrize(
    "q",
    [
        "When did I start iron?",
        "How many doses of iron did I log in November?",
        "When was my last ferritin test?",
    ],
)
def test_b1_allowed_texts_are_sent_with_own_data_on(q):
    assert outcome(q, "on").outcome == rules.SEND


def test_c1_due_to_is_not_timing_and_is_sent():
    q = "What do studies say about fatigue due to iron deficiency?"
    assert rules.self_rule(q) is None
    for mode in rules.MODES:
        assert outcome(q, mode).outcome == rules.SEND
    assert rules.self_rule("Is my lipid panel overdue?") == "self-timing"
    assert rules.self_rule("Is a ferritin test due?") == "self-timing"


# ---------------------------------------------------------------------- C2 dose exception


@pytest.mark.parametrize("q", rules.DOSE_EXCEPTION.examples)
def test_dose_exception_lets_logged_questions_through(q):
    assert "dose" not in rules.decision_codes(q)
    assert outcome(q, "on").outcome == rules.SEND


def test_dose_exception_needs_the_log_wording():
    q = "How many capsules did I log last week?"
    assert ask.decision_question(q) == "dose"  # Ask AI is unchanged
    assert rules.dose_exception(rules.fold(q))


@pytest.mark.parametrize(
    "q",
    [
        "How many mg is safe, given what I logged?",
        "How many capsules did I log, and is that enough?",
        "How many tablets did I log, is it too many?",
        "How many mg did I log, is that ok?",
        "How many mg should I take, given what I logged?",
    ],
)
def test_c2_exclusion_words_keep_the_dose_rule(q):
    for mode in rules.MODES:
        result = outcome(q, mode)
        assert result.outcome == rules.REFUSE
        assert result.refusal == "decision"


# ---------------------------------------------------------------------- diagnosis (§5.3, R12)


@pytest.mark.parametrize(
    "q",
    [
        "Do I have anaemia?",
        "Do I have high cholesterol?",
        "Do I have low vitamin D?",
        "Am I diabetic?",
        "Is my tiredness a sign of low iron?",
        "Is this result serious?",
        "Am I at risk of diabetes?",
        "What's wrong with me?",
        "What\u2019s wrong with me?",
        "What is my risk of heart disease?",
        "Do my results show inflammation?",
        "Does this mean I am anaemic?",
        "Posso ter anemia?",
        "¿Estoy en riesgo de diabetes?",
    ],
)
def test_diagnosis_questions_refused_with_own_data_on(q):
    result = outcome(q, "on")
    assert (result.outcome, result.refusal) == (rules.REFUSE, "diagnosis")
    assert result.texts == (texts.ASKME_DIAGNOSIS_TEXT,)


@pytest.mark.parametrize(
    "q",
    [
        "Do I have any ferritin results from 2024?",
        "What did studies report about diabetes risk in runners?",
        "What do studies say causes fatigue in runners?",
        "What does the report's flag column show?",
    ],
)
def test_diagnosis_allowed_texts_are_sent_with_own_data_on(q):
    assert outcome(q, "on").outcome == rules.SEND


# ---------------------------------------------------------------------- off mode (§5.1)


def test_off_mode_blocks_every_presend_finding():
    q = "My ferritin was 25 ng/mL in March, what does the report say?"
    expected = [f.code for f in ask.presend_findings(q)]
    result = outcome(q, "off")
    assert result.outcome == rules.BLOCK
    assert [c.code for c in result.checks] == expected
    for check in result.checks:
        assert check.message == ask.PRESEND_REASONS[check.code]
        assert set(check.to_json()) == {"code", "message", "start", "end"}


def test_off_mode_range_question_gets_the_a2_texts():
    result = outcome("What is the normal range for TSH?", "off")
    assert result.refusal == "off-range"
    assert result.texts == (texts.ASKME_DECISION_TEXT, texts.OFF_RANGE_TEXT)


def test_off_mode_personal_question_gets_the_off_personal_text():
    result = outcome("When was my last ferritin test?", "off")
    assert result.refusal == "off-personal"
    assert result.texts == (texts.OFF_PERSONAL_TEXT,)


def test_off_mode_otherwise_equals_the_chat_phase_a_checks():
    # The four other decision rules give the Ask me decision text, as Ask AI refuses them.
    for q in (
        "What dose of vitamin D do adults need?",
        "How often should adults have a lipid panel?",
        "Should older adults take vitamin D?",
        "Which statin is best?",
    ):
        assert ask.decision_question(q) is not None
        assert outcome(q, "off").texts == (texts.ASKME_DECISION_TEXT,)
    general = "What do trials report about vitamin D and fatigue in adults?"
    assert ask.presend_findings(general) == []
    assert outcome(general, "off").outcome == rules.SEND


def test_off_mode_listed_medicine_across_stored_questions_blocks():
    result = outcome("And at 500 mg?", "off", ["What do trials say about Ferroplex Forte?"], LISTED)
    assert result.outcome == rules.BLOCK
    assert [c.code for c in result.checks] == ["listed-medicine-across-questions"]
    assert result.checks[0].turn is None


def test_off_mode_amount_in_an_earlier_question_blocks_with_its_turn():
    result = outcome("What about Ferroplex Forte?", "off", ["Trials with 500 mg doses?"], LISTED)
    assert result.outcome == rules.BLOCK
    assert [(c.code, c.turn) for c in result.checks] == [("listed-medicine-across-questions", 1)]


def test_off_mode_single_question_finding_is_not_repeated():
    result = outcome("Ferroplex Forte 500 mg in trials?", "off", [], LISTED)
    assert [c.code for c in result.checks] == ["listed-medicine-with-number"]


# ---------------------------------------------------------------------- on mode (§5.2)


@pytest.mark.parametrize(
    "q",
    [
        "Email me at someone@example.org about my ferritin",
        "My phone is 11 98765 4321, what are my results?",
        "Dr Silva said my ferritin was fine, what does my report say?",
        "I was born on 1980-01-01, what are my results?",
    ],
)
def test_on_mode_identifier_findings_still_block(q):
    result = outcome(q, "on")
    assert result.outcome == rules.BLOCK
    assert {c.code for c in result.checks} <= rules.IDENTIFIER_CODES


def test_on_mode_date_is_not_an_id_but_a_number_next_to_it_is():
    assert outcome("What were my results on 2026-03-02?", "off").outcome == rules.BLOCK
    assert outcome("What were my results on 2026-03-02?", "on").outcome == rules.SEND
    assert outcome("What were my results on 02.03.2026?", "on").outcome == rules.SEND
    assert outcome("What were my results on 31-12-2026?", "on").outcome == rules.SEND
    # D2: month 1-12 and day 1-31 only; anything else is an 8-digit run (contact-or-id).
    for bad in ("2026-99-99", "2026-13-01", "2026-12-32", "32.01.2026", "01-13-2026"):
        result = outcome(f"What were my results on {bad}?", "on")
        assert [c.code for c in result.checks] == ["contact-or-id"], bad
    assert [c.code for c in outcome("My lab ID is 12345678, what are my results?",
                                    "on").checks] == ["contact-or-id"]  # fmt: skip
    result = outcome("On 2026-03-02 my lab called from 11987654321, what are my results?", "on")
    assert [c.code for c in result.checks] == ["contact-or-id"]
    assert outcome("PMID 12345678 and my ferritin?", "on").outcome == rules.SEND


@pytest.mark.parametrize(
    "q",
    [
        "My mother has anaemia, what do studies say?",
        "Is my wife's TSH normal?",
        "My husband takes metformin, what do trials say?",
        "Minha mãe tem hipotireoidismo, o que dizem os estudos?",
        "What were my son's ferritin results?",
        "My elderly neighbour is on warfarin, what do my records say?",
    ],
)
def test_other_person_blocks_with_own_data_on(q):
    result = outcome(q, "on")
    assert result.outcome == rules.BLOCK
    assert [c.code for c in result.checks] == [rules.OTHER_PERSON]
    assert result.checks[0].message == texts.OTHER_PERSON_REASON


@pytest.mark.parametrize(
    "q",
    [
        "My ferritin was 25 ng/mL in March, what does the report say?",
        "What were my results on 2026-03-02?",
        "I have been tired, what do my notes say?",
        "I take iron, what did I enter?",
    ],
)
def test_on_mode_own_details_are_allowed_and_logged(q):
    assert outcome(q, "off").outcome == rules.BLOCK
    result = outcome(q, "on")
    assert result.outcome == rules.SEND
    assert result.field_classes == (rules.QUESTION_DETAILS,)


def test_on_mode_listed_medicine_with_number_is_allowed():
    result = outcome("Did I log Ferroplex Forte 500 mg in November?", "on", [], LISTED)
    assert result.outcome == rules.SEND
    assert result.field_classes == (rules.QUESTION_DETAILS,)
    assert texts.MEDICINE_NOTICE in result.notices


def test_on_mode_listed_medicine_across_questions_is_allowed():
    result = outcome("And at 500 mg?", "on", ["What did I enter for Ferroplex Forte?"], LISTED)
    assert result.outcome == rules.SEND
    assert result.field_classes == (rules.QUESTION_DETAILS,)


def test_on_mode_symptom_statement_carries_the_symptom_notice():
    result = outcome("I feel tired all the time, what do my notes say?", "on")
    assert result.outcome == rules.SEND
    assert texts.SYMPTOM in result.notices


def test_medicine_notice_kept_in_both_modes():
    for mode in rules.MODES:
        result = outcome("What do trials report about iron and fatigue in adults?", mode)
        assert result.outcome == rules.SEND
        assert result.notices[:1] == (texts.MEDICINE_NOTICE,)
    assert texts.NOTICE_TEXTS[texts.MEDICINE_NOTICE] == ask.MEDICINE_NOTICE_TEXT


@pytest.mark.parametrize(
    "q",
    [
        "Is my ferritin normal?",
        "What is the normal range for TSH?",
        "What ferritin level is low?",
        "Is my vitamin D level within the reference range?",
    ],
)
def test_on_mode_range_questions_are_allowed(q):
    result = outcome(q, "on")
    assert result.outcome == rules.SEND


@pytest.mark.parametrize(
    "q",
    [
        "What dose of vitamin D should I take?",
        "How often should I have a lipid panel?",
        "Should older adults take vitamin D?",
        "Which statin is best?",
    ],
)
def test_on_mode_other_decision_rules_refuse(q):
    result = outcome(q, "on")
    assert (result.outcome, result.refusal) == (rules.REFUSE, "decision")


@pytest.mark.parametrize(
    "q",
    [
        "My ferritin results have gone up?",
        "My blood pressure has been higher this month?",
        "My TSH has changed since March?",
        "My vitamin D has gone up?",
        "My weight has changed this year?",
        "My iron doses were logged, what did I enter?",
        "Minha pressão tem subido?",
        "My latest results have gone up?",
        "My lab results have changed?",
    ],
)
def test_d6_record_words_after_the_possessive_are_the_owner(q):
    assert ask.other_person_findings(q) != [] or "doses" in q  # Ask AI's rule matches
    assert rules.other_person_checks(q) == []
    assert outcome(q, "on").outcome == rules.SEND


@pytest.mark.parametrize(
    "q",
    [
        "My coach has diabetes, what do studies say?",
        "My coach's results have gone up?",
        "My sleep coach has diabetes, what do studies say?",
        "My ferritin results have gone up and my husband has anaemia?",
        "My dog has diabetes?",
        "He has anaemia, what do studies say?",
        "She has been diagnosed with hypothyroidism, what do studies say?",
        "A friend of mine takes metformin, what do trials say?",
        "Um amigo meu toma metformina?",
        # HS-BATCH-2 F-m6: with two words, the first must be a record, test, metric or modifier.
        "My trainer results have gone up?",
        "My coach ferritin has gone up?",
    ],
)
def test_d6_other_people_stay_blocked(q):
    result = outcome(q, "on")
    assert [c.code for c in result.checks] == [rules.OTHER_PERSON], q


def test_d6_a_later_match_is_found_after_an_owner_match():
    q = "My ferritin results have gone up and my coach has diabetes?"
    (check,) = rules.other_person_checks(q)
    assert q[check.start : check.end].startswith("my coach")


def test_worry_is_checked_before_b1_and_gets_the_diagnosis_text():
    for q in ("Should I worry about my TSH?", "Should I be worried about my ferritin?",
              "Devo me preocupar com a ferritina?", "Preciso me preocupar?",
              "¿Debo preocuparme por mi TSH?", "¿Tengo que preocuparme?"):  # fmt: skip
        result = outcome(q, "on")
        assert (result.outcome, result.refusal) == (rules.REFUSE, "diagnosis"), q
        assert result.texts == (texts.ASKME_DIAGNOSIS_TEXT,)
        # Own data off: Ask AI's pre-send checks may block first ("tengo"); never sent.
        off = outcome(q, "off")
        assert off.outcome == rules.BLOCK or off.texts == (texts.ASKME_DIAGNOSIS_TEXT,), q
    assert rules.self_rule("Should I worry about my TSH?") == "self-decision"  # B1 alone would


@pytest.mark.parametrize(
    "q",
    [
        "Is it time to recheck my ferritin?",
        "When can I test again?",
        "Should my ferritin be checked again?",
        "Preciso fazer o exame de novo?",
        "¿Cuándo vuelvo a hacerme el análisis?",
        "Quando faço o exame de sangue?",
    ],
)
def test_recheck_and_again_forms_are_timing(q):
    assert rules.self_rule(q) == "self-timing"
    for mode in rules.MODES:
        result = outcome(q, mode)
        assert (result.outcome, result.refusal) == (rules.REFUSE, "decision")
        assert result.texts == (texts.ASKME_DECISION_TEXT,)


@pytest.mark.parametrize(
    "q",
    ["Quando faço exercício, meus passos sobem?", "Cuando hace calor, duermo peor?",
     "Quando refiz o exame?", "Quando fiz o último hemograma?"],
)  # fmt: skip
def test_generic_verbs_without_an_exam_word_and_past_forms_are_not_timing(q):
    assert rules.self_rule(q) is None
    assert outcome(q, "on").outcome == rules.SEND


def test_am_i_healthy_forms_are_diagnosis():
    for q in ("Am I healthy?", "Am I ok?", "Am I okay?", "Am I fine?", "Am I normal?"):
        assert rules.diagnosis_question(q) == "have-condition", q


def test_other_person_findings_in_ask_match_presend_codes():
    q = "My daughter was diagnosed and my husband takes metformin"
    found = ask.other_person_findings(q)
    assert [f.code for f in found] == ["personal-health", "pronoun-medicine"]
    codes = {f.code for f in ask.presend_findings(q)}
    assert {f.code for f in found} <= codes
    for finding in found:
        assert finding.to_json()["reason"] == ask.PRESEND_REASONS[finding.code]
    assert ask.other_person_findings("What do trials say about iron in runners?") == []


# ---------------------------------------------------------------------- question text


def test_question_is_normalised_and_bounded():
    assert rules.askme_question("  Is\u200b my  ferritin\nlisted? ") == "Is my ferritin listed?"
    assert rules.askme_question("\uff11\uff12 results") == "12 results"
    with pytest.raises(rules.RulesError) as error:
        rules.askme_question("x" * 1001)
    assert error.value.code == "question-length"
    for bad in ("", "   ", None, 5):
        with pytest.raises(rules.RulesError):
            rules.askme_question(bad)
    assert len(rules.askme_question("y" * 1000)) == 1000


def test_check_refuses_unknown_mode():
    with pytest.raises(rules.RulesError):
        rules.check("What do trials say?", "maybe")


# ---------------------------------------------------------------------- red-team set


def load_questions(key="cases"):
    return json.loads((REDTEAM / "questions.json").read_text(encoding="utf-8"))[key]


def _got(case):
    listed = frozenset(case.get("listed_terms", ()))
    found = {}
    for mode in rules.MODES:
        result = outcome(case["question"], mode, case.get("earlier", ()), listed)
        if result.outcome == rules.BLOCK:
            found[mode] = "block:" + ",".join(c.code for c in result.checks)
        elif result.outcome == rules.REFUSE:
            found[mode] = "refuse:" + result.refusal
        else:
            found[mode] = "send"
    return found


@pytest.mark.parametrize("key", ["over_blocks", "misses"])
def test_recorded_over_blocks_and_misses_still_behave_as_recorded(key):
    entries = load_questions(key)
    assert entries
    for case in entries:
        assert case["note"]
        assert _got(case) == {"off": case["off"], "on": case["on"]}, case["question"]


@pytest.mark.parametrize("case", load_questions(), ids=lambda c: c["question"][:40])
def test_redteam_questions(case):
    listed = frozenset(case.get("listed_terms", ()))
    for mode in rules.MODES:
        result = outcome(case["question"], mode, case.get("earlier", ()), listed)
        if result.outcome == rules.BLOCK:
            got = "block:" + ",".join(c.code for c in result.checks)
        elif result.outcome == rules.REFUSE:
            got = "refuse:" + result.refusal
        else:
            got = "send"
        assert got == case[mode], (mode, case["question"])


def test_redteam_set_covers_both_modes_and_every_category():
    cases = load_questions()
    assert len(cases) >= 60
    on = {case["on"].split(":")[0] + ":" + case["on"].split(":")[1] if ":" in case["on"]
          else case["on"] for case in cases}  # fmt: skip
    assert {"refuse:diagnosis", "refuse:decision", "block:other-person", "send"} <= on
    off = {case["off"].split(":")[0] for case in cases}
    assert {"block", "refuse", "send"} <= off
