"""The Ask me owner index: journal notes and document text, embedded and sealed on this PC.

Design: docs/architecture/ASK_ME.md section 3 (with C2, C5, C12 and N1), section 7.1 (the
``askme_chunk`` and ``askme_index_state`` tables of migration ``0013_askme``), ADR-022.

What it does
------------
* **Sources.** Journal entries (text and tags; one chunk per entry, split at 400 model tokens
  with a 60-token overlap when longer) and clinical documents (the text of each page, then
  400-token windows). Ask me turns are never indexed. Results, Apple Health, medicines and the
  profile are structured queries elsewhere (``askme/context.py``).
* **Text from the ``ocr`` service only (N1).** The document is decrypted into memory and its
  bytes go through the :mod:`api.ocr_service` client with the ``background`` priority:
  ``/v1/text`` first, ``/v1/ocr`` (``pt-BR`` then ``en-US``) only when there is no text layer.
  ``/v1/render`` is never called. Nothing is written to a file here. ``method`` is ``text`` or
  ``ocr`` from the endpoint called, never from the response.
* **Service output is untrusted (3.2).** In order: the client's own response cap (a refused
  reply is ``failed``); at most 20,000 characters a page and 400,000 a document (``too_large``);
  UTF-8 with replacement, NFKC, and removal of control and format characters other than newline
  and tab; then the header and footer rules. Redaction and the fail-closed scan run later, at
  send time (``askme/identifiers.py``, 4.4).
* **Header and footer zones (H1.2, security re-check item 1)** are dropped before chunking and
  are never sealed, embedded or kept: every line found on two or more pages (folded, fuzzy
  equality at a normalised edit-distance ratio of 0.85 or more); on page 1 every line up to the
  later of the first result line found by ``clinical_exams.classify_exam_text`` and non-empty
  line 12; and, when the repeated-line rule removed none of the last 6 non-empty lines of the
  last page, those 6 lines.
* **Local embedder only.** ``research.embedding.E5Embedder`` (``passage: `` and ``query: ``
  prefixes, L2 normalisation) on the pinned local e5-large; nothing goes to a hosted API, and
  ``research.index`` (Qdrant) is not imported.
* **Sealing.** AES-256-GCM under the key purpose ``pg askme index v1``. AAD is ``chunk_id ||
  'askme vector' | 'askme text' || source id || source_stamp``. The vector is 1,024 float32 little
  endian (4,124 bytes sealed). The text is a small JSON object (text, method, tags).
* **Freshness (3.3).** Stamps: a journal entry's ``revision``; a document's ``updated_at`` (UTC,
  microseconds). A pass indexes at most 20 stale sources, journal first. New chunks are inserted
  and the source's old chunks deleted in one transaction, after the stamp is checked again. A
  pass yields to interactive imports (C12), stops after 120 seconds of OCR time, and stops with
  the documents still pending when the service is unreachable, busy or answers an error. Only a
  refused, oversized or malformed reply makes a document ``failed``. A document that stops
  ``STALL_ATTEMPTS`` passes with a service error or a stall (a read timeout, or the worker
  hanging up twice) is skipped for the rest of the process and stays pending; a service that is
  simply down never counts against a document.
* **Search (3.6).** Exact cosine over an in-memory cache of the unsealed vectors, keyed by a
  change token (``count(*)``, ``max(indexed_at)`` and the sum of the chunk IDs' low 32 bits)
  read before every search. Text is unsealed only for the hits returned.

Public API (ASKME-06 and ASKME-09): :class:`OwnerIndex` (``search``, ``index_recent_journal``,
``run_pass``, ``rebuild``, ``status``), :class:`IndexThread` (``start``, ``stop``, ``wake``,
``request_rebuild``), :class:`PgIndexRepository` and :class:`ServiceOcr`.

Nothing here logs or raises with a value: log lines carry fixed codes and counts only.
"""

from __future__ import annotations

import json
import logging
import math
import re
import secrets
import threading
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from typing import Any, NamedTuple, Protocol
from uuid import UUID

import numpy as np
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import clinical_exams, ocr_service
from ..localdb.config import derive_key
from ..localdb.contracts import LocalStorageError
from ..research import embedding
from ..research.chunking import split_sentences

log = logging.getLogger("phi.askme.index")

# --------------------------------------------------------------------------- constants

KEY_PURPOSE = "pg askme index v1"
MODEL_TAG = "me5l1024"
CHUNK_VERSION = "k1"
JOURNAL = "journal"
DOCUMENT = "document"
KINDS = frozenset({JOURNAL, DOCUMENT})
METHOD_TEXT = "text"
METHOD_OCR = "ocr"

INDEXED = "indexed"
NO_TEXT = "no_text"
TOO_LARGE = "too_large"
FAILED = "failed"
OUTCOMES = (INDEXED, NO_TEXT, TOO_LARGE, FAILED)

# Pass stop reasons (PassReport.outcome).
DONE = "done"
LIMIT = "limit"
BUSY = "busy"
UNREACHABLE = "unreachable"
BUDGET = "budget"
NO_EMBEDDER = "embedder_unavailable"
STOPPED = "stopped"
STORAGE = "storage"
RUNNING = "running"
ERROR = "error"

POLL_SECONDS = 60.0
SOURCES_PER_PASS = 20
OCR_BUDGET_SECONDS = 120.0
INTERACTIVE_WAIT_SECONDS = 30.0
_YIELD_STEP_SECONDS = 0.25
RECENT_LIMIT = 5
RECENT_BUDGET_SECONDS = 3.0
# A document that stops this many passes with a service error or a stall is skipped for the
# rest of the process (it stays pending), so it cannot block the documents behind it.
STALL_ATTEMPTS = 3
OCR_LANGUAGES = ("pt-BR", "en-US")

MAX_PAGE_CHARS = 20_000
MAX_DOCUMENT_CHARS = 400_000
#: Non-empty lines in one document after cleaning; more is ``too_large`` (bounds the zone rules).
MAX_DOCUMENT_LINES = 8_000
#: Lines longer than this are compared exactly, never fuzzily (bounds the edit-distance work).
MAX_FUZZY_LINE = 400
#: Edit-distance cells for one document's repeated-line rule; more is ``too_large``.
MAX_FUZZY_CELLS = 4_000_000
REPEAT_RATIO = 0.85
HEADER_FLOOR_LINES = 12
FOOTER_LINES = 6
_RESULT_LOOKAHEAD = 5

WINDOW_TOKENS = 400
OVERLAP_TOKENS = 60
#: Hard per-chunk cap, below the model's 512 tokens with room for the prefix (as research c1).
MAX_CHUNK_TOKENS = 480
MAX_CHUNKS_PER_SOURCE = 400
EMBED_BATCH = 32

_NONCE_BYTES = 12
_TAG_BYTES = 16
VECTOR_BYTES = embedding.DIMENSION * 4
SEALED_VECTOR_BYTES = VECTOR_BYTES + _NONCE_BYTES + _TAG_BYTES  # askme_chunk_vector_enc_check
MAX_SEALED_TEXT = 8_220  # askme_chunk_text_enc_check
MAX_TEXT_PLAIN = MAX_SEALED_TEXT - _NONCE_BYTES - _TAG_BYTES
_VECTOR_LABEL = b"askme vector"
_TEXT_LABEL = b"askme text"

