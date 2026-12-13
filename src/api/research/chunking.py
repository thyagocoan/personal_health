"""Chunking version `c1` for public research items (RESEARCH_LAYER §5.1).

Rules:

- Articles and preprints: title plus abstract as one chunk when it fits in `MAX_CHUNK_TOKENS`.
  Otherwise a structured abstract is grouped by section, and an unstructured one is split by
  sentences into windows of `WINDOW_TOKENS` with `OVERLAP_TOKENS` of overlap.
- Trials: one registry chunk of at most `MAX_CHUNK_TOKENS`. Text that does not fit is left
  out at a sentence boundary and the locator says `registry:truncated`.
- Full text (phase 2): sections grouped to `WINDOW_TOKENS`, leaving out references, tables
  and figures.

Every chunk except an untruncatable one carries the title as a header line when the title is
short, so a lone section still names its paper. Token counts come from the caller's counter,
which must be the embedding model's own tokenizer in production (see
`embedding.load_token_counter`). Every returned chunk is measured on its final body and is
never above `MAX_CHUNK_TOKENS`.

Input is the normalised `Item` only. AI summaries are not part of an `Item`, so model text can
never be chunked or indexed.
"""

import hashlib
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .normalise import Item, TextPart

CHUNKING_VERSION = "c1"
MAX_CHUNK_TOKENS = 480
WINDOW_TOKENS = 400
OVERLAP_TOKENS = 60
# A title longer than this is kept in the first chunk only, so it cannot crowd out the text.
TITLE_HEADER_MAX_TOKENS = 96
MAX_CHUNKS_PER_ITEM = 200
MAX_LOCATOR = 200
# Namespace for deterministic chunk IDs: the same item, ordinal and version give the same ID.
_CHUNK_NAMESPACE = uuid.UUID("6f1c2a4e-9b7d-5c3e-8a1f-2d4b6e8c0a13")
_EXCLUDED_SECTION = re.compile(
    r"\s*(?:(?:references|reference list|bibliography|works cited|literature cited)\s*"
    r"|(?:supplementary\s+)?(?:tables?|figures?|fig\.)(?:\s*(?:[0-9]|[ivx]+\b|[.:]).*)?)",
    re.IGNORECASE | re.DOTALL,
)
# A sentence ends at . ! ? (optionally followed by a closing quote or bracket) and whitespace,
# before an upper-case letter, a digit or an opening quote or bracket. Only the whitespace is
# consumed.
_SENTENCE_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"')\]]))\s+(?=[\"'(\[0-9A-ZÀ-ÖØ-ÞΑ-Ω])")

TokenCounter = Callable[[str], int]


