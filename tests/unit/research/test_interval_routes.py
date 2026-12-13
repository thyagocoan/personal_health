"""EXAMS-09 without a database: the intervals route, its order, states and shape, and the two
lookups the exam-plan routes read (PANEL_EXAM_PLANNING §5.6, §5.9, §8, M7, L6).

The store's located-span check (M7) and its SQL run over PostgreSQL in
tests/integration/research/test_routes.py; here `Store`'s three interval reads are replaced and
the connection answers the few statements `ui_store` runs itself. Synthetic data only.
"""

from __future__ import annotations

import ast
import json
import logging
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api import exam_plan_routes, local_sync
from api.personal_clinical import EVIDENCE_FIELDS
from api.research import routes, search, store, ui_store
from api.research.store import Store

REPO = Path(__file__).resolve().parents[3]
TOPIC = "exam:ferritin"
PATH = "/v1/research/topics/exam%3Aferritin/intervals"
CANARY_TOPIC = "exam:canary_l6_q7z"
EXTRACTED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
MODEL = "anthropic/claude-haiku-5.5"


# --------------------------------------------------------------------------- fakes


def ui_document(**overrides) -> dict:
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1",
            "port": 55432,
            "database": "phi_test_research",
            "role": "phi_research_ui",
            "password_file": "secrets/research-ui-password",
        },
    }
    document.update(overrides)
    return document


def profile_with(tmp_path: Path, document: dict | None, name: str = "profile") -> Path:
    profile = tmp_path / name
    (profile / "storage" / "secrets").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "secrets" / "research-ui-password").write_text("pw", encoding="ascii")
    if document is not None:
        (profile / "storage" / "research-ui.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
    return profile


def item_id(n: int) -> uuid.UUID:
    return uuid.UUID(f"5e5e0000-0000-4000-8000-{n:012d}")


def mention_id(n: int, ordinal: int = 1) -> uuid.UUID:
    return uuid.UUID(f"6e6e0000-0000-4000-8{ordinal:03d}-{n:012d}")


def row(n: int, *, ordinal: int = 1, **changes) -> dict:
    """One `Store.interval_mentions` row (store._LISTED_FIELDS), already located (M7)."""
    quote = "Synthetic adults with low iron should repeat ferritin every 6 months, it said."
    values = {
        "mention_id": mention_id(n, ordinal),
        "item_id": item_id(n),
        "canonical_key": f"pmid:{39300000 + n}",
        "kind": "article",
        "title": f"Synthetic paper {n}",
        "journal": "Journal of Invented Results",
        "published_date": date(2024, 1, 1),
        "study_type": ["journal_article"],
        "population_tag": "human",
        "status": "active",
        "journal_flags": [],
        "topic_key": TOPIC,
        "ordinal": ordinal,
        "statement_kind": "authors_conclusion",
        "every_low": 6,
        "every_high": None,
        "unit": "months",
        "interval_as_printed": "every 6 months",
        "quote": quote,
        "part": "abstract",
        "part_ordinal": 0,
        "quote_offset": 0,
        "quote_length": len(quote),
        "interval_offset": quote.index("every 6 months"),
        "population": "people_with_a_condition",
        "population_span": "adults with low iron",
        "population_part": "abstract",
        "population_part_ordinal": 0,
        "population_offset": 10,
        "basis": "abstract",
        "model": MODEL,
        "extractor": "interval_v1",
        "extracted_at": EXTRACTED,
    }
    values.update(changes)
    assert tuple(values) == store._LISTED_FIELDS  # the fake follows the store's row
    return values


class Result:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


READY_RUN = {"interval_state": {"enabled": True, "paused": None}}
NO_RUN = object()


class Conn:
    """Answers the statements ui_store runs itself; records each one with its parameters."""

    autocommit = True

    def __init__(
        self, *, topics=None, run=READY_RUN, items=None, mention_topics=None, statuses=None
    ):
        self.topics = {TOPIC: True} if topics is None else topics
        self.run = run  # counts of the newest finished run, or NO_RUN
        self.items = items or {}  # item_id -> (pmid, pmcid, doi, nct_id)
        self.mention_topics = mention_topics or {}
        self.statuses = statuses or {}
        self.statements: list[tuple[str, object]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if sql.startswith("SELECT enabled FROM research.topic"):
            found = self.topics.get(params[0])
            return Result([] if found is None else [(found,)])
        if sql.startswith("SELECT counts FROM research.fetch_run"):
            return Result([] if self.run is NO_RUN else [(self.run,)])
        if sql.startswith("SELECT item_id, pmid, pmcid, doi, nct_id FROM research.item"):
            return Result([(key, *self.items[key]) for key in params[0] if key in self.items])
        if sql.startswith("SELECT topic_key FROM research.interval_mention"):
            found = self.mention_topics.get(params[0])
            return Result([] if found is None else [(found,)])
        if sql.startswith("SELECT status FROM research.item"):
            found = self.statuses.get(params[0])
            return Result([] if found is None else [(found,)])
        raise AssertionError(f"unexpected statement: {sql}")


@pytest.fixture
def library(monkeypatch):
    """The store's three interval reads, with the arguments they were called with."""
    state = {"mentions": [], "indexed": 7, "snapshots": {}, "calls": []}

    def interval_mentions(self, topic_key, *, limit=store.MAX_LISTED_MENTIONS):
        state["calls"].append(("mentions", topic_key))
        return [dict(found) for found in state["mentions"]]

    def interval_items_indexed(self, topic_key):
        state["calls"].append(("indexed", topic_key))
        return state["indexed"]

    def mention_snapshot(self, wanted):
        state["calls"].append(("snapshot", wanted))
        return state["snapshots"].get(wanted)

    monkeypatch.setattr(Store, "interval_mentions", interval_mentions)
    monkeypatch.setattr(Store, "interval_items_indexed", interval_items_indexed)
    monkeypatch.setattr(Store, "mention_snapshot", mention_snapshot)
    return state


def client_for(tmp_path, conn: Conn | None, monkeypatch, *, name="profile", **options):
    """The research router over a fake connection; `conn=None` refuses to connect."""

    def connect():
        if conn is None:
            raise AssertionError("connected")
        return conn

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document(), name), connect=connect)
    monkeypatch.setattr(runtime, "ready", lambda: runtime.config())
    app = FastAPI()
    app.include_router(
        routes.create_research_router(
            runtime.profile, owner_check=lambda: None, runtime=runtime, **options
        )
    )
    return TestClient(app)