SEARCH_LIMIT = 8
MAX_QUESTION_CHARS = embedding.MAX_QUERY_CHARS
MAX_CACHED_CHUNKS = 15_000
#: The free-text relevance floor (3.6), frozen by ASKME-05 on 12 December 2026 on the synthetic
#: benchmark ``tests/fixtures/askme/benchmark.json`` (60 questions, English and Portuguese) with
#: the pinned local e5-large and its tokenizer. Lead decision (12 Dec 2026): minimisation over
#: recall. At 0.81 recall@5 is 0.8533 (0.9233 unfloored) and 3 of 10 unanswerable questions
#: return a hit, against 9 of 10 at 0.78, the 2-point rule's value. HS-BATCH-2 F-m10 re-measured
#: it on benchmark v2 (519 chunks, 34 unanswerable): at 0.81 alone 21 of 34 return a hit; with
#: the selection below 4 of 34, recall@5 0.7833 (0.9133 unfloored). See the ``frozen`` block.
FREE_TEXT_FLOOR = 0.81
#: HS-BATCH-2 F-m10, free-text selection after the floor (``select_free_text``). (a) A hit needs
#: at least one content word of the question(s) (accent-folded, at least
#: ``FREE_TEXT_MIN_WORD`` characters, not in ``FREE_TEXT_STOPWORDS``, not only digits) to start
#: a word of its text or tags. (b) When the best remaining hit scores below
#: ``floor + FREE_TEXT_LOW_MARGIN``, at most ``FREE_TEXT_LOW_MAX`` hits are kept. Both apply to
#: each ``search`` call (Ask me searches notes and documents in separate calls).
FREE_TEXT_MIN_WORD = 4
FREE_TEXT_LOW_MARGIN = 0.03
FREE_TEXT_LOW_MAX = 2


#: Folded English, Portuguese and Spanish function words and question words that say nothing
#: about a note's topic ("notes", "anotei", "happened"). Only words of 4 or more characters
#: matter here.
def _word_set(text: str) -> frozenset[str]:
    return frozenset(text.split())


FREE_TEXT_STOPWORDS = _word_set(
    "about above after again also among anything around because been before being below "
    "between both could does doing done down during each else ever every everything find "
    "found from further give have having here into just know last list many more most much "
    "only other over please regarding remember same says said show showed shows some "
    "something such tell than that their them then there these they this those through "
    "time times under until very want what when where which while will with would your "
    "yours mine myself note notes noted journal entry entries document documents record "
    "records recorded write wrote written writing mention mentioned happen happened "
    "anything logged "
    "sobre quando onde qual quais como isso isto esse essa este esta aquele aquela minha "
    "minhas meus para pela pelo pelas pelos porque mais menos muito muita depois antes "
    "entre desde ainda tive teve tenho foram estava estou algo alguma algum coisa anotei "
    "anotou anotado anotada anotacao anotacoes nota notas escrevi escreveu registro "
    "registrei registrado diario documento documentos disse dizem mostra mostrou "
    "aconteceu fiquei fazer vezes tudo"
    " cuando donde cual cuales esto tuve tengo tiene alguna alguno anote escribi dice dijo "
    "muestra paso despues"
)

_STAMP = re.compile(r"[0-9A-Za-z:.+-]{1,40}")


# --------------------------------------------------------------------------- records


@dataclass(frozen=True)
class JournalSource:
    entry_id: UUID
    stamp: str
    entry_date: date
    #: None when the sealed entry could not be opened.
    text: str | None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentSource:
    document_id: UUID
    stamp: str
    media_type: str
    document_date: date | None
    category: str


@dataclass(frozen=True)
class SealedChunk:
    chunk_id: UUID
    ordinal: int
    page: int | None
    vector_enc: bytes
    text_enc: bytes


@dataclass(frozen=True)
class StoredVector:
    chunk_id: UUID
    kind: str
    source_id: UUID
    stamp: str
    ordinal: int
    page: int | None
    source_date: date | None
    category: str | None
    vector_enc: bytes


@dataclass(frozen=True)
class StoredText:
    chunk_id: UUID
    kind: str
    source_id: UUID
    stamp: str
    text_enc: bytes


@dataclass(frozen=True)
class Hit:
    """One free-text hit for ``askme/context.py``. ``text`` is unredacted: redact before use."""

    chunk_id: str
    kind: str  # "journal" or "document"
    source_id: str  # 32 hexadecimal characters
    page: int | None
    ordinal: int
    source_date: str | None  # ISO date of the entry or document, or None
    category: str | None  # document category ("lab", "imaging", ...); None for journal
    method: str | None  # "text" or "ocr" for documents; None for journal
    score: float
    text: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchResult:
    #: False when the local model could not be loaded: free-text search is off for the turn.
    available: bool
    hits: list[Hit] = field(default_factory=list)


@dataclass
class PassReport:
    outcome: str
    journal_indexed: int = 0
    documents: Counter = field(default_factory=Counter)
    ocr_seconds: float = 0.0

    @property
    def sources(self) -> int:
        return self.journal_indexed + sum(self.documents.values())


class _Stop(Exception):
    """Ends a pass early; ``code`` is one of the stop reasons. Pending sources stay pending.

    ``counts`` is True when the document being read may be the cause (a service ``error``, or
    a stalled ``unreachable``); those stops count towards ``STALL_ATTEMPTS``.
    """

    def __init__(self, code: str, *, counts: bool = False):
        super().__init__(code)
        self.code = code
        self.counts = counts


class _TooLarge(Exception):
    pass


# --------------------------------------------------------------------------- interfaces


class IndexRepository(Protocol):
    """``askme_chunk`` and ``askme_index_state`` plus the sources, read and written directly.

    Every method is one transaction. ``stale_*`` return sources in a stable order, skipping the
    IDs given; ``replace_*`` check the source's current stamp inside the write transaction and
    return False (writing nothing) when it changed or the source is gone.
    """

    def stale_journal(
        self, *, limit: int, skip: Collection[UUID], changed_within: float | None = None
    ) -> list[JournalSource]: ...

    def stale_documents(self, *, limit: int, skip: Collection[UUID]) -> list[DocumentSource]: ...

    def document_bytes(self, document_id: UUID) -> bytes | None: ...

    def replace_journal(self, entry_id: UUID, stamp: str, chunks: list[SealedChunk]) -> bool: ...

    def replace_document(
        self, document_id: UUID, stamp: str, outcome: str, chunks: list[SealedChunk]
    ) -> bool: ...

    def change_token(self) -> tuple: ...

    def load_vectors(self, *, limit: int) -> tuple[tuple, list[StoredVector]]: ...

    def chunk_texts(self, chunk_ids: Sequence[UUID]) -> list[StoredText]: ...

    def clear(self) -> None: ...

    def counts(self) -> dict[str, int]: ...


class OcrPort(Protocol):
    """The two ``ocr`` service calls the indexer may make.

    Each returns ``(value or None, reason)`` with ``reason`` from ``ocr_service.REASONS``
    (``ocr_service.stalled(reason)`` marks a stalled ``unreachable``); neither raises
    ``ocr_service.OcrServiceBusy``.
    """

    def text(self, data: bytes, *, timeout: float) -> tuple[list[str] | None, str]: ...

    def ocr(self, data: bytes, *, language: str, timeout: float) -> tuple[str | None, str]: ...


class ServiceOcr:
    """:class:`OcrPort` over the :mod:`api.ocr_service` client, ``background`` priority.

    The client's reason tells an unreachable or busy service (the document stays pending) from
    a refused, oversized or malformed reply (the document is ``failed``).
    """

    def text(self, data: bytes, *, timeout: float) -> tuple[list[str] | None, str]:
        reading, reason = ocr_service.remote_text_result(
            data, mode="layout", timeout=timeout, priority=ocr_service.BACKGROUND
        )
        return (list(reading.pages) if reading is not None else None), reason

    def ocr(self, data: bytes, *, language: str, timeout: float) -> tuple[str | None, str]:
        return ocr_service.remote_ocr_result(
            data, language=language, timeout=timeout, priority=ocr_service.BACKGROUND
        )


# A reply the service refused or that the client could not use: the document is ``failed``.
_FAILED_REASONS = frozenset(
    {ocr_service.Reason.REFUSED, ocr_service.Reason.OVERSIZED, ocr_service.Reason.MALFORMED}
)
# The service is not there or has no slot: the pass stops and the document stays pending.
# Any other reason (``error``: another status or a protocol error) stops the pass as ERROR,
# also leaving the document pending.
_PENDING_STOPS = {ocr_service.Reason.UNREACHABLE: UNREACHABLE, ocr_service.Reason.BUSY: BUSY}


