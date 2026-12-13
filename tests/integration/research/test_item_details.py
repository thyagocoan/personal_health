"""RESEARCH-LIBRARY-DETAILS over a real research database (``--postgres``): migration 0009 on
existing rows, the store's details writes and queues, the capped and resumable backfill of the
daily run, and the library list's new fields.

Synthetic records only. The public services are a fake transport that answers PubMed efetch,
ClinicalTrials.gov by ID and OpenAlex by DOI from the dictionaries below; nothing leaves the PC.
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

import psycopg
import pytest
from test_research_schema import MIGRATIONS, research_catalogue, seed

from api.localdb import migrate
from api.research import chunking, config, index, job, normalise, topics, ui_store
from api.research.egress import EgressClient, EgressRequest, EgressResponse
from api.research.sources import ctgov, openalex, pubmed
from api.research.store import Store

MIGRATOR, JOB, UI = "phi_research_migrator", "phi_research_job", "phi_research_ui"
NOW = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
pytestmark = pytest.mark.postgres
JSON = {"content-type": "application/json"}
XML = {"content-type": "text/xml; charset=UTF-8"}
NEW_ITEM_COLUMNS = ["authors", "sponsor", "details_at", "details_state", "details_tries",
                    "licence_checked_by",
                    "licence_checked_at", "chunked_at"]  # fmt: skip
NEW_CHUNK_COLUMNS = ["vectorised_at", "vector_origin"]


# --------------------------------------------------------------------------- migration 0009


def apply(conn, target: int | None = None) -> str:
    out = io.StringIO()
    code = migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                         target=target, no_backup=True, out=out)  # fmt: skip
    assert code == migrate.EXIT_OK, out.getvalue()
    return out.getvalue()


def columns(conn, table: str) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
        " AND NOT attisdropped ORDER BY attnum", (f"research.{table}",)).fetchall()]  # fmt: skip


def test_0009_adds_columns_to_existing_rows_without_changing_or_rewriting_them(
    empty_research_db,
):
    db = empty_research_db
    with db.connect(MIGRATOR) as conn:
        out = io.StringIO()
        assert migrate.apply(conn, MIGRATIONS, schema="research", expect_class="test",
                             initialize=migrate.InitializeIdentity("test"), target=8,
                             no_backup=True, out=out) == migrate.EXIT_OK  # fmt: skip
        s = seed(conn)
        conn.execute(
            "INSERT INTO research.chunk (chunk_id, item_id, ordinal, locator, body, token_count,"
            " body_sha256, chunking_version, indexed_build) VALUES (%s, %s, 0, 'abstract',"
            " 'Synthetic chunk.', 5, %s, 'c1', %s)",
            (uuid.uuid4(), s.article, b"\x01" * 32, index.COLLECTION),
        )
        old_items = columns(conn, "item")
        old_chunks = columns(conn, "chunk")
        listing = {
            table: conn.execute(
                f"SELECT {', '.join(cols)} FROM research.{table} ORDER BY 1"
            ).fetchall()
            for table, cols in (("item", old_items), ("chunk", old_chunks))
        }
        before = research_catalogue(conn)
        assert "applied 0009_item_details" in apply(conn)
        after = research_catalogue(conn)
        assert migrate.status(conn, MIGRATIONS, schema="research",
                              expect_class="test") == migrate.EXIT_OK  # fmt: skip
        assert columns(conn, "item") == old_items + NEW_ITEM_COLUMNS
        assert columns(conn, "chunk") == old_chunks + NEW_CHUNK_COLUMNS
        for table, cols in (("item", old_items), ("chunk", old_chunks)):
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM research.{table} ORDER BY 1"
            ).fetchall()
            assert rows == listing[table], table
        new = conn.execute(
            "SELECT authors, sponsor, details_at, details_state, details_tries,"
            " licence_checked_by, licence_checked_at, chunked_at FROM research.item").fetchall()  # fmt: skip
        assert new == [([], None, None, None, 0, [], None, None)] * 3
        assert conn.execute(
            "SELECT vectorised_at, vector_origin FROM research.chunk"
        ).fetchall() == [(None, None)]
    # Nothing was rewritten and no grant changed; only the named checks were added.
    assert after["files"] == before["files"]
    assert after["grants"] == before["grants"]
    # One new index, covering the list's per-paper chunk counts (M2).
    assert {n: d for n, d in after["indexes"].items() if n in before["indexes"]} == (
        before["indexes"]
    )
    assert set(after["indexes"]) - set(before["indexes"]) == {"chunk_version_item"}
    assert (
        "INCLUDE (indexed_build, vector_origin, vectorised_at)"
        in (after["indexes"]["chunk_version_item"])
    )
    assert {n: d for n, d in after["constraints"].items() if n in before["constraints"]} == (
        before["constraints"]
    )
    assert set(after["constraints"]) - set(before["constraints"]) == {
        "item_authors_check", "item_sponsor_check", "item_licence_checked_by_check",
        "item_licence_checked_at_check", "chunk_vector_origin_check", "item_details_state_check",
        "item_details_tries_check", "item_details_at_check"}  # fmt: skip
    # The table grants cover the new columns: the job writes them, the dashboard reads them.
    with db.connect(MIGRATOR) as conn:
        for column in NEW_ITEM_COLUMNS:
            privileges = conn.execute(
                "SELECT has_column_privilege(%s, 'research.item', %s, 'UPDATE'),"
                " has_column_privilege(%s, 'research.item', %s, 'SELECT'),"
                " has_column_privilege(%s, 'research.item', %s, 'UPDATE')",
                (JOB, column, UI, column, UI, column),
            ).fetchone()
            assert privileges == (True, True, False), column
        for column in NEW_CHUNK_COLUMNS:
            assert conn.execute(
                "SELECT has_column_privilege(%s, 'research.chunk', %s, 'UPDATE'),"
                " has_column_privilege(%s, 'research.chunk', %s, 'SELECT')",
                (JOB, column, UI, column),
            ).fetchone() == (True, True), column
    with db.connect(UI) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE research.item SET authors = '{x}'")


@pytest.mark.parametrize(
    ("assignment", "params", "constraint"),
    [("authors = %s", (["Fine", ""],), "item_authors_check"),
     ("authors = %s", (["a\x1fb"],), "item_authors_check"),
     ("authors = %s", (["x" * 201],), "item_authors_check"),
     ("authors = %s", ([f"n{i}" for i in range(26)],), "item_authors_check"),
     ("sponsor = %s", ("",), "item_sponsor_check"),
     ("licence_checked_by = %s, licence_checked_at = now()", (["crossref"],),
      "item_licence_checked_by_check"),
     ("licence_checked_by = %s", (["openalex"],), "item_licence_checked_at_check"),
     ("licence_checked_at = now()", (), "item_licence_checked_at_check"),
     ("details_state = %s", ("missing",), "item_details_state_check"),
     ("details_tries = %s", (-1,), "item_details_tries_check"),
     ("details_at = now()", (), "item_details_at_check"),
     ("details_state = %s", ("found",), "item_details_at_check"),
     ("details_state = %s, details_at = now()", ("not_found",), "item_details_at_check")],
)  # fmt: skip
def test_0009_checks_refuse_out_of_bounds_values(research_db, assignment, params, constraint):
    with research_db.connect(MIGRATOR) as conn:
        seed(conn)
    with research_db.connect(JOB) as conn:
        with pytest.raises(psycopg.errors.CheckViolation) as error:
            conn.execute(f"UPDATE research.item SET {assignment}", params)
        assert error.value.diag.constraint_name == constraint
        conn.execute(
            "UPDATE research.item SET authors = %s, sponsor = 'Synthetic Sponsor',"
            " licence_checked_by = '{europepmc,openalex}', licence_checked_at = now(),"
            " details_state = 'found', details_at = now(), details_tries = 3",
            (["Fixture A", "x" * 200] + [f"n{i}" for i in range(23)],),
        )


# --------------------------------------------------------------------------- the store


def store_with(db, conn) -> tuple[Store, int]:
    target = Store(conn)
    target.sync_sources([source.row() for source in topics.SOURCES])
    return target, target.open_run(NOW)


def article(pmid: int, **changes) -> normalise.Item:
    values = {"kind": "article", "source_id": "pubmed", "title": f"Synthetic paper {pmid}",
              "record_revision": "v1", "pmid": pmid}  # fmt: skip
    return normalise.Item(**(values | changes))


def preprint(n: int, **changes) -> normalise.Item:
    values = {"kind": "preprint", "source_id": "biorxiv", "title": f"Synthetic preprint {n}",
              "record_revision": "v1", "doi": f"10.1101/2026.01.01.{n:06d}",
              "preprint_server": "medrxiv", "preprint_version": 1}  # fmt: skip
    return normalise.Item(**(values | changes))


def trial(n: int, **changes) -> normalise.Item:
    values = {"kind": "trial", "source_id": "ctgov", "title": f"Synthetic trial {n}",
              "record_revision": "2026-12-01", "nct_id": f"NCT99{n:06d}"}  # fmt: skip
    return normalise.Item(**(values | changes))


def details(conn, item_id) -> tuple:
    return conn.execute(
        "SELECT authors, sponsor, details_at, details_state, details_tries FROM research.item"
        " WHERE item_id = %s", (item_id,)).fetchone()  # fmt: skip


def test_details_writes_queues_licence_marks_and_chunk_times(research_db):
    with research_db.connect(JOB) as conn:
        target, run = store_with(research_db, conn)
        a = target.upsert(article(39990011), run, NOW).item_id
        b = target.upsert(article(39990012), run, NOW).item_id
        p = target.upsert(preprint(11), run, NOW).item_id
        t = target.upsert(trial(11), run, NOW).item_id
        # Never read: in the queues, in a fixed order, by the source that can answer.
        assert target.details_queue("pubmed", 10) == [39990011, 39990012]
        assert target.details_queue("pubmed", 10, after=39990011) == [39990012]
        assert target.details_queue("openalex", 10) == ["10.1101/2026.01.01.000011"]
        assert target.details_queue("ctgov", 10) == ["NCT99000011"]
        assert target.details_pending() == 4
        # A download writes what its source gave, once; the same again writes nothing.
        assert target.save_details(a, ("Fixture A",), None, NOW) is True
        assert target.save_details(a, ("Fixture A",), None, NOW + timedelta(hours=1)) is False
        assert details(conn, a) == (["Fixture A"], None, NOW, "found", 0)
        assert target.save_details(a, ("Fixture A", "Sample B"), None, NOW) is True
        # A backfill fills unread papers only, also with no names (the source lists none).
        assert target.save_details(a, ("Other C",), None, NOW, backfill=True) is False
        assert target.save_details(b, (), None, NOW, backfill=True) is True
        assert details(conn, b) == ([], None, NOW, "none_listed", 1)
        assert target.save_details(t, (), "Synthetic Sponsor", NOW, backfill=True) is True
        assert details(conn, t) == ([], "Synthetic Sponsor", NOW, "found", 1)
        assert target.details_queue("pubmed", 10) == [] and target.details_queue("ctgov", 10) == []
        assert target.details_pending() == 1
        # Not returned: not_found, asked again on later runs until the third try; never "none".
        for tries in (1, 2, 3):
            assert target.details_queue("openalex", 10) == ["10.1101/2026.01.01.000011"]
            assert target.details_not_found(p) is True
            assert details(conn, p) == ([], None, None, "not_found", tries)
        assert target.details_queue("openalex", 10) == [] and target.details_pending() == 0
        assert target.details_not_found(a) is False  # a paper already read is left alone
        # A later download of the record still fills it in.
        assert target.save_details(p, ("Fixture P",), None, NOW) is True
        assert details(conn, p) == (["Fixture P"], None, NOW, "found", 3)
        # Licence checks: who answered and when, both enrichers kept.
        assert target.mark_enriched([a, a], "europepmc", NOW) == 1
        target.mark_enriched([a], "openalex", NOW + timedelta(minutes=5))
        assert conn.execute(
            "SELECT licence_checked_by, licence_checked_at FROM research.item WHERE item_id = %s",
            (a,)).fetchone() == (["europepmc", "openalex"], NOW + timedelta(minutes=5))  # fmt: skip
        assert target.mark_enriched([], "openalex", NOW) == 0
        # Chunks: when written; clearing a build clears when and where its vectors were made.
        chunks = chunking.chunk_item(target.load_item(p)[0], lambda text: len(text.split()))
        target.replace_chunks(p, chunks, NOW)
        assert conn.execute("SELECT chunked_at FROM research.item WHERE item_id = %s",
                            (p,)).fetchone() == (NOW,)  # fmt: skip
        conn.execute(
            "UPDATE research.chunk SET indexed_build = %s, vectorised_at = %s,"
            " vector_origin = 'local' WHERE item_id = %s", (index.COLLECTION, NOW, p))  # fmt: skip
        target.clear_indexed(index.COLLECTION, [p])
        assert set(conn.execute(
            "SELECT indexed_build, vectorised_at, vector_origin FROM research.chunk"
            " WHERE item_id = %s", (p,)).fetchall()) == {(None, None, None)}  # fmt: skip


def test_details_do_not_change_the_version_or_cost_a_summary(research_db):
    """Authors are display metadata: an upsert that only adds them is 'unchanged'."""
    with research_db.connect(JOB) as conn:
        target, run = store_with(research_db, conn)
        item_id = target.upsert(article(39990021), run, NOW).item_id
        digest = conn.execute("SELECT content_sha256 FROM research.item WHERE item_id = %s",
                              (item_id,)).fetchone()[0]  # fmt: skip
        again = target.upsert(article(39990021, authors=("Fixture A",)), run, NOW)
        assert again.state == "unchanged"
        assert conn.execute("SELECT content_sha256 FROM research.item WHERE item_id = %s",
                            (item_id,)).fetchone()[0] == digest  # fmt: skip


# --------------------------------------------------------------------------- the backfill


class Services:
    """Fake PubMed efetch, ClinicalTrials.gov and OpenAlex, with every request kept."""

    def __init__(self):
        self.authors: dict[int, list[str]] = {}
        self.sponsors: dict[str, str] = {}
        self.openalex: dict[str, list[str]] = {}
        self.sent: list[tuple[str, dict]] = []
        self.fail: set[str] = set()
        self.fail_ids: set[str] = set()

    def __call__(self, request: EgressRequest) -> EgressResponse:
        path, _, query = request.target.partition("?")
        params = dict(parse_qsl(query, keep_blank_values=True))
        self.sent.append((request.host, params))
        if request.host in self.fail or set(params.get("id", "").split(",")) & self.fail_ids:
            raise ConnectionResetError("synthetic outage")
        if request.host == pubmed.HOST and path == pubmed.EFETCH:
            return self._efetch(params["id"].split(","))
        if request.host == ctgov.HOST and path == ctgov.VERSION_PATH:
            body = {"apiVersion": "2.0.5", "dataTimestamp": "2026-12-12T10:00:05"}
            return EgressResponse(200, JSON, json.dumps(body).encode())
        if request.host == ctgov.HOST:
            return self._studies(params["filter.ids"].split(","))
        if request.host == openalex.HOST:
            return self._works(params["filter"][4:].split("|"), params["select"])
        raise AssertionError(f"unexpected request {request!r}")

    def _efetch(self, ids: list[str]) -> EgressResponse:
        records = []
        for raw in ids:
            pmid = int(raw)
            if pmid not in self.authors:
                continue  # PubMed returns nothing for it
            names = "".join(f"<Author><CollectiveName>{name}</CollectiveName></Author>"
                            for name in self.authors[pmid])  # fmt: skip
            records.append(
                f"<PubmedArticle><MedlineCitation><PMID Version='1'>{pmid}</PMID><Article>"
                f"<ArticleTitle>Synthetic paper {pmid}</ArticleTitle>"
                f"<AuthorList>{names}</AuthorList></Article></MedlineCitation></PubmedArticle>"
            )
        body = "<PubmedArticleSet>" + "".join(records) + "</PubmedArticleSet>"
        return EgressResponse(200, XML, body.encode())

    def _studies(self, ids: list[str]) -> EgressResponse:
        studies = [
            {"protocolSection": {
                "identificationModule": {"nctId": nct, "briefTitle": f"Synthetic trial {nct}"},
                "sponsorCollaboratorsModule": {"leadSponsor": {"name": self.sponsors[nct]}}}}
            for nct in ids if nct in self.sponsors
        ]  # fmt: skip
        return EgressResponse(200, JSON, json.dumps({"studies": studies}).encode())

    def _works(self, dois: list[str], select: str) -> EgressResponse:
        assert select == openalex.SELECT_AUTHORS
        results = [
            {"id": "https://openalex.org/W1", "doi": f"https://doi.org/{doi}",
             "authorships": [{"author": {"display_name": n}} for n in self.openalex[doi]]}
            for doi in dois if doi in self.openalex
        ]  # fmt: skip
        body = {"meta": {"count": len(results)}, "results": results}
        return EgressResponse(200, JSON, json.dumps(body).encode())

    def count(self, host: str) -> int:
        return sum(1 for sent, _ in self.sent if sent == host)


def make_run(conn, run_id: int, tmp_path: Path, *, clock: float = 0.0, **cfg) -> job.Job:
    """A job over its own open run, with the details cursors the last closed run recorded."""
    database = config.Database("127.0.0.1", 5432, "phi_test_job", JOB, tmp_path / "pw")
    run = job.Job(config.JobConfig(home=tmp_path, database=database, **cfg),
                  job.Deps(now=lambda: NOW, clock=lambda: clock))  # fmt: skip
    run.store = Store(conn)
    run.run_id = run.store.open_run(NOW)
    run.enabled = {"pubmed", "ctgov", "openalex", "europepmc", "biorxiv"}
    run.details_cursor = run._clean_details_cursors(run.store.details_cursors())
    return run


def backfill(conn, tmp_path: Path, services: Services, **options) -> job.Job:
    limits = options.pop("limits", {})
    run = make_run(conn, 0, tmp_path, **options)
    run._details(client(services, **limits))
    run._close_run(run._outcome())
    return run


def client(services: Services, **limits) -> EgressClient:
    return EgressClient(transport=services, sleep=lambda _: None, clock=lambda: 0.0,
                        now=lambda: NOW, **limits)  # fmt: skip


@pytest.fixture
def library(research_db):
    """Five articles, two preprints with no PMID and two trials, none read for details."""
    services = Services()
    with research_db.connect(JOB) as conn:
        target, run_id = store_with(research_db, conn)
        for n in range(5):
            target.upsert(article(39990100 + n), run_id, NOW)
            if n != 3:  # PubMed returns no record for one of them
                services.authors[39990100 + n] = [f"Author {n}", f"Second {n}"]
        for n in (1, 2):
            target.upsert(preprint(100 + n), run_id, NOW)
            services.openalex[f"10.1101/2026.01.01.{100 + n:06d}"] = [f"Preprint author {n}"]
            target.upsert(trial(100 + n), run_id, NOW)
            services.sponsors[f"NCT99{100 + n:06d}"] = f"Synthetic Sponsor {n}"
    return research_db, run_id, services


def read_all(db) -> dict:
    with db.connect() as admin:
        return {row[0]: row[1:] for row in admin.execute(
            "SELECT canonical_key, authors, sponsor, details_at IS NOT NULL, details_state,"
            " details_tries FROM research.item").fetchall()}  # fmt: skip


def asked_pmids(services: Services) -> list[str]:
    """PMIDs asked for, in order; the egress client's retries of one request count once."""
    requests: list[str] = []
    for host, params in services.sent:
        if host == pubmed.HOST and (not requests or requests[-1] != params["id"]):
            requests.append(params["id"])
    return [pmid for request in requests for pmid in request.split(",")]


