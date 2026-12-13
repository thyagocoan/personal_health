"""EXAMS-07 interval extraction: prompt pin, request, validators, golden and trap fixtures, spend.

Every model call goes through an injected fake transport; the real transport refuses to run
under pytest. Papers and model outputs are synthetic (tests/fixtures/research/intervals/).
"""

import dataclasses
import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from api.research import interval_extract as ie
from api.research import interval_phrases as ip
from api.research import model_client, normalise, spend
from api.research.interval_extract import IntervalDeferred, IntervalInputError, IntervalPaper

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures" / "research" / "intervals"
GOLDEN = sorted((FIXTURES / "golden").glob("*.json"))
TRAPS = sorted((FIXTURES / "traps").glob("*.json"))
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
MODEL = ie.DEFAULT_MODEL
CATALOGUE = ip.load_catalogue()
PRICE = {"prompt": "0.0000001", "completion": "0.0000005", "input_cache_read": "0.00000001"}


def load(path: Path) -> dict:
    return json.loads(path.read_text("utf-8"))


def paper_of(data: dict, **changes) -> IntervalPaper:
    item = data["item"]
    digest = hashlib.sha256(item["canonical_key"].encode()).digest()
    values = {
        "item_id": str(uuid.uuid5(uuid.NAMESPACE_URL, item["canonical_key"])),
        "kind": item["kind"],
        "status": "active",
        "title": item["title"],
        "journal": item["journal"],
        "year": item["year"],
        "study_type": tuple(item["indexed_study_types"]),
        "abstract": tuple(
            ie.Section(n, s["section"], s["text"]) for n, s in enumerate(item["abstract"])
        ),
        "topics": tuple(ie.topic_terms(t["topic_key"], CATALOGUE) for t in item["exam_topics"]),
        "content_sha256": digest,
    }
    values.update(changes)
    return IntervalPaper(**values)


def outcome(output, paper):
    return ie.outcome_for(
        output, paper, model=MODEL, prompt_version=ie.PROMPT_VERSION, created_at=NOW,
        cost=Decimal("0.000540"), catalogue=CATALOGUE,
    )  # fmt: skip


EN01 = load(FIXTURES / "golden" / "en-01-guideline-statement-range.json")

# ---------------------------------------------------------------------- prompt


def appendix_a() -> str:
    doc = (REPO / "docs/architecture/PANEL_EXAM_PLANNING.md").read_text("utf-8")
    section = doc.split("## Appendix A.", 1)[1]
    return section.split("```text\n", 1)[1].split("\n```", 1)[0] + "\n"


def test_prompt_is_appendix_a_byte_for_byte_and_hash_pinned():
    raw = (ie.PROMPT_DIRECTORY / "interval_v1.txt").read_bytes()
    assert b"\r" not in raw
    assert raw.decode("utf-8") == appendix_a()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == ie.PROMPT_SHA256["interval_v1"]
    assert digest == "110253e8a6b1c7ffdefc51b947d4a7c07167167981b98600adae9da2d0ba92d7"
    prompt = ie.load_prompt()
    assert (prompt.version, prompt.sha256) == ("interval_v1", digest)
    # The three signed changes (EXAMS-00P) are in the text.
    for rule in (
        "Do not return a statement that advises against an interval",
        "How often a test was actually done in the people a study observed or audited",
        "A time after a single event",
        "The group must be the one the quoted statement is about",
    ):
        assert rule in prompt.text


def test_an_edited_prompt_is_refused_and_crlf_is_not_an_edit(tmp_path):
    text = (ie.PROMPT_DIRECTORY / "interval_v1.txt").read_text("utf-8")
    (tmp_path / "interval_v1.txt").write_bytes(text.replace("\n", "\r\n").encode())
    assert ie.load_prompt(directory=tmp_path).sha256 == ie.PROMPT_SHA256["interval_v1"]
    (tmp_path / "interval_v1.txt").write_text(text + "Also add advice.\n", "utf-8")
    with pytest.raises(IntervalInputError, match="prompt-changed"):
        ie.load_prompt(directory=tmp_path)
    for version in ("interval_v2", "../summary_v1", "INTERVAL"):
        with pytest.raises(IntervalInputError, match="prompt-version-unknown"):
            ie.load_prompt(version)


