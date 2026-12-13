"""What the dashboard's research page reads and writes in `phi_research` (RESEARCH-13).

Design: docs/architecture/RESEARCH_LAYER.md §3.5, §6.2 and §6.3. Every function takes a psycopg
connection as `phi_research_ui` in autocommit mode: SELECT on the corpus, the runs and the AI
tables, and INSERT, UPDATE and DELETE on `owner_mark` only (0002_corpus.sql).

Nothing here reads `phi_local`. The `mine` flag of a topic comes from a set of exam keys the
route computes in the dashboard process from the owner's own results; the set never reaches
this database or any request.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from psycopg import errors, sql
from psycopg.rows import dict_row

from .. import clinical_exams
from . import ai_summary, chunking, embedding, index, run_progress, search, spend
from .store import RUN_LOCK_KEY, SUMMARISED_KINDS, Store

NOTICE = (
    "Public research, not advice. These publications were found by an automatic daily search "
    "of public databases for this topic. They were not chosen for your results and have not "
    "been checked for quality or for relevance to you. Talk to your clinician about any "
    "question they raise."
)
RECENT_DEFAULT = 3
RECENT_MAX = 10
MARKS = ("saved", "hidden")
NEW_DAYS = 30
FAILURE_WINDOW = 30
# Groups that are not lab panels (topic_queries.json).
OTHER_GROUP_LABELS = {"activity": "Activities", "goal": "Goals"}
# The job's run record (`fetch_run.counts["ai_state"]["paused"]`, job.py) to the page's words.
PAUSED_REASONS = {
    "ai-disabled": "disabled",
    "key-missing": "key_missing",
    "daily-cap": "cap_reached",
    "monthly-cap": "cap_reached",
    "credits-exhausted": "no_credits",
    "no-compliant-provider": "no_zdr",
    "model-refused": "no_zdr",
    "no-zdr-endpoint": "no_zdr",
    "provider-error": "provider_down",
    "provider-timeout": "provider_down",
    "network-error": "provider_down",
    "network-disabled": "provider_down",
    "timeout": "provider_down",
    "rate-limited": "provider_down",
}
ASK_STEPS = ("expand", "rerank", "answer")
# Literature intervals (EXAMS-09, PANEL_EXAM_PLANNING §5.6 and §8). The page shows its own copy
# of this notice (exam_plan_ui.js `words.notice`); both must change together.
INTERVAL_NOTICE = (
    "These are mentions found by AI in publications in this PC’s research library, not a "
    "recommendation for you. Each is quoted from the paper, about the people the authors studied "
    "or wrote for, who may differ from you. The AI may have misread or missed statements, and an "
    "empty list does not mean no guidance exists. When to test is your clinician’s decision."
)
INTERVALS_DEFAULT = 50
INTERVALS_MAX = 50
# `review` values a curated library would carry; every item is `search.REVIEW_LABEL` today (RD3),
# so all journal articles share the "Not curated" tier. Same set as exam_plan_ui.js `curated`.
CURATED_REVIEWS = frozenset({"reviewed", "curated"})
# Indexed publication types (PubMed slugs) in the list's order (A-6, M7); any other type ranks
# after these. Same table as exam_plan_ui.js `typeRanks`.
PUBLICATION_TYPE_RANKS = {
    "practice_guideline": 0,
    "guideline": 0,
    "systematic_review": 1,
    "meta_analysis": 1,
    "randomized_controlled_trial": 2,
    "randomised_controlled_trial": 2,
}
OTHER_PUBLICATION_TYPE = 3
# The interval step's run-record codes (`counts["interval_state"]["paused"]`, job.py) to the
# page's words (exam_plan_ui.js `pausedWords`); a code with no words there is `other`.
INTERVAL_PAUSED_REASONS = {**PAUSED_REASONS, "intervals-daily-cap": "sub_cap_reached"}
INTERVAL_PAUSED_OTHER = "other"
CANONICAL_KEY_MAX = 300


class NotFound(LookupError):
    """No such item or topic."""


# ---------------------------------------------------------------------- shared pieces


def _iso(value: datetime | date | None) -> str | None:
    return None if value is None else value.isoformat()


def _summary_rows(conn, item_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, tuple]:
    """The summary of each item's current version: the newest passed one, else the newest
    rejected one. A summary of an older version is never shown (§6.4)."""
    if not item_ids:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT ON (s.item_id) s.item_id, s.state, s.model, s.created_at, s.basis,"
        " s.plain_summary, s.design, s.design_disagrees_with_index, s.population,"
        " s.sample_size_as_printed, s.follow_up, s.intervention_described, s.main_finding,"
        " s.limitations, s.limitations_stated, s.prompt_version"
        " FROM research.ai_summary s JOIN research.item i ON i.item_id = s.item_id"
        " AND i.content_sha256 = s.content_sha256"
        " WHERE s.item_id = ANY(%(ids)s)"
        " ORDER BY s.item_id, (s.state = 'passed') DESC, s.created_at DESC, s.model",
        {"ids": list(item_ids)},
    ).fetchall()
    return {row[0]: row for row in rows}


def _collapsed(row: tuple | None) -> dict[str, Any] | None:
    """`{state, plain_summary, label}` for a result row (§6.2)."""
    if row is None:
        return None
    _, state, model, created, basis, plain = row[:6]
    if state == "passed" and plain:
        return {
            "state": "passed",
            "plain_summary": plain,
            "label": ai_summary.summary_label(model, created, basis),
        }
    return {"state": "rejected", "plain_summary": None, "label": ai_summary.UNAVAILABLE_LABEL}


def _full(row: tuple | None) -> dict[str, Any] | None:
    """The item view's summary: the collapsed fields plus the AI-extracted facts."""
    collapsed = _collapsed(row)
    if collapsed is None:
        return None
    (_, _, model, created, basis, _, design, disagrees, population, sample, follow_up,
     intervention, finding, limitations, stated, prompt) = row  # fmt: skip
    passed = collapsed["state"] == "passed"
    return {
        **collapsed,
        "model": model,
        "created_at": _iso(created),
        "basis": basis,
        "prompt_version": prompt,
        "extracted_label": ai_summary.extracted_label(basis),
        "design": design if passed else None,
        "design_disagrees_with_index": bool(disagrees) if passed else False,
        "design_note": ai_summary.DESIGN_DISAGREES_NOTE if passed and disagrees else None,
        "population": population if passed else None,
        "sample_size_as_printed": sample if passed else None,
        "follow_up": follow_up if passed else None,
        "intervention_described": intervention if passed else None,
        "main_finding": finding if passed else None,
        "limitations": list(limitations or ()) if passed else [],
        "limitations_stated": stated if passed else None,
    }