def test_the_backfill_is_capped_resumes_and_retries_not_found_three_times(
    library, tmp_path, monkeypatch
):
    db, _, services = library
    monkeypatch.setattr(job, "DETAILS_PER_RUN", 4)
    monkeypatch.setattr(pubmed, "EFETCH_BATCH", 2)
    with db.connect(JOB) as conn:
        first = backfill(conn, tmp_path, services)
        # Four per source: the four lowest PMIDs in two requests; both trials and preprints.
        assert first.details_done == 3 + 2 + 2
        assert first._run_progress()["details_backfilled"] == 7
        assert asked_pmids(services) == ["39990100", "39990101", "39990102", "39990103"]
        assert first.counts["details"]["pubmed_not_found"] == 1
        assert Store(conn).details_pending() == 2  # 39990104 never asked, 39990103 once
        # The cursor continues after 39990103, then wraps round to the paper not found.
        second = backfill(conn, tmp_path, services)
        # (one request; efetch asks in ascending order)
        assert asked_pmids(services)[4:] == ["39990103", "39990104"]
        assert second.details_done == 1 and Store(conn).details_pending() == 1
        third = backfill(conn, tmp_path, services)
        assert asked_pmids(services)[6:] == ["39990103"] and third.details_done == 0
        # Three tries: no longer asked.
        assert Store(conn).details_pending() == 0
        before = len(services.sent)
        fourth = backfill(conn, tmp_path, services)
        assert fourth.details_done == 0 and len(services.sent) == before
        assert all(run._outcome() == "done" for run in (first, second, third, fourth))
    found = read_all(db)
    assert found["pmid:39990100"] == (["Author 0", "Second 0"], None, True, "found", 1)
    assert found["pmid:39990103"] == ([], None, False, "not_found", 3)
    assert found["nct:NCT99000101"] == ([], "Synthetic Sponsor 1", True, "found", 1)
    assert found["ppr:medrxiv:10.1101/2026.01.01.000102"] == (
        ["Preprint author 2"], None, True, "found", 1)  # fmt: skip


