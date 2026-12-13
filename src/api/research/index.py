"""Qdrant index for public research chunks (RESEARCH_LAYER §5.3, LOCAL_STORAGE §5; ADR-016).

One physical collection per model and chunking revision, `public_literature__me5l1024__v<N>`,
behind the alias `public_literature`. Each point is one row of `research.chunk`:

- `dense`: 1024-dimensional cosine vector of `intfloat/multilingual-e5-large` with the
  "passage: " prefix, L2-normalised (`embedding.E5Embedder`);
- `sparse`: BM25 term frequencies from fastembed's `Bm25` with the chunk's language (English,
  Portuguese or Spanish stemmer and stopwords), on accent-folded text; Qdrant applies the IDF
  modifier at query time;
- an allow-listed public payload (`PAYLOAD_KEYS`) with `visibility = "public"`. Chunk text, owner
  marks, tracked tests, questions and AI summaries never reach Qdrant.

Dense vectors come from the local model (daily increments, offline fallback) or, for a backfill
or rebuild, from OpenRouter's hosted copy of the same model. The hosted path is gated: it needs
`<research-home>\\ai\\parity-result.json` from `research_model.py parity` with `passed: true`,
the pinned local revision, the frozen thresholds and metrics that meet them. Each hosted batch
goes through `model_client.ModelClient.embed_passages`, so the provider block, ZDR check, price
table and `spend.SpendGuard` caps all apply. Before the run and before every batch, spend of every
feature this UTC month (the job and Ask AI together) plus the batch's worst case must fit the
monthly cap, so all research AI spend counts toward one monthly total (lead decision,
RESEARCH-10). An optional local spot check embeds the first passage of each hosted batch on the
PC and stops the hosted path if the two vectors disagree (RT20).

Re-indexing with the same model reuses stored dense vectors from the previous build when the
chunk text hash, model and revision match, so a rebuild costs no hosted spend.

Qdrant is reached only on a literal loopback address, without DNS, proxies or redirects, with an
API key sent as the `api-key` header. The client accepts only `public_*` collection names and
refuses an instance that holds any other collection (LOCAL_STORAGE §5.1).

Container mode (`PHI_RUNTIME=container`; CONTAINER_PLATFORM §4.11 M2, CONT-08b): the client
also accepts exactly `CONTAINER_URL`, `http://qdrant:6333`, the code constant
`config.CONTAINER_QDRANT_URL` (a test keeps them equal). The service name is resolved by Docker on
the internal network; still no proxy and no redirects. Outside container mode any non-loopback
URL is refused, as before.
"""

import contextlib
import http.client
import json
import math
import re
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import numpy as np

from . import chunking, embedding, model_client, spend

# ---------------------------------------------------------------------- constants

ALIAS = "public_literature"
MODEL_SLUG = "me5l1024"
COLLECTION = f"{ALIAS}__{MODEL_SLUG}__v1"
_COLLECTION_NAME = re.compile(rf"{ALIAS}__{MODEL_SLUG}__v[1-9][0-9]{{0,5}}")
_PUBLIC_NAME = re.compile(r"public_[a-z0-9_]{1,200}")
DENSE = "dense"
SPARSE = "sparse"
CORPUS_ID = "phi_research"
VISIBILITY = "public"
# Statuses that may appear in results. Retracted and withdrawn items are never indexed and are
# removed from the index when a notice arrives (ADR-016 decision 4).
SEARCHABLE_STATUSES = ("active", "corrected", "concern")
REMOVED_STATUSES = ("retracted", "withdrawn")
KINDS = ("article", "preprint", "trial")

# BM25 parameters (fastembed defaults; recorded so a change forces a rebuild).
SPARSE_VERSION = "bm25-fe091-k1.2-b0.75-avg256-fold1"
BM25_K = 1.2
BM25_B = 0.75
BM25_AVG_LEN = 256.0
# Qdrant's IDF modifier (https://qdrant.tech/documentation/concepts/indexing/#idf-modifier).

LANGUAGES = {
    "en": "english",
    "eng": "english",
    "pt": "portuguese",
    "por": "portuguese",
    "es": "spanish",
    "spa": "spanish",
}
DEFAULT_STEMMER = "english"


# Compact stopword lists on accent-folded text. Inline lists, so fastembed never looks for the
# `Qdrant/bm25` files and nothing is downloaded.
def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


STOPWORDS = {
    "english": _words(
        "a about after all also an and any are as at be been before between both but by can "
        "did do does during each for from had has have how i if in into is it its more most "
        "my no not of on or other our over should so such than that the their there these "
        "they this those to under was we were what when where which who why will with would "
        "you your"
    ),
    "portuguese": _words(
        "a ao aos apos as com como da das de do dos e em entre essa esse esta este eu foi "
        "foram isso isto ja mais mas menos meu minha muito na nao nas no nos o onde os ou para "
        "pela pelas pelo pelos por qual quais quando que se sem ser sao sobre tem ter um uma "
        "umas uns"
    ),
    "spanish": _words(
        "a al como con cual cuales cuando de del donde el en entre es esa ese eso esta este "
        "esto fue la las le les lo los mas menos mi muy no o para por que se sin sobre son su "
        "sus tras un una unas unos y ya"
    ),
}

# Payload allowlist: LOCAL_STORAGE §5.2 plus `study_type` (ADR-016 amends ADR-015).
PAYLOAD_KEYS = frozenset(
    {
        "visibility",
        "corpus_id",
        "registry_version",
        "source_id",
        "source_revision",
        "citation_id",
        "locator",
        "status",
        "source_type",
        "topics",
        "language",
        "published_year",
        "chunk_ordinal",
        "text_sha256",
        "embedding_model",
        "embedding_revision",
        "dimensions",
        "indexed_at",
        "study_type",
    }
)
PAYLOAD_INDEXES = {
    "visibility": "keyword",
    "corpus_id": "keyword",
    "registry_version": "keyword",
    "source_id": "keyword",
    "citation_id": "keyword",
    "status": "keyword",
    "source_type": "keyword",
    "topics": "keyword",
    "language": "keyword",
    "study_type": "keyword",
    "published_year": "integer",
}

