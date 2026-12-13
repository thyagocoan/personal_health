"""medRxiv and bioRxiv whole-feed preprints through api.biorxiv.org (RESEARCH_LAYER §3.2 step 4).

The API has no keyword search. The job downloads every record posted in a date window and tags
the ones whose title or abstract contains a topic's `local_match` term, so the request reveals
no topic at all. Only tagged records become items.

Request shapes, checked live on 11 December 2026:

- `details/{server}/{from}/{to}/{cursor}`: 30 records a page, JSON by default (the `/json`
  suffix returns the same bytes). `messages[0]` carries `status` ("ok" or "no posts found"),
  `cursor` and `count` as integers, and `total` as a string. Records carry `doi`, `title`,
  `abstract`, `version` (a string), `type`, `license`, `date`, `published` ("NA" or the journal
  DOI) and `server` ("medRxiv" or "bioRxiv"). A withdrawn version has `type` "withdrawn".
- `pubs/{server}/{from}/{to}/{cursor}`: 100 records a page, preprints whose journal version
  appeared in the window. Records carry `preprint_doi` (the API page calls it `biorxiv_doi`),
  `published_doi`, `published_journal`, `published_date` and `preprint_platform`.

Every preprint item is labelled "Preprint: not peer reviewed" wherever it is shown
(`PREPRINT_LABEL`); medRxiv itself says its preprints "have not been certified by peer review".
"""

import dataclasses
import re
import unicodedata
from collections.abc import Mapping
from datetime import date
from typing import NamedTuple

from ..egress import EgressClient, parse_json
from ..normalise import (
    MAX_BODY,
    MAX_JOURNAL,
    MAX_TITLE,
    PREPRINT_SERVERS,
    InvalidItem,
    Item,
    Link,
    clean_authors,
    clean_text,
    make_texts,
    normalise_doi,
    normalise_licence,
)
from . import ParseResult, Rejected, SourceError, Window, check_topic_key, check_window

SOURCE_ID = "biorxiv"
HOST = "api.biorxiv.org"
SERVERS = PREPRINT_SERVERS
DETAILS_PAGE = 30
PUBS_PAGE = 100
# A month of bioRxiv is about 9,000 records (300 pages); longer backfills are split by the job.
MAX_FEED_DAYS = 31
MAX_PAGES = 400
ATTRIBUTION = {"medrxiv": "medRxiv", "biorxiv": "bioRxiv"}
PREPRINT_LABEL = "Preprint: not peer reviewed"
MAX_TERM_CHARS = 80
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_VERSION = re.compile(r"[1-9][0-9]{0,3}")
_TYPE = re.compile(r"[a-z][a-z ]{0,39}")
# The server's licence codes for Creative Commons licences, written as Europe PMC writes them.
# Other codes (`cc_no`, `cc0_ng`) have no published definition and are kept as given.
_LICENCES = {
    "cc_by": "cc by",
    "cc_by_nc": "cc by-nc",
    "cc_by_nd": "cc by-nd",
    "cc_by_nc_nd": "cc by-nc-nd",
    "cc_by_sa": "cc by-sa",
    "cc_by_nc_sa": "cc by-nc-sa",
    "cc0": "cc0",
}


# ---------------------------------------------------------------------------------------------
# Local topic matching