def test_a_doi_openalex_has_not_indexed_is_not_found_never_none_listed(library, tmp_path):
    db, _, services = library
    services.openalex.pop("10.1101/2026.01.01.000101")
    services.openalex["10.1101/2026.01.01.000102"] = []  # indexed, with no authorships
    with db.connect(JOB) as conn:
        backfill(conn, tmp_path, services)
    found = read_all(db)
    assert found["ppr:medrxiv:10.1101/2026.01.01.000101"] == ([], None, False, "not_found", 1)
    assert found["ppr:medrxiv:10.1101/2026.01.01.000102"] == ([], None, True, "none_listed", 1)


def test_one_failing_batch_does_not_hold_the_queue(library, tmp_path, monkeypatch):
    db, _, services = library
    monkeypatch.setattr(pubmed, "EFETCH_BATCH", 2)
    services.fail_ids.add("39990100")  # PubMed fails every request naming this paper
    services.authors[39990103] = ["Author 3"]
    with db.connect(JOB) as conn:
        first = backfill(conn, tmp_path, services)
        # The first batch failed: the group stops for this run, its cursor moves past it.
        assert asked_pmids(services) == ["39990100", "39990101"]
        assert first.counts["details"]["failed:pubmed:network"] == 1
        second = backfill(conn, tmp_path, services)
        # It carries on after the failed batch; 39990104 shares a batch with 39990100 again.
        assert asked_pmids(services)[2:4] == ["39990102", "39990103"]
        assert second.details_done == 2 and second._outcome() == "done"
        third = backfill(conn, tmp_path, services)
        assert third.details_done == 2  # 39990101 and 39990104, away from 39990100
    found = read_all(db)
    assert [found[f"pmid:{39990100 + n}"][3] for n in range(5)] == [
        None, "found", "found", "found", "found"]  # fmt: skip