def ids(answer: dict) -> list[str]:
    return [mention["mention_id"] for mention in answer["mentions"]]


# --------------------------------------------------------------------------- order (A-6, M7)


def test_an_injected_preprint_claiming_a_guideline_ranks_below_a_pubmed_practice_guideline(
    tmp_path, monkeypatch, library
):
    # The store's base order puts preprints last already; here the preprint comes first, newer,
    # with the AI's strongest kind, so only the route's own order can put it back.
    library["mentions"] = [
        row(1, kind="preprint", study_type=["practice_guideline", "preprint"],
            statement_kind="guideline_or_consensus", published_date=date(2026, 11, 1)),
        row(2, study_type=["practice_guideline"], statement_kind="authors_conclusion",
            published_date=date(2019, 3, 1)),
    ]  # fmt: skip
    with client_for(tmp_path, Conn(), monkeypatch) as client:
        answer = client.get(PATH + "?limit=50").json()
    assert ids(answer) == [str(mention_id(2)), str(mention_id(1))]
    assert [m["is_preprint"] for m in answer["mentions"]] == [False, True]


def test_order_is_tier_then_indexed_type_then_date_never_the_ai_kind_or_the_interval():
    mentions = [
        row(1, study_type=["journal_article"], published_date=date(2026, 6, 1),
            statement_kind="guideline_or_consensus", every_low=1, unit="years"),
        row(2, study_type=["randomized_controlled_trial"], published_date=date(2020, 1, 1)),
        row(3, study_type=["meta_analysis", "journal_article"], published_date=date(2018, 1, 1)),
        row(4, study_type=["Practice Guideline"], published_date=date(2010, 1, 1),
            statement_kind="authors_conclusion", every_low=2, unit="days"),
        row(5, study_type=["systematic_review"], published_date=date(2021, 1, 1)),
        row(6, study_type=["systematic_review"], published_date=None),
        row(7, kind="preprint", study_type=["guideline"], published_date=date(2026, 12, 1)),
        row(8, study_type=["systematic_review"], published_date=date(2021, 1, 1), ordinal=2),
        row(9, study_type=[], published_date=date(2026, 7, 1)),
    ]  # fmt: skip
    ordered = ui_store.interval_order(mentions)
    assert [m["item_id"] for m in ordered] == [item_id(n) for n in (4, 5, 8, 3, 6, 2, 9, 1, 7)]


