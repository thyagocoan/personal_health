"""RESEARCH-05 normalisation: identifiers, canonical keys, hashes, merge and de-duplication."""

import dataclasses
from datetime import date

import pytest

from api.research.normalise import (
    InvalidItem,
    Item,
    Link,
    TextPart,
    canonical_key,
    clean_text,
    content_sha256,
    deduplicate,
    identifier_keys,
    is_changed,
    make_texts,
    merge,
    normalise_doi,
    normalise_licence,
    normalise_nct,
    normalise_pmcid,
    normalise_pmid,
    rights_class_for,
    slug,
    text_sha256,
    version_links,
)


def article(**overrides) -> Item:
    values = {
        "kind": "article",
        "source_id": "pubmed",
        "title": "Synthetic fixture title.",
        "record_revision": "v1:2026-12-10",
        "pmid": 99000001,
        "doi": "10.5555/synthetic.0001",
        "journal": "Synthetic Journal of Fixtures",
        "language": "eng",
        "published_date": date(2026, 9, 18),
        "entry_date": date(2026, 12, 9),
        "study_type": ("systematic_review", "journal_article"),
        "population_tag": "human",
        "texts": make_texts([("abstract", "BACKGROUND", "Synthetic background.")]),
        "topics": frozenset({"exam:ferritin"}),
    }
    values.update(overrides)
    return Item(**values)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10.5555/Synthetic.0001", "10.5555/synthetic.0001"),
        ("https://doi.org/10.5555/X", "10.5555/x"),
        ("http://dx.doi.org/10.5555/x", "10.5555/x"),
        ("doi: 10.5555/x.", "10.5555/x"),
        ("10.12/x", None),
        ("not a doi", None),
        ("10.5555/has space", None),
        (None, None),
    ],
)
def test_doi_normalisation(raw, expected):
    assert normalise_doi(raw) == expected


def test_identifier_normalisation():
    assert normalise_pmid("99000001") == 99000001
    assert normalise_pmid(" 42 ") == 42
    for bad in ("0", "-1", "1e3", "12345678901", True, 1.5, None):
        assert normalise_pmid(bad) is None
    assert normalise_nct("nct99000001") == "NCT99000001"
    assert normalise_nct("NCT9900000") is None
    assert normalise_pmcid("pmc123") == "PMC123"
    assert normalise_pmcid("123") is None
    assert normalise_licence(" CC BY-NC-ND ") == "cc by-nc-nd"
    assert normalise_licence("cc_by") == "cc by"
    assert normalise_licence("<script>") is None


def test_clean_text_removes_controls_and_refuses_overlong_text():
    assert clean_text("  a\u200b\x07  b\t\nc ", 50) == "a b c"
    assert clean_text("a\r\n\n\n\nb   c", 50, keep_newlines=True) == "a\n\nb c"
    assert clean_text("   ", 10) is None
    assert clean_text("é", 10) == "é"
    with pytest.raises(InvalidItem) as raised:
        clean_text("x" * 11, 10)
    assert raised.value.code == "text-too-long"


def test_slug():
    assert slug("Randomized Controlled Trial") == "randomized_controlled_trial"
    assert slug("Meta-Analysis") == "meta_analysis"
    assert slug("Revisão sistemática") == "revisao_sistematica"
    assert slug("***") is None


def test_canonical_key_precedence_by_kind():
    assert canonical_key("article", pmid=1, doi="10.5555/a") == "pmid:1"
    assert canonical_key("article", doi="10.5555/a") == "doi:10.5555/a"
    assert canonical_key("trial", nct_id="NCT99000001") == "nct:NCT99000001"
    assert (
        canonical_key("preprint", pmid=1, doi="10.1101/x", preprint_server="medrxiv")
        == "ppr:medrxiv:10.1101/x"
    )
    assert canonical_key("preprint", pmid=1, doi="10.1101/x") == "pmid:1"
    with pytest.raises(InvalidItem):
        canonical_key("article")
    with pytest.raises(InvalidItem):
        canonical_key("trial", pmid=1)


def test_rights_class_follows_the_kind_and_licence_only():
    assert rights_class_for("article", None) == "abstract_only"
    assert rights_class_for("article", "cc by") == "open_cc"
    assert rights_class_for("article", "cc0") == "open_cc"
    assert rights_class_for("article", "public domain") == "public_domain"
    assert rights_class_for("article", "implied-oa") == "abstract_only"
    assert rights_class_for("preprint", "cc by") == "preprint_licence"
    assert rights_class_for("trial", None) == "registry"


def test_item_derives_its_key_and_rights_and_sorts_its_sets():
    item = article(
        licence="cc by",
        links=(Link("trial_of", "nct:NCT99000002"), Link("erratum_in", "pmid:5")),
    )
    assert item.canonical_key == "pmid:99000001"
    assert item.rights_class == "open_cc"
    assert item.study_type == ("journal_article", "systematic_review")
    assert item.links[0] == Link("erratum_in", "pmid:5")
    with pytest.raises(TypeError):
        Item(canonical_key="pmid:1", kind="article", source_id="x", title="t", record_revision="r")


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"kind": "book"}, "kind-invalid"),
        ({"status": "hidden"}, "status-invalid"),
        ({"title": ""}, "title-invalid"),
        ({"title": "x" * 1001}, "title-invalid"),
        ({"topics": frozenset({"exam:Ferritin"})}, "topic-invalid"),
        ({"topics": frozenset({"owner:x"})}, "topic-invalid"),
        ({"doi": "10.5555/UPPER"}, "doi-invalid"),
        ({"pmid": 0}, "pmid-invalid"),
        ({"language": "english"}, "language-invalid"),
        ({"study_type": ("Systematic Review",)}, "study-type-invalid"),
        ({"links": (Link("cites", "pmid:1"),)}, "link-invalid"),
        ({"links": (Link("trial_of", "https://evil.example"),)}, "link-invalid"),
        ({"texts": (TextPart(0, "abstract", None, "x" * 20001),)}, "text-invalid"),
        ({"texts": (TextPart(1, "abstract", None, "x"),)}, "text-order-invalid"),
        ({"status_sources": ("owner",)}, "status-source-invalid"),
        ({"pmid": None, "doi": None}, "missing-identifier"),
    ],
)
def test_item_validation(overrides, code):
    with pytest.raises(InvalidItem) as raised:
        article(**overrides)
    assert raised.value.code == code