BATCH = 64
HOSTED_BATCH = model_client.MAX_EMBED_BATCH
LOCAL_BATCH = 32
SCROLL_PAGE = 512
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_REQUEST_BYTES = 16 * 1024 * 1024
TIMEOUT_SECONDS = 60.0
# Container mode only (M2): `config.CONTAINER_QDRANT_URL`, pinned equal by a test. Not imported
# from config, which imports far more than the index needs.
CONTAINER_URL = "http://qdrant:6333"
CONTAINER_HOST = "qdrant"
CONTAINER_PORT = 6333
MAX_KEY_FILE_BYTES = 4096
_KEY = re.compile(r"[\x21-\x7e]{16,512}")
_TOPIC = re.compile(r"(exam|activity|goal|custom):[a-z0-9_]{1,64}")
_SLUG = re.compile(r"[a-z0-9]+(_[a-z0-9]+)*")
_HEX64 = re.compile(r"[0-9a-f]{64}")

# Parity gate (RESEARCH_LAYER §5.2): the frozen thresholds `research_model.py parity` applies.
PARITY_FILE = Path("ai") / "parity-result.json"
PARITY_MEDIAN_MIN = 0.995
PARITY_MIN = 0.98
PARITY_TOP_K = 10
PARITY_MIN_PASSAGES = 200
PARITY_MIN_QUESTIONS = 30
MAX_PARITY_BYTES = 64 * 1024
# A hosted vector whose local twin is further away than this is drift (RT20).
SPOT_CHECK_MIN = PARITY_MIN
EMBED_MODEL = spend.DEFAULT_MODELS["embed_bulk"]
# "passage: " (9 bytes) plus the two special tokens: the per-input token bound model_client uses.
_PASSAGE_OVERHEAD = (
    len(embedding.PASSAGE_PREFIX.encode("utf-8")) + model_client.EMBED_SPECIAL_TOKENS
)