def marks_for(conn, item_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not item_ids:
        return {}
    rows = conn.execute(
        "SELECT item_id, mark FROM research.owner_mark WHERE item_id = ANY(%s)",
        (list(item_ids),),
    ).fetchall()
    return {item_id: mark for item_id, mark in rows}


def attach(conn, results: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Search or recent rows with their collapsed summary and the owner's mark."""
    rows = [dict(result) for result in results]
    ids = [uuid.UUID(row["item_id"]) for row in rows]
    summaries = _summary_rows(conn, ids)
    marks = marks_for(conn, ids)
    for row, item_id in zip(rows, ids, strict=True):
        row["summary"] = _collapsed(summaries.get(item_id))
        row["mark"] = marks.get(item_id)
    return rows


# ---------------------------------------------------------------------- status


def _spend(ledger: spend.PostgresLedger, caps: spend.Caps, now: datetime) -> dict[str, Any]:
    day, month = spend.day_bounds(now), spend.month_bounds(now)
    return {
        "spend": {
            "today_usd": spend.money(ledger.spent(spend.JOB_FEATURES, *day)),
            "month_usd": spend.money(ledger.spent(spend.ALL_FEATURES, *month)),
            "ask_today_usd": spend.money(ledger.spent(spend.ASK_FEATURES, *day)),
        },
        "caps": {
            "daily_usd": spend.money(caps.daily_usd),
            "monthly_usd": spend.money(caps.monthly_usd),
            "ask_daily_usd": spend.money(caps.ask_daily_usd),
        },
    }


def _money_or_none(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        amount = Decimal(str(value))
    except ArithmeticError:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return spend.money(amount)


def _paused(
    ai_state: Mapping[str, Any] | None, money: Mapping[str, Any], caps: spend.Caps
) -> str | None:
    spent = money["spend"]
    if Decimal(spent["today_usd"]) >= caps.daily_usd or (
        Decimal(spent["month_usd"]) >= caps.monthly_usd
    ):
        return "cap_reached"
    code = ai_state.get("paused") if isinstance(ai_state, Mapping) else None
    if not isinstance(code, str) or not code:
        return None
    if code.startswith(("job-key-", "lab-key-")):
        return "key_missing"
    return PAUSED_REASONS.get(code, "provider_down")


def status(
    conn,
    *,
    now: datetime,
    caps: spend.Caps,
    ledger: spend.PostgresLedger,
    models: Mapping[str, str],
    ask_enabled: bool,
    ask_configured: bool,
) -> dict[str, Any]:
    """The status card (§6.2): counts, ages, spend against the caps and the queue length.

    `limit_remaining_usd` is the job key's, from the last run's key check (`GET /api/v1/key`,
    §6.6); the dashboard itself makes no OpenRouter request for the status.
    """
    closed = conn.execute(
        "SELECT run_id, started_at, finished_at, outcome, counts FROM research.fetch_run"
        " WHERE finished_at IS NOT NULL ORDER BY run_id DESC LIMIT %s",
        (FAILURE_WINDOW,),
    ).fetchall()
    last_run = None
    counts: Mapping[str, Any] = {}
    if closed:
        run_id, started, finished, outcome, counts = closed[0]
        new_items = conn.execute(
            "SELECT count(*) FROM research.item WHERE first_seen_at >= %s AND first_seen_at <= %s",
            (started, finished),
        ).fetchone()[0]
        last_run = {
            "run_id": run_id,
            "started_at": _iso(started),
            "finished_at": _iso(finished),
            "outcome": outcome,
            "new_items": int(new_items),
        }
    failures = 0
    for _, _, _, outcome, _ in closed:
        if outcome == "done":
            break
        failures += 1
    searchable = list(index.SEARCHABLE_STATUSES)
    items, recent = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE i.first_seen_at >= %(since)s)"
        " FROM research.item i WHERE i.status = ANY(%(statuses)s)"
        " AND NOT EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
        " AND m.mark = 'hidden')",
        {"statuses": searchable, "since": now - timedelta(days=NEW_DAYS)},
    ).fetchone()
    build = conn.execute(
        "SELECT build, embedding_model, finished_at FROM research.index_run"
        " WHERE outcome IN ('done', 'partial') ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    summary_model = conn.execute(
        "SELECT model FROM research.ai_summary WHERE state = 'passed'"
        " ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    hosts = conn.execute(
        "SELECT host, count(*) FROM research.outbound_request WHERE at >= %s"
        " GROUP BY host ORDER BY host",
        (now - timedelta(days=NEW_DAYS),),
    ).fetchall()
    features = conn.execute(
        "SELECT feature, count(*) FROM research.model_request WHERE at >= %s"
        " GROUP BY feature ORDER BY feature",
        (now - timedelta(days=NEW_DAYS),),
    ).fetchall()
    money = _spend(ledger, caps, now)
    ai_state = counts.get("ai_state") if isinstance(counts, Mapping) else None
    key = counts.get("openrouter_key") if isinstance(counts, Mapping) else None
    remaining = key.get("limit_remaining") if isinstance(key, Mapping) else None
    return {
        "enabled": True,
        "notice": NOTICE,
        "last_run": last_run,
        "consecutive_failures": failures,
        "counts": {"items": int(items), "new_30d": int(recent)},
        "index": None
        if build is None
        else {"collection": build[0], "alias": index.ALIAS, "finished_at": _iso(build[2])},
        "model": {
            "embedding": build[1] if build is not None else embedding.MODEL_NAME,
            "summary": summary_model[0] if summary_model else models.get("summary"),
            **{step: models.get(step) for step in ASK_STEPS},
        },
        "ai": {
            # Summaries by the daily job: its own setting, as its last run recorded it.
            "enabled": ai_state.get("enabled") if isinstance(ai_state, Mapping) else None,
            "ask_enabled": bool(ask_enabled),
            "ask_configured": bool(ask_configured),
            **money,
            "queue": Store(conn).queue_length(),
            "paused_reason": _paused(ai_state, money, caps),
            "limit_remaining_usd": _money_or_none(remaining),
            "limit_checked_at": key.get("checked_at") if isinstance(key, Mapping) else None,
        },
        "outbound_30d": [{"host": host, "requests": int(n)} for host, n in hosts],
        "model_requests_30d": [{"feature": name, "requests": int(n)} for name, n in features],
    }


# ---------------------------------------------------------------------- library (RESEARCH-LIVE)

ITEM_KINDS = ("article", "preprint", "trial")
# Model requests whose item IDs are the papers sent with an answer: Ask AI and the research
# chat. Ask me rows never list their papers in this database (0008, M3), so they are not
# counted here; the page says so.
USED_FEATURES = ("answer", "chat_answer")
USED_COUNTED = ("ask_ai", "chat")
USED_NOT_COUNTED = ("askme",)
USED_DAYS = 30
# pg_locks shows a bigint advisory lock as two 32-bit halves (classid high, objid low).
_LOCK_HIGH = (RUN_LOCK_KEY >> 32) & 0xFFFFFFFF
_LOCK_LOW = RUN_LOCK_KEY & 0xFFFFFFFF
_LOCK_HELD_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l"
    " JOIN pg_catalog.pg_database d ON d.oid = l.database"
    " WHERE d.datname = current_database() AND l.locktype = 'advisory' AND l.granted"
    " AND l.classid = %(high)s::oid AND l.objid = %(low)s::oid AND l.objsubid = 1)"
)


def library_totals(conn, *, now: datetime) -> dict[str, Any]:
    """Counts of the library (codes and counts only, no title, question or ID).

    `items`: every stored record by kind, the searchable ones (active, corrected or concern and
    not hidden), the ones the owner hid and the retracted or withdrawn ones. `chunks`: text
    chunks, those with a vector in Qdrant (`indexed_build` set) and those of searchable items
    still waiting for one. `summaries`: items whose current version has a passed AI summary, and
    the job's summary queue. `used`: distinct papers sent with Ask AI and research chat answers.
    """
    searchable = list(index.SEARCHABLE_STATUSES)
    removed = list(index.REMOVED_STATUSES)
    items: dict[str, int] = dict.fromkeys(("total", *ITEM_KINDS, "searchable", "hidden",
                                           "retracted"), 0)  # fmt: skip
    rows = conn.execute(
        "SELECT i.kind, count(*),"
        " count(*) FILTER (WHERE i.status = ANY(%(searchable)s) AND m.item_id IS NULL),"
        " count(*) FILTER (WHERE m.item_id IS NOT NULL),"
        " count(*) FILTER (WHERE i.status = ANY(%(removed)s))"
        " FROM research.item i LEFT JOIN research.owner_mark m"
        " ON m.item_id = i.item_id AND m.mark = 'hidden' GROUP BY i.kind",
        {"searchable": searchable, "removed": removed},
    ).fetchall()
    for kind, total, visible, hidden, gone in rows:
        if kind in ITEM_KINDS:
            items[kind] = int(total)
        items["total"] += int(total)
        items["searchable"] += int(visible)
        items["hidden"] += int(hidden)
        items["retracted"] += int(gone)
    total, vectorised, waiting = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE c.indexed_build IS NOT NULL),"
        " count(*) FILTER (WHERE c.indexed_build IS NULL AND i.status = ANY(%(searchable)s))"
        " FROM research.chunk c JOIN research.item i USING (item_id)",
        {"searchable": searchable},
    ).fetchone()
    written = conn.execute(
        "SELECT count(DISTINCT s.item_id) FROM research.ai_summary s JOIN research.item i"
        " ON i.item_id = s.item_id AND i.content_sha256 = s.content_sha256"
        " WHERE s.state = 'passed'"
    ).fetchone()[0]
    recent, ever, answers = conn.execute(
        "SELECT count(DISTINCT u.id) FILTER (WHERE r.at >= %(since)s), count(DISTINCT u.id),"
        " (SELECT count(*) FROM research.model_request a WHERE a.feature = ANY(%(features)s)"
        " AND a.at >= %(since)s AND cardinality(a.item_ids) > 0)"
        " FROM research.model_request r CROSS JOIN LATERAL unnest(r.item_ids) AS u(id)"
        " WHERE r.feature = ANY(%(features)s)",
        {"features": list(USED_FEATURES), "since": now - timedelta(days=USED_DAYS)},
    ).fetchone()
    return {
        "items": items,
        "chunks": {"total": int(total), "vectorised": int(vectorised), "waiting": int(waiting)},
        "summaries": {"written": int(written), "waiting": Store(conn).queue_length()},
        "used": {
            "days": USED_DAYS,
            "papers_30d": int(recent),
            "papers_total": int(ever),
            "answers_30d": int(answers),
            "counted": list(USED_COUNTED),
            "not_counted": list(USED_NOT_COUNTED),
        },
    }


