"""PubMed E-utilities: constant topic searches by entry date, then efetch in batches.

RESEARCH_LAYER §3.2 step 3. Requests carry `tool=phi-research` and never an email or key.

No `email` parameter is sent to NCBI (RD9). NCBI asks for `tool` and `email` from distributed
software so it can contact the developer of a program many people run. This job is not
distributed software: it is one owner's private daily task, paced below the keyless limit of
3 requests a second. An email would identify the owner on every request and add nothing NCBI
needs (research-sources.md, open item 2).
"""

import re
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from typing import NamedTuple
from xml.etree.ElementTree import Element

from ..egress import TOOL, EgressClient, parse_json, parse_xml
from ..normalise import (
    MAX_BODY,
    MAX_JOURNAL,
    MAX_LABEL,
    MAX_TITLE,
    InvalidItem,
    Item,
    Link,
    clean_authors,
    clean_text,
    make_texts,
    normalise_doi,
    normalise_nct,
    normalise_pmcid,
    normalise_pmid,
    slug,
)
from . import (
    ParseResult,
    Rejected,
    SourceError,
    Window,
    check_topic_key,
    check_window,
    mapping,
    query_text,
)

SOURCE_ID = "pubmed"
HOST = "eutils.ncbi.nlm.nih.gov"
ESEARCH = "/entrez/eutils/esearch.fcgi"
EFETCH = "/entrez/eutils/efetch.fcgi"
# esearch returns at most 10,000 identifiers; a larger window is split in two.
ESEARCH_RETMAX = 10_000
EFETCH_BATCH = 200
ATTRIBUTION = "Courtesy of the U.S. National Library of Medicine"
_LANGUAGE = re.compile(r"[a-z]{3}")
_NCT_IN_TEXT = re.compile(r"\bNCT[0-9]{8}\b")
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
# CommentsCorrections RefType -> link relation and the status it implies for this record.
_CORRECTIONS = {
    "RetractionIn": ("retraction_in", "retracted"),
    "ExpressionOfConcernIn": ("concern_in", "concern"),
    "ErratumIn": ("erratum_in", "corrected"),
}
_SEVERITY = ("active", "corrected", "concern", "withdrawn", "retracted")


class SearchResult(NamedTuple):
    count: int
    pmids: list[int]


def build_term(topic: Mapping, scope: Mapping) -> str:
    """`(<topic query>) AND (<scope filter>) AND (<languages>)`, all repository constants."""
    parts = [query_text(mapping(topic).get("pubmed"))]
    scope = mapping(scope)
    if scope.get("pubmed_filter") is not None:
        parts.append(query_text(scope["pubmed_filter"]))
    languages = scope.get("languages")
    if languages is not None:
        if not isinstance(languages, list) or not languages:
            raise SourceError("query-invalid")
        for language in languages:
            if not isinstance(language, str) or _LANGUAGE.fullmatch(language) is None:
                raise SourceError("query-invalid")
        parts.append(" OR ".join(f"{language}[la]" for language in languages))
    return query_text(" AND ".join(f"({part})" for part in parts))


def _pubmed_date(value: date) -> str:
    return value.strftime("%Y/%m/%d")


def esearch_params(term: str, window: Window) -> list[tuple[str, str]]:
    return [
        ("db", "pubmed"),
        ("term", term),
        ("datetype", "edat"),
        ("mindate", _pubmed_date(window.start)),
        ("maxdate", _pubmed_date(window.end)),
        ("retstart", "0"),
        ("retmax", str(ESEARCH_RETMAX)),
        ("retmode", "json"),
        ("tool", TOOL),
    ]


def efetch_params(pmids: Iterable[int]) -> list[tuple[str, str]]:
    return [
        ("db", "pubmed"),
        ("id", ",".join(str(pmid) for pmid in pmids)),
        ("retmode", "xml"),
        ("rettype", "abstract"),
        ("tool", TOOL),
    ]


