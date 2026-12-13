"""ClinicalTrials.gov API v2: new registrations per topic and status refresh by NCT ID.

RESEARCH_LAYER §3.2 step 5. New registrations are selected by `StudyFirstPostDate`; known
trials are refreshed through batched `filter.ids`, which carry only IDs the registry returned.

The terms ask users of the data to "clearly display the date the data were processed by
ClinicalTrials.gov". That date is `dataTimestamp` from `/api/v2/version`; the `studies` reply
does not carry it. Every call returns a `TrialResult` whose `data_timestamp` applies to all of
its items. The service states no time zone for it, so it is kept as given, without one.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from typing import NamedTuple

from ..egress import EgressClient, parse_json
from ..normalise import (
    MAX_BODY,
    MAX_TITLE,
    InvalidItem,
    Item,
    Link,
    clean_sponsor,
    clean_text,
    make_texts,
    normalise_nct,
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

SOURCE_ID = "ctgov"
HOST = "clinicaltrials.gov"
PATH = "/api/v2/studies"
VERSION_PATH = "/api/v2/version"
PAGE_SIZE = 100
IDS_BATCH = 100
MAX_PAGES = 50
ATTRIBUTION = "ClinicalTrials.gov"
# Only the modules the item needs, which keeps pages small.
FIELD_PATHS = (
    "protocolSection.identificationModule",
    "protocolSection.statusModule",
    "protocolSection.designModule.phases",
    "protocolSection.designModule.studyType",
    "protocolSection.descriptionModule.briefSummary",
    "protocolSection.referencesModule",
    "protocolSection.sponsorCollaboratorsModule.leadSponsor",
    "hasResults",
)
FIELDS = "|".join(FIELD_PATHS)
# Query keys a topic may set. Filters and paging are always the job's own.
QUERY_KEYS = ("query.term", "query.cond", "query.intr", "query.titles")
_PAGE_TOKEN = re.compile(r"[A-Za-z0-9_\-]{1,256}")
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ENUM = re.compile(r"[A-Z0-9_]{1,40}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
# Reference types that are publications of the trial itself, not background reading.
_OWN_PUBLICATIONS = {"RESULT", "DERIVED"}


class TrialResult(NamedTuple):
    """Parsed trials and the ClinicalTrials.gov processing date of the data they came from.

    `data_timestamp` is None only when nothing was requested (an empty `by_ids` call).
    """

    items: list[Item]
    rejected: list[Rejected]
    data_timestamp: datetime | None


def parse_version(body: bytes) -> datetime:
    """`dataTimestamp` from `/api/v2/version`, for example `2026-12-10T10:00:05` (no zone)."""
    data = parse_json(body)
    value = data.get("dataTimestamp") if isinstance(data, dict) else None
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        raise SourceError("ctgov-malformed")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise SourceError("ctgov-malformed") from None


def data_timestamp(client: EgressClient) -> datetime:
    """The date ClinicalTrials.gov last processed its data; one request, no parameters."""
    response = client.get(HOST, VERSION_PATH, kind="json")
    return parse_version(response.body)


def topic_params(topic: Mapping) -> list[tuple[str, str]]:
    query = mapping(mapping(topic).get("ctgov"))
    if not query or any(key not in QUERY_KEYS for key in query):
        raise SourceError("query-invalid")
    return [(key, query_text(query[key])) for key in QUERY_KEYS if key in query]


def registration_params(
    topic: Mapping, window: Window, page_token: str | None = None
) -> list[tuple[str, str]]:
    params = topic_params(topic)
    params += [
        ("filter.advanced", f"AREA[StudyFirstPostDate]RANGE[{window.start},{window.end}]"),
        ("fields", FIELDS),
        ("format", "json"),
        ("pageSize", str(PAGE_SIZE)),
    ]
    if page_token is not None:
        params.append(("pageToken", page_token))
    return params


def ids_params(nct_ids: list[str], page_token: str | None = None) -> list[tuple[str, str]]:
    params = [
        ("filter.ids", ",".join(nct_ids)),
        ("fields", FIELDS),
        ("format", "json"),
        ("pageSize", str(PAGE_SIZE)),
    ]
    if page_token is not None:
        params.append(("pageToken", page_token))
    return params


def _day(value: object) -> date | None:
    if not isinstance(value, str) or _ISO_DAY.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _get(node: object, *path: str) -> object:
    for name in path:
        if not isinstance(node, dict):
            return None
        node = node.get(name)
    return node


def _enum(value: object) -> str | None:
    if not isinstance(value, str) or _ENUM.fullmatch(value) is None:
        return None
    return value.lower()


def _study(study: object, topics: frozenset[str]) -> Item:
    protocol = _get(study, "protocolSection")
    nct = normalise_nct(_get(protocol, "identificationModule", "nctId"))
    if nct is None:
        raise InvalidItem("missing-identifier")
    title = clean_text(_get(protocol, "identificationModule", "briefTitle"), MAX_TITLE)
    title = title or clean_text(_get(protocol, "identificationModule", "officialTitle"), MAX_TITLE)
    if title is None:
        raise InvalidItem("missing-title")
    summary = clean_text(
        _get(protocol, "descriptionModule", "briefSummary"), MAX_BODY, keep_newlines=True
    )
    phases = _get(protocol, "designModule", "phases")
    phase = None
    if isinstance(phases, list) and phases:
        values = [_enum(value) for value in phases]
        if any(value is None for value in values):
            raise InvalidItem("phase-invalid")
        phase = "|".join(value for value in values if value)
    links = set()
    references = _get(protocol, "referencesModule", "references")
    for reference in references if isinstance(references, list) else ():
        if _get(reference, "type") not in _OWN_PUBLICATIONS:
            continue
        pmid = normalise_pmid(_get(reference, "pmid"))
        if pmid is not None:
            links.add(Link("publication_of", f"pmid:{pmid}"))
    posted = _day(_get(protocol, "statusModule", "studyFirstPostDateStruct", "date"))
    updated = _get(protocol, "statusModule", "lastUpdatePostDateStruct", "date")
    revision = updated if _day(updated) is not None else "unknown"
    study_type = ["trial_registration"]
    design = _enum(_get(protocol, "designModule", "studyType"))
    if design:
        study_type.append(slug(design) or "")
    return Item(
        kind="trial",
        source_id=SOURCE_ID,
        title=title,
        record_revision=str(revision),
        nct_id=nct,
        language="eng",
        published_date=posted,
        entry_date=posted,
        study_type=tuple(value for value in study_type if value),
        trial_status=_enum(_get(protocol, "statusModule", "overallStatus")),
        trial_phase=phase,
        sponsor=clean_sponsor(_get(protocol, "sponsorCollaboratorsModule", "leadSponsor", "name")),
        texts=make_texts([("trial_summary", None, summary)] if summary else []),
        links=tuple(links),
        topics=topics,
    )


def parse_studies(
    body: bytes, topics: Iterable[str] = (), requested: Iterable[str] | None = None
) -> tuple[ParseResult, str | None]:
    """Items from one page, and the next page token when there is one."""
    data = parse_json(body)
    studies = data.get("studies") if isinstance(data, dict) else None
    if not isinstance(studies, list) or len(studies) > PAGE_SIZE:
        raise SourceError("ctgov-malformed")
    token = data.get("nextPageToken")
    if token is not None and (not isinstance(token, str) or not _PAGE_TOKEN.fullmatch(token)):
        raise SourceError("ctgov-malformed")
    wanted = set(requested) if requested is not None else None
    tags = frozenset(topics)
    items: list[Item] = []
    rejected: list[Rejected] = []
    for study in studies:
        nct = normalise_nct(_get(study, "protocolSection", "identificationModule", "nctId"))
        identifier = f"nct:{nct}" if nct else None
        if wanted is not None and nct not in wanted:
            rejected.append(Rejected(identifier, "unrequested"))
            continue
        try:
            items.append(_study(study, tags))
        except InvalidItem as error:
            rejected.append(Rejected(identifier, error.code))
    return ParseResult(items, rejected), token


def _pages(
    client: EgressClient,
    build: Callable[[str | None], list[tuple[str, str]]],
    topics: tuple[str, ...],
    requested: list[str] | None,
    topic_key: str | None,
    window: Window | None,
) -> ParseResult:
    items: list[Item] = []
    rejected: list[Rejected] = []
    token = None
    for _ in range(MAX_PAGES):
        response = client.get(
            HOST,
            PATH,
            build(token),
            kind="json",
            topic_key=topic_key,
            window=(window.start, window.end) if window else None,
        )
        page, token = parse_studies(response.body, topics, requested)
        items.extend(page.items)
        rejected.extend(page.rejected)
        if token is None:
            return ParseResult(items, rejected)
    raise SourceError("too-many-pages")


def _checked_timestamp(client: EgressClient, value: datetime | None) -> datetime:
    if value is None:
        return data_timestamp(client)
    if not isinstance(value, datetime):
        raise SourceError("timestamp-invalid")
    return value


def new_registrations(
    client: EgressClient,
    topic_key: str,
    topic: Mapping,
    window: Window,
    *,
    processed_at: datetime | None = None,
) -> TrialResult:
    """Trials first posted in the window for one topic, tagged with the topic.

    `processed_at` is a `dataTimestamp` the caller read already, so a run of many topics asks
    for it once; without it, the version endpoint is read before the studies.
    """
    check_topic_key(topic_key)
    window = check_window(window)
    topic_params(topic)
    stamp = _checked_timestamp(client, processed_at)
    result = _pages(
        client,
        lambda token: registration_params(topic, window, token),
        (topic_key,),
        None,
        topic_key,
        window,
    )
    return TrialResult(result.items, result.rejected, stamp)


def by_ids(
    client: EgressClient, nct_ids: Iterable[str], *, processed_at: datetime | None = None
) -> TrialResult:
    """Current records of known trials, in ascending batches of 100 IDs."""
    ordered = sorted({nct for nct in (normalise_nct(value) for value in nct_ids) if nct})
    if not ordered:
        # Nothing to fetch, so nothing is sent, not even the version request.
        stamp = None if processed_at is None else _checked_timestamp(client, processed_at)
        return TrialResult([], [], stamp)
    stamp = _checked_timestamp(client, processed_at)
    items: list[Item] = []
    rejected: list[Rejected] = []
    for start in range(0, len(ordered), IDS_BATCH):
        batch = ordered[start : start + IDS_BATCH]
        result = _pages(
            client, lambda token, ids=batch: ids_params(ids, token), (), batch, None, None
        )
        items.extend(result.items)
        rejected.extend(result.rejected)
        returned = {item.nct_id for item in result.items}
        reported = {entry.identifier for entry in result.rejected}
        for missing in batch:
            if missing not in returned and f"nct:{missing}" not in reported:
                rejected.append(Rejected(f"nct:{missing}", "not-returned"))
    return TrialResult(items, rejected, stamp)