def test_backfill_failures_and_budgets_never_make_the_run_partial(library, tmp_path):
    db, _, services = library
    services.fail.add(openalex.HOST)
    with db.connect(JOB) as conn:
        run = backfill(conn, tmp_path, services)
        assert run.details_done == 4 + 2  # articles and trials; the preprints failed
        assert run.errors == [] and run.network_failures == 0 and run.other_failures == 0
        assert run._outcome() == "done"
        assert any(key.startswith("failed:openalex:") for key in run.counts["details"])
        # Failed, not "not found": no try was counted.
        assert {row[4] for key, row in read_all(db).items() if key.startswith("ppr:")} == {0}
        services.fail.clear()
        # The run's download budget refuses the first request: nothing moves, nothing fails.
        capped = backfill(conn, tmp_path, services, limits={"max_requests": 0})
        assert capped.details_done == 0 and capped.capped & job.RUN_CAP_CODES
        assert capped.errors == [] and Store(conn).details_pending() == 3
        # Past the fetch time budget: stopped with a count, not an error.
        late = backfill(conn, tmp_path, services, clock=10_000.0)
        assert late.details_done == 0 and late.errors == []
        assert late.counts["details"]["stopped:fetch-time-budget"] == 1
        assert late.capped == {job.TIME_BUDGET} and late._outcome() == "done"  # TIMEBOX round 2
        done = backfill(conn, tmp_path, services)
        assert done.details_done == 2