def test_the_list_is_ordered_before_the_cut(tmp_path, monkeypatch, library):
    # 60 mentions in the store's order (newest first); the guideline is the oldest and last.
    library["mentions"] = [
        row(n, published_date=date(2026, 1, 1).replace(day=1 + n % 28)) for n in range(1, 60)
    ] + [row(60, study_type=["guideline"], published_date=date(2001, 1, 1))]
    with client_for(tmp_path, Conn(), monkeypatch) as client:
        answer = client.get(PATH + "?limit=50").json()
        default = client.get(PATH).json()
        five = client.get(PATH + "?limit=5").json()
    assert len(answer["mentions"]) == 50 and answer["mentions"][0]["item_id"] == str(item_id(60))
    assert ids(default) == ids(answer)
    assert ids(five) == ids(answer)[:5]
    assert library["calls"].count(("mentions", TOPIC)) == 3


# --------------------------------------------------------------------------- shape and states


def test_the_answer_has_the_section_8_shape_with_the_located_spans(tmp_path, monkeypatch, library):
    found = row(1, every_low=3, every_high=6, interval_as_printed="every 3 to 6 months",
                quote="Ferritin should be measured every 3 to 6 months in invented adults.",
                journal_flags=["suspected_hijacked"], status="corrected")  # fmt: skip
    found["interval_offset"] = found["quote"].index("every 3 to 6 months")
    found["quote_length"] = len(found["quote"])
    library["mentions"] = [found]
    conn = Conn(items={item_id(1): (39300001, "PMC9300001", "10.5555/synthetic.1", None)})
    with client_for(tmp_path, conn, monkeypatch) as client:
        response = client.get(PATH + "?limit=50")
    assert response.status_code == 200
    answer = response.json()
    assert answer == {
        "notice": ui_store.INTERVAL_NOTICE,
        "state": "ready",
        "paused_reason": None,
        "items_indexed": 7,
        "mentions": [
            {
                "mention_id": str(mention_id(1)),
                "item_id": str(item_id(1)),
                "title": "Synthetic paper 1",
                "journal": "Journal of Invented Results",
                "published_date": "2024-01-01",
                "study_type": ["journal_article"],
                "is_preprint": False,
                "population_tag": "human",
                "status": "corrected",
                "journal_flags": ["suspected_hijacked"],
                "review": search.REVIEW_LABEL,
                "statement_kind": "authors_conclusion",
                "interval": {
                    "every_low": 3,
                    "every_high": 6,
                    "unit": "months",
                    "as_printed": "every 3 to 6 months",
                    "offset": 28,
                },
                "population": "people_with_a_condition",
                "population_span": "adults with low iron",
                "quote": "Ferritin should be measured every 3 to 6 months in invented adults.",
                "basis": "abstract",
                "model": MODEL,
                "extracted_at": EXTRACTED.isoformat(),
                "links": search.links_for(39300001, "PMC9300001", "10.5555/synthetic.1", None),
            }
        ],
    }
    mention = answer["mentions"][0]
    assert mention["quote"][28 : 28 + len("every 3 to 6 months")] == "every 3 to 6 months"
    assert "canonical_key" not in mention and "ordinal" not in mention


