"""RESEARCH-07 chunking version c1 (RESEARCH_LAYER §5.1), with a fake whitespace tokenizer."""

import hashlib
import itertools
import uuid

import pytest

from api.research.chunking import (
    CHUNKING_VERSION,
    MAX_CHUNK_TOKENS,
    OVERLAP_TOKENS,
    TITLE_HEADER_MAX_TOKENS,
    WINDOW_TOKENS,
    ChunkingError,
    chunk_id,
    chunk_item,
    split_sentences,
)
from api.research.normalise import Item, make_texts


def words(text: str) -> int:
    return len(text.split())


def sentence(index: int, topic: str = "fixture") -> str:
    # Nine whitespace tokens per sentence.
    return f"Synthetic sentence {index} reports {topic} marker alpha beta gamma."


def paragraph(count: int, start: int = 0, topic: str = "fixture") -> str:
    return " ".join(sentence(index, topic) for index in range(start, start + count))


def article(texts=(), **overrides) -> Item:
    values = {
        "kind": "article",
        "source_id": "pubmed",
        "title": "Synthetic fixture title for chunking.",
        "record_revision": "v1",
        "pmid": 99000001,
        "language": "eng",
        "texts": make_texts(texts),
    }
    values.update(overrides)
    return Item(**values)


def trial(texts=(), **overrides) -> Item:
    values = {
        "kind": "trial",
        "source_id": "ctgov",
        "title": "Synthetic registry entry.",
        "record_revision": "v1",
        "nct_id": "NCT99000001",
        "texts": make_texts(texts),
    }
    values.update(overrides)
    return Item(**values)


def assert_invariants(chunks, count=words):
    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        assert chunk.chunking_version == CHUNKING_VERSION == "c1"
        assert chunk.token_count == count(chunk.body) <= MAX_CHUNK_TOKENS
        assert chunk.body_sha256 == hashlib.sha256(chunk.body.encode("utf-8")).digest()
        assert chunk.body == chunk.body.strip() and chunk.body
        assert 0 < len(chunk.locator) <= 200


def covered(chunks, count: int, start: int = 0) -> bool:
    text = "\n".join(chunk.body for chunk in chunks)
    return all(sentence(index) in text for index in range(start, start + count))


def test_short_article_is_one_title_and_abstract_chunk():
    item = article([("abstract", "BACKGROUND", "Short synthetic background.")])
    chunks = chunk_item(item, words)
    assert len(chunks) == 1
    assert chunks[0].locator == "title+abstract"
    assert chunks[0].body == (
        "Synthetic fixture title for chunking.\nBACKGROUND: Short synthetic background."
    )
    assert chunks[0].language == "eng"
    assert_invariants(chunks)


def test_article_without_abstract_is_its_title():
    chunks = chunk_item(article(), words)
    assert [(chunk.locator, chunk.body) for chunk in chunks] == [
        ("title", "Synthetic fixture title for chunking.")
    ]


def test_long_structured_abstract_groups_sections_up_to_the_window():
    sections = [
        ("abstract", label, paragraph(15, start=index * 15))
        for index, label in enumerate(["BACKGROUND", "METHODS", "RESULTS", "CONCLUSIONS"])
    ]
    chunks = chunk_item(article(sections), words)
    assert_invariants(chunks)
    assert len(chunks) >= 2
    assert all(chunk.token_count <= WINDOW_TOKENS for chunk in chunks)
    assert all(chunk.locator.startswith("abstract:") for chunk in chunks)
    assert all(chunk.body.startswith("Synthetic fixture title for chunking.\n") for chunk in chunks)
    labels = "|".join(chunk.locator.removeprefix("abstract:") for chunk in chunks)
    assert labels == "BACKGROUND|METHODS|RESULTS|CONCLUSIONS"
    assert covered(chunks, 60)


def test_oversized_section_is_windowed_with_its_label():
    sections = [
        ("abstract", "BACKGROUND", "Short synthetic background."),
        ("abstract", "RESULTS", paragraph(100)),
    ]
    chunks = chunk_item(article(sections), words)
    assert_invariants(chunks)
    assert chunks[0].locator == "abstract:BACKGROUND"
    windows = chunks[1:]
    assert [chunk.locator for chunk in windows] == [
        f"abstract:RESULTS:w{index}" for index in range(len(windows))
    ]
    assert all("\nRESULTS: " in chunk.body for chunk in windows)
    assert covered(chunks, 100)


def test_unstructured_abstract_uses_sentence_windows_with_overlap():
    chunks = chunk_item(article([("abstract", None, paragraph(150))]), words)
    assert_invariants(chunks)
    assert len(chunks) >= 3
    assert [chunk.locator for chunk in chunks] == [f"abstract:w{i}" for i in range(len(chunks))]
    assert all(chunk.token_count <= WINDOW_TOKENS for chunk in chunks)
    assert covered(chunks, 150)
    for left, right in itertools.pairwise(chunks):
        right_sentences = split_sentences(right.body.split("\n", 1)[1])
        shared = [text for text in right_sentences if text in left.body]
        assert shared, "consecutive windows overlap"
        assert sum(words(text) for text in shared) <= OVERLAP_TOKENS
        # The overlap is a prefix of the next window, never the whole window.
        assert right_sentences[: len(shared)] == shared
        assert len(shared) < len(right_sentences)