def test_hidden_retracted_and_disabled_papers_are_left_and_max_enrich_lowers_it(library, tmp_path):
    db, _, services = library
    with db.connect() as admin:
        admin.execute("UPDATE research.item SET status = 'retracted' WHERE pmid = 39990100")
        admin.execute(
            "INSERT INTO research.owner_mark (item_id, mark) SELECT item_id, 'hidden'"
            " FROM research.item WHERE pmid = 39990101")  # fmt: skip
    with db.connect(JOB) as conn:
        assert 39990100 not in Store(conn).details_queue("pubmed", 10)
        assert 39990101 not in Store(conn).details_queue("pubmed", 10)
        run = make_run(conn, 0, tmp_path, max_enrich_per_run=1)
        run.enabled = {"ctgov"}
        run._details(client(services))
        assert run.details_done == 1 and services.count(pubmed.HOST) == 0
        assert services.count(ctgov.HOST) >= 1


# --------------------------------------------------------------------------- the list


def test_the_list_returns_authors_sponsor_and_step_times(research_db):
    with research_db.connect(JOB) as conn:
        target, run = store_with(research_db, conn)
        a = target.upsert(article(39990201), run, NOW).item_id
        t = target.upsert(trial(201), run, NOW).item_id
        u = target.upsert(article(39990202), run, NOW).item_id
        missing = target.upsert(article(39990203), run, NOW).item_id
        target.details_not_found(missing)
        target.save_details(a, ("Fixture A", "Sample B", "Third C"), None, NOW)
        target.save_details(t, (), "Synthetic Sponsor", NOW)
        target.mark_enriched([a], "europepmc", NOW)
        chunks = chunking.chunk_item(target.load_item(a)[0], lambda text: len(text.split()))
        target.replace_chunks(a, chunks, NOW)
        conn.execute(
            "UPDATE research.chunk SET indexed_build = %s, vectorised_at = %s,"
            " vector_origin = 'hosted' WHERE item_id = %s", (index.COLLECTION, NOW, a))  # fmt: skip
    with research_db.connect(UI) as conn:
        listing = ui_store.library_items(conn, ui_store.ListQuery(), now=NOW)
    assert listing["not_stored"] == []
    rows = {item["item_id"]: item for item in listing["items"]}
    first = rows[str(a)]
    assert first["responsible"]["authors"] == ["Fixture A", "Sample B", "Third C"]
    assert first["responsible"]["author_count"] == 3
    assert first["responsible"]["details_at"] == NOW.isoformat()
    assert first["responsible"]["details_state"] == "found"
    assert rows[str(missing)]["responsible"]["details_state"] == "not_found"
    assert rows[str(missing)]["responsible"]["authors"] is None
    assert first["processing"]["licence"] == {
        "state": "checked", "licence": None, "is_open_access": None, "by": ["europepmc"],
        "at": NOW.isoformat()}  # fmt: skip
    assert first["processing"]["chunks"]["at"] == NOW.isoformat()
    vectors = first["processing"]["vectors"]
    assert vectors["at"] == NOW.isoformat() and vectors["state"] == "all"
    assert vectors["origin"] == {"local": 0, "hosted": len(chunks), "not_recorded": 0}
    assert rows[str(t)]["responsible"]["sponsor"] == "Synthetic Sponsor"
    assert rows[str(t)]["responsible"]["authors"] == []
    unread = rows[str(u)]
    assert unread["responsible"]["authors"] is None and unread["responsible"]["details_at"] is None
    assert unread["responsible"]["details_state"] is None
    assert unread["processing"]["licence"]["by"] is None
    assert unread["processing"]["chunks"]["at"] is None
    # The stage filter and totals still run with the new columns.
    with research_db.connect(UI) as conn:
        checked = ui_store.library_items(
            conn, ui_store.ListQuery(stage=("licence", "checked")), now=NOW
        )
    assert [item["item_id"] for item in checked["items"]] == [str(a)]
    assert checked["totals"]["stages"]["licence"]["checked"] == 1


