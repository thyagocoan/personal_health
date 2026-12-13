"""Crossref corrections, retractions, expressions of concern and withdrawals (§3.2 steps 6-7).

Two topic-free requests, through the public pool with no email or `mailto` (RD9):

- `notices(window)`: every update notice of the corrective types created in a date window.
  The job intersects the notice targets with the DOIs it already holds.
- `updates_for(dois)`: the `updated-by` list of known DOIs, which also carries Retraction
  Watch records that have no notice of their own in the window feed. The DOIs sent are only
  ones that other services returned (RESEARCH_LAYER §2.2 rule 1).

Checked live on 11 December 2026:

- Filters and queries in the public pool: 1 request a second, concurrency 1
  (`x-rate-limit-limit: 1`, `x-rate-limit-interval: 1s`, `x-concurrency-limit: 1`,
  `x-api-pool: public-array`). The egress client paces Crossref at one request a second and
  sends one request at a time.
- Repeated `update-type:` filters are ORed. `rows` is at most 1,000. `cursor=*` starts deep
  paging and `next-cursor` continues it. `doi:` filters for several DOIs are ORed, and
  `select=DOI,updated-by` returns the updates with `source` "publisher" or "retraction-watch".
- Update types seen in a five-week facet: correction, erratum, retraction, new_version,
  expression_of_concern, new_edition, addendum, corrigendum, withdrawal, removal, clarification.

Only notice metadata is kept: notice DOI, target DOI, type, origin and date. No abstracts.
"""

import dataclasses
import re
from collections.abc import Iterable
from datetime import date
from typing import NamedTuple
from urllib.parse import quote

from ..egress import MAX_PARAM_CHARS, EgressClient, parse_json
from ..normalise import STATUSES, Item, Link, normalise_doi
from . import Rejected, SourceError, Window, check_window

SOURCE_ID = "crossref"
HOST = "api.crossref.org"
PATH = "/works"
ROWS = 1_000
DOI_BATCH = 40
MAX_PAGES = 20
MAX_NOTICE_DAYS = 31
ATTRIBUTION = "Crossref"
RETRACTION_WATCH = "Retraction Watch"
# Crossref update type -> link relation (from the corrected item) and the status it implies.
# The schema has no separate relation for withdrawal or removal; both use `retraction_in`.
UPDATE_TYPES = {
    "retraction": ("retraction_in", "retracted"),
    "withdrawal": ("retraction_in", "withdrawn"),
    "removal": ("retraction_in", "withdrawn"),
    "expression_of_concern": ("concern_in", "concern"),
    "correction": ("erratum_in", "corrected"),
    "erratum": ("erratum_in", "corrected"),
    "corrigendum": ("erratum_in", "corrected"),
}
ORIGINS = ("publisher", "retraction-watch")
NOTICE_SELECT = "DOI,type,created,update-to"
WORK_SELECT = "DOI,updated-by"
# Characters that would end or split a Crossref filter value.
_FILTER_UNSAFE = re.compile(r"[,\s]")
_CURSOR = re.compile(r"[A-Za-z0-9+/=_\-]{1,1024}")
# The filter value is bounded by the egress parameter limit and the encoded URL limit.
_FILTER_ENCODED_MAX = 3_000
_SEVERITY = {status: rank for rank, status in enumerate(STATUSES)}


class Notice(NamedTuple):
    """One corrective update: `notice_doi` corrects, retracts or flags `target_doi`."""

    target_doi: str
    notice_doi: str | None
    update_type: str
    relation: str
    status: str
    origin: str | None
    updated: date | None


class NoticeResult(NamedTuple):
    notices: list[Notice]
    rejected: list[Rejected]


def notice_params(window: Window, cursor: str = "*") -> list[tuple[str, str]]:
    filters = [f"update-type:{name}" for name in UPDATE_TYPES]
    filters += [f"from-created-date:{window.start}", f"until-created-date:{window.end}"]
    return [
        ("filter", ",".join(filters)),
        ("rows", str(ROWS)),
        ("select", NOTICE_SELECT),
        ("cursor", cursor),
    ]


def work_params(dois: list[str]) -> list[tuple[str, str]]:
    return [
        ("filter", ",".join(f"doi:{doi}" for doi in dois)),
        ("rows", str(len(dois))),
        ("select", WORK_SELECT),
    ]


def _date_parts(value: object) -> date | None:
    parts = value.get("date-parts") if isinstance(value, dict) else None
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], list):
        return None
    numbers = parts[0]
    if len(numbers) != 3 or not all(
        isinstance(number, int) and not isinstance(number, bool) for number in numbers
    ):
        return None
    try:
        return date(*numbers)
    except ValueError:
        return None


def _notice(entry: object, target: str | None, notice: str | None) -> Notice | None:
    """A Notice for a known corrective type; None for other update types."""
    if not isinstance(entry, dict):
        return None
    update_type = entry.get("type")
    if not isinstance(update_type, str) or update_type not in UPDATE_TYPES:
        return None
    if target is None or target == notice:
        return None
    relation, status = UPDATE_TYPES[update_type]
    origin = entry.get("source")
    return Notice(
        target,
        notice,
        update_type,
        relation,
        status,
        origin if origin in ORIGINS else None,
        _date_parts(entry.get("updated")),
    )


def _message(body: bytes) -> tuple[dict, list]:
    data = parse_json(body)
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise SourceError("crossref-error")
    message = data.get("message")
    if data.get("message-type") != "work-list" or not isinstance(message, dict):
        raise SourceError("crossref-malformed")
    items = message.get("items")
    if not isinstance(items, list) or len(items) > ROWS:
        raise SourceError("crossref-malformed")
    return message, items


