"""RESEARCH-10: the Qdrant index for public research chunks (RESEARCH_LAYER §5.3).

Run with ``--postgres --qdrant``: a disposable PostgreSQL with the research migrations and a
disposable Qdrant of the pinned image. Every record is the synthetic benchmark corpus; the dense
model is a deterministic word-hashing fake and the hosted path uses a fake transport, so no
model is loaded and nothing leaves the PC. The parity-gate tests need neither service.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from api.research import benchmark, chunking, embedding, index, model_client, normalise, spend

JOB, UI = "phi_research_job", "phi_research_ui"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
EMBED = spend.DEFAULT_MODELS["embed_bulk"]
CANARY_KEY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
services = [pytest.mark.postgres, pytest.mark.qdrant]


# --------------------------------------------------------------------------- helpers


def hashed(texts: list[str]) -> np.ndarray:
    """Deterministic bag-of-words vectors (the e5 prefixes are ignored)."""
    out = np.zeros((len(texts), embedding.DIMENSION))
    for row, text in enumerate(texts):
        for word in re.findall(r"\w+", index.fold(text)):
            if word in {"query", "passage"}:
                continue
            slot = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
            out[row, slot % (embedding.DIMENSION - 1)] += 1.0
        out[row, embedding.DIMENSION - 1] = 0.01
    return out


FAKE = embedding.E5Embedder(hashed)


def item_row(item: normalise.Item, item_id: uuid.UUID) -> dict:
    return {
        "item_id": item_id, "canonical_key": item.canonical_key, "source_id": item.source_id,
        "kind": item.kind, "pmid": item.pmid, "doi": item.doi, "nct_id": item.nct_id,
        "preprint_server": item.preprint_server, "title": item.title, "journal": item.journal,
        "language": item.language, "published_date": item.published_date,
        "study_type": list(item.study_type), "population_tag": item.population_tag,
        "status": item.status, "rights_class": item.rights_class,
        "record_revision": item.record_revision,
        "content_sha256": normalise.content_sha256(item), "first_seen_at": NOW,
        "last_seen_at": NOW,
    }  # fmt: skip


def insert(conn, table: str, row: dict) -> None:
    columns = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    conn.execute(f"INSERT INTO research.{table} ({columns}) VALUES ({marks})", list(row.values()))


def insert_chunk(conn, item_id: uuid.UUID, chunk: chunking.Chunk) -> None:
    insert(conn, "chunk", {
        "chunk_id": chunking.chunk_id(item_id, chunk.ordinal), "item_id": item_id,
        "ordinal": chunk.ordinal, "locator": chunk.locator, "body": chunk.body,
        "language": chunk.language, "token_count": chunk.token_count,
        "body_sha256": chunk.body_sha256, "chunking_version": chunk.chunking_version,
    })  # fmt: skip


def seed(db) -> dict[str, uuid.UUID]:
    """The benchmark corpus as the job would store it: items, topics and `c1` chunks."""
    docs = benchmark.load_corpus()
    ids = {}
    with db.connect(JOB) as conn:
        for source, host in (
            ("pubmed", "eutils.ncbi.nlm.nih.gov"),
            ("biorxiv", "api.biorxiv.org"),
            ("ctgov", "clinicaltrials.gov"),
        ):
            insert(
                conn,
                "source",
                {
                    "source_id": source,
                    "host": host,
                    "terms_url": "https://example.org/terms",
                    "attribution": "Synthetic",
                    "rights_reviewed_on": NOW.date(),
                },
            )
        for topic in sorted({t for doc in docs for t in doc.topics}):
            group = topic.split(":")[0]
            insert(
                conn,
                "topic",
                {
                    "topic_key": topic,
                    "label": "Synthetic topic",
                    "group_key": group,
                    "origin": "catalogue" if group == "exam" else "vocabulary",
                    "query_version": "rb1",
                },
            )
        run_id = conn.execute(
            "INSERT INTO research.fetch_run (started_at) VALUES (%s) RETURNING run_id", (NOW,)
        ).fetchone()[0]
        for doc in docs:
            item = benchmark.to_item(doc)
            item_id = uuid.uuid5(uuid.NAMESPACE_URL, f"rb1/{doc.key}")
            ids[doc.key] = item_id
            insert(conn, "item", item_row(item, item_id))
            for topic in sorted(item.topics):
                insert(
                    conn,
                    "item_topic",
                    {"item_id": item_id, "topic_key": topic, "first_run_id": run_id},
                )
            for chunk in chunking.chunk_item(item, benchmark.word_counter):
                insert_chunk(conn, item_id, chunk)
    return ids


def job(db):
    return lambda: db.connect(JOB, autocommit=False)


def wipe(client: index.QdrantClient) -> None:
    for entry in client.request("GET", "/aliases")["aliases"]:
        client.request(
            "POST",
            "/collections/aliases",
            {"actions": [{"delete_alias": {"alias_name": entry["alias_name"]}}]},
        )
    for name in index.list_collections(client):
        client.request("DELETE", f"/collections/{name}")


@pytest.fixture
def qdrant(qdrant_server):
    yield from qdrant_clients(qdrant_server)


def qdrant_clients(qdrant_server):
    """Write and read-only clients on an emptied instance; emptied again afterwards."""
    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    read = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.read_key))
    wipe(write)
    yield SimpleNamespace(
        write=write, read=read, url=qdrant_server.url, read_key=qdrant_server.read_key
    )
    wipe(write)


def count(client, build: str, flt: dict | None = None) -> int:
    body = {"exact": True, **({"filter": flt} if flt else {})}
    return client.request("POST", f"/collections/{build}/points/count", body)["count"]


def scroll(client, build: str) -> list[dict]:
    points, offset = [], None
    while True:
        body = {"limit": 256, "with_payload": True, "with_vector": False}
        if offset is not None:
            body["offset"] = offset
        page = client.request("POST", f"/collections/{build}/points/scroll", body)
        points += page["points"]
        offset = page.get("next_page_offset")
        if offset is None:
            return points


def searchable_chunks(db) -> int:
    with db.connect(JOB) as conn:
        return conn.execute(
            "SELECT count(*) FROM research.chunk c JOIN research.item i USING (item_id)"
            " WHERE i.status IN ('active', 'corrected', 'concern')"
        ).fetchone()[0]


# ---- hosted path


def price_table(now=NOW) -> spend.PriceTable:
    embed_price = {"prompt": "0.00000001", "completion": "0"}
    return spend.build_price_table(
        {"data": []},
        {"data": [{"id": EMBED, "canonical_slug": f"{EMBED}-20251117", "pricing": embed_price}]},
        {"data": [{"model_id": EMBED, "provider_name": "DeepInfra", "tag": "deepinfra/fp32",
                   "pricing": embed_price, "supported_parameters": [],
                   "safety_retention": False}]},
        [EMBED], now=now,
    )  # fmt: skip


class FakeTransport:
    def __init__(self, vectors=hashed, provider="DeepInfra"):
        self.requests = []
        self.vectors = vectors
        self.provider = provider

    def __call__(self, request):
        self.requests.append(request)
        inputs = json.loads(request.body)["input"]
        data = [{"object": "embedding", "index": i, "embedding": v.tolist()}
                for i, v in enumerate(self.vectors(inputs))]  # fmt: skip
        body = {"object": "list", "model": EMBED, "provider": self.provider, "data": data,
                "usage": {"prompt_tokens": 9 * len(inputs), "total_tokens": 9 * len(inputs),
                          "cost": 0.000001}}  # fmt: skip
        return model_client.HttpResponse(
            200, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )


def parity_report(**changes) -> dict:
    report = {
        "checked_at": NOW.isoformat(), "model": EMBED,
        "served_models": [f"{EMBED}-20251117"], "providers": ["DeepInfra"],
        "local_repository": embedding.HF_REPOSITORY, "local_revision": embedding.HF_REVISION,
        "prefix": "passage:", "normalisation": "l2-both-sides", "hosted_raw_norm_median": 1.0,
        "corpus_sha256": "0" * 64, "requests": 4, "cost_usd": "0.000060",
        "thresholds": {"cosine_median_min": 0.995, "cosine_min": 0.98, "top_k_same_set": 10},
        "passages": 200, "questions": 30, "cosine_median": 1.0, "cosine_min": 0.999999,
        "cosine_p05": 1.0, "below_min": 0, "top_k": 10, "top_k_same_set": 30,
        "top_k_same_order": 30, "passed": True,
    }  # fmt: skip
    report.update(changes)
    return report


def write_parity(home: Path, report: dict) -> None:
    (home / "ai").mkdir(parents=True, exist_ok=True)
    (home / "ai" / "parity-result.json").write_text(json.dumps(report), "utf-8")


def hosted_embedder(tmp_path, *, transport=None, records=(), caps=None, spot_check=FAKE):
    write_parity(tmp_path, parity_report())
    gate = index.load_parity_gate(tmp_path)
    ledger = spend.MemoryLedger(records)
    guard = spend.SpendGuard(ledger, caps, now=lambda: NOW)
    transport = transport or FakeTransport()
    client = model_client.ModelClient(
        model_client.ApiKey(CANARY_KEY), price_table(), guard, transport=transport,
        clock=lambda: 0.0, sleep=lambda _: None, now=lambda: NOW,
    )  # fmt: skip
    hosted = index.HostedBulkEmbedder(client, gate, spot_check=spot_check, now=lambda: NOW)
    return hosted, transport, ledger


# --------------------------------------------------------------------------- parity gate


def test_parity_gate_accepts_a_passed_result(tmp_path):
    write_parity(tmp_path, parity_report())
    gate = index.load_parity_gate(tmp_path)
    assert gate.model == EMBED and gate.providers == {"DeepInfra"}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"passed": False}, "parity-not-passed"),
        ({"passed": "true"}, "parity-not-passed"),
        ({"model": "baai/bge-m3"}, "parity-model-mismatch"),
        ({"local_revision": "0" * 40}, "parity-local-revision-mismatch"),
        ({"prefix": "query:"}, "parity-prefix-mismatch"),
        ({"normalisation": "none"}, "parity-normalisation-mismatch"),
        (
            {"thresholds": {"cosine_median_min": 0.9, "cosine_min": 0.9, "top_k_same_set": 10}},
            "parity-thresholds-mismatch",
        ),
        ({"cosine_median": 0.99}, "parity-metrics-below-threshold"),
        ({"cosine_min": 0.97}, "parity-metrics-below-threshold"),
        ({"top_k_same_set": 29}, "parity-metrics-below-threshold"),
        ({"passages": 20}, "parity-metrics-below-threshold"),
        ({"cosine_median": "NaN"}, "parity-metrics-below-threshold"),
        ({"providers": []}, "parity-invalid"),
    ],
)
def test_parity_gate_refuses_anything_but_a_genuine_pass(tmp_path, changes, code):
    write_parity(tmp_path, parity_report(**changes))
    with pytest.raises(index.ParityGateError) as excinfo:
        index.load_parity_gate(tmp_path)
    assert excinfo.value.code == code


def test_parity_gate_missing_or_damaged_file(tmp_path):
    with pytest.raises(index.ParityGateError, match="parity-missing"):
        index.load_parity_gate(tmp_path)
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "parity-result.json").write_text("{not json", "utf-8")
    with pytest.raises(index.ParityGateError, match="parity-invalid"):
        index.load_parity_gate(tmp_path)


def test_hosted_embedder_sends_through_model_client_with_the_provider_block(tmp_path):
    hosted, transport, ledger = hosted_embedder(tmp_path)
    vectors = hosted.embed_passages(["Synthetic public passage one.", "Passage two."])
    assert vectors.shape == (2, embedding.DIMENSION)
    body = json.loads(transport.requests[0].body)
    assert body["provider"] == dict(model_client.PROVIDER_POLICY)
    assert body["model"] == EMBED and "models" not in body
    assert body["input"][0].startswith("passage: ")
    assert "Referer" not in transport.requests[0].headers
    assert [(r.feature, r.model, r.item_count) for r in ledger.records] == [
        ("embed_bulk", EMBED, 2)
    ]


def test_hosted_embedder_counts_ask_ai_spend_toward_the_monthly_total(tmp_path):
    ask = spend.ModelRequestRecord(
        at=NOW, feature="answer", model="anthropic/claude-sonnet-5.5", outcome="ok",
        includes_owner_question=True, question_chars=40, cost_usd=Decimal("20.00"),
    )  # fmt: skip
    hosted, transport, _ = hosted_embedder(tmp_path, records=[ask])
    with pytest.raises(index.HostedEmbedError, match="monthly-total-cap"):
        hosted.embed_passages(["Synthetic passage."])
    assert transport.requests == []


def test_hosted_embedder_stops_on_drift_and_on_an_unchecked_provider(tmp_path):
    rng = np.random.default_rng(7)
    drift = FakeTransport(vectors=lambda inputs: rng.normal(size=(len(inputs), 1024)))
    hosted, _, _ = hosted_embedder(tmp_path, transport=drift)
    with pytest.raises(index.HostedEmbedError, match="hosted-drift"):
        hosted.embed_passages(["Synthetic passage."])
    other = FakeTransport(provider="Parasail")
    hosted, _, _ = hosted_embedder(tmp_path, transport=other)
    # Parasail is not in the price table's ZDR list, so model_client refuses the reply.
    with pytest.raises(index.HostedEmbedError, match="hosted:provider-not-compliant"):
        hosted.embed_passages(["Synthetic passage."])


def test_payload_allowlist_refuses_extra_keys_and_private_values():
    row = index.ChunkRow(
        chunk_id=uuid.uuid4(), item_id=uuid.uuid4(), ordinal=0, locator="title+abstract",
        body="x", language="eng", body_sha256=b"\x01" * 32, chunking_version="c1",
        canonical_key="pmid:39100001", record_revision="rb1", kind="article", status="active",
        study_type=("meta_analysis",), published_date=None, topics=("exam:ferritin",),
    )  # fmt: skip
    payload = index.build_payload(row, indexed_at=NOW, registry_version="c1")
    assert set(payload) <= index.PAYLOAD_KEYS and "body" not in payload
    for extra in ({"owner_mark": "saved"}, {"question": "x"}, {"summary": "x"}):
        with pytest.raises(index.IndexBuildError, match="payload-key-not-allowed"):
            index.validate_payload({**payload, **extra})
    with pytest.raises(index.IndexBuildError, match="payload-not-public"):
        index.validate_payload({**payload, "visibility": "private"})
    with pytest.raises(index.IndexBuildError, match="payload-status-invalid"):
        index.validate_payload({**payload, "status": "retracted"})


def test_qdrant_client_accepts_only_literal_loopback_urls():
    for url in (
        "http://localhost:6333",
        "https://127.0.0.1:6333",
        "http://10.0.0.2:6333",
        "http://127.0.0.1",
        "http://127.0.0.1:6333/x",
        "http://127.0.0.1:6333?a=1",
    ):
        with pytest.raises(index.QdrantError, match="url-invalid"):
            index.QdrantClient(url, None)
    assert "redacted" in repr(index.QdrantKey("k" * 32))


# --------------------------------------------------------------------------- Qdrant and store


@pytest.mark.qdrant
def test_collection_schema_and_payload_indexes(qdrant):
    assert index.ensure_collection(qdrant.write) is True
    info = qdrant.write.request("GET", f"/collections/{index.COLLECTION}")
    params = info["config"]["params"]
    assert set(params["vectors"]) == {"dense"} and set(params["sparse_vectors"]) == {"sparse"}
    assert (params["vectors"]["dense"]["size"], params["vectors"]["dense"]["distance"]) == (
        1024,
        "Cosine",
    )
    assert params["sparse_vectors"]["sparse"]["modifier"].lower() == "idf"
    schema = {name: entry["data_type"] for name, entry in info["payload_schema"].items()}
    assert schema == index.PAYLOAD_INDEXES
    assert index.ensure_collection(qdrant.write) is False
    qdrant.write.request(
        "PUT",
        "/collections/public_literature__me5l1024__v9",
        {"vectors": {"dense": {"size": 8, "distance": "Cosine"}}},
    )
    with pytest.raises(index.QdrantError, match="collection-config-mismatch"):
        index.ensure_collection(qdrant.write, "public_literature__me5l1024__v9")
    with pytest.raises(index.IndexBuildError, match="build-name-invalid"):
        index.ensure_collection(qdrant.write, "public_other")


@pytest.mark.qdrant
def test_separation_check_refuses_a_non_public_collection(qdrant):
    index.ensure_collection(qdrant.write)
    qdrant.write.request(
        "PUT", "/collections/private_notes", {"vectors": {"size": 4, "distance": "Cosine"}}
    )
    with pytest.raises(index.QdrantError, match="non-public-collection-present"):
        index.check_separation(qdrant.write)


@pytest.mark.qdrant
def test_read_only_key_cannot_write(qdrant):
    index.ensure_collection(qdrant.write)
    with pytest.raises(index.QdrantError) as excinfo:
        qdrant.read.request(
            "PUT", "/collections/public_literature__me5l1024__v3", index.collection_config()
        )
    assert excinfo.value.code == "forbidden"
    assert index.list_collections(qdrant.read) == [index.COLLECTION]


@pytest.mark.postgres
@pytest.mark.qdrant
def test_incremental_index_writes_allowlisted_public_points(research_db, qdrant):
    ids = seed(research_db)
    indexer = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW)
    report = indexer.run()
    assert (report.outcome, report.build, report.alias_switched) == ("done", index.COLLECTION, True)
    assert index.alias_target(qdrant.write) == index.COLLECTION
    expected = searchable_chunks(research_db)
    assert report.counts["chunks_written"] == expected == 48
    assert count(qdrant.write, index.COLLECTION) == expected
    points = scroll(qdrant.write, index.COLLECTION)
    for point in points:
        payload = point["payload"]
        assert set(payload) <= index.PAYLOAD_KEYS
        assert payload["visibility"] == "public" and payload["status"] in index.SEARCHABLE_STATUSES
    cited = {p["payload"]["citation_id"] for p in points}
    assert str(ids["pmid:39100045"]) not in cited  # retracted: never indexed
    assert str(ids["ppr:medrxiv:10.1101/2026.05.03.26300003"]) not in cited  # withdrawn
    by_citation = {p["payload"]["citation_id"]: p["payload"] for p in points}
    sample = by_citation[str(ids["pmid:39100006"])]
    assert sample["topics"] == ["exam:ferritin", "exam:haemoglobin"]
    assert sample["source_id"] == "pmid:39100006" and sample["source_type"] == "article"
    assert sample["published_year"] == 2025 and sample["language"] == "por"
    assert sample["embedding_model"] == embedding.MODEL_NAME
    assert sample["dimensions"] == 1024
    with research_db.connect(JOB) as conn:
        pending = conn.execute(
            "SELECT count(*) FROM research.chunk WHERE indexed_build IS NULL"
        ).fetchone()[0]
        run = conn.execute(
            "SELECT build, mode, outcome, embedding_model, embedding_revision, dimensions,"
            " chunking_version, alias_switched, counts FROM research.index_run"
        ).fetchall()
    assert pending == 2  # the retracted and the withdrawn record
    assert run == [
        (
            index.COLLECTION,
            "incremental",
            "done",
            embedding.MODEL_NAME,
            embedding.HF_REVISION,
            1024,
            "c1",
            True,
            run[0][8],
        )
    ]
    assert run[0][8]["dense_local"] == 48 and run[0][8]["sparse_version"] == index.SPARSE_VERSION

    again = indexer.run()
    assert (again.outcome, again.counts["chunks_written"]) == ("done", 0)
    assert count(qdrant.write, index.COLLECTION) == expected


@pytest.mark.postgres
@pytest.mark.qdrant
def test_retraction_and_rechunking_remove_points(research_db, qdrant):
    ids = seed(research_db)
    indexer = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: NOW)
    indexer.run()
    retracted, rechunked = ids["pmid:39100004"], ids["pmid:39100010"]
    with research_db.connect(JOB) as conn:
        conn.execute(
            "UPDATE research.item SET status = 'retracted' WHERE item_id = %s", (retracted,)
        )
        # A second chunk is added and indexed, then the item is re-chunked to one new body.
        insert_chunk(
            conn,
            rechunked,
            chunking.Chunk(1, "abstract:w1", "Synthetic extra window.", "eng", 4, b"\x02" * 32),
        )
    second = indexer.run()
    assert second.counts["items_removed"] == 1
    flt = {"must": [{"key": "citation_id", "match": {"value": str(rechunked)}}]}
    assert count(qdrant.write, index.COLLECTION, flt) == 2
    with research_db.connect(JOB) as conn:
        conn.execute("DELETE FROM research.chunk WHERE item_id = %s AND ordinal = 1", (rechunked,))
        conn.execute(
            "UPDATE research.chunk SET body = 'Synthetic replaced body.',"
            " body_sha256 = %s, indexed_build = NULL WHERE item_id = %s",
            (b"\x03" * 32, rechunked),
        )
    report = indexer.run()
    assert report.outcome == "done" and report.counts["chunks_written"] == 1
    gone = {"must": [{"key": "citation_id", "match": {"value": str(retracted)}}]}
    assert count(qdrant.write, index.COLLECTION, gone) == 0
    assert count(qdrant.write, index.COLLECTION, flt) == 1
    with research_db.connect(JOB) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM research.chunk WHERE item_id = %s"
                " AND indexed_build IS NOT NULL",
                (retracted,),
            ).fetchone()[0]
            == 0
        )


@pytest.mark.postgres
@pytest.mark.qdrant
def test_status_and_topic_changes_refresh_payloads(research_db, qdrant):
    ids = seed(research_db)
    clock = {"now": NOW}
    indexer = index.Indexer(job(research_db), qdrant.write, local=FAKE, now=lambda: clock["now"])
    indexer.run()
    target = ids["pmid:39100012"]
    later = NOW.replace(hour=13)
    with research_db.connect(JOB) as conn:
        conn.execute(
            "UPDATE research.item SET status = 'concern', last_seen_at = %s WHERE item_id = %s",
            (later, target),
        )
        conn.execute(
            "INSERT INTO research.item_topic (item_id, topic_key, first_run_id)"
            " SELECT %s, 'exam:ldl', min(run_id) FROM research.fetch_run",
            (target,),
        )
    clock["now"] = later.replace(minute=5)
    report = indexer.run()
    assert report.counts["items_payload_refreshed"] == 1
    flt = {"must": [{"key": "citation_id", "match": {"value": str(target)}}]}
    payload = qdrant.write.request(
        "POST",
        f"/collections/{index.COLLECTION}/points/scroll",
        {"filter": flt, "limit": 4, "with_payload": True},
    )["points"][0]["payload"]
    assert payload["status"] == "concern" and payload["topics"] == ["exam:ldl", "exam:tsh"]


@pytest.mark.postgres
@pytest.mark.qdrant
def test_hosted_full_build_then_rebuild_reuses_vectors(research_db, qdrant, tmp_path):
    seed(research_db)
    hosted, transport, ledger = hosted_embedder(tmp_path)
    first = index.Indexer(
        job(research_db), qdrant.write, local=FAKE, hosted=hosted, now=lambda: NOW
    ).run(mode="full", build=index.COLLECTION)
    assert first.outcome == "done" and first.alias_switched
    assert first.counts["dense_hosted"] == 48 and first.counts["dense_local"] == 0
    assert first.counts["hosted_requests"] == len(transport.requests) == 1
    assert first.counts["hosted_models"] == [EMBED]
    assert first.counts["hosted_providers"] == ["DeepInfra"]
    assert first.counts["parity_checked_at"] == NOW.isoformat()
    for request in transport.requests:
        body = json.loads(request.body)
        assert body["provider"] == dict(model_client.PROVIDER_POLICY) and body["model"] == EMBED
    assert {r.feature for r in ledger.records} == {"embed_bulk"}

    second_hosted, second_transport, _ = hosted_embedder(tmp_path / "again")
    v2 = "public_literature__me5l1024__v2"
    second = index.Indexer(
        job(research_db), qdrant.write, local=FAKE, hosted=second_hosted, now=lambda: NOW
    ).run(mode="full", build=v2)
    assert second.outcome == "done" and second.counts["dense_reused"] == 48
    assert second_transport.requests == []
    assert index.alias_target(qdrant.write) == v2
    assert second.counts["previous_build"] == index.COLLECTION
    assert set(index.list_collections(qdrant.write)) == {index.COLLECTION, v2}
    with pytest.raises(index.IndexBuildError, match="full-build-is-live"):
        index.Indexer(job(research_db), qdrant.write, local=FAKE).run(mode="full", build=v2)


@pytest.mark.postgres
@pytest.mark.qdrant
def test_hosted_path_without_parity_or_over_the_cap_never_sends(research_db, qdrant, tmp_path):
    seed(research_db)
    with pytest.raises(index.ParityGateError, match="parity-missing"):
        index.load_parity_gate(tmp_path / "no-parity")
    ask = spend.ModelRequestRecord(
        at=NOW, feature="answer", model="anthropic/claude-sonnet-5.5", outcome="ok",
        includes_owner_question=True, question_chars=40, cost_usd=Decimal("19.999999"),
    )  # fmt: skip
    hosted, transport, _ = hosted_embedder(tmp_path, records=[ask])
    refused = index.Indexer(
        job(research_db), qdrant.write, local=None, hosted=hosted, now=lambda: NOW
    ).run(mode="full", build=index.COLLECTION)
    assert refused.outcome == "failed" and transport.requests == []
    assert "hosted-refused:monthly-total-cap" in refused.error_codes
    assert index.alias_target(qdrant.write) is None

    hosted, transport, _ = hosted_embedder(tmp_path, records=[ask])
    fallback = index.Indexer(
        job(research_db),
        qdrant.write,
        local=FAKE,
        hosted=hosted,
        fallback_local=True,
        now=lambda: NOW,
    ).run(mode="full", build=index.COLLECTION)
    assert transport.requests == [] and fallback.counts["dense_local"] == 48
    assert fallback.alias_switched and fallback.outcome == "partial"


@pytest.mark.postgres
@pytest.mark.qdrant
def test_hosted_daily_cap_stops_midway_and_leaves_the_rest_for_the_next_run(
    research_db, qdrant, tmp_path
):
    seed(research_db)
    rng = np.random.default_rng(3)
    drift = FakeTransport(vectors=lambda inputs: rng.normal(size=(len(inputs), 1024)))
    hosted, transport, _ = hosted_embedder(tmp_path, transport=drift)
    report = index.Indexer(
        job(research_db), qdrant.write, local=None, hosted=hosted, now=lambda: NOW, batch=16
    ).run()
    assert report.outcome == "partial" and len(transport.requests) == 1
    assert "hosted-stopped:hosted-drift" in report.error_codes
    assert report.counts["chunks_written"] == 0
    with research_db.connect(JOB) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM research.chunk WHERE indexed_build IS NOT NULL"
            ).fetchone()[0]
            == 0
        )

    caps = spend.Caps(daily_usd=Decimal("0.000001"))
    hosted, transport, _ = hosted_embedder(tmp_path, caps=caps)
    capped = index.Indexer(
        job(research_db),
        qdrant.write,
        local=FAKE,
        hosted=hosted,
        fallback_local=True,
        now=lambda: NOW,
        batch=16,
    ).run()
    assert transport.requests == []
    assert "hosted-stopped:cap-reached:daily-cap" in capped.error_codes
    assert capped.counts["dense_local"] == 48 and capped.outcome == "partial"