def test_the_offset_counts_code_points_as_the_page_splits_the_quote(tmp_path, monkeypatch, library):
    # An astral character before the span: two UTF-16 units, one code point.
    quote = "\U0001d4d5erritin étude: repeat ferritin every 6 months in invented adults."
    library["mentions"] = [
        row(1, quote=quote, quote_length=len(quote), interval_offset=quote.index("every"))
    ]
    with client_for(tmp_path, Conn(), monkeypatch) as client:
        mention = client.get(PATH).json()["mentions"][0]
    assert mention["interval"]["offset"] == quote.index("every") == 32
    assert list(mention["quote"])[32 : 32 + 14] == list("every 6 months")


@pytest.mark.parametrize(
    ("counts", "state", "reason"),
    [
        # EXAMS-09b: no finished run, or one by a job without the interval step: not run yet.
        (NO_RUN, "not_run", None),
        ({"ai_state": {"enabled": True, "paused": None}}, "not_run", None),
        ({}, "not_run", None),
        (None, "not_run", None),
        ({"interval_state": "broken"}, "not_run", None),
        ({"interval_state": None}, "not_run", None),
        ({"interval_state": {"enabled": True, "paused": None}}, "ready", None),
        ({"interval_state": {"enabled": False, "paused": None}}, "paused", "disabled"),
        ({"interval_state": {"paused": None}}, "paused", "disabled"),
        ({"interval_state": {"enabled": True, "paused": "intervals-daily-cap"}},
         "paused", "sub_cap_reached"),
        ({"interval_state": {"enabled": True, "paused": "daily-cap"}}, "paused", "cap_reached"),
        ({"interval_state": {"enabled": True, "paused": "monthly-cap"}}, "paused", "cap_reached"),
        ({"interval_state": {"enabled": True, "paused": "credits-exhausted"}},
         "paused", "no_credits"),
        ({"interval_state": {"enabled": True, "paused": "no-zdr-endpoint"}}, "paused", "no_zdr"),
        ({"interval_state": {"enabled": True, "paused": "network-error"}},
         "paused", "provider_down"),
        ({"interval_state": {"enabled": True, "paused": "key-missing"}}, "paused", "key_missing"),
        ({"interval_state": {"enabled": True, "paused": "job-key-unreadable"}},
         "paused", "key_missing"),
        ({"interval_state": {"enabled": True, "paused": "interrupted"}}, "paused", "other"),
        ({"interval_state": {"enabled": True, "paused": "catalogue-invalid"}}, "paused", "other"),
    ],
)  # fmt: skip
def test_paused_comes_from_the_newest_run_record(tmp_path, monkeypatch, library, counts, state,
                                                 reason):  # fmt: skip
    library["mentions"] = [row(1)]
    with client_for(tmp_path, Conn(run=counts), monkeypatch) as client:
        answer = client.get(PATH).json()
    assert (answer["state"], answer["paused_reason"]) == (state, reason)
    # Paused keeps the existing list (§5.6).
    assert ids(answer) == [str(mention_id(1))]


def test_empty_gives_the_count_of_indexed_items(tmp_path, monkeypatch, library):
    library["indexed"] = 0
    with client_for(tmp_path, Conn(), monkeypatch) as client:
        answer = client.get(PATH).json()
    assert answer["mentions"] == [] and answer["items_indexed"] == 0
    assert answer["state"] == "ready"


@pytest.mark.parametrize("counts", [NO_RUN, {"ai_state": {"enabled": True, "paused": None}}])
def test_not_run_until_a_run_records_the_interval_step(tmp_path, monkeypatch, library, counts):
    library["indexed"] = 4
    with client_for(tmp_path, Conn(run=counts), monkeypatch) as client:
        answer = client.get(PATH).json()
    assert answer == {
        "notice": ui_store.INTERVAL_NOTICE,
        "state": "not_run",
        "paused_reason": None,
        "items_indexed": 4,
        "mentions": [],
    }