class IndexBuildError(RuntimeError):
    """An index failure described by a fixed code only (never text, vectors or payloads)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class QdrantError(IndexBuildError):
    """Qdrant is unreachable or answered with something unusable."""

    def __init__(self, code: str, http_status: int | None = None):
        super().__init__(code)
        self.http_status = http_status


class ParityGateError(IndexBuildError):
    """The hosted bulk path may not run."""


class HostedEmbedError(IndexBuildError):
    """The hosted bulk path stopped; carries the reason code."""


# ---------------------------------------------------------------------- Qdrant client


class QdrantKey:
    """A Qdrant API key. It never appears in a representation and cannot be pickled."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not isinstance(value, str) or _KEY.fullmatch(value) is None:
            raise QdrantError("key-invalid")
        self._value = value

    def header(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "QdrantKey(<redacted>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("QdrantKey cannot be pickled")


def read_qdrant_key(path: Path) -> QdrantKey:
    """A key from a one-line secrets file (the write key or the read-only key)."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_KEY_FILE_BYTES + 1)
    except FileNotFoundError:
        raise QdrantError("key-missing") from None
    except OSError:
        raise QdrantError("key-unreadable") from None
    if len(raw) > MAX_KEY_FILE_BYTES:
        raise QdrantError("key-invalid")
    try:
        text = raw.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise QdrantError("key-unreadable") from None
    return QdrantKey(text)


class QdrantClient:
    """JSON over HTTP to a literal loopback Qdrant; no DNS, proxies or redirects.

    In container mode (`environ`, default the process environment) the one service URL
    `CONTAINER_URL` is accepted as well; nothing else that is not loopback.
    """

    def __init__(
        self,
        base_url: str,
        key: QdrantKey | None,
        *,
        timeout_seconds: float = TIMEOUT_SECONDS,
        connection: Callable[..., http.client.HTTPConnection] = http.client.HTTPConnection,
        environ: Mapping[str, str] | None = None,
    ):
        try:
            parsed = urlsplit(base_url)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise QdrantError("url-invalid") from None
        service = False
        if isinstance(base_url, str) and base_url.rstrip("/") == CONTAINER_URL:
            # Imported here, not at module load: `api.research.chat`'s import graph stays inside
            # `api.research` (test_chat_privacy). `openrouter_client` is standard library only.
            from .. import openrouter_client

            service = openrouter_client.container_mode(environ)
        if service:
            # The one service address (M2): Docker resolves the name on the internal network.
            hosts, netlocs = {CONTAINER_HOST}, {f"{CONTAINER_HOST}:{CONTAINER_PORT}"}
        else:
            hosts, netlocs = {"127.0.0.1", "::1"}, {f"127.0.0.1:{port}", f"[::1]:{port}"}
        if (
            parsed.scheme != "http"
            or host not in hosts
            or port is None
            or parsed.netloc not in netlocs
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not 0 < timeout_seconds <= 600
        ):
            raise QdrantError("url-invalid")
        if key is not None and not isinstance(key, QdrantKey):
            raise QdrantError("key-invalid")
        self.host = host
        self.port = port
        self._key = key
        self._timeout = timeout_seconds
        self._connection = connection

    def __repr__(self) -> str:
        return f"QdrantClient(port={self.port}, keyed={self._key is not None})"

    def request(self, method: str, path: str, body: Any = None) -> Any:
        """Send one request; returns the decoded `result`, or raises QdrantError with a code."""
        if method not in {"GET", "PUT", "POST", "DELETE"} or not path.startswith("/"):
            raise QdrantError("request-invalid")
        payload = None
        headers = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(payload) > MAX_REQUEST_BYTES:
                raise QdrantError("request-too-large")
            headers["Content-Type"] = "application/json"
        if self._key is not None:
            headers["api-key"] = self._key.header()
        connection = self._connection(self.host, self.port, timeout=self._timeout)
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status = response.status
        except (OSError, http.client.HTTPException):
            # The error text is dropped: it may quote the request.
            raise QdrantError("unreachable") from None
        finally:
            connection.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise QdrantError("response-too-large", status)
        if status in (401, 403):
            raise QdrantError("forbidden", status)
        if status == 404:
            raise QdrantError("not-found", status)
        if not 200 <= status < 300:
            raise QdrantError("http-error", status)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise QdrantError("invalid-response", status) from None
        if not isinstance(data, Mapping) or "result" not in data:
            raise QdrantError("invalid-response", status)
        return data["result"]


def _collection_path(name: str, suffix: str = "") -> str:
    if not isinstance(name, str) or not _PUBLIC_NAME.fullmatch(name):
        raise QdrantError("collection-not-public")
    return f"/collections/{quote(name, safe='')}{suffix}"


def check_build_name(build: str) -> str:
    if not isinstance(build, str) or not _COLLECTION_NAME.fullmatch(build):
        raise IndexBuildError("build-name-invalid")
    return build


def list_collections(client: QdrantClient) -> list[str]:
    result = client.request("GET", "/collections")
    collections = result.get("collections") if isinstance(result, Mapping) else None
    if not isinstance(collections, list):
        raise QdrantError("invalid-response")
    names = []
    for entry in collections:
        name = entry.get("name") if isinstance(entry, Mapping) else None
        if not isinstance(name, str):
            raise QdrantError("invalid-response")
        names.append(name)
    return names


def check_separation(client: QdrantClient) -> list[str]:
    """Refuse an instance that holds any collection not named `public_*` (LOCAL_STORAGE §5.1)."""
    names = list_collections(client)
    if any(not _PUBLIC_NAME.fullmatch(name) for name in names):
        raise QdrantError("non-public-collection-present")
    return names


def alias_target(client: QdrantClient, alias: str = ALIAS) -> str | None:
    result = client.request("GET", "/aliases")
    aliases = result.get("aliases") if isinstance(result, Mapping) else None
    if not isinstance(aliases, list):
        raise QdrantError("invalid-response")
    for entry in aliases:
        if isinstance(entry, Mapping) and entry.get("alias_name") == alias:
            target = entry.get("collection_name")
            if not isinstance(target, str) or not _PUBLIC_NAME.fullmatch(target):
                raise QdrantError("alias-target-not-public")
            return target
    return None


def delete_item_points(client: QdrantClient, build: str, item_ids: Iterable[uuid.UUID]) -> bool:
    """Every point of these items in `build`, 256 items a request (owner-hidden items, §3.5).

    Returns False when the collection no longer exists (an old build already deleted), so the
    caller can still clear its record; any other Qdrant error is raised.
    """
    ids = sorted(set(item_ids))
    path = _collection_path(build, "/points/delete?wait=true")
    for start in range(0, len(ids), 256):
        try:
            client.request("POST", path, {"filter": _citation_filter(ids[start : start + 256])})
        except QdrantError as error:
            if error.code == "not-found":
                return False
            raise
    return True


_VERSION = re.compile(r"([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})")


def server_version(client: QdrantClient) -> tuple[int, int, int]:
    """The Qdrant server version from `/telemetry` (`result.app.version`); RT13 check."""
    result = client.request("GET", "/telemetry")
    app = result.get("app") if isinstance(result, Mapping) else None
    version = app.get("version") if isinstance(app, Mapping) else None
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise QdrantError("version-unknown")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def count_points(client: QdrantClient, name: str = ALIAS) -> int | None:
    """Points in the collection or alias `name` (`POST .../points/count`, exact); None when
    there is no such collection. Works with the read-only key (RESEARCH-LIVE)."""
    try:
        result = client.request("POST", _collection_path(name, "/points/count"), {"exact": True})
    except QdrantError as error:
        if error.code == "not-found":
            return None
        raise
    count = result.get("count") if isinstance(result, Mapping) else None
    if type(count) is not int or count < 0:
        raise QdrantError("invalid-response")
    return count


def switch_alias(client: QdrantClient, build: str, alias: str = ALIAS) -> str | None:
    """Point the alias at `build` in one request; returns the previous target."""
    check_build_name(build)
    previous = alias_target(client, alias)
    actions: list[dict] = []
    if previous is not None:
        actions.append({"delete_alias": {"alias_name": alias}})
    actions.append({"create_alias": {"collection_name": build, "alias_name": alias}})
    client.request("POST", "/collections/aliases", {"actions": actions})
    return previous


def collection_config() -> dict:
    return {
        "vectors": {DENSE: {"size": embedding.DIMENSION, "distance": "Cosine"}},
        "sparse_vectors": {SPARSE: {"modifier": "idf"}},
        "on_disk_payload": True,
    }


def _check_existing(info: Any) -> None:
    params = info.get("config", {}).get("params", {}) if isinstance(info, Mapping) else {}
    vectors = params.get("vectors") if isinstance(params, Mapping) else None
    sparse = params.get("sparse_vectors") if isinstance(params, Mapping) else None
    dense = vectors.get(DENSE) if isinstance(vectors, Mapping) else None
    if (
        not isinstance(dense, Mapping)
        or dense.get("size") != embedding.DIMENSION
        or str(dense.get("distance", "")).lower() != "cosine"
        or set(vectors) != {DENSE}
    ):
        raise QdrantError("collection-config-mismatch")
    sparse_config = sparse.get(SPARSE) if isinstance(sparse, Mapping) else None
    if (
        not isinstance(sparse_config, Mapping)
        or str(sparse_config.get("modifier", "")).lower() != "idf"
        or set(sparse) != {SPARSE}
    ):
        raise QdrantError("collection-config-mismatch")


def ensure_collection(client: QdrantClient, build: str = COLLECTION) -> bool:
    """Create the collection and its payload indexes, or check an existing one; True if new."""
    check_build_name(build)
    check_separation(client)
    path = _collection_path(build)
    created = False
    try:
        _check_existing(client.request("GET", path))
    except QdrantError as error:
        if error.code != "not-found":
            raise
        client.request("PUT", path, collection_config())
        created = True
    for name, schema in PAYLOAD_INDEXES.items():
        client.request(
            "PUT", _collection_path(build, "/index?wait=true"),
            {"field_name": name, "field_schema": schema},
        )  # fmt: skip
    return created


# ---------------------------------------------------------------------- sparse (BM25)


def fold(text: str) -> str:
    """Lower-case and strip accents, the same way for chunks and questions."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def stemmer_language(code: str | None) -> str:
    return LANGUAGES.get(code or "", DEFAULT_STEMMER)


class SparseEncoder:
    """fastembed `Bm25` per language, configured so nothing is read from disk or downloaded."""

    def __init__(self):
        self._models: dict[str, Any] = {}

    def _model(self, language: str):
        model = self._models.get(language)
        if model is None:
            embedding.apply_offline_environment()
            from fastembed.sparse.bm25 import Bm25

            # `specific_model_path` returns before any download; inline stopwords mean the
            # model directory is never read. The package directory exists and is read-only use.
            here = str(Path(__file__).resolve().parent)
            model = Bm25(
                "Qdrant/bm25",
                cache_dir=here,
                specific_model_path=here,
                local_files_only=True,
                language=language,
                stopwords=set(STOPWORDS[language]),
                k=BM25_K,
                b=BM25_B,
                avg_len=BM25_AVG_LEN,
            )
            self._models[language] = model
        return model

    def passages(self, texts: Sequence[str], languages: Sequence[str | None]) -> list[dict]:
        """Term-frequency vectors, one per text, each with its own language's stemmer."""
        out: list[dict] = []
        for text, code in zip(texts, languages, strict=True):
            model = self._model(stemmer_language(code))
            sparse = next(iter(model.passage_embed([fold(text)])))
            out.append(_wire(sparse.indices, sparse.values))
        return out

    def query(self, text: str, languages: Iterable[str]) -> dict:
        """Query tokens (weight 1) stemmed under each language given; duplicates merged."""
        tokens: set[int] = set()
        for language in languages:
            model = self._model(language)
            sparse = next(iter(model.query_embed(fold(text))))
            tokens.update(int(i) for i in sparse.indices)
        ordered = sorted(tokens)
        return {"indices": ordered, "values": [1.0] * len(ordered)}


def _wire(indices, values) -> dict:
    pairs = sorted(zip((int(i) for i in indices), (float(v) for v in values), strict=True))
    for index, value in pairs:
        if not 0 <= index <= 0xFFFFFFFF or not math.isfinite(value) or value <= 0:
            raise IndexBuildError("sparse-invalid")
    return {"indices": [p[0] for p in pairs], "values": [p[1] for p in pairs]}


# ---------------------------------------------------------------------- payload


@dataclass(frozen=True)
class ChunkRow:
    """One chunk with what its payload needs, as read from `phi_research`."""

    chunk_id: uuid.UUID
    item_id: uuid.UUID
    ordinal: int
    locator: str
    body: str
    language: str | None
    body_sha256: bytes
    chunking_version: str
    canonical_key: str
    record_revision: str
    kind: str
    status: str
    study_type: tuple[str, ...]
    published_date: date | None
    topics: tuple[str, ...]


def build_payload(row: ChunkRow, *, indexed_at: datetime, registry_version: str) -> dict:
    payload = {
        "visibility": VISIBILITY,
        "corpus_id": CORPUS_ID,
        "registry_version": registry_version,
        "source_id": row.canonical_key,
        "source_revision": row.record_revision,
        "citation_id": str(row.item_id),
        "locator": row.locator,
        "status": row.status,
        "source_type": row.kind,
        "topics": sorted(row.topics),
        "language": row.language or "und",
        "chunk_ordinal": row.ordinal,
        "text_sha256": row.body_sha256.hex(),
        "embedding_model": embedding.MODEL_NAME,
        "embedding_revision": embedding.HF_REVISION,
        "dimensions": embedding.DIMENSION,
        "indexed_at": indexed_at.astimezone(UTC).isoformat(),
        "study_type": sorted(row.study_type),
    }
    if row.published_date is not None:
        payload["published_year"] = row.published_date.year
    validate_payload(payload)
    return payload


def validate_payload(payload: Mapping[str, Any]) -> None:
    """The allowlist and field types; anything else is refused before it is written (RT6)."""
    if not isinstance(payload, Mapping) or not set(payload) <= PAYLOAD_KEYS:
        raise IndexBuildError("payload-key-not-allowed")
    if payload.get("visibility") != VISIBILITY:
        raise IndexBuildError("payload-not-public")
    if payload.get("status") not in SEARCHABLE_STATUSES:
        raise IndexBuildError("payload-status-invalid")
    if payload.get("source_type") not in KINDS:
        raise IndexBuildError("payload-kind-invalid")
    topics = payload.get("topics", [])
    if not isinstance(topics, list) or not all(
        isinstance(t, str) and _TOPIC.fullmatch(t) for t in topics
    ):
        raise IndexBuildError("payload-topic-invalid")
    study = payload.get("study_type", [])
    if not isinstance(study, list) or not all(
        isinstance(s, str) and _SLUG.fullmatch(s) for s in study
    ):
        raise IndexBuildError("payload-study-type-invalid")
    year = payload.get("published_year")
    if year is not None and (type(year) is not int or not 1800 <= year <= 2200):
        raise IndexBuildError("payload-year-invalid")
    try:
        uuid.UUID(str(payload.get("citation_id")))
    except ValueError:
        raise IndexBuildError("payload-citation-invalid") from None
    if not isinstance(payload.get("text_sha256"), str) or not _HEX64.fullmatch(
        payload["text_sha256"]
    ):
        raise IndexBuildError("payload-hash-invalid")


# ---------------------------------------------------------------------- parity gate


@dataclass(frozen=True)
class ParityGate:
    """A passed parity result for the hosted model against the pinned local copy."""

    model: str
    providers: frozenset[str]
    checked_at: str
    cosine_median: float
    cosine_min: float


def load_parity_gate(research_home: Path, *, model: str = EMBED_MODEL) -> ParityGate:
    """Read and re-check `<research-home>\\ai\\parity-result.json`; ParityGateError if unusable."""
    path = Path(research_home) / PARITY_FILE
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_PARITY_BYTES + 1)
    except FileNotFoundError:
        raise ParityGateError("parity-missing") from None
    except OSError:
        raise ParityGateError("parity-unreadable") from None
    if len(raw) > MAX_PARITY_BYTES:
        raise ParityGateError("parity-invalid")
    try:
        report = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ParityGateError("parity-invalid") from None
    return check_parity_report(report, model=model)