def test_content_hash_ignores_topics_and_set_order_but_not_stored_fields():
    base = article()
    same = article(
        study_type=("journal_article", "systematic_review"), topics=frozenset({"goal:steps"})
    )
    assert content_sha256(base) == content_sha256(same)
    assert not is_changed(content_sha256(base), same)
    for change in (
        {"texts": make_texts([("abstract", "BACKGROUND", "Synthetic background, revised.")])},
        {"status": "retracted", "status_sources": ("pubmed",)},
        {"licence": "cc by"},
        {"record_revision": "v2:2026-12-11"},
    ):
        assert is_changed(content_sha256(base), article(**change))
    assert is_changed(None, base)
    assert len(content_sha256(base)) == 32


def test_text_hash_covers_only_what_is_chunked_or_summarised():
    base = article()
    assert text_sha256(base) == text_sha256(article(licence="cc by", status="corrected"))
    assert text_sha256(base) != text_sha256(article(title="Synthetic fixture title, revised."))
    assert text_sha256(base) != text_sha256(article(published_date=date(2025, 1, 1)))


def test_merge_unions_topics_and_links_and_keeps_enrichment_and_the_worst_status():
    existing = article(
        licence="cc by",
        is_open_access=True,
        status="retracted",
        status_sources=("crossref",),
        links=(Link("retraction_in", "doi:10.5555/notice"),),
    )
    incoming = article(
        record_revision="v2:2026-12-11",
        topics=frozenset({"goal:steps"}),
        links=(Link("trial_of", "nct:NCT99000002"),),
    )
    merged = merge(existing, incoming)
    assert merged.topics == {"exam:ferritin", "goal:steps"}
    assert merged.record_revision == "v2:2026-12-11"
    assert merged.licence == "cc by"
    assert merged.rights_class == "open_cc"
    assert merged.is_open_access is True
    assert merged.status == "retracted"
    assert merged.status_sources == ("crossref",)
    assert set(merged.links) == {
        Link("retraction_in", "doi:10.5555/notice"),
        Link("trial_of", "nct:NCT99000002"),
    }


def test_merge_refuses_different_items_or_kinds():
    with pytest.raises(InvalidItem):
        merge(article(), article(pmid=99000002, doi="10.5555/other"))
    preprint = article(kind="preprint", preprint_server="medrxiv", doi="10.1101/x")
    with pytest.raises(InvalidItem):
        merge(article(), preprint)


def test_deduplicate_collapses_the_same_item_from_two_topics():
    first = article(topics=frozenset({"exam:ferritin"}))
    second = article(topics=frozenset({"exam:iron"}))
    other = article(pmid=99000002, doi=None)
    result = deduplicate([first, other, second])
    assert [item.canonical_key for item in result] == ["pmid:99000001", "pmid:99000002"]
    assert result[0].topics == {"exam:ferritin", "exam:iron"}


def test_deduplicate_joins_a_doi_only_record_to_its_pmid_record_and_bridges_groups():
    doi_only = article(pmid=None, doi="10.5555/synthetic.0001", topics=frozenset({"goal:steps"}))
    pmid_only = article(pmid=99000001, doi=None, topics=frozenset({"exam:iron"}))
    both = article()
    result = deduplicate([doi_only, pmid_only, both])
    assert len(result) == 1
    assert result[0].canonical_key == "pmid:99000001"
    assert result[0].topics == {"goal:steps", "exam:iron", "exam:ferritin"}
    assert identifier_keys(result[0]) == {"pmid:99000001", "doi:10.5555/synthetic.0001"}


def test_a_preprint_and_its_journal_version_are_linked_not_merged():
    preprint = Item(
        kind="preprint",
        source_id="biorxiv",
        title="Synthetic fixture preprint.",
        record_revision="1",
        doi="10.1101/2026.11.01.99000003",
        preprint_server="medrxiv",
        preprint_version=1,
    )
    journal = article()
    linked_preprint, linked_journal = version_links(preprint, journal)
    assert linked_preprint.canonical_key == "ppr:medrxiv:10.1101/2026.11.01.99000003"
    assert linked_preprint.rights_class == "preprint_licence"
    assert linked_preprint.published_version_key == "pmid:99000001"
    assert Link("published_as", "pmid:99000001") in linked_preprint.links
    assert Link("preprint_of", linked_preprint.canonical_key) in linked_journal.links
    assert len(deduplicate([linked_preprint, linked_journal])) == 2
    with pytest.raises(InvalidItem):
        version_links(journal, preprint)


def test_replace_recomputes_derived_fields():
    item = dataclasses.replace(article(), licence="cc by-nc")
    assert item.rights_class == "open_cc"
    item = dataclasses.replace(item, pmid=None)
    assert item.canonical_key == "doi:10.5555/synthetic.0001"