def test_a_page_past_its_time_limit_is_a_list_timeout(research_db, monkeypatch):
    class Slow:
        """The UI connection, with the page statement replaced by one that outlasts the
        limit, so the server itself cancels it."""

        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def cursor(self, *args, **kwargs):
            real = self.conn.cursor(*args, **kwargs)

            class Cursor:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    real.close()

                def execute(self, statement, params=None):
                    return real.execute("SELECT pg_sleep(5)")

            return Cursor()

    monkeypatch.setattr(ui_store, "LIST_PAGE_TIMEOUT_MS", 200)
    with research_db.connect(UI) as conn:
        with pytest.raises(ui_store.ListTimeout):
            ui_store.library_items(Slow(conn), ui_store.ListQuery(stage=("searchable", "no")),
                                   now=NOW)  # fmt: skip
        # Rolled back and usable; the limit was local to the request's transaction.
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "0"
        assert ui_store.library_items(conn, ui_store.ListQuery(), now=NOW)["items"] == []


def test_the_stage_aggregate_reads_chunks_from_the_covering_index(research_db):
    from test_library_list import fill_large

    fill_large(research_db, 3_000)  # two chunks a paper, as the owner's ~1.84
    # Fresh statistics, so the plan does not depend on whether autovacuum has run yet.
    with research_db.connect() as conn:
        conn.execute("ANALYZE research.chunk")
    query = ui_store.ListQuery(stage=("vectors", "all"))
    counts, _ = ui_store._list_totals_sql(query)
    params = ui_store._list_params(query, now=NOW, ai_skip=None)
    statements = (
        (psycopg.sql.SQL("EXPLAIN ") + counts, params),
        (psycopg.sql.SQL("EXPLAIN ") + ui_store._list_page_sql(query), {**params, "after": None}),
    )
    covering = "Index Only Scan using chunk_version_item on chunk"
    with research_db.connect(UI) as conn, conn.transaction():
        conn.execute("SELECT set_config('jit', 'off', true)")
        for statement, values in statements:
            plan = "\n".join(row[0] for row in conn.execute(statement, values).fetchall())
            if covering not in plan and "Seq Scan on chunk" in plan:
                # What this checks is that the covering index can serve the aggregate without
                # heap reads (the owner's ~200,000 chunks). On 6,000 synthetic chunks a
                # sequential scan costs about the same, so the planner's tie-break flips with
                # the visibility map and the statistics even after ANALYZE. Sequential scans
                # are discouraged for this transaction only, and the index must then be used.
                conn.execute("SET LOCAL enable_seqscan = off")
                plan = "\n".join(row[0] for row in conn.execute(statement, values).fetchall())
            assert covering in plan, plan