def _seconds(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds()))


def _updated_at(value: Any) -> str | None:
    """An ISO timestamp from a run row, re-formatted; anything else is dropped."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def library_runs(conn, *, now: datetime) -> dict[str, Any]:
    """The open run (with its live stage and counters) and the last closed one.

    An open run is `running` while the job's advisory lock is held, else `interrupted` (its
    process ended without closing it; the next command that takes the lock closes it as failed
    and keeps its last counters, `Store.close_stale_runs`). No run ID is returned.
    """
    current = None
    row = conn.execute(
        "SELECT started_at, counts FROM research.fetch_run WHERE finished_at IS NULL"
        " ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if row is not None:
        started, counts = row
        held = conn.execute(_LOCK_HELD_SQL, {"high": _LOCK_HIGH, "low": _LOCK_LOW}).fetchone()[0]
        live = counts.get("live") if isinstance(counts, Mapping) else None
        live = live if isinstance(live, Mapping) else {}
        current = {
            "state": "running" if held else "interrupted",
            "started_at": _iso(started),
            "finished_at": None,
            "updated_at": _updated_at(live.get("updated_at")),
            "elapsed_seconds": _seconds(started, now),
            "stage": run_progress.clean_stage(live.get("stage")) or "starting",
            "counts": run_progress.clean_counts(live.get("counts")),
        }
    last = None
    row = conn.execute(
        "SELECT started_at, finished_at, outcome, counts FROM research.fetch_run"
        " WHERE finished_at IS NOT NULL ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if row is not None:
        started, finished, outcome, counts = row
        final = counts.get("progress") if isinstance(counts, Mapping) else None
        last = {
            "state": outcome if outcome in ("done", "partial", "failed") else "failed",
            "started_at": _iso(started),
            "finished_at": _iso(finished),
            "updated_at": None,
            "elapsed_seconds": _seconds(started, finished),
            "stage": None,
            # Runs closed before RESEARCH-LIVE have no final counters: null, not zeros.
            "counts": run_progress.clean_counts(final),
        }
    return {"current_run": current, "last_run": last}


# ---------------------------------------------------------------------- library list
# `GET /v1/research/library/items` (RESEARCH-LIBRARY-LIST): every stored record, one page at a
# time, with its public metadata and where it is in the daily update's processing. Public
# metadata and the owner's own hide and save marks only; nothing is sent anywhere.

LIST_PAGE_SIZE = 50
LIST_SORTS = ("added", "published", "title")
# Where a record came from: the preprint server for preprints, else the source that stored it.
LIST_ORIGINS = ("pubmed", "medrxiv", "biorxiv", "ctgov", "europepmc", "crossref", "openalex")
# `flag`: retracted or withdrawn, hidden by the owner, or neither.
LIST_FLAGS = ("retracted", "hidden", "none")
# Each processing stage and the states a record can be in, in the page's order.
LIST_STAGES: dict[str, tuple[str, ...]] = {
    "downloaded": ("done", "no_text", "text_removed"),
    "licence": ("checked", "waiting", "not_checked", "from_source", "not_applicable"),
    "chunks": ("done", "waiting", "not_kept"),
    "vectors": ("all", "some", "none", "no_chunks"),
    "summary": (
        "written", "refused", "waiting", "skipped", "no_abstract", "not_applicable", "not_kept",
    ),
    "searchable": ("yes", "no"),
}  # fmt: skip
LIST_KEYS = frozenset({
    "source", "kind", "stage", "flag", "added_from", "added_to", "year_from", "year_to",
    "title", "sort", "cursor", "limit",
})  # fmt: skip
LIST_TITLE_MAX = 200
LIST_VALUE_MAX = 300
LIST_YEARS = (1900, 2100)
# job.ENRICH_LOOKBACK: Europe PMC and OpenAlex look only at papers first seen this recently.
ENRICH_LOOKBACK_DAYS = 30
# The exact totals get this long; past it they are an estimate from the query planner.
LIST_TOTALS_TIMEOUT_MS = 2000
# One page gets this long; past it the route answers 503 `list_timeout` (a stage filter reads
# every record, so a slow PC or a very large library could take longer).
LIST_PAGE_TIMEOUT_MS = 5000
# There is no trigram or full-text index on titles: the title filter is a substring match
# (ILIKE) over at most LIST_TITLE_MAX characters.
LIST_TITLE_MATCH = "substring"
# What the library does not store per record, so the page can say so (none since 0009: a
# value missing for one record is null there, for papers stored or checked before 0009).
LIST_NOT_STORED: tuple[str, ...] = ()
# `<sort>.<item_id>`: the sort the page was read in and the last record shown.
_LIST_CURSOR = re.compile(
    r"(added|published|title)\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
_LIST_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_LIST_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ListTimeout(Exception):
    """The page did not finish within LIST_PAGE_TIMEOUT_MS."""


class ListQueryError(ValueError):
    """A refused library-list query; `code` is a fixed code for the 422 body."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ListQuery:
    source: str | None = None
    kind: str | None = None
    stage: tuple[str, str] | None = None
    flag: str | None = None
    added_from: date | None = None
    added_to: date | None = None
    year_from: int | None = None
    year_to: int | None = None
    title: str | None = None
    sort: str = "added"
    after: uuid.UUID | None = None
    limit: int = LIST_PAGE_SIZE

    def echo(self) -> dict[str, Any]:
        """The filters as applied, in the request's names (null when not set)."""
        return {
            "source": self.source,
            "kind": self.kind,
            "stage": None if self.stage is None else ":".join(self.stage),
            "flag": self.flag,
            "added_from": _iso(self.added_from),
            "added_to": _iso(self.added_to),
            "year_from": self.year_from,
            "year_to": self.year_to,
            "title": self.title,
        }


def _list_day(raw: str, code: str) -> date:
    if _LIST_DAY.fullmatch(raw) is None:
        raise ListQueryError(code)
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise ListQueryError(code) from None
    if not LIST_YEARS[0] <= day.year <= LIST_YEARS[1]:
        raise ListQueryError(code)
    return day


def _list_year(raw: str) -> int:
    if not (raw.isascii() and raw.isdecimal() and len(raw) == 4):
        raise ListQueryError("year-invalid")
    year = int(raw)
    if not LIST_YEARS[0] <= year <= LIST_YEARS[1]:
        raise ListQueryError("year-invalid")
    return year


