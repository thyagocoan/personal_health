"""Bilingual retrieval benchmark for the research index (RESEARCH_LAYER §9; ADR-016 acceptance).

    uv run --locked python -m src.api.research.benchmark [--home PATH | --model-dir PATH]

Corpus and questions are synthetic fixtures in `tests/fixtures/research_benchmark/`: 50 public-
style records in English, Portuguese and Spanish (articles, preprints, trial registrations, one
retracted article and one withdrawn preprint) and 41 hand-labelled questions, 10 of which have
their relevant records in another language.

The ranking reproduces the production query path in memory: `search.plan_query` (folding,
language detection, catalogue expansion, BM25 query tokens), the local e5-large with "query: "
and "passage: " prefixes, chunking `c1`, Qdrant's IDF modifier for the sparse scores, the same
status filter and reciprocal rank fusion with k = 60 over prefetches of the same depth, grouped
by item. Nothing leaves the PC; the local model is loaded offline from
`<research-home>\\models\\multilingual-e5-large\\<revision>` after its pins are checked.

Metrics per mode (`dense`, `sparse`, `hybrid`): Recall@5, nDCG@10 (binary relevance) and MRR@10,
overall, per question language and for cross-language questions. Retracted and withdrawn records
must never be returned. The Ask AI variants (expansion and re-ranking by a hosted model) are not
run: they need RESEARCH-12 and a live, owner-funded call.

Thresholds were frozen in RESEARCH-10 from the first baseline on this corpus (11 December 2026)
and apply to `hybrid`, the production mode. Exit codes: 0 every threshold met; 3 a threshold
missed or an excluded record returned; 1 the local model or a fixture could not be loaded;
2 usage.
"""

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import mean, median

if __package__ in (None, "", "src.api.research"):  # run as `python -m src.api.research.benchmark`
    _SRC = Path(__file__).resolve().parents[2]
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))

import numpy as np

from api.research import chunking, embedding, index, normalise, search

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "research_benchmark"
CORPUS_FILE = FIXTURES / "corpus.json"
QUERIES_FILE = FIXTURES / "queries.json"
HOME_DIRECTORY_NAME = "PersonalHealthResearch"
RECALL_K = 5
NDCG_K = 10
MRR_K = 10
MODES = ("dense", "sparse", "hybrid")
METRICS = ("recall_at_5", "ndcg_at_10", "mrr_at_10")

# Frozen in RESEARCH-10 (11 December 2026) from the baseline below (fixtures rb1, local
# e5-large at embedding.HF_REVISION, fastembed 0.9.1 BM25): each value rounded down to a
# multiple of 0.05, then lowered by a further 0.05 so runtime noise does not flip the verdict.
# A change to the corpus, the questions, the model or the ranking needs a new baseline and a
# recorded reason; thresholds are never lowered to make a change pass.
# Baseline (Recall@5 / nDCG@10 / MRR@10):
#   hybrid  all 0.951 / 0.949 / 0.934  eng 0.952 / 0.945 / 0.934  por 0.938 / 0.941 / 0.917
#           cross-language 0.800 / 0.799 / 0.728
#   dense   all 1.000 / 0.981 / 0.976  (cross-language 1.000 / 0.928 / 0.900)
#   sparse  all 0.951 / 0.896 / 0.884  (cross-language 0.800 / 0.595 / 0.525)
THRESHOLDS = {
    "hybrid": {
        "all": {"recall_at_5": 0.90, "ndcg_at_10": 0.85, "mrr_at_10": 0.85},
        "eng": {"recall_at_5": 0.90, "ndcg_at_10": 0.85, "mrr_at_10": 0.85},
        "por": {"recall_at_5": 0.85, "ndcg_at_10": 0.85, "mrr_at_10": 0.85},
        "cross_language": {"recall_at_5": 0.75, "ndcg_at_10": 0.70, "mrr_at_10": 0.65},
    }
}


class BenchmarkError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------- fixtures


@dataclass(frozen=True)
class BenchDoc:
    key: str
    kind: str
    language: str
    year: int
    study_type: tuple[str, ...]
    topics: tuple[str, ...]
    status: str
    title: str
    abstract: str


@dataclass(frozen=True)
class BenchQuery:
    id: str
    language: str
    cross: bool
    q: str
    relevant: tuple[str, ...]