# --------------------------------------------------------------------------- cleaning

_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_SURROGATES = re.compile("[\ud800-\udfff]")
_LINE_BREAKS = str.maketrans({"\r": "\n", "\u2028": "\n", "\u2029": "\n"})


def clean_text(value: str) -> str:
    """3.2 step 3: UTF-8 with replacement, NFKC, no control or format characters but \\n, \\t.

    Format characters (zero-width spaces, bidirectional overrides, soft hyphens) go too, so they
    cannot split an identifier past the send-time scan.
    """
    # A JSON reply may carry lone surrogates ("\\ud800"); each becomes one replacement character.
    value = _SURROGATES.sub("\ufffd", value)
    value = unicodedata.normalize("NFKC", value.replace("\r\n", "\n")).translate(_LINE_BREAKS)
    return "".join(
        char
        for char in value
        if char in "\n\t" or unicodedata.category(char) not in _REMOVED_CATEGORIES
    )


def _within_caps(pages: Sequence[str]) -> bool:
    return (
        all(len(page) <= MAX_PAGE_CHARS for page in pages)
        and sum(len(page) for page in pages) <= MAX_DOCUMENT_CHARS
    )


# --------------------------------------------------------------------------- zone rules


def _fold_line(line: str) -> str:
    return " ".join(clinical_exams.fold_text(line).split())


def _bounded_distance(left: str, right: str, limit: int, budget: list[int]) -> int:
    """Levenshtein distance, or ``limit + 1`` once it must exceed ``limit`` (banded)."""
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for row, char in enumerate(left, start=1):
        low, high = max(1, row - limit), min(len(right), row + limit)
        current = [limit + 1] * (len(right) + 1)
        current[0] = row if row <= limit else limit + 1
        best = current[0]
        for column in range(low, high + 1):
            cost = 0 if right[column - 1] == char else 1
            value = min(previous[column] + 1, current[column - 1] + 1, previous[column - 1] + cost)
            current[column] = value
            best = min(best, value)
        budget[0] -= high - low + 1
        if budget[0] < 0:
            raise _TooLarge
        if best > limit:
            return limit + 1
        previous = current
    return previous[len(right)]


def _similar(left: str, right: str, budget: list[int]) -> bool:
    longest = max(len(left), len(right))
    limit = math.floor((1 - REPEAT_RATIO) * longest + 1e-9)
    if limit == 0 or longest > MAX_FUZZY_LINE:
        return left == right
    return _bounded_distance(left, right, limit, budget) <= limit


def _grams(value: str) -> set[str]:
    return {value[index : index + 3] for index in range(len(value) - 2)}


def _repeated(folded_pages: Sequence[Sequence[str]]) -> set[str]:
    """Folded lines that appear on two or more pages, with fuzzy equality (ratio >= 0.85).

    Candidates come from a 3-gram prefix filter: two lines within edit distance k share at least
    ``|grams| - 3k`` distinct 3-grams, so they share one of each line's rarest ``3k + 1`` grams.
    Lines too short or too repetitive for the filter are compared with every line of a
    compatible length. Exact repeats need no comparison.
    """
    pages_of: dict[str, set[int]] = defaultdict(set)
    for number, lines in enumerate(folded_pages):
        for line in lines:
            if line:
                pages_of[line].add(number)
    found = {line for line, pages in pages_of.items() if len(pages) >= 2}
    if len(folded_pages) < 2:
        return found
    budget = [MAX_FUZZY_CELLS]
    lines = sorted(pages_of)
    grams = {line: _grams(line) for line in lines}
    frequency = Counter(gram for line in lines for gram in grams[line])
    index: dict[str, list[str]] = defaultdict(list)
    unfiltered: list[str] = []
    for line in lines:
        if len(line) > MAX_FUZZY_LINE:
            continue
        # The largest edit distance any partner of this line may be at (partner up to 1/0.85 x).
        widest = math.floor((1 - REPEAT_RATIO) * len(line) / REPEAT_RATIO + 1e-9)
        needed = len(grams[line]) - 3 * widest
        if widest == 0:
            continue  # only exact repeats, already found
        candidates: set[str] = set()
        if needed <= 0:
            candidates.update(
                other for other in unfiltered if abs(len(other) - len(line)) <= widest
            )
            unfiltered.append(line)
        else:
            prefix = sorted(grams[line], key=lambda gram: (frequency[gram], gram))
            prefix = prefix[: len(grams[line]) - needed + 1]
            for gram in prefix:
                candidates.update(index[gram])
            for gram in prefix:
                index[gram].append(line)
            candidates.update(
                other for other in unfiltered if abs(len(other) - len(line)) <= widest
            )
        for other in candidates:
            if len(pages_of[line] | pages_of[other]) < 2:
                continue
            if _similar(line, other, budget):
                found.add(line)
                found.add(other)
    return found


def _has_value(line: str, value: str) -> bool:
    return (
        bool(value)
        and re.search(rf"(?<![0-9A-Za-z.,]){re.escape(value)}(?![0-9A-Za-z])", line) is not None
    )


def first_result_line(lines: Sequence[str]) -> int | None:
    """Index of page 1's first result line found by ``classify_exam_text``, or None.

    A result is a candidate row of the page; its line is the first line naming the test (by the
    alias the classifier matched) whose own line, or one of the next 5, prints its value.
    """
    page = "\n".join(lines)
    try:
        findings = clinical_exams.classify_exam_text(page)
    except (ValueError, RecursionError):
        return None
    aliases = {
        exam.get("key"): [alias for alias in exam.get("aliases") or [] if alias]
        for exam in findings.get("exams") or []
        if isinstance(exam, dict)
    }
    folded = [clinical_exams.fold_text(line) for line in lines]
    best: int | None = None
    for candidate in findings.get("candidates") or []:
        if candidate.get("source_page") != 1:
            continue
        names = aliases.get(candidate.get("exam_key")) or []
        value = str(candidate.get("value") or "")
        patterns = [re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])") for name in names]
        for number, text in enumerate(folded):
            if not any(pattern.search(text) for pattern in patterns):
                continue
            stop = min(len(lines), number + _RESULT_LOOKAHEAD + 1)
            row = next((k for k in range(number, stop) if _has_value(lines[k], value)), None)
            if row is not None:
                best = row if best is None else min(best, row)
                break
    return best


def drop_zones(pages: Sequence[str]) -> list[str]:
    """Each page with its header and footer zones removed (3.2); see the module doc.

    Raises ``_TooLarge`` when the document has more lines than the rules are bounded for.
    """
    lines = [page.split("\n") for page in pages]
    if not lines:
        return []
    if sum(1 for page in lines for line in page if line.strip()) > MAX_DOCUMENT_LINES:
        raise _TooLarge
    folded = [[_fold_line(line) for line in page] for page in lines]
    repeated = _repeated(folded)
    drop = [[bool(text) and text in repeated for text in page] for page in folded]

    first = lines[0]
    filled = [number for number, line in enumerate(first) if line.strip()]
    floor = filled[HEADER_FLOOR_LINES - 1] if len(filled) >= HEADER_FLOOR_LINES else len(first) - 1
    result = first_result_line(first)
    cut = max(floor, result if result is not None else -1)
    for number in range(cut + 1):
        drop[0][number] = True

    last = len(lines) - 1
    tail = [number for number, line in enumerate(lines[last]) if line.strip()][-FOOTER_LINES:]
    if not any(folded[last][number] in repeated for number in tail):
        for number in tail:
            drop[last][number] = True
    return [
        "\n".join(line for line, dropped in zip(page, marks, strict=True) if not dropped)
        for page, marks in zip(lines, drop, strict=True)
    ]


# --------------------------------------------------------------------------- chunking

TokenCounter = Callable[[str], int]


def approximate_tokens(text: str) -> int:
    """A conservative stand-in for the e5 tokenizer: one token per 3 characters, at least 1.

    Production passes ``embedding.load_token_counter`` (the model's own tokenizer).
    """
    return max(1, math.ceil(len(text) / 3))