def parse_list_query(pairs: Iterable[tuple[str, str]]) -> ListQuery:
    """The query string of `GET /v1/research/library/items` as a `ListQuery`.

    Every key at most once and only from `LIST_KEYS` (else `query-unknown-key`); an empty value
    is the same as leaving the key out. Raises `ListQueryError` with a fixed code.
    """
    values: dict[str, str] = {}
    for key, value in pairs:
        if key not in LIST_KEYS or key in values:
            raise ListQueryError("query-unknown-key")
        values[key] = value
    found = {key: value.strip() for key, value in values.items() if value.strip()}
    for key, value in found.items():
        if len(value) > LIST_VALUE_MAX:
            raise ListQueryError(f"{key.split('_')[0]}-invalid")
    options: dict[str, Any] = {}
    if "source" in found:
        if found["source"] not in LIST_ORIGINS:
            raise ListQueryError("source-invalid")
        options["source"] = found["source"]
    if "kind" in found:
        if found["kind"] not in ITEM_KINDS:
            raise ListQueryError("kind-invalid")
        options["kind"] = found["kind"]
    if "stage" in found:
        stage, _, state = found["stage"].partition(":")
        if state not in LIST_STAGES.get(stage, ()):
            raise ListQueryError("stage-invalid")
        options["stage"] = (stage, state)
    if "flag" in found:
        if found["flag"] not in LIST_FLAGS:
            raise ListQueryError("flag-invalid")
        options["flag"] = found["flag"]
    for name in ("added_from", "added_to"):
        if name in found:
            options[name] = _list_day(found[name], "added-invalid")
    if (
        options.get("added_from")
        and options.get("added_to")
        and (options["added_from"] > options["added_to"])
    ):
        raise ListQueryError("added-invalid")
    for name in ("year_from", "year_to"):
        if name in found:
            options[name] = _list_year(found[name])
    if (
        options.get("year_from")
        and options.get("year_to")
        and (options["year_from"] > options["year_to"])
    ):
        raise ListQueryError("year-invalid")
    if "title" in found:
        title = " ".join(found["title"].split())
        if len(title) > LIST_TITLE_MAX or _LIST_CONTROL.search(title):
            raise ListQueryError("title-invalid")
        options["title"] = title
    sort = found.get("sort", "added")
    if sort not in LIST_SORTS:
        raise ListQueryError("sort-invalid")
    options["sort"] = sort
    if "cursor" in found:
        match = _LIST_CURSOR.fullmatch(found["cursor"])
        if match is None or match.group(1) != sort:
            raise ListQueryError("cursor-invalid")
        options["after"] = uuid.UUID(match.group(2))
    if "limit" in found:
        raw = found["limit"]
        if not (raw.isascii() and raw.isdecimal() and len(raw) <= 2) or not (
            1 <= int(raw) <= LIST_PAGE_SIZE
        ):
            raise ListQueryError("limit-invalid")
        options["limit"] = int(raw)
    return ListQuery(**options)


# Constant statements only: the pieces below are fixed text composed with psycopg.sql, and every
# value is a bound parameter. `b` is one record with its chunk counts, the newest summary of its
# current version, whether it has text and an abstract, and the owner's mark.
_LIST_COLUMNS = sql.SQL(
    "SELECT i.item_id, i.kind, i.title, i.journal, i.preprint_server, i.source_id, i.pmid,"
    " i.pmcid, i.doi, i.nct_id, i.published_date, i.first_seen_at, i.last_seen_at,"
    " i.study_type, i.rights_class, i.licence, i.is_open_access, i.status, i.status_sources,"
    " i.population_tag, i.journal_flags, i.published_version_key, i.trial_status,"
    " i.trial_phase, i.authors, i.sponsor, i.details_at, i.details_state, i.licence_checked_by,"
    " i.licence_checked_at, i.chunked_at, om.mark, COALESCE(cs.chunks, 0) AS chunks,"
    " COALESCE(cs.vectors, 0) AS vectors, COALESCE(cs.vectors_local, 0) AS vectors_local,"
    " COALESCE(cs.vectors_hosted, 0) AS vectors_hosted, cs.vectorised_at, ss.state AS summary_row,"
    " ss.created_at AS summary_at, ss.model AS summary_model,"
)
# Vectors by where they were made, and when the newest was written (0009).
_CHUNK_ORIGINS = sql.SQL(
    " count(*) FILTER (WHERE c.indexed_build IS NOT NULL AND c.vector_origin = 'local')"
    " AS vectors_local,"
    " count(*) FILTER (WHERE c.indexed_build IS NOT NULL AND c.vector_origin = 'hosted')"
    " AS vectors_hosted,"
    " max(c.vectorised_at) FILTER (WHERE c.indexed_build IS NOT NULL) AS vectorised_at"
)
# For the few rows of one page: the reads run per row, through each table's index.
_LIST_BASE_ROWS = (
    _LIST_COLUMNS
    + sql.SQL(
        " tx.has_text, tx.has_abstract"
        " FROM research.item i LEFT JOIN research.owner_mark om ON om.item_id = i.item_id"
        " CROSS JOIN LATERAL (SELECT count(*) AS chunks, count(c.indexed_build) AS vectors,"
    )
    + _CHUNK_ORIGINS
    + sql.SQL(
        " FROM research.chunk c WHERE c.item_id = i.item_id"
        " AND c.chunking_version = %(chunking)s) cs"
        " LEFT JOIN LATERAL (SELECT s.state, s.created_at, s.model FROM research.ai_summary s"
        " WHERE s.item_id = i.item_id AND s.content_sha256 = i.content_sha256"
        " ORDER BY (s.state = 'passed') DESC, s.created_at DESC, s.model LIMIT 1) ss ON true"
        " CROSS JOIN LATERAL (SELECT count(*) > 0 AS has_text,"
        " COALESCE(bool_or(t.part = 'abstract'), false) AS has_abstract"
        " FROM research.item_text t WHERE t.item_id = i.item_id) tx"
    )
)
# For every record (a stage filter or the totals): each table is read once and joined by hash.
_LIST_BASE_ALL = (
    _LIST_COLUMNS
    + sql.SQL(
        " tx.item_id IS NOT NULL AS has_text, COALESCE(tx.has_abstract, false) AS has_abstract"
        " FROM research.item i LEFT JOIN research.owner_mark om ON om.item_id = i.item_id"
        " LEFT JOIN (SELECT c.item_id, count(*) AS chunks, count(c.indexed_build) AS vectors,"
    )
    + _CHUNK_ORIGINS
    + sql.SQL(
        " FROM research.chunk c WHERE c.chunking_version = %(chunking)s GROUP BY c.item_id) cs"
        " ON cs.item_id = i.item_id"
        " LEFT JOIN (SELECT DISTINCT ON (s.item_id, s.content_sha256) s.item_id, s.content_sha256,"
        " s.state, s.created_at, s.model FROM research.ai_summary s ORDER BY s.item_id,"
        " s.content_sha256, (s.state = 'passed') DESC, s.created_at DESC, s.model) ss"
        " ON ss.item_id = i.item_id AND ss.content_sha256 = i.content_sha256"
        " LEFT JOIN (SELECT t.item_id, bool_or(t.part = 'abstract') AS has_abstract"
        " FROM research.item_text t GROUP BY t.item_id) tx ON tx.item_id = i.item_id"
    )
)
# Each stage's state, worked out the way the daily job decides what to do next (store.py
# queues): the licence queue (`europepmc_queue`, `openalex_queue`), the chunk queue
# (`items_to_chunk`), the summary queue (`_QUEUE_FROM`) and the search filter (index.py).
_LIST_STATES = sql.SQL(
    "SELECT b.*,"
    " CASE WHEN b.has_text THEN 'done' WHEN b.status = ANY(%(removed)s) THEN 'text_removed'"
    " ELSE 'no_text' END AS downloaded_state,"
    " CASE WHEN b.kind = 'trial' THEN 'not_applicable'"
    " WHEN b.kind = 'preprint' THEN 'from_source'"
    " WHEN b.is_open_access IS NOT NULL OR b.licence IS NOT NULL"
    " OR cardinality(b.licence_checked_by) > 0 THEN 'checked'"
    " WHEN b.status = ANY(%(searchable)s) AND b.first_seen_at >= %(enrich_since)s"
    " THEN 'waiting' ELSE 'not_checked' END AS licence_state,"
    " CASE WHEN b.chunks > 0 THEN 'done'"
    " WHEN b.status = ANY(%(removed)s) OR b.mark = 'hidden' THEN 'not_kept'"
    " ELSE 'waiting' END AS chunks_state,"
    " CASE WHEN b.chunks = 0 THEN 'no_chunks' WHEN b.vectors = b.chunks THEN 'all'"
    " WHEN b.vectors > 0 THEN 'some' ELSE 'none' END AS vectors_state,"
    " CASE WHEN b.summary_row = 'passed' THEN 'written'"
    " WHEN b.summary_row = 'rejected' THEN 'refused'"
    " WHEN b.kind <> ALL(%(summarised)s) THEN 'not_applicable'"
    " WHEN b.status = ANY(%(removed)s) THEN 'not_kept'"
    " WHEN NOT b.has_abstract THEN 'no_abstract'"
    " WHEN b.mark = 'hidden' OR %(ai_skip)s::text IS NOT NULL THEN 'skipped'"
    " ELSE 'waiting' END AS summary_state,"
    " CASE WHEN b.status = ANY(%(removed)s) THEN b.status WHEN b.mark = 'hidden' THEN 'hidden'"
    " WHEN b.chunks = 0 THEN 'not_chunked' WHEN b.vectors = 0 THEN 'not_vectorised'"
    " END AS search_reason"
)
_LIST_SEARCHABLE = sql.SQL("CASE WHEN d.search_reason IS NULL THEN 'yes' ELSE 'no' END")
# Item filters over `i` (research.item) and `om` (its owner mark).
_LIST_FILTERS = {
    "source": sql.SQL("COALESCE(i.preprint_server, i.source_id) = %(source)s"),
    "kind": sql.SQL("i.kind = %(kind)s"),
    "flag:retracted": sql.SQL("i.status = ANY(%(removed)s)"),
    "flag:hidden": sql.SQL("om.mark = 'hidden'"),
    "flag:none": sql.SQL("i.status <> ALL(%(removed)s) AND om.mark IS DISTINCT FROM 'hidden'"),
    "added_from": sql.SQL("i.first_seen_at >= %(added_from)s"),
    "added_to": sql.SQL("i.first_seen_at < %(added_until)s"),
    "year_from": sql.SQL("i.published_date >= %(published_from)s"),
    "year_to": sql.SQL("i.published_date < %(published_until)s"),
    "title": sql.SQL("i.title ILIKE %(title)s ESCAPE '\\'"),
}
# Sort keys and keyset conditions over a row alias `{a}`; the cursor names the last row shown,
# and its key is read back from research.item, so no title or date travels in the cursor.
_LIST_ORDER = {
    "added": sql.SQL("{a}.first_seen_at DESC, {a}.item_id DESC"),
    "published": sql.SQL("COALESCE({a}.published_date, '-infinity'::date) DESC, {a}.item_id DESC"),
    "title": sql.SQL("lower({a}.title), {a}.item_id"),
}
_LIST_AFTER = {
    "added": sql.SQL(
        "({a}.first_seen_at, {a}.item_id) < (SELECT k.first_seen_at, k.item_id"
        " FROM research.item k WHERE k.item_id = %(after)s)"
    ),
    "published": sql.SQL(
        "(COALESCE({a}.published_date, '-infinity'::date), {a}.item_id) <"
        " (SELECT COALESCE(k.published_date, '-infinity'::date), k.item_id"
        " FROM research.item k WHERE k.item_id = %(after)s)"
    ),
    "title": sql.SQL(
        "(lower({a}.title), {a}.item_id) > (SELECT lower(k.title), k.item_id"
        " FROM research.item k WHERE k.item_id = %(after)s)"
    ),
}
# One pass over the staged rows, one count per stage and state (GROUPING SETS).
_LIST_TOTALS = sql.SQL(
    "SELECT d.downloaded_state, d.licence_state, d.chunks_state, d.vectors_state,"
    " d.summary_state, {searchable}, count(*) FROM ({staged}) d{where}"
    " GROUP BY GROUPING SETS ((d.downloaded_state), (d.licence_state), (d.chunks_state),"
    " (d.vectors_state), (d.summary_state), ({searchable}))"
)


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _list_conditions(query: ListQuery) -> list[sql.Composable]:
    parts: list[sql.Composable] = []
    for name in ("source", "kind", "added_from", "added_to", "year_from", "year_to", "title"):
        if getattr(query, name) is not None:
            parts.append(_LIST_FILTERS[name])
    if query.flag is not None:
        parts.append(_LIST_FILTERS["flag:" + query.flag])
    return parts