def parse_notices(body: bytes) -> tuple[NoticeResult, str | None, int]:
    """Notices on one page of the window feed, the next cursor and the page's item count."""
    message, items = _message(body)
    cursor = message.get("next-cursor")
    if cursor is not None and (not isinstance(cursor, str) or not _CURSOR.fullmatch(cursor)):
        raise SourceError("crossref-malformed")
    notices: list[Notice] = []
    rejected: list[Rejected] = []
    for item in items:
        notice_doi = normalise_doi(item.get("DOI")) if isinstance(item, dict) else None
        updates = item.get("update-to") if isinstance(item, dict) else None
        if not isinstance(updates, list):
            rejected.append(Rejected(f"doi:{notice_doi}" if notice_doi else None, "no-target"))
            continue
        for entry in updates:
            target = normalise_doi(entry.get("DOI")) if isinstance(entry, dict) else None
            found = _notice(entry, target, notice_doi)
            if found is not None:
                notices.append(found)
    return NoticeResult(notices, rejected), cursor, len(items)


def notices(client: EgressClient, window: Window) -> NoticeResult:
    """Corrective notices created in the window, following `next-cursor` to the end."""
    window = check_window(window)
    if (window.end - window.start).days >= MAX_NOTICE_DAYS:
        raise SourceError("window-too-long")
    found: list[Notice] = []
    rejected: list[Rejected] = []
    cursor = "*"
    for _ in range(MAX_PAGES):
        response = client.get(
            HOST,
            PATH,
            notice_params(window, cursor),
            kind="json",
            window=(window.start, window.end),
        )
        page, next_cursor, count = parse_notices(response.body)
        found.extend(page.notices)
        rejected.extend(page.rejected)
        if count < ROWS:
            return NoticeResult(sorted(set(found), key=_order), rejected)
        if next_cursor is None:
            raise SourceError("crossref-malformed")
        cursor = next_cursor
    raise SourceError("too-many-pages")


def _order(notice: Notice) -> tuple:
    return (
        notice.target_doi,
        notice.notice_doi or "",
        notice.update_type,
        notice.origin or "",
        notice.updated or date.min,
    )


def parse_works(body: bytes, requested: Iterable[str]) -> NoticeResult:
    """`updated-by` notices of the requested works; other works in the reply are ignored."""
    wanted = set(requested)
    _, items = _message(body)
    notices_found: list[Notice] = []
    rejected: list[Rejected] = []
    seen: set[str] = set()
    for item in items:
        target = normalise_doi(item.get("DOI")) if isinstance(item, dict) else None
        if target is None or target not in wanted:
            continue
        seen.add(target)
        updates = item.get("updated-by")
        for entry in updates if isinstance(updates, list) else ():
            notice_doi = normalise_doi(entry.get("DOI")) if isinstance(entry, dict) else None
            found = _notice(entry, target, notice_doi)
            if found is not None:
                notices_found.append(found)
    for missing in sorted(wanted - seen):
        rejected.append(Rejected(f"doi:{missing}", "not-returned"))
    return NoticeResult(notices_found, rejected)


def _batches(dois: list[str]) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    for doi in dois:
        candidate = current + [doi]
        value = ",".join(f"doi:{entry}" for entry in candidate)
        too_long = len(value) > MAX_PARAM_CHARS or len(quote(value, safe="")) > _FILTER_ENCODED_MAX
        if current and (len(candidate) > DOI_BATCH or too_long):
            batches.append(current)
            current = [doi]
        else:
            current = candidate
    if current:
        batches.append(current)
    return batches


def updates_for(client: EgressClient, dois: Iterable[str]) -> NoticeResult:
    """Corrective updates recorded on known works, in ascending batches of up to 40 DOIs."""
    ordered: list[str] = []
    rejected: list[Rejected] = []
    for doi in sorted({value for value in (normalise_doi(raw) for raw in dois) if value}):
        if _FILTER_UNSAFE.search(doi):
            rejected.append(Rejected(f"doi:{doi}", "unsupported-doi"))
        else:
            ordered.append(doi)
    found: list[Notice] = []
    for batch in _batches(ordered):
        response = client.get(HOST, PATH, work_params(batch), kind="json")
        page = parse_works(response.body, batch)
        found.extend(page.notices)
        rejected.extend(page.rejected)
    return NoticeResult(sorted(set(found), key=_order), rejected)


def by_target(notices_found: Iterable[Notice]) -> dict[str, list[Notice]]:
    """Notices grouped by the DOI they correct, for intersecting with the corpus."""
    grouped: dict[str, list[Notice]] = {}
    for notice in notices_found:
        grouped.setdefault(notice.target_doi, []).append(notice)
    return grouped


def apply(item: Item, notices_found: Iterable[Notice]) -> Item:
    """The item with Crossref's notices for its DOI applied.

    The most severe status wins and a later source cannot lower it. Each notice with a DOI
    becomes a link from the item to `doi:<notice>`. Notices for other DOIs are ignored.
    """
    relevant = [notice for notice in notices_found if item.doi and notice.target_doi == item.doi]
    if not relevant:
        return item
    status = item.status
    links = set(item.links)
    for notice in relevant:
        if _SEVERITY[notice.status] > _SEVERITY[status]:
            status = notice.status
        if notice.notice_doi is not None:
            links.add(Link(notice.relation, f"doi:{notice.notice_doi}"))
    return dataclasses.replace(
        item,
        status=status,
        status_sources=tuple(set(item.status_sources) | {SOURCE_ID}),
        links=tuple(links),
    )