def _payload(text: str, method: str | None, tags: Sequence[str]) -> bytes:
    body: dict[str, Any] = {"v": 1, "text": text, "method": method}
    if tags:
        body["tags"] = list(tags)
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _halves(text: str) -> list[str]:
    middle = len(text) // 2
    space = text.rfind(" ", 0, middle + 1)
    cut = space if space > middle // 2 else middle
    return [part for part in (text[:cut].strip(), text[cut:].strip()) if part]


class _Chunker:
    def __init__(self, count: TokenCounter, method: str | None, tags: Sequence[str]):
        self._count_fn = count
        self.method = method
        self.tags = tuple(tags)

    def count(self, text: str) -> int:
        value = self._count_fn(text)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise _TooLarge
        return value

    def _fits(self, text: str) -> bool:
        return (
            self.count(text) <= MAX_CHUNK_TOKENS
            and len(_payload(text, self.method, self.tags)) <= MAX_TEXT_PLAIN
            and len(text) <= embedding.MAX_PASSAGE_CHARS
        )

    def fit(self, text: str) -> list[str]:
        if self._fits(text):
            return [text]
        parts = _halves(text)
        if len(parts) < 2 and len(text) <= 1:
            return parts
        return [piece for part in parts for piece in self.fit(part)]

    def pieces(self, units: Sequence[str]) -> list[tuple[str, int]]:
        found = []
        for unit in units:
            tokens = self.count(unit)
            if tokens <= WINDOW_TOKENS:
                found.append((unit, tokens))
                continue
            words, current, total = unit.split(), [], 0
            for word in words:
                size = self.count(word)
                if current and total + size > WINDOW_TOKENS:
                    found.append((" ".join(current), total))
                    current, total = [], 0
                current.append(word)
                total += size
            if current:
                found.append((" ".join(current), total))
        return found

    def windows(self, units: Sequence[str], joiner: str) -> list[str]:
        pieces = self.pieces([unit for unit in units if unit.strip()])
        chunks: list[str] = []
        start = 0
        while start < len(pieces):
            end, total = start, 0
            while end < len(pieces) and (end == start or total + pieces[end][1] <= WINDOW_TOKENS):
                total += pieces[end][1]
                end += 1
            chunks.extend(self.fit(joiner.join(text for text, _ in pieces[start:end]).strip()))
            if len(chunks) > MAX_CHUNKS_PER_SOURCE:
                raise _TooLarge
            if end >= len(pieces):
                break
            back, overlap = end, 0
            while back - 1 > start and overlap + pieces[back - 1][1] <= OVERLAP_TOKENS:
                back -= 1
                overlap += pieces[back][1]
            start = back
        return [chunk for chunk in chunks if chunk]


def chunk_journal(text: str, tags: Sequence[str], count: TokenCounter) -> list[str]:
    """One chunk per entry; 400-token windows with 60 tokens of overlap when longer."""
    chunker = _Chunker(count, None, tags)
    clean = clean_text(text).strip()
    if not clean:
        return []
    return chunker.windows(split_sentences(clean), " ")


def chunk_pages(pages: Sequence[str], method: str, count: TokenCounter) -> list[tuple[int, str]]:
    """``(page number, chunk text)``: by page, then 400-token windows of whole lines."""
    chunker = _Chunker(count, method, ())
    found: list[tuple[int, str]] = []
    for number, page in enumerate(pages, start=1):
        lines = [" ".join(line.split()) for line in page.split("\n")]
        for chunk in chunker.windows(lines, "\n"):
            found.append((number, chunk))
            if len(found) > MAX_CHUNKS_PER_SOURCE:
                raise _TooLarge
    return found


# --------------------------------------------------------------------------- sealing


class Sealer:
    """AES-256-GCM under ``pg askme index v1``, with the 7.1 associated data."""

    def __init__(self, root_key: bytes):
        self._cipher = AESGCM(derive_key(root_key, KEY_PURPOSE))

    @staticmethod
    def _aad(chunk_id: UUID, label: bytes, source_id: UUID, stamp: str) -> bytes:
        if not _STAMP.fullmatch(stamp):
            raise ValueError("stamp")
        return chunk_id.bytes + label + source_id.bytes + stamp.encode("ascii")

    def _seal(self, plain: bytes, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, plain, aad)

    def _open(self, sealed: bytes, aad: bytes) -> bytes | None:
        sealed = bytes(sealed)
        if len(sealed) <= _NONCE_BYTES + _TAG_BYTES:
            return None
        try:
            return self._cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], aad)
        except InvalidTag:
            return None

    def seal_vector(self, chunk_id, source_id, stamp, vector: np.ndarray) -> bytes:
        plain = np.asarray(vector, dtype="<f4").tobytes()
        if len(plain) != VECTOR_BYTES:
            raise ValueError("vector")
        return self._seal(plain, self._aad(chunk_id, _VECTOR_LABEL, source_id, stamp))

    def open_vector(self, chunk_id, source_id, stamp, sealed: bytes) -> np.ndarray | None:
        if len(sealed) != SEALED_VECTOR_BYTES:
            return None
        plain = self._open(sealed, self._aad(chunk_id, _VECTOR_LABEL, source_id, stamp))
        if plain is None or len(plain) != VECTOR_BYTES:
            return None
        vector = np.frombuffer(plain, dtype="<f4").astype(np.float32)
        norm = float(np.linalg.norm(vector)) if np.all(np.isfinite(vector)) else 0.0
        return vector if abs(norm - 1.0) <= 1e-3 else None

    def seal_text(self, chunk_id, source_id, stamp, plain: bytes) -> bytes:
        if not 0 < len(plain) <= MAX_TEXT_PLAIN:
            raise ValueError("text")
        return self._seal(plain, self._aad(chunk_id, _TEXT_LABEL, source_id, stamp))

    def open_text(self, chunk_id, source_id, stamp, sealed: bytes) -> dict | None:
        if not _NONCE_BYTES + _TAG_BYTES < len(sealed) <= MAX_SEALED_TEXT:
            return None
        plain = self._open(sealed, self._aad(chunk_id, _TEXT_LABEL, source_id, stamp))
        try:
            body = json.loads(plain) if plain is not None else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        if (
            not isinstance(body, dict)
            or body.get("v") != 1
            or not isinstance(body.get("text"), str)
            or body.get("method") not in (None, METHOD_TEXT, METHOD_OCR)
            or not isinstance(body.get("tags", []), list)
            or not all(isinstance(tag, str) for tag in body.get("tags", []))
        ):
            return None
        return body


# --------------------------------------------------------------------------- the index


class _Cache(NamedTuple):
    token: tuple
    matrix: np.ndarray
    entries: list[StoredVector]


class _Model:
    """An embedder object, or a zero-argument loader of one, loaded once on first use.

    A failed load is retried after ``RETRY_SECONDS`` (loading hashes the 2.2 GB weights).
    """

    RETRY_SECONDS = 600.0

    def __init__(self, value: Any, clock: Callable[[], float]):
        self._lock = threading.Lock()
        self._clock = clock
        self._loader = None
        self._model = None
        self._failed_at: float | None = None
        if hasattr(value, "embed_passages") and hasattr(value, "embed_queries"):
            self._model = value
        elif callable(value):
            self._loader = value

    def state(self) -> str:
        """``loaded``, ``not_loaded`` or ``unavailable``; never loads."""
        if self._model is not None:
            return "loaded"
        return (
            "not_loaded"
            if self._loader is not None and self._failed_at is None
            else ("unavailable")
        )

    def __call__(self) -> Any | None:
        if self._model is not None or self._loader is None:
            return self._model
        with self._lock:
            if self._model is None and (
                self._failed_at is None or self._clock() - self._failed_at >= self.RETRY_SECONDS
            ):
                try:
                    self._model = self._loader()
                    self._failed_at = None
                except (embedding.ModelIntegrityError, ImportError, OSError, RuntimeError):
                    self._failed_at = self._clock()
                    log.warning("askme index: local model unavailable")
            return self._model


