"""RESEARCH-10: local hybrid search with labelled fallbacks (RESEARCH_LAYER §6.1).

Run with ``--postgres --qdrant``. The corpus is the synthetic benchmark fixture, the dense model a
deterministic word-hashing fake (see test_index.py); the validation and benchmark-arithmetic
tests need neither service.
"""

from __future__ import annotations

import socket

import pytest
from test_index import FAKE, NOW, job, qdrant_clients, seed

from api.research import benchmark, embedding, index, search

UI = "phi_research_ui"
CANARY = "zqxcanaryquestion7731"


class Recording(index.QdrantClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[str, str, object]] = []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        return super().request(method, path, body)


@pytest.fixture
def qdrant(qdrant_server):
    yield from qdrant_clients(qdrant_server)


def ui(db):
    return lambda: db.connect(UI)


def build(db, qdrant):
    ids = seed(db)
    report = index.Indexer(job(db), qdrant.write, local=FAKE, now=lambda: NOW).run()
    assert report.outcome == "done"
    return ids


def reader(qdrant) -> Recording:
    return Recording(qdrant.url, index.QdrantKey(qdrant.read_key))


def keys(ids: dict, response: dict) -> list[str]:
    by_id = {str(v): k for k, v in ids.items()}
    return [by_id[r["item_id"]] for r in response["results"]]


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --------------------------------------------------------------------------- services


@pytest.mark.postgres
@pytest.mark.qdrant
def test_hybrid_search_sends_one_filtered_rrf_group_query_and_hydrates(research_db, qdrant):
    ids = build(research_db, qdrant)
    client = reader(qdrant)
    searcher = search.Searcher(ui(research_db), client, embedder=FAKE)
    response = searcher.search("ferritin cut-off to diagnose iron deficiency", limit=5)
    assert response["mode"] == "hybrid" and response["index"]["fallback"] is None
    assert response["index"]["collection"] == "public_literature"
    assert keys(ids, response)[0] == "pmid:39100004"
    first = response["results"][0]
    assert set(first) == {
        "item_id", "kind", "title", "journal", "published_date", "study_type", "is_preprint",
        "population_tag", "status", "journal_flags", "review", "topics", "snippet", "links",
        "summary",
    }  # fmt: skip
    assert first["review"] == "not_reviewed" and first["summary"] is None
    assert first["links"] == [
        {"kind": "pubmed", "url": "https://pubmed.ncbi.nlm.nih.gov/39100004/"}
    ]
    assert not first["snippet"].startswith(first["title"])
    assert first["published_date"] == "2024-01-15" and first["topics"] == ["exam:ferritin"]
    [(method, path, body)] = client.calls
    assert (method, path) == ("POST", "/collections/public_literature/points/query/groups")
    assert body["query"] == {"rrf": {"k": 60}}
    assert (body["group_by"], body["group_size"], body["limit"]) == ("citation_id", 1, 10)
    assert [p["using"] for p in body["prefetch"]] == ["sparse", "dense"]
    assert all(p["filter"] == body["filter"] for p in body["prefetch"])
    must = body["filter"]["must"]
    assert {"key": "visibility", "match": {"value": "public"}} in must
    assert {"key": "status", "match": {"any": ["active", "corrected", "concern"]}} in must
    assert "ferritin" not in path  # the question never goes in a URL


@pytest.mark.postgres
@pytest.mark.qdrant
def test_portuguese_question_with_catalogue_expansion(research_db, qdrant):
    ids = build(research_db, qdrant)
    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=FAKE)
    response = searcher.search(
        "hemoglobina glicada ou glicemia de jejum para diagnosticar diabetes"
    )
    assert response["index"]["language"] == "por"
    assert "HbA1c" in response["index"]["expansions"]
    assert keys(ids, response)[0] == "pmid:39100008"


@pytest.mark.postgres
@pytest.mark.qdrant
def test_filters_apply_before_fusion_and_again_on_hydration(research_db, qdrant):
    build(research_db, qdrant)
    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=FAKE)
    q = "vitamin D sleep strength trial"
    trials = searcher.search(q, {"kinds": ["trial"]})["results"]
    assert trials and {r["kind"] for r in trials} == {"trial"}
    topic = searcher.search(q, {"topics": ["exam:vitamin_d"]})["results"]
    assert topic and all("exam:vitamin_d" in r["topics"] for r in topic)
    recent = searcher.search(q, {"year_from": 2025, "year_to": 2026})["results"]
    assert recent and all(r["published_date"] >= "2025" for r in recent)
    reviews = searcher.search(q, {"study_types": ["meta_analysis"]})["results"]
    assert reviews and all("meta_analysis" in r["study_type"] for r in reviews)
    preprints = searcher.search(q, {"kinds": ["preprint"]})["results"]
    assert {r["is_preprint"] for r in preprints} == {True}