def _where(parts: Sequence[sql.Composable]) -> sql.Composable:
    if not parts:
        return sql.SQL("")
    return sql.SQL(" WHERE ") + sql.SQL(" AND ").join(parts)


def _list_where(query: ListQuery) -> sql.Composable:
    return _where(_list_conditions(query))


def _list_stage(query: ListQuery) -> sql.Composable | None:
    """`d.<stage>_state = %(stage_state)s`, or None without a stage filter."""
    if query.stage is None:
        return None
    stage = query.stage[0]
    column = (
        _LIST_SEARCHABLE
        if stage == "searchable"
        else sql.SQL("d.{}").format(sql.Identifier(stage + "_state"))
    )
    return column + sql.SQL(" = %(stage_state)s")


def _list_staged(where: sql.Composable, *, rows: bool = False) -> sql.Composable:
    base = _LIST_BASE_ROWS if rows else _LIST_BASE_ALL
    return _LIST_STATES + sql.SQL(" FROM (") + base + where + sql.SQL(") b")


def _list_params(query: ListQuery, *, now: datetime, ai_skip: str | None) -> dict[str, Any]:
    def midnight(day: date) -> datetime:
        return datetime.combine(day, time(), tzinfo=UTC)

    return {
        "chunking": chunking.CHUNKING_VERSION,
        "searchable": list(index.SEARCHABLE_STATUSES),
        "removed": list(index.REMOVED_STATUSES),
        "summarised": list(SUMMARISED_KINDS),
        "enrich_since": now - timedelta(days=ENRICH_LOOKBACK_DAYS),
        "ai_skip": ai_skip,
        "source": query.source,
        "kind": query.kind,
        "added_from": midnight(query.added_from) if query.added_from else None,
        "added_until": (midnight(query.added_to + timedelta(days=1)) if query.added_to else None),
        "published_from": date(query.year_from, 1, 1) if query.year_from else None,
        "published_until": date(query.year_to + 1, 1, 1) if query.year_to else None,
        "title": _like(query.title) if query.title else None,
        "stage_state": query.stage[1] if query.stage else None,
        "after": query.after,
        # One more than shown, to know whether another page follows.
        "limit": query.limit + 1,
    }


def _list_page_sql(query: ListQuery) -> sql.Composable:
    def order(alias: str) -> sql.Composable:
        return _LIST_ORDER[query.sort].format(a=sql.Identifier(alias))

    def after(alias: str) -> list[sql.Composable]:
        if query.after is None:
            return []
        return [_LIST_AFTER[query.sort].format(a=sql.Identifier(alias))]

    head = sql.SQL("SELECT d.*, ") + _LIST_SEARCHABLE + sql.SQL(" AS searchable_state FROM (")
    stage = _list_stage(query)
    if stage is None:
        # Without a stage filter the page is chosen from research.item alone, and the chunk
        # and summary reads run for the rows shown only.
        page = (
            sql.SQL("SELECT i.item_id FROM research.item i LEFT JOIN research.owner_mark om"
                    " ON om.item_id = i.item_id")
            + _where(_list_conditions(query) + after("i"))
            + sql.SQL(" ORDER BY ") + order("i") + sql.SQL(" LIMIT %(limit)s")
        )  # fmt: skip
        staged = _list_staged(sql.SQL(" WHERE i.item_id IN (") + page + sql.SQL(")"), rows=True)
        return head + staged + sql.SQL(") d ORDER BY ") + order("d")
    return (
        head + _list_staged(_list_where(query)) + sql.SQL(") d")
        + _where([stage, *after("d")])
        + sql.SQL(" ORDER BY ") + order("d") + sql.SQL(" LIMIT %(limit)s")
    )  # fmt: skip


def _list_totals_sql(query: ListQuery) -> tuple[sql.Composable, sql.Composable]:
    """The per-stage counts, and the statement the planner estimates when they take too long."""
    staged = _list_staged(_list_where(query))
    stage = _list_stage(query)
    where = sql.SQL("") if stage is None else sql.SQL(" WHERE ") + stage
    counts = _LIST_TOTALS.format(staged=staged, searchable=_LIST_SEARCHABLE, where=where)
    estimate = sql.SQL("SELECT 1 FROM (") + staged + sql.SQL(") d") + where
    return counts, estimate