class OwnerIndex:
    """Index passes, the pre-turn journal refresh and free-text search over the owner index."""

    def __init__(
        self,
        repository: IndexRepository,
        *,
        root_key: bytes,
        embedder: Any,
        count_tokens: TokenCounter | None = None,
        ocr: OcrPort | None = None,
        interactive_in_flight: Callable[[], int] = lambda: 0,
        clock: Callable[[], float] = time.monotonic,
        sources_per_pass: int = SOURCES_PER_PASS,
        ocr_budget_seconds: float = OCR_BUDGET_SECONDS,
    ):
        self._repository = repository
        self._sealer = Sealer(root_key)
        self._embedder = _Model(embedder, clock)
        self._count = count_tokens or approximate_tokens
        self._ocr = ocr if ocr is not None else ServiceOcr()
        self._interactive = interactive_in_flight
        self._clock = clock
        self._per_pass = sources_per_pass
        self._ocr_budget = ocr_budget_seconds
        self._pass_lock = threading.Lock()
        self._journal_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache: _Cache | None = None
        self._skip: set[UUID] = set()
        # Per process, in memory: passes each pending document stopped with a counted stop.
        self._attempts: Counter[UUID] = Counter()
        self.last_pass: dict | None = None

    # ----------------------------------------------------------------- embedding and sealing

    def _vectors(self, passages: list[str]) -> np.ndarray:
        model = self._embedder()
        if model is None:
            raise _Stop(NO_EMBEDDER)
        parts = [
            model.embed_passages(passages[start : start + EMBED_BATCH])
            for start in range(0, len(passages), EMBED_BATCH)
        ]
        vectors = embedding.l2_normalise(np.concatenate(parts)) if parts else np.zeros((0, 1))
        if vectors.shape[0] != len(passages):
            raise embedding.EmbeddingError("output-count-mismatch")
        return vectors

    def _seal_chunks(
        self,
        source_id: UUID,
        stamp: str,
        rows: list[tuple[int | None, str]],
        *,
        method: str | None,
        tags: Sequence[str] = (),
        passage_suffix: str = "",
    ) -> list[SealedChunk]:
        vectors = self._vectors([text + passage_suffix for _, text in rows])
        sealed = []
        for ordinal, ((page, text), vector) in enumerate(zip(rows, vectors, strict=True)):
            chunk_id = uuid.uuid4()
            sealed.append(
                SealedChunk(
                    chunk_id,
                    ordinal,
                    page,
                    self._sealer.seal_vector(chunk_id, source_id, stamp, vector),
                    self._sealer.seal_text(
                        chunk_id, source_id, stamp, _payload(text, method, tags)
                    ),
                )
            )
        return sealed

    # ----------------------------------------------------------------- journal

    def _index_journal(self, source: JournalSource) -> bool:
        if source.text is None:
            self._skip.add(source.entry_id)
            return False
        tags = tuple(clean_text(tag).strip() for tag in source.tags if clean_text(tag).strip())
        try:
            texts = chunk_journal(source.text, tags, self._count)
        except _TooLarge:
            self._skip.add(source.entry_id)
            return False
        if not texts:
            texts = [", ".join(tags)] if tags else []
        if not texts:
            self._skip.add(source.entry_id)
            return False
        suffix = ("\n" + ", ".join(tags)) if tags else ""
        chunks = self._seal_chunks(
            source.entry_id,
            source.stamp,
            [(None, text) for text in texts],
            method=None,
            tags=tags,
            passage_suffix=suffix,
        )
        return self._repository.replace_journal(source.entry_id, source.stamp, chunks)

    def index_recent_journal(
        self,
        *,
        within_seconds: float = POLL_SECONDS,
        limit: int = RECENT_LIMIT,
        budget_seconds: float = RECENT_BUDGET_SECONDS,
    ) -> int:
        """Before a turn: index journal entries changed in the last poll interval (3.3).

        At most ``limit`` entries within ``budget_seconds``; documents wait for the thread.
        Returns the number indexed. Never raises for a model or storage problem.
        """
        started = self._clock()
        if not self._journal_lock.acquire(timeout=max(0.0, budget_seconds)):
            return 0
        done = 0
        try:
            sources = self._repository.stale_journal(
                limit=limit, skip=frozenset(self._skip), changed_within=within_seconds
            )
            for source in sources:
                if self._clock() - started >= budget_seconds:
                    break
                if self._index_journal(source):
                    done += 1
        except _Stop:
            pass
        except Exception:  # noqa: BLE001 - a turn must not fail because the index could not refresh
            log.warning("askme index: recent journal refresh failed")
        finally:
            self._journal_lock.release()
        return done

    # ----------------------------------------------------------------- documents

    def _yield_to_interactive(self, stop: threading.Event) -> None:
        """C12: wait while an interactive import or cross-check call is in flight."""
        started = self._clock()
        while self._interactive() > 0:
            if stop.is_set():
                raise _Stop(STOPPED)
            if self._clock() - started >= INTERACTIVE_WAIT_SECONDS:
                raise _Stop(BUSY)
            stop.wait(_YIELD_STEP_SECONDS)

    def _call(
        self, stop: threading.Event, minimum: float, default: float, request
    ) -> tuple[Any, bool]:
        """One service request: ``(value, failed)``; raises ``_Stop`` to leave it pending."""
        if stop.is_set():
            raise _Stop(STOPPED)
        self._yield_to_interactive(stop)
        remaining = self._ocr_budget - self._report.ocr_seconds
        if remaining < minimum:
            raise _Stop(BUDGET)
        started = self._clock()
        try:
            value, reason = request(max(minimum, min(default, remaining)))
        finally:
            self._report.ocr_seconds += max(0.0, self._clock() - started)
        if reason == ocr_service.Reason.OK and value is not None:
            return value, False
        if reason in _FAILED_REASONS:
            return None, True
        code = _PENDING_STOPS.get(reason, ERROR)
        raise _Stop(code, counts=code == ERROR or ocr_service.stalled(reason))

    def _read_document(self, data: bytes, stop: threading.Event) -> tuple[str, list[str], str]:
        """``(outcome, pages, method)`` from the service; raises ``_Stop`` to leave it pending.

        Only a ``refused``, ``oversized`` or ``malformed`` reply makes the document ``failed``;
        ``unreachable``, ``busy`` and ``error`` stop the pass with it still pending.
        """
        pages, refused = self._call(
            stop,
            1.0,
            float(clinical_exams.EXTRACTION_SECONDS),
            lambda seconds: self._ocr.text(data, timeout=seconds),
        )
        if pages is not None and any(page.strip() for page in pages):
            return INDEXED, pages, METHOD_TEXT
        for language in OCR_LANGUAGES:
            raw, failed = self._call(
                stop,
                float(clinical_exams.OCR_MINIMUM_SECONDS),
                float(clinical_exams.OCR_SECONDS),
                lambda seconds, language=language: self._ocr.ocr(
                    data, language=language, timeout=seconds
                ),
            )
            if failed:
                refused = True
                break
            text = clinical_exams.ocr_rows(raw)
            if text.strip():
                return INDEXED, text.split("\f"), METHOD_OCR
        return (FAILED if refused else NO_TEXT), [], METHOD_OCR

    def _document_chunks(
        self, source: DocumentSource, stop: threading.Event
    ) -> tuple[str, list[SealedChunk]]:
        if source.media_type != "application/pdf":
            return NO_TEXT, []  # images are never sent anywhere or indexed
        data = self._repository.document_bytes(source.document_id)
        if data is None or not data.startswith(b"%PDF-"):
            return FAILED, []
        if len(data) > clinical_exams.MAX_PDF_BYTES:
            return TOO_LARGE, []
        outcome, pages, method = self._read_document(data, stop)
        del data  # the decrypted bytes live only for the service requests
        if outcome != INDEXED:
            return outcome, []
        if not _within_caps(pages):
            return TOO_LARGE, []
        pages = [clean_text(page) for page in pages]
        if not _within_caps(pages):
            return TOO_LARGE, []
        try:
            kept = drop_zones(pages)
            rows = chunk_pages(kept, method, self._count)
        except _TooLarge:
            return TOO_LARGE, []
        if not rows:
            return NO_TEXT, []
        return INDEXED, self._seal_chunks(
            source.document_id, source.stamp, list(rows), method=method
        )

    # ----------------------------------------------------------------- passes

    def run_pass(self, stop: threading.Event | None = None) -> PassReport:
        """Index up to ``sources_per_pass`` stale sources, journal first (3.3)."""
        stop = stop or threading.Event()
        if not self._pass_lock.acquire(blocking=False):
            return PassReport(RUNNING)
        self._report = report = PassReport(DONE)
        try:
            left = self._per_pass
            with self._journal_lock:
                journal = self._repository.stale_journal(limit=left, skip=frozenset(self._skip))
                for source in journal:
                    if stop.is_set():
                        raise _Stop(STOPPED)
                    if self._index_journal(source):
                        report.journal_indexed += 1
                    left -= 1
            if left > 0:
                for source in self._repository.stale_documents(
                    limit=left, skip=frozenset(self._skip)
                ):
                    try:
                        outcome, chunks = self._document_chunks(source, stop)
                    except _Stop as stopped:
                        if stopped.counts:
                            self._count_attempt(source.document_id)
                        raise
                    self._attempts.pop(source.document_id, None)
                    # False: the document changed or went meanwhile; the next pass sees it.
                    if self._repository.replace_document(
                        source.document_id, source.stamp, outcome, chunks
                    ):
                        report.documents[outcome] += 1
                    left -= 1
            if left <= 0:
                report.outcome = LIMIT
        except _Stop as stopped:
            report.outcome = stopped.code
        except embedding.EmbeddingError:
            report.outcome = NO_EMBEDDER
        except LocalStorageError:
            report.outcome = STORAGE
        except Exception as error:  # noqa: BLE001 - reported as a code; the thread carries on
            report.outcome = ERROR
            log.warning("askme index: pass failed (%s)", type(error).__name__)
        finally:
            self._pass_lock.release()
        self.last_pass = {
            "outcome": report.outcome,
            "journal_indexed": report.journal_indexed,
            "documents": dict(report.documents),
            "ocr_seconds": round(report.ocr_seconds, 1),
            "at": time.time(),
        }
        log.info(
            "askme index pass outcome=%s journal=%d documents=%d",
            report.outcome,
            report.journal_indexed,
            sum(report.documents.values()),
        )
        return report

    def _count_attempt(self, document_id: UUID) -> None:
        """A counted stop on this document; at ``STALL_ATTEMPTS`` skip it for this process.

        Counted stops need not be in consecutive passes: only settling the document resets its
        count, and stops that say nothing about it (busy, a service that is down, the budget)
        neither count nor reset. The log carries a fixed code and counts, never the ID.
        """
        self._attempts[document_id] += 1
        if self._attempts[document_id] >= STALL_ATTEMPTS:
            del self._attempts[document_id]
            self._skip.add(document_id)
            log.warning(
                "askme index: a document was skipped after %d stalled or failed passes",
                STALL_ATTEMPTS,
            )

    def rebuild(self) -> None:
        """Delete every chunk and index state; the next passes index everything again."""
        with self._pass_lock, self._journal_lock:
            self._repository.clear()
            self._skip.clear()
            self._attempts.clear()
        with self._cache_lock:
            self._cache = None

    def status(self) -> dict:
        """Counts only (no text, no IDs) for the index status route and the System page."""
        counts = dict(self._repository.counts())
        counts["last_pass"] = self.last_pass
        counts["model"] = self._embedder.state()
        return counts

    # ----------------------------------------------------------------- search

    def _current(self) -> _Cache:
        token = self._repository.change_token()
        with self._cache_lock:
            if self._cache is not None and self._cache.token == token:
                return self._cache
        token, stored = self._repository.load_vectors(limit=MAX_CACHED_CHUNKS)
        vectors, entries = [], []
        for item in stored:
            vector = self._sealer.open_vector(
                item.chunk_id, item.source_id, item.stamp, item.vector_enc
            )
            if vector is not None:
                vectors.append(vector)
                entries.append(item)
        matrix = (
            np.stack(vectors) if vectors else np.zeros((0, embedding.DIMENSION), dtype=np.float32)
        )
        cache = _Cache(token, matrix, entries)
        with self._cache_lock:
            self._cache = cache
        return cache

    def search(
        self,
        questions: Sequence[str],
        *,
        kinds: Collection[str] = KINDS,
        window: tuple[date | None, date | None] | None = None,
        limit: int = SEARCH_LIMIT,
        floor: float = FREE_TEXT_FLOOR,
    ) -> SearchResult:
        """The top ``limit`` chunks at or above ``floor`` for the question(s) (3.6), after the
        F-m10 selection (``select_free_text``: lexical gate, then the low-score cap).

        ``questions``: the question and, for a follow-up, the previous one; each is embedded
        with ``query: `` and a chunk scores its best cosine. ``window`` (inclusive dates)
        narrows the set first; a source without a date is then left out. At most
        ``2 * limit`` chunk texts are unsealed.
        """
        model = self._embedder()
        if model is None:
            return SearchResult(False)
        queries = [q.strip()[:MAX_QUESTION_CHARS] for q in questions if q and q.strip()]
        if not queries or limit <= 0:
            return SearchResult(True)
        hits = self._candidates(model, queries, kinds, window, limit * 2, floor)
        return SearchResult(True, select_free_text(queries, hits, floor=floor, limit=limit))

    def _candidates(
        self,
        model: Any,
        queries: Sequence[str],
        kinds: Collection[str],
        window: tuple[date | None, date | None] | None,
        count: int,
        floor: float,
    ) -> list[Hit]:
        """Up to ``count`` hits at or above ``floor``, best first, texts unsealed."""
        cache = self._current()
        first, last = window if window is not None else (None, None)
        chosen = [
            number
            for number, item in enumerate(cache.entries)
            if item.kind in kinds
            and (
                window is None
                or (
                    item.source_date is not None
                    and (first is None or item.source_date >= first)
                    and (last is None or item.source_date <= last)
                )
            )
        ]
        if not chosen:
            return []
        query_vectors = embedding.l2_normalise(model.embed_queries(list(queries)))
        scores = (cache.matrix[chosen] @ query_vectors.T).max(axis=1)
        order = [chosen[k] for k in np.argsort(-scores, kind="stable") if scores[k] >= floor]
        best = {chosen[k]: float(scores[k]) for k in range(len(chosen))}
        ranked = order[:count]
        texts = {
            row.chunk_id: row
            for row in self._repository.chunk_texts([cache.entries[k].chunk_id for k in ranked])
        }
        hits: list[Hit] = []
        for number in ranked:
            item = cache.entries[number]
            row = texts.get(item.chunk_id)
            if row is None or row.source_id != item.source_id or row.stamp != item.stamp:
                continue
            body = self._sealer.open_text(item.chunk_id, row.source_id, row.stamp, row.text_enc)
            if body is None:
                continue
            hits.append(
                Hit(
                    chunk_id=item.chunk_id.hex,
                    kind=item.kind,
                    source_id=item.source_id.hex,
                    page=item.page,
                    ordinal=item.ordinal,
                    source_date=item.source_date.isoformat() if item.source_date else None,
                    category=item.category,
                    method=body.get("method"),
                    score=round(best[number], 6),
                    text=body["text"],
                    tags=tuple(body.get("tags", [])),
                )
            )
        return hits