def parse_esearch(body: bytes) -> SearchResult:
    data = parse_json(body)
    result = data.get("esearchresult") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        raise SourceError("pubmed-malformed")
    if result.get("ERROR"):
        raise SourceError("pubmed-error")
    count = result.get("count")
    ids = result.get("idlist")
    if not isinstance(count, str) or not count.isdigit() or not isinstance(ids, list):
        raise SourceError("pubmed-malformed")
    if len(ids) > ESEARCH_RETMAX or len(ids) > int(count):
        raise SourceError("pubmed-malformed")
    pmids = [normalise_pmid(value) if isinstance(value, str) else None for value in ids]
    if any(pmid is None for pmid in pmids):
        raise SourceError("pubmed-malformed")
    return SearchResult(int(count), sorted({pmid for pmid in pmids if pmid is not None}))


def search(
    client: EgressClient, topic_key: str, topic: Mapping, scope: Mapping, window: Window
) -> list[int]:
    """PMIDs entered in the window for one topic. Splits windows that exceed esearch's cap."""
    check_topic_key(topic_key)
    term = build_term(topic, scope)
    pending = [check_window(window)]
    found: set[int] = set()
    while pending:
        part = pending.pop()
        response = client.get(
            HOST,
            ESEARCH,
            esearch_params(term, part),
            kind="json",
            topic_key=topic_key,
            window=(part.start, part.end),
        )
        result = parse_esearch(response.body)
        if result.count > ESEARCH_RETMAX:
            if part.start == part.end:
                raise SourceError("window-too-large")
            middle = part.start + (part.end - part.start) // 2
            # Earlier half first, so the request order is fixed for a given window.
            pending.append(Window(middle + timedelta(days=1), part.end))
            pending.append(Window(part.start, middle))
            continue
        found.update(result.pmids)
    return sorted(found)


def _text(node: Element | None) -> str | None:
    return None if node is None else "".join(node.itertext())


def _date(node: Element | None) -> date | None:
    """A complete Year/Month/Day date, else None; partial dates are not padded."""
    if node is None:
        return None
    year, month, day = (_text(node.find(name)) for name in ("Year", "Month", "Day"))
    if not year or not month or not day:
        return None
    month = month.strip().lower()
    number = _MONTHS.get(month[:3]) if not month.isdigit() else int(month)
    try:
        return date(int(year), number or 0, int(day))
    except ValueError:
        return None


def _authors(article: Element) -> tuple[str, ...]:
    """`AuthorList` in order as display names: "LastName Initials" (or ForeName), or the
    group's CollectiveName. Entries marked `ValidYN="N"` are left out."""
    names: list[str] = []
    for author in article.findall("AuthorList/Author"):
        if author.get("ValidYN", "Y") == "N":
            continue
        collective = (_text(author.find("CollectiveName")) or "").strip()
        if collective:
            names.append(collective)
            continue
        last = (_text(author.find("LastName")) or "").strip()
        initials = (_text(author.find("Initials")) or _text(author.find("ForeName")) or "").strip()
        name = " ".join(part for part in (last, initials) if part)
        if name:
            names.append(name)
    return clean_authors(names)


def _status(current: str, candidate: str) -> str:
    return current if _SEVERITY.index(current) >= _SEVERITY.index(candidate) else candidate


def _preprint_server(journal: str | None) -> str | None:
    lowered = (journal or "").lower()
    for server in ("medrxiv", "biorxiv"):
        if server in lowered:
            return server
    return None


