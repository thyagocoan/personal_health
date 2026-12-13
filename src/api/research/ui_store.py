"""What the dashboard's research page reads and writes in `phi_research` (RESEARCH-13).

Design: docs/architecture/RESEARCH_LAYER.md §3.5, §6.2 and §6.3. Every function takes a psycopg
connection as `phi_research_ui` in autocommit mode: SELECT on the corpus, the runs and the AI
tables, and INSERT, UPDATE and DELETE on `owner_mark` only (0002_corpus.sql).

Nothing here reads `phi_local`. The `mine` flag of a topic comes from a set of exam keys the
route computes in the dashboard process from the owner's own results; the set never reaches
this database or any request.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .. import clinical_exams
from . import ai_summary, embedding, index, run_progress, search, spend
from .store import RUN_LOCK_KEY, Store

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