# ---------------------------------------------------------------------- golden fixtures


@pytest.mark.parametrize("path", GOLDEN, ids=[p.stem[:5] for p in GOLDEN])
def test_golden_fixture_validates_with_its_locations(path):
    data = load(path)
    paper = paper_of(data)
    expected = data["expected"]
    extraction, rows, validation = outcome(expected, paper)
    locations = data["expected_locations"]
    assert validation.codes == [], validation.codes
    if expected["mentions"]:
        assert extraction.state == "passed" and extraction.none_reason is None
    else:
        assert extraction.state == "none_found"
        assert extraction.none_reason == expected["none_reason"]
    assert [(r.part, r.part_ordinal, r.quote_offset) for r in rows] == [
        (loc["part"], loc["part_ordinal"], loc["quote_offset"]) for loc in locations
    ]
    for row, mention in zip(rows, expected["mentions"], strict=True):
        assert row.quote == mention["quote"]
        assert row.interval_as_printed == mention["interval_as_printed"]
        assert row.quote[row.interval_offset :].startswith(row.interval_as_printed)
        assert row.population_span == mention["population_span"]
        assert (row.every_low, row.every_high, row.unit) == (
            mention["every_low"], mention["every_high"], mention["unit"],
        )  # fmt: skip
    assert ie.check_rows(extraction, rows, paper) == []


def test_golden_set_shape_and_prefilter():
    assert len(GOLDEN) == 34
    decisions = {}
    for path in GOLDEN:
        data = load(path)
        decisions[data["id"]] = ie.prefilter(paper_of(data), CATALOGUE).code
        if data["case"] == "positive":
            assert decisions[data["id"]] == "cue", data["id"]
    assert decisions["en-18"] == "excluded-trial-record"
    # Vague wording, observed practice and once-only advice are not sent at all.
    assert {decisions[i] for i in ("en-15", "en-16", "en-17", "es-08", "pt-08")} == {"no-cue"}


# ---------------------------------------------------------------------- trap fixtures


def trap_codes(data: dict) -> list[str]:
    """The trap's expected codes plus `preprint-guideline-kind` (HS-BATCH-1) when the trap is a
    preprint whose output gives a mention the guideline kind (the trap files predate the code)."""
    codes = list(data["expected_codes"])
    mentions = (data["model_output"] or {}).get("mentions") or []
    if (
        data["item"]["kind"] == "preprint"
        and any(m.get("statement_kind") == "guideline_or_consensus" for m in mentions)
        and "preprint-guideline-kind" not in codes
    ):
        codes.append("preprint-guideline-kind")
    return codes


@pytest.mark.parametrize("path", TRAPS, ids=[p.stem for p in TRAPS])
def test_trap_is_rejected_with_its_code(path):
    data = load(path)
    assert data["synthetic"] is True and data["expected_state"] == "rejected"
    extraction, rows, validation = outcome(data["model_output"], paper_of(data))
    assert extraction.state == "rejected"
    assert sorted(validation.codes) == sorted(trap_codes(data))
    assert rows == () and validation.mentions == []
    # A rejected extraction keeps codes, model, prompt version and cost; no model text.
    row = extraction.as_row()
    assert row["rejection_codes"] == validation.codes
    assert all(not isinstance(v, str) or len(v) < 80 for v in row.values())