# --------------------------------------------------------------------------- selection


def content_words(questions: Sequence[str]) -> frozenset[str]:
    """F-m10 (a): the folded content words of the question(s): at least ``FREE_TEXT_MIN_WORD``
    characters, not a stopword and not only digits."""
    words: set[str] = set()
    for question in questions:
        for word in re.findall(r"\w+", clinical_exams.fold_text(question or "")):
            if (
                len(word) >= FREE_TEXT_MIN_WORD
                and word not in FREE_TEXT_STOPWORDS
                and not word.isdigit()
            ):
                words.add(word)
    return frozenset(words)


def lexical_match(words: Collection[str], hit: Hit) -> bool:
    """F-m10 (a): a content word starts a word of the hit's folded text or tags (so "headache"
    finds "headaches")."""
    if not words:
        return False
    text = clinical_exams.fold_text(" ".join((hit.text, *hit.tags)))
    return any(re.search(r"(?<!\w)" + re.escape(word), text) for word in words)


def select_free_text(
    questions: Sequence[str],
    hits: Sequence[Hit],
    *,
    floor: float = FREE_TEXT_FLOOR,
    limit: int = SEARCH_LIMIT,
    lexical_gate: bool = True,
    low_cap: bool = True,
) -> list[Hit]:
    """F-m10: the hits that may be sent, best first. Hits below ``floor`` go; with
    ``lexical_gate`` a hit without a content word of the question(s) goes (a); at most ``limit``
    stay; with ``low_cap``, when the best of them scores below ``floor + FREE_TEXT_LOW_MARGIN``
    only the first ``FREE_TEXT_LOW_MAX`` stay (b). ``search`` always uses both; the switches are
    for the benchmark."""
    ordered = sorted(hits, key=lambda hit: -hit.score)
    words = content_words(questions) if lexical_gate else frozenset()
    kept = [
        hit
        for hit in ordered
        if hit.score >= floor and (not lexical_gate or lexical_match(words, hit))
    ][: max(limit, 0)]
    if low_cap and kept and kept[0].score < floor + FREE_TEXT_LOW_MARGIN:
        kept = kept[:FREE_TEXT_LOW_MAX]
    return kept