def test_long_title_is_kept_in_the_first_window_only():
    title = " ".join(["Longtitle"] * (TITLE_HEADER_MAX_TOKENS + 4)) + "."
    chunks = chunk_item(article([("abstract", None, paragraph(120))], title=title), words)
    assert_invariants(chunks)
    assert chunks[0].body.startswith(title)
    assert all("Longtitle" not in chunk.body for chunk in chunks[1:])


def test_a_single_long_sentence_is_split_by_words():
    long_sentence = " ".join(f"token{index}" for index in range(1000)) + "."
    chunks = chunk_item(article([("abstract", None, long_sentence)]), words)
    assert_invariants(chunks)
    tokens = {word.rstrip(".") for chunk in chunks for word in chunk.body.split()}
    assert {f"token{index}" for index in range(1000)} <= tokens


def test_short_trial_is_one_registry_chunk():
    item = trial([("trial_summary", "Brief summary", "Synthetic registry summary.")])
    chunks = chunk_item(item, words)
    assert [chunk.locator for chunk in chunks] == ["registry"]
    assert chunks[0].body == "Synthetic registry entry.\nBrief summary: Synthetic registry summary."
    assert_invariants(chunks)


def test_long_trial_is_truncated_at_a_sentence_boundary():
    item = trial(
        [
            ("trial_summary", "Brief summary", paragraph(40)),
            ("trial_summary", "Detailed description", paragraph(40, start=40)),
        ]
    )
    chunks = chunk_item(item, words)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk.locator == "registry:truncated"
    assert_invariants(chunks)
    assert chunk.token_count > MAX_CHUNK_TOKENS - 10
    assert chunk.body.endswith("gamma.")
    assert "Detailed description: " + sentence(40) in chunk.body
    assert sentence(79) not in chunk.body


def test_full_text_leaves_out_references_tables_and_figures():
    texts = [
        ("abstract", None, "Short synthetic abstract."),
        ("full_text", "Introduction", "Synthetic introduction text."),
        ("full_text", "Reference values", "Synthetic reference interval text."),
        ("full_text", "References", "Synthetic citation list."),
        ("full_text", "Table 1. Baseline", "Synthetic table cells."),
        ("full_text", "Figure 2", "Synthetic figure legend."),
        ("full_text", "Fig. 3", "Synthetic figure legend three."),
        ("full_text", "Tablet use", "Synthetic device text."),
    ]
    chunks = chunk_item(article(texts), words)
    assert_invariants(chunks)
    assert chunks[0].locator == "title+abstract"
    body = "\n".join(chunk.body for chunk in chunks[1:])
    assert "Synthetic introduction text." in body
    assert "Synthetic reference interval text." in body
    assert "Synthetic device text." in body
    for excluded in ("citation list", "table cells", "figure legend"):
        assert excluded not in body
    assert chunks[1].locator == "full_text:Introduction|Reference values|Tablet use"


def test_too_many_chunks_is_refused():
    texts = [("full_text", f"Section {index}", paragraph(300)) for index in range(30)]
    with pytest.raises(ChunkingError) as error:
        chunk_item(article(texts), words)
    assert error.value.code == "too-many-chunks"


def test_bad_counter_and_unsplittable_text_are_refused():
    item = article([("abstract", None, "Synthetic text.")])
    with pytest.raises(ChunkingError) as error:
        chunk_item(item, lambda text: -1)
    assert error.value.code == "token-count-invalid"
    with pytest.raises(ChunkingError) as error:
        chunk_item(item, lambda text: True)
    assert error.value.code == "token-count-invalid"
    blob = article([("abstract", None, "x" * 600)])
    with pytest.raises(ChunkingError) as error:
        chunk_item(blob, len)
    assert error.value.code == "unsplittable-text"


def test_a_counter_that_is_not_additive_still_yields_bounded_chunks():
    # Joining text costs extra tokens here, as subword tokenizers sometimes do.
    def count(text: str) -> int:
        return len(text.split()) + 3 * text.count(" Synthetic")

    chunks = chunk_item(article([("abstract", None, paragraph(150))]), count)
    assert_invariants(chunks, count)
    assert covered(chunks, 150)


def test_chunking_is_deterministic_and_ids_are_stable():
    item = article([("abstract", None, paragraph(120))])
    assert chunk_item(item, words) == chunk_item(item, words)
    item_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    assert chunk_id(item_id, 0) == chunk_id(item_id, 0, "c1")
    assert chunk_id(item_id, 0) != chunk_id(item_id, 1)
    assert chunk_id(item_id, 0) != chunk_id(item_id, 0, "c2")


def test_split_sentences():
    text = 'He said "stop." Then 3 left (n=4). e.g. lower stays\nNew line? Yes.'
    assert split_sentences(text) == [
        'He said "stop."',
        "Then 3 left (n=4). e.g. lower stays",
        "New line?",
        "Yes.",
    ]