def _list_ai(conn) -> tuple[str | None, str | None]:
    """`(skip, paused)` for summaries from the newest finished run (`counts["ai_state"]`).

    `skip`: `no_key` or `ai_off` when the job would not write summaries at all; `paused`: why
    waiting summaries are held (the status card's words), else None.
    """
    row = conn.execute(
        "SELECT counts -> 'ai_state' FROM research.fetch_run WHERE finished_at IS NOT NULL"
        " ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    ai_state = row[0] if row is not None else None
    if not isinstance(ai_state, Mapping):
        return None, None
    if ai_state.get("enabled") is False:
        return "ai_off", None
    code = ai_state.get("paused")
    if not isinstance(code, str) or not code:
        return None, None
    if code.startswith(("job-key-", "lab-key-")) or code == "key-missing":
        return "no_key", None
    if code == "ai-disabled":
        return "ai_off", None
    return None, PAUSED_REASONS.get(code, "provider_down")


def _list_totals(conn, query: ListQuery, params: Mapping[str, Any]) -> dict[str, Any]:
    """Exact counts per stage and state, or, past `LIST_TOTALS_TIMEOUT_MS`, the planner's
    estimate of the number of records with `exact: false` and no stage counts. Runs in a
    savepoint of the caller's transaction, so a cancelled count leaves the page read intact."""
    counts, estimate = _list_totals_sql(query)
    try:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true)", (str(LIST_TOTALS_TIMEOUT_MS),)
            )
            rows = conn.execute(counts, params).fetchall()
    except errors.QueryCanceled:
        plan = conn.execute(sql.SQL("EXPLAIN (FORMAT JSON) ") + estimate, params).fetchone()[0]
        try:
            rows_estimate = max(0, int(plan[0]["Plan"]["Plan Rows"]))
        except (KeyError, IndexError, TypeError, ValueError):
            rows_estimate = None
        return {"items": rows_estimate, "exact": False, "stages": None}
    stages = {stage: dict.fromkeys(states, 0) for stage, states in LIST_STAGES.items()}
    for *states, number in rows:
        # One grouping set per stage: exactly that stage's column is set in each row.
        for stage, state in zip(LIST_STAGES, states, strict=True):
            if state is not None and state in stages[stage]:
                stages[stage][state] = int(number)
    return {"items": sum(stages["downloaded"].values()), "exact": True, "stages": stages}


def _list_item(row: Mapping[str, Any], skip: str | None, paused: str | None) -> dict[str, Any]:
    status, mark = row["status"], row["mark"]
    removed = status in index.REMOVED_STATUSES
    chunks, vectors = int(row["chunks"]), int(row["vectors"])
    summary_state = row["summary_state"]
    if summary_state == "skipped":
        summary_reason = "hidden" if mark == "hidden" else skip
    elif summary_state == "waiting":
        summary_reason = paused
    elif summary_state == "not_kept":
        summary_reason = status
    else:
        summary_reason = None
    written = summary_state in ("written", "refused")
    authors = tuple(row["authors"] or ())
    read = row["details_at"] is not None
    checked_by = sorted(row["licence_checked_by"] or ())
    local, hosted = int(row["vectors_local"]), int(row["vectors_hosted"])
    return {
        "item_id": str(row["item_id"]),
        "title": row["title"],
        "kind": row["kind"],
        "is_preprint": row["kind"] == "preprint",
        "source": {
            "origin": row["preprint_server"] or row["source_id"],
            "pmid": row["pmid"],
            "pmcid": row["pmcid"],
            "doi": row["doi"],
            "nct_id": row["nct_id"],
            "links": search.links_for(row["pmid"], row["pmcid"], row["doi"], row["nct_id"]),
        },
        # Authors and the sponsor as the source gave them (0009). `details_state`: found,
        # none_listed (the record lists none: `authors` []), not_found (the source did not
        # return the record) or null (not asked yet); `authors` is null unless the record came.
        "responsible": {
            "authors": list(authors) if read else None,
            "author_count": len(authors) if read else None,
            "journal": row["journal"],
            "preprint_server": row["preprint_server"],
            "sponsor": row["sponsor"],
            "details_state": row["details_state"],
            "details_at": _iso(row["details_at"]),
        },
        "published_date": _iso(row["published_date"]),
        "added_at": _iso(row["first_seen_at"]),
        "study_type": list(row["study_type"] or ()),
        "rights_class": row["rights_class"],
        "licence": row["licence"],
        "is_open_access": row["is_open_access"],
        "status": status,
        "status_sources": sorted(row["status_sources"] or ()),
        "population_tag": row["population_tag"],
        "journal_flags": list(row["journal_flags"] or ()),
        "published_version_key": row["published_version_key"],
        "trial_status": row["trial_status"],
        "trial_phase": row["trial_phase"],
        "review": search.REVIEW_LABEL,
        "mark": mark,
        "hidden": mark == "hidden",
        "processing": {
            "downloaded": {
                "state": row["downloaded_state"],
                "at": _iso(row["first_seen_at"]),
                "last_seen_at": _iso(row["last_seen_at"]),
            },
            "licence": {
                "state": row["licence_state"],
                "licence": row["licence"],
                "is_open_access": row["is_open_access"],
                # Who answered and when, recorded since 0009; null for earlier checks.
                "by": list(checked_by) or None,
                "at": _iso(row["licence_checked_at"]),
            },
            "chunks": {
                "state": row["chunks_state"],
                "reason": (status if removed else "hidden")
                if row["chunks_state"] == "not_kept" else None,
                "count": chunks,
                "at": _iso(row["chunked_at"]) if chunks else None,
            },
            "vectors": {
                "state": row["vectors_state"],
                "vectorised": vectors,
                "chunks": chunks,
                # Vectors written before 0009 have no recorded origin.
                "origin": {
                    "local": local,
                    "hosted": hosted,
                    "not_recorded": max(0, vectors - local - hosted),
                },
                "at": _iso(row["vectorised_at"]),
            },
            "summary": {
                "state": summary_state,
                "reason": summary_reason,
                "at": _iso(row["summary_at"]) if written else None,
                "model": row["summary_model"] if written else None,
            },
            "searchable": {
                "state": row["searchable_state"],
                "reason": row["search_reason"],
            },
        },
    }  # fmt: skip


def library_items(
    conn, query: ListQuery, *, now: datetime, with_totals: bool = True
) -> dict[str, Any]:
    """One page of the library list (RESEARCH-LIBRARY-LIST) and, on the first page, the
    per-stage totals for the filter (`totals` null on later pages or without `with_totals`).
    Raises `ListQueryError("cursor-stale")` when the cursor names a record no longer stored."""
    # One read-only snapshot for the page and its totals. JIT is off: compiling these
    # statements costs seconds and saves nothing at this size.
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SELECT set_config('jit', 'off', true)")
        if query.after is not None:
            found = conn.execute(
                "SELECT 1 FROM research.item WHERE item_id = %s", (query.after,)
            ).fetchone()
            if found is None:
                raise ListQueryError("cursor-stale")
        skip, paused = _list_ai(conn)
        params = _list_params(query, now=now, ai_skip=skip)
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)", (str(LIST_PAGE_TIMEOUT_MS),)
        )
        try:
            with conn.cursor(row_factory=dict_row) as cursor:
                rows = cursor.execute(_list_page_sql(query), params).fetchall()
        except errors.QueryCanceled:
            raise ListTimeout from None
        first = query.after is None and with_totals
        totals = _list_totals(conn, query, params) if first else None
    more = len(rows) > query.limit
    rows = rows[: query.limit]
    next_cursor = f"{query.sort}.{rows[-1]['item_id']}" if more and rows else None
    return {
        "sort": query.sort,
        "filters": query.echo(),
        "page_size": query.limit,
        "items": [_list_item(row, skip, paused) for row in rows],
        "next_cursor": next_cursor,
        "totals": totals,
        "summaries": {"skip": skip, "paused": paused},
        "title_match": LIST_TITLE_MATCH,
        "added_dates": "utc",
        "not_stored": list(LIST_NOT_STORED),
    }


# ---------------------------------------------------------------------- topics


def group_label(group_key: str | None) -> str | None:
    if group_key is None:
        return None
    if group_key in OTHER_GROUP_LABELS:
        return OTHER_GROUP_LABELS[group_key]
    group = clinical_exams.EXAM_GROUPS.get(group_key)
    if group is not None:
        return group[0]
    return group_key.replace("_", " ").capitalize()


def expand_exam_keys(keys: Iterable[str]) -> set[str]:
    """The owner's exam keys plus the members of any panel among them, and each member's panel,
    so a full blood count result marks its members' topics and the reverse."""
    found = {key for key in keys if isinstance(key, str)}
    for panel, members in clinical_exams.PANEL_MEMBERS.items():
        if panel in found:
            found.update(members)
        elif found.intersection(members):
            found.add(panel)
    return found


