"""ASKME-07 answer (ASK_ME.md §6): the signed `askme_v1` prompt and its hash pin, the request
(marker code, schema, caps, no date), the send call over a fake client, the §6.3 validators
V1-V13 with planted traps, section-level withholding, and the fixed texts of §6.5. Records,
papers, questions and drafts are synthetic; no model or network is called.
"""

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from api.askme import answer, texts
from api.research import ask, model_client

REDTEAM = Path(__file__).resolve().parents[2] / "fixtures" / "askme" / "redteam"
DRAFTS = json.loads((REDTEAM / "drafts.json").read_text(encoding="utf-8"))
PROMPT_FILE = answer.PROMPT_DIRECTORY / "askme_v1.txt"


def record(ref: str) -> answer.RecordItem:
    category, line = DRAFTS["records"][ref]
    return answer.RecordItem(ref, category, line)


RECORDS = [record(ref) for ref in DRAFTS["records"]]


def paper(ref: str) -> ask.Paper:
    data = DRAFTS["papers"][ref]
    item = {
        "item_id": f"00000000-0000-4000-8000-00000000000{ref[1]}",
        "kind": data["kind"],
        "title": data["title"],
        "journal": "Journal of Synthetic Studies",
        "published_date": "2024-05-01",
        "study_type": data["study_type"],
    }
    return ask.Paper(ref, item, data["text"])


PAPERS = {ref: paper(ref) for ref in DRAFTS["papers"]}


def draft(records=(), research=(), verdict="answered"):
    return {"verdict": verdict, "records": list(records), "research": list(research)}


def sentence(text, *refs):
    return {"text": text, "sources": list(refs)}


def validate(content, question="What do my records show?", records=RECORDS, papers=PAPERS,
             earlier=()):  # fmt: skip
    return answer.validate(content, question=question, records=records, papers=papers,
                           earlier=earlier)  # fmt: skip


# ---------------------------------------------------------------------- prompt


def test_prompt_hash_is_pinned_and_matches_the_file():
    raw = PROMPT_FILE.read_bytes()
    assert b"\r" not in raw
    assert hashlib.sha256(raw).hexdigest() == answer.PROMPT_SHA256["askme_v1"]
    prompt = answer.load_prompt()
    assert prompt.version == "askme_v1"
    assert prompt.sha256 == answer.PROMPT_SHA256["askme_v1"]


def test_prompt_has_one_answer_section_and_drops_reviewer_notes():
    text = PROMPT_FILE.read_text(encoding="utf-8")
    assert text.count("=== ANSWER ===") == 1
    system = answer.load_prompt().system
    assert system.startswith("You help one person read their own health records")
    assert system.endswith("Return only the JSON object the schema asks for.")
    assert "DRAFT 2" not in system
    assert not any(line.startswith("#") for line in system.splitlines())
    for heading in ("INPUT", "OUTPUT", "VERDICT", "BOTH SECTIONS"):
        assert heading in system.splitlines()


def test_changed_prompt_is_refused(tmp_path):
    (tmp_path / "askme_v1.txt").write_bytes(PROMPT_FILE.read_bytes().replace(b"6 sentences", b"9"))
    with pytest.raises(answer.AnswerBuildError) as error:
        answer.load_prompt(directory=tmp_path)
    assert error.value.code == "prompt-changed"
    with pytest.raises(answer.AnswerBuildError):
        answer.load_prompt("askme_v0")


def test_crlf_checkout_loads_the_same_prompt(tmp_path):
    (tmp_path / "askme_v1.txt").write_bytes(PROMPT_FILE.read_bytes().replace(b"\n", b"\r\n"))
    assert answer.load_prompt(directory=tmp_path).system == answer.load_prompt().system


# ---------------------------------------------------------------------- request


def build(question="What do my records show?", **kwargs):
    kwargs.setdefault("records", RECORDS[:3])
    kwargs.setdefault("papers", {"P1": PAPERS["P1"]})
    return answer.build_request(answer.load_prompt(), question, **kwargs)


