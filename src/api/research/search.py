"""Local search over the public research index (RESEARCH_LAYER §6.1; ADR-016). No egress.

Steps for one question:

1. Validate: `q` is 1–300 characters after trimming, with no control characters. It is never
   logged, stored or put in a URL, and error codes never quote it.
2. Fold the text (lower case, no accents), detect English, Portuguese or Spanish from function
   words, and add English expansion terms for lab tests the catalogue recognises
   (`clinical_exams.exam_key_for_name` over the question's word n-grams, then the exam's label
   and its research topic label).
3. Dense: the local e5-large with the "query: " prefix (`embedding.E5Embedder.embed_queries`).
   Sparse: fastembed BM25 tokens of the folded question and the expansion terms, stemmed under
   English, Portuguese and Spanish, so a wrongly detected language still matches.
4. Qdrant `points/query/groups` on the alias with the read-only key. Both prefetches carry the
   same filter: `visibility = public`, a searchable status, plus the chosen topics, study types,
   kinds and years. Reciprocal rank fusion with `k = 60`, set explicitly. `group_by =
   citation_id`, one hit per item.
5. Hydrate from `phi_research` (role `phi_research_ui`) and drop hidden, retracted and
   withdrawn items, re-checking the filters against the store, which is authoritative.

Fallbacks, each labelled in `mode` with a `fallback` code: dense unavailable (model missing,
refused or failing) gives `sparse_only`; Qdrant unavailable, or no usable query vector, gives
`full_text` (PostgreSQL full-text search over `research.chunk.body_tsv`). If PostgreSQL itself is
unavailable the search raises `SearchUnavailable` (the route answers 503).

Qdrant API (v1.20): `POST /collections/{name}/points/query/groups` takes `prefetch`, `query`,
`group_by`, `group_size`, `limit` and `with_payload`, as `points/query` does; parameterised RRF
is `{"rrf": {"k": 60}}` from v1.16 — https://qdrant.tech/documentation/concepts/hybrid-queries/
(checked 11 December 2026).
"""

import json
import re
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import numpy as np

from . import chunking, embedding, index

MAX_QUERY_CHARS = 300
MAX_LIMIT = 50
DEFAULT_LIMIT = 20
PREFETCH_LIMIT = 200
RRF_K = 60
MAX_TOPICS = 200
MAX_STUDY_TYPES = 24
MAX_NGRAM = 5
MAX_EXPANSIONS = 8
MAX_TSQUERY_TERMS = 64
SNIPPET_CHARS = 320
YEAR_MIN, YEAR_MAX = 1800, 2200
SPARSE_QUERY_LANGUAGES = ("english", "portuguese", "spanish")
MODES = ("hybrid", "sparse_only", "full_text")
REVIEW_LABEL = "not_reviewed"  # RD3: indexed without review, labelled
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_WORD = re.compile(r"\w+", re.UNICODE)
_TOPIC = re.compile(r"(exam|activity|goal|custom):[a-z0-9_]{1,64}")
_SLUG = re.compile(r"[a-z0-9]+(_[a-z0-9]+)*")
_TOPIC_FILE = Path(__file__).resolve().parent / "topic_queries.json"

# Function words that tell the three languages apart (accent-folded). Shared words ("a", "de",
# "que") are left out.
_LANGUAGE_HINTS = {
    "eng": index._words(
        "the and of in for with does do is are what how after before on to from people"
    ),
    "por": index._words(
        "do da dos das em no na nos nas ou um uma e nao ao aos pelo pela para com sem sao voce"
    ),
    "spa": index._words("el los del las y en un una o al por para con sin son es muy ir"),
}
_LANGUAGE_MARKS = {"por": ("ã", "õ", "ç"), "spa": ("ñ", "¿", "¡")}


class SearchError(ValueError):
    """Invalid input; carries a fixed code and never the question."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SearchUnavailable(RuntimeError):
    """Neither the index nor the store can answer; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------- input


@dataclass(frozen=True)
class SearchFilters:
    topics: tuple[str, ...] = ()
    study_types: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    year_from: int | None = None
    year_to: int | None = None


def check_query(q: Any) -> str:
    if not isinstance(q, str):
        raise SearchError("q-invalid")
    text = unicodedata.normalize("NFC", q).strip()
    if not 1 <= len(text) <= MAX_QUERY_CHARS:
        raise SearchError("q-length")
    if _CONTROL.search(text):
        raise SearchError("q-invalid")
    return " ".join(text.split())