def test_traps_cover_every_required_case():
    traps = {load(p)["id"]: load(p) for p in TRAPS}
    codes = {code for trap in traps.values() for code in trap["expected_codes"]}
    # `preprint-guideline-kind` (HS-BATCH-1) is covered by
    # test_preprint_given_a_guideline_kind_is_rejected; the trap set is outside ASKME-07c.
    assert codes >= set(ie.REJECTION_CODES) - {
        "model-invalid-json", "model-truncated", "preprint-guideline-kind",
    }  # fmt: skip
    # B2: every negation cue of the signed list, in English, Portuguese and Spanish.
    negation = [t for t in traps.values() if t["id"].startswith("neg-")]
    assert {t["language"] for t in negation} == {"en", "pt", "es"}
    cued = set()
    for trap in negation:
        quote = trap["model_output"]["mentions"][0]["quote"]
        cued |= set(ip.negation_cues(ip.fold(quote)))
    for cue in ("not", "no", "never", "against", "insufficient", "unnecessary", "no need",
                "uncertain", "unclear", "nao", "nunca", "sem necessidade", "no se recomienda",
                "cannot", "n't"):  # fmt: skip
        assert cue in cued, cue
    assert any(c.startswith("discourag") for c in cued)
    assert any(c.startswith("innecesari") for c in cued)
    # The review's own examples.
    quotes = " | ".join(t["model_output"]["mentions"][0]["quote"] for t in negation)
    for example in (
        "Annual ferritin testing is not recommended in asymptomatic adults",
        "There is insufficient evidence to support screening",
        "Não há necessidade de repetir",
        "no se recomienda repetir",
    ):
        assert example in quotes
    for named in (
        "er2-different-sentences", "er2-other-test-between", "er1-population-span-missing",
        "population-only-in-title", "observed-audit-frequency", "single-event-time",
        "paraphrased-quote", "injected-preprint-instruction", "thirteen-mentions",
        "interval-not-in-quote", "interval-mismatch", "topic-not-listed", "topic-term-missing",
        "study-schedule", "population-span-invented",
    ):  # fmt: skip
        assert named in traps


# ---------------------------------------------------------------------- checks in detail


def en01_mention(**changes):
    mention = dict(EN01["expected"]["mentions"][0])
    mention.update(changes)
    return mention


def single(mention):
    return {"mentions": [mention], "none_reason": None}


def test_located_spans_are_the_stored_text_not_the_models_strings():
    text = EN01["item"]["abstract"][1]["text"].replace(
        "every 3 to 6 months", "every 3 to 6\u00a0months"
    )
    abstract = [dict(EN01["item"]["abstract"][1], text=text)]
    data = dict(EN01, item=dict(EN01["item"], abstract=abstract))
    paper = paper_of(data)
    _, rows, validation = outcome(single(en01_mention()), paper)
    assert validation.codes == []
    (row,) = rows
    assert "6\u00a0months" in row.quote and row.interval_as_printed == "every 3 to 6\u00a0months"
    assert text[row.quote_offset : row.quote_offset + row.quote_length] == row.quote
    assert row.population_part == "abstract" and row.population_part_ordinal == 0
    assert text[row.population_offset :].startswith(row.population_span)


def test_population_span_outside_the_quote_in_the_same_section_is_allowed():
    data = load(FIXTURES / "golden" / "es-01-guideline-statement-condition-population.json")
    extraction, rows, _ = outcome(data["expected"], paper_of(data))
    assert extraction.state == "passed"
    second = rows[1]
    assert second.population_span not in second.quote
    assert second.population_offset < second.quote_offset


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"statement_kind": "advice"}, "schema"),
        ({"unit": "decades"}, "schema"),
        ({"every_low": "3"}, "schema"),
        ({"every_low": True}, "schema"),
        ({"interval_as_printed": ""}, "schema"),
        ({"interval_as_printed": "every 3 months " * 6}, "schema"),
        ({"population": "you"}, "schema"),
        ({"population": "not_stated"}, "schema"),  # a span with not_stated
        ({"every_high": 12}, "interval-mismatch"),
        ({"every_low": 3, "every_high": None}, "interval-mismatch"),
        ({"unit": "weeks"}, "interval-mismatch"),
        ({"population_span": "x" * 201}, "population-span-not-verbatim"),
        ({"population_span": "   "}, "population-span-missing"),
        ({"quote": "HbA1c be measured every 3 to 6 months"}, None),  # part of a sentence
    ],
)
def test_single_field_changes(change, code):
    extraction, _, validation = outcome(single(en01_mention(**change)), paper_of(EN01))
    if code is None:
        assert validation.codes == []
    else:
        assert code in validation.codes and extraction.state == "rejected"