# --------------------------------------------------------------------------- a whole daily run


@pytest.fixture
def qdrant(qdrant_server):
    from test_job import wipe

    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    wipe(write)
    yield write
    wipe(write)


@pytest.mark.qdrant
def test_a_daily_run_records_details_licence_checks_and_step_times(research_db, qdrant, tmp_path):
    from test_job import Harness

    home = tmp_path / "research-home"
    home.mkdir()
    harness = Harness(research_db, qdrant, home)
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    # Every paper came from a download this run, so each was read for authors or a sponsor
    # and the backfill had nothing to do.
    assert harness.query("SELECT count(*) FROM research.item WHERE details_at IS NULL") == [(0,)]
    with research_db.connect() as admin:
        progress = admin.execute(
            "SELECT counts -> 'progress' ->> 'details_backfilled' FROM research.fetch_run"
            " ORDER BY run_id DESC LIMIT 1").fetchone()[0]  # fmt: skip
    assert progress == "0"
    # The enrichers that answered, with a time; nobody else.
    checked = harness.query(
        "SELECT licence_checked_by, licence_checked_at IS NOT NULL FROM research.item"
        " WHERE cardinality(licence_checked_by) > 0")  # fmt: skip
    assert checked and all(set(by) <= {"europepmc", "openalex"} and at for by, at in checked)
    # Chunked papers carry a time; written vectors carry a time and a local origin.
    assert harness.query(
        "SELECT count(*) FROM research.item i WHERE chunked_at IS NULL"
        " AND EXISTS (SELECT 1 FROM research.chunk c WHERE c.item_id = i.item_id)"
    ) == [(0,)]
    vectors = harness.query(
        "SELECT vectorised_at = %s, vector_origin, count(*) FROM research.chunk"
        " WHERE indexed_build IS NOT NULL GROUP BY 1, 2", (harness.now,))  # fmt: skip
    assert vectors and all(same and origin == "local" for same, origin, _ in vectors)
    assert harness.query(
        "SELECT count(*) FROM research.chunk WHERE indexed_build IS NULL"
        " AND (vectorised_at IS NOT NULL OR vector_origin IS NOT NULL)"
    ) == [(0,)]
