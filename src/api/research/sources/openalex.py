"""OpenAlex retraction flag, open-access licence and journal flags by DOI (§3.2 step 7).

Keyless, as RD9 requires: no `api_key`, no email. Checked live on 11 December 2026:

- `GET /works?filter=doi:<a>|<b>|…&per_page=100&select=…` returns every work with one of the
  DOIs on a single page. OpenAlex allows up to 100 OR values per filter; this module sends at
  most 50 DOIs, so one page always suffices.
- Keyless callers get the first page only ("Cursor paging needs a free key"), so this module
  never pages; the egress policy refuses `cursor` and `page` for OpenAlex.
- The keyless daily budget is $0.10, shared by every caller on the same IP address. A list
  request costs $0.0001. Each reply reports the budget in `X-RateLimit-Limit-USD`,
  `X-RateLimit-Remaining-USD`, `X-RateLimit-Cost-USD` and `X-RateLimit-Reset` (seconds to
  midnight UTC). `Budget` reads them and stops before the budget runs out.
- `primary_location.source` carries `is_in_doaj`, `is_suspected_hijacked` and `listed_in`;
  `primary_location.license` carries ids such as `cc-by`.

The data are CC0. Attribution "OpenAlex" is shown with the flags.
"""

import dataclasses
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import NamedTuple
from urllib.parse import quote

from ..egress import MAX_PARAM_CHARS, EgressClient, parse_json
from ..normalise import STATUSES, Item, clean_authors, normalise_doi, normalise_licence
from . import Rejected, SourceError

SOURCE_ID = "openalex"
HOST = "api.openalex.org"
PATH = "/works"
BATCH = 50
PER_PAGE = 100
SELECT = "id,doi,is_retracted,open_access,primary_location,best_oa_location"
# RESEARCH-LIBRARY-DETAILS: the authors backfill of papers with a DOI and no PubMed record
# (preprints) asks for the authorships too; the daily enrichment keeps the smaller reply.
SELECT_AUTHORS = SELECT + ",authorships"
ATTRIBUTION = "OpenAlex"
LIST_COST_USD = Decimal("0.0001")
# The keyless budget is shared with everything else on the IP; the job leaves a margin.
DEFAULT_RUN_CAP_USD = Decimal("0.08")
FLAG_IN_DOAJ = "in_doaj"
FLAG_SUSPECTED_HIJACKED = "suspected_hijacked"
# Characters that would split or negate an OpenAlex filter value.
_FILTER_UNSAFE = re.compile(r"[,|+!\s]")
_FILTER_ENCODED_MAX = 3_000
_MONEY = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,10})?")
_SECONDS = re.compile(r"[0-9]{1,6}")
_SEVERITY = {status: rank for rank, status in enumerate(STATUSES)}


@dataclass
class Budget:
    """OpenAlex spending for one run, and the shared daily budget the last reply reported."""

    run_cap_usd: Decimal = DEFAULT_RUN_CAP_USD
    spent_usd: Decimal = Decimal(0)
    requests: int = 0
    remaining_usd: Decimal | None = None
    limit_usd: Decimal | None = None
    reset_seconds: int | None = None
    last_cost_usd: Decimal | None = field(default=None, repr=False)

    def check(self) -> None:
        """Raise before a request that the run cap or the reported remaining budget forbids."""
        if self.spent_usd + LIST_COST_USD > self.run_cap_usd:
            raise SourceError("openalex-run-budget")
        if self.remaining_usd is not None and self.remaining_usd < LIST_COST_USD:
            raise SourceError("openalex-budget-exhausted")

    def update(self, headers: Mapping[str, str]) -> None:
        """Record one reply. A missing cost header counts as the published list cost."""
        cost = _money(headers.get("x-ratelimit-cost-usd"))
        self.last_cost_usd = cost
        self.spent_usd += cost if cost is not None else LIST_COST_USD
        self.requests += 1
        remaining = _money(headers.get("x-ratelimit-remaining-usd"))
        if remaining is not None:
            self.remaining_usd = remaining
        limit = _money(headers.get("x-ratelimit-limit-usd"))
        if limit is not None:
            self.limit_usd = limit
        reset = headers.get("x-ratelimit-reset", "").strip()
        if _SECONDS.fullmatch(reset):
            self.reset_seconds = int(reset)

    def snapshot(self) -> dict[str, str | int | None]:
        """Plain values for `fetch_run.counts` and the status page."""
        return {
            "requests": self.requests,
            "spent_usd": str(self.spent_usd),
            "run_cap_usd": str(self.run_cap_usd),
            "remaining_usd": None if self.remaining_usd is None else str(self.remaining_usd),
            "limit_usd": None if self.limit_usd is None else str(self.limit_usd),
            "reset_seconds": self.reset_seconds,
        }