def fold(text: str) -> str:
    """Lower-case ASCII-folded text with single spaces and plain hyphens, for term matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    kept = []
    for char in decomposed:
        category = unicodedata.category(char)
        if category == "Mn":
            continue
        if category == "Pd":
            kept.append("-")
        elif char.isspace():
            kept.append(" ")
        else:
            kept.append(char)
    return " ".join("".join(kept).lower().split())


class TopicMatcher:
    """Tags text with the topics whose `local_match` terms it contains as whole words.

    A term matches when it is not preceded or followed by a letter or digit, so "igf-1" does
    not match "igf-1r" and "ferritin" does not match "ferritinaemia". Built once per run from
    `topic_queries.json`; it holds public vocabulary only.
    """

    def __init__(self, topics: Mapping[str, Mapping]):
        if not isinstance(topics, Mapping) or not topics:
            raise SourceError("query-invalid")
        patterns: dict[str, re.Pattern[str]] = {}
        for key in sorted(topics):
            check_topic_key(key)
            topic = topics[key]
            terms = topic.get("local_match") if isinstance(topic, Mapping) else None
            if not isinstance(terms, list) or not terms:
                raise SourceError("query-invalid")
            for term in terms:
                if (
                    not isinstance(term, str)
                    or not 0 < len(term) <= MAX_TERM_CHARS
                    or fold(term) != term
                ):
                    raise SourceError("query-invalid")
            alternatives = "|".join(re.escape(term) for term in sorted(set(terms), key=_longest))
            patterns[key] = re.compile(rf"(?<![a-z0-9])(?:{alternatives})(?![a-z0-9])")
        self._patterns = patterns

    def match(self, *texts: str | None) -> frozenset[str]:
        folded = fold(" \n ".join(text for text in texts if text))
        return frozenset(key for key, pattern in self._patterns.items() if pattern.search(folded))

    def match_item(self, item: Item) -> frozenset[str]:
        return self.match(item.title, *(text.body for text in item.texts))


def _longest(term: str) -> tuple[int, str]:
    return (-len(term), term)


# ---------------------------------------------------------------------------------------------
# Requests


def _check_server(server: str) -> str:
    if server not in SERVERS:
        raise SourceError("server-invalid")
    return server


def _check_feed_window(window: Window | tuple[date, date]) -> Window:
    window = check_window(window)
    if (window.end - window.start).days >= MAX_FEED_DAYS:
        raise SourceError("window-too-long")
    return window


def details_path(server: str, window: Window, cursor: int) -> str:
    return f"/details/{_check_server(server)}/{window.start}/{window.end}/{cursor}"


def pubs_path(server: str, window: Window, cursor: int) -> str:
    return f"/pubs/{_check_server(server)}/{window.start}/{window.end}/{cursor}"


# ---------------------------------------------------------------------------------------------
# Parsing


class Page(NamedTuple):
    records: list
    count: int
    total: int


def _day(value: object) -> date | None:
    if not isinstance(value, str) or _ISO_DAY.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit() and len(value) <= 9:
        return int(value)
    return None


def parse_page(body: bytes, cursor: int, page_size: int) -> Page:
    """The records of one `details` or `pubs` page, checked against the requested cursor."""
    data = parse_json(body)
    messages = data.get("messages") if isinstance(data, dict) else None
    records = data.get("collection") if isinstance(data, dict) else None
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        raise SourceError("biorxiv-malformed")
    if not isinstance(records, list) or len(records) > page_size:
        raise SourceError("biorxiv-malformed")
    message = messages[0]
    status = message.get("status")
    if status == "no posts found":
        if records:
            raise SourceError("biorxiv-malformed")
        return Page([], 0, 0)
    if status != "ok":
        raise SourceError("biorxiv-error")
    count, total = _integer(message.get("count")), _integer(message.get("total"))
    if _integer(message.get("cursor")) != cursor or count is None or total is None:
        raise SourceError("biorxiv-malformed")
    if count != len(records):
        raise SourceError("biorxiv-malformed")
    return Page(records, count, total)


def _licence(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().lower()
    return _LICENCES.get(code) or normalise_licence(code)


def _authors(value: object) -> tuple[str, ...]:
    """The feed's `authors` string ("Smith, J.; Doe, A. B.") as display names in order."""
    if not isinstance(value, str):
        return ()
    return clean_authors(value.split(";"))


def _preprint(record: object, server: str) -> Item:
    if not isinstance(record, dict):
        raise InvalidItem("record-invalid")
    doi = normalise_doi(record.get("doi"))
    if doi is None:
        raise InvalidItem("missing-identifier")
    reported = record.get("server")
    if not isinstance(reported, str) or reported.strip().lower() != server:
        raise InvalidItem("server-mismatch")
    version = record.get("version")
    version = (
        str(version) if isinstance(version, int) and not isinstance(version, bool) else version
    )
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise InvalidItem("revision-invalid")
    title = clean_text(record.get("title"), MAX_TITLE)
    if title is None:
        raise InvalidItem("missing-title")
    abstract = clean_text(record.get("abstract"), MAX_BODY)
    kind = record.get("type")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    withdrawn = kind == "withdrawn" or title.lower().startswith("withdrawn:")
    if kind and _TYPE.fullmatch(kind) is None:
        raise InvalidItem("type-invalid")
    posted = _day(record.get("date"))
    published = normalise_doi(record.get("published"))
    published_key = f"doi:{published}" if published is not None and published != doi else None
    return Item(
        kind="preprint",
        source_id=SOURCE_ID,
        title=title,
        record_revision=f"v{version}",
        doi=doi,
        preprint_server=server,
        preprint_version=int(version),
        published_version_key=published_key,
        published_date=posted,
        entry_date=posted,
        study_type=("preprint",),
        status="withdrawn" if withdrawn else "active",
        status_sources=(SOURCE_ID,) if withdrawn else (),
        licence=_licence(record.get("license")),
        authors=_authors(record.get("authors")),
        texts=make_texts([("abstract", None, abstract)] if abstract else []),
        links=(Link("published_as", published_key),) if published_key else (),
    )


def parse_details(body: bytes, server: str, cursor: int) -> tuple[ParseResult, Page]:
    """Every readable record of one `details` page, untagged, and the page counters."""
    _check_server(server)
    page = parse_page(body, cursor, DETAILS_PAGE)
    items: list[Item] = []
    rejected: list[Rejected] = []
    for record in page.records:
        doi = normalise_doi(record.get("doi")) if isinstance(record, dict) else None
        try:
            items.append(_preprint(record, server))
        except InvalidItem as error:
            rejected.append(Rejected(f"ppr:{server}:{doi}" if doi else None, error.code))
    return ParseResult(items, rejected), page