def test_the_answer_is_the_same_for_two_owners(tmp_path, monkeypatch, library):
    library["mentions"] = [row(1), row(2, kind="preprint"), row(3, study_type=["guideline"])]
    conn = Conn(run={"interval_state": {"enabled": True, "paused": None}})
    first = client_for(tmp_path, conn, monkeypatch, name="first",
                       owner_exam_keys=lambda: {"ferritin", "tsh"})  # fmt: skip
    second = client_for(tmp_path, conn, monkeypatch, name="second",
                        owner_exam_keys=lambda: {"hba1c"})  # fmt: skip
    with first, second:
        one = first.get(PATH + "?limit=50")
        two = second.get(PATH + "?limit=50")
    assert one.status_code == two.status_code == 200
    assert one.content == two.content
    # The owner's exam keys reach no statement.
    seen = json.dumps([params for _, params in conn.statements], default=str)
    assert "tsh" not in seen and "hba1c" not in seen


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "path",
    [
        PATH + "?limit=0",
        PATH + "?limit=51",
        PATH + "?limit=abc",
        PATH + "?limit=%D9%A3",  # an Arabic-Indic digit is decimal but not ASCII
        PATH + "?limit=0050",
        PATH + "?limit=5&limit=6",
        PATH + "?value=23",
        PATH + "?result=5e5e0000-0000-4000-8000-000000000001",
        PATH + "?limit=5&plan=interval",
        "/v1/research/topics/activity%3Awalk/intervals",
        "/v1/research/topics/exam%3AFerritin/intervals",
        "/v1/research/topics/ferritin/intervals",
    ],
)
def test_bad_requests_are_422_before_any_connection(tmp_path, monkeypatch, path):
    with client_for(tmp_path, None, monkeypatch) as client:
        response = client.get(path)
    assert response.status_code == 422, path
    assert response.json()["research"] == "invalid_request"


@pytest.mark.parametrize("topics", [{}, {TOPIC: False}])
def test_an_unknown_or_disabled_topic_is_404(tmp_path, monkeypatch, library, topics):
    library["mentions"] = [row(1)]
    with client_for(tmp_path, Conn(topics=topics), monkeypatch) as client:
        response = client.get(PATH)
    assert response.status_code == 404
    assert response.json() == {"detail": "No such research topic", "research": "not_found"}
    assert ("mentions", TOPIC) not in library["calls"]


def test_not_set_up_and_disabled_are_the_503_the_page_reads_as_not_set_up(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, None))
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    with TestClient(app) as client:
        missing = client.get(PATH + "?limit=50")
        profile_with(tmp_path, ui_document(enabled=False))
        off = client.get(PATH + "?limit=50")
    for response, reason in ((missing, "not_configured"), (off, "disabled")):
        assert response.status_code == 503
        assert response.json() == {
            "detail": "Research index unavailable",
            "research": "store-unavailable",
            "storage": reason,
        }


def test_a_database_failure_is_503_with_a_code_only(tmp_path, monkeypatch, library):
    def broken(self, topic_key, *, limit=0):
        raise RuntimeError(f"driver text {CANARY_TOPIC}")

    monkeypatch.setattr(Store, "interval_mentions", broken)
    with client_for(tmp_path, Conn(), monkeypatch) as client:
        response = client.get(PATH)
    assert response.status_code == 503
    assert response.json()["storage"] == "unavailable"
    assert CANARY_TOPIC not in response.text


# --------------------------------------------------------------------------- L6


def test_a_canary_topic_key_reaches_no_log(tmp_path, monkeypatch, library, caplog):
    library["mentions"] = [row(1, topic_key=CANARY_TOPIC)]
    encoded = CANARY_TOPIC.replace(":", "%3A")
    caplog.set_level(logging.DEBUG)
    conn = Conn(topics={CANARY_TOPIC: True})
    with client_for(tmp_path, conn, monkeypatch) as client:
        assert client.get(f"/v1/research/topics/{encoded}/intervals?limit=50").status_code == 200
        assert client.get(f"/v1/research/topics/{encoded}x/intervals").status_code == 404
        assert client.get(f"/v1/research/topics/{encoded}/intervals?limit=99").status_code == 422
    # The test client logs its own requests (httpx); the server side logs nothing with the key.
    server = [
        record for record in caplog.records if not record.name.startswith(("httpx", "httpcore"))
    ]
    for record in server:
        text = record.getMessage() + repr(record.args)
        assert "canary_l6_q7z" not in text, record.name