def _article(node: Element, topics: frozenset[str]) -> Item:
    citation = node.find("MedlineCitation")
    article = citation.find("Article") if citation is not None else None
    pmid_node = citation.find("PMID") if citation is not None else None
    pmid = normalise_pmid(_text(pmid_node))
    if citation is None or article is None or pmid is None or pmid_node is None:
        raise InvalidItem("missing-identifier")
    version = pmid_node.get("Version", "1")
    if not version.isdigit() or len(version) > 4:
        raise InvalidItem("revision-invalid")
    title = clean_text(_text(article.find("ArticleTitle")), MAX_TITLE) or clean_text(
        _text(article.find("VernacularTitle")), MAX_TITLE
    )
    if title is None:
        raise InvalidItem("missing-title")
    journal_node = article.find("Journal")
    journal = None
    if journal_node is not None:
        journal = clean_text(_text(journal_node.find("Title")), MAX_JOURNAL) or clean_text(
            _text(journal_node.find("ISOAbbreviation")), MAX_JOURNAL
        )
    parts = []
    abstract = article.find("Abstract")
    for section in abstract.findall("AbstractText") if abstract is not None else ():
        body = clean_text(_text(section), MAX_BODY)
        if body is None:
            continue
        label = clean_text(section.get("Label"), MAX_LABEL * 4)
        parts.append(("abstract", label[:MAX_LABEL] if label else None, body))
    language = None
    for node_language in article.findall("Language"):
        value = (_text(node_language) or "").strip().lower()
        if _LANGUAGE.fullmatch(value):
            language = value
            break
    study_type = tuple(
        value
        for value in (
            slug(_text(kind) or "")
            for kind in article.findall("PublicationTypeList/PublicationType")
        )
        if value
    )
    descriptors = {
        (_text(name) or "").strip()
        for name in citation.findall("MeshHeadingList/MeshHeading/DescriptorName")
    }
    humans, animals = "Humans" in descriptors, "Animals" in descriptors
    population = (
        "human_and_animal"
        if humans and animals
        else "human"
        if humans
        else "animal"
        if animals
        else "unknown"
    )
    status = "retracted" if "retracted_publication" in study_type else "active"
    links: set[Link] = set()
    for correction in citation.findall("CommentsCorrectionsList/CommentsCorrections"):
        mapped = _CORRECTIONS.get(correction.get("RefType", ""))
        if mapped is None:
            continue
        relation, implied = mapped
        status = _status(status, implied)
        target = normalise_pmid(_text(correction.find("PMID")))
        if target is not None:
            links.add(Link(relation, f"pmid:{target}"))
    for bank in article.findall("DataBankList/DataBank"):
        if (_text(bank.find("DataBankName")) or "").strip() != "ClinicalTrials.gov":
            continue
        for accession in bank.findall("AccessionNumberList/AccessionNumber"):
            nct = normalise_nct(_text(accession))
            if nct is not None:
                links.add(Link("trial_of", f"nct:{nct}"))
    for _, _, body in parts:
        for match in _NCT_IN_TEXT.findall(body):
            links.add(Link("trial_of", f"nct:{match}"))
    doi = pmcid = None
    pubmed_data = node.find("PubmedData")
    ids = pubmed_data.findall("ArticleIdList/ArticleId") if pubmed_data is not None else []
    for identifier in ids:
        if identifier.get("IdType") == "doi" and doi is None:
            doi = normalise_doi(_text(identifier))
        elif identifier.get("IdType") == "pmc" and pmcid is None:
            pmcid = normalise_pmcid(_text(identifier))
    if doi is None:
        for location in article.findall("ELocationID"):
            if location.get("EIdType") == "doi" and location.get("ValidYN", "Y") == "Y":
                doi = normalise_doi(_text(location))
                break
    entry_date = None
    history_dates = pubmed_data.findall("History/PubMedPubDate") if pubmed_data is not None else []
    for history in history_dates:
        if history.get("PubStatus") == "entrez":
            entry_date = _date(history)
            break
    published = None
    for article_date in article.findall("ArticleDate"):
        published = _date(article_date)
        if published is not None:
            break
    if published is None and journal_node is not None:
        published = _date(journal_node.find("JournalIssue/PubDate"))
    revised = _date(citation.find("DateRevised"))
    revision = f"v{version}:{revised.isoformat()}" if revised else f"v{version}"
    is_preprint = "preprint" in study_type
    return Item(
        kind="preprint" if is_preprint else "article",
        source_id=SOURCE_ID,
        title=title,
        record_revision=revision,
        pmid=pmid,
        pmcid=pmcid,
        doi=doi,
        preprint_server=_preprint_server(journal) if is_preprint else None,
        journal=journal,
        language=language,
        published_date=published,
        entry_date=entry_date,
        study_type=study_type,
        population_tag=population,
        status=status,
        status_sources=("pubmed",) if status != "active" else (),
        authors=_authors(article),
        texts=make_texts(parts),
        links=tuple(links),
        topics=topics,
    )