class FeedResult(NamedTuple):
    """Tagged preprints from one server and window.

    `items` holds the latest version of each tagged DOI, with the topics any of its versions
    matched. `withdrawn` lists the canonical keys of every withdrawn record seen, tagged or
    not, so the job can mark earlier-stored preprints. `scanned` counts records read.
    """

    items: list[Item]
    rejected: list[Rejected]
    withdrawn: list[str]
    scanned: int


def collect(
    client: EgressClient,
    server: str,
    window: Window,
    matcher: TopicMatcher,
) -> FeedResult:
    """Page through the whole `details` feed for the window and keep tagged records."""
    _check_server(server)
    window = _check_feed_window(window)
    if not isinstance(matcher, TopicMatcher):
        raise SourceError("query-invalid")
    latest: dict[str, Item] = {}
    topics: dict[str, set[str]] = {}
    rejected: list[Rejected] = []
    withdrawn: set[str] = set()
    scanned = 0
    cursor = 0
    for _ in range(MAX_PAGES):
        response = client.get(
            HOST,
            details_path(server, window, cursor),
            kind="json",
            window=(window.start, window.end),
        )
        result, page = parse_details(response.body, server, cursor)
        scanned += len(page.records)
        rejected.extend(result.rejected)
        for item in result.items:
            key = item.canonical_key
            if item.status == "withdrawn":
                withdrawn.add(key)
            matched = matcher.match_item(item)
            if matched:
                topics.setdefault(key, set()).update(matched)
            current = latest.get(key)
            if current is None or (item.preprint_version or 0) >= (current.preprint_version or 0):
                latest[key] = item
        cursor += page.count
        if page.count == 0 or cursor >= page.total:
            break
    else:
        raise SourceError("too-many-pages")
    items = [
        dataclasses.replace(latest[key], topics=frozenset(topics[key])) for key in sorted(topics)
    ]
    return FeedResult(items, rejected, sorted(withdrawn), scanned)


# ---------------------------------------------------------------------------------------------
# Journal versions


class VersionLink(NamedTuple):
    """A preprint and the journal version it was published as."""

    preprint_key: str
    published_key: str
    published_journal: str | None
    published_date: date | None


def parse_pubs(
    body: bytes, server: str, cursor: int
) -> tuple[list[VersionLink], list[Rejected], Page]:
    _check_server(server)
    page = parse_page(body, cursor, PUBS_PAGE)
    links: list[VersionLink] = []
    rejected: list[Rejected] = []
    for record in page.records:
        if not isinstance(record, dict):
            rejected.append(Rejected(None, "record-invalid"))
            continue
        preprint = normalise_doi(record.get("preprint_doi", record.get("biorxiv_doi")))
        published = normalise_doi(record.get("published_doi"))
        identifier = f"ppr:{server}:{preprint}" if preprint else None
        platform = record.get("preprint_platform")
        if preprint is None or published is None or preprint == published:
            rejected.append(Rejected(identifier, "missing-identifier"))
            continue
        if not isinstance(platform, str) or platform.strip().lower() != server:
            rejected.append(Rejected(identifier, "server-mismatch"))
            continue
        try:
            journal = clean_text(record.get("published_journal"), MAX_JOURNAL)
        except InvalidItem as error:
            rejected.append(Rejected(identifier, error.code))
            continue
        links.append(
            VersionLink(
                f"ppr:{server}:{preprint}",
                f"doi:{published}",
                journal,
                _day(record.get("published_date")),
            )
        )
    return links, rejected, page


def publications(
    client: EgressClient, server: str, window: Window
) -> tuple[list[VersionLink], list[Rejected]]:
    """Preprints of the server whose journal version appeared in the window (`pubs`)."""
    _check_server(server)
    window = _check_feed_window(window)
    links: list[VersionLink] = []
    rejected: list[Rejected] = []
    cursor = 0
    for _ in range(MAX_PAGES):
        response = client.get(
            HOST, pubs_path(server, window, cursor), kind="json", window=(window.start, window.end)
        )
        found, refused, page = parse_pubs(response.body, server, cursor)
        links.extend(found)
        rejected.extend(refused)
        cursor += page.count
        if page.count == 0 or cursor >= page.total:
            unique = {(link.preprint_key, link.published_key): link for link in reversed(links)}
            return [unique[key] for key in sorted(unique)], rejected
    raise SourceError("too-many-pages")


def apply_published(item: Item, link: VersionLink) -> Item:
    """The preprint with its journal version recorded; the two items are never merged.

    When the journal version is also in the corpus under a PMID, the job links both items with
    `normalise.version_links`, which then names the PMID key.
    """
    if item.kind != "preprint" or item.canonical_key != link.preprint_key:
        raise SourceError("version-link-mismatch")
    return dataclasses.replace(
        item,
        published_version_key=link.published_key,
        links=item.links + (Link("published_as", link.published_key),),
    )
