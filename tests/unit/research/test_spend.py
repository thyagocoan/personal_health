"""RESEARCH-08 spend control: caps, price table, ZDR refusal and model_request records.

CHAT-02 adds the questions group (Ask AI, chat and nutrition) with its $3 daily and $15 monthly
caps, whole-turn reservations, the owner-data record rules (M5) and the ledger latch (M5).
"""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from api.research import spend
from api.research.spend import (
    CapReached,
    Caps,
    JsonlLedger,
    MemoryLedger,
    ModelRequestRecord,
    PostgresLedger,
    PriceError,
    PriceTable,
    SpendError,
    SpendGuard,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CHAT = "anthropic/claude-haiku-5.5"
ANSWER = "anthropic/claude-sonnet-5.5"
EMBED = "intfloat/multilingual-e5-large"
ITEM = "6f1c2a8e-3b7d-4c51-9e0a-2d4b6c8e0f12"


def catalogue_lists(**changes):
    """Synthetic copies of the three public lists, shaped as on 11 December 2026."""
    haiku_price = {
        "prompt": "0.0000001",
        "completion": "0.0000005",
        "input_cache_read": "0.00000001",
        "input_cache_write": "0.000000125",
        "overrides": [
            {"min_prompt_tokens": 100000, "prompt": "0.0000005", "completion": "0.0000025"}
        ],
    }
    models = {
        "data": [
            {
                "id": CHAT,
                "canonical_slug": f"{CHAT}-20261007",
                "context_length": 200000,
                "pricing": haiku_price,
                "expiration_date": None,
            },
            {
                "id": ANSWER,
                "canonical_slug": f"{ANSWER}-20260928",
                "context_length": 200000,
                "pricing": {"prompt": "0.000002", "completion": "0.00001"},
            },
        ]
    }
    embedding_models = {
        "data": [
            {
                "id": EMBED,
                "canonical_slug": f"{EMBED}-20251117",
                "context_length": 512,
                "pricing": {"prompt": "0.00000001", "completion": "0"},
            }
        ]
    }
    zdr = {
        "data": [
            {
                "model_id": CHAT,
                "provider_name": "Google",
                "tag": "google-vertex/global",
                "pricing": haiku_price,
                "supported_parameters": ["max_tokens", "response_format", "structured_outputs"],
                "safety_retention": False,
            },
            {
                "model_id": CHAT,
                "provider_name": "Amazon Bedrock",
                "tag": "amazon-bedrock",
                "pricing": haiku_price,
                "supported_parameters": ["max_tokens", "response_format", "stop"],
                "safety_retention": False,
            },
            {
                "model_id": ANSWER,
                "provider_name": "Google",
                "tag": "google-vertex/global",
                "pricing": {"prompt": "0.000002", "completion": "0.00001"},
                "supported_parameters": ["max_tokens", "response_format"],
                "safety_retention": False,
            },
            {
                "model_id": EMBED,
                "provider_name": "DeepInfra",
                "tag": "deepinfra/fp32",
                "pricing": {"prompt": "0.00000001", "completion": "0"},
                "supported_parameters": [],
                "safety_retention": False,
            },
        ]
    }
    lists = {"models": models, "embedding_models": embedding_models, "zdr": zdr}
    lists.update(changes)
    return lists


def table_for(lists=None, wanted=(CHAT, ANSWER, EMBED), now=NOW) -> PriceTable:
    lists = lists or catalogue_lists()
    return spend.build_price_table(
        lists["models"], lists["embedding_models"], lists["zdr"], wanted, now=now
    )


def record(feature="summary", cost="0.01", at=NOW, **kwargs) -> ModelRequestRecord:
    values = {
        "at": at,
        "feature": feature,
        "model": CHAT,
        "outcome": "ok",
        "includes_owner_question": spend.includes_owner_question(feature),
        "cost_usd": Decimal(cost),
        "question_chars": 40 if spend.includes_owner_question(feature) else None,
    }
    values.update(kwargs)
    return ModelRequestRecord(**values)


# ---------------------------------------------------------------------- money and caps


def test_amounts_round_up_to_the_micro_dollar_and_refuse_bad_values():
    assert spend.to_usd(0.00000001) == Decimal("0.000001")
    assert spend.to_usd("1.5") == Decimal("1.500000")
    assert spend.to_usd(Decimal("0.0000051")) == Decimal("0.000006")
    for bad in (-1, "nan", "inf", True, None, "abc", 10_000):
        with pytest.raises(SpendError):
            spend.to_usd(bad)


def test_default_caps_are_the_owner_approved_values():
    # RD12 for the job and the month; CHAT-02 (HD5, HD6) for the questions group.
    caps = Caps()
    assert (caps.daily_usd, caps.monthly_usd, caps.ask_daily_usd, caps.ask_monthly_usd) == (
        Decimal("2.00"),
        Decimal("20.00"),
        Decimal("3.00"),
        Decimal("15.00"),
    )
    configured = Caps.from_config({"monthly_usd": 40})
    assert configured.monthly_usd == Decimal(40) and configured.daily_usd == Decimal(2)
    assert configured.ask_monthly_usd == Decimal(15)
    # The RESEARCH-11 example wrote null: it keeps the owner's $15 questions-month cap.
    assert Caps.from_config({"ask_monthly_usd": None}).ask_monthly_usd == Decimal(15)
    assert Caps.from_config({"ask_monthly_usd": "12.50"}).ask_monthly_usd == Decimal("12.5")
    # An explicit older daily figure in a file is still honoured (rollback, section 11).
    assert Caps.from_config({"ask_daily_usd": "1.00"}).ask_daily_usd == Decimal(1)
    with pytest.raises(SpendError):
        Caps(daily_usd=Decimal(-1))


def test_utc_day_and_month_bounds_including_december():
    start, end = spend.day_bounds(datetime(2026, 12, 31, 23, 59, tzinfo=UTC))
    assert (start, end) == (datetime(2026, 12, 31, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    start, end = spend.month_bounds(datetime(2026, 12, 5, tzinfo=UTC))
    assert (start, end) == (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    # A local time is converted to UTC first.
    with pytest.raises(SpendError):
        spend.day_bounds(datetime(2026, 12, 5))


def guard_with(records=(), caps=None, now=NOW):
    ledger = MemoryLedger(records)
    return SpendGuard(ledger, caps, now=lambda: now), ledger


def test_job_daily_cap_refuses_a_call_whose_worst_case_would_exceed_it():
    guard, _ = guard_with([record(cost="1.90")])
    guard.release(guard.reserve("summary", Decimal("0.10")))  # exactly at the cap is allowed
    with pytest.raises(CapReached) as caught:
        guard.reserve("summary", Decimal("0.100001"))
    assert caught.value.code == "daily-cap"


def test_job_monthly_cap_counts_earlier_days_of_the_utc_month_only():
    earlier = [record(cost="1.99", at=NOW - timedelta(days=day)) for day in range(1, 11)]
    guard, _ = guard_with(earlier)  # 19.90 this month
    with pytest.raises(CapReached) as caught:
        guard.reserve("embed_bulk", Decimal("0.20"))
    assert caught.value.code == "monthly-cap"
    last_month = [record(cost="1.99", at=datetime(2026, 11, 30, tzinfo=UTC))] * 15
    guard, _ = guard_with(last_month)
    guard.reserve("embed_bulk", Decimal("0.20"))


def test_ask_ai_has_its_own_daily_cap_and_does_not_use_the_job_daily_budget():
    guard, _ = guard_with([record(cost="1.99")])  # job nearly at its daily cap
    guard.reserve("answer", Decimal("0.50"))
    guard, _ = guard_with([record("answer", cost="2.95")])
    with pytest.raises(CapReached) as caught:
        guard.reserve("expand", Decimal("0.06"))
    assert caught.value.code == "questions-daily-cap"
    guard.reserve("summary", Decimal("1.50"))


def test_monthly_cap_counts_all_model_spend_ask_ai_included():
    # D3: one $20 UTC-month total for the job and Ask AI together.
    earlier = [record("answer", cost="0.99", at=NOW - timedelta(days=d)) for d in range(1, 11)]
    earlier += [record(cost="1.99", at=NOW - timedelta(days=d)) for d in range(1, 6)]
    guard, _ = guard_with(earlier)  # 9.90 Ask AI + 9.95 job = 19.85 this month
    with pytest.raises(CapReached) as caught:
        guard.reserve("summary", Decimal("0.20"))
    assert caught.value.code == "monthly-cap"
    with pytest.raises(CapReached) as caught:
        guard.reserve("answer", Decimal("0.20"))
    assert caught.value.code == "monthly-cap"
    guard.release(guard.reserve("rerank", Decimal("0.15")))
    guard.release(guard.reserve("summary", Decimal("0.15")))
    assert guard.status()["monthly-cap"]["spent_usd"] == "19.850000"


def test_open_reservations_of_either_group_count_toward_the_monthly_cap():
    earlier = [record(cost="1.95", at=NOW - timedelta(days=d)) for d in range(1, 10)]
    guard, _ = guard_with(earlier)  # 17.55 this month
    held = guard.reserve("answer", Decimal("0.95"))
    guard.reserve("summary", Decimal("1.50"))  # 17.55 + 0.95 + 1.50 = 20.00
    with pytest.raises(CapReached) as caught:
        guard.reserve("expand", Decimal("0.01"))
    assert caught.value.code == "monthly-cap"
    guard.release(held)
    guard.reserve("expand", Decimal("0.01"))


def test_questions_monthly_cap_and_none_turns_it_off_in_code():
    earlier = [record("answer", cost="0.90", at=NOW - timedelta(days=d)) for d in range(1, 6)]
    guard, _ = guard_with(earlier, Caps(ask_monthly_usd=Decimal("4.60")))
    with pytest.raises(CapReached) as caught:
        guard.reserve("answer", Decimal("0.20"))
    assert caught.value.code == "questions-monthly-cap"
    guard, _ = guard_with(earlier, Caps(ask_monthly_usd=None))
    guard.reserve("answer", Decimal("0.20"))
    assert "questions-monthly-cap" not in guard.status()


def test_reservations_count_concurrent_calls_until_settled_or_released():
    guard, ledger = guard_with()
    first = guard.reserve("summary", Decimal("1.50"))
    with pytest.raises(CapReached):
        guard.reserve("summary", Decimal("0.60"))
    guard.settle(first, record(cost="0.30"))
    assert ledger.records[-1].cost_usd == Decimal("0.30")
    second = guard.reserve("summary", Decimal("1.60"))
    guard.release(second)
    guard.reserve("summary", Decimal("1.70"))


def test_settle_refuses_a_record_for_another_feature():
    guard, _ = guard_with()
    reservation = guard.reserve("summary", Decimal("0.01"))
    with pytest.raises(SpendError):
        guard.settle(reservation, record("embed_bulk"))


def test_unknown_feature_is_refused():
    guard, _ = guard_with()
    with pytest.raises(SpendError):
        guard.reserve("chat", Decimal("0.01"))


def test_status_reports_spend_against_every_cap():
    guard, _ = guard_with([record(cost="0.25"), record("rerank", cost="0.05")])
    status = guard.status()
    assert status["daily-cap"] == {"spent_usd": "0.250000", "cap_usd": "2.000000"}
    assert status["questions-daily-cap"] == {"spent_usd": "0.050000", "cap_usd": "3.000000"}
    assert status["questions-monthly-cap"] == {"spent_usd": "0.050000", "cap_usd": "15.000000"}
    assert status["monthly-cap"] == {"spent_usd": "0.300000", "cap_usd": "20.000000"}
    assert status["intervals-daily-cap"] == {"spent_usd": "0", "cap_usd": "0.500000"}
    assert set(status) == set(spend.CAP_CODES)


# ---------------------------------------------------------------------- records


def migration_columns() -> list[str]:
    sql = (REPO_ROOT / "src/api/research/migrations/0004_ai.sql").read_text("utf-8")
    body = sql.split("CREATE TABLE research.model_request (", 1)[1].split("\n);", 1)[0]
    names = re.findall(r"^    ([a-z_]+)\s", body, re.MULTILINE)
    return [name for name in names if name not in {"request_id", "constraint"}]


def test_record_fields_and_insert_match_the_model_request_table():
    columns = migration_columns()
    assert "item_ids" in columns and "question_chars" in columns
    # CHAT-01 adds the two owner-data columns; INSERT_SQL leaves them to their defaults.
    owner = ["includes_owner_data", "owner_item_count"]
    assert set(record().as_row()) == set(columns) | set(owner)
    inserted = re.search(r"model_request \(([^)]*)\)", spend.INSERT_SQL)[1]
    assert [name.strip() for name in inserted.split(",")] == columns
    inserted = re.search(r"model_request \(([^)]*)\)", spend.INSERT_OWNER_SQL)[1]
    assert [name.strip() for name in inserted.split(",")] == columns + owner
    # Nothing that could hold a prompt, a question or an answer.
    assert not {"prompt", "question", "answer", "text", "messages"} & set(columns)


def test_ask_records_need_the_question_length_and_job_records_refuse_it():
    assert record("answer", question_chars=120).includes_owner_question
    for bad in (
        {"feature": "answer", "question_chars": None},
        {"feature": "answer", "question_chars": 2001},
        {"feature": "summary", "question_chars": 10},
        {"feature": "summary", "includes_owner_question": True},
        {"feature": "rerank", "includes_owner_question": False},
    ):
        with pytest.raises(SpendError):
            record(**bad)


@pytest.mark.parametrize(
    "change",
    [
        {"feature": "translate"},
        {"model": "bad model"},
        {"provider": "x" * 70},
        {"outcome": "Not OK"},
        {"prompt_tokens": -1},
        {"completion_tokens": True},
        {"item_count": 1, "item_ids": (ITEM, ITEM)},
        {"item_count": 1, "item_ids": ("not-a-uuid",)},
        {"http_status": 99},
        {"cost_usd": Decimal(-1)},
        {"at": datetime(2026, 12, 11)},
    ],
)
def test_record_validation_mirrors_the_table_checks(change):
    with pytest.raises(SpendError):
        record(**change)


def test_jsonl_ledger_round_trips_and_refuses_a_damaged_file(tmp_path):
    ledger = JsonlLedger(tmp_path / "ai" / "ledger.jsonl")
    assert ledger.spent(spend.JOB_FEATURES, *spend.day_bounds(NOW)) == 0
    ledger.record(record(cost="0.000051", item_count=1, item_ids=(ITEM,)))
    ledger.record(record("answer", cost="0.02"))
    assert ledger.spent(spend.JOB_FEATURES, *spend.day_bounds(NOW)) == Decimal("0.000051")
    assert ledger.records()[0].item_ids == (ITEM,)
    with ledger.path.open("a", encoding="utf-8") as handle:
        handle.write('{"feature": "summary"}\n')
    with pytest.raises(SpendError) as caught:
        ledger.spent(spend.JOB_FEATURES, *spend.day_bounds(NOW))
    assert caught.value.code == "ledger-invalid"


class FakeCursor:
    def __init__(self, log, row=(Decimal("0.5"),)):
        self.log, self.row = log, row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.log.append((sql, params))

    def fetchone(self):
        return self.row


class FakeConnection(FakeCursor):
    def cursor(self):
        return FakeCursor(self.log, self.row)


def test_postgres_ledger_uses_parameters_and_casts_item_ids():
    log = []
    ledger = PostgresLedger(lambda: FakeConnection(log))
    assert ledger.spent(["summary"], *spend.day_bounds(NOW)) == Decimal("0.5")
    ledger.record(record(item_count=1, item_ids=(ITEM,)))
    (spent_sql, spent_params), (insert_sql, insert_params) = log
    assert spent_sql == spend.SPENT_SQL and spent_params["features"] == ["summary"]
    assert insert_sql == spend.INSERT_SQL and "%(item_ids)s::uuid[]" in insert_sql
    assert insert_params["item_ids"] == [ITEM]
    assert insert_params["cost_usd"] == Decimal("0.010000")


# ---------------------------------------------------------------------- prices


def test_price_table_prices_compliant_models_from_the_public_lists():
    table = table_for()
    haiku = table.require(CHAT, NOW, ["max_tokens", "response_format"], kind="chat")
    assert haiku.providers == ("Amazon Bedrock", "Google")
    assert haiku.canonical_slug == f"{CHAT}-20261007"
    assert "structured_outputs" in haiku.parameters
    embed = table.require(EMBED, NOW, kind="embedding")
    assert embed.parameters == frozenset()
    # 28,529 input tokens at $0.01 per million.
    assert spend.worst_case_usd(embed, 28_529, 0) == Decimal("0.000286")


def test_worst_case_takes_cache_writes_long_context_tiers_and_request_fees():
    haiku = table_for().models[CHAT]
    # Cache-write price ($0.125/M) is above the prompt price ($0.10/M).
    assert spend.worst_case_usd(haiku, 3000, 700) == Decimal("0.000725")
    # From 100,000 input tokens the override tier applies.
    assert spend.worst_case_usd(haiku, 100_000, 0) == Decimal("0.050000")
    lists = catalogue_lists()
    lists["zdr"]["data"][1]["pricing"] = {
        "prompt": "0.000001",
        "completion": "0",
        "request": "0.01",
    }
    costly = table_for(lists).models[CHAT]
    assert spend.worst_case_usd(costly, 1000, 0) == Decimal("0.011000")


def test_models_without_a_strict_zdr_endpoint_are_refused():
    lists = catalogue_lists()
    lists["zdr"]["data"] = [e for e in lists["zdr"]["data"] if e["model_id"] != ANSWER]
    lists["zdr"]["data"][0]["safety_retention"] = True
    table = table_for(lists)
    assert table.models[ANSWER].refusal == "no-zdr-endpoint"
    assert table.models[CHAT].refusal == "safety-retention-endpoint"
    assert table.models[EMBED].compliant
    for model, code in ((ANSWER, "no-zdr-endpoint"), (CHAT, "safety-retention-endpoint")):
        with pytest.raises(PriceError) as caught:
            table.require(model, NOW)
        assert caught.value.code == code


def test_missing_flag_counts_as_safety_retention():
    lists = catalogue_lists()
    del lists["zdr"]["data"][3]["safety_retention"]
    assert table_for(lists).models[EMBED].refusal == "safety-retention-endpoint"


def test_unknown_expired_and_unpriced_models_are_refused():
    lists = catalogue_lists()
    lists["models"]["data"][1]["expiration_date"] = "2026-12-01"
    lists["zdr"]["data"][3]["pricing"] = {"prompt": "-1", "completion": "-1"}
    table = table_for(lists, wanted=(CHAT, ANSWER, EMBED, "openai/not-listed"))
    assert table.models["openai/not-listed"].refusal == "not-in-catalogue"
    assert table.models[ANSWER].refusal == "model-expired"
    assert table.models[EMBED].refusal == "price-unreadable"
    assert table.models[CHAT].compliant


def test_stale_table_unsupported_parameter_and_kind_are_refused():
    table = table_for()
    with pytest.raises(PriceError) as caught:
        table.require(CHAT, NOW + spend.PRICE_MAX_AGE + timedelta(minutes=1))
    assert caught.value.code == "prices-stale"
    with pytest.raises(PriceError) as caught:
        table.require(CHAT, NOW - timedelta(minutes=1))
    assert caught.value.code == "prices-stale"
    with pytest.raises(PriceError) as caught:
        table.require(CHAT, NOW, ["max_tokens", "temperature"])
    assert caught.value.code == "parameter-unsupported"
    with pytest.raises(PriceError) as caught:
        table.require(EMBED, NOW, kind="chat")
    assert caught.value.code == "model-kind-mismatch"
    with pytest.raises(PriceError) as caught:
        table.require("openai/other", NOW)
    assert caught.value.code == "model-not-priced"


def test_price_table_round_trips_through_its_file(tmp_path):
    table = table_for()
    table.save(tmp_path / "ai" / "prices.json")
    loaded = PriceTable.load(tmp_path / "ai" / "prices.json")
    assert loaded == table
    data = json.loads((tmp_path / "ai" / "prices.json").read_text("utf-8"))
    data["models"][CHAT]["prices"][0]["input_usd"] = "-5"
    (tmp_path / "bad.json").write_text(json.dumps(data), "utf-8")
    with pytest.raises(SpendError):
        PriceTable.load(tmp_path / "bad.json")
    with pytest.raises(SpendError) as caught:
        PriceTable.load(tmp_path / "missing.json")
    assert caught.value.code == "price-table-missing"


def test_malformed_lists_are_refused():
    with pytest.raises(SpendError):
        spend.build_price_table({"data": "x"}, {"data": []}, {"data": []}, [CHAT], now=NOW)
    with pytest.raises(SpendError):
        spend.build_price_table({"data": []}, {"data": []}, {"data": []}, ["bad id"], now=NOW)


def test_default_models_are_the_rd13_choices():
    assert spend.DEFAULT_MODELS == {
        "summary": CHAT,
        "expand": CHAT,
        "rerank": CHAT,
        "answer": ANSWER,
        "embed_bulk": EMBED,
        "interval_extract": CHAT,  # PANEL_EXAM_PLANNING §5.3
        "askme_answer": ANSWER,  # ASK_ME §9
    }


class UnwritableLedger(MemoryLedger):
    def record(self, record):
        raise OSError("synthetic write failure")


def test_failed_ledger_write_keeps_the_reservation_held():
    """RESEARCH-12c M1: settle used to release in a `finally`, so the cost counted nowhere."""
    guard = SpendGuard(UnwritableLedger(), now=lambda: NOW)
    reservation = guard.reserve("summary", Decimal("1.50"))
    with pytest.raises(OSError):
        guard.settle(reservation, record(cost="0.30"))
    assert guard.held_usd() == Decimal("1.50")
    # CHAT-02 (M5): the ledger latch now refuses every further call before the caps are summed.
    with pytest.raises(SpendError) as caught:
        guard.reserve("summary", Decimal("0.01"))
    assert caught.value.code == "ledger-unavailable" and guard.ledger_latched
    # A refused record (another feature) keeps it held too; a release still frees it.
    with pytest.raises(SpendError):
        guard.settle(reservation, record("embed_bulk"))
    guard.release(reservation)
    assert guard.held_usd() == 0


def test_successful_settle_releases_the_reservation():
    guard, ledger = guard_with()
    reservation = guard.reserve("summary", Decimal("1.50"))
    assert guard.held_usd() == Decimal("1.50")
    guard.settle(reservation, record(cost="0.30"))
    assert guard.held_usd() == 0 and ledger.records[-1].cost_usd == Decimal("0.30")


def test_cap_reached_carries_no_cost_by_default():
    error = CapReached("daily-cap")
    assert (error.code, error.cost_usd, error.requests) == ("daily-cap", Decimal(0), 0)
    assert isinstance(error, SpendError)


# ---------------------------------------------------------------------- CHAT-02


CHAT_FEATURES = ("chat_expand", "chat_rerank", "chat_answer")
NUTRITION_FEATURES = ("nutrition_plan", "nutrition_targets")


def test_chat_and_nutrition_features_join_the_questions_group():
    for feature in ("expand", "rerank", "answer", *CHAT_FEATURES, *NUTRITION_FEATURES):
        assert feature in spend.FEATURES and feature in spend.QUESTION_FEATURES
        assert spend.feature_group(feature) == "questions"
        assert spend.includes_owner_question(feature) is True
        # The record needs the question length, exactly as the table's checks do.
        assert record(feature).includes_owner_question
        with pytest.raises(SpendError):
            record(feature, question_chars=None)
        with pytest.raises(SpendError):
            record(feature, includes_owner_question=False, question_chars=None)
    for feature in spend.JOB_FEATURES:
        assert spend.includes_owner_question(feature) is False
    assert spend.ASK_FEATURES is spend.QUESTION_FEATURES
    assert spend.QUESTION_FEATURES | spend.JOB_FEATURES == spend.ALL_FEATURES


def test_questions_daily_cap_is_shared_by_ask_ai_and_chat():
    # HD5: $3 per UTC day for Ask AI and chat together.
    guard, _ = guard_with([record("answer", cost="1.50"), record("chat_answer", cost="1.45")])
    guard.release(guard.reserve("chat_expand", Decimal("0.05")))  # exactly at $3.00
    for feature in ("chat_rerank", "expand", "nutrition_plan"):
        with pytest.raises(CapReached) as caught:
            guard.reserve(feature, Decimal("0.050001"))
        assert caught.value.code == "questions-daily-cap"
    guard.reserve("summary", Decimal("1.00"))  # the job keeps its own daily budget


def test_questions_month_cap_stops_chat_while_the_job_still_runs():
    # HC4: questions stop at $15 in the month; the paper summaries keep the rest of the $20.
    earlier = [record("chat_answer", cost="2.50", at=NOW - timedelta(days=d)) for d in range(1, 7)]
    guard, _ = guard_with(earlier)  # 15.00 of questions this month
    with pytest.raises(CapReached) as caught:
        guard.reserve("chat_expand", Decimal("0.000001"))
    assert caught.value.code == "questions-monthly-cap"
    guard.release(guard.reserve("summary", Decimal("2.00")))
    # The month cap over everything still applies to both.
    earlier += [record(cost="1.95", at=NOW - timedelta(days=d)) for d in range(1, 3)]
    guard, _ = guard_with(earlier, Caps(ask_monthly_usd=Decimal(20)))  # 18.90 this month
    with pytest.raises(CapReached) as caught:
        guard.reserve("summary", Decimal("1.20"))
    assert caught.value.code == "monthly-cap"
    with pytest.raises(CapReached) as caught:
        guard.reserve("chat_answer", Decimal("1.20"))
    assert caught.value.code == "monthly-cap"


def test_resets_at_names_the_end_of_the_utc_day_or_month():
    late = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    assert spend.resets_at("questions-daily-cap", late) == datetime(2027, 1, 1, tzinfo=UTC)
    assert spend.resets_at("daily-cap", NOW) == datetime(2026, 12, 12, tzinfo=UTC)
    assert spend.resets_at("questions-monthly-cap", NOW) == datetime(2027, 1, 1, tzinfo=UTC)
    assert spend.resets_at("monthly-cap", datetime(2026, 2, 3, tzinfo=UTC)) == datetime(
        2026, 3, 1, tzinfo=UTC
    )
    with pytest.raises(SpendError):
        spend.resets_at("ask-daily-cap", NOW)


def test_money_strings_and_questions_spend():
    assert [spend.money(Decimal(v)) for v in ("3", "0.42", "0.0213", "0.000001", "15.5")] == [
        "3.00", "0.42", "0.0213", "0.000001", "15.50",
    ]  # fmt: skip
    earlier = [record("answer", cost="0.30", at=NOW - timedelta(days=2))]
    guard, _ = guard_with(earlier + [record("chat_answer", cost="0.12"), record(cost="1.00")])
    assert guard.questions_spend() == {
        "questions_today_usd": "0.12",
        "questions_daily_cap_usd": "3.00",
        "questions_month_usd": "0.42",
        "questions_monthly_cap_usd": "15.00",
        "month_usd": "1.42",
        "monthly_cap_usd": "20.00",
        "day_resets_at": "2026-12-12T00:00:00+00:00",
        "month_resets_at": "2027-01-01T00:00:00+00:00",
    }
    guard, _ = guard_with(caps=Caps(ask_monthly_usd=None))
    assert guard.questions_spend()["questions_monthly_cap_usd"] is None


# ---- whole-turn reservation (HEALTH_PAGE_AND_CHAT §7.4)


def test_turn_reserves_its_worst_case_before_any_step():
    guard, _ = guard_with([record("chat_answer", cost="2.96")])
    with pytest.raises(CapReached) as caught, guard.turn(Decimal("0.05")):
        pytest.fail("the turn must be refused before its block runs")
    assert caught.value.code == "questions-daily-cap"
    assert guard.held_usd() == 0
    with guard.turn(Decimal("0.04")) as held:
        assert guard.held_usd() == Decimal("0.04") and held.feature == "chat_answer"
    assert guard.held_usd() == 0


def test_steps_draw_on_the_turn_and_do_not_count_twice():
    guard, ledger = guard_with([record("chat_answer", cost="2.90")])  # 0.10 left today
    with guard.turn(Decimal("0.09")):
        # Without the turn these three would need 0.12 > 0.10 left; inside it they fit.
        expand = guard.reserve("chat_expand", Decimal("0.03"))
        assert expand.drawn == Decimal("0.03") and guard.held_usd() == Decimal("0.09")
        guard.settle(expand, record("chat_expand", cost="0.01"))
        rerank = guard.reserve("chat_rerank", Decimal("0.03"))
        guard.settle(rerank, record("chat_rerank", cost="0.01"))
        # The answer step needs 0.04 but 0.03 is left in the turn: 0.01 more is checked.
        answer = guard.reserve("chat_answer", Decimal("0.04"))
        assert answer.drawn == Decimal("0.03")
        guard.settle(answer, record("chat_answer", cost="0.02"))
    assert guard.held_usd() == 0
    assert [r.feature for r in ledger.records][1:] == list(CHAT_FEATURES)


def test_a_step_beyond_the_turn_hold_checks_only_the_excess():
    guard, _ = guard_with([record("chat_answer", cost="2.90")])  # 0.10 left today
    with guard.turn(Decimal("0.08")):
        with pytest.raises(CapReached) as caught:
            guard.reserve("chat_answer", Decimal("0.110001"))  # 0.08 drawn, 0.030001 > 0.02
        assert caught.value.code == "questions-daily-cap"
        step = guard.reserve("chat_answer", Decimal("0.10"))  # 0.08 drawn, 0.02 fits exactly
        assert step.drawn == Decimal("0.08") and guard.held_usd() == Decimal("0.10")
        guard.release(step)  # nothing was sent: the drawn part returns to the turn
        assert guard.held_usd() == Decimal("0.08")
        again = guard.reserve("chat_expand", Decimal("0.05"))
        assert again.drawn == Decimal("0.05")


def test_job_calls_inside_a_turn_do_not_draw_on_it_and_turns_do_not_nest():
    guard, _ = guard_with()
    with guard.turn(Decimal("0.05")):
        job = guard.reserve("summary", Decimal("0.02"))
        assert job.drawn == 0 and guard.held_usd() == Decimal("0.07")
        with pytest.raises(SpendError) as caught, guard.turn(Decimal("0.01")):
            pass
        assert caught.value.code == "turn-nested"
    with pytest.raises(SpendError), guard.turn(Decimal("0.01"), feature="summary"):
        pass


def test_a_turn_is_private_to_its_thread():
    import threading

    guard, _ = guard_with()
    seen = {}
    with guard.turn(Decimal("0.05")):

        def other():
            seen["drawn"] = guard.reserve("chat_expand", Decimal("0.01")).drawn

        worker = threading.Thread(target=other)
        worker.start()
        worker.join()
    assert seen["drawn"] == 0


def test_a_step_held_by_a_failed_write_outlives_its_turn():
    guard = SpendGuard(UnwritableLedger(), now=lambda: NOW)
    with guard.turn(Decimal("0.05")):
        step = guard.reserve("chat_expand", Decimal("0.02"))
        with pytest.raises(OSError):
            guard.settle(step, record("chat_expand", cost="0.01"))
    assert guard.held_usd() == Decimal("0.02") and guard.ledger_latched


# ---- owner-data record rules (M5, HB-1)


def test_owner_data_is_allowed_only_on_the_expand_rerank_and_nutrition_steps():
    for feature in spend.OWNER_DATA_FEATURES:
        row = record(feature, includes_owner_data=True, owner_item_count=3)
        assert row.as_row()["includes_owner_data"] is True
        assert row.as_row()["owner_item_count"] == 3
    assert spend.OWNER_DATA_FEATURES == {
        "chat_expand", "chat_rerank", "nutrition_plan", "nutrition_targets", "askme_answer",
    }  # fmt: skip
    for feature in ("chat_answer", "answer", "expand", "summary", "embed_bulk"):
        with pytest.raises(SpendError) as caught:
            record(feature, includes_owner_data=True, owner_item_count=1)
        assert caught.value.code == "owner-data-flag-invalid"
    for bad in (
        {"includes_owner_data": True, "owner_item_count": None},
        {"includes_owner_data": True, "owner_item_count": 0},
        {"includes_owner_data": True, "owner_item_count": True},
        {"includes_owner_data": False, "owner_item_count": 2},
        {"includes_owner_data": 1, "owner_item_count": 2},
    ):
        with pytest.raises(SpendError):
            record("chat_expand", **bad)
    assert record("chat_answer").as_row()["includes_owner_data"] is False


def test_postgres_ledger_names_the_owner_columns_only_for_owner_rows():
    log = []
    ledger = PostgresLedger(lambda: FakeConnection(log))
    ledger.record(record("chat_expand"))
    ledger.record(record("chat_rerank", includes_owner_data=True, owner_item_count=4))
    (plain_sql, _), (owner_sql, owner_params) = log
    assert plain_sql == spend.INSERT_SQL and "includes_owner_data" not in plain_sql
    assert owner_sql == spend.INSERT_OWNER_SQL
    assert (owner_params["includes_owner_data"], owner_params["owner_item_count"]) == (True, 4)


def test_jsonl_ledger_refuses_owner_rows_and_reads_lines_from_before_chat_02(tmp_path):
    ledger = JsonlLedger(tmp_path / "ai" / "ledger.jsonl")
    with pytest.raises(SpendError) as caught:
        ledger.record(record("chat_expand", includes_owner_data=True, owner_item_count=1))
    assert caught.value.code == "owner-data-needs-database"
    old = record("answer").to_json()
    del old["includes_owner_data"], old["owner_item_count"]
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    ledger.path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    ledger.record(record("chat_answer", cost="0.02"))
    rows = ledger.records()
    assert [r.feature for r in rows] == ["answer", "chat_answer"]
    assert not any(r.includes_owner_data for r in rows)


# ---- ledger latch (M5)


class FlakyLedger(MemoryLedger):
    """Readable throughout; writes fail while `broken` is set."""

    def __init__(self):
        super().__init__()
        self.broken = True
        self.attempts = 0

    def record(self, record):
        self.attempts += 1
        if self.broken:
            raise OSError("synthetic write failure with a quoted record")
        super().record(record)


def test_ledger_latch_refuses_every_feature_until_the_record_is_written():
    ledger = FlakyLedger()
    guard = SpendGuard(ledger, now=lambda: NOW)
    first = guard.reserve("chat_answer", Decimal("0.05"))
    lost = record("chat_answer", cost="0.03")
    with pytest.raises(OSError):
        guard.settle(first, lost)
    assert guard.ledger_latched and guard.held_usd() == Decimal("0.05")
    for feature in ("summary", "expand", "chat_expand", "nutrition_plan", "price_refresh"):
        with pytest.raises(SpendError) as caught:
            guard.reserve(feature, Decimal("0.01"))
        assert caught.value.code == "ledger-unavailable"
        assert "synthetic" not in str(caught.value) and caught.value.__cause__ is None
    with pytest.raises(SpendError), guard.turn(Decimal("0.01")):
        pytest.fail("a turn must not start while the latch is set")
    assert guard.ledger_latched and guard.held_usd() == Decimal("0.05")
    # The ledger recovers: the next reservation first writes the held record, then proceeds.
    ledger.broken = False
    reservation = guard.reserve("summary", Decimal("0.01"))
    assert ledger.records == [lost] and not guard.ledger_latched
    assert guard.held_usd() == Decimal("0.01")
    guard.release(reservation)
    assert guard.held_usd() == 0


def test_ledger_latch_keeps_unwritten_records_in_order():
    ledger = FlakyLedger()
    guard = SpendGuard(ledger, now=lambda: NOW)
    one, two = guard.reserve("chat_expand", Decimal("0.01")), guard.reserve("summary", 1)
    first, second = record("chat_expand", cost="0.004"), record(cost="0.5")
    for reservation, row in ((one, first), (two, second)):
        with pytest.raises(OSError):
            guard.settle(reservation, row)
    ledger.broken = False
    guard.release(guard.reserve("expand", Decimal("0.01")))
    assert ledger.records == [first, second] and guard.held_usd() == 0


# ---------------------------------------------------------------------- EXAMS-07 interval sub-cap


def test_interval_extract_is_a_job_feature_without_owner_text():
    assert "interval_extract" in spend.FEATURES and "interval_extract" in spend.JOB_FEATURES
    assert spend.INTERVAL_FEATURES == {"interval_extract"}
    assert spend.feature_group("interval_extract") == "job"
    assert spend.includes_owner_question("interval_extract") is False
    row = record("interval_extract", item_count=1, item_ids=(ITEM,))
    assert row.as_row()["includes_owner_question"] is False
    for bad in (
        {"question_chars": 10},
        {"includes_owner_question": True},
        {"includes_owner_data": True, "owner_item_count": 1},
    ):
        with pytest.raises(SpendError):
            record("interval_extract", **bad)


def test_the_migration_widens_the_feature_check_to_every_feature():
    sql = (REPO_ROOT / "src/api/research/migrations/0008_askme.sql").read_text("utf-8")
    check = sql.split("model_request_feature_check CHECK (feature IN (", 1)[1].split("))", 1)[0]
    assert re.findall(r"'([a-z_]+)'", check) == list(spend.FEATURES)


def test_interval_sub_cap_defaults_and_configuration():
    assert Caps().intervals_daily_usd == Decimal("0.50")
    assert Caps.from_config({}).intervals_daily_usd == Decimal("0.50")
    assert Caps.from_config({"intervals": None}).intervals_daily_usd == Decimal("0.50")
    assert Caps.from_config({"intervals": {"enabled": False}}).intervals_daily_usd == Decimal(
        "0.50"
    )
    assert Caps.from_config({"intervals": {"daily_usd": None}}).intervals_daily_usd == Decimal(
        "0.50"
    )
    assert Caps.from_config({"intervals": {"daily_usd": "0.25"}}).intervals_daily_usd == Decimal(
        "0.25"
    )
    for bad in (
        {"intervals": {"daily_usd": -1}},
        {"intervals": {"daily_usd": "lots"}},
        {"intervals": {"monthly_usd": 1}},
        {"intervals": "0.50"},
    ):
        with pytest.raises(SpendError):
            Caps.from_config(bad)


def test_interval_sub_cap_stops_only_the_interval_step():
    guard, _ = guard_with([record("interval_extract", cost="0.45")])
    guard.release(guard.reserve("interval_extract", Decimal("0.05")))  # exactly at $0.50
    with pytest.raises(CapReached) as caught:
        guard.reserve("interval_extract", Decimal("0.050001"))
    assert caught.value.code == "intervals-daily-cap"
    guard.reserve("summary", Decimal("1.00"))  # the summaries keep the rest of the job's $2
    guard.reserve("answer", Decimal("1.00"))
    # Spend from yesterday does not count; open interval reservations do.
    guard, _ = guard_with([record("interval_extract", cost="0.49", at=NOW - timedelta(days=1))])
    held = guard.reserve("interval_extract", Decimal("0.30"))
    with pytest.raises(CapReached) as caught:
        guard.reserve("interval_extract", Decimal("0.30"))
    assert caught.value.code == "intervals-daily-cap"
    guard.release(held)
    guard.reserve("interval_extract", Decimal("0.30"))


def test_interval_spend_counts_toward_the_job_and_month_caps():
    guard, _ = guard_with([record(cost="1.80"), record("interval_extract", cost="0.15")])
    with pytest.raises(CapReached) as caught:
        guard.reserve("summary", Decimal("0.06"))
    assert caught.value.code == "daily-cap"
    with pytest.raises(CapReached) as caught:
        guard.reserve("interval_extract", Decimal("0.06"))
    assert caught.value.code == "daily-cap"
    earlier = [record(cost="1.99", at=NOW - timedelta(days=d)) for d in range(1, 11)]
    guard, _ = guard_with(earlier)  # 19.90 this month
    with pytest.raises(CapReached) as caught:
        guard.reserve("interval_extract", Decimal("0.20"))
    assert caught.value.code == "monthly-cap"
    guard, _ = guard_with([record("interval_extract", cost="0.30")])
    status = guard.status()
    assert status["intervals-daily-cap"] == {"spent_usd": "0.300000", "cap_usd": "0.500000"}
    assert status["daily-cap"]["spent_usd"] == "0.300000"
    assert spend.resets_at("intervals-daily-cap", NOW) == datetime(2026, 12, 12, tzinfo=UTC)


def test_spend_as_integer_micro_dollars():
    assert spend.to_microusd(Decimal("0.000540")) == 540
    assert spend.to_microusd("0.0000001") == 1  # rounded up, as the ledger stores it
    assert spend.to_microusd(0) == 0
    assert isinstance(spend.to_microusd(Decimal("1.5")), int)
    with pytest.raises(SpendError):
        spend.to_microusd(-1)


# ---------------------------------------------------------------------- ASKME-03 Ask me group


def askme(cost="0.05", at=NOW, **kwargs) -> ModelRequestRecord:
    values = {"model": ANSWER, "question_chars": 120, "item_count": 8}
    values.update(kwargs)
    return record("askme_answer", cost=cost, at=at, **values)


def test_askme_answer_is_its_own_uncapped_group_outside_the_questions_group():
    assert "askme_answer" in spend.FEATURES and spend.ASKME_FEATURES == {"askme_answer"}
    assert "askme_answer" not in spend.QUESTION_FEATURES
    assert "askme_answer" not in spend.ASK_FEATURES and "askme_answer" not in spend.JOB_FEATURES
    assert "askme_answer" in spend.OWNER_DATA_FEATURES
    assert spend.feature_group("askme_answer") == "askme"
    # The typed question goes out, so the flag is true even outside the questions group.
    assert spend.includes_owner_question("askme_answer") is True
    assert spend.OWNER_QUESTION_FEATURES == spend.QUESTION_FEATURES | {"askme_answer"}
    # The monthly cap sums the capped features only; ALL_FEATURES keeps that meaning.
    assert spend.CAPPED_FEATURES == spend.JOB_FEATURES | spend.QUESTION_FEATURES
    assert spend.ALL_FEATURES == spend.CAPPED_FEATURES
    assert set(spend.FEATURES) == spend.CAPPED_FEATURES | {"askme_answer"}


def test_askme_records_carry_the_question_length_and_never_paper_ids():
    row = askme(includes_owner_data=True, owner_item_count=12).as_row()
    assert row["includes_owner_question"] is True and row["question_chars"] == 120
    assert row["item_ids"] == [] and row["item_count"] == 8
    assert row["includes_owner_data"] is True and row["owner_item_count"] == 12
    assert askme().as_row()["includes_owner_data"] is False  # own data off
    for bad, code in (
        ({"item_ids": (ITEM,)}, "item-ids-invalid"),  # M3: the paper IDs stay in the receipt
        ({"question_chars": None}, "question-chars-invalid"),
        ({"question_chars": 0}, "question-chars-invalid"),
        ({"question_chars": 2001}, "question-chars-invalid"),
        ({"includes_owner_question": False}, "owner-question-flag-invalid"),
        ({"includes_owner_data": True, "owner_item_count": 0}, "owner-item-count-invalid"),
    ):
        with pytest.raises(SpendError) as caught:
            askme(**bad)
        assert caught.value.code == code, bad
    assert askme(question_chars=2000).question_chars == 2000


def test_no_cap_code_ever_refuses_askme():
    # Every cap already spent, by the capped features and by Ask me itself.
    spent = [record(cost="2.00"), record("chat_answer", cost="3.00"),
             record("answer", cost="12.00", at=NOW - timedelta(days=2)),
             record("summary", cost="3.00", at=NOW - timedelta(days=3)),
             askme(cost="500")]  # fmt: skip
    guard, _ = guard_with(spent, Caps(ask_monthly_usd=Decimal("15.00")))
    for feature in ("summary", "chat_answer", "interval_extract"):
        with pytest.raises(CapReached):
            guard.reserve(feature, Decimal("0.01"))
    held = guard.reserve("askme_answer", Decimal(9000))
    assert held.group == "askme" and guard.held_usd() == Decimal(9000)
    guard.settle(held, askme(cost="0.07"))
    assert guard.held_usd() == 0


def test_askme_spend_is_left_out_of_every_cap_sum():
    # $600 of Ask me today: the job, the questions group and the $20 month are untouched.
    guard, _ = guard_with([askme(cost="300"), askme(cost="300", at=NOW - timedelta(days=3))])
    status = guard.status()
    assert {code: entry["spent_usd"] for code, entry in status.items()} == dict.fromkeys(
        spend.CAP_CODES, "0"
    )
    guard.release(guard.reserve("summary", Decimal("2.00")))
    guard.release(guard.reserve("chat_answer", Decimal("3.00")))
    guard.release(guard.reserve("interval_extract", Decimal("0.50")))
    # Open Ask me reservations count toward no cap either.
    big = guard.reserve("askme_answer", Decimal(50))
    guard.release(guard.reserve("answer", Decimal("3.00")))
    guard.release(big)
    report = guard.questions_spend()
    assert report["questions_today_usd"] == "0.00" and report["month_usd"] == "0.00"


def test_askme_spend_today_month_and_last_hour():
    rows = [
        askme(cost="0.04", at=NOW - timedelta(minutes=10)),
        askme(cost="0.03", at=NOW),  # written at this very moment: in the hour
        askme(cost="0.50", at=NOW - timedelta(hours=1, seconds=1)),  # just outside the hour
        askme(cost="1.00", at=NOW - timedelta(days=2)),  # this month, not today
        askme(cost="9.00", at=datetime(2026, 11, 30, 23, 59, tzinfo=UTC)),  # last month
        record("chat_answer", cost="0.20"),  # other features never count here
        record(cost="0.30"),
    ]
    guard, _ = guard_with(rows)
    held = guard.reserve("askme_answer", Decimal("0.08"))  # open holds are not in the sums
    assert guard.askme_spend() == {
        "askme_today_usd": "0.57",
        "askme_month_usd": "1.57",
        "last_hour_usd": "0.07",
        "cap": None,
        "day_resets_at": "2026-12-12T00:00:00+00:00",
        "month_resets_at": "2027-01-01T00:00:00+00:00",
    }
    guard.release(held)
    assert guard_with()[0].askme_spend()["last_hour_usd"] == "0.00"


def test_askme_still_obeys_the_ledger_latch():
    ledger = FlakyLedger()
    guard = SpendGuard(ledger, now=lambda: NOW)
    first = guard.reserve("askme_answer", Decimal("0.08"))
    lost = askme(cost="0.06")
    with pytest.raises(OSError):
        guard.settle(first, lost)
    with pytest.raises(SpendError) as caught:
        guard.reserve("askme_answer", Decimal("0.08"))
    assert caught.value.code == "ledger-unavailable"
    with pytest.raises(SpendError), guard.turn(Decimal("0.08"), feature="askme_answer"):
        pytest.fail("an Ask me turn must not start while the latch is set")
    # A failed Ask me write also stops every other feature.
    with pytest.raises(SpendError):
        guard.reserve("summary", Decimal("0.01"))
    ledger.broken = False
    guard.release(guard.reserve("askme_answer", Decimal("0.08")))
    assert ledger.records == [lost] and not guard.ledger_latched


def test_an_askme_turn_registers_its_worst_case_with_no_cap_check():
    guard, ledger = guard_with([record("chat_answer", cost="3.00"), askme(cost="100")])
    with guard.turn(Decimal("0.24"), feature="askme_answer") as hold:
        assert hold.group == "askme" and guard.held_usd() == Decimal("0.24")
        attempt = guard.reserve("askme_answer", Decimal("0.08"))
        assert attempt.drawn == Decimal("0.08")  # drawn from the turn
        guard.settle(attempt, askme(cost="0.03"))
        # A capped step in the same context neither draws on the Ask me hold nor escapes caps.
        with pytest.raises(CapReached):
            guard.reserve("chat_expand", Decimal("0.01"))
    assert guard.held_usd() == 0 and ledger.records[-1].cost_usd == Decimal("0.03")


def test_askme_rows_round_trip_through_the_ledgers(tmp_path):
    row = askme()
    ledger = JsonlLedger(tmp_path / "ledger.jsonl")
    ledger.record(row)
    assert ledger.records() == [row]
    with pytest.raises(SpendError) as caught:  # owner rows go to the database only
        ledger.record(askme(includes_owner_data=True, owner_item_count=2))
    assert caught.value.code == "owner-data-needs-database"
    log = []
    PostgresLedger(lambda: FakeConnection(log)).record(
        askme(includes_owner_data=True, owner_item_count=2)
    )
    assert log[0][0] == spend.INSERT_OWNER_SQL and log[0][1]["item_ids"] == []