def topics(conn, *, now: datetime, mine: set[str] | None) -> dict[str, Any]:
    """Every topic with its label, group, `enabled`, new items in 30 days and `mine`.

    `mine` is left out when the owner's exam keys are not available, so the page can tell
    "not mine" from "unknown".
    """
    rows = conn.execute(
        "SELECT t.topic_key, t.label, t.group_key, t.enabled,"
        " (SELECT count(*) FROM research.item_topic it JOIN research.item i USING (item_id)"
        " WHERE it.topic_key = t.topic_key AND i.status = ANY(%(statuses)s)"
        " AND i.first_seen_at >= %(since)s AND NOT EXISTS (SELECT 1 FROM research.owner_mark m"
        " WHERE m.item_id = i.item_id AND m.mark = 'hidden'))"
        " FROM research.topic t ORDER BY t.topic_key",
        {"statuses": list(index.SEARCHABLE_STATUSES), "since": now - timedelta(days=NEW_DAYS)},
    ).fetchall()
    owned = expand_exam_keys(mine) if mine is not None else None
    out = []
    for key, label, group, enabled, recent in rows:
        entry: dict[str, Any] = {
            "topic_key": key,
            "label": label,
            "group_key": group,
            "group_label": group_label(group),
            "enabled": bool(enabled),
            "new_30d": int(recent),
        }
        if owned is not None:
            entry["mine"] = key.startswith("exam:") and key.split(":", 1)[1] in owned
        out.append(entry)
    return {"topics": out}


def topic_exists(conn, topic_key: str) -> bool:
    row = conn.execute("SELECT 1 FROM research.topic WHERE topic_key = %s", (topic_key,)).fetchone()
    return row is not None


# Constant statements only (no SQL is built from values). The first 14 columns are a result row.
_RECENT_SQL = (
    "SELECT i.item_id, i.kind, i.title, i.journal, i.published_date, i.study_type,"
    " i.population_tag, i.status, i.journal_flags, i.pmid, i.pmcid, i.doi, i.nct_id,"
    " COALESCE((SELECT array_agg(t.topic_key ORDER BY t.topic_key) FROM research.item_topic t"
    " WHERE t.item_id = i.item_id), '{}')"
    " FROM research.item i JOIN research.item_topic it USING (item_id)"
    " WHERE it.topic_key = %(topic)s AND i.kind = 'article' AND i.status = 'active'"
    " AND NOT EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
    " AND m.mark = 'hidden')"
    " ORDER BY i.entry_date DESC NULLS LAST, i.published_date DESC NULLS LAST,"
    " i.first_seen_at DESC, i.item_id LIMIT %(limit)s"
)
_DETAIL_SQL = (
    "SELECT i.item_id, i.kind, i.title, i.journal, i.published_date, i.study_type,"
    " i.population_tag, i.status, i.journal_flags, i.pmid, i.pmcid, i.doi, i.nct_id,"
    " COALESCE((SELECT array_agg(t.topic_key ORDER BY t.topic_key) FROM research.item_topic t"
    " WHERE t.item_id = i.item_id), '{}'),"
    " i.canonical_key, i.preprint_server, i.published_version_key, i.language,"
    " i.status_sources, i.licence, i.trial_status, i.trial_phase, i.first_seen_at,"
    " i.last_seen_at, i.entry_date, s.attribution"
    " FROM research.item i JOIN research.source s USING (source_id)"
    " WHERE i.item_id = %(id)s"
)


def _result(row: Sequence[Any]) -> dict[str, Any]:
    (item_id, kind, title, journal, published, study, population, status, flags,
     pmid, pmcid, doi, nct_id, topic_keys) = row  # fmt: skip
    return {
        "item_id": str(item_id),
        "kind": kind,
        "title": title,
        "journal": journal,
        "published_date": _iso(published),
        "study_type": list(study or ()),
        "is_preprint": kind == "preprint",
        "population_tag": population,
        "status": status,
        "journal_flags": list(flags or ()),
        "review": search.REVIEW_LABEL,
        "topics": list(topic_keys or ()),
        "snippet": None,
        "links": search.links_for(pmid, pmcid, doi, nct_id),
        "summary": None,
    }


def recent(conn, topic_key: str, *, limit: int = RECENT_DEFAULT) -> dict[str, Any]:
    """The newest active journal articles tagged with the topic, by PubMed entry date (§6.2).

    Depends on the topic key only: no value, flag or result ID. Hidden items are left out.
    Raises NotFound for a topic that does not exist.
    """
    if not topic_exists(conn, topic_key):
        raise NotFound("topic")
    rows = conn.execute(_RECENT_SQL, {"topic": topic_key, "limit": limit}).fetchall()
    return {"topic_key": topic_key, "notice": NOTICE, "items": attach(conn, map(_result, rows))}


# ---------------------------------------------------------------------- item view


def _parts(conn, item_id: uuid.UUID) -> dict[str, list[dict[str, Any]] | None]:
    rows = conn.execute(
        "SELECT part, section_label, body FROM research.item_text WHERE item_id = %s"
        " AND part IN ('abstract', 'trial_summary') ORDER BY part, ordinal",
        (item_id,),
    ).fetchall()
    found: dict[str, list[dict[str, Any]] | None] = {"abstract": None, "trial_summary": None}
    for part, label, body in rows:
        found[part] = (found[part] or []) + [{"section_label": label, "body": body}]
    return found


def _version_link(conn, item: Mapping[str, Any]) -> tuple[dict | None, dict | None]:
    """The journal version of a preprint, and the preprint of a journal article, when stored."""
    published = preprint = None
    key = item["published_version_key"]
    if key:
        row = conn.execute(
            "SELECT item_id FROM research.item WHERE canonical_key = %(key)s"
            " OR ('doi:' || doi) = %(key)s AND kind <> 'preprint'"
            " ORDER BY kind = 'article' DESC LIMIT 1",
            {"key": key},
        ).fetchone()
        if row is not None and row[0] != item["id"]:
            published = {"item_id": str(row[0]), "key": key}
    own = [item["canonical_key"]]
    if item["doi"]:
        own.append("doi:" + item["doi"])
    if item["pmid"]:
        own.append(f"pmid:{item['pmid']}")
    row = conn.execute(
        "SELECT item_id FROM research.item WHERE kind = 'preprint'"
        " AND published_version_key = ANY(%s) AND item_id <> %s ORDER BY first_seen_at LIMIT 1",
        (own, item["id"]),
    ).fetchone()
    if row is not None:
        preprint = {"item_id": str(row[0])}
    return published, preprint


def item_detail(conn, item_id: uuid.UUID) -> dict[str, Any]:
    """The item view (§6.2): metadata, abstract, attribution, licence, links, status history,
    the owner's mark and the summary of the current version. Raises NotFound."""
    row = conn.execute(_DETAIL_SQL, {"id": item_id}).fetchone()
    if row is None:
        raise NotFound("item")
    result = _result(row[:14])
    (canonical_key, server, version_key, language, status_sources, licence, trial_status,
     trial_phase, first_seen, last_seen, entry_date, attribution) = row[14:]  # fmt: skip
    pmid, pmcid, doi, nct_id = row[9], row[10], row[11], row[12]
    published, preprint = _version_link(
        conn,
        {"id": item_id, "canonical_key": canonical_key, "published_version_key": version_key,
         "doi": doi, "pmid": pmid},
    )  # fmt: skip
    parts = _parts(conn, item_id)
    marks = conn.execute(
        "SELECT mark, marked_at FROM research.owner_mark WHERE item_id = %s", (item_id,)
    ).fetchone()
    status_value = result["status"]
    history = []
    if status_value != "active":
        # Only the current status and the sources that reported it are stored; no date.
        history.append(
            {"status": status_value, "at": None, "source": ", ".join(sorted(status_sources or ()))}
        )
    return {
        **result,
        "canonical_key": canonical_key,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi,
        "nct_id": nct_id,
        "preprint_server": server,
        "published_version_key": version_key,
        "published_version": published,
        "preprint_version": preprint,
        "language": language,
        "licence": licence,
        "trial_status": trial_status,
        "trial_phase": trial_phase,
        "entry_date": _iso(entry_date),
        "first_seen_at": _iso(first_seen),
        "last_seen_at": _iso(last_seen),
        "retrieved_at": _iso(last_seen),
        "attribution": attribution,
        "abstract": parts["abstract"],
        "trial_summary": parts["trial_summary"],
        "status_history": history,
        "mark": marks[0] if marks else None,
        "marked_at": _iso(marks[1]) if marks else None,
        "summary": _full(_summary_rows(conn, [item_id]).get(item_id)),
        "notice": NOTICE,
    }


