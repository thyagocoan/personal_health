"""Deterministic public evidence benchmark with an optional local Qdrant round trip."""

import argparse
import json
import math
import re
from collections import Counter
from http.client import HTTPConnection, HTTPException
from statistics import mean
from time import perf_counter
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from .evidence import BENCHMARK_CASES, CHUNKS, CORPUS_ID, REGISTRY_VERSION, Chunk, registry_manifest

RANKER_VERSION = "1.0.0"
TOP_K = 3
MAX_RESPONSE_BYTES = 512 * 1024
STOPWORDS = frozenset(
    {"a", "how", "the", "was", "what", "which", "is", "an", "to", "of", "for", "and", "by", "did"}
)
# Fixed semantic groups provide a small, interpretable local dense baseline.
CONCEPT_ALIASES = {
    "capture": "acquisition",
    "frequency": "sampling",
    "heavy": "mass",
    "long": "duration",
    "miss": "missing",
    "omits": "missing",
    "sample": "frame",
    "serving": "portion",
    "timestamp": "clock",
}


class LocalServiceError(RuntimeError):
    """A local benchmark service failed without exposing request or response content."""


class LocalJsonClient:
    """Access a configured literal loopback address without DNS, proxies or redirects."""

    def __init__(self, base_url: str, timeout_seconds: float = 5):
        try:
            parsed = urlsplit(base_url)
            host, port = parsed.hostname, parsed.port
        except ValueError as error:
            raise ValueError("invalid local service URL") from error
        if (
            parsed.scheme != "http"
            or host not in {"127.0.0.1", "::1"}
            or port is None
            or not 1 <= port <= 65535
            or parsed.netloc not in {f"127.0.0.1:{port}", f"[::1]:{port}"}
            or parsed.path not in {"", "/"}
            or "?" in base_url
            or "#" in base_url
            or any(character.isspace() for character in base_url)
            or not 0 < timeout_seconds <= 120
        ):
            raise ValueError("use an HTTP loopback IP, explicit port and bounded timeout")
        self.host = host
        self.port = port
        self.timeout = timeout_seconds

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        payload = None if body is None else json.dumps(body, allow_nan=False).encode("utf-8")
        try:
            connection.request(
                method, path, body=payload, headers={"Content-Type": "application/json"}
            )
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise LocalServiceError(f"local service returned HTTP {response.status}")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise LocalServiceError("local service response exceeded size limit")
            result = json.loads(raw)
        except (HTTPException, OSError, ValueError) as error:
            raise LocalServiceError("local service response unavailable or invalid") from error
        finally:
            connection.close()
        if not isinstance(result, dict):
            raise LocalServiceError("local service returned an unexpected response")
        return result


def _terms(text: str, *, concepts: bool = False) -> Counter:
    words = re.findall(r"[a-z0-9]+", text.lower())
    terms = (word for word in words if word not in STOPWORDS)
    return Counter(CONCEPT_ALIASES.get(word, word) if concepts else word for word in terms)


class PublicCorpus:
    """Vectorize only the packaged public corpus, with a stable sorted vocabulary."""

    def __init__(self, chunks: tuple[Chunk, ...] = CHUNKS):
        self.chunks = {chunk.citation_id: chunk for chunk in chunks}
        texts = {cid: f"{chunk.title}\n{chunk.excerpt}" for cid, chunk in self.chunks.items()}
        sparse_bags = {cid: _terms(text) for cid, text in texts.items()}
        dense_bags = {cid: _terms(text, concepts=True) for cid, text in texts.items()}
        frequency = Counter(term for bag in sparse_bags.values() for term in bag)
        self.sparse_terms = {term: index for index, term in enumerate(sorted(frequency))}
        self.idf = {
            term: 1 + math.log((1 + len(texts)) / (1 + count)) for term, count in frequency.items()
        }
        self.dense_terms = sorted({term for bag in dense_bags.values() for term in bag})
        self.sparse_vectors = {
            cid: self.sparse(bag, weighted=True) for cid, bag in sparse_bags.items()
        }
        self.dense_vectors = {cid: self.dense(bag) for cid, bag in dense_bags.items()}

    def sparse(self, bag: Counter, *, weighted: bool = False) -> dict[int, float]:
        return {
            self.sparse_terms[term]: count * (self.idf[term] if weighted else 1.0)
            for term, count in bag.items()
            if term in self.sparse_terms
        }

    def dense(self, bag: Counter) -> list[float]:
        values = [float(bag[term] > 0) for term in self.dense_terms]
        norm = math.sqrt(sum(values))
        return [value / norm for value in values] if norm else values

    def rerank(self, question: str, candidates: list[str]) -> list[str]:
        query = set(_terms(question, concepts=True))

        def score(cid: str) -> tuple[int, int]:
            chunk = self.chunks[cid]
            title = set(_terms(chunk.title, concepts=True))
            text = set(_terms(chunk.excerpt, concepts=True))
            return len(query & title), len(query & text)

        return sorted(candidates, key=score, reverse=True)

    def rank(self, question: str) -> dict[str, list[str]]:
        sparse = self.sparse(_terms(question))
        dense = self.dense(_terms(question, concepts=True))
        sparse_order = _rank_scores(
            {
                cid: sum(weight * vector.get(index, 0.0) for index, weight in sparse.items())
                for cid, vector in self.sparse_vectors.items()
            }
        )
        dense_order = _rank_scores(
            {
                cid: sum(left * right for left, right in zip(dense, vector, strict=True))
                for cid, vector in self.dense_vectors.items()
            }
        )
        fusion_order = reciprocal_rank_fusion(sparse_order, dense_order)
        return {
            "sparse": sparse_order,
            "dense": dense_order,
            "fusion": fusion_order,
            "rerank": self.rerank(question, fusion_order),
        }