def check_parity_report(report: Any, *, model: str = EMBED_MODEL) -> ParityGate:
    if not isinstance(report, Mapping):
        raise ParityGateError("parity-invalid")
    if report.get("passed") is not True:
        raise ParityGateError("parity-not-passed")
    if report.get("model") != model:
        raise ParityGateError("parity-model-mismatch")
    if (
        report.get("local_repository") != embedding.HF_REPOSITORY
        or report.get("local_revision") != embedding.HF_REVISION
    ):
        raise ParityGateError("parity-local-revision-mismatch")
    if report.get("prefix") != embedding.PASSAGE_PREFIX.strip():
        raise ParityGateError("parity-prefix-mismatch")
    if report.get("normalisation") != "l2-both-sides":
        raise ParityGateError("parity-normalisation-mismatch")
    if report.get("thresholds") != {
        "cosine_median_min": PARITY_MEDIAN_MIN,
        "cosine_min": PARITY_MIN,
        "top_k_same_set": PARITY_TOP_K,
    }:
        raise ParityGateError("parity-thresholds-mismatch")
    try:
        median = float(report["cosine_median"])
        minimum = float(report["cosine_min"])
        passages = report["passages"]
        questions = report["questions"]
        same_set = report["top_k_same_set"]
        top_k = report["top_k"]
    except (KeyError, TypeError, ValueError):
        raise ParityGateError("parity-invalid") from None
    if not all(type(v) is int for v in (passages, questions, same_set, top_k)):
        raise ParityGateError("parity-invalid")
    # The verdict is recomputed from the metrics, not trusted from the file.
    if not (
        math.isfinite(median)
        and math.isfinite(minimum)
        and median >= PARITY_MEDIAN_MIN
        and minimum >= PARITY_MIN
        and top_k == PARITY_TOP_K
        and passages >= PARITY_MIN_PASSAGES
        and questions >= PARITY_MIN_QUESTIONS
        and same_set == questions
    ):
        raise ParityGateError("parity-metrics-below-threshold")
    providers = report.get("providers")
    if (
        not isinstance(providers, list)
        or not providers
        or not all(isinstance(p, str) and spend.PROVIDER_NAME.fullmatch(p) for p in providers)
    ):
        raise ParityGateError("parity-invalid")
    checked = report.get("checked_at")
    if not isinstance(checked, str) or len(checked) > 64:
        raise ParityGateError("parity-invalid")
    return ParityGate(model, frozenset(providers), checked, median, minimum)