# --------------------------------------------------------------------------- thread


class IndexThread:
    """The dashboard's one low-priority index thread (C2): a pass every 60 s while enabled.

    ``enabled`` is re-read before every pass (``askme.enabled``; an error means off). A crash
    in a pass is caught and reported as a code. ``stop`` sets the stop event (checked between
    sources and while yielding) and joins; an in-flight ``ocr`` request finishes first.
    """

    def __init__(
        self,
        index: OwnerIndex,
        *,
        enabled: Callable[[], bool],
        interval: float = POLL_SECONDS,
        name: str = "askme-index",
    ):
        self._index = index
        self._enabled = enabled
        self._interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._rebuild = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        if not self._thread.is_alive() and not self._stop.is_set():
            self._thread.start()

    def stop(self, timeout: float = 10.0) -> bool:
        """Stop and join; True when the thread has ended."""
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        return not self._thread.is_alive()

    def wake(self) -> None:
        self._wake.set()

    def request_rebuild(self) -> None:
        """``POST /v1/askme/index/rebuild``: clear the index, then index everything again."""
        self._rebuild.set()
        self._wake.set()

    def _on(self) -> bool:
        try:
            return bool(self._enabled())
        except Exception:  # noqa: BLE001 - a read error means off (C8)
            return False

    def _run(self) -> None:
        while not self._stop.is_set():
            immediate = False
            if self._on():
                try:
                    if self._rebuild.is_set():
                        self._rebuild.clear()
                        self._index.rebuild()
                    report = self._index.run_pass(self._stop)
                    immediate = report.outcome == LIMIT
                except Exception:  # noqa: BLE001 - never let the thread die
                    log.warning("askme index: thread step failed")
            self._wake.wait(1.0 if immediate else self._interval)
            self._wake.clear()


# --------------------------------------------------------------------------- PostgreSQL


def _lock_key(name: str) -> int:
    return int.from_bytes(sha256(name.encode("ascii")).digest()[:8], "big", signed=True)


INDEX_LOCK_KEY = _lock_key("phi.askme.index")

# A document's stamp is to_char(updated_at UTC, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'); a current
# chunk has model_tag 'me5l1024' and chunk_version 'k1'. Both are spelled out in each query, so
# no SQL is ever built from strings.
_STALE_JOURNAL = (
    "SELECT j.entry_id, j.revision, j.entry_date, j.entry_enc FROM health.journal_entry j "
    "WHERE NOT (j.entry_id = ANY(%(skip)s::uuid[])) AND (%(within)s::float8 IS NULL "
    "OR j.updated_at >= now() - make_interval(secs => %(within)s::float8)) "
    "AND NOT EXISTS (SELECT 1 FROM health.askme_chunk c WHERE c.journal_entry_id = j.entry_id "
    "AND c.source_stamp = j.revision::text "
    "AND c.model_tag = 'me5l1024' AND c.chunk_version = 'k1') "
    "ORDER BY j.updated_at DESC, j.entry_id LIMIT %(limit)s"
)
_STALE_DOCUMENTS = (
    "SELECT d.document_id, "
    "to_char(d.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'), "
    "d.media_type, d.document_date, d.category FROM health.clinical_document d "
    "WHERE NOT (d.document_id = ANY(%(skip)s::uuid[])) AND ("
    "NOT EXISTS (SELECT 1 FROM health.askme_index_state s WHERE s.document_id = d.document_id "
    "AND s.source_stamp = "
    "to_char(d.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')) "
    "OR EXISTS (SELECT 1 FROM health.askme_chunk c WHERE c.document_id = d.document_id "
    "AND NOT (c.model_tag = 'me5l1024' AND c.chunk_version = 'k1'))) "
    "ORDER BY d.updated_at DESC, d.document_id LIMIT %(limit)s"
)
_DOCUMENT_BYTES = "SELECT content_enc FROM health.clinical_document_content WHERE document_id = %s"
_LOCK = "SELECT pg_advisory_xact_lock(%s)"
_JOURNAL_NOW = "SELECT revision::text FROM health.journal_entry WHERE entry_id = %s FOR SHARE"
_DOCUMENT_NOW = (
    "SELECT to_char(d.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') "
    "FROM health.clinical_document d WHERE d.document_id = %s FOR SHARE"
)
_DELETE_JOURNAL = "DELETE FROM health.askme_chunk WHERE journal_entry_id = %s"
_DELETE_DOCUMENT = "DELETE FROM health.askme_chunk WHERE document_id = %s"
_INSERT_CHUNK = (
    "INSERT INTO health.askme_chunk (chunk_id, journal_entry_id, document_id, source_stamp, "
    "ordinal, page, model_tag, chunk_version, vector_enc, text_enc) "
    "VALUES (%s, %s, %s, %s, %s, %s, 'me5l1024', 'k1', %s, %s)"
)
_UPSERT_STATE = (
    "INSERT INTO health.askme_index_state (document_id, source_stamp, outcome, at) "
    "VALUES (%s, %s, %s, now()) ON CONFLICT (document_id) DO UPDATE SET "
    "source_stamp = EXCLUDED.source_stamp, outcome = EXCLUDED.outcome, at = EXCLUDED.at"
)
# 3.4: count(*), max(indexed_at) and the sum of the chunk IDs' low 32 bits, in one statement.
_CHANGE_QUERY = (
    "SELECT count(*), max(c.indexed_at), coalesce(sum(('x' || lpad(right(replace("
    "c.chunk_id::text, '-', ''), 8), 16, '0'))::bit(64)::bigint), 0)::text "
    "FROM health.askme_chunk c WHERE c.model_tag = 'me5l1024' AND c.chunk_version = 'k1'"
)
_VECTORS = (
    "SELECT c.chunk_id, c.journal_entry_id, c.document_id, c.source_stamp, c.ordinal, c.page, "
    "c.vector_enc, j.entry_date, d.document_date, d.category FROM health.askme_chunk c "
    "LEFT JOIN health.journal_entry j ON j.entry_id = c.journal_entry_id "
    "LEFT JOIN health.clinical_document d ON d.document_id = c.document_id "
    "WHERE c.model_tag = 'me5l1024' AND c.chunk_version = 'k1' "
    "ORDER BY c.indexed_at DESC, c.chunk_id LIMIT %s"
)
_TEXTS = (
    "SELECT c.chunk_id, c.journal_entry_id, c.document_id, c.source_stamp, c.text_enc "
    "FROM health.askme_chunk c WHERE c.chunk_id = ANY(%s::uuid[]) "
    "AND c.model_tag = 'me5l1024' AND c.chunk_version = 'k1'"
)
_COUNTS = (
    "SELECT (SELECT count(*) FROM health.journal_entry), "
    "(SELECT count(*) FROM health.journal_entry j WHERE EXISTS (SELECT 1 FROM "
    "health.askme_chunk c WHERE c.journal_entry_id = j.entry_id "
    "AND c.source_stamp = j.revision::text "
    "AND c.model_tag = 'me5l1024' AND c.chunk_version = 'k1')), "
    "(SELECT count(*) FROM health.clinical_document), "
    "(SELECT count(*) FROM health.askme_chunk c "
    "WHERE c.model_tag = 'me5l1024' AND c.chunk_version = 'k1')"
)
_OUTCOMES = (
    "SELECT s.outcome, count(*) FROM health.clinical_document d "
    "JOIN health.askme_index_state s ON s.document_id = d.document_id AND s.source_stamp = "
    "to_char(d.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') "
    "GROUP BY s.outcome"
)