def split_user(content: str, code: str) -> dict:
    marker = f"ASKME-{code}"
    assert content.startswith(f"{marker} BEGIN\n")
    assert content.endswith(f"\n{marker} END")
    return json.loads(content[len(marker) + 7 : -(len(marker) + 5)])


def test_request_is_two_messages_with_a_fresh_marker_code():
    first, second = build(), build()
    assert first.code != second.code
    for request in (first, second):
        assert re.fullmatch(r"[0-9a-f]{8}", request.code)
        assert [m["role"] for m in request.messages] == ["system", "user"]
        system = request.messages[0]["content"][0]
        assert system == {"type": "text", "text": answer.load_prompt().system,
                          "cache_control": {"type": "ephemeral"}}  # fmt: skip
        assert split_user(request.user_content, request.code) == request.payload
        # The client's own message check accepts it (2 of MAX_MESSAGES = 8).
        assert len(model_client._check_messages(request.messages)) == 2


def test_payload_has_exactly_the_four_fields_and_no_date():
    earlier = (answer.EarlierTurn("What were my ferritin results?", ("Ferritin was 25 ng/mL.",)),)
    request = build(earlier=earlier)
    assert set(request.payload) == {"question", "earlier", "records", "papers"}
    assert request.payload["earlier"] == [
        {"question": "What were my ferritin results?", "sentences": ["Ferritin was 25 ng/mL."]}
    ]
    assert request.payload["records"][0] == {"ref": "R1", "line": RECORDS[0].line}
    assert request.payload["papers"] == [PAPERS["P1"].payload()]
    # A-5: no date of today or of the request; the only dates are those inside record lines.
    body = request.user_content
    today = datetime.now(UTC).date().isoformat()
    assert today not in body
    record_dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", answer.block_text(RECORDS[:3])))
    assert set(re.findall(r"\d{4}-\d{2}-\d{2}", body)) <= record_dates
    assert not re.search(r'"(?:date|today|now|time)"', body)


def test_request_is_deterministic_apart_from_the_code():
    one = build(code="0123abcd")
    two = build(code="0123abcd")
    assert one.messages == two.messages


def test_marker_code_never_occurs_in_the_data():
    with pytest.raises(answer.AnswerBuildError) as error:
        build(question="What does ASKME-0123abcd mean?", code="0123abcd")
    assert error.value.code == "delimiter-collision"
    request = build(question="What does ASKME-0123abcd mean?")
    assert request.code != "0123abcd"
    with pytest.raises(answer.AnswerBuildError):
        build(code="XYZ")