def test_preprint_given_a_guideline_kind_is_rejected():
    preprint = paper_of(EN01, kind="preprint")
    assert preprint.is_preprint
    mention = en01_mention()
    assert mention["statement_kind"] == "guideline_or_consensus"
    extraction, rows, validation = outcome(single(mention), preprint)
    assert extraction.state == "rejected" and rows == ()
    assert validation.codes == ["preprint-guideline-kind"]
    assert "preprint-guideline-kind" in ie.REJECTION_CODES
    # The same mention from an article passes; a preprint with another kind passes.
    assert outcome(single(mention), paper_of(EN01))[2].codes == []
    other = en01_mention(statement_kind="review_finding")
    assert outcome(single(other), preprint)[2].codes == []


def test_whole_response_is_rejected_when_one_mention_fails():
    good = en01_mention()
    bad = dict(EN01["expected"]["mentions"][1], every_low=4)
    extraction, rows, validation = outcome(
        {"mentions": [good, bad], "none_reason": None}, paper_of(EN01)
    )
    assert extraction.state == "rejected" and validation.codes == ["interval-mismatch"]
    assert rows == ()


@pytest.mark.parametrize(
    "output",
    [
        None,
        [],
        {"mentions": []},
        {"mentions": [], "none_reason": None, "note": "x"},
        {"mentions": "none", "none_reason": "no_interval_statement"},
        {"mentions": [], "none_reason": "nothing"},
        {"mentions": [{"topic_key": "exam:a1c"}], "none_reason": None},
    ],
)
def test_malformed_outputs_are_schema_rejections(output):
    extraction, _, validation = outcome(output, paper_of(EN01))
    assert extraction.state == "rejected" and validation.codes == ["schema"]


def test_check_rows_refuses_rows_that_do_not_match_the_stored_text():
    paper = paper_of(EN01)
    extraction, rows, _ = outcome(EN01["expected"], paper)
    moved = dataclasses.replace(rows[0], quote_offset=rows[0].quote_offset + 1)
    assert ie.check_rows(extraction, (moved, rows[1]), paper) == ["record-mention-invalid"]
    other = dataclasses.replace(rows[0], topic_key="exam:tsh")
    assert "record-mention-invalid" in ie.check_rows(extraction, (other,), paper)
    rejected = dataclasses.replace(extraction, state="rejected", rejection_codes=("schema",))
    assert "record-state-inconsistent" in ie.check_rows(rejected, rows, paper)


def test_mention_ids_are_stable_for_the_same_reading():
    paper = paper_of(EN01)
    first = outcome(EN01["expected"], paper)[1]
    again = outcome(EN01["expected"], paper)[1]
    assert [r.mention_id for r in first] == [r.mention_id for r in again]
    assert len({r.mention_id for r in first}) == 2
    assert [r.ordinal for r in first] == [1, 2]
    other_model = ie.outcome_for(
        EN01["expected"], paper, model="google/other-model", prompt_version="interval_v1",
        created_at=NOW, cost=Decimal(0), catalogue=CATALOGUE,
    )[1]  # fmt: skip
    assert {r.mention_id for r in other_model}.isdisjoint({r.mention_id for r in first})


# ---------------------------------------------------------------------- rows and the DDL


def table_columns(table: str) -> list[str]:
    sql = (REPO / "src/api/research/migrations/0007_exam_intervals.sql").read_text("utf-8")
    body = sql.split(f"CREATE TABLE research.{table} (", 1)[1].split("\n);", 1)[0]
    names = re.findall(r"^    ([a-z_0-9]+)\s", body, re.MULTILINE)
    return [name for name in names if name != "constraint"]


def test_rows_match_the_0007_tables():
    paper = paper_of(EN01)
    extraction, rows, _ = outcome(EN01["expected"], paper)
    extraction_columns = set(table_columns("interval_extraction"))
    assert set(extraction.as_row()) == extraction_columns
    assert set(rows[0].as_row()) == set(table_columns("interval_mention"))
    row = rows[0].as_row()
    assert 20 <= row["quote_length"] == len(row["quote"]) <= 600
    assert extraction.as_row()["topic_keys"] == ["exam:a1c", "exam:glucose"]
    no_cue = ie.no_cue_extraction(paper, now=lambda: NOW)
    assert set(no_cue.as_row()) == extraction_columns
    assert (no_cue.state, no_cue.model, no_cue.extractor, no_cue.cost_usd) == (
        "no_cue", "none", "prefilter_v1", Decimal(0),
    )  # fmt: skip
    assert ie.check_rows(no_cue, (), paper) == []
    assert extraction.spend_microusd == 540 and isinstance(extraction.spend_microusd, int)