def _money(value: str | None) -> Decimal | None:
    if not isinstance(value, str) or _MONEY.fullmatch(value.strip()) is None:
        return None
    try:
        return Decimal(value.strip())
    except InvalidOperation:
        return None


class Work(NamedTuple):
    """What OpenAlex says about one DOI."""

    doi: str
    is_retracted: bool | None
    is_open_access: bool | None
    licence: str | None
    journal_flags: tuple[str, ...]
    # Display names in OpenAlex's order; empty unless `authorships` was selected.
    authors: tuple[str, ...] = ()


class LookupResult(NamedTuple):
    """Works found, DOIs left out, and the budget code that stopped the lookup early, if any."""

    works: dict[str, Work]
    rejected: list[Rejected]
    stopped: str | None = None


def params(dois: list[str], select: str = SELECT) -> list[tuple[str, str]]:
    if select not in (SELECT, SELECT_AUTHORS):
        raise SourceError("openalex-select-invalid")
    return [
        ("filter", "doi:" + "|".join(dois)),
        ("per_page", str(PER_PAGE)),
        ("select", select),
    ]


def _authorships(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    names = []
    for entry in value:
        author = entry.get("author") if isinstance(entry, dict) else None
        name = author.get("display_name") if isinstance(author, dict) else None
        if isinstance(name, str):
            names.append(name)
    return clean_authors(names)


def _licence(value: object) -> str | None:
    """OpenAlex licence ids written as Europe PMC writes them: `cc-by-nc` -> `cc by-nc`."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if text.startswith("cc-by"):
        text = "cc by" + text[len("cc-by") :]
    elif text == "public-domain":
        text = "public domain"
    return normalise_licence(text)


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _work(record: dict, doi: str) -> Work:
    primary = record.get("primary_location")
    primary = primary if isinstance(primary, dict) else {}
    best = record.get("best_oa_location")
    best = best if isinstance(best, dict) else {}
    source = primary.get("source")
    source = source if isinstance(source, dict) else {}
    open_access = record.get("open_access")
    open_access = open_access if isinstance(open_access, dict) else {}
    flags = []
    if source.get("is_in_doaj") is True:
        flags.append(FLAG_IN_DOAJ)
    if source.get("is_suspected_hijacked") is True:
        flags.append(FLAG_SUSPECTED_HIJACKED)
    return Work(
        doi,
        _flag(record.get("is_retracted")),
        _flag(open_access.get("is_oa")),
        # The version of record's licence first; an open copy's licence otherwise.
        _licence(primary.get("license")) or _licence(best.get("license")),
        tuple(flags),
        _authorships(record.get("authorships")),
    )


def _combine(left: Work, right: Work) -> Work:
    """Two OpenAlex works with one DOI: any retraction counts, and flags are joined."""
    if True in (left.is_retracted, right.is_retracted):
        retracted: bool | None = True
    else:
        retracted = left.is_retracted if left.is_retracted is not None else right.is_retracted
    return Work(
        left.doi,
        retracted,
        left.is_open_access if left.is_open_access is not None else right.is_open_access,
        left.licence or right.licence,
        tuple(sorted(set(left.journal_flags) | set(right.journal_flags))),
        left.authors or right.authors,
    )


def parse_works(body: bytes, requested: Iterable[str]) -> LookupResult:
    """Works for the requested DOIs only; other results are ignored."""
    wanted = set(requested)
    data = parse_json(body)
    results = data.get("results") if isinstance(data, dict) else None
    meta = data.get("meta") if isinstance(data, dict) else None
    if not isinstance(results, list) or len(results) > PER_PAGE or not isinstance(meta, dict):
        raise SourceError("openalex-malformed")
    works: dict[str, Work] = {}
    for record in results:
        if not isinstance(record, dict):
            continue
        doi = normalise_doi(record.get("doi"))
        if doi is None or doi not in wanted:
            continue
        work = _work(record, doi)
        works[doi] = _combine(works[doi], work) if doi in works else work
    rejected = [Rejected(f"doi:{doi}", "not-returned") for doi in sorted(wanted - set(works))]
    count = meta.get("count")
    if isinstance(count, int) and count > len(results):
        # More works share these DOIs than one page holds; the rest are not read (no paging).
        rejected.append(Rejected(None, "page-truncated"))
    return LookupResult(works, rejected)


def _batches(dois: list[str]) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    for doi in dois:
        candidate = current + [doi]
        value = "doi:" + "|".join(candidate)
        too_long = len(value) > MAX_PARAM_CHARS or len(quote(value, safe="")) > _FILTER_ENCODED_MAX
        if current and (len(candidate) > BATCH or too_long):
            batches.append(current)
            current = [doi]
        else:
            current = candidate
    if current:
        batches.append(current)
    return batches


def lookup(
    client: EgressClient,
    dois: Iterable[str],
    budget: Budget | None = None,
    *,
    select: str = SELECT,
) -> LookupResult:
    """OpenAlex records for the DOIs, in ascending batches of up to 50, one page each.

    Before a request the budget does not allow, the lookup stops: works already found are
    returned, every DOI not yet sent is listed with the budget code, and `stopped` names it.
    The job keeps those DOIs queued for the next run.
    """
    budget = budget if budget is not None else Budget()
    ordered: list[str] = []
    rejected: list[Rejected] = []
    for doi in sorted({value for value in (normalise_doi(raw) for raw in dois) if value}):
        if _FILTER_UNSAFE.search(doi):
            rejected.append(Rejected(f"doi:{doi}", "unsupported-doi"))
        else:
            ordered.append(doi)
    works: dict[str, Work] = {}
    batches = _batches(ordered)
    for index, batch in enumerate(batches):
        try:
            budget.check()
        except SourceError as error:
            for unsent in batches[index:]:
                rejected.extend(Rejected(f"doi:{doi}", error.code) for doi in unsent)
            return LookupResult(works, rejected, error.code)
        response = client.get(HOST, PATH, params(batch, select), kind="json")
        budget.update(response.headers)
        result = parse_works(response.body, batch)
        works.update(result.works)
        rejected.extend(result.rejected)
    return LookupResult(works, rejected)


def apply(item: Item, work: Work) -> Item:
    """The item with OpenAlex's retraction flag, open-access fields and journal flags.

    A retraction raises the status and is never lowered by `is_retracted: false`. The licence
    and open-access flag fill gaps only: Europe PMC (articles) and the preprint server
    (preprints) stay authoritative where they spoke.
    """
    if item.doi is None or item.doi != work.doi:
        raise SourceError("enrichment-mismatch")
    status, sources = item.status, set(item.status_sources)
    if work.is_retracted is True:
        if _SEVERITY["retracted"] > _SEVERITY[status]:
            status = "retracted"
        sources.add(SOURCE_ID)
    licence = item.licence
    if licence is None and item.kind != "preprint":
        licence = work.licence
    return dataclasses.replace(
        item,
        status=status,
        status_sources=tuple(sources),
        licence=licence,
        is_open_access=work.is_open_access if item.is_open_access is None else item.is_open_access,
        journal_flags=tuple(set(item.journal_flags) | set(work.journal_flags)),
    )