@pytest.mark.postgres
@pytest.mark.qdrant
def test_hidden_and_newly_retracted_items_are_dropped(research_db, qdrant):
    ids = build(research_db, qdrant)
    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=FAKE)
    q = "daily step count mortality passos mortalidade"
    before = keys(ids, searcher.search(q))
    assert {"pmid:39100033", "pmid:39100034"} <= set(before)
    with research_db.connect(UI) as conn:
        conn.execute(
            "INSERT INTO research.owner_mark (item_id, mark) VALUES (%s, 'hidden')",
            (ids["pmid:39100033"],),
        )
    with research_db.connect("phi_research_job") as conn:
        # Retracted in the store, but the index has not been updated yet.
        conn.execute(
            "UPDATE research.item SET status = 'retracted' WHERE item_id = %s",
            (ids["pmid:39100034"],),
        )
    after = keys(ids, searcher.search(q))
    assert "pmid:39100033" not in after and "pmid:39100034" not in after


@pytest.mark.postgres
@pytest.mark.qdrant
def test_sparse_only_when_the_dense_model_is_unavailable(research_db, qdrant):
    ids = build(research_db, qdrant)

    def refused():
        raise embedding.ModelIntegrityError("hash-mismatch", "model.onnx_data")

    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=refused)
    response = searcher.search("metformin and B12 deficiency")
    assert response["mode"] == "sparse_only"
    assert response["index"]["fallback"] == "dense-model-hash-mismatch"
    assert response["index"]["embedding_model"] is None
    assert keys(ids, response)[0] == "pmid:39100024"
    unconfigured = search.Searcher(ui(research_db), reader(qdrant), embedder=None)
    assert unconfigured.search("metformin")["index"]["fallback"] == "dense-not-configured"


@pytest.mark.postgres
def test_full_text_when_qdrant_is_unavailable(research_db):
    ids = seed(research_db)
    down = index.QdrantClient(
        f"http://127.0.0.1:{closed_port()}", index.QdrantKey("k" * 32), timeout_seconds=2
    )
    searcher = search.Searcher(ui(research_db), down, embedder=FAKE)
    response = searcher.search("lesão renal aguda em maratonistas")
    assert (response["mode"], response["index"]["fallback"]) == ("full_text", "index-unreachable")
    assert response["index"]["collection"] is None
    assert keys(ids, response)[0] == "pmid:39100050"
    nothing = search.Searcher(ui(research_db), None).search("vitamina D e quedas em idosos")
    assert nothing["index"]["fallback"] == "index-not-configured"
    assert keys(ids, nothing)[0] == "pmid:39100003"
    assert search.Searcher(ui(research_db), None).search(CANARY)["results"] == []
    retracted = keys(
        ids,
        search.Searcher(ui(research_db), None).search("vitamin D fractures nursing home residents"),
    )
    assert "pmid:39100045" not in retracted and retracted[0] == "pmid:39100001"
    trials = search.Searcher(ui(research_db), None).search(
        "vitamin D sleep", {"kinds": ["trial"], "year_from": 2025}
    )["results"]
    assert trials and {r["kind"] for r in trials} == {"trial"}


@pytest.mark.postgres
@pytest.mark.qdrant
def test_question_text_is_stored_nowhere(research_db, qdrant):
    build(research_db, qdrant)
    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=FAKE)
    response = searcher.search(f"{CANARY} ferritin")
    assert CANARY not in str(response)
    points = qdrant.write.request(
        "POST", "/collections/public_literature/points/scroll", {"limit": 256, "with_payload": True}
    )["points"]
    assert CANARY not in str(points)
    with research_db.connect() as conn:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'research'"
            )
        ]
        for table in tables:
            dump = conn.execute(
                f"SELECT coalesce(string_agg(t::text, ''), '') FROM research.{table} t"
            ).fetchone()[0]
            assert CANARY not in dump, table


def test_store_failure_raises_unavailable_without_the_question():
    def broken():
        raise OSError("connection refused for " + CANARY)

    searcher = search.Searcher(broken, None)
    with pytest.raises(search.SearchUnavailable) as excinfo:
        searcher.search(CANARY)
    assert excinfo.value.code == "store-unavailable"
    assert excinfo.value.__cause__ is None and CANARY not in str(excinfo.value)