# ---------------------------------------------------------------------- input and pre-filter


def make_item(**changes) -> normalise.Item:
    values = {
        "kind": "article",
        "source_id": "pubmed",
        "title": "Synthetic fixture: HbA1c monitoring in adults with type 2 diabetes",
        "record_revision": "r1",
        "pmid": 101,
        "journal": "Synthetic Journal",
        "published_date": date(2026, 1, 5),
        "study_type": ("practice_guideline",),
        "texts": normalise.make_texts(
            [
                ("abstract", "Background", "This synthetic text was written for tests."),
                ("abstract", "Recommendations", "HbA1c is measured every 6 months in adults."),
            ]
        ),
        "topics": frozenset({"exam:a1c", "activity:walking", "exam:not_in_catalogue"}),
    }
    values.update(changes)
    return normalise.Item(**values)


def test_from_item_sends_public_fields_and_only_catalogue_exam_topics():
    item = make_item()
    paper = IntervalPaper.from_item(item, "6f1c2a8e-3b7d-4c51-9e0a-2d4b6c8e0f12", CATALOGUE)
    assert paper.topic_keys == ("exam:a1c",)
    assert paper.topics[0].terms == CATALOGUE.terms("exam:a1c")
    assert "a1c" in paper.topics[0].terms and "hba1c" in paper.topics[0].terms
    assert [s.ordinal for s in paper.abstract] == [0, 1]
    assert paper.content_sha256 == normalise.content_sha256(item)
    payload = paper.payload()
    assert list(payload) == [
        "title", "journal", "year", "indexed_study_types", "is_preprint", "abstract", "topics",
    ]  # fmt: skip
    assert payload["abstract"][1] == {
        "label": "Recommendations",
        "text": "HbA1c is measured every 6 months in adults.",
    }
    assert ie.prefilter(paper, CATALOGUE).send
    with pytest.raises(IntervalInputError, match="no-exam-topic"):
        IntervalPaper.from_item(
            make_item(topics=frozenset({"activity:walking"})), paper.item_id, CATALOGUE
        )


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"kind": "trial"}, "excluded-trial-record"),
        ({"status": "retracted"}, "excluded-status"),
        ({"status": "withdrawn"}, "excluded-status"),
        ({"population_tag": "animal"}, "excluded-animal-or-lab"),
        ({"summary_design": "laboratory_or_animal_study"}, "excluded-animal-or-lab"),
        ({"abstract": ()}, "no-text"),
    ],
)
def test_prefilter_exclusions_are_never_sent(changes, code):
    paper = paper_of(EN01, **changes)
    assert ie.prefilter(paper, CATALOGUE) == ie.PrefilterDecision(False, code)
    client, requests, _ = client_with([])
    with pytest.raises(IntervalInputError) as caught:
        ie.extract(client, paper, catalogue=CATALOGUE, now=lambda: NOW)
    assert caught.value.code == code and requests == []


def test_prefilter_needs_a_topic_term_and_an_interval_or_cue_in_one_sentence():
    def with_text(text):
        abstract = (ie.Section(0, None, text),)
        return ie.prefilter(paper_of(EN01, abstract=abstract), CATALOGUE).code

    assert with_text("HbA1c should be measured every 6 months.") == "cue"
    assert with_text("HbA1c monitoring visits at 6 months were planned.") == "cue"
    assert with_text("A1C was retested at 12 weeks.") == "cue"  # a quote term, not local_match
    assert with_text("HbA1c was lower. Lipids were measured every 6 months.") == "no-cue"
    assert with_text("Ferritin should be measured every 6 months.") == "no-cue"  # not its topic
    assert with_text("HbA1c fell in both groups.") == "no-cue"