def test_the_owner_app_is_served_without_an_access_log():
    tree = ast.parse((REPO / "scripts" / "run_local_sync.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    ]
    assert len(calls) == 1
    keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
    assert isinstance(keywords["access_log"], ast.Constant)
    assert keywords["access_log"].value is False


# --------------------------------------------------------------------------- lookups (EXAMS-06)


def snapshot(n: int = 1) -> dict:
    """What `Store.mention_snapshot` returns: exactly the 18 evidence fields."""
    return {
        "mention_id": str(mention_id(n)),
        "canonical_key": f"pmid:{39300000 + n}",
        "title": "Synthetic paper 1",
        "journal": "Journal of Invented Results",
        "year": 2024,
        "study_type": ["practice_guideline"],
        "is_preprint": False,
        "quote": "Synthetic adults with low iron should repeat ferritin every 6 months, it said.",
        "interval_as_printed": "every 6 months",
        "every_low": 6,
        "every_high": None,
        "unit": "months",
        "population": "people_with_a_condition",
        "population_span": "adults with low iron",
        "basis": "abstract",
        "model": MODEL,
        "extractor": "interval_v1",
        "extracted_at": EXTRACTED.isoformat(),
    }


def test_mention_snapshot_adds_the_topic_key_to_the_evidence_fields(library):
    library["snapshots"] = {mention_id(1): snapshot()}
    conn = Conn(mention_topics={mention_id(1): TOPIC})
    found = ui_store.mention_snapshot(conn, mention_id(1))
    assert found.keys() == EVIDENCE_FIELDS | {"topic_key"}
    assert found == {**snapshot(), "topic_key": TOPIC}


def test_mention_snapshot_is_none_when_gone_or_not_listed(library):
    # Not stored at all; stored but not listable (retracted, hidden, trial, spans moved).
    conn = Conn(mention_topics={mention_id(2): TOPIC})
    assert ui_store.mention_snapshot(conn, mention_id(1)) is None
    assert ui_store.mention_snapshot(conn, mention_id(2)) is None
    assert ("snapshot", mention_id(2)) in library["calls"]
    assert ui_store.mention_snapshot(conn, "not-a-uuid") is None


def test_item_status_reads_the_status_by_canonical_key():
    conn = Conn(statuses={"pmid:39300001": "retracted", "pmid:39300002": "active"})
    assert ui_store.item_status(conn, "pmid:39300001") == "retracted"
    assert ui_store.item_status(conn, "pmid:39300002") == "active"
    assert ui_store.item_status(conn, "pmid:39300003") is None
    asked = len(conn.statements)
    assert ui_store.item_status(conn, "") is None
    assert ui_store.item_status(conn, "x" * 301) is None
    assert ui_store.item_status(conn, None) is None
    assert len(conn.statements) == asked  # refused without a query


def test_the_exam_plan_lookups_accept_the_snapshot_and_read_the_retraction(
    tmp_path, monkeypatch, library
):
    """local_sync's lookups over these two functions, as the exam-plan router calls them."""
    library["snapshots"] = {mention_id(1): snapshot()}
    conn = Conn(mention_topics={mention_id(1): TOPIC}, statuses={"pmid:39300001": "retracted"})

    class Runtime:
        def __init__(self, home):
            self.home = home

        def ready(self):
            return None

        def connect(self):
            return conn

    monkeypatch.setattr(routes, "RUNTIME_FACTORY", Runtime)
    lookup, status = local_sync._exam_plan_lookups(tmp_path)
    today = date(2026, 12, 12)
    plan = exam_plan_routes.plan_from_body(
        "ferritin",
        {"mode": "interval", "every": 6, "unit": "months", "mention_id": str(mention_id(1))},
        today,
        lookup,
    )
    assert plan["interval_source"] == "evidence" and plan["evidence"] == snapshot()
    assert status("pmid:39300001") == "retracted"
    # A mention of another test is never used for this one (422 from the exam-plan router).
    with pytest.raises(HTTPException) as caught:
        exam_plan_routes.plan_from_body(
            "tsh",
            {"mode": "interval", "every": 6, "unit": "months", "mention_id": str(mention_id(1))},
            today,
            lookup,
        )
    assert caught.value.status_code == 422