def _strings(value: Any, pattern: re.Pattern, limit: int, code: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence) or len(value) > limit:
        raise SearchError(code)
    if not all(isinstance(v, str) and pattern.fullmatch(v) for v in value):
        raise SearchError(code)
    return tuple(sorted(set(value)))


def _year(value: Any, code: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not YEAR_MIN <= value <= YEAR_MAX:
        raise SearchError(code)
    return value


def parse_filters(raw: Any) -> SearchFilters:
    if raw is None:
        return SearchFilters()
    if not isinstance(raw, Mapping):
        raise SearchError("filters-invalid")
    allowed = {"topics", "study_types", "kinds", "year_from", "year_to"}
    if not set(raw) <= allowed:
        raise SearchError("filters-unknown-key")
    kinds = _strings(raw.get("kinds"), re.compile("|".join(index.KINDS)), 3, "kinds-invalid")
    filters = SearchFilters(
        topics=_strings(raw.get("topics"), _TOPIC, MAX_TOPICS, "topics-invalid"),
        study_types=_strings(raw.get("study_types"), _SLUG, MAX_STUDY_TYPES, "study-types-invalid"),
        kinds=kinds,
        year_from=_year(raw.get("year_from"), "year-invalid"),
        year_to=_year(raw.get("year_to"), "year-invalid"),
    )
    if filters.year_from and filters.year_to and filters.year_from > filters.year_to:
        raise SearchError("year-invalid")
    return filters


def qdrant_filter(filters: SearchFilters) -> dict:
    must: list[dict] = [
        {"key": "visibility", "match": {"value": index.VISIBILITY}},
        {"key": "corpus_id", "match": {"value": index.CORPUS_ID}},
        {"key": "status", "match": {"any": list(index.SEARCHABLE_STATUSES)}},
    ]
    if filters.topics:
        must.append({"key": "topics", "match": {"any": list(filters.topics)}})
    if filters.study_types:
        must.append({"key": "study_type", "match": {"any": list(filters.study_types)}})
    if filters.kinds:
        must.append({"key": "source_type", "match": {"any": list(filters.kinds)}})
    if filters.year_from is not None or filters.year_to is not None:
        bounds = {}
        if filters.year_from is not None:
            bounds["gte"] = filters.year_from
        if filters.year_to is not None:
            bounds["lte"] = filters.year_to
        must.append({"key": "published_year", "range": bounds})
    return {"must": must}


# ---------------------------------------------------------------------- query preparation


def detect_language(text: str) -> str:
    """`eng`, `por` or `spa` from function words and letters; English when unsure."""
    lower = text.lower()
    words = _WORD.findall(index.fold(text))
    scores = {lang: sum(w in hints for w in words) for lang, hints in _LANGUAGE_HINTS.items()}
    for lang, marks in _LANGUAGE_MARKS.items():
        scores[lang] += 2 * sum(lower.count(mark) for mark in marks)
    if lower.count("ción") or lower.count("ciones"):
        scores["spa"] += 2
    if lower.count("ção") or lower.count("ções"):
        scores["por"] += 2
    best = max(scores.values())
    # Ties go to English, then Portuguese.
    return next(lang for lang in ("eng", "por", "spa") if scores[lang] == best)


_TOPIC_LABELS: dict[str, str] | None = None


def _topic_labels() -> dict[str, str]:
    global _TOPIC_LABELS
    if _TOPIC_LABELS is None:
        data = json.loads(_TOPIC_FILE.read_text(encoding="utf-8"))
        _TOPIC_LABELS = {
            key: str(entry.get("label", ""))
            for key, entry in data.get("topics", {}).items()
            if isinstance(entry, Mapping)
        }
    return _TOPIC_LABELS


def expansion_terms(text: str) -> list[str]:
    """English labels of catalogue lab tests named in the question (public catalogue only)."""
    from .. import clinical_exams  # the lab catalogue; pure functions, no store access

    words = _WORD.findall(text)
    found: list[str] = []
    for size in range(min(MAX_NGRAM, len(words)), 0, -1):
        for start in range(len(words) - size + 1):
            phrase = " ".join(words[start : start + size])
            if len(phrase) < 2:
                continue
            key = clinical_exams.exam_key_for_name(phrase)
            if key is None:
                continue
            for label in (clinical_exams.exam_label(key), _topic_labels().get(f"exam:{key}")):
                if label and label not in found:
                    found.append(label)
    return found[:MAX_EXPANSIONS]


@dataclass(frozen=True)
class QueryPlan:
    text: str
    language: str
    expansions: tuple[str, ...]
    sparse: dict

    @property
    def sparse_text(self) -> str:
        return " ".join((self.text, *self.expansions))


def plan_query(q: str, sparse: index.SparseEncoder) -> QueryPlan:
    text = check_query(q)
    expansions = tuple(expansion_terms(text))
    language = detect_language(text)
    vector = sparse.query(" ".join((text, *expansions)), SPARSE_QUERY_LANGUAGES)
    return QueryPlan(text, language, expansions, vector)


def tsquery_text(plan: QueryPlan) -> str | None:
    """An OR query of the question's words for `to_tsquery('simple', …)`; None if empty.

    Words are `\\w+` runs, which hold none of tsquery's operators, so no quoting is needed.
    """
    stop = set().union(*index.STOPWORDS.values())
    terms: list[str] = []
    for word in _WORD.findall(plan.sparse_text.lower()):
        if len(word) < 2 or index.fold(word) in stop or word in terms:
            continue
        terms.append(word)
    return " | ".join(terms[:MAX_TSQUERY_TERMS]) or None


# ---------------------------------------------------------------------- engine

_ITEM_SQL = (
    "SELECT i.item_id, i.kind, i.title, i.journal, i.published_date, i.study_type,"
    " i.population_tag, i.status, i.journal_flags, i.pmid, i.pmcid, i.doi, i.nct_id,"
    " COALESCE((SELECT array_agg(t.topic_key ORDER BY t.topic_key) FROM research.item_topic t"
    " WHERE t.item_id = i.item_id), '{}'),"
    " EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
    " AND m.mark = 'hidden')"
    " FROM research.item i WHERE i.item_id = ANY(%(ids)s)"
)
_CHUNK_SQL = "SELECT chunk_id, body FROM research.chunk WHERE chunk_id = ANY(%(ids)s)"
_FULL_TEXT_SQL = (
    "SELECT c.item_id,"
    " (array_agg(c.chunk_id ORDER BY ts_rank_cd(c.body_tsv, q.query) DESC, c.ordinal))[1],"
    " max(ts_rank_cd(c.body_tsv, q.query)) AS score"
    " FROM research.chunk c JOIN research.item i USING (item_id),"
    " (SELECT to_tsquery('simple', %(tsq)s) AS query) q"
    " WHERE c.body_tsv @@ q.query AND c.chunking_version = %(version)s"
    " AND i.status = ANY(%(statuses)s)"
    " AND (cardinality(%(kinds)s::text[]) = 0 OR i.kind = ANY(%(kinds)s))"
    " AND (cardinality(%(study)s::text[]) = 0 OR i.study_type && %(study)s::text[])"
    " AND (%(year_from)s::int IS NULL OR extract(year FROM i.published_date) >= %(year_from)s)"
    " AND (%(year_to)s::int IS NULL OR extract(year FROM i.published_date) <= %(year_to)s)"
    " AND (cardinality(%(topics)s::text[]) = 0 OR EXISTS (SELECT 1 FROM research.item_topic t"
    " WHERE t.item_id = i.item_id AND t.topic_key = ANY(%(topics)s)))"
    " GROUP BY c.item_id ORDER BY score DESC, c.item_id LIMIT %(limit)s"
)


def _uuid(value: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise index.QdrantError("invalid-response") from None


def parse_groups(result: Any, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """(item_id, best chunk_id) pairs from a `query/groups` result, in rank order."""
    groups = result.get("groups") if isinstance(result, Mapping) else None
    if not isinstance(groups, list) or len(groups) > limit:
        raise index.QdrantError("invalid-response")
    pairs = []
    seen = set()
    for group in groups:
        hits = group.get("hits") if isinstance(group, Mapping) else None
        if not isinstance(hits, list) or not 1 <= len(hits) <= 1:
            raise index.QdrantError("invalid-response")
        item = _uuid(group.get("id"))
        chunk = _uuid(hits[0].get("id") if isinstance(hits[0], Mapping) else None)
        if item in seen:
            raise index.QdrantError("invalid-response")
        seen.add(item)
        pairs.append((item, chunk))
    return pairs


def _snippet(title: str, body: str | None) -> str | None:
    if not body:
        return None
    lines = body.split("\n")
    if len(lines) > 1 and lines[0].strip() == title.strip():
        lines = lines[1:]
    text = " ".join(" ".join(lines).split())
    if len(text) <= SNIPPET_CHARS:
        return text
    cut = text[:SNIPPET_CHARS].rsplit(" ", 1)[0]
    return cut + "…"


def links_for(pmid, pmcid, doi, nct_id) -> list[dict]:
    """Source links rebuilt from validated identifiers only (RT5)."""
    links = []
    if pmid is not None:
        links.append({"kind": "pubmed", "url": f"https://pubmed.ncbi.nlm.nih.gov/{int(pmid)}/"})
    if pmcid:
        links.append({"kind": "pmc", "url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"})
    if doi:
        links.append({"kind": "doi", "url": "https://doi.org/" + quote(doi, safe="/:;()._-")})
    if nct_id:
        links.append({"kind": "ctgov", "url": f"https://clinicaltrials.gov/study/{nct_id}"})
    return links


def _passes(row: Sequence[Any], filters: SearchFilters) -> bool:
    (_, kind, _, _, published, study, _, status, _, _, _, _, _, topics, hidden) = row
    if hidden or status not in index.SEARCHABLE_STATUSES:
        return False
    if filters.kinds and kind not in filters.kinds:
        return False
    if filters.study_types and not set(study or ()) & set(filters.study_types):
        return False
    if filters.topics and not set(topics or ()) & set(filters.topics):
        return False
    year = published.year if published is not None else None
    if filters.year_from is not None and (year is None or year < filters.year_from):
        return False
    return filters.year_to is None or (year is not None and year <= filters.year_to)


EmbedderSource = embedding.Embedder | Callable[[], embedding.Embedder] | None


class Searcher:
    """Hybrid search with labelled fallbacks.

    `connect()` returns a psycopg connection as `phi_research_ui`. `qdrant` holds the read-only
    key (or is None when no index is configured). `embedder` is an `Embedder`, a zero-argument
    loader called once on first use (its failure gives `sparse_only`), or None.
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        qdrant: index.QdrantClient | None,
        *,
        embedder: EmbedderSource = None,
        sparse: index.SparseEncoder | None = None,
        collection: str = index.ALIAS,
    ):
        if not re.fullmatch(r"public_[a-z0-9_]{1,200}", collection):
            raise SearchError("collection-not-public")
        self._connect = connect
        self.qdrant = qdrant
        self._embedder_source = embedder
        self._embedder: embedding.Embedder | None = None
        self._embedder_failed: str | None = None
        self.sparse = sparse or index.SparseEncoder()
        self.collection = collection

    def _dense(self, text: str) -> tuple[list[float] | None, str | None]:
        if self._embedder is None and self._embedder_failed is None:
            source = self._embedder_source
            if source is None:
                self._embedder_failed = "dense-not-configured"
            elif callable(source) and not hasattr(source, "embed_queries"):
                try:
                    self._embedder = source()
                except embedding.ModelIntegrityError as error:
                    self._embedder_failed = f"dense-model-{error.code}"
                except Exception:  # noqa: BLE001  any load failure falls back, labelled
                    self._embedder_failed = "dense-load-failed"
            else:
                self._embedder = source
        if self._embedder is None:
            return None, self._embedder_failed
        try:
            vector = self._embedder.embed_queries([text])[0]
        except embedding.EmbeddingError as error:
            return None, f"dense-{error.code}"
        except Exception:  # noqa: BLE001
            return None, "dense-failed"
        array = np.asarray(vector, dtype=np.float64)
        if array.shape != (embedding.DIMENSION,) or not np.all(np.isfinite(array)):
            return None, "dense-invalid"
        return [float(v) for v in array], None

    def _groups(self, body: dict, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
        path = f"/collections/{quote(self.collection, safe='')}/points/query/groups"
        result = self.qdrant.request("POST", path, body)
        return parse_groups(result, limit)

    def _qdrant_body(self, prefetch: list[dict], query: Any, flt: dict, limit: int) -> dict:
        body: dict[str, Any] = {
            "query": query,
            "filter": flt,
            "group_by": "citation_id",
            "group_size": 1,
            "limit": limit,
            "with_payload": False,
            "with_vector": False,
        }
        if prefetch:
            body["prefetch"] = prefetch
        return body

    def _full_text(self, conn, plan: QueryPlan, filters: SearchFilters, limit: int):
        tsq = tsquery_text(plan)
        if tsq is None:
            return []
        rows = conn.execute(
            _FULL_TEXT_SQL,
            {
                "tsq": tsq,
                "version": chunking.CHUNKING_VERSION,
                "statuses": list(index.SEARCHABLE_STATUSES),
                "kinds": list(filters.kinds),
                "study": list(filters.study_types),
                "year_from": filters.year_from,
                "year_to": filters.year_to,
                "topics": list(filters.topics),
                "limit": limit,
            },
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def _hydrate(self, conn, pairs, filters: SearchFilters, limit: int) -> list[dict]:
        if not pairs:
            return []
        ids = [item for item, _ in pairs]
        rows = {row[0]: row for row in conn.execute(_ITEM_SQL, {"ids": ids}).fetchall()}
        chunks = dict(conn.execute(_CHUNK_SQL, {"ids": [chunk for _, chunk in pairs]}).fetchall())
        results = []
        for item, chunk in pairs:
            row = rows.get(item)
            if row is None or not _passes(row, filters):
                continue
            (item_id, kind, title, journal, published, study, population, status, flags,
             pmid, pmcid, doi, nct_id, topics, _) = row  # fmt: skip
            results.append(
                {
                    "item_id": str(item_id),
                    "kind": kind,
                    "title": title,
                    "journal": journal,
                    "published_date": published.isoformat() if published else None,
                    "study_type": list(study or ()),
                    "is_preprint": kind == "preprint",
                    "population_tag": population,
                    "status": status,
                    "journal_flags": list(flags or ()),
                    "review": REVIEW_LABEL,
                    "topics": list(topics or ()),
                    "snippet": _snippet(title, chunks.get(chunk)),
                    "links": links_for(pmid, pmcid, doi, nct_id),
                    # AI summaries are attached by the route (RESEARCH-13), never by search.
                    "summary": None,
                }
            )
            if len(results) >= limit:
                break
        return results

    def search(self, q: Any, filters: Any = None, *, limit: int = DEFAULT_LIMIT) -> dict:
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise SearchError("limit-invalid")
        parsed = parse_filters(filters)
        plan = plan_query(q, self.sparse)
        # Ask for more than shown: hidden and newly withdrawn items are dropped after hydration.
        wanted = min(limit * 2, 100)
        mode, fallback, pairs = "hybrid", None, None
        if self.qdrant is not None:
            flt = qdrant_filter(parsed)
            dense, dense_error = self._dense(plan.text)
            has_sparse = bool(plan.sparse["indices"])
            try:
                if dense is not None:
                    prefetch = [{"query": dense, "using": index.DENSE, "filter": flt,
                                 "limit": PREFETCH_LIMIT}]  # fmt: skip
                    if has_sparse:
                        prefetch.insert(0, {"query": plan.sparse, "using": index.SPARSE,
                                            "filter": flt, "limit": PREFETCH_LIMIT})  # fmt: skip
                    body = self._qdrant_body(prefetch, {"rrf": {"k": RRF_K}}, flt, wanted)
                    pairs = self._groups(body, wanted)
                elif has_sparse:
                    mode, fallback = "sparse_only", dense_error
                    body = self._qdrant_body([], plan.sparse, flt, wanted)
                    body["using"] = index.SPARSE
                    pairs = self._groups(body, wanted)
                else:
                    mode, fallback = "full_text", dense_error or "no-query-vector"
            except index.QdrantError as error:
                mode, fallback, pairs = "full_text", f"index-{error.code}", None
        else:
            mode, fallback = "full_text", "index-not-configured"
        try:
            with self._connect() as conn:
                if pairs is None:
                    pairs = self._full_text(conn, plan, parsed, wanted)
                results = self._hydrate(conn, pairs, parsed, limit)
        except SearchError:
            raise
        except Exception:  # noqa: BLE001  psycopg or connection failure
            # The cause is dropped: a driver error could quote the SQL parameters.
            raise SearchUnavailable("store-unavailable") from None
        return {
            "mode": mode,
            "index": {
                "collection": self.collection if mode != "full_text" else None,
                "embedding_model": embedding.MODEL_NAME if mode == "hybrid" else None,
                "fallback": fallback,
                "language": plan.language,
                "expansions": list(plan.expansions),
            },
            "results": results,
        }
