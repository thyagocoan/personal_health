"""HEALTH-05: `GET /v1/research/usage` over a real research database (HEALTH_PAGE_AND_CHAT §2.4).

Run with ``--postgres``. The route connects as `phi_research_ui` from a `research-ui.json`
written here. Rows are synthetic `model_request` records around UTC day and month edges; the
checks cover the questions spend, the sums by UTC day and group, the newest 50 rows, the fields
returned (no text, no item IDs), `days` and the research 503 reasons.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from api.localdb import migrate
from api.research import routes

pytestmark = pytest.mark.postgres

UI = "phi_research_ui"
REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
HAIKU = "anthropic/claude-haiku-5.5"
SONNET = "anthropic/claude-sonnet-5.5"


def write_profile(tmp_path: Path, db) -> Path:
    profile = tmp_path / "profile"
    secrets = profile / "storage" / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "research-ui-password").write_text(db.passwords[UI], encoding="ascii")
    params = conninfo_to_dict(db.conninfo)
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {"host": "127.0.0.1", "port": int(params["port"]), "database": db.name,
                     "role": UI, "password_file": "secrets/research-ui-password"},
    }  # fmt: skip
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return profile


def client_for(profile: Path) -> TestClient:
    runtime = routes.ResearchRuntime(profile, now=lambda: NOW)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(profile, owner_check=lambda: None, runtime=runtime)
    )
    return TestClient(app)


def add(db, *rows: dict) -> None:
    """Insert as the dashboard role, as Ask AI and the chat do."""
    with db.connect(UI) as conn:
        for row in rows:
            question = row["feature"] in routes.USAGE_GROUPS[0][1]
            values = {"model": HAIKU, "includes_owner_question": question, "outcome": "ok", **row}
            conn.execute(
                sql.SQL("INSERT INTO research.model_request ({}) VALUES ({})").format(
                    sql.SQL(", ").join(map(sql.Identifier, values)),
                    sql.SQL(", ").join(sql.Placeholder() * len(values)),
                ),
                list(values.values()),
            )


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


ROWS = [
    {"at": at("2026-12-11T01:00:00"), "feature": "answer", "model": SONNET, "cost_usd": "0.020",
     "question_chars": 40, "item_count": 8, "provider": "Amazon Bedrock", "prompt_tokens": 9000,
     "completion_tokens": 800, "http_status": 200},
    {"at": at("2026-12-11T02:00:00"), "feature": "chat_answer", "model": SONNET,
     "cost_usd": "0.030", "question_chars": 27, "item_count": 6},
    {"at": at("2026-12-11T02:00:01"), "feature": "chat_expand", "cost_usd": "0.001",
     "question_chars": 27, "includes_owner_data": True, "owner_item_count": 2},
    {"at": at("2026-12-11T03:00:00"), "feature": "nutrition_plan", "cost_usd": "0.004",
     "includes_owner_data": True, "owner_item_count": 3},
    {"at": at("2026-12-11T04:00:00"), "feature": "price_refresh", "model": "openrouter",
     "cost_usd": "0"},
    {"at": at("2026-12-10T23:59:59.999999"), "feature": "summary", "cost_usd": "0.25",
     "item_count": 1},
    {"at": at("2026-12-01T00:00:00"), "feature": "embed_bulk", "model": "intfloat/e5",
     "cost_usd": "0.10", "item_count": 40},
    {"at": at("2026-11-30T23:59:59"), "feature": "answer", "model": SONNET, "cost_usd": "0.50",
     "question_chars": 10, "outcome": "rejected"},
    {"at": at("2026-11-12T00:00:00"), "feature": "summary", "cost_usd": "0.01"},
    {"at": at("2026-11-11T23:59:59"), "feature": "summary", "cost_usd": "0.02"},
    # After the current UTC day: in this month's spend, never in a day of `by_day`.
    {"at": at("2026-12-12T00:00:00"), "feature": "answer", "model": SONNET, "cost_usd": "0.30",
     "question_chars": 5},
]  # fmt: skip


@pytest.fixture
def usage(research_db, tmp_path):
    add(research_db, *ROWS)
    with client_for(write_profile(tmp_path, research_db)) as client:
        yield client


def test_spend_sums_by_utc_day_and_month_with_the_caps_and_reset_times(usage):
    response = usage.get("/v1/research/usage")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["schema_version"] == 1 and data["days"] == 30
    assert data["spend"] == {
        "questions_today_usd": "0.055",  # answer, chat_answer, chat_expand, nutrition_plan
        "questions_daily_cap_usd": "3.00",
        "questions_month_usd": "0.355",  # plus the answer at 00:00 on 12 December
        "questions_monthly_cap_usd": "15.00",
        "month_usd": "0.705",  # plus the summary of 10 December and the embedding of 1 December
        "monthly_cap_usd": "20.00",
        "day_resets_at": "2026-12-12T00:00:00+00:00",
        "month_resets_at": "2027-01-01T00:00:00+00:00",
    }


def test_by_day_groups_newest_first_over_the_window(usage):
    assert usage.get("/v1/research/usage?days=30").json()["by_day"] == [
        {"day": "2026-12-11", "group": "questions", "requests": 4, "cost_usd": "0.055"},
        {"day": "2026-12-11", "group": "other", "requests": 1, "cost_usd": "0.00"},
        {"day": "2026-12-10", "group": "summaries", "requests": 1, "cost_usd": "0.25"},
        {"day": "2026-12-01", "group": "embeddings", "requests": 1, "cost_usd": "0.10"},
        {"day": "2026-11-30", "group": "questions", "requests": 1, "cost_usd": "0.50"},
        {"day": "2026-11-12", "group": "summaries", "requests": 1, "cost_usd": "0.01"},
    ]
    wider = usage.get("/v1/research/usage?days=31").json()["by_day"]
    assert wider[-1] == {"day": "2026-11-11", "group": "summaries", "requests": 1,
                         "cost_usd": "0.02"}  # fmt: skip
    today = usage.get("/v1/research/usage?days=1").json()
    assert {row["day"] for row in today["by_day"]} == {"2026-12-11"}
    assert today["spend"]["questions_today_usd"] == "0.055"
    assert usage.get("/v1/research/usage?days=90").status_code == 200


def test_recent_rows_are_newest_first_with_counts_only(usage):
    recent = usage.get("/v1/research/usage").json()["recent"]
    assert [row["at"] for row in recent] == [
        row["at"].isoformat() for row in sorted(ROWS, key=lambda r: r["at"], reverse=True)
    ]
    assert all(set(row) == set(routes.USAGE_RECENT_FIELDS) for row in recent)
    by_feature = {row["feature"]: row for row in recent}
    assert by_feature["chat_expand"] == {
        "at": "2026-12-11T02:00:01+00:00", "feature": "chat_expand", "model": HAIKU,
        "provider": None, "prompt_tokens": None, "completion_tokens": None, "cost_usd": "0.001",
        "item_count": 0, "question_chars": 27, "owner_item_count": 2, "outcome": "ok",
    }  # fmt: skip
    assert by_feature["nutrition_plan"]["question_chars"] is None
    assert by_feature["nutrition_plan"]["owner_item_count"] == 3
    answer = recent[-6]
    assert answer["feature"] == "answer" and answer["provider"] == "Amazon Bedrock"
    assert (answer["prompt_tokens"], answer["completion_tokens"]) == (9000, 800)
    assert answer["owner_item_count"] is None and answer["cost_usd"] == "0.02"


def test_recent_is_capped_at_fifty_and_ties_keep_insert_order(research_db, tmp_path):
    rows = [
        {"at": NOW - timedelta(minutes=n // 2), "feature": "summary", "cost_usd": "0.001",
         "item_count": n}
        for n in range(60)
    ]  # fmt: skip
    add(research_db, *rows)
    with client_for(write_profile(tmp_path, research_db)) as client:
        recent = client.get("/v1/research/usage").json()["recent"]
    assert len(recent) == routes.USAGE_RECENT == 50
    # Newest first; two rows share each minute, and the later insert comes first.
    assert [row["item_count"] for row in recent] == [
        n for pair in range(25) for n in (2 * pair + 1, 2 * pair)
    ]


def test_no_text_or_item_ids_are_selected():
    for statement in (routes._USAGE_BY_DAY_SQL, routes._USAGE_RECENT_SQL):
        assert "SELECT *" not in statement and ".*" not in statement
        assert "item_ids" not in statement
    assert set(routes.USAGE_RECENT_FIELDS) == {
        "at", "feature", "model", "provider", "prompt_tokens", "completion_tokens", "cost_usd",
        "item_count", "question_chars", "owner_item_count", "outcome",
    }  # fmt: skip


def test_an_empty_ledger_reports_zero_spend_and_no_rows(research_db, tmp_path):
    with client_for(write_profile(tmp_path, research_db)) as client:
        data = client.get("/v1/research/usage").json()
    assert data["by_day"] == [] and data["recent"] == []
    assert data["spend"]["questions_today_usd"] == "0.00" and data["spend"]["month_usd"] == "0.00"


@pytest.mark.parametrize("query", ["?days=0", "?days=91", "?days=x", "?days=3&days=4", "?q=1"])
def test_bad_days_are_422_with_a_fixed_body(usage, query):
    response = usage.get("/v1/research/usage" + query)
    assert response.status_code == 422
    assert response.json()["research"] == "invalid_request"


def test_a_database_behind_the_migrations_is_503_schema_behind(empty_research_db, tmp_path):
    db = empty_research_db
    with db.connect("phi_research_migrator") as conn:
        out = io.StringIO()
        assert migrate.apply(
            conn, MIGRATIONS, schema="research", expect_class="test",
            initialize=migrate.InitializeIdentity("test"), target=5, no_backup=True, out=out,
        ) == migrate.EXIT_OK, out.getvalue()  # fmt: skip
    with client_for(write_profile(tmp_path, db)) as client:
        response = client.get("/v1/research/usage")
    assert response.status_code == 503
    assert response.json() == {"detail": "Research index unavailable",
                               "research": "store-unavailable", "storage": "schema_behind"}


def test_without_research_ui_json_usage_is_503_not_configured(tmp_path):
    with client_for(tmp_path / "profile") as client:
        response = client.get("/v1/research/usage")
    assert (response.status_code, response.json()) == (503, {
        "detail": "Research index unavailable", "research": "store-unavailable",
        "storage": "not_configured"})  # fmt: skip


# --------------------------------------------------------------------------- ASKME-03


ASKME_ROWS = [
    {"at": at("2026-12-11T05:00:00"), "feature": "askme_answer", "model": SONNET,
     "includes_owner_question": True, "question_chars": 140, "item_count": 8,
     "cost_usd": "0.040", "provider": "Google", "includes_owner_data": True,
     "owner_item_count": 12},
    {"at": at("2026-12-11T05:01:00"), "feature": "askme_answer", "model": SONNET,
     "includes_owner_question": True, "question_chars": 60, "item_count": 0,
     "cost_usd": "0", "outcome": "rate-limited", "http_status": 429},
    {"at": at("2026-12-03T09:00:00"), "feature": "askme_answer", "model": SONNET,
     "includes_owner_question": True, "question_chars": 30, "item_count": 4,
     "cost_usd": "50.00"},  # far above every app cap: Ask me has none
]  # fmt: skip


def test_askme_rows_form_their_own_group_and_stay_out_of_the_capped_sums(research_db, tmp_path):
    add(research_db, *ROWS, *ASKME_ROWS)
    with client_for(write_profile(tmp_path, research_db)) as client:
        data = client.get("/v1/research/usage").json()
    # The capped figures are exactly those of the rows without Ask me (ASK_ME §9.2).
    assert data["spend"]["questions_today_usd"] == "0.055"
    assert data["spend"]["questions_month_usd"] == "0.355"
    assert data["spend"]["month_usd"] == "0.705"
    by_day = data["by_day"]
    assert by_day[:3] == [
        {"day": "2026-12-11", "group": "questions", "requests": 4, "cost_usd": "0.055"},
        {"day": "2026-12-11", "group": "askme", "requests": 2, "cost_usd": "0.04"},
        {"day": "2026-12-11", "group": "other", "requests": 1, "cost_usd": "0.00"},
    ]
    assert {"day": "2026-12-03", "group": "askme", "requests": 1, "cost_usd": "50.00"} in by_day
    # The Ask me month and day sums, from its group's rows (the UTC month so far).
    month = sum(Decimal(r["cost_usd"]) for r in by_day
                if r["group"] == "askme" and r["day"] >= "2026-12-01")  # fmt: skip
    assert month == Decimal("50.04")
    recent = {row["at"]: row for row in data["recent"]}
    first = recent["2026-12-11T05:00:00+00:00"]
    assert (first["feature"], first["question_chars"], first["owner_item_count"]) == (
        "askme_answer", 140, 12)  # fmt: skip
    assert "item_ids" not in first


def test_askme_rows_written_through_the_ledger_satisfy_the_schema(research_db):
    """The spend module's own record for Ask me is accepted by 0008 (flag true, length set,
    no paper IDs), and the guard's Ask me sums read it back."""
    from api.research import spend

    def connect():
        return research_db.connect(UI)

    ledger = spend.PostgresLedger(connect)
    guard = spend.SpendGuard(ledger, now=lambda: NOW)
    for owner_items in (None, 3):
        reservation = guard.reserve("askme_answer", Decimal("0.08"))
        guard.settle(reservation, spend.ModelRequestRecord(
            at=NOW - timedelta(minutes=5), feature="askme_answer", model=SONNET, outcome="ok",
            includes_owner_question=spend.includes_owner_question("askme_answer"),
            question_chars=200, item_count=8, cost_usd=Decimal("0.031"), provider="Google",
            includes_owner_data=owner_items is not None, owner_item_count=owner_items,
        ))  # fmt: skip
    assert guard.askme_spend()["askme_today_usd"] == "0.062"
    assert guard.askme_spend()["last_hour_usd"] == "0.062"
    assert guard.questions_spend()["month_usd"] == "0.00"
