"""RESEARCH-LIBRARY-DETAILS without a database: authors and sponsors from each source's record,
the bounds `normalise` puts on them, and their place outside the content hash.

Synthetic records only. The store, the job's backfill and the endpoint are tested against
PostgreSQL in tests/integration/research/test_item_details.py.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from api.research import normalise
from api.research.sources import biorxiv, ctgov, openalex, pubmed

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "research"


def efetch(authors_xml: str, pmid: int = 39990001) -> bytes:
    return f"""<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID Version="1">{pmid}</PMID>
<Article><Journal><Title>Synthetic Journal</Title></Journal>
<ArticleTitle>Synthetic details paper</ArticleTitle>
<AuthorList>{authors_xml}</AuthorList></Article></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">{pmid}</ArticleId></ArticleIdList>
</PubmedData></PubmedArticle></PubmedArticleSet>""".encode()


# --------------------------------------------------------------------------- PubMed


def test_pubmed_authors_keep_order_initials_groups_and_skip_invalid_entries():
    body = efetch(
        "<Author><LastName>Fixture</LastName><ForeName>Ann</ForeName><Initials>A</Initials>"
        "</Author>"
        "<Author ValidYN='N'><LastName>Wrong</LastName><Initials>W</Initials></Author>"
        "<Author><CollectiveName>Synthetic Study Group</CollectiveName></Author>"
        "<Author><LastName>Sample</LastName><ForeName>Bea</ForeName></Author>"
        "<Author><Initials>Q</Initials></Author>"
        "<Author><LastName>  </LastName></Author>"
    )
    (item,) = pubmed.parse_efetch(body).items
    assert item.authors == ("Fixture A", "Synthetic Study Group", "Sample Bea", "Q")


def test_pubmed_authors_are_capped_in_count_and_length():
    many = "".join(
        f"<Author><LastName>Name{n}</LastName><Initials>X</Initials></Author>" for n in range(40)
    )
    (item,) = pubmed.parse_efetch(efetch(many)).items
    assert len(item.authors) == normalise.MAX_AUTHORS
    assert item.authors[0] == "Name0 X" and item.authors[-1] == "Name24 X"
    long = "<Author><CollectiveName>" + "G" * 900 + "</CollectiveName></Author>"
    (item,) = pubmed.parse_efetch(efetch(long)).items
    assert item.authors == ("G" * normalise.MAX_AUTHOR,)


def test_a_pubmed_record_without_authors_has_none():
    (item,) = pubmed.parse_efetch(efetch("")).items
    assert item.authors == ()


# --------------------------------------------------------------------------- bioRxiv, CT.gov


def test_preprint_authors_come_from_the_feed_string():
    body = (FIXTURES / "extra" / "biorxiv" / "details_medrxiv_page1.json").read_bytes()
    result, _ = biorxiv.parse_details(body, "medrxiv", 0)
    records = {(r["doi"], int(r["version"])): r for r in json.loads(body)["collection"]}
    assert result.items
    for item in result.items:
        record = records[(item.doi, item.preprint_version)]
        names = tuple(part.strip() for part in record["authors"].split(";") if part.strip())
        assert item.authors == names and names
    assert biorxiv._authors("Fixture, A.; Fixture, B. A.") == ("Fixture, A.", "Fixture, B. A.")
    assert biorxiv._authors(" ; Solo, S.;; ") == ("Solo, S.",)
    assert biorxiv._authors(None) == ()


def study(sponsor: object) -> dict:
    protocol = {
        "identificationModule": {"nctId": "NCT99000101", "briefTitle": "Synthetic sponsor trial"},
        "statusModule": {"overallStatus": "RECRUITING"},
    }
    if sponsor is not None:
        protocol["sponsorCollaboratorsModule"] = {"leadSponsor": {"name": sponsor}}
    return {"protocolSection": protocol}


def test_trial_sponsor_is_the_lead_sponsor_and_is_asked_for():
    assert "protocolSection.sponsorCollaboratorsModule.leadSponsor" in ctgov.FIELDS
    for value, expected in (
        ("Synthetic University Hospital", "Synthetic University Hospital"),
        ("  Spaced \t Sponsor ", "Spaced Sponsor"),
        ("S" * 400, "S" * normalise.MAX_SPONSOR),
        ("", None),
        (42, None),
        (None, None),
    ):
        body = json.dumps({"studies": [study(value)]}).encode()
        (item,) = ctgov.parse_studies(body)[0].items
        assert item.sponsor == expected, value


# --------------------------------------------------------------------------- OpenAlex


def works(authorships: object) -> bytes:
    record = {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1101/2026.01.01.000001",
              "is_retracted": False, "open_access": {"is_oa": True}}  # fmt: skip
    if authorships is not None:
        record["authorships"] = authorships
    return json.dumps({"meta": {"count": 1}, "results": [record]}).encode()


def test_openalex_authors_only_with_the_authorships_select():
    doi = "10.1101/2026.01.01.000001"
    named = [{"author": {"display_name": "Ann Fixture"}}, {"author": {}},
             {"author": {"display_name": "Bea Sample"}}, "junk"]  # fmt: skip
    work = openalex.parse_works(works(named), [doi]).works[doi]
    assert work.authors == ("Ann Fixture", "Bea Sample")
    assert openalex.parse_works(works(None), [doi]).works[doi].authors == ()
    assert openalex.parse_works(works({"not": "a list"}), [doi]).works[doi].authors == ()
    assert dict(openalex.params([doi]))["select"] == openalex.SELECT
    assert "authorships" not in openalex.SELECT
    assert dict(openalex.params([doi], openalex.SELECT_AUTHORS))["select"].endswith(",authorships")
    with pytest.raises(Exception, match="openalex-select-invalid"):
        openalex.params([doi], "id,abstract_inverted_index")


# --------------------------------------------------------------------------- normalise


def base(**changes) -> normalise.Item:
    return normalise.Item(kind="article", source_id="pubmed", title="Synthetic paper",
                          record_revision="v1", pmid=39990002, **changes)  # fmt: skip


def test_authors_and_sponsor_are_not_part_of_the_content_hash():
    plain = base()
    named = base(authors=("Fixture A",), sponsor="Synthetic Sponsor")
    assert normalise.content_sha256(plain) == normalise.content_sha256(named)
    assert normalise.text_sha256(plain) == normalise.text_sha256(named)
    # Any other field still changes it.
    assert normalise.content_sha256(plain) != normalise.content_sha256(base(journal="J"))


def test_items_refuse_unbounded_or_unsafe_names():
    for authors in (("",), ("a\x1fb",), ("x" * (normalise.MAX_AUTHOR + 1),),
                    tuple(f"n{i}" for i in range(normalise.MAX_AUTHORS + 1)), (3,)):  # fmt: skip
        with pytest.raises(normalise.InvalidItem, match="authors-invalid"):
            base(authors=authors)
    for sponsor in ("", "s" * (normalise.MAX_SPONSOR + 1)):
        with pytest.raises(normalise.InvalidItem, match="sponsor-invalid"):
            base(sponsor=sponsor)


def test_clean_helpers_drop_controls_and_empties():
    assert normalise.clean_authors(["  A  B ", None, 7, "", "C\x00D", "\x1f"]) == ("A B", "CD")
    assert normalise.clean_sponsor("  X\u200b Y ") == "X Y"
    assert normalise.clean_sponsor(None) is None and normalise.clean_sponsor(1) is None


def test_merge_keeps_known_names_when_a_record_has_none():
    stored = base(authors=("Fixture A",), sponsor=None)
    incoming = dataclasses.replace(base(), record_revision="v2")
    assert normalise.merge(stored, incoming).authors == ("Fixture A",)
    newer = base(authors=("Fixture A", "Sample B"))
    assert normalise.merge(stored, newer).authors == ("Fixture A", "Sample B")