@pytest.mark.postgres
@pytest.mark.qdrant
def test_production_ranking_matches_the_benchmark_memory_ranking(research_db, qdrant):
    """The benchmark reproduces Qdrant's sparse IDF scores and RRF fusion."""
    ids = build(research_db, qdrant)
    searcher = search.Searcher(ui(research_db), reader(qdrant), embedder=FAKE)
    sparse_only = search.Searcher(ui(research_db), reader(qdrant), embedder=None)
    memory = benchmark.MemoryIndex(benchmark.load_corpus(), FAKE, index.SparseEncoder())
    queries, _ = benchmark.load_queries()
    same_sparse = same_hybrid = near_hybrid = 0
    overlap = possible = 0
    for query in queries:
        ranked = memory.rank(query.q, limit=5)
        sparse_top = keys(ids, sparse_only.search(query.q, limit=5))
        same_sparse += sparse_top[:1] == ranked["sparse"][:1]
        overlap += len(set(sparse_top) & set(ranked["sparse"]))
        possible += len(ranked["sparse"])
        hybrid_top = keys(ids, searcher.search(query.q, limit=1))
        same_hybrid += hybrid_top == ranked["hybrid"][:1]
        near_hybrid += hybrid_top[0] in ranked["hybrid"][:2]
    # Qdrant scores in float32 and breaks exact RRF ties its own way (a record first in one list
    # and second in the other), so the first result may swap with the second on a tie.
    assert same_sparse >= len(queries) - 1
    assert near_hybrid == len(queries) and same_hybrid >= len(queries) - 3
    assert overlap >= 0.9 * possible


# --------------------------------------------------------------------------- no services


@pytest.mark.parametrize(
    ("q", "filters", "limit", "code"),
    [
        ("", None, 20, "q-length"),
        ("   ", None, 20, "q-length"),
        ("x" * 301, None, 20, "q-length"),
        (f"{CANARY}\x00", None, 20, "q-invalid"),
        (42, None, 20, "q-invalid"),
        (CANARY, {"owner": CANARY}, 20, "filters-unknown-key"),
        (CANARY, {"topics": [CANARY]}, 20, "topics-invalid"),
        (CANARY, {"topics": "exam:ferritin"}, 20, "topics-invalid"),
        (CANARY, {"kinds": ["review"]}, 20, "kinds-invalid"),
        (CANARY, {"study_types": ["Meta Analysis"]}, 20, "study-types-invalid"),
        (CANARY, {"year_from": 2026, "year_to": 2020}, 20, "year-invalid"),
        (CANARY, {"year_from": "2020"}, 20, "year-invalid"),
        (CANARY, None, 0, "limit-invalid"),
        (CANARY, None, 51, "limit-invalid"),
    ],
)
def test_input_validation_never_quotes_the_question(q, filters, limit, code):
    searcher = search.Searcher(lambda: None, None)
    with pytest.raises(search.SearchError) as excinfo:
        searcher.search(q, filters, limit=limit)
    assert excinfo.value.code == code and CANARY not in str(excinfo.value)


def test_language_detection_and_expansion():
    assert search.detect_language("vitamina D e quedas em idosos") == "por"
    assert search.detect_language("ácido úrico y refrescos azucarados") == "spa"
    assert search.detect_language("ferritin") == "eng"
    assert search.detect_language("função renal") == "por"
    assert search.expansion_terms("colesterol LDL e dieta") == ["LDL cholesterol"]
    assert "HbA1c" in search.expansion_terms("hemoglobina glicada")
    assert search.expansion_terms("sono e cafeína") == []


def test_tsquery_text_is_an_or_of_plain_words():
    plan = search.QueryPlan("Ferritina & baixa | !atletas (em) 'x'", "por", ("Ferritin",), {})
    assert search.tsquery_text(plan) == "ferritina | baixa | atletas | ferritin"


def test_benchmark_metrics_and_verdict():
    assert benchmark.score(["a", "b", "c"], ["b"]) == {
        "recall_at_5": 1.0,
        "ndcg_at_10": pytest.approx(0.6309, abs=1e-4),
        "mrr_at_10": 0.5,
    }
    assert benchmark.score(["x"] * 3, ["b", "c"])["recall_at_5"] == 0.0
    assert benchmark.rrf([["a", "b"], ["b", "c"]]) == ["b", "a", "c"]
    report = {mode: {"status": "ran", "excluded_returned": 0,
                     "metrics": {g: {"recall_at_5": 1.0, "ndcg_at_10": 1.0, "mrr_at_10": 1.0}
                                 for g in ("all", "eng", "por", "cross_language")}}
              for mode in benchmark.MODES}  # fmt: skip
    assert benchmark.verdict(report) == (True, [])
    report["hybrid"]["metrics"]["por"]["mrr_at_10"] = 0.5
    report["dense"]["excluded_returned"] = 1
    assert benchmark.verdict(report) == (
        False,
        ["dense:excluded-record-returned", "hybrid:por:mrr_at_10"],
    )


def test_benchmark_runs_sparse_only_without_the_model():
    report = benchmark.run(None)
    assert report["dense"] == {"status": "not-run"} and report["hybrid"] == {"status": "not-run"}
    assert report["sparse"]["excluded_returned"] == 0
    assert report["corpus"] == {
        "records": 50,
        "searchable": 48,
        "chunks": 50,
        "languages": ["eng", "por", "spa"],
    }
    assert report["passed"] is False and report["failures"] == ["hybrid:not-run"]