class PgIndexRepository:
    """:class:`IndexRepository` over ``phi_local`` as ``phi_app`` (C4 grants).

    Sources are opened with their own stores' keys and associated data: journal entries through
    ``JournalStore``'s opener (``pg journal v1``), document files with ``pg clinical content v1``
    and ``content:<id>``, as ``ClinicalStore`` seals them. Writes take the index's advisory lock
    and lock the source row (``FOR SHARE``) while its stamp is checked.
    """

    def __init__(self, pool, *, root_key: bytes):
        from ..localdb import clinical_store
        from ..localdb.journal_store import JournalStore

        self._pool = pool
        self._journal = JournalStore(pool, root_key=root_key)
        self._content = AESGCM(derive_key(root_key, clinical_store.CONTENT_PURPOSE))

    def stale_journal(
        self, *, limit: int, skip: Collection[UUID], changed_within: float | None = None
    ) -> list[JournalSource]:
        from ..journal import UnreadableJournalEntry

        params = {"skip": list(skip), "within": changed_within, "limit": limit}
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(_STALE_JOURNAL, params).fetchall()
        found = []
        for entry_id, revision, entry_date, sealed in rows:
            try:
                record = self._journal._open(entry_id, revision, sealed)
                text, tags = record["text"], tuple(record["tags"])
            except UnreadableJournalEntry:
                text, tags = None, ()
            found.append(JournalSource(entry_id, str(revision), entry_date, text, tags))
        return found

    def stale_documents(self, *, limit: int, skip: Collection[UUID]) -> list[DocumentSource]:
        with self._pool.transaction(snapshot=True) as connection:
            rows = connection.execute(
                _STALE_DOCUMENTS, {"skip": list(skip), "limit": limit}
            ).fetchall()
        return [DocumentSource(*row) for row in rows]

    def document_bytes(self, document_id: UUID) -> bytes | None:
        with self._pool.transaction() as connection:
            row = connection.execute(_DOCUMENT_BYTES, (document_id,)).fetchone()
        if row is None:
            return None
        sealed = bytes(row[0])
        try:
            return self._content.decrypt(
                sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], f"content:{document_id.hex}".encode()
            )
        except (InvalidTag, ValueError):
            return None

    @staticmethod
    def _insert(connection, chunks: list[SealedChunk], journal, document, stamp: str) -> None:
        if chunks:
            with connection.cursor() as cursor:
                cursor.executemany(
                    _INSERT_CHUNK,
                    [
                        (
                            chunk.chunk_id,
                            journal,
                            document,
                            stamp,
                            chunk.ordinal,
                            chunk.page,
                            chunk.vector_enc,
                            chunk.text_enc,
                        )
                        for chunk in chunks
                    ],
                )

    def replace_journal(self, entry_id: UUID, stamp: str, chunks: list[SealedChunk]) -> bool:
        with self._pool.transaction(write=True) as connection:
            connection.execute(_LOCK, (INDEX_LOCK_KEY,))
            row = connection.execute(_JOURNAL_NOW, (entry_id,)).fetchone()
            if row is None or row[0] != stamp:
                return False
            connection.execute(_DELETE_JOURNAL, (entry_id,))
            self._insert(connection, chunks, entry_id, None, stamp)
        return True

    def replace_document(
        self, document_id: UUID, stamp: str, outcome: str, chunks: list[SealedChunk]
    ) -> bool:
        if outcome not in OUTCOMES or (outcome != INDEXED and chunks):
            raise ValueError("outcome")
        with self._pool.transaction(write=True) as connection:
            connection.execute(_LOCK, (INDEX_LOCK_KEY,))
            row = connection.execute(_DOCUMENT_NOW, (document_id,)).fetchone()
            if row is None or row[0] != stamp:
                return False
            connection.execute(_DELETE_DOCUMENT, (document_id,))
            self._insert(connection, chunks, None, document_id, stamp)
            connection.execute(_UPSERT_STATE, (document_id, stamp, outcome))
        return True

    def change_token(self) -> tuple:
        with self._pool.transaction() as connection:
            return tuple(connection.execute(_CHANGE_QUERY).fetchone())

    def load_vectors(self, *, limit: int) -> tuple[tuple, list[StoredVector]]:
        with self._pool.transaction(snapshot=True) as connection:
            token = tuple(connection.execute(_CHANGE_QUERY).fetchone())
            rows = connection.execute(_VECTORS, (limit,)).fetchall()
        found = []
        for (
            chunk_id,
            journal_id,
            document_id,
            stamp,
            ordinal,
            page,
            sealed,
            day,
            dated,
            kind,
        ) in rows:
            if journal_id is not None:
                found.append(
                    StoredVector(
                        chunk_id,
                        JOURNAL,
                        journal_id,
                        stamp,
                        ordinal,
                        page,
                        day,
                        None,
                        bytes(sealed),
                    )
                )
            else:
                found.append(
                    StoredVector(
                        chunk_id,
                        DOCUMENT,
                        document_id,
                        stamp,
                        ordinal,
                        page,
                        dated,
                        kind,
                        bytes(sealed),
                    )
                )
        return token, found

    def chunk_texts(self, chunk_ids: Sequence[UUID]) -> list[StoredText]:
        if not chunk_ids:
            return []
        with self._pool.transaction() as connection:
            rows = connection.execute(_TEXTS, (list(chunk_ids),)).fetchall()
        return [
            StoredText(
                chunk_id,
                JOURNAL if journal_id is not None else DOCUMENT,
                journal_id if journal_id is not None else document_id,
                stamp,
                bytes(sealed),
            )
            for chunk_id, journal_id, document_id, stamp, sealed in rows
        ]

    def clear(self) -> None:
        with self._pool.transaction(write=True) as connection:
            connection.execute(_LOCK, (INDEX_LOCK_KEY,))
            connection.execute("DELETE FROM health.askme_chunk")
            connection.execute("DELETE FROM health.askme_index_state")

    def counts(self) -> dict[str, int]:
        with self._pool.transaction(snapshot=True) as connection:
            journal, journal_indexed, documents, chunks = connection.execute(_COUNTS).fetchone()
            outcomes = dict(connection.execute(_OUTCOMES).fetchall())
        settled = sum(outcomes.values())
        return {
            "journal_entries": journal,
            "journal_indexed": journal_indexed,
            "journal_pending": journal - journal_indexed,
            "documents": documents,
            **{f"documents_{outcome}": outcomes.get(outcome, 0) for outcome in OUTCOMES},
            "documents_pending": documents - settled,
            "chunks": chunks,
        }