def _read(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BenchmarkError("fixture-unreadable") from None


def load_corpus(path: Path = CORPUS_FILE) -> list[BenchDoc]:
    data = _read(path)
    return [
        BenchDoc(
            key=row["key"],
            kind=row["kind"],
            language=row["language"],
            year=int(row["year"]),
            study_type=tuple(row["study_type"]),
            topics=tuple(row["topics"]),
            status=row["status"],
            title=row["title"],
            abstract=row["abstract"],
        )
        for row in data["items"]
    ]


def load_queries(path: Path = QUERIES_FILE) -> tuple[list[BenchQuery], tuple[str, ...]]:
    data = _read(path)
    queries = [
        BenchQuery(
            id=row["id"],
            language=row["language"],
            cross=bool(row["cross"]),
            q=row["q"],
            relevant=tuple(row["relevant"]),
        )
        for row in data["queries"]
    ]
    return queries, tuple(data.get("excluded", ()))


def fixtures_sha256() -> str:
    digest = hashlib.sha256()
    for path in (CORPUS_FILE, QUERIES_FILE):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def to_item(doc: BenchDoc) -> normalise.Item:
    """The fixture record as a normalised research item (also used by integration tests)."""
    scheme, _, rest = doc.key.partition(":")
    common = {
        "title": doc.title,
        "record_revision": "rb1",
        "language": doc.language,
        "published_date": date(doc.year, 1, 15),
        "study_type": doc.study_type,
        "population_tag": "human",
        "status": doc.status,
        "topics": frozenset(doc.topics),
    }
    if scheme == "pmid":
        return normalise.Item(
            kind=doc.kind, source_id="pubmed", pmid=int(rest), journal="Synthetic Journal",
            texts=normalise.make_texts([("abstract", None, doc.abstract)]), **common,
        )  # fmt: skip
    if scheme == "ppr":
        server, _, doi = rest.partition(":")
        return normalise.Item(
            kind="preprint", source_id="biorxiv", doi=doi, preprint_server=server,
            texts=normalise.make_texts([("abstract", None, doc.abstract)]), **common,
        )  # fmt: skip
    if scheme == "nct":
        return normalise.Item(
            kind="trial", source_id="ctgov", nct_id=rest,
            texts=normalise.make_texts([("trial_summary", None, doc.abstract)]), **common,
        )  # fmt: skip
    raise BenchmarkError("fixture-key-invalid")


def word_counter(text: str) -> int:
    """A token counter for tests and for runs without the model's tokenizer."""
    return max(1, round(len(text.split()) * 1.6))


# ---------------------------------------------------------------------- in-memory index


def idf(total: int, containing: int) -> float:
    """Qdrant's IDF modifier for sparse vectors."""
    return math.log((total - containing + 0.5) / (containing + 0.5) + 1.0)


def rrf(rankings: Sequence[Sequence[str]], k: int = search.RRF_K) -> list[str]:
    """Qdrant's reciprocal rank fusion: 1 / (k + position), positions counted from zero."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for position, key in enumerate(ranking):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + position)
    return sorted(scores, key=lambda key: (-scores[key], key))


class MemoryIndex:
    """The production ranking over a small corpus, without Qdrant."""

    def __init__(
        self,
        docs: Sequence[BenchDoc],
        embedder: embedding.Embedder | None,
        sparse: index.SparseEncoder,
        count_tokens: Callable[[str], int] = word_counter,
    ):
        self.sparse = sparse
        self.embedder = embedder
        self.chunks: list[tuple[str, str, str]] = []  # (item key, status, body)
        self.status = {doc.key: doc.status for doc in docs}
        languages = []
        for doc in docs:
            for chunk in chunking.chunk_item(to_item(doc), count_tokens):
                self.chunks.append((doc.key, doc.status, chunk.body))
                languages.append(chunk.language)
        bodies = [body for _, _, body in self.chunks]
        self.dense = embedder.embed_passages(bodies) if embedder is not None else None
        self.sparse_vectors = sparse.passages(bodies, languages)
        frequency: dict[int, int] = {}
        for vector in self.sparse_vectors:
            for token in vector["indices"]:
                frequency[token] = frequency.get(token, 0) + 1
        total = len(self.chunks)
        self.idf = {token: idf(total, n) for token, n in frequency.items()}

    def _allowed(self, position: int) -> bool:
        return self.chunks[position][1] in index.SEARCHABLE_STATUSES

    def _group(self, positions: Sequence[int], limit: int) -> list[str]:
        out: list[str] = []
        for position in positions:
            key = self.chunks[position][0]
            if key not in out:
                out.append(key)
            if len(out) >= limit:
                break
        return out

    def rank(self, q: str, *, limit: int = NDCG_K, query_vector=None) -> dict[str, list[str]]:
        plan = search.plan_query(q, self.sparse)
        allowed = [p for p in range(len(self.chunks)) if self._allowed(p)]
        depth = search.PREFETCH_LIMIT
        query_tokens = set(plan.sparse["indices"])
        sparse_scores = {}
        for p in allowed:
            vector = self.sparse_vectors[p]
            score = sum(
                value * self.idf[token]
                for token, value in zip(vector["indices"], vector["values"], strict=True)
                if token in query_tokens
            )
            if score > 0:
                sparse_scores[p] = score
        sparse_order = sorted(sparse_scores, key=lambda p: (-sparse_scores[p], p))[:depth]
        out = {"sparse": self._group(sparse_order, limit)}
        if self.dense is not None:
            if query_vector is None:
                query_vector = self.embedder.embed_queries([plan.text])[0]
            cosines = self.dense[allowed] @ np.asarray(query_vector, dtype=np.float32)
            dense_order = [allowed[i] for i in np.argsort(-cosines, kind="stable")][:depth]
            out["dense"] = self._group(dense_order, limit)
            fused = rrf([[str(p) for p in sparse_order], [str(p) for p in dense_order]])
            out["hybrid"] = self._group([int(p) for p in fused], limit)
        return out


# ---------------------------------------------------------------------- metrics


def score(ranking: Sequence[str], relevant: Sequence[str]) -> dict[str, float]:
    wanted = set(relevant)
    hits5 = len(wanted & set(ranking[:RECALL_K]))
    gains = [1.0 / math.log2(i + 2) for i, key in enumerate(ranking[:NDCG_K]) if key in wanted]
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(len(wanted), NDCG_K)))
    first = next((i + 1 for i, key in enumerate(ranking[:MRR_K]) if key in wanted), None)
    return {
        "recall_at_5": hits5 / len(wanted),
        "ndcg_at_10": sum(gains) / ideal,
        "mrr_at_10": 1.0 / first if first else 0.0,
    }


def _mean(rows: Sequence[dict[str, float]]) -> dict[str, float] | None:
    if not rows:
        return None
    return {metric: round(mean(row[metric] for row in rows), 4) for metric in METRICS}


def evaluate(memory: MemoryIndex, queries: Sequence[BenchQuery], excluded: Sequence[str]) -> dict:
    per_mode: dict[str, list[tuple[BenchQuery, dict]]] = {}
    leaks: dict[str, int] = {}
    latencies = []
    for query in queries:
        vector = None
        if memory.embedder is not None:
            started = time.perf_counter()
            plan = search.plan_query(query.q, memory.sparse)
            vector = memory.embedder.embed_queries([plan.text])[0]
            latencies.append((time.perf_counter() - started) * 1000)
        rankings = memory.rank(query.q, query_vector=vector)
        for mode, ranking in rankings.items():
            per_mode.setdefault(mode, []).append((query, score(ranking, query.relevant)))
            leaks[mode] = leaks.get(mode, 0) + len(set(ranking) & set(excluded))
    report: dict = {}
    for mode in MODES:
        rows = per_mode.get(mode)
        if rows is None:
            report[mode] = {"status": "not-run"}
            continue
        groups = {
            "all": [r for _, r in rows],
            "eng": [r for q, r in rows if q.language == "eng"],
            "por": [r for q, r in rows if q.language == "por"],
            "spa": [r for q, r in rows if q.language == "spa"],
            "cross_language": [r for q, r in rows if q.cross],
            "same_language": [r for q, r in rows if not q.cross],
        }
        report[mode] = {
            "status": "ran",
            "queries": {name: len(group) for name, group in groups.items()},
            "metrics": {name: _mean(group) for name, group in groups.items()},
            "missed_at_5": [q.id for q, r in rows if r["recall_at_5"] == 0],
            "excluded_returned": leaks.get(mode, 0),
        }
    if latencies:
        report["query_embedding_ms"] = {
            "median": round(median(latencies), 1),
            "max": round(max(latencies), 1),
            "note": "plan_query plus local e5-large query embedding, one question at a time",
        }
    return report


def verdict(report: dict) -> tuple[bool, list[str]]:
    failures = []
    for mode in MODES:
        if report.get(mode, {}).get("excluded_returned"):
            failures.append(f"{mode}:excluded-record-returned")
    for mode, groups in THRESHOLDS.items():
        entry = report.get(mode, {})
        if entry.get("status") != "ran":
            failures.append(f"{mode}:not-run")
            continue
        for group, limits in groups.items():
            measured = entry["metrics"].get(group) or {}
            for metric, limit in limits.items():
                if measured.get(metric, -1.0) < limit:
                    failures.append(f"{mode}:{group}:{metric}")
    return not failures, failures


# ---------------------------------------------------------------------- command


def default_home() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise BenchmarkError("home-unknown")
    return Path(base) / HOME_DIRECTORY_NAME


def run(model_dir: Path | None, *, embedder: embedding.Embedder | None = None) -> dict:
    docs = load_corpus()
    queries, excluded = load_queries()
    counter: Callable[[str], int] = word_counter
    model_error = None
    if embedder is None and model_dir is not None:
        try:
            started = time.perf_counter()
            embedder = embedding.load_local_embedder(model_dir)
            counter = embedding.load_token_counter(model_dir)
            load_seconds = round(time.perf_counter() - started, 1)
        except embedding.ModelIntegrityError as error:
            model_error = f"model-{error.code}"
        except Exception:  # noqa: BLE001  report a code, not the runtime's message
            model_error = "model-load-failed"
    sparse = index.SparseEncoder()
    started = time.perf_counter()
    memory = MemoryIndex(docs, embedder, sparse, counter)
    index_seconds = round(time.perf_counter() - started, 1)
    report = {
        "benchmark": "research-retrieval",
        "fixtures_sha256": fixtures_sha256(),
        "corpus": {
            "records": len(docs),
            "searchable": sum(doc.status in index.SEARCHABLE_STATUSES for doc in docs),
            "chunks": len(memory.chunks),
            "languages": sorted({doc.language for doc in docs}),
        },
        "questions": len(queries),
        "dense_model": embedding.MODEL_NAME if embedder is not None else None,
        "dense_revision": embedding.HF_REVISION if embedder is not None else None,
        "token_counter": "model" if counter is not word_counter else "words",
        "sparse_version": index.SPARSE_VERSION,
        "rrf_k": search.RRF_K,
        "prefetch_limit": search.PREFETCH_LIMIT,
        "index_seconds": index_seconds,
        **({"model_load_seconds": load_seconds} if embedder is not None and model_dir else {}),
        **({"model_error": model_error} if model_error else {}),
        **evaluate(memory, queries, excluded),
        "ask_ai_expansion": {"status": "not-run", "reason": "needs RESEARCH-12 and a live call"},
        "ask_ai_rerank": {"status": "not-run", "reason": "needs RESEARCH-12 and a live call"},
        "thresholds": THRESHOLDS,
    }
    passed, failures = verdict(report)
    report["passed"] = passed
    report["failures"] = failures
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Research retrieval benchmark (synthetic).")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--home", help="research home (default %%LOCALAPPDATA%%\\" +
                       HOME_DIRECTORY_NAME + ")")  # fmt: skip
    where.add_argument("--model-dir", help="a verified local e5-large directory")
    where.add_argument("--sparse-only", action="store_true", help="skip the dense model")
    args = parser.parse_args(argv)
    try:
        if args.sparse_only:
            model_dir = None
        elif args.model_dir:
            model_dir = Path(args.model_dir)
        else:
            home = Path(args.home) if args.home else default_home()
            model_dir = embedding.model_directory(home)
        report = run(model_dir)
    except BenchmarkError as error:
        print(json.dumps({"passed": False, "error": error.code}))
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if "model_error" in report:
        return 1
    return 0 if report["passed"] else 3


if __name__ == "__main__":
    sys.exit(main())