def _rank_scores(scores: dict[str, float]) -> list[str]:
    return sorted((cid for cid in scores if scores[cid] > 0), key=lambda cid: (-scores[cid], cid))


def reciprocal_rank_fusion(*rankings: list[str]) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for position, cid in enumerate(ranking, start=1):
            scores[cid] = scores.get(cid, 0.0) + 1 / (60 + position)
    return _rank_scores(scores)


def _sparse_wire(vector: dict[int, float]) -> dict:
    indices = sorted(vector)
    return {"indices": indices, "values": [vector[index] for index in indices]}


def _query_filter() -> dict:
    return {
        "must": [
            {"key": "corpus_id", "match": {"value": CORPUS_ID}},
            {"key": "registry_version", "match": {"value": REGISTRY_VERSION}},
            {"key": "visibility", "match": {"value": "public"}},
        ]
    }


class QdrantBenchmark:
    """Write a fresh scratch collection and validate all returned fixture IDs."""

    def __init__(self, client: LocalJsonClient, corpus: PublicCorpus, collection: str | None):
        name = collection or "personal_health_public_benchmark"
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name, flags=re.ASCII):
            raise ValueError("Qdrant collection prefix must use lowercase ASCII and underscores")
        self.path = f"/collections/{name}_{uuid4().hex}"
        self.client = client
        self.corpus = corpus
        self.ids = {
            str(uuid5(NAMESPACE_URL, f"{CORPUS_ID}/{cid}")): cid for cid in self.corpus.chunks
        }

    def initialize(self) -> None:
        self.client.request(
            "PUT",
            self.path,
            {
                "vectors": {"dense": {"size": len(self.corpus.dense_terms), "distance": "Cosine"}},
                "sparse_vectors": {"sparse": {}},
            },
        )

    def index(self) -> None:
        points = [
            {
                "id": point_id,
                "vector": {
                    "dense": self.corpus.dense_vectors[cid],
                    "sparse": _sparse_wire(self.corpus.sparse_vectors[cid]),
                },
                "payload": {
                    "corpus_id": CORPUS_ID,
                    "registry_version": REGISTRY_VERSION,
                    "visibility": "public",
                    "citation_id": cid,
                },
            }
            for point_id, cid in self.ids.items()
        ]
        self.client.request("PUT", f"{self.path}/points?wait=true", {"points": points})

    def close(self) -> None:
        self.client.request("DELETE", self.path)

    def _query(self, query: dict) -> list[str]:
        response = self.client.request(
            "POST",
            f"{self.path}/points/query",
            query | {"filter": _query_filter(), "limit": len(self.ids), "with_payload": True},
        )
        result = response.get("result")
        if not isinstance(result, dict):
            raise LocalServiceError("Qdrant query result missing")
        points = result.get("points")
        if not isinstance(points, list) or len(points) > len(self.ids):
            raise LocalServiceError("Qdrant query returned an invalid number of points")
        matches: list[str] = []
        for point in points:
            if not isinstance(point, dict):
                raise LocalServiceError("Qdrant query returned an invalid point")
            cid = self.ids.get(str(point.get("id")))
            expected_payload = {
                "corpus_id": CORPUS_ID,
                "registry_version": REGISTRY_VERSION,
                "visibility": "public",
                "citation_id": cid,
            }
            if cid is None or point.get("payload") != expected_payload or cid in matches:
                raise LocalServiceError("Qdrant query returned an unexpected corpus point")
            score = point.get("score")
            if type(score) not in {float, int} or not -1e20 <= score <= 1e20:
                raise LocalServiceError("Qdrant query returned an invalid score")
            if score > 0:
                matches.append(cid)
        return matches

    def rank(self, question: str) -> dict[str, list[str]]:
        sparse = self.corpus.sparse(_terms(question))
        dense = self.corpus.dense(_terms(question, concepts=True))
        sparse_query = {"query": _sparse_wire(sparse), "using": "sparse"}
        dense_query = {"query": dense, "using": "dense"}
        sparse_order = self._query(sparse_query) if sparse else []
        dense_order = self._query(dense_query) if any(dense) else []
        if sparse_order and dense_order:
            prefetch = [
                item | {"filter": _query_filter(), "limit": len(self.ids), "score_threshold": 1e-9}
                for item in (sparse_query, dense_query)
            ]
            fusion = self._query({"prefetch": prefetch, "query": {"fusion": "rrf"}})
        else:
            fusion = sparse_order or dense_order
        return {
            "sparse": sparse_order,
            "dense": dense_order,
            "fusion": fusion,
            "rerank": self.corpus.rerank(question, fusion),
        }


