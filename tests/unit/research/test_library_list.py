"""RESEARCH-LIBRARY-LIST without a database: the query parser of
`GET /v1/research/library/items`, the SQL it composes, and the route's refusals and shape with
the store read stubbed. The PostgreSQL half is tests/integration/research/test_library_list.py.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.research import job, routes, ui_store

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)
LIST = "/v1/research/library/items"
ITEM = "5e5e0000-0000-4000-8000-000000000001"


def parse(**values: str) -> ui_store.ListQuery:
    return ui_store.parse_list_query(values.items())


def refused(pairs) -> str:
    with pytest.raises(ui_store.ListQueryError) as caught:
        ui_store.parse_list_query(pairs)
    return caught.value.code


# --------------------------------------------------------------------------- the parser


def test_no_query_is_the_newest_fifty():
    query = parse()
    assert query == ui_store.ListQuery()
    assert (query.sort, query.limit, query.after) == ("added", 50, None)
    assert query.echo() == dict.fromkeys(
        ("source", "kind", "stage", "flag", "added_from", "added_to", "year_from", "year_to",
         "title"))  # fmt: skip


def test_every_filter_is_read_into_its_type():
    query = parse(
        source="medrxiv", kind="preprint", stage="summary:waiting", flag="hidden",
        added_from="2026-12-01", added_to="2026-12-13", year_from="2020", year_to="2026",
        title="  iron   status ", sort="published", cursor=f"published.{ITEM}", limit="20",
    )  # fmt: skip
    assert query == ui_store.ListQuery(
        source="medrxiv", kind="preprint", stage=("summary", "waiting"), flag="hidden",
        added_from=date(2026, 12, 1), added_to=date(2026, 12, 13), year_from=2020,
        year_to=2026, title="iron status", sort="published", after=uuid.UUID(ITEM), limit=20,
    )  # fmt: skip
    assert query.echo()["stage"] == "summary:waiting"
    assert query.echo()["added_from"] == "2026-12-01"


def test_empty_values_count_as_not_given():
    assert parse(kind="", title="   ", cursor="", sort="") == ui_store.ListQuery()


@pytest.mark.parametrize(
    ("pairs", "code"),
    [([("q", "iron")], "query-unknown-key"),
     ([("kind", "article"), ("kind", "trial")], "query-unknown-key"),
     ([("limit", "5"), ("limit", "5")], "query-unknown-key"),
     ([("source", "PubMed")], "source-invalid"), ([("source", "semantic_scholar")], "source-invalid"),
     ([("kind", "review")], "kind-invalid"),
     ([("stage", "summary")], "stage-invalid"), ([("stage", "vectors:done")], "stage-invalid"),
     ([("stage", "authors:all")], "stage-invalid"), ([("stage", ":")], "stage-invalid"),
     ([("flag", "saved")], "flag-invalid"),
     ([("added_from", "2026-12-1")], "added-invalid"), ([("added_to", "2026-02-30")], "added-invalid"),
     ([("added_from", "1899-12-31")], "added-invalid"),
     ([("added_from", "2026-12-14"), ("added_to", "2026-12-13")], "added-invalid"),
     ([("year_from", "２０２０")], "year-invalid"), ([("year_to", "2101")], "year-invalid"),
     ([("year_from", "2021"), ("year_to", "2020")], "year-invalid"),
     ([("title", "x" * 201)], "title-invalid"), ([("title", "a\x07b")], "title-invalid"),
     ([("title", "y" * 301)], "title-invalid"),
     ([("sort", "journal")], "sort-invalid"),
     ([("cursor", ITEM)], "cursor-invalid"), ([("cursor", f"added.{ITEM.upper()}")], "cursor-invalid"),
     ([("sort", "title"), ("cursor", f"added.{ITEM}")], "cursor-invalid"),
     ([("limit", "0")], "limit-invalid"), ([("limit", "51")], "limit-invalid"),
     ([("limit", "5.0")], "limit-invalid")],
)  # fmt: skip
def test_bad_values_are_refused_with_a_fixed_code(pairs, code):
    assert refused(pairs) == code


def test_every_stage_state_is_accepted_and_echoed():
    for stage, states in ui_store.LIST_STAGES.items():
        for state in states:
            query = parse(stage=f"{stage}:{state}")
            assert query.stage == (stage, state)


def test_the_enrichment_look_back_matches_the_job():
    assert timedelta(days=ui_store.ENRICH_LOOKBACK_DAYS) == job.ENRICH_LOOKBACK


def test_like_patterns_take_percent_underscore_and_backslash_literally():
    assert ui_store._like("100% iron_x\\") == "%100\\% iron\\_x\\\\%"


# --------------------------------------------------------------------------- the SQL


def rendered(statement) -> str:
    from psycopg import sql

    assert isinstance(statement, sql.Composable)
    return statement.as_string(None)


def test_the_page_without_a_stage_filter_limits_before_reading_chunks():
    text = rendered(ui_store._list_page_sql(ui_store.ListQuery()))
    # The limit sits in the inner item-only page, not after the chunk and summary reads.
    inner = text.index("SELECT i.item_id FROM research.item i")
    assert text.index("LIMIT %(limit)s") > inner
    assert text.rstrip().endswith('"d".item_id DESC')
    assert "%(after)s" not in text and "%(title)s" not in text


def test_the_page_with_a_stage_filter_and_cursor_filters_the_staged_rows():
    query = ui_store.ListQuery(stage=("searchable", "no"), sort="title", after=uuid.UUID(ITEM),
                               title="iron", flag="none")  # fmt: skip
    text = rendered(ui_store._list_page_sql(query))
    assert "CASE WHEN d.search_reason IS NULL THEN 'yes' ELSE 'no' END = %(stage_state)s" in text
    assert '(lower("d".title), "d".item_id) > (SELECT lower(k.title), k.item_id' in text
    assert "i.title ILIKE %(title)s ESCAPE '\\'" in text
    assert "om.mark IS DISTINCT FROM 'hidden'" in text
    assert text.rstrip().endswith("LIMIT %(limit)s")


def test_the_totals_count_each_stage_once_per_record():
    counts, estimate = ui_store._list_totals_sql(ui_store.ListQuery(stage=("vectors", "some")))
    text = rendered(counts)
    sets = text[text.index("GROUPING SETS") :]
    for stage in ui_store.LIST_STAGES:
        column = "CASE WHEN d.search_reason" if stage == "searchable" else f"(d.{stage}_state)"
        assert sets.count(column) == 1, stage
    assert '"vectors_state" = %(stage_state)s' in text
    assert rendered(estimate).startswith("SELECT 1 FROM (")


def test_params_turn_dates_and_years_into_utc_bounds():
    query = ui_store.ListQuery(added_from=date(2026, 12, 1), added_to=date(2026, 12, 13),
                               year_from=2020, year_to=2021, title="a%b", limit=10)  # fmt: skip
    params = ui_store._list_params(query, now=NOW, ai_skip="no_key")
    assert params["added_from"] == datetime(2026, 12, 1, tzinfo=UTC)
    assert params["added_until"] == datetime(2026, 12, 14, tzinfo=UTC)
    assert params["published_from"] == date(2020, 1, 1)
    assert params["published_until"] == date(2022, 1, 1)
    assert params["title"] == "%a\\%b%" and params["limit"] == 11
    assert params["enrich_since"] == NOW - timedelta(days=30)
    assert params["ai_skip"] == "no_key" and params["chunking"] == "c1"


# --------------------------------------------------------------------------- the route


def ui_document(**overrides) -> dict:
    document = {
        "version": 1,
        "data_class": "test",
        "postgres": {
            "host": "127.0.0.1", "port": 55432, "database": "phi_test_research",
            "role": "phi_research_ui", "password_file": "secrets/research-ui-password",
        },
    }  # fmt: skip
    document.update(overrides)
    return document


def profile_with(tmp_path: Path, document: dict) -> Path:
    profile = tmp_path / "profile"
    (profile / "storage" / "secrets").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "secrets" / "research-ui-password").write_text("pw", encoding="ascii")
    (profile / "storage" / "research-ui.json").write_text(json.dumps(document), encoding="utf-8")
    return profile


class Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def client_for(tmp_path: Path, *, connect=Conn, document: dict | None = None) -> TestClient:
    runtime = routes.ResearchRuntime(
        profile_with(tmp_path, document or ui_document()), connect=connect, now=lambda: NOW
    )
    runtime.ready = runtime.enabled_config  # no identity check without a database
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    return TestClient(app)


def test_bad_queries_are_refused_before_any_connection(tmp_path):
    def never():
        raise AssertionError("connected")

    with client_for(tmp_path, connect=never) as client:
        for query in ("?item=1", "?kind=book", "?stage=x:y", "?cursor=zzz", "?limit=99",
                      "?title=" + "t" * 250):  # fmt: skip
            response = client.get(LIST + query)
            assert response.status_code == 422, query
            assert response.json()["research"] == "invalid_request"


def test_the_route_passes_the_parsed_query_and_adds_its_header(tmp_path, monkeypatch):
    seen = []

    def library_items(conn, query, *, now, with_totals):
        seen.append((query, now, with_totals))
        return {"sort": query.sort, "items": [], "next_cursor": None, "totals": None}

    monkeypatch.setattr(ui_store, "library_items", library_items)
    with client_for(tmp_path) as client:
        response = client.get(LIST + "?kind=trial&sort=title")
    assert response.status_code == 200
    assert response.json() == {"enabled": True, "generated_at": NOW.isoformat(), "sort": "title",
                               "items": [], "next_cursor": None, "totals": None}  # fmt: skip
    assert seen == [(ui_store.ListQuery(kind="trial", sort="title"), NOW, True)]


def test_a_stale_cursor_from_the_store_is_a_422(tmp_path, monkeypatch):
    def library_items(conn, query, *, now, with_totals):
        raise ui_store.ListQueryError("cursor-stale")

    monkeypatch.setattr(ui_store, "library_items", library_items)
    with client_for(tmp_path) as client:
        response = client.get(f"{LIST}?cursor=added.{ITEM}")
    assert response.status_code == 422 and response.json()["code"] == "cursor-stale"


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_first_page_totals_are_reused_per_filter_for_fifteen_seconds(tmp_path, monkeypatch):
    calls = []

    def library_items(conn, query, *, now, with_totals):
        calls.append((query.kind, query.sort, query.after is not None, with_totals))
        totals = {"items": len(calls), "exact": True, "stages": {}}
        first = with_totals and query.after is None
        return {"items": [], "next_cursor": None, "totals": totals if first else None}

    monkeypatch.setattr(ui_store, "library_items", library_items)
    clock = Clock()
    runtime = routes.ResearchRuntime(
        profile_with(tmp_path, ui_document()), connect=Conn, now=lambda: NOW, clock=clock
    )
    runtime.ready = runtime.enabled_config
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    refresh = {routes.LIBRARY_REFRESH_HEADER: "1"}
    with TestClient(app) as client:
        assert client.get(LIST).json()["totals"]["items"] == 1
        # Another sort of the same filter: the page is read, the totals are reused.
        assert client.get(LIST + "?sort=title").json()["totals"]["items"] == 1
        # Another filter has its own totals.
        assert client.get(LIST + "?kind=trial").json()["totals"]["items"] == 3
        # A later page never has totals.
        assert client.get(f"{LIST}?cursor=added.{ITEM}").json()["totals"] is None
        clock.now += routes.LIBRARY_TOTALS_SECONDS  # 15 s later: read again
        assert client.get(LIST).json()["totals"]["items"] == 5
        assert client.get(LIST, headers=refresh).json()["totals"]["items"] == 6
    assert [with_totals for *_, with_totals in calls] == [True, False, True, True, True, True]


def test_a_page_past_its_time_limit_is_a_503_that_keeps_the_store_ready(tmp_path, monkeypatch):
    def library_items(conn, query, *, now, with_totals):
        raise ui_store.ListTimeout

    monkeypatch.setattr(ui_store, "library_items", library_items)
    runtime = routes.ResearchRuntime(
        profile_with(tmp_path, ui_document()), connect=Conn, now=lambda: NOW
    )
    runtime.ready = runtime.enabled_config  # no identity check without a database
    failures = []
    runtime.failure_reason = lambda error: failures.append(error) or "unavailable"
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    with TestClient(app) as client:
        response = client.get(f"{LIST}?stage=searchable:no")
    assert response.status_code == 503
    assert response.json() == {"detail": "Research library list took too long",
                               "research": "list_timeout"}  # fmt: skip
    assert failures == []  # not a store failure: readiness is not reset


def test_not_set_up_and_switched_off_answer_as_the_other_routes(tmp_path):
    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()))
    (runtime.profile / "storage" / "research-ui.json").unlink()
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=lambda: None, runtime=runtime)
    )
    with TestClient(app) as client:
        response = client.get(LIST)
        assert response.status_code == 503 and response.json()["storage"] == "not_configured"
    with client_for(tmp_path, document=ui_document(enabled=False)) as client:
        assert client.get(LIST).json() == {"enabled": False}


def test_the_owner_check_guards_the_route(tmp_path):
    from fastapi import HTTPException

    def refuse():
        raise HTTPException(status_code=403)

    runtime = routes.ResearchRuntime(profile_with(tmp_path, ui_document()), connect=Conn)
    app = FastAPI()
    app.include_router(
        routes.create_research_router(runtime.profile, owner_check=refuse, runtime=runtime)
    )
    with TestClient(app) as client:
        assert client.get(LIST).status_code == 403


def test_a_row_becomes_public_fields_and_processing_states():
    row = {
        "item_id": uuid.UUID(ITEM), "kind": "preprint", "title": "Synthetic preprint",
        "journal": None, "preprint_server": "medrxiv", "source_id": "biorxiv", "pmid": None,
        "pmcid": None, "doi": "10.1101/2026.01.01.000001", "nct_id": None,
        "published_date": date(2026, 1, 2), "first_seen_at": NOW, "last_seen_at": NOW,
        "study_type": ["preprint"], "rights_class": "preprint_licence", "licence": "cc_by",
        "is_open_access": None, "status": "active", "status_sources": [],
        "population_tag": "unknown", "journal_flags": [], "published_version_key": None,
        "trial_status": None, "trial_phase": None, "mark": "hidden", "chunks": 2, "vectors": 1,
        "authors": ["Fixture, A.", "Fixture, B."], "sponsor": None, "details_at": NOW,
        "details_state": "found",
        "licence_checked_by": ["openalex"], "licence_checked_at": NOW, "chunked_at": NOW,
        "vectors_local": 1, "vectors_hosted": 0, "vectorised_at": NOW,
        "summary_row": None, "summary_at": None, "summary_model": None, "has_text": True,
        "has_abstract": True, "downloaded_state": "done", "licence_state": "from_source",
        "chunks_state": "done", "vectors_state": "some", "summary_state": "skipped",
        "search_reason": "hidden", "searchable_state": "no",
    }  # fmt: skip
    item = ui_store._list_item(row, "no_key", None)
    assert item["source"] == {
        "origin": "medrxiv", "pmid": None, "pmcid": None, "doi": "10.1101/2026.01.01.000001",
        "nct_id": None, "links": [{"kind": "doi", "url": "https://doi.org/10.1101/2026.01.01.000001"}],
    }  # fmt: skip
    assert item["responsible"] == {
        "authors": ["Fixture, A.", "Fixture, B."], "author_count": 2, "journal": None,
        "preprint_server": "medrxiv", "sponsor": None, "details_state": "found",
        "details_at": NOW.isoformat(),
    }  # fmt: skip
    assert item["is_preprint"] is True and item["hidden"] is True
    processing = item["processing"]
    assert processing["summary"] == {"state": "skipped", "reason": "hidden", "at": None,
                                     "model": None}  # fmt: skip
    assert processing["vectors"] == {
        "state": "some", "vectorised": 1, "chunks": 2, "at": NOW.isoformat(),
        "origin": {"local": 1, "hosted": 0, "not_recorded": 0},
    }  # fmt: skip
    assert processing["licence"]["by"] == ["openalex"]
    assert processing["licence"]["at"] == NOW.isoformat()
    assert processing["chunks"]["at"] == NOW.isoformat()
    # Never read for authors: null, not an empty list.
    unread = ui_store._list_item({**row, "details_at": None, "authors": []}, None, None)
    assert unread["responsible"]["authors"] is None
    assert unread["responsible"]["author_count"] is None
    older = ui_store._list_item(
        {**row, "licence_checked_by": [], "licence_checked_at": None, "vectors_local": 0},
        None,
        None,
    )
    assert older["processing"]["licence"]["by"] is None
    assert older["processing"]["vectors"]["origin"]["not_recorded"] == 1
    assert processing["searchable"] == {"state": "no", "reason": "hidden"}
    assert set(processing) == set(ui_store.LIST_STAGES)