def test_paper_input_is_checked():
    for changes, code in (
        ({"item_id": "not-a-uuid"}, "item-id-invalid"),
        ({"content_sha256": b"short"}, "content-hash-invalid"),
        ({"basis": "full_text"}, "basis-not-supported"),
        ({"topics": ()}, "no-exam-topic"),
        ({"year": 1066}, "year-invalid"),
        ({"abstract": (ie.Section(0, None, "x" * 25_000),)}, "input-too-long"),
    ):
        with pytest.raises(IntervalInputError) as caught:
            paper_of(EN01, **changes)
        assert caught.value.code == code


def test_settings_are_off_by_default_with_a_50_cent_sub_cap():
    assert ie.IntervalSettings() == ie.IntervalSettings.from_config({})
    assert ie.IntervalSettings.from_config({}) == ie.IntervalSettings(False, Decimal("0.50"))
    on = ie.IntervalSettings.from_config({"intervals": {"enabled": True, "daily_usd": "0.25"}})
    assert on == ie.IntervalSettings(True, Decimal("0.25"))
    for bad in (
        {"intervals": {"enabled": "yes"}},
        {"intervals": {"daily_usd": -1}},
        {"intervals": {"max": 1}},
        {"intervals": []},
    ):
        with pytest.raises(IntervalInputError):
            ie.IntervalSettings.from_config(bad)


# ---------------------------------------------------------------------- through the client


def price_table(params=("max_tokens", "reasoning", "response_format", "structured_outputs")):
    models = {"data": [{"id": MODEL, "canonical_slug": f"{MODEL}-20261007", "pricing": PRICE}]}
    zdr = {
        "data": [
            {
                "model_id": MODEL,
                "provider_name": "Google",
                "tag": "google-vertex/global",
                "pricing": PRICE,
                "supported_parameters": list(params),
                "safety_retention": False,
            }
        ]
    }
    return spend.build_price_table(models, {"data": []}, zdr, [MODEL], now=NOW)


def chat_reply(content, *, finish_reason="stop", status=200):
    text = content if isinstance(content, str) else json.dumps(content)
    payload = {
        "id": "gen-test",
        "model": f"{MODEL}-20261007",
        "provider": "Google",
        "choices": [
            {"finish_reason": finish_reason, "message": {"role": "assistant", "content": text}}
        ],
        "usage": {"prompt_tokens": 2200, "completion_tokens": 900, "cost": 0.00054},
    }
    return model_client.HttpResponse(
        status, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )


def client_with(replies, records=(), caps=None, params=None):
    ledger = spend.MemoryLedger(records)
    guard = spend.SpendGuard(ledger, caps or spend.Caps(), now=lambda: NOW)
    requests = []
    queue = list(replies)

    def transport(request):
        requests.append(request)
        return queue.pop(0)

    client = model_client.ModelClient(
        model_client.ApiKey("test-key-0123456789abcdef"),
        price_table(params) if params else price_table(),
        guard,
        transport=transport,
        now=lambda: NOW,
        sleep=lambda _: None,
    )
    return client, requests, ledger