# ---------------------------------------------------------------------- literature intervals


def _type_rank(study_type: Iterable[str] | None) -> int:
    ranks = [
        PUBLICATION_TYPE_RANKS.get(
            "_".join(str(kind).lower().replace("-", " ").split()), OTHER_PUBLICATION_TYPE
        )
        for kind in study_type or ()
    ]
    return min(ranks, default=OTHER_PUBLICATION_TYPE)


def interval_order(mentions: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The evidence list's fixed order (§5.6, A-6, M7).

    Curated items, then "Not curated" ones, then preprints; within each, the indexed publication
    type (guideline, then systematic review or meta-analysis, then randomised trial, then any
    other); then publication date, newest first and undated last; then the store's own order
    (item and ordinal). Never the AI's `statement_kind`, the interval or how often it appears.
    """

    def key(entry: tuple[int, Mapping[str, Any]]) -> tuple:
        index, mention = entry
        # `review` is the label `_mention` sends; per item once the library has curated ones.
        review = mention.get("review", search.REVIEW_LABEL)
        tier = 2 if mention["kind"] == "preprint" else 0 if review in CURATED_REVIEWS else 1
        published = mention["published_date"]
        # Newest first: negate the ordinal; an undated item sorts after every dated one.
        when = -published.toordinal() if published is not None else 1
        return (tier, _type_rank(mention["study_type"]), when, index)

    return [mention for _, mention in sorted(enumerate(mentions), key=key)]


def _item_links(conn, item_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[dict]]:
    if not item_ids:
        return {}
    rows = conn.execute(
        "SELECT item_id, pmid, pmcid, doi, nct_id FROM research.item WHERE item_id = ANY(%s)",
        (list(item_ids),),
    ).fetchall()
    return {row[0]: search.links_for(*row[1:]) for row in rows}


def _interval_state(conn) -> tuple[str, str | None]:
    """`(state, paused_reason)` from the newest finished daily run (job.py `interval_state`).

    `not_run` when there is no finished run or it has no usable `interval_state` (a job without
    the interval step); `paused` with `disabled` when switched off, or with the reason it
    stopped; else `ready`."""
    row = conn.execute(
        "SELECT counts FROM research.fetch_run WHERE finished_at IS NOT NULL"
        " ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    counts = row[0] if row is not None else None
    state = counts.get("interval_state") if isinstance(counts, Mapping) else None
    if not isinstance(state, Mapping):
        return "not_run", None
    if state.get("enabled") is not True:
        return "paused", "disabled"
    code = state.get("paused")
    if not isinstance(code, str) or not code:
        return "ready", None
    if code.startswith(("job-key-", "lab-key-")):
        return "paused", "key_missing"
    return "paused", INTERVAL_PAUSED_REASONS.get(code, INTERVAL_PAUSED_OTHER)


def _mention(row: Mapping[str, Any], links: list[dict]) -> dict[str, Any]:
    return {
        "mention_id": str(row["mention_id"]),
        "item_id": str(row["item_id"]),
        "title": row["title"],
        "journal": row["journal"],
        "published_date": _iso(row["published_date"]),
        "study_type": list(row["study_type"] or ()),
        "is_preprint": row["kind"] == "preprint",
        "population_tag": row["population_tag"],
        "status": row["status"],
        "journal_flags": list(row["journal_flags"] or ()),
        "review": search.REVIEW_LABEL,
        # The AI's label of the statement: shown second, never used for order (M7).
        "statement_kind": row["statement_kind"],
        "interval": {
            "every_low": row["every_low"],
            "every_high": row["every_high"],
            "unit": row["unit"],
            "as_printed": row["interval_as_printed"],
            # Code points within `quote` (Python string indices), as the page splits it.
            "offset": row["interval_offset"],
        },
        "population": row["population"],
        "population_span": row["population_span"],
        "quote": row["quote"],
        "basis": row["basis"],
        "model": row["model"],
        "extracted_at": _iso(row["extracted_at"]),
        "links": links,
    }


def intervals(conn, topic_key: str, *, limit: int = INTERVALS_DEFAULT) -> dict[str, Any]:
    """`GET /v1/research/topics/{topic_key}/intervals` (§5.6, section 8).

    Depends on the topic key only: never a value, flag, result or plan, so every owner gets the
    same answer. Raises NotFound unless the topic is an enabled `exam:` topic. `quote`,
    `interval.as_printed` and `population_span` are the spans the store located again in the
    stored text (M7); retracted, withdrawn, hidden, trial and animal items are left out there.
    The full order is applied here, over the store's stable list, and then cut at `limit`.
    """
    if not isinstance(topic_key, str) or not topic_key.startswith("exam:"):
        raise NotFound("topic")
    row = conn.execute(
        "SELECT enabled FROM research.topic WHERE topic_key = %s", (topic_key,)
    ).fetchone()
    if row is None or not row[0]:
        raise NotFound("topic")
    limit = max(1, min(int(limit), INTERVALS_MAX))
    store = Store(conn)
    chosen = interval_order(store.interval_mentions(topic_key))[:limit]
    links = _item_links(conn, sorted({mention["item_id"] for mention in chosen}))
    state, paused = _interval_state(conn)
    return {
        "notice": INTERVAL_NOTICE,
        "state": state,
        "paused_reason": paused,
        "items_indexed": store.interval_items_indexed(topic_key),
        "mentions": [_mention(mention, links.get(mention["item_id"], [])) for mention in chosen],
    }


def mention_snapshot(conn, mention_id: uuid.UUID) -> dict[str, Any] | None:
    """The exam-plan evidence snapshot of one listable mention (PANEL_EXAM_PLANNING §6.1, §8).

    `personal_clinical.EVIDENCE_FIELDS` plus `topic_key` (`exam:<key>`), read back from the
    stored text (M7), or None when the mention is gone or not listable (a retracted, withdrawn,
    hidden, trial or animal item, or spans that no longer match). Called by `local_sync`.
    """
    try:
        wanted = uuid.UUID(str(mention_id))
    except ValueError:
        return None
    row = conn.execute(
        "SELECT topic_key FROM research.interval_mention WHERE mention_id = %s", (wanted,)
    ).fetchone()
    if row is None:
        return None
    snapshot = Store(conn).mention_snapshot(wanted)
    if snapshot is None:
        return None
    return {**snapshot, "topic_key": row[0]}


def item_status(conn, canonical_key: str) -> str | None:
    """An item's current status (`active`, `corrected`, `concern`, `retracted` or `withdrawn`)
    by canonical key, or None when no such item is stored. Called by `local_sync` for the
    exam plan's retraction notice (§5.9 ER4)."""
    if not isinstance(canonical_key, str) or not 0 < len(canonical_key) <= CANONICAL_KEY_MAX:
        return None
    row = conn.execute(
        "SELECT status FROM research.item WHERE canonical_key = %s", (canonical_key,)
    ).fetchone()
    return None if row is None else row[0]


# ---------------------------------------------------------------------- owner marks


def set_mark(conn, item_id: uuid.UUID, mark: str | None, *, now: datetime) -> dict[str, Any]:
    """Save, hide or clear (`None`) the owner's mark on one item. Raises NotFound.

    Hiding takes the item out of search and topic lists at once; the next daily run removes
    its chunks and index points and stops summarising it (job.py). Clearing brings it back.
    """
    if mark is not None and mark not in MARKS:
        raise ValueError("mark")
    with conn.transaction():
        exists = conn.execute(
            "SELECT 1 FROM research.item WHERE item_id = %s", (item_id,)
        ).fetchone()
        if exists is None:
            raise NotFound("item")
        if mark is None:
            conn.execute("DELETE FROM research.owner_mark WHERE item_id = %s", (item_id,))
            return {"item_id": str(item_id), "mark": None, "marked_at": None}
        row = conn.execute(
            "INSERT INTO research.owner_mark (item_id, mark, marked_at) VALUES (%s, %s, %s)"
            " ON CONFLICT (item_id) DO UPDATE SET mark = EXCLUDED.mark,"
            " marked_at = EXCLUDED.marked_at RETURNING mark, marked_at",
            (item_id, mark, now),
        ).fetchone()
    return {"item_id": str(item_id), "mark": row[0], "marked_at": _iso(row[1])}