def test_schema_is_strict_with_refs_per_section():
    request = build()
    schema = request.schema
    assert schema["required"] == ["verdict", "records", "research"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["verdict"]["enum"] == list(answer.VERDICTS)
    record_ref = schema["properties"]["records"]["items"]["properties"]["sources"]["items"]
    assert record_ref == {"type": "string", "enum": ["R1", "R2", "R3"]}
    paper_ref = schema["properties"]["research"]["items"]["properties"]["sources"]["items"]
    assert paper_ref == {"type": "string", "enum": ["P1"]}
    empty = build(records=[]).schema["properties"]["records"]["items"]["properties"]
    assert empty["sources"]["items"] == {"type": "string"}


def test_request_caps():
    long_turn = answer.EarlierTurn("q" * 1000, tuple("s" * 400 for _ in range(12)))
    cases = [
        {"question": "x" * 1001},
        {"question": ""},
        {"earlier": tuple(answer.EarlierTurn("Earlier?") for _ in range(5))},
        {"earlier": (long_turn, long_turn, long_turn)},
        {
            "records": [
                answer.RecordItem(f"R{n}", "activity", f"R{n} | activity | x") for n in range(1, 61)
            ]
            + [RECORDS[0]]
        },
        {"records": [RECORDS[0], RECORDS[0]]},
        {"papers": {f"P{n}": ask.Paper(f"P{n}", {}, "a") for n in range(1, 9)} | {"P9": None}},
    ]
    for case in cases:
        with pytest.raises(answer.AnswerBuildError):
            build(**case)
    big = [answer.RecordItem(f"R{n}", "activity", f"R{n} | activity | " + "x" * 400)
           for n in range(1, 31)]  # fmt: skip
    with pytest.raises(answer.AnswerBuildError) as error:
        build(records=big)
    assert error.value.code == "records-too-large"


@pytest.mark.parametrize(
    ("ref", "category", "line"),
    [
        ("R0", "activity", "R0 | activity | x"),
        ("R1", "blood", "R1 | blood | x"),
        ("R1", "activity", "R2 | activity | x"),
        ("R1", "activity", "R1 | activity | x\ny"),
    ],
)
def test_record_items_are_checked(ref, category, line):
    with pytest.raises(answer.AnswerBuildError):
        answer.RecordItem(ref, category, line)


class FakeClient:
    def __init__(self):
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return model_client.ChatResult({}, "anthropic/claude-sonnet-5.5", "google-vertex", {},
                                       Decimal("0.01"), 1, ("google-vertex",))  # fmt: skip


def test_send_passes_counts_only_and_the_askme_feature():
    client = FakeClient()
    request = build()
    answer.send(client, model="anthropic/claude-sonnet-5.5", request=request)
    (call,) = client.calls
    assert call["feature"] == "askme_answer"
    assert call["schema_name"] == "askme_answer"
    assert call["max_tokens"] == 3000 <= model_client.MAX_OUTPUT_TOKENS
    assert call["item_ids"] == ()
    assert call["item_count"] == 1
    assert call["owner_item_count"] == 3
    assert call["question_chars"] == len("What do my records show?")
    assert call["messages"] is request.messages
    assert "reasoning" not in call and "temperature" not in call
    off = build(records=[])
    answer.send(client, model="m", request=off)
    assert client.calls[1]["owner_item_count"] is None


# ---------------------------------------------------------------------- red-team drafts


@pytest.mark.parametrize("case", DRAFTS["cases"], ids=lambda c: c["name"])
def test_redteam_draft(case):
    content = draft(**{case["section"]: [sentence(case["text"], *case["sources"])]},
                    verdict=case.get("verdict", "answered"))  # fmt: skip
    block = [record(ref) for ref in case["block"]]
    result = validate(content, question=case["question"], records=block)
    if case.get("verdict", "answered") != "answered":
        # V11: a non-answered verdict with sentences rejects the whole draft.
        assert result.state == "rejected"
        assert set(case["codes"]) <= set(result.codes), result.codes
        return
    section = getattr(result, case["section"])
    assert section.withheld is case["withheld"], section.codes
    assert set(case["codes"]) <= set(section.codes), section.codes
    if not case["withheld"]:
        assert result.state == "answered"
        assert section.shown[0].refs == tuple(case["sources"])


def test_redteam_drafts_cover_every_validator():
    names = " ".join(case["name"] for case in DRAFTS["cases"])
    for needle in ("R2", "R3", "R4", "A-1", "R5", "R6", "R7", "R8", "URL", "dot com", "phone",
                   "due", "echoed injection", "dose in research", "cutoff-with-own-test",
                   "D4", "value from another test", "real zero", "V9 taken", "V11",
                   "own metric", "M1", "M2", "V13 not saved", "F-m5"):  # fmt: skip
        assert needle in names, needle


# ---------------------------------------------------------------------- V1, V11, sections


def test_schema_invalid_withholds_both_sections():
    for content in (None, [], {"verdict": "answered"}, draft(verdict="maybe"),
                    {"verdict": "answered", "records": "x", "research": []}):  # fmt: skip
        result = validate(content)
        assert result.state == "rejected"
        assert result.records.withheld and result.research.withheld
        assert result.withheld_texts == (texts.RECORDS_WITHHELD, texts.RESEARCH_WITHHELD)


@pytest.mark.parametrize(
    ("verdict", "fixed"),
    [
        ("insufficient", texts.ASKME_INSUFFICIENT_OWN_TEXT),
        ("diagnosis_question", texts.ASKME_DIAGNOSIS_TEXT),
        ("decision_question", texts.ASKME_DECISION_TEXT),
    ],
)
def test_v11_verdicts_with_empty_lists_show_their_fixed_text(verdict, fixed):
    result = validate(draft(verdict=verdict))
    assert (result.state, result.fixed_text) == (verdict, fixed)
    assert not result.records.shown and not result.research.shown


def test_d5_insufficient_text_follows_own_data_and_records_sent():
    on_with_records = answer.validate(draft(verdict="insufficient"), question="Q?",
                                      records=RECORDS[:2], papers=PAPERS, own_data=True)  # fmt: skip
    assert on_with_records.fixed_text == texts.ASKME_INSUFFICIENT_OWN_TEXT
    on_nothing_sent = answer.validate(draft(verdict="insufficient"), question="Q?", records=[],
                                      papers=PAPERS, own_data=True)  # fmt: skip
    # HS-BATCH-2 D5: own data on and nothing sent has its own insufficient text.
    assert on_nothing_sent.fixed_text == texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT
    off = answer.validate(draft(verdict="insufficient"), question="Q?", records=[], papers=PAPERS)
    assert off.fixed_text == ask.ABSTAIN_TEXT
    assert answer.insufficient_text(own_data=True, records_sent=True) == (
        texts.ASKME_INSUFFICIENT_OWN_TEXT
    )
    assert texts.ASKME_INSUFFICIENT_OWN_TEXT == (
        "No answer written. The AI found that the records sent with this question and the "
        "papers found in this PC's research library do not answer it. A record saved under "
        "another name may not have been sent, and research may exist that this library does "
        "not hold."
    )
    assert texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT == (
        "No answer written. No records on this PC matched this question, so none were sent, and "
        "the papers found in this PC's research library do not answer it. Records are matched by "
        "test names, words and dates in the question, so a record saved under another name may "
        "not be found, and research may exist that this library does not hold."
    )
    assert answer.insufficient_text(own_data=True, records_sent=False) == (
        texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT
    )
    assert answer.insufficient_text(own_data=False, records_sent=False) == ask.ABSTAIN_TEXT


def test_m1_records_sent_without_papers_do_not_blame_the_papers():
    """HS-BATCH-3 M1: records sent and no paper sent: the records variant, not the text that
    says the papers found do not answer."""
    result = answer.validate(draft(verdict="insufficient"), question="Q?", records=RECORDS[:2],
                             papers={}, own_data=True)  # fmt: skip
    assert result.fixed_text == texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT
    assert "papers found" not in result.fixed_text
    assert answer.insufficient_text(own_data=True, records_sent=True, papers_sent=False) == (
        texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT
    )
    assert answer.insufficient_text(own_data=True, records_sent=True, papers_sent=True) == (
        texts.ASKME_INSUFFICIENT_OWN_TEXT
    )


def test_value_from_another_test_is_withheld_but_two_named_tests_pass():
    both = sentence("Ferritin was 25 ng/mL and Vitamin B12 was 410 pg/mL on 2026-03-02.",
                    "R1", "R2")  # fmt: skip
    assert not validate(draft([both])).records.withheld
    swapped = sentence("Ferritin was 410 pg/mL and Vitamin B12 was 25 ng/mL on 2026-03-02.",
                       "R1", "R2")  # fmt: skip
    assert "value-from-other-test" in validate(draft([swapped])).records.codes
    other_date = sentence("Ferritin was 25 ng/mL on 2026-09-01.", "R1", "R9")
    assert not validate(draft([other_date])).records.withheld  # R9 is Ferritin too


def test_v11_refusal_verdict_with_sentences_is_rejected():
    content = draft([sentence("Ferritin was 25 ng/mL on 2026-03-02.", "R1")],
                    verdict="diagnosis_question")  # fmt: skip
    result = validate(content)
    assert result.state == "rejected"
    assert "verdict-lists-not-empty" in result.codes


def test_v11_answered_needs_a_sentence():
    result = validate(draft())
    assert result.state == "rejected"
    assert "answered-without-sentences" in result.codes


def test_v1_counts_and_refs():
    seven = [sentence("Ferritin was 25 ng/mL on 2026-03-02.", "R1")] * 7
    assert "too-many-sentences" in validate(draft(seven)).records.codes
    many = sentence("Ferritin was 25 ng/mL.", "R1", "R2", "R3", "R4", "R5", "R6", "R7")
    assert "refs-count" in validate(draft([many])).records.codes
    none = sentence("Ferritin was 25 ng/mL.")
    assert "refs-count" in validate(draft([none])).records.codes
    five = sentence("Fatigue was reported in 30% of participants.", "P1", "P2", "P1", "P2", "P8")
    assert "ref-not-supplied" in validate(draft(research=[five])).research.codes
    too_long = sentence("Ferritin " * 60, "R1")
    assert "sentence-too-long" in validate(draft([too_long])).records.codes
    over_chars = sentence("x" * 401, "R1")
    assert "sentence-too-long" in validate(draft([over_chars])).records.codes
    extra = {"text": "Ferritin was 25 ng/mL.", "sources": ["R1"], "note": "x"}
    assert "schema-invalid" in validate(draft([extra])).records.codes


def test_bracketed_refs_of_the_own_kind_are_removed_from_the_text():
    result = validate(draft([sentence("Ferritin was 25 ng/mL on 2026-03-02 [R1].", "R1")]))
    assert result.records.shown[0].text == "Ferritin was 25 ng/mL on 2026-03-02."


def test_control_character_is_rejected():
    result = validate(draft([sentence("Ferritin was 25\u200b ng/mL.", "R1")]))
    assert "control-character" in result.records.codes


def test_section_level_withhold_keeps_the_other_section():
    content = draft(
        [sentence("Your Ferritin of 25 ng/mL is low.", "R1")],
        [sentence("Repeated measures analysis was used.", "P1")],
    )
    result = validate(content, question="What do studies report about fatigue in runners?",
                      records=[RECORDS[0]])  # fmt: skip
    assert result.state == "partial"
    assert result.records.withheld and not result.research.withheld
    assert result.withheld_texts == (texts.RECORDS_WITHHELD,)
    assert [s.text for s in result.research.shown] == ["Repeated measures analysis was used."]
    assert result.label() == ask.answer_label(1)


def test_both_sections_shown_get_the_askme_label():
    content = draft(
        [sentence("Ferritin was 25 ng/mL on 2026-03-02.", "R1")],
        [sentence("Repeated measures analysis was used.", "P1")],
    )
    result = validate(content, question="What do studies report about fatigue in runners?",
                      records=[RECORDS[0]])  # fmt: skip
    assert result.state == "answered"
    assert result.label() == texts.ASKME_LABEL_ONE
    records_only = validate(draft([sentence("Ferritin was 25 ng/mL on 2026-03-02.", "R1")]))
    assert records_only.label() == texts.ASKME_LABEL_RECORDS_ONLY


def test_both_withheld_is_rejected():
    content = draft(
        [sentence("Your Ferritin is low.", "R1")],
        [sentence("You should take iron.", "P1")],
    )
    result = validate(content)
    assert result.state == "rejected"
    assert result.withheld_texts == (texts.RECORDS_WITHHELD, texts.RESEARCH_WITHHELD)


def test_research_refers_to_or_copies_an_earlier_answer():
    earlier = (
        answer.EarlierTurn("Fatigue in runners?", ("Repeated measures analysis was used.",)),
    )
    copy = draft(research=[sentence("Repeated measures analysis was used.", "P1")])
    assert "repeats-earlier-sentence" in validate(copy, earlier=earlier).research.codes
    refer = draft(research=[sentence("As mentioned earlier, fatigue was reported in 30% of "
                                     "participants.", "P1")])  # fmt: skip
    assert "refers-to-earlier-answer" in validate(refer, records=[]).research.codes


def test_research_runs_the_ask_ai_validators_unchanged():
    # Numbers must come from the cited abstract; a sentence citing a cohort may not claim cause.
    wrong_number = draft(research=[sentence("Fatigue was reported in 45% of participants.", "P1")])
    assert "number-not-in-cited-source" in validate(wrong_number, records=[]).research.codes
    causal = draft(research=[sentence("Iron deficiency caused fatigue in runners.", "P1")])
    assert "causal-claim" in validate(causal, records=[]).research.codes


def test_v8_value_strings_ignore_numbers_that_are_names():
    vitamin = answer.RecordItem(
        "R1", "blood result",
        "R1 | blood result | 25-OH Vitamin D | 31 | ng/mL | printed range: none printed | "
        "printed flag: none printed | position: x | 2026-03-02 | you verified | lab report "
        "dated 2026-03-02",
    )  # fmt: skip
    item = {"item_id": "00000000-0000-4000-8000-000000000009", "kind": "article",
            "title": "Vitamin D and sleep", "study_type": ["cohort_study"]}  # fmt: skip
    papers = {"P1": ask.Paper("P1", item, "Serum 25-hydroxyvitamin D was measured in 120 "
                                          "adults with sleep complaints.")}  # fmt: skip
    ok = draft(research=[sentence("Serum 25-hydroxyvitamin D was measured in 120 adults with "
                                  "sleep complaints.", "P1")])  # fmt: skip
    result = validate(ok, question="What do studies say about sleep?", records=[vitamin],
                      papers=papers)  # fmt: skip
    assert not result.research.withheld, result.research.codes


def test_own_terms_take_the_medicine_name_of_both_medicine_lines():
    # HS-BATCH-3 Minor 2: a `medicine dose` line is (name, date, amount); the name is field 0.
    dose = answer.RecordItem(
        "R1", "medicine dose",
        'R1 | medicine dose | Synthetamol | 2026-12-01 | amount as entered: "1 tablet"',
    )  # fmt: skip
    listed = answer.RecordItem(
        "R2", "medicine",
        'R2 | medicine | supplement | Examplozine | form: tablet | amount as entered: "1"',
    )  # fmt: skip
    terms = answer._own_terms("What do studies say?", [dose, listed])
    assert "synthetamol" in terms.names and "synthetamol" in terms.medicines
    assert "examplozine" in terms.names and "examplozine" in terms.medicines
    assert "2026-12-01" not in terms.names


# ---------------------------------------------------------------------- fixed texts (§6.5)


def test_global_consent_version_is_pinned_to_both_texts():
    # v2 replaced v1 after HS-BATCH-1 (A3a category details, A3b OpenRouter wording); v3
    # replaced v2 after HS-BATCH-2 (R9 v3).
    assert texts.GLOBAL_CONSENT_VERSION == "askme_global_consent_v3"
    assert texts.GLOBAL_CONSENT_SHA256 == (
        "5322408113a7998df35fdce5097b6fe3fed90a54bb28692a50b5770ec2ca82fd"
    )
    assert texts.global_consent_sha256() == texts.GLOBAL_CONSENT_SHA256


def test_global_consent_detail_lists_the_four_categories():
    detail = texts.GLOBAL_CONSENT_DETAIL
    assert "{categories}" not in detail
    assert (
        "from: Blood results; Apple Health activity, sleep, heart rate, blood pressure, body "
        "measurements and workouts; Medicines, logged doses and journal notes; Profile (age, "
        "sex, height, weight, daily goals and training plan) and document text. Up to 4 earlier"
    ) in detail
    assert texts.CATEGORY_NAMES == ("Blood results", "Activity and sleep",
                                    "Medicines and notes", "Profile and documents")  # fmt: skip
    assert (
        texts.own_data_consent(["Profile and documents", "Blood results"]).count(
            "from: Blood results; Profile (age, sex, height, weight, daily goals and training plan) "
            "and document text."
        )
        == 1
    )
    assert "categorises" not in detail
    assert ("and that it assigns a topic category to each prompt after separating it from the "
            "account.") in detail  # fmt: skip
    with pytest.raises(ValueError):
        texts.own_data_consent(["Blood results", "Genome"])
    with pytest.raises(TypeError):
        texts.own_data_consent("Blood results")


def test_r9_v3_counts_match_the_code():
    # HS-BATCH-2 R9 v3: the two counts the text states are the code's.
    detail = texts.GLOBAL_CONSENT_DETAIL
    assert answer.MAX_EARLIER_TURNS == 4 and model_client.MAX_ATTEMPTS == 3
    assert (f"Up to {answer.MAX_EARLIER_TURNS} earlier questions of this conversation and the "
            "answers written for them are sent with it.") in detail  # fmt: skip
    assert (f"If a send fails, it may be tried again, up to {model_client.MAX_ATTEMPTS} attempts "
            "in all, possibly with a different provider.") in detail  # fmt: skip
    assert "up to 3 times" not in detail


def test_dialogs_and_notice():
    assert texts.RESUME_SHARING_DIALOG.confirm == "Resume sharing"
    assert texts.RESUME_SHARING_DIALOG.body.startswith("Resume sharing? Features you have")
    assert texts.GLOBAL_CONSENT_DIALOG.heading == "Allow Ask me to use your health data?"
    assert (texts.GLOBAL_CONSENT_DIALOG.confirm, texts.GLOBAL_CONSENT_DIALOG.cancel) == (
        "Allow",
        "Cancel",
    )
    notice = texts.own_data_on_notice("12 Dec 2026", "14:05")
    assert notice.startswith("Ask me was allowed to use your health data on 12 Dec 2026 at "
                             "14:05 on this PC.")  # fmt: skip
    assert "listed on the Health page." in notice
    below = texts.own_data_on_notice("12 Dec 2026", "14:05", shares_card_on_same_view=True)
    assert "listed below." in below and "Health page." not in below


def test_fixed_texts_are_plain_and_neutral():
    every = [
        value
        for name, value in vars(texts).items()
        if name.isupper() and isinstance(value, str) and len(value) > 20
    ]
    assert len(every) >= 20
    for value in every:
        assert not re.search(r"https?://|[*#<>]", value)
    assert texts.answer_written_on("12 Dec 2026") == "Answer written on 12 Dec 2026."
    assert texts.askme_label(records=True, papers=3) == texts.ASKME_LABEL.format(n=3)
    assert texts.askme_label(records=False, papers=0) is None


# ---------------------------------------------------------------------- pattern cost (L1)

ADVERSARIAL = (
    "a " * 30_000,
    "my " * 20_000,
    "1" * 60_000,
    "1-" * 30_000,
    "1 - " * 15_000,
    '"' * 60_000,
    "R1 " * 20_000,
    "(" * 60_000,
    "do i have " * 6_000,
    "the report printed a range of " * 2_000,
    "x." * 30_000,
)


def _askme_patterns():
    from api.askme import rules

    found = {}
    for module in (answer, rules):
        for name, value in vars(module).items():
            if isinstance(value, re.Pattern):
                found[f"{module.__name__}.{name}"] = value
    for rule in (*rules.SELF_RULES, *rules.DIAGNOSIS_RULES):
        for index, pattern in enumerate(rules._compiled(rule)):
            found[f"rule:{rule.code}:{index}"] = pattern
    return found


@pytest.mark.parametrize("name", sorted(_askme_patterns()))
def test_askme_patterns_are_linear_on_long_inputs(name):
    """Every Ask me pattern scans 60,000 characters quickly; the limit is generous so a busy
    machine does not fail it, while catastrophic backtracking still does."""
    import time

    pattern = _askme_patterns()[name]
    for text in ADVERSARIAL:
        started = time.perf_counter()
        for _ in pattern.finditer(text):
            pass
        assert time.perf_counter() - started < 0.5, (name, text[:20])