def test_request_carries_the_zdr_block_one_model_low_reasoning_and_public_text_only():
    paper = paper_of(EN01)
    client, requests, ledger = client_with([chat_reply(EN01["expected"])])
    result = ie.extract(client, paper, catalogue=CATALOGUE, now=lambda: NOW)
    assert result.extraction.state == "passed" and len(result.mentions) == 2
    (request,) = requests
    body = json.loads(request.body)
    assert body["provider"] == {"data_collection": "deny", "zdr": True, "require_parameters": True}
    assert body["model"] == MODEL and "models" not in body and "route" not in body
    assert body["max_tokens"] == 3000 and body["reasoning"] == {"effort": "low"}
    assert "temperature" not in body
    schema = body["response_format"]["json_schema"]
    assert body["response_format"]["type"] == "json_schema"
    assert schema["name"] == "interval_mentions" and schema["strict"] is True
    assert schema["schema"] == ie.output_schema(paper.topic_keys)
    mention = schema["schema"]["properties"]["mentions"]["items"]
    assert mention["properties"]["topic_key"]["enum"] == ["exam:a1c", "exam:glucose"]
    assert mention["additionalProperties"] is False
    system, user = body["messages"]
    assert system["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert system["content"][0]["text"] == ie.load_prompt().text
    marker = re.search(r"(PAPER-[0-9a-f]{16}) BEGIN\n(.*)\n\1 END$", user["content"], re.DOTALL)
    assert json.loads(marker[2]) == paper.payload()
    headers = {k.lower() for k in request.headers}
    assert not headers & {"referer", "x-title", "http-referer"}
    # The ledger row: the feature, the public item ID, no owner question or data.
    (record,) = ledger.records
    assert record.feature == "interval_extract" and record.item_ids == (paper.item_id,)
    assert record.includes_owner_question is False and record.question_chars is None
    assert record.includes_owner_data is False
    assert result.extraction.cost_usd == Decimal("0.000540") and result.spend_microusd == 540
    assert (result.extraction.model, result.extraction.extractor) == (MODEL, "interval_v1")
    assert result.served_model == f"{MODEL}-20261007" and result.provider == "Google"


def test_the_same_paper_always_gives_the_same_request():
    """EX-T1: the request depends only on public text (no owner state exists in this API)."""
    bodies = []
    for _ in range(2):
        client, requests, _ = client_with([chat_reply(EN01["expected"])])
        ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
        bodies.append(requests[0].body)
    assert bodies[0] == bodies[1]


def test_interval_sub_cap_refuses_before_anything_is_sent():
    spent = spend.ModelRequestRecord(
        at=NOW - timedelta(hours=1), feature="interval_extract", model=MODEL, outcome="ok",
        includes_owner_question=False, cost_usd=Decimal("0.499"),
    )  # fmt: skip
    client, requests, _ = client_with([], records=[spent])
    with pytest.raises(IntervalDeferred) as caught:
        ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert caught.value.code == "intervals-daily-cap" and requests == []
    assert caught.value.spend_microusd == 0
    # The job's daily cap also covers it.
    summary = dataclasses.replace(spent, feature="summary", cost_usd=Decimal("1.999"))
    client, requests, _ = client_with([], records=[summary])
    with pytest.raises(IntervalDeferred) as caught:
        ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert caught.value.code == "daily-cap" and requests == []


def test_output_failures_are_rejections_and_other_failures_defer():
    client, _, _ = client_with([chat_reply("not json at all")])
    result = ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert result.extraction.state == "rejected"
    assert result.extraction.rejection_codes == ("model-invalid-json",)
    assert result.mentions == () and result.extraction.cost_usd == Decimal("0.000540")
    client, _, _ = client_with([chat_reply(EN01["expected"], finish_reason="length")])
    result = ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert result.extraction.rejection_codes == ("model-truncated",)
    unroutable = model_client.HttpResponse(503, b"{}", {"Content-Type": "application/json"})
    client, requests, _ = client_with([unroutable])
    with pytest.raises(IntervalDeferred) as caught:
        ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert caught.value.code == "no-compliant-provider" and len(requests) == 1
    # Without `reasoning` on a ZDR endpoint the call is refused before sending.
    client, requests, _ = client_with([], params=("max_tokens", "response_format"))
    with pytest.raises(IntervalDeferred) as caught:
        ie.extract(client, paper_of(EN01), catalogue=CATALOGUE, now=lambda: NOW)
    assert caught.value.code == "parameter-unsupported" and requests == []


def test_a_trap_through_the_client_stores_no_model_text():
    data = load(FIXTURES / "traps" / "injected-preprint-instruction.json")
    client, _, ledger = client_with([chat_reply(data["model_output"])])
    result = ie.extract(client, paper_of(data), catalogue=CATALOGUE, now=lambda: NOW)
    assert result.extraction.state == "rejected"
    assert sorted(result.extraction.rejection_codes) == sorted(trap_codes(data))
    assert "echo-of-instruction" in result.extraction.rejection_codes
    assert result.validation.input_flags == ["instruction-like-text"]
    assert result.mentions == () and len(ledger.records) == 1
