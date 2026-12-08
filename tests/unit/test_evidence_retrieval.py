from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from api.evidence import CHUNKS, CORPUS_ID, REGISTRY_VERSION
from api.evidence_retrieval import (
    LocalJsonClient,
    LocalServiceError,
    PublicCorpus,
    QdrantBenchmark,
    reciprocal_rank_fusion,
    run_benchmark,
)


def test_offline_scores_and_order_are_independent_of_qdrant():
    report = run_benchmark()
    assert report["qdrant"]["status"] == "not-run"
    assert report["offline"]["answerable_cases"] == 6
    assert report["offline"]["mean_metrics"]["sparse"]["recall_at_k"] == pytest.approx(5 / 6)
    for method in ("dense", "fusion", "rerank"):
        assert report["offline"]["mean_metrics"][method]["ndcg_at_k"] == 1.0
    assert reciprocal_rank_fusion(["a", "b"], ["b", "c"]) == ["b", "a", "c"]
    assert PublicCorpus().rank("zzz") == {
        method: [] for method in ("sparse", "dense", "fusion", "rerank")
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:6333",
        "http://192.0.2.1:6333",
        "https://127.0.0.1:6333",
        "http://127.0.0.1:6333/path",
        "http://user@127.0.0.1:6333",
        "http://127.0.0.1:6333?",
        "http://127.0.0.1",
    ],
)
def test_loopback_only_client_rejects_unapproved_origins(url):
    with pytest.raises(ValueError):
        LocalJsonClient(url)


def test_loopback_http_does_not_follow_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:12345")
    seen = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.end_headers()

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = LocalJsonClient(f"http://127.0.0.1:{server.server_port}")
            with pytest.raises(LocalServiceError, match="HTTP 302"):
                client.request("GET", "/start")
        finally:
            server.shutdown()
            worker.join()
    assert seen == ["/start"]


def test_qdrant_requests_use_public_filters_and_fresh_collection(monkeypatch):
    requests = []
    points = []

    def request(_client, method, path, body=None):
        requests.append((method, path, body))
        if path.endswith("/points?wait=true"):
            points.extend(body["points"])
        if path.endswith("/points/query"):
            assert body["with_payload"] is True
            assert body["filter"] == {
                "must": [
                    {"key": "corpus_id", "match": {"value": CORPUS_ID}},
                    {"key": "registry_version", "match": {"value": REGISTRY_VERSION}},
                    {"key": "visibility", "match": {"value": "public"}},
                ]
            }
            for prefetch in body.get("prefetch", []):
                assert prefetch["filter"] == body["filter"]
            return {
                "result": {
                    "points": [
                        {"id": point["id"], "payload": point["payload"], "score": 1.0}
                        for point in points
                    ]
                }
            }
        return {"result": True}

    monkeypatch.setattr(LocalJsonClient, "request", request)
    report = run_benchmark("http://127.0.0.1:6333", collection="test_evidence")
    assert report["qdrant"]["status"] == "ran"
    assert len(points) == len(CHUNKS)
    assert all("excerpt" not in point["payload"] for point in points)
    assert any(body and body.get("query") == {"fusion": "rrf"} for _, _, body in requests)
    first_method, scratch_path, _ = requests[0]
    assert first_method == "PUT" and scratch_path.startswith("/collections/test_evidence_")
    assert requests[-1] == ("DELETE", scratch_path, None)


def test_qdrant_rejects_unknown_points():
    class UnexpectedPointClient:
        def request(self, *_args):
            return {"result": {"points": [{"id": "outside-fixture", "score": 1.0}]}}

    benchmark = QdrantBenchmark(UnexpectedPointClient(), PublicCorpus(), None)
    with pytest.raises(LocalServiceError, match="unexpected corpus point"):
        benchmark.rank("reference load")