# ---------------------------------------------------------------------- dense providers


@dataclass
class HostedStats:
    requests: int = 0
    chunks: int = 0
    cost_usd: Decimal = Decimal(0)
    models: set[str] = field(default_factory=set)
    providers: set[str] = field(default_factory=set)


class HostedBulkEmbedder:
    """Passages through OpenRouter's hosted e5-large, only behind a passed parity gate."""

    def __init__(
        self,
        client: model_client.ModelClient,
        gate: ParityGate,
        *,
        model: str = EMBED_MODEL,
        spot_check: embedding.Embedder | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        if not isinstance(gate, ParityGate) or gate.model != model:
            raise ParityGateError("parity-model-mismatch")
        if client.guard is None or client.prices is None:
            raise HostedEmbedError("spend-control-missing")
        self.client = client
        self.gate = gate
        self.model = model
        self.spot_check = spot_check
        self._now = now
        self.stats = HostedStats()

    def worst_case(self, input_bytes: int) -> Decimal:
        try:
            price = self.client.prices.require(self.model, self._now(), kind="embedding")
            return spend.worst_case_usd(price, max(int(input_bytes), 0), 0)
        except spend.SpendError as error:
            raise HostedEmbedError(error.code) from None

    def check_monthly_total(self, worst_case: Decimal) -> None:
        """All research AI spend this UTC month, job and Ask AI together, against the cap."""
        guard = self.client.guard
        start, end = spend.month_bounds(self._now())
        try:
            spent = guard.ledger.spent(spend.CAPPED_FEATURES, start, end)
        except spend.SpendError as error:
            raise HostedEmbedError(error.code) from None
        if spent + worst_case > guard.caps.monthly_usd:
            raise HostedEmbedError("monthly-total-cap")

    def embed_passages(self, texts: Sequence[str]) -> np.ndarray:
        batch = list(texts)
        if not batch or len(batch) > HOSTED_BATCH:
            raise HostedEmbedError("batch-size-invalid")
        bound = sum(len(t.encode("utf-8")) + _PASSAGE_OVERHEAD for t in batch)
        self.check_monthly_total(self.worst_case(bound))
        try:
            result = self.client.embed_passages(batch, model=self.model)
        except spend.CapReached as error:
            raise HostedEmbedError(f"cap-reached:{error.code}") from None
        except model_client.ModelClientError as error:
            raise HostedEmbedError(f"hosted:{error.code}") from None
        self.stats.requests += result.requests
        self.stats.chunks += len(batch)
        self.stats.cost_usd += result.cost_usd
        self.stats.models.add(result.model)
        provider = result.provider or "unreported"
        self.stats.providers.add(provider)
        if result.provider is not None and result.provider not in self.gate.providers:
            raise HostedEmbedError("provider-not-parity-checked")
        vectors = result.vectors
        if self.spot_check is not None:
            local = self.spot_check.embed_passages([batch[0]])
            cosine = float(np.dot(local[0].astype(np.float64), vectors[0].astype(np.float64)))
            if not math.isfinite(cosine) or cosine < SPOT_CHECK_MIN:
                raise HostedEmbedError("hosted-drift")
        return vectors


# ---------------------------------------------------------------------- indexer

_PENDING_SQL = (
    "SELECT c.chunk_id, c.item_id, c.ordinal, c.locator, c.body, c.language, c.body_sha256,"
    " c.chunking_version, i.canonical_key, i.record_revision, i.kind, i.status, i.study_type,"
    " i.published_date,"
    " COALESCE((SELECT array_agg(t.topic_key ORDER BY t.topic_key) FROM research.item_topic t"
    " WHERE t.item_id = i.item_id), '{}')"
    " FROM research.chunk c JOIN research.item i USING (item_id)"
    " WHERE c.chunking_version = %(version)s AND i.status = ANY(%(statuses)s)"
    " AND (%(full)s OR c.indexed_build IS DISTINCT FROM %(build)s)"
    " AND c.chunk_id > %(after)s ORDER BY c.chunk_id LIMIT %(limit)s"
)
_PENDING_BYTES_SQL = (
    "SELECT count(*), COALESCE(sum(octet_length(c.body)), 0) FROM research.chunk c"
    " JOIN research.item i USING (item_id)"
    " WHERE c.chunking_version = %(version)s AND i.status = ANY(%(statuses)s)"
    " AND (%(full)s OR c.indexed_build IS DISTINCT FROM %(build)s)"
)
_REMOVED_SQL = (
    "SELECT DISTINCT c.item_id FROM research.chunk c JOIN research.item i USING (item_id)"
    " WHERE i.status = ANY(%(removed)s) AND c.indexed_build IS NOT NULL"
)
_ITEM_CHUNKS_SQL = (
    "SELECT item_id, array_agg(chunk_id) FROM research.chunk"
    " WHERE item_id = ANY(%(items)s) AND chunking_version = %(version)s GROUP BY item_id"
)
_SEARCHABLE_COUNT_SQL = (
    "SELECT count(*) FROM research.chunk c JOIN research.item i USING (item_id)"
    " WHERE c.chunking_version = %(version)s AND i.status = ANY(%(statuses)s)"
)
_REFRESH_SQL = (
    "SELECT i.item_id, i.status, i.study_type,"
    " COALESCE((SELECT array_agg(t.topic_key ORDER BY t.topic_key) FROM research.item_topic t"
    " WHERE t.item_id = i.item_id), '{}')"
    " FROM research.item i WHERE i.last_seen_at > %(since)s AND i.status = ANY(%(statuses)s)"
    " AND EXISTS (SELECT 1 FROM research.chunk c WHERE c.item_id = i.item_id"
    " AND c.indexed_build = %(build)s)"
)
_LAST_RUN_SQL = (
    "SELECT max(started_at) FROM research.index_run WHERE build = %(build)s AND outcome = 'done'"
)
_NIL = uuid.UUID(int=0)


@dataclass
class IndexReport:
    run_id: int | None
    build: str
    mode: str
    outcome: str
    alias_switched: bool
    counts: dict[str, Any]
    error_codes: list[str]


def _row(values: Sequence[Any]) -> ChunkRow:
    return ChunkRow(
        chunk_id=values[0],
        item_id=values[1],
        ordinal=values[2],
        locator=values[3],
        body=values[4],
        language=values[5],
        body_sha256=bytes(values[6]),
        chunking_version=values[7],
        canonical_key=values[8],
        record_revision=values[9],
        kind=values[10],
        status=values[11],
        study_type=tuple(values[12] or ()),
        published_date=values[13],
        topics=tuple(values[14] or ()),
    )


def _citation_filter(item_ids: Iterable[uuid.UUID]) -> dict:
    return {"must": [{"key": "citation_id", "match": {"any": sorted(str(i) for i in item_ids)}}]}


class Indexer:
    """Writes `research.chunk` rows into a Qdrant build and records an `index_run`.

    `connect()` returns a psycopg connection as `phi_research_job`. `qdrant` holds the write key.
    `local` embeds passages on the PC; `hosted`, when given, embeds the bulk of a backfill or
    rebuild. On a hosted failure the run continues locally if `fallback_local` is set, otherwise
    it stops and leaves the remaining chunks for the next run (outcome `partial`).
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        qdrant: QdrantClient,
        *,
        local: embedding.Embedder | None,
        hosted: HostedBulkEmbedder | None = None,
        sparse: SparseEncoder | None = None,
        fallback_local: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        batch: int = BATCH,
        progress: Callable[[Mapping[str, int]], None] | None = None,
    ):
        if local is None and hosted is None:
            raise IndexBuildError("no-embedder")
        if not 1 <= batch <= HOSTED_BATCH:
            raise IndexBuildError("batch-invalid")
        self._connect = connect
        self.qdrant = qdrant
        self.local = local
        self.hosted = hosted
        self.sparse = sparse or SparseEncoder()
        self.fallback_local = fallback_local
        self._now = now
        self._batch = batch
        # RESEARCH-LIVE: called after each written batch with `chunks_written` and
        # `chunks_pending` (integers only). A failing callback never stops the index run.
        self._progress = progress

    # ---- helpers

    def _report(self, state: dict) -> None:
        if self._progress is None:
            return
        counts = state["counts"]
        with contextlib.suppress(Exception):
            self._progress(
                {
                    "chunks_written": int(counts["chunks_written"]),
                    "chunks_pending": int(counts.get("chunks_pending", 0)),
                }
            )

    def _dense(
        self, rows: Sequence[ChunkRow], reused: Mapping[uuid.UUID, list[float]], state: dict
    ) -> dict[uuid.UUID, list[float]] | None:
        """Vectors for every row, or None when no embedder may continue."""
        vectors: dict[uuid.UUID, list[float]] = {}
        missing = []
        for row in rows:
            if row.chunk_id in reused:
                vectors[row.chunk_id] = reused[row.chunk_id]
                state["counts"]["dense_reused"] += 1
            else:
                missing.append(row)
        if not missing:
            return vectors
        texts = [row.body for row in missing]
        if self.hosted is not None and state["hosted_ok"]:
            try:
                array = self.hosted.embed_passages(texts)
            except (HostedEmbedError, ParityGateError) as error:
                state["hosted_ok"] = False
                state["errors"].append(f"hosted-stopped:{error.code}"[:128])
                if not (self.fallback_local and self.local is not None):
                    return None
            else:
                state["counts"]["dense_hosted"] += len(missing)
                for row, vector in zip(missing, array, strict=True):
                    vectors[row.chunk_id] = vector.tolist()
                    state["origins"][row.chunk_id] = "hosted"
                return vectors
        if self.local is None:
            return None
        for start in range(0, len(missing), LOCAL_BATCH):
            part = missing[start : start + LOCAL_BATCH]
            array = self.local.embed_passages([row.body for row in part])
            for row, vector in zip(part, array, strict=True):
                vectors[row.chunk_id] = vector.tolist()
                state["origins"][row.chunk_id] = "local"
        state["counts"]["dense_local"] += len(missing)
        return vectors

    def _reusable(self, source: str | None, rows: Sequence[ChunkRow]) -> dict[uuid.UUID, list]:
        """Dense vectors from `source` whose text hash, model and revision still match."""
        if source is None or not rows:
            return {}
        try:
            result = self.qdrant.request(
                "POST",
                _collection_path(source, "/points"),
                {
                    "ids": [str(row.chunk_id) for row in rows],
                    "with_vector": [DENSE],
                    "with_payload": ["text_sha256", "embedding_model", "embedding_revision"],
                },
            )
        except QdrantError as error:
            if error.code == "not-found":
                return {}
            raise
        if not isinstance(result, list) or len(result) > len(rows):
            raise QdrantError("invalid-response")
        wanted = {str(row.chunk_id): row for row in rows}
        reused: dict[uuid.UUID, list] = {}
        for point in result:
            if not isinstance(point, Mapping):
                raise QdrantError("invalid-response")
            row = wanted.get(str(point.get("id")))
            payload = point.get("payload") or {}
            vector = point.get("vector")
            dense = vector.get(DENSE) if isinstance(vector, Mapping) else None
            if (
                row is None
                or payload.get("text_sha256") != row.body_sha256.hex()
                or payload.get("embedding_model") != embedding.MODEL_NAME
                or payload.get("embedding_revision") != embedding.HF_REVISION
                or not isinstance(dense, list)
                or len(dense) != embedding.DIMENSION
            ):
                continue
            array = np.asarray(dense, dtype=np.float64)
            if not np.all(np.isfinite(array)) or abs(np.linalg.norm(array) - 1.0) > 1e-3:
                continue
            reused[row.chunk_id] = [float(v) for v in array]
        return reused

    def _upsert(self, build: str, rows: Sequence[ChunkRow], dense: Mapping, sparse: Sequence[dict]):
        indexed_at = self._now()
        points = []
        for row, sparse_vector in zip(rows, sparse, strict=True):
            vector: dict[str, Any] = {DENSE: dense[row.chunk_id]}
            if sparse_vector["indices"]:
                vector[SPARSE] = sparse_vector
            points.append(
                {
                    "id": str(row.chunk_id),
                    "vector": vector,
                    "payload": build_payload(
                        row, indexed_at=indexed_at, registry_version=row.chunking_version
                    ),
                }
            )
        self.qdrant.request("PUT", _collection_path(build, "/points?wait=true"), {"points": points})

    def _delete_stale(self, build: str, conn, item_ids: set[uuid.UUID], version: str) -> None:
        """Points of these items whose chunk no longer exists (the text was re-chunked)."""
        if not item_ids:
            return
        rows = conn.execute(
            _ITEM_CHUNKS_SQL, {"items": sorted(item_ids), "version": version}
        ).fetchall()
        current = {item: [str(c) for c in chunks] for item, chunks in rows}
        for item in sorted(item_ids):
            self.qdrant.request(
                "POST",
                _collection_path(build, "/points/delete?wait=true"),
                {
                    "filter": {
                        "must": [{"key": "citation_id", "match": {"value": str(item)}}],
                        "must_not": [{"has_id": current.get(item, [])}],
                    }
                },
            )

    def _remove_withdrawn(self, build: str, conn, state: dict) -> None:
        removed = [r[0] for r in conn.execute(_REMOVED_SQL, {"removed": list(REMOVED_STATUSES)})]
        if not removed:
            return
        for start in range(0, len(removed), 256):
            part = removed[start : start + 256]
            self.qdrant.request(
                "POST",
                _collection_path(build, "/points/delete?wait=true"),
                {"filter": _citation_filter(part)},
            )
            conn.execute(
                "UPDATE research.chunk SET indexed_build = NULL, vectorised_at = NULL,"
                " vector_origin = NULL WHERE item_id = ANY(%(items)s)",
                {"items": part},
            )
            conn.commit()
        state["counts"]["items_removed"] += len(removed)

    def _refresh_payloads(self, build: str, conn, state: dict) -> None:
        """Status, topics and study types of already indexed items seen since the last run."""
        since = conn.execute(_LAST_RUN_SQL, {"build": build}).fetchone()[0]
        if since is None:
            return
        rows = conn.execute(
            _REFRESH_SQL,
            {"since": since, "statuses": list(SEARCHABLE_STATUSES), "build": build},
        ).fetchall()
        for item_id, status, study_type, topics in rows:
            payload = {
                "status": status,
                "study_type": sorted(study_type or ()),
                "topics": sorted(topics or ()),
            }
            self.qdrant.request(
                "POST",
                _collection_path(build, "/points/payload?wait=true"),
                {"payload": payload, "filter": _citation_filter([item_id])},
            )
        state["counts"]["items_payload_refreshed"] += len(rows)

    def validate(self, build: str, conn) -> list[str]:
        """Point count equals the registry count; every payload passes the allowlist."""
        errors = []
        expected = conn.execute(
            _SEARCHABLE_COUNT_SQL,
            {"version": chunking.CHUNKING_VERSION, "statuses": list(SEARCHABLE_STATUSES)},
        ).fetchone()[0]
        total = self.qdrant.request(
            "POST", _collection_path(build, "/points/count"), {"exact": True}
        )
        count = total.get("count") if isinstance(total, Mapping) else None
        if count != expected:
            errors.append("validate:point-count-mismatch")
        offset = None
        seen = 0
        while True:
            body: dict[str, Any] = {
                "limit": SCROLL_PAGE,
                "with_payload": True,
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            page = self.qdrant.request("POST", _collection_path(build, "/points/scroll"), body)
            points = page.get("points") if isinstance(page, Mapping) else None
            if not isinstance(points, list) or len(points) > SCROLL_PAGE:
                raise QdrantError("invalid-response")
            for point in points:
                seen += 1
                try:
                    validate_payload((point or {}).get("payload") or {})
                except IndexBuildError as error:
                    errors.append(f"validate:{error.code}")
                    return errors
            offset = page.get("next_page_offset")
            if offset is None or seen > (count or 0) + SCROLL_PAGE:
                break
        return errors

    # ---- run

    def run(
        self,
        *,
        mode: str = "incremental",
        build: str | None = None,
        limit: int | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> IndexReport:
        """Index pending chunks; `full` writes every searchable chunk into `build` and, after
        validation, switches the alias to it (the previous build is kept for rollback).

        `limit` (incremental only, RESEARCH-BATCH): write at most this many chunks; the rest
        stay pending for the next run, `counts["limited"]` says so and the outcome is `done`.

        `stop` (incremental only, RESEARCH-TIMEBOX): asked before each batch is embedded; when
        it says True the run ends there, the chunks not written stay pending for the next run,
        `counts["time_limited"]` says so and the outcome is `done`. A batch already started is
        always finished and recorded.
        """
        if mode not in {"incremental", "full"}:
            raise IndexBuildError("mode-invalid")
        if limit is not None and (type(limit) is not int or limit < 1 or mode != "incremental"):
            raise IndexBuildError("limit-invalid")
        if stop is not None and (not callable(stop) or mode != "incremental"):
            raise IndexBuildError("stop-invalid")
        check_separation(self.qdrant)
        previous = alias_target(self.qdrant)
        if build is None:
            build = previous or COLLECTION
        check_build_name(build)
        full = mode == "full"
        if full and build == previous:
            raise IndexBuildError("full-build-is-live")
        ensure_collection(self.qdrant, build)
        version = chunking.CHUNKING_VERSION
        state: dict[str, Any] = {
            "hosted_ok": self.hosted is not None,
            "errors": [],
            # 0009: where each chunk's new vector was made, until its row is written.
            "origins": {},
            "counts": {
                "chunks_written": 0,
                "dense_local": 0,
                "dense_hosted": 0,
                "dense_reused": 0,
                "items_removed": 0,
                "items_payload_refreshed": 0,
                "sparse_version": SPARSE_VERSION,
                "limited": False,
                "time_limited": False,
            },
        }
        started = self._now()
        with self._connect() as conn:
            run_id = conn.execute(
                "INSERT INTO research.index_run (build, mode, embedding_model, embedding_revision,"
                " dimensions, chunking_version, started_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " RETURNING run_id",
                (
                    build, mode, embedding.MODEL_NAME, embedding.HF_REVISION,
                    embedding.DIMENSION, version, started,
                ),
            ).fetchone()[0]  # fmt: skip
            conn.commit()
            outcome, switched = "failed", False
            try:
                params = {
                    "version": version,
                    "statuses": list(SEARCHABLE_STATUSES),
                    "full": full,
                    "build": build,
                }
                pending, pending_bytes = conn.execute(_PENDING_BYTES_SQL, params).fetchone()
                state["counts"]["chunks_pending"] = int(pending)
                if self.hosted is not None and pending:
                    try:
                        worst = self.hosted.worst_case(
                            int(pending_bytes) + int(pending) * _PASSAGE_OVERHEAD
                        )
                        state["counts"]["hosted_worst_case_usd"] = str(worst)
                        self.hosted.check_monthly_total(worst)
                    except HostedEmbedError as error:
                        state["hosted_ok"] = False
                        state["errors"].append(f"hosted-refused:{error.code}"[:128])
                        if not (self.fallback_local and self.local is not None):
                            raise
                if not full:
                    self._remove_withdrawn(build, conn, state)
                    self._refresh_payloads(build, conn, state)
                reuse_source = previous if full and previous != build else None
                after = _NIL
                stopped = False
                while True:
                    size = self._batch
                    if limit is not None:
                        size = min(size, limit - state["counts"]["chunks_written"])
                        if size <= 0:
                            counts = state["counts"]
                            counts["limited"] = counts["chunks_written"] < counts["chunks_pending"]
                            break
                    rows = [
                        _row(r)
                        for r in conn.execute(
                            _PENDING_SQL, {**params, "after": after, "limit": size}
                        ).fetchall()
                    ]
                    if not rows:
                        break
                    if stop is not None and stop():
                        # RESEARCH-TIMEBOX: these rows and the rest wait for the next run.
                        state["counts"]["time_limited"] = True
                        break
                    after = rows[-1].chunk_id
                    reused = self._reusable(reuse_source, rows)
                    dense = self._dense(rows, reused, state)
                    if dense is None:
                        stopped = True
                        break
                    sparse = self.sparse.passages(
                        [row.body for row in rows], [row.language for row in rows]
                    )
                    if not full:
                        self._delete_stale(build, conn, {row.item_id for row in rows}, version)
                    self._upsert(build, rows, dense, sparse)
                    # 0009: when each vector was written, and where it was made. A vector reused
                    # from the previous build keeps the origin its chunk already has.
                    origins = state["origins"]
                    conn.execute(
                        "UPDATE research.chunk c SET indexed_build = %(build)s,"
                        " vectorised_at = %(at)s, vector_origin = COALESCE(o.origin, c.vector_origin)"
                        " FROM unnest(%(ids)s::uuid[], %(origins)s::text[]) AS o(chunk_id, origin)"
                        " WHERE c.chunk_id = o.chunk_id",
                        {"build": build, "at": self._now(),
                         "ids": [row.chunk_id for row in rows],
                         "origins": [origins.pop(row.chunk_id, None) for row in rows]},
                    )  # fmt: skip
                    conn.commit()
                    state["counts"]["chunks_written"] += len(rows)
                    self._report(state)
                if stopped:
                    outcome = "partial"
                else:
                    errors = self.validate(build, conn) if full else []
                    state["errors"].extend(errors)
                    if full and not errors:
                        switch_alias(self.qdrant, build)
                        switched = True
                        state["counts"]["previous_build"] = previous
                    elif not full and previous is None:
                        switch_alias(self.qdrant, build)
                        switched = True
                    outcome = "partial" if errors or state["errors"] else "done"
            except (IndexBuildError, embedding.EmbeddingError) as error:
                state["errors"].append(str(getattr(error, "code", "error"))[:128])
                outcome = "failed"
            finally:
                if self.hosted is not None:
                    stats = self.hosted.stats
                    state["counts"].update(
                        {
                            "hosted_requests": stats.requests,
                            "hosted_chunks": stats.chunks,
                            "hosted_cost_usd": str(stats.cost_usd),
                            "hosted_models": sorted(stats.models),
                            "hosted_providers": sorted(stats.providers),
                            "parity_checked_at": self.hosted.gate.checked_at,
                        }
                    )
                from psycopg.types.json import Jsonb

                conn.rollback()
                conn.execute(
                    "UPDATE research.index_run SET finished_at = %s, outcome = %s, counts = %s,"
                    " error_codes = %s, alias_switched = %s WHERE run_id = %s",
                    (
                        max(self._now(), started), outcome, Jsonb(state["counts"]),
                        _codes(state["errors"]), switched, run_id,
                    ),
                )  # fmt: skip
                conn.commit()
        return IndexReport(
            run_id, build, mode, outcome, switched, state["counts"], _codes(state["errors"])
        )


_CODE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,127}")


def _codes(errors: Sequence[str]) -> list[str]:
    out = []
    for code in errors:
        text = re.sub(r"[^a-z0-9_.:-]", "-", str(code).lower())[:128]
        if _CODE.fullmatch(text) and text not in out:
            out.append(text)
    return out[:500]