class ChunkingError(ValueError):
    """An item that cannot be chunked within the caps; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Chunk:
    """One row of `research.chunk`, without the database-assigned item ID."""

    ordinal: int
    locator: str
    body: str
    language: str | None
    token_count: int
    body_sha256: bytes
    chunking_version: str = CHUNKING_VERSION


def chunk_id(item_id: uuid.UUID, ordinal: int, version: str = CHUNKING_VERSION) -> uuid.UUID:
    """Deterministic `research.chunk.chunk_id`, so a rebuild reuses the same point IDs."""
    return uuid.uuid5(_CHUNK_NAMESPACE, f"{item_id}:{ordinal}:{version}")


def split_sentences(text: str) -> list[str]:
    """Split on sentence ends; newlines also end a sentence. Empty pieces are dropped."""
    pieces: list[str] = []
    for line in text.split("\n"):
        pieces.extend(part.strip() for part in _SENTENCE_END.split(line))
    return [piece for piece in pieces if piece]


class _Chunker:
    def __init__(self, item: Item, count: TokenCounter):
        self.item = item
        self._count_fn = count
        self.chunks: list[Chunk] = []

    def count(self, text: str) -> int:
        value = self._count_fn(text)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ChunkingError("token-count-invalid")
        return value

    # ---------------------------------------------------------------- output

    def emit(self, locator: str, body: str) -> None:
        body = body.strip()
        if not body:
            return
        tokens = self.count(body)
        if tokens > MAX_CHUNK_TOKENS:
            # Only reachable when the counter is not additive over sentences or words; the
            # window builder re-splits, so this guards the invariant rather than the rule.
            raise ChunkingError("chunk-too-long")
        if len(self.chunks) >= MAX_CHUNKS_PER_ITEM:
            raise ChunkingError("too-many-chunks")
        self.chunks.append(
            Chunk(
                ordinal=len(self.chunks),
                locator=locator[:MAX_LOCATOR],
                body=body,
                language=self.item.language,
                token_count=tokens,
                body_sha256=hashlib.sha256(body.encode("utf-8")).digest(),
            )
        )

    # ---------------------------------------------------------------- pieces

    def pieces(self, text: str, budget: int) -> list[tuple[str, int]]:
        """Sentences with their token counts; a sentence above `budget` is split by words."""
        out: list[tuple[str, int]] = []
        for sentence in split_sentences(text):
            tokens = self.count(sentence)
            if tokens <= budget:
                out.append((sentence, tokens))
                continue
            # Pack words by their own counts, then measure each piece and shed words from its
            # end while it is over the budget (joined text can cost more than its parts).
            remaining = sentence.split()
            while remaining:
                end, used = 0, 0
                while end < len(remaining):
                    cost = self.count(remaining[end])
                    if end and used + cost > budget:
                        break
                    used += cost
                    end += 1
                piece = " ".join(remaining[:end])
                tokens = self.count(piece)
                while tokens > budget and end > 1:
                    end -= 1
                    piece = " ".join(remaining[:end])
                    tokens = self.count(piece)
                if tokens > budget:
                    # A single word longer than the budget (for example a long sequence).
                    raise ChunkingError("unsplittable-text")
                out.append((piece, tokens))
                remaining = remaining[end:]
        return out

    def header(self, first: bool) -> str:
        title = self.item.title
        if first or self.count(title) <= TITLE_HEADER_MAX_TOKENS:
            return title
        return ""

    def windows(self, locator: str, label: str | None, text: str, *, header_first: bool) -> None:
        """Emit sentence windows of about `WINDOW_TOKENS` with `OVERLAP_TOKENS` of overlap."""
        prefix = f"{label}: " if label else ""
        first = header_first
        header = self.header(first)
        budget = WINDOW_TOKENS - self.count(_join(header, prefix))
        if budget < OVERLAP_TOKENS * 2:
            header, budget = "", WINDOW_TOKENS - self.count(prefix)
        pieces = self.pieces(text, budget)
        start = 0
        window = 0
        while start < len(pieces):
            end, used = start, 0
            while end < len(pieces) and (end == start or used + pieces[end][1] <= budget):
                used += pieces[end][1]
                end += 1
            body_text = " ".join(piece for piece, _ in pieces[start:end])
            body = _join(header, prefix + body_text)
            while self.count(body) > MAX_CHUNK_TOKENS and end - start > 1:
                end -= 1
                body_text = " ".join(piece for piece, _ in pieces[start:end])
                body = _join(header, prefix + body_text)
            self.emit(f"{locator}:w{window}", body)
            window += 1
            if end >= len(pieces):
                break
            # Step back over trailing pieces that fit in the overlap, but always move forward.
            back, overlap = end, 0
            while back - 1 > start and overlap + pieces[back - 1][1] <= OVERLAP_TOKENS:
                back -= 1
                overlap += pieces[back][1]
            start = back
            header = self.header(False)

    def sections(self, kind: str, parts: Sequence[TextPart], *, header_first: bool) -> None:
        """Group consecutive sections up to `WINDOW_TOKENS`; window any section that is larger."""
        group: list[TextPart] = []
        first = header_first

        def flush() -> None:
            nonlocal group, first
            if not group:
                return
            labels = "|".join(part.section_label or "text" for part in group)
            body = _join(self.header(first), *(_section_text(part) for part in group))
            self.emit(f"{kind}:{labels}", body)
            group, first = [], False

        for part in parts:
            alone = _join(self.header(first and not group), _section_text(part))
            if self.count(alone) > WINDOW_TOKENS:
                flush()
                self.windows(
                    f"{kind}:{part.section_label or 'text'}",
                    part.section_label,
                    part.body,
                    header_first=first,
                )
                first = False
                continue
            candidate = _join(self.header(first), *(_section_text(p) for p in [*group, part]))
            if group and self.count(candidate) > WINDOW_TOKENS:
                flush()
            group.append(part)
        flush()

    # ---------------------------------------------------------------- kinds

    def article(self) -> None:
        abstract = [part for part in self.item.texts if part.part == "abstract"]
        whole = _join(self.item.title, *(_section_text(part) for part in abstract))
        if self.count(whole) <= MAX_CHUNK_TOKENS:
            self.emit("title+abstract" if abstract else "title", whole)
        else:
            structured = len(abstract) > 1 and all(part.section_label for part in abstract)
            if structured:
                self.sections("abstract", abstract, header_first=True)
            else:
                if abstract:
                    text = "\n".join(part.body for part in abstract)
                    self.windows("abstract", None, text, header_first=True)
                else:
                    self.windows("title", None, self.item.title, header_first=False)
        full = [
            part
            for part in self.item.texts
            if part.part == "full_text"
            and not (part.section_label and _EXCLUDED_SECTION.fullmatch(part.section_label))
        ]
        if full:
            self.sections("full_text", full, header_first=False)

    def trial(self) -> None:
        summary = [part for part in self.item.texts if part.part == "trial_summary"]
        whole = _join(self.item.title, *(_section_text(part) for part in summary))
        if self.count(whole) <= MAX_CHUNK_TOKENS:
            self.emit("registry", whole)
            return
        # Keep whole sentences in reading order until the next one would not fit.
        kept = [self.item.title] if self.count(self.item.title) <= MAX_CHUNK_TOKENS else []
        for part in summary:
            label = f"{part.section_label}: " if part.section_label else ""
            sentences = self.pieces(part.body, MAX_CHUNK_TOKENS)
            for index, (sentence, _) in enumerate(sentences):
                text = (label if index == 0 else "") + sentence
                if self.count(_join(*kept, text)) > MAX_CHUNK_TOKENS:
                    self.emit("registry:truncated", _join(*kept))
                    return
                kept.append(text)
        self.emit("registry:truncated", _join(*kept))


def _section_text(part: TextPart) -> str:
    return f"{part.section_label}: {part.body}" if part.section_label else part.body


def _join(*parts: str) -> str:
    return "\n".join(part for part in parts if part)


def chunk_item(item: Item, count_tokens: TokenCounter) -> list[Chunk]:
    """Chunks for one item under version `c1`, numbered from 0 in reading order."""
    chunker = _Chunker(item, count_tokens)
    if item.kind == "trial":
        chunker.trial()
    else:
        chunker.article()
    if not chunker.chunks:
        raise ChunkingError("no-text")
    return chunker.chunks
