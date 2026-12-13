"""Europe PMC licence and open-access enrichment by PMID (RESEARCH_LAYER §3.2 step 7).

Only identifiers PubMed returned are sent, in fixed batches. `resultType=core` is needed:
`lite` results carry no `license` field (checked live on 11 December 2026).
"""

import dataclasses
from collections.abc import Iterable
from typing import NamedTuple

from ..egress import EgressClient, parse_json
from ..normalise import Item, normalise_doi, normalise_licence, normalise_pmcid, normalise_pmid
from . import SourceError

SOURCE_ID = "europepmc"
HOST = "www.ebi.ac.uk"
PATH = "/europepmc/webservices/rest/search"
BATCH = 100
ATTRIBUTION = "Europe PMC"


class Enrichment(NamedTuple):
    pmid: int
    pmcid: str | None
    doi: str | None
    licence: str | None
    is_open_access: bool | None


def search_params(pmids: list[int]) -> list[tuple[str, str]]:
    query = "(" + " OR ".join(f"EXT_ID:{pmid}" for pmid in pmids) + ") AND SRC:MED"
    return [
        ("query", query),
        ("resultType", "core"),
        ("format", "json"),
        ("pageSize", str(BATCH)),
    ]


def _flag(value: object) -> bool | None:
    return {"Y": True, "N": False}.get(value) if isinstance(value, str) else None


def parse_search(body: bytes, requested: Iterable[int]) -> dict[int, Enrichment]:
    """Enrichment for requested PMIDs only; any other result is ignored."""
    wanted = set(requested)
    data = parse_json(body)
    results = data.get("resultList") if isinstance(data, dict) else None
    results = results.get("result") if isinstance(results, dict) else None
    if not isinstance(results, list) or len(results) > BATCH:
        raise SourceError("europepmc-malformed")
    found: dict[int, Enrichment] = {}
    for record in results:
        if not isinstance(record, dict) or record.get("source") != "MED":
            continue
        pmid = normalise_pmid(record.get("pmid"))
        if pmid is None or pmid not in wanted or pmid in found:
            continue
        found[pmid] = Enrichment(
            pmid,
            normalise_pmcid(record.get("pmcid")),
            normalise_doi(record.get("doi")),
            normalise_licence(record.get("license")),
            _flag(record.get("isOpenAccess")),
        )
    return found


def enrich(client: EgressClient, pmids: Iterable[int]) -> dict[int, Enrichment]:
    """Licence and open-access flags for the PMIDs, in ascending batches of 100."""
    ordered = sorted({pmid for pmid in pmids if normalise_pmid(pmid) == pmid})
    found: dict[int, Enrichment] = {}
    for start in range(0, len(ordered), BATCH):
        batch = ordered[start : start + BATCH]
        response = client.get(HOST, PATH, search_params(batch), kind="json")
        found.update(parse_search(response.body, batch))
    return found


def apply(item: Item, enrichment: Enrichment) -> Item:
    """The item with Europe PMC's licence, open-access flag and missing identifiers.

    The rights class follows from the licence. A DOI that disagrees with PubMed's is ignored.
    """
    if item.pmid != enrichment.pmid:
        raise SourceError("enrichment-mismatch")
    return dataclasses.replace(
        item,
        licence=enrichment.licence if enrichment.licence is not None else item.licence,
        is_open_access=(
            enrichment.is_open_access
            if enrichment.is_open_access is not None
            else item.is_open_access
        ),
        pmcid=item.pmcid or enrichment.pmcid,
        doi=item.doi or enrichment.doi,
    )