def _metrics(ranked: list[str], expected: tuple[str, ...]) -> dict[str, float]:
    top = ranked[:TOP_K]
    hits = [position for position, cid in enumerate(top, start=1) if cid in expected]
    ideal = sum(1 / math.log2(position + 1) for position in range(1, min(len(expected), TOP_K) + 1))
    return {
        "recall_at_k": len(hits) / len(expected),
        "precision_at_k": len(hits) / TOP_K,
        "reciprocal_rank_at_k": 1 / hits[0] if hits else 0.0,
        "ndcg_at_k": sum(1 / math.log2(position + 1) for position in hits) / ideal,
    }


def _evaluate(ranker: PublicCorpus | QdrantBenchmark) -> dict:
    rows = []
    results: dict[str, list[dict]] = {}
    for case in BENCHMARK_CASES:
        started = perf_counter()
        rankings = ranker.rank(case.question)
        elapsed_ms = (perf_counter() - started) * 1000
        rows.append(
            {
                "id": case.query_id,
                "elapsed_ms": elapsed_ms,
                "rankings": {name: ranking[:TOP_K] for name, ranking in rankings.items()},
            }
        )
        if case.relevant_citations:
            for name, ranking in rankings.items():
                results.setdefault(name, []).append(_metrics(ranking, case.relevant_citations))
    return {
        "status": "ran",
        "answerable_cases": sum(bool(case.relevant_citations) for case in BENCHMARK_CASES),
        "cases": rows,
        "mean_metrics": {
            name: {metric: mean(entry[metric] for entry in entries) for metric in entries[0]}
            for name, entries in results.items()
        },
    }


def run_benchmark(qdrant_url: str | None = None, collection: str | None = None) -> dict:
    """Evaluate offline first and use Qdrant only when explicitly configured."""
    corpus = PublicCorpus()
    if collection is not None and qdrant_url is None:
        raise ValueError("a collection prefix requires an explicit local Qdrant URL")
    qdrant = {"status": "not-run", "reason": "no local Qdrant URL configured"}
    if qdrant_url is not None:
        benchmark = QdrantBenchmark(LocalJsonClient(qdrant_url), corpus, collection)
        benchmark.initialize()
        try:
            benchmark.index()
            qdrant = _evaluate(benchmark)
        finally:
            benchmark.close()
    return {
        "corpus_sha256": registry_manifest()["sha256"],
        "registry_version": REGISTRY_VERSION,
        "ranker_version": RANKER_VERSION,
        "top_k": TOP_K,
        "offline": _evaluate(corpus),
        "qdrant": qdrant,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qdrant-url")
    parser.add_argument("--collection", help="prefix for a newly created scratch collection")
    options = parser.parse_args()
    try:
        print(json.dumps(run_benchmark(options.qdrant_url, options.collection), indent=2))
    except (LocalServiceError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