def parse_efetch(
    body: bytes, requested: Iterable[int] | None = None, topics: Iterable[str] = ()
) -> ParseResult:
    """Items from an efetch `PubmedArticleSet`; records that cannot be used are listed."""
    root = parse_xml(body, "PubmedArticleSet")
    wanted = set(requested) if requested is not None else None
    tags = frozenset(topics)
    items: list[Item] = []
    rejected: list[Rejected] = []
    seen: set[int] = set()
    for node in root:
        if node.tag == "PubmedArticle":
            pmid = normalise_pmid(_text(node.find("MedlineCitation/PMID")))
            identifier = f"pmid:{pmid}" if pmid is not None else None
            if wanted is not None and pmid not in wanted:
                rejected.append(Rejected(identifier, "unrequested"))
                continue
            if pmid in seen:
                rejected.append(Rejected(identifier, "duplicate"))
                continue
            try:
                item = _article(node, tags)
            except InvalidItem as error:
                rejected.append(Rejected(identifier, error.code))
                continue
            items.append(item)
            if item.pmid is not None:
                seen.add(item.pmid)
        elif node.tag == "PubmedBookArticle":
            pmid = normalise_pmid(_text(node.find("BookDocument/PMID")))
            rejected.append(
                Rejected(f"pmid:{pmid}" if pmid is not None else None, "unsupported-record")
            )
        elif node.tag == "DeleteCitation":
            for deleted in node.findall("PMID"):
                pmid = normalise_pmid(_text(deleted))
                rejected.append(Rejected(f"pmid:{pmid}" if pmid else None, "deleted"))
        else:
            raise SourceError("pubmed-malformed")
    if wanted is not None:
        reported = {
            int(entry.identifier[5:])
            for entry in rejected
            if entry.identifier and entry.identifier.startswith("pmid:")
        }
        for missing in sorted(wanted - seen - reported):
            rejected.append(Rejected(f"pmid:{missing}", "not-returned"))
    return ParseResult(items, rejected)


def fetch(
    client: EgressClient,
    pmids: Iterable[int],
    *,
    topic_key: str | None = None,
    window: Window | None = None,
) -> ParseResult:
    """efetch the PMIDs in batches of 200, in ascending order."""
    ordered = sorted({pmid for pmid in pmids if normalise_pmid(pmid) == pmid})
    topics = (check_topic_key(topic_key),) if topic_key is not None else ()
    items: list[Item] = []
    rejected: list[Rejected] = []
    for start in range(0, len(ordered), EFETCH_BATCH):
        batch = ordered[start : start + EFETCH_BATCH]
        response = client.get(
            HOST,
            EFETCH,
            efetch_params(batch),
            kind="xml",
            topic_key=topic_key,
            window=(window.start, window.end) if window else None,
        )
        result = parse_efetch(response.body, batch, topics)
        items.extend(result.items)
        rejected.extend(result.rejected)
    return ParseResult(items, rejected)


def collect(
    client: EgressClient, topic_key: str, topic: Mapping, scope: Mapping, window: Window
) -> ParseResult:
    """Search one topic over the window and fetch every PMID found, tagged with the topic."""
    window = check_window(window)
    pmids = search(client, topic_key, topic, scope, window)
    return fetch(client, pmids, topic_key=topic_key, window=window)
