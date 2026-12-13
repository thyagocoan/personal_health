"""PostgreSQL access for the daily research job, as `phi_research_job` (RESEARCH_LAYER §3, §4).

Everything here is public literature, run records and spend counts in `phi_research`. The
module never opens a connection itself: the job passes a psycopg connection to the database the
configuration names, which can only be `phi_research` or a disposable `phi_test_*` (config.py).

Writes follow the job role's grants (migrations 0002 to 0004): it may insert and update items,
topics, links, text and chunks, delete item text, chunks and AI summaries, and insert spend
records. It cannot delete an item, a link, a run or a spend record, so nothing here tries to.

The store connection runs in autocommit mode; every multi-statement change is one explicit
transaction, so an interrupted run leaves whole items behind and a rerun finishes the rest.
"""

import hashlib
import json
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from . import chunking, normalise, spend
from .egress import RequestRecord
from .normalise import Item, Link, TextPart

MIGRATIONS = Path(__file__).with_name("migrations")
_MIGRATION_FILE = re.compile(r"([0-9]{4})_[a-z0-9_]+\.sql")
SEARCHABLE_STATUSES = ("active", "corrected", "concern")
REMOVED_STATUSES = ("retracted", "withdrawn")
SUMMARISED_KINDS = ("article", "preprint")
OUTBOUND_HOSTS = frozenset(
    {
        "eutils.ncbi.nlm.nih.gov",
        "www.ebi.ac.uk",
        "clinicaltrials.gov",
        "api.biorxiv.org",
        "api.crossref.org",
        "api.openalex.org",
    }
)
OUTBOUND_RETENTION = timedelta(days=90)
# Advisory lock that keeps two daily jobs from running at once (§3.1).
RUN_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"phi.research.daily v1").digest()[:8], "big", signed=True
)
_CODE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,127}")

_ITEM_COLUMNS = (
    "canonical_key",
    "source_id",
    "kind",
    "pmid",
    "pmcid",
    "doi",
    "nct_id",
    "preprint_server",
    "preprint_version",
    "published_version_key",
    "title",
    "journal",
    "language",
    "published_date",
    "entry_date",
    "study_type",
    "population_tag",
    "journal_flags",
    "status",
    "status_sources",
    "licence",
    "rights_class",
    "is_open_access",
    "trial_status",
    "trial_phase",
    "record_revision",
    "content_sha256",
)
_SUMMARY_TEXT = (
    "plain_summary",
    "design",
    "population",
    "sample_size",
    "sample_size_as_printed",
    "follow_up",
    "main_finding",
    "intervention_described",
    "limitations",
    "limitations_stated",
)


_SUMMARY_COLUMNS = (
    "item_id", "content_sha256", "model", "prompt_version", "created_at", "state",
    "rejection_codes", *_SUMMARY_TEXT, "basis", "cost_usd", "design_disagrees_with_index",
)  # fmt: skip


def _names(columns: Sequence[str]) -> sql.Composed:
    return sql.SQL(", ").join(sql.Identifier(name) for name in columns)


def _marks(columns: Sequence[str]) -> sql.Composed:
    return sql.SQL(", ").join(sql.Placeholder(name) for name in columns)


# Statements over fixed column lists, composed once with psycopg.sql (no string building).
_SELECT_ITEM = sql.SQL("SELECT {} FROM research.item WHERE item_id = %(item_id)s").format(
    _names(_ITEM_COLUMNS)
)
_INSERT_ITEM = sql.SQL(
    "INSERT INTO research.item ({}, first_seen_at, last_seen_at) VALUES ({}, %(now)s, %(now)s)"
).format(_names(("item_id", *_ITEM_COLUMNS)), _marks(("item_id", *_ITEM_COLUMNS)))
_UPDATE_ITEM = sql.SQL(
    "UPDATE research.item SET {}, last_seen_at = GREATEST(last_seen_at, %(now)s)"
    " WHERE item_id = %(item_id)s"
).format(
    sql.SQL(", ").join(
        sql.SQL("{} = {}").format(sql.Identifier(name), sql.Placeholder(name))
        for name in _ITEM_COLUMNS
    )
)
_INSERT_SUMMARY = sql.SQL(
    "INSERT INTO research.ai_summary ({}) VALUES ({})"
    " ON CONFLICT (item_id, content_sha256, model, prompt_version) DO NOTHING"
).format(_names(_SUMMARY_COLUMNS), _marks(_SUMMARY_COLUMNS))
# An item the owner hid is not summarised again (RESEARCH-11b, §3.5); unhiding queues it.
_QUEUE_FROM = sql.SQL(
    "FROM research.item i WHERE i.kind = ANY(%(kinds)s) AND i.status = ANY(%(statuses)s)"
    " AND EXISTS (SELECT 1 FROM research.item_text t WHERE t.item_id = i.item_id"
    " AND t.part = 'abstract') AND NOT EXISTS (SELECT 1 FROM research.owner_mark m"
    " WHERE m.item_id = i.item_id AND m.mark = 'hidden')"
)
# Done: any summary of the current version (daily run), or one by this model and prompt.
_QUEUE_NOT_DONE_ANY = sql.SQL(
    " AND NOT EXISTS (SELECT 1 FROM research.ai_summary s WHERE s.item_id = i.item_id"
    " AND s.content_sha256 = i.content_sha256)"
)
_QUEUE_NOT_DONE_MODEL = sql.SQL(
    " AND NOT EXISTS (SELECT 1 FROM research.ai_summary s WHERE s.item_id = i.item_id"
    " AND s.content_sha256 = i.content_sha256 AND s.model = %(model)s"
    " AND s.prompt_version = %(prompt)s)"
)
_QUEUE_REJECTED = sql.SQL(
    " AND EXISTS (SELECT 1 FROM research.ai_summary s WHERE s.item_id = i.item_id"
    " AND s.content_sha256 = i.content_sha256 AND s.state = 'rejected')"
)

# ---- literature intervals (PANEL_EXAM_PLANNING §5.1, §5.5; migration 0007)
INTERVAL_BASIS = "abstract"  # full text is phase 2
INTERVAL_SCOPES = ("new", "backfill", "reextract")
# Hard cap on one topic's listed mentions; the route shows at most 50 (§5.6).
MAX_LISTED_MENTIONS = 2000
_INTERVAL_EXTRACTION_COLUMNS = (
    "item_id", "content_sha256", "basis", "extractor", "model", "created_at", "state",
    "topic_keys", "rejection_codes", "cost_usd",
)  # fmt: skip
_INTERVAL_MENTION_COLUMNS = (
    "mention_id", "item_id", "content_sha256", "basis", "extractor", "model", "topic_key",
    "ordinal", "statement_kind", "every_low", "every_high", "unit", "interval_as_printed",
    "quote", "part", "part_ordinal", "quote_offset", "population", "population_span",
    "quote_length", "interval_offset", "population_part", "population_part_ordinal",
    "population_offset",
)  # fmt: skip
_INTERVAL_KEY = ("item_id", "content_sha256", "basis", "extractor", "model")
_INTERVAL_STATES = ("no_cue", "passed", "none_found", "rejected")
_INTERVAL_MAX_MENTIONS = 12
_INTERVAL_MAX_PER_TOPIC = 5
_INSERT_INTERVAL_EXTRACTION = sql.SQL(
    "INSERT INTO research.interval_extraction ({}) VALUES ({})"
).format(_names(_INTERVAL_EXTRACTION_COLUMNS), _marks(_INTERVAL_EXTRACTION_COLUMNS))
_INSERT_INTERVAL_MENTION = sql.SQL("INSERT INTO research.interval_mention ({}) VALUES ({})").format(
    _names(_INTERVAL_MENTION_COLUMNS), _marks(_INTERVAL_MENTION_COLUMNS)
)
# The item's enabled exam topics, the ones a reading must cover.
_EXAM_TOPICS = sql.SQL(
    "SELECT t.topic_key FROM research.item_topic t JOIN research.topic p"
    " ON p.topic_key = t.topic_key WHERE t.item_id = i.item_id AND p.enabled"
    " AND starts_with(t.topic_key, 'exam:')"
)
# Every exam-tagged item, whatever its kind or status: trial records, animal studies and
# retracted items are queued too, so the pre-filter records them as `no_cue` once (A-7). Items
# the owner hid are not queued, as for summaries (RESEARCH-11b).
_INTERVAL_QUEUE_FROM = (
    sql.SQL("FROM research.item i WHERE EXISTS (")
    + _EXAM_TOPICS
    + sql.SQL(
        ") AND NOT EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
        " AND m.mark = 'hidden')"
    )
)
# Done: a reading of the current version that covers the item's current exam topics (a new exam
# tag queues the item again). The daily run and backfill take any reading; re-extraction only one
# by the current prompt and model, or the current pre-filter's `no_cue`.
_INTERVAL_DONE = (
    sql.SQL(
        " AND NOT EXISTS (SELECT 1 FROM research.interval_extraction e"
        " WHERE e.item_id = i.item_id AND e.content_sha256 = i.content_sha256"
        " AND e.basis = %(basis)s AND e.topic_keys @> ARRAY("
    )
    + _EXAM_TOPICS
    + sql.SQL(")")
)
_INTERVAL_NOT_DONE_ANY = _INTERVAL_DONE + sql.SQL(")")
_INTERVAL_NOT_DONE_VERSION = _INTERVAL_DONE + sql.SQL(
    " AND ((e.extractor = %(extractor)s AND e.model = %(model)s)"
    " OR (e.extractor = %(prefilter)s AND e.model = 'none')))"
)
_INTERVAL_RECENT = sql.SQL(" AND i.last_seen_at >= %(since)s")
_INTERVAL_AFTER = sql.SQL(" AND (i.first_seen_at, i.item_id) < (%(after_at)s, %(after_id)s)")
# A mention the page may list: a passed reading of an article or preprint that is not retracted,
# withdrawn, hidden or an animal study (§5.6). The spans are located again in Python (M7).
_LISTED_MENTION = (
    "SELECT m.mention_id, m.item_id, i.canonical_key, i.kind, i.title, i.journal,"
    " i.published_date, i.study_type, i.population_tag, i.status, i.journal_flags,"
    " m.topic_key, m.ordinal, m.statement_kind, m.every_low, m.every_high, m.unit,"
    " m.interval_as_printed, m.quote, m.part, m.part_ordinal, m.quote_offset, m.quote_length,"
    " m.interval_offset, m.population, m.population_span, m.population_part,"
    " m.population_part_ordinal, m.population_offset, m.basis, m.model, m.extractor,"
    " e.created_at"
    " FROM research.interval_mention m JOIN research.interval_extraction e"
    " ON e.item_id = m.item_id AND e.content_sha256 = m.content_sha256 AND e.basis = m.basis"
    " AND e.extractor = m.extractor AND e.model = m.model"
    " JOIN research.item i ON i.item_id = m.item_id"
    " WHERE e.state = 'passed' AND i.status = ANY(%(statuses)s) AND i.kind = ANY(%(kinds)s)"
    " AND i.population_tag <> 'animal' AND NOT EXISTS (SELECT 1 FROM research.owner_mark o"
    " WHERE o.item_id = i.item_id AND o.mark = 'hidden')"
)
_LISTED_FIELDS = (
    "mention_id", "item_id", "canonical_key", "kind", "title", "journal", "published_date",
    "study_type", "population_tag", "status", "journal_flags", "topic_key", "ordinal",
    "statement_kind", "every_low", "every_high", "unit", "interval_as_printed", "quote", "part",
    "part_ordinal", "quote_offset", "quote_length", "interval_offset", "population",
    "population_span", "population_part", "population_part_ordinal", "population_offset",
    "basis", "model", "extractor", "extracted_at",
)  # fmt: skip
# exam_plan evidence snapshot limits (PANEL_EXAM_PLANNING §6.1, personal_clinical.EVIDENCE_FIELDS).
_SNAPSHOT_TITLE = 300
_SNAPSHOT_JOURNAL = 200
_SNAPSHOT_TYPES = 16
_SNAPSHOT_TYPE = 64


# The details backfill queues (0009): papers whose authors or sponsor no source has returned,
# asked fewer than DETAILS_MAX_TRIES times, that are not retracted, withdrawn or hidden, by the
# source that can answer for them in batches. Each walks from a cursor kept in the run record.
DETAIL_GROUPS = ("pubmed", "openalex", "ctgov")
DETAILS_MAX_TRIES = 3
DETAILS_STATES = ("found", "none_listed", "not_found")
_DETAIL_WAITING = sql.SQL(
    "details_at IS NULL AND details_tries < %(tries)s AND status <> ALL(%(removed)s)"
    " AND NOT EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
    " AND m.mark = 'hidden')"
)
_DETAIL_QUEUES = {
    "pubmed": sql.SQL("SELECT pmid FROM research.item i WHERE ")
    + _DETAIL_WAITING
    + sql.SQL(
        " AND pmid IS NOT NULL AND kind <> 'trial'"
        " AND (%(after)s::bigint IS NULL OR pmid > %(after)s::bigint)"
        " ORDER BY pmid LIMIT %(limit)s"
    ),
    "openalex": sql.SQL("SELECT DISTINCT doi FROM research.item i WHERE ")
    + _DETAIL_WAITING
    + sql.SQL(
        " AND pmid IS NULL AND doi IS NOT NULL AND kind <> 'trial'"
        " AND (%(after)s::text IS NULL OR doi > %(after)s::text) ORDER BY doi LIMIT %(limit)s"
    ),
    "ctgov": sql.SQL("SELECT nct_id FROM research.item i WHERE ")
    + _DETAIL_WAITING
    + sql.SQL(
        " AND kind = 'trial' AND nct_id IS NOT NULL"
        " AND (%(after)s::text IS NULL OR nct_id > %(after)s::text)"
        " ORDER BY nct_id LIMIT %(limit)s"
    ),
}
_SAVE_DETAILS_SET = (
    "UPDATE research.item SET authors = %(authors)s::text[], sponsor = %(sponsor)s::text,"
    " details_at = %(now)s, details_state = %(state)s,"
    " details_tries = LEAST(details_tries + %(tried)s, 100)"
    " WHERE item_id = %(item)s AND (details_at IS NULL"
)
_SAVE_DETAILS = (
    _SAVE_DETAILS_SET + " OR authors IS DISTINCT FROM %(authors)s::text[]"
    " OR sponsor IS DISTINCT FROM %(sponsor)s::text)"
)
_SAVE_DETAILS_BACKFILL = _SAVE_DETAILS_SET + ")"


class StoreError(RuntimeError):
    """A store refusal (identity, migrations) with a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def codes(values: Iterable[str], limit: int = 500) -> list[str]:
    """Error codes as the schema accepts them: lower-case, bounded, unique, in order."""
    out: list[str] = []
    for value in values:
        text = re.sub(r"[^a-z0-9_.:-]", "-", str(value).lower())[:128]
        if _CODE.fullmatch(text) and text not in out:
            out.append(text)
    return out[:limit]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _located(row: Mapping[str, Any], texts: Mapping[tuple, str]) -> bool:
    """Whether the mention's quote, interval and population span are still exactly the stored
    text at the recorded offsets (M7). The title has no `item_text` row of its own."""

    def source(part: str | None, ordinal: int | None) -> str | None:
        if part == "title":
            return row["title"]
        return texts.get((row["item_id"], part, ordinal))

    text = source(row["part"], row["part_ordinal"])
    start, length = row["quote_offset"], row["quote_length"]
    if text is None or text[start : start + length] != row["quote"]:
        return False
    printed = row["interval_as_printed"]
    offset = row["interval_offset"]
    if row["quote"][offset : offset + len(printed)] != printed:
        return False
    span = row["population_span"]
    if span is None:
        return True
    own = source(row["population_part"], row["population_part_ordinal"])
    at = row["population_offset"]
    return own is not None and at is not None and own[at : at + len(span)] == span


@dataclass(frozen=True)
class Stored:
    """The result of one upsert."""

    item_id: uuid.UUID | None
    state: str  # new, changed, tagged, unchanged or a conflict code
    kind: str | None = None
    # RESEARCH-LIVE: this upsert newly marked a stored item retracted or withdrawn.
    flagged: bool = False


def _row(item: Item, digest: bytes) -> dict[str, Any]:
    values = {name: getattr(item, name) for name in _ITEM_COLUMNS if name != "content_sha256"}
    for name in ("study_type", "journal_flags", "status_sources"):
        values[name] = list(values[name])
    values["content_sha256"] = digest
    return values


class Store:
    """The job's view of `phi_research`. `conn` is a psycopg connection in autocommit mode."""

    def __init__(self, conn):
        if not getattr(conn, "autocommit", False):
            raise StoreError("store-connection-not-autocommit")
        self.conn = conn

    def _one(self, sql: str, params: Any = None) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return None if row is None else row[0]

    # ------------------------------------------------------------------ preflight

    def identity(self) -> str | None:
        rows = self.conn.execute("SELECT data_class FROM research.store_identity").fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def check_identity(self, expected: str) -> None:
        found = self.identity()
        if found is None:
            raise StoreError("identity-missing")
        if found != expected:
            raise StoreError("identity-class-mismatch")

    def check_migrations(self, directory: Path = MIGRATIONS) -> None:
        """Every repository migration applied with its checksum, and nothing unknown."""
        expected: dict[int, bytes] = {}
        for path in sorted(Path(directory).glob("*.sql")):
            match = _MIGRATION_FILE.fullmatch(path.name)
            if match is None:
                continue
            data = path.read_bytes().replace(b"\r\n", b"\n")
            expected[int(match.group(1))] = hashlib.sha256(data).digest()
        rows = self.conn.execute(
            "SELECT version, checksum FROM research.schema_migrations ORDER BY version"
        ).fetchall()
        applied = {version: bytes(checksum) for version, checksum in rows}
        if set(applied) - set(expected):
            raise StoreError("migrations-ahead")
        if set(expected) - set(applied):
            raise StoreError("migrations-pending")
        if any(applied[version] != expected[version] for version in expected):
            raise StoreError("migrations-drift")

    def try_lock(self) -> bool:
        return bool(self._one("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK_KEY,)))

    def unlock(self) -> None:
        self.conn.execute("SELECT pg_advisory_unlock(%s)", (RUN_LOCK_KEY,))

    # ------------------------------------------------------------------ register

    def sync_sources(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert or refresh the source register; the owner's `enabled` choice is kept."""
        with self.conn.transaction():
            for row in rows:
                self.conn.execute(
                    "INSERT INTO research.source (source_id, host, terms_url, attribution,"
                    " rights_reviewed_on) VALUES (%(source_id)s, %(host)s, %(terms_url)s,"
                    " %(attribution)s, %(rights_reviewed_on)s) ON CONFLICT (source_id) DO UPDATE"
                    " SET host = EXCLUDED.host, terms_url = EXCLUDED.terms_url,"
                    " attribution = EXCLUDED.attribution,"
                    " rights_reviewed_on = EXCLUDED.rights_reviewed_on",
                    dict(row),
                )

    def enabled_sources(self) -> set[str]:
        rows = self.conn.execute("SELECT source_id FROM research.source WHERE enabled").fetchall()
        return {row[0] for row in rows}

    def sync_topics(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Topics from the repository file; topics no longer in it are disabled, not deleted."""
        keys = [row["topic_key"] for row in rows]
        with self.conn.transaction():
            for row in rows:
                self.conn.execute(
                    "INSERT INTO research.topic (topic_key, label, group_key, origin, enabled,"
                    " query_version) VALUES (%(topic_key)s, %(label)s, %(group_key)s,"
                    " %(origin)s, %(enabled)s, %(query_version)s) ON CONFLICT (topic_key)"
                    " DO UPDATE SET label = EXCLUDED.label, group_key = EXCLUDED.group_key,"
                    " origin = EXCLUDED.origin, enabled = EXCLUDED.enabled,"
                    " query_version = EXCLUDED.query_version",
                    dict(row),
                )
            self.conn.execute(
                "UPDATE research.topic SET enabled = false"
                " WHERE NOT (topic_key = ANY(%s)) AND enabled",
                (keys,),
            )

    # ------------------------------------------------------------------ cursors and runs

    def cursors(self) -> dict[tuple[str, str], date]:
        rows = self.conn.execute(
            "SELECT source_id, topic_key, covered_until FROM research.fetch_cursor"
        ).fetchall()
        return {(source, topic): until for source, topic, until in rows}

    def set_cursor(self, source_id: str, topic_key: str, until: date) -> None:
        """Move a cursor forward only; an older date never replaces a newer one."""
        self.conn.execute(
            "INSERT INTO research.fetch_cursor (source_id, topic_key, covered_until)"
            " VALUES (%s, %s, %s) ON CONFLICT (source_id, topic_key) DO UPDATE"
            " SET covered_until = GREATEST(research.fetch_cursor.covered_until,"
            " EXCLUDED.covered_until)",
            (source_id, topic_key, until),
        )

    def open_run(self, started_at: datetime) -> int:
        return self._one(
            "INSERT INTO research.fetch_run (started_at) VALUES (%s) RETURNING run_id",
            (started_at,),
        )

    def close_run(
        self,
        run_id: int,
        *,
        finished_at: datetime,
        outcome: str,
        counts: Mapping[str, Any],
        error_codes: Iterable[str],
        ctgov_data_timestamp: datetime | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE research.fetch_run SET finished_at = GREATEST(%s, started_at), outcome = %s,"
            " counts = %s, error_codes = %s, ctgov_data_timestamp = %s"
            " WHERE run_id = %s AND finished_at IS NULL",
            (
                finished_at,
                outcome,
                Jsonb(dict(counts)),
                codes(error_codes),
                ctgov_data_timestamp,
                run_id,
            ),
        )

    def save_run_progress(self, run_id: int, live: Mapping[str, Any]) -> None:
        """The open run's live stage and counters (RESEARCH-LIVE), `counts = {"live": ...}`.

        Codes, integers and a timestamp only (`run_progress`). A closed run is never touched,
        and no closed run keeps a live part: `close_run` replaces the whole document (with the
        final counters as `progress`), and `close_stale_runs` moves `live.counts` to `progress`.
        """
        self.conn.execute(
            "UPDATE research.fetch_run SET counts = %s WHERE run_id = %s AND finished_at IS NULL",
            (Jsonb({"live": dict(live)}), run_id),
        )

    def close_stale_runs(self, now: datetime) -> int:
        """Runs left open by a killed process, closed as failed (`interrupted`). Called by the
        holder of the run lock, so no open row can belong to a live command.

        RESEARCH-LIVE: the last live counters (`counts["live"]["counts"]`) are kept as
        `counts["progress"]`, the place a closed run's counters are read from, and the live
        part (stage and time) is dropped; other keys of the document are left as they are.
        """
        cursor = self.conn.execute(
            "UPDATE research.fetch_run SET finished_at = GREATEST(%s, started_at),"
            " outcome = 'failed', error_codes = ARRAY['interrupted'],"
            " counts = CASE WHEN jsonb_typeof(counts -> 'live' -> 'counts') = 'object'"
            " THEN (counts - 'live') || jsonb_build_object('progress', counts -> 'live' -> 'counts')"
            " ELSE counts - 'live' END"
            " WHERE finished_at IS NULL",
            (now,),
        )
        return cursor.rowcount

    def prior_today(self, now: datetime) -> dict[str, int]:
        start, end = spend.day_bounds(now)
        rows = self.conn.execute(
            "SELECT host, count(*) FROM research.outbound_request"
            " WHERE at >= %s AND at < %s GROUP BY host",
            (start, end),
        ).fetchall()
        return {host: int(count) for host, count in rows}

    def record_outbound(self, run_id: int | None, record: RequestRecord) -> None:
        if record.host not in OUTBOUND_HOSTS:
            return
        self.conn.execute(
            "INSERT INTO research.outbound_request (run_id, at, host, path, topic_key,"
            " window_from, window_to, http_status, bytes_in) VALUES (%s, %s, %s, %s, %s, %s,"
            " %s, %s, %s)",
            (
                run_id,
                record.at,
                record.host,
                record.path.partition("?")[0][:512],
                record.topic_key,
                record.window_from,
                record.window_to,
                record.http_status,
                record.bytes_in,
            ),
        )

    def prune_outbound(self, now: datetime) -> int:
        """Retention: outbound request records for 90 days (§3.5)."""
        cursor = self.conn.execute(
            "DELETE FROM research.outbound_request WHERE at < %s", (now - OUTBOUND_RETENTION,)
        )
        return cursor.rowcount

    # ------------------------------------------------------------------ items

    def load_item(self, item_id: uuid.UUID) -> tuple[Item, bytes] | None:
        """The stored item and its stored content hash; topics are left out (they are rows)."""
        row = self.conn.execute(_SELECT_ITEM, {"item_id": item_id}).fetchone()
        if row is None:
            return None
        values = dict(zip(_ITEM_COLUMNS, row, strict=True))
        digest = bytes(values.pop("content_sha256"))
        values.pop("canonical_key")
        values.pop("rights_class")
        for name in ("study_type", "journal_flags", "status_sources"):
            values[name] = tuple(values[name] or ())
        texts = self.conn.execute(
            "SELECT ordinal, part, section_label, body FROM research.item_text"
            " WHERE item_id = %s ORDER BY ordinal",
            (item_id,),
        ).fetchall()
        links = self.conn.execute(
            "SELECT relation, to_key FROM research.item_link WHERE from_item = %s", (item_id,)
        ).fetchall()
        item = Item(
            **values,
            texts=tuple(TextPart(*text) for text in texts),
            links=tuple(Link(relation, key) for relation, key in links),
        )
        return item, digest

    def _matches(self, item: Item) -> list[tuple[uuid.UUID, str]]:
        doi = item.doi if item.kind != "preprint" else None
        return self.conn.execute(
            "SELECT item_id, kind FROM research.item WHERE canonical_key = ANY(%(keys)s)"
            " OR pmid = %(pmid)s OR nct_id = %(nct)s"
            " OR (doi = %(doi)s AND kind = %(kind)s)",
            {
                "keys": sorted(normalise.identifier_keys(item)),
                "pmid": item.pmid,
                "nct": item.nct_id,
                "doi": doi,
                "kind": item.kind,
            },
        ).fetchall()

    def upsert(self, item: Item, run_id: int, now: datetime) -> Stored:
        """Insert a new item or merge into the stored one; one transaction per item."""
        matches = self._matches(item)
        if any(kind != item.kind for _, kind in matches):
            return Stored(None, "identity-kind-conflict")
        if len({item_id for item_id, _ in matches}) > 1:
            return Stored(None, "identity-conflict")
        try:
            with self.conn.transaction():
                if not matches:
                    item_id = uuid.uuid4()
                    self._insert(item_id, item, now)
                    self._tag(item_id, item.topics, run_id)
                    return Stored(item_id, "new", item.kind)
                item_id = matches[0][0]
                loaded = self.load_item(item_id)
                if loaded is None:
                    return Stored(None, "identity-conflict")
                existing, digest = loaded
                merged = normalise.merge(existing, item)
                new_digest = normalise.content_sha256(merged)
                tagged = self._tag(item_id, item.topics, run_id)
                if new_digest == digest:
                    if tagged:
                        self.conn.execute(
                            "UPDATE research.item SET last_seen_at = GREATEST(last_seen_at, %s)"
                            " WHERE item_id = %s",
                            (now, item_id),
                        )
                        return Stored(item_id, "tagged", item.kind)
                    return Stored(item_id, "unchanged", item.kind)
                self._update(item_id, existing, digest, merged, new_digest, now)
                flagged = (
                    merged.status in REMOVED_STATUSES and existing.status not in REMOVED_STATUSES
                )
                return Stored(item_id, "changed", item.kind, flagged)
        except normalise.InvalidItem as error:
            return Stored(None, f"merge:{error.code}")
        except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as error:
            # A record the schema refuses (the transaction was rolled back); the class name
            # only, never the message, which may quote the values.
            return Stored(None, f"db:{type(error).__name__.lower()}")

    def exists(self, item: Item) -> bool:
        """Whether any stored row shares an identifier with the item."""
        return bool(self._matches(item))

    def _insert(self, item_id: uuid.UUID, item: Item, now: datetime) -> None:
        row = _row(item, normalise.content_sha256(item))
        self.conn.execute(_INSERT_ITEM, {**row, "item_id": item_id, "now": now})
        self._write_texts(item_id, item)
        self._write_links(item_id, item.links)

    def _update(
        self,
        item_id: uuid.UUID,
        existing: Item,
        old_digest: bytes,
        merged: Item,
        new_digest: bytes,
        now: datetime,
    ) -> None:
        row = _row(merged, new_digest)
        self.conn.execute(_UPDATE_ITEM, {**row, "item_id": item_id, "now": now})
        text_changed = normalise.text_sha256(existing) != normalise.text_sha256(merged)
        if merged.status in REMOVED_STATUSES:
            # Retracted and withdrawn items keep metadata only (§3.5). Chunks go after their
            # points have left Qdrant (`purge_removed`).
            self.conn.execute("DELETE FROM research.item_text WHERE item_id = %s", (item_id,))
        elif text_changed or not self._has_text(item_id):
            self.conn.execute("DELETE FROM research.item_text WHERE item_id = %s", (item_id,))
            self._write_texts(item_id, merged)
            # New text, new chunks: the chunk pass rebuilds them and the indexer replaces the
            # points (same deterministic IDs; extra old points are deleted as stale).
            self.conn.execute("DELETE FROM research.chunk WHERE item_id = %s", (item_id,))
        self._write_links(item_id, merged.links)
        if not text_changed:
            # Same summarised text: the summary stays valid for the new version (§6.4 caching),
            # so a licence or status update does not cost a second summary.
            self.conn.execute(
                "UPDATE research.ai_summary s SET content_sha256 = %(new)s"
                " WHERE s.item_id = %(item)s AND s.content_sha256 = %(old)s"
                " AND NOT EXISTS (SELECT 1 FROM research.ai_summary t WHERE t.item_id = s.item_id"
                " AND t.content_sha256 = %(new)s AND t.model = s.model"
                " AND t.prompt_version = s.prompt_version)",
                {"new": new_digest, "old": old_digest, "item": item_id},
            )
            if (
                merged.status not in REMOVED_STATUSES
                and merged.population_tag == existing.population_tag
                and merged.kind == existing.kind
            ):
                # The same text for the pre-filter and the model: the interval reading stays
                # valid for the new version, so an enrichment does not cost a second call.
                self._carry_intervals(item_id, old_digest, new_digest)

    def _carry_intervals(self, item_id: uuid.UUID, old: bytes, new: bytes) -> None:
        """Move the item's interval rows from version `old` to `new`, keeping mention IDs (an
        owner's evidence snapshot still finds its mention). Call inside a transaction."""
        params = {"item": item_id, "old": old, "new": new}
        present = self._one(
            "SELECT EXISTS (SELECT 1 FROM research.interval_extraction"
            " WHERE item_id = %(item)s AND content_sha256 = %(new)s)",
            params,
        )
        if not present:
            self.conn.execute(
                "INSERT INTO research.interval_extraction (item_id, content_sha256, basis,"
                " extractor, model, created_at, state, topic_keys, rejection_codes, cost_usd)"
                " SELECT item_id, %(new)s, basis, extractor, model, created_at, state,"
                " topic_keys, rejection_codes, cost_usd FROM research.interval_extraction"
                " WHERE item_id = %(item)s AND content_sha256 = %(old)s",
                params,
            )
            self.conn.execute(
                "UPDATE research.interval_mention SET content_sha256 = %(new)s"
                " WHERE item_id = %(item)s AND content_sha256 = %(old)s",
                params,
            )
        # Mentions of `old` left only when `new` had a reading already; that one wins.
        self.conn.execute(
            "DELETE FROM research.interval_extraction"
            " WHERE item_id = %(item)s AND content_sha256 = %(old)s",
            params,
        )

    def _has_text(self, item_id: uuid.UUID) -> bool:
        return bool(
            self._one(
                "SELECT EXISTS (SELECT 1 FROM research.item_text WHERE item_id = %s)", (item_id,)
            )
        )

    def _write_texts(self, item_id: uuid.UUID, item: Item) -> None:
        if item.status in REMOVED_STATUSES:
            return
        for text in item.texts:
            self.conn.execute(
                "INSERT INTO research.item_text (item_id, ordinal, part, section_label, body)"
                " VALUES (%s, %s, %s, %s, %s)",
                (item_id, text.ordinal, text.part, text.section_label, text.body),
            )

    def _write_links(self, item_id: uuid.UUID, links: Iterable[Link]) -> None:
        for link in links:
            self.conn.execute(
                "INSERT INTO research.item_link (from_item, to_key, relation) VALUES (%s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (item_id, link.to_key, link.relation),
            )

    def _tag(self, item_id: uuid.UUID, topics: Iterable[str], run_id: int) -> int:
        added = 0
        for topic in sorted(topics):
            cursor = self.conn.execute(
                "INSERT INTO research.item_topic (item_id, topic_key, first_run_id)"
                " SELECT %s, topic_key, %s FROM research.topic WHERE topic_key = %s"
                " ON CONFLICT DO NOTHING",
                (item_id, run_id, topic),
            )
            added += cursor.rowcount
        return added

    # ------------------------------------------------------------------ lookups

    def ids_by_doi(self, dois: Iterable[str]) -> dict[str, list[uuid.UUID]]:
        rows = self.conn.execute(
            "SELECT doi, item_id FROM research.item WHERE doi = ANY(%s)", (sorted(set(dois)),)
        ).fetchall()
        found: dict[str, list[uuid.UUID]] = {}
        for doi, item_id in rows:
            found.setdefault(doi, []).append(item_id)
        return found

    def ids_by_pmid(self, pmids: Iterable[int]) -> dict[int, uuid.UUID]:
        rows = self.conn.execute(
            "SELECT pmid, item_id FROM research.item WHERE pmid = ANY(%s)", (sorted(set(pmids)),)
        ).fetchall()
        return {pmid: item_id for pmid, item_id in rows}

    def ids_by_key(self, keys: Iterable[str]) -> dict[str, uuid.UUID]:
        rows = self.conn.execute(
            "SELECT canonical_key, item_id FROM research.item WHERE canonical_key = ANY(%s)",
            (sorted(set(keys)),),
        ).fetchall()
        return dict(rows)

    def trial_ids(self, limit: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT nct_id FROM research.item WHERE kind = 'trial' AND nct_id IS NOT NULL"
            " ORDER BY nct_id LIMIT %s",
            (limit,),
        ).fetchall()
        return [row[0] for row in rows]

    def europepmc_pending(self, since: datetime, limit: int) -> list[int]:
        """Recent PubMed items with no licence or open-access flag yet (enrichment queue)."""
        rows = self.conn.execute(
            "SELECT pmid FROM research.item WHERE pmid IS NOT NULL AND kind = 'article'"
            " AND licence IS NULL AND is_open_access IS NULL AND first_seen_at >= %s"
            " AND status = ANY(%s) ORDER BY first_seen_at DESC, pmid LIMIT %s",
            (since, list(SEARCHABLE_STATUSES), limit),
        ).fetchall()
        return [row[0] for row in rows]

    def openalex_pending(self, since: datetime, limit: int) -> list[str]:
        """Recent DOIs OpenAlex has not answered for yet (no open-access flag)."""
        rows = self.conn.execute(
            "SELECT DISTINCT doi, max(first_seen_at) FROM research.item WHERE doi IS NOT NULL"
            " AND kind <> 'trial' AND is_open_access IS NULL AND first_seen_at >= %s"
            " AND status = ANY(%s) GROUP BY doi ORDER BY 2 DESC, 1 LIMIT %s",
            (since, list(SEARCHABLE_STATUSES), limit),
        ).fetchall()
        return [row[0] for row in rows]

    # RESEARCH-BATCH-2: the enrichment queues walked in a fixed order from a cursor kept in
    # the run record, so a capped run enriches a slice and the next run carries on after it
    # (items an enricher never answers for no longer hold the front of the queue). `ids`
    # restricts a queue to the given identifiers (this run's new papers).

    def europepmc_queue(
        self, since: datetime, limit: int, *, after: int | None = None, ids=None
    ) -> list[int]:
        rows = self.conn.execute(
            "SELECT pmid FROM research.item WHERE pmid IS NOT NULL AND kind = 'article'"
            " AND licence IS NULL AND is_open_access IS NULL AND first_seen_at >= %(since)s"
            " AND status = ANY(%(statuses)s)"
            " AND (%(after)s::bigint IS NULL OR pmid > %(after)s::bigint)"
            " AND (%(ids)s::bigint[] IS NULL OR pmid = ANY(%(ids)s::bigint[]))"
            " ORDER BY pmid LIMIT %(limit)s",
            {"since": since, "statuses": list(SEARCHABLE_STATUSES), "after": after,
             "ids": None if ids is None else list(ids), "limit": limit},
        ).fetchall()  # fmt: skip
        return [row[0] for row in rows]

    def openalex_queue(
        self, since: datetime, limit: int, *, after: str | None = None, ids=None
    ) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT doi FROM research.item WHERE doi IS NOT NULL AND kind <> 'trial'"
            " AND is_open_access IS NULL AND first_seen_at >= %(since)s"
            " AND status = ANY(%(statuses)s)"
            " AND (%(after)s::text IS NULL OR doi > %(after)s::text)"
            " AND (%(ids)s::text[] IS NULL OR doi = ANY(%(ids)s::text[]))"
            " ORDER BY doi LIMIT %(limit)s",
            {"since": since, "statuses": list(SEARCHABLE_STATUSES), "after": after,
             "ids": None if ids is None else list(ids), "limit": limit},
        ).fetchall()  # fmt: skip
        return [row[0] for row in rows]

    def trial_queue(self, limit: int, *, after: str | None = None) -> list[str]:
        rows = self.conn.execute(
            "SELECT nct_id FROM research.item WHERE kind = 'trial' AND nct_id IS NOT NULL"
            " AND (%(after)s::text IS NULL OR nct_id > %(after)s::text)"
            " ORDER BY nct_id LIMIT %(limit)s",
            {"after": after, "limit": limit},
        ).fetchall()
        return [row[0] for row in rows]

    def enrich_cursors(self) -> dict[str, Any]:
        """The enrichment cursors the newest closed run recorded (`counts["enrich_cursor"]`)."""
        row = self.conn.execute(
            "SELECT counts -> 'enrich_cursor' FROM research.fetch_run"
            " WHERE finished_at IS NOT NULL AND counts ? 'enrich_cursor'"
            " ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        return dict(row[0]) if row is not None and isinstance(row[0], dict) else {}

    # RESEARCH-LIBRARY-DETAILS (0009): authors, sponsors and who checked a licence.

    def save_details(
        self,
        item_id: uuid.UUID,
        authors: Sequence[str],
        sponsor: str | None,
        now: datetime,
        *,
        backfill: bool = False,
    ) -> bool:
        """The record the source returned: its authors and sponsor, `details_at`, and the state
        `found` (names or a sponsor) or `none_listed`. True when written.

        A download writes only when something differs or the paper was never read, so seeing
        it again costs no write. A `backfill` answer fills papers never read only (so it can
        never replace what a paper's own source gave) and counts one try.
        """
        params = {
            "authors": list(authors), "sponsor": sponsor, "now": now, "item": item_id,
            "state": "found" if authors or sponsor else "none_listed",
            "tried": 1 if backfill else 0,
        }  # fmt: skip
        cursor = self.conn.execute(_SAVE_DETAILS_BACKFILL if backfill else _SAVE_DETAILS, params)
        return cursor.rowcount > 0

    def details_not_found(self, item_id: uuid.UUID) -> bool:
        """The backfill asked and the source did not return the record (or could not be asked
        for it): `not_found`, one more try. `details_at` stays NULL, so it is asked again on a
        later run until DETAILS_MAX_TRIES. A paper already read is left alone."""
        cursor = self.conn.execute(
            "UPDATE research.item SET details_state = 'not_found',"
            " details_tries = LEAST(details_tries + 1, 100)"
            " WHERE item_id = %s AND details_at IS NULL",
            (item_id,),
        )
        return cursor.rowcount > 0

    def mark_enriched(self, item_ids: Iterable[uuid.UUID], source: str, now: datetime) -> int:
        """Record that `source` (europepmc or openalex) answered the licence and open-access
        check for these items, and when."""
        ids = sorted(set(item_ids))
        if not ids:
            return 0
        cursor = self.conn.execute(
            "UPDATE research.item SET licence_checked_at = %(now)s,"
            " licence_checked_by = ARRAY(SELECT DISTINCT s FROM unnest(licence_checked_by"
            " || ARRAY[%(source)s::text]) AS u(s) ORDER BY s)"
            " WHERE item_id = ANY(%(ids)s)",
            {"now": now, "source": source, "ids": ids},
        )
        return cursor.rowcount

    def details_queue(self, group: str, limit: int, *, after: Any = None) -> list[Any]:
        """Identifiers of papers whose authors or sponsor were never read (`details_at` NULL),
        in a fixed order from `after`: `pubmed` PMIDs, `openalex` DOIs of papers with no PMID,
        `ctgov` NCT numbers."""
        if group not in DETAIL_GROUPS:
            raise StoreError("details-group-invalid")
        rows = self.conn.execute(
            _DETAIL_QUEUES[group],
            {"after": after, "limit": limit, "tries": DETAILS_MAX_TRIES,
             "removed": list(REMOVED_STATUSES)},
        ).fetchall()  # fmt: skip
        return [row[0] for row in rows]

    def details_pending(self) -> int:
        """Papers still in a details queue (any source)."""
        return int(self._one(
            sql.SQL("SELECT count(*) FROM research.item i WHERE ") + _DETAIL_WAITING,
            {"tries": DETAILS_MAX_TRIES, "removed": list(REMOVED_STATUSES)},
        ))  # fmt: skip

    def details_cursors(self) -> dict[str, Any]:
        """Where each details queue continues (`counts["details_cursor"]` of the newest closed
        run that has one)."""
        row = self.conn.execute(
            "SELECT counts -> 'details_cursor' FROM research.fetch_run"
            " WHERE finished_at IS NOT NULL AND counts ? 'details_cursor'"
            " ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        return dict(row[0]) if row is not None and isinstance(row[0], dict) else {}

    def ids_by_nct(self, nct_ids: Iterable[str]) -> dict[str, uuid.UUID]:
        rows = self.conn.execute(
            "SELECT nct_id, item_id FROM research.item WHERE nct_id = ANY(%s)",
            (sorted(set(nct_ids)),),
        ).fetchall()
        return dict(rows)

    def unlinked_preprints(self, limit: int = 2000) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """(preprint, article) pairs where the article is stored but the two are not linked."""
        rows = self.conn.execute(
            "SELECT p.item_id, a.item_id FROM research.item p JOIN research.item a"
            " ON a.kind = 'article' AND p.published_version_key = 'doi:' || a.doi"
            " WHERE p.kind = 'preprint' AND NOT EXISTS (SELECT 1 FROM research.item_link l"
            " WHERE l.from_item = a.item_id AND l.relation = 'preprint_of'"
            " AND l.to_key = p.canonical_key) ORDER BY p.item_id LIMIT %s",
            (limit,),
        ).fetchall()
        return [(preprint, article) for preprint, article in rows]

    # ------------------------------------------------------------------ chunks

    def items_to_chunk(self, limit: int, skip: Sequence[uuid.UUID] = ()) -> list[uuid.UUID]:
        """Searchable items without chunks of the current version (`skip`: failed this run).

        Items the owner hid are left out, so they never return to the index while hidden.
        """
        rows = self.conn.execute(
            "SELECT i.item_id FROM research.item i WHERE i.status = ANY(%s)"
            " AND NOT EXISTS (SELECT 1 FROM research.chunk c WHERE c.item_id = i.item_id"
            " AND c.chunking_version = %s) AND NOT (i.item_id = ANY(%s))"
            " AND NOT EXISTS (SELECT 1 FROM research.owner_mark m WHERE m.item_id = i.item_id"
            " AND m.mark = 'hidden')"
            " ORDER BY i.first_seen_at DESC, i.item_id LIMIT %s",
            (list(SEARCHABLE_STATUSES), chunking.CHUNKING_VERSION, list(skip), limit),
        ).fetchall()
        return [row[0] for row in rows]

    def replace_chunks(
        self, item_id: uuid.UUID, chunks: Sequence[chunking.Chunk], now: datetime | None = None
    ) -> None:
        """The item's chunks of the current version, and `item.chunked_at` (0009)."""
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE research.item SET chunked_at = COALESCE(%s, now()) WHERE item_id = %s",
                (now, item_id),
            )
            self.conn.execute(
                "DELETE FROM research.chunk WHERE item_id = %s AND chunking_version = %s",
                (item_id, chunking.CHUNKING_VERSION),
            )
            for chunk in chunks:
                self.conn.execute(
                    "INSERT INTO research.chunk (chunk_id, item_id, ordinal, locator, body,"
                    " language, token_count, body_sha256, chunking_version)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        chunking.chunk_id(item_id, chunk.ordinal, chunk.chunking_version),
                        item_id,
                        chunk.ordinal,
                        chunk.locator,
                        chunk.body,
                        chunk.language,
                        chunk.token_count,
                        chunk.body_sha256,
                        chunk.chunking_version,
                    ),
                )

    def pending_chunks(self) -> int:
        return int(
            self._one(
                "SELECT count(*) FROM research.chunk c JOIN research.item i USING (item_id)"
                " WHERE i.status = ANY(%s) AND c.indexed_build IS NULL",
                (list(SEARCHABLE_STATUSES),),
            )
        )

    def purge_removed(self) -> dict[str, int]:
        """Text, chunks and AI summaries of retracted and withdrawn items (§3.5).

        Chunks are deleted only once none of the item's points is left in Qdrant (the indexer
        clears `indexed_build` after deleting them), so a point can never outlive its chunk row.
        """
        removed = list(REMOVED_STATUSES)
        with self.conn.transaction():
            chunks = self.conn.execute(
                "DELETE FROM research.chunk c USING research.item i WHERE c.item_id = i.item_id"
                " AND i.status = ANY(%(removed)s) AND NOT EXISTS (SELECT 1 FROM research.chunk"
                " k WHERE k.item_id = i.item_id AND k.indexed_build IS NOT NULL)",
                {"removed": removed},
            ).rowcount
            texts = self.conn.execute(
                "DELETE FROM research.item_text t USING research.item i"
                " WHERE t.item_id = i.item_id AND i.status = ANY(%(removed)s)",
                {"removed": removed},
            ).rowcount
            summaries = self.conn.execute(
                "DELETE FROM research.ai_summary s USING research.item i"
                " WHERE s.item_id = i.item_id AND i.status = ANY(%(removed)s)",
                {"removed": removed},
            ).rowcount
            # Interval readings and their mentions leave with the text (§5.5, §5.10); a
            # `no_cue` row stays, so the item is not read again.
            intervals = self.conn.execute(
                "DELETE FROM research.interval_extraction e USING research.item i"
                " WHERE e.item_id = i.item_id AND i.status = ANY(%(removed)s)"
                " AND e.state <> 'no_cue'",
                {"removed": removed},
            ).rowcount
        return {
            "chunks": chunks,
            "texts": texts,
            "summaries": summaries,
            "interval_extractions": intervals,
        }

    # ------------------------------------------------------------------ owner-hidden items

    def hidden_indexed(self) -> dict[str, list[uuid.UUID]]:
        """Hidden items that still have points, by the Qdrant build their chunks went to."""
        rows = self.conn.execute(
            "SELECT DISTINCT c.indexed_build, c.item_id FROM research.chunk c"
            " JOIN research.owner_mark m ON m.item_id = c.item_id"
            " WHERE m.mark = 'hidden' AND c.indexed_build IS NOT NULL"
            " ORDER BY c.indexed_build, c.item_id"
        ).fetchall()
        found: dict[str, list[uuid.UUID]] = {}
        for build, item_id in rows:
            found.setdefault(build, []).append(item_id)
        return found

    def clear_indexed(self, build: str, item_ids: Sequence[uuid.UUID]) -> None:
        """After their points left `build`: the chunks no longer count as written there."""
        self.conn.execute(
            "UPDATE research.chunk SET indexed_build = NULL, vectorised_at = NULL,"
            " vector_origin = NULL WHERE indexed_build = %s AND item_id = ANY(%s)",
            (build, list(item_ids)),
        )

    def purge_hidden_chunks(self) -> int:
        """Chunks of hidden items whose points are all gone (§3.5). Text and summaries stay,
        so unhiding brings the item back at the next run without fetching or paying again."""
        cursor = self.conn.execute(
            "DELETE FROM research.chunk c USING research.owner_mark m"
            " WHERE c.item_id = m.item_id AND m.mark = 'hidden'"
            " AND NOT EXISTS (SELECT 1 FROM research.chunk k WHERE k.item_id = c.item_id"
            " AND k.indexed_build IS NOT NULL)"
        )
        return cursor.rowcount

    # ------------------------------------------------------------------ retention

    def prune_run_records(self) -> dict[str, int]:
        """`model_request`, `fetch_run` and `index_run` older than two years (§3.5).

        The job has no DELETE right on these tables; migration 0005 gives it one function that
        deletes only rows older than two years by the server's clock.
        """
        row = self.conn.execute(
            "SELECT model_requests, fetch_runs, index_runs FROM research.prune_run_records()"
        ).fetchone()
        return {"model_requests": int(row[0]), "fetch_runs": int(row[1]), "index_runs": int(row[2])}

    # ------------------------------------------------------------------ AI summaries

    def summary_count(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, count(*) FROM research.ai_summary GROUP BY state ORDER BY state"
        ).fetchall()
        return {state: int(count) for state, count in rows}

    def purge_ai(self) -> int:
        """Every stored AI summary (ADR-016 rollback, `research_daily purge-ai`).

        The spend ledger (`model_request`) is the record of what was sent and paid; it stays.
        """
        return self.conn.execute("DELETE FROM research.ai_summary").rowcount

    def summary_queue(
        self,
        limit: int,
        *,
        model: str | None = None,
        prompt_version: str | None = None,
        rejected_only: bool = False,
        offset_after: Sequence[uuid.UUID] = (),
    ) -> list[uuid.UUID]:
        """Items waiting for a summary of their current version, newest first.

        Without a model and prompt version (the daily run), any summary of the current version
        counts as done, so a new prompt or model re-summarises only through `resummarise`.
        """
        if (model is None) != (prompt_version is None):
            raise StoreError("queue-arguments-invalid")
        query, params = self._queue_sql(model, prompt_version, rejected_only)
        params.update({"limit": limit, "skip": list(offset_after)})
        statement = (
            sql.SQL("SELECT i.item_id ")
            + query
            + sql.SQL(
                " AND NOT (i.item_id = ANY(%(skip)s))"
                " ORDER BY i.first_seen_at DESC, i.item_id LIMIT %(limit)s"
            )
        )
        rows = self.conn.execute(statement, params).fetchall()
        return [row[0] for row in rows]

    def queue_length(self, *, model: str | None = None, prompt_version: str | None = None) -> int:
        query, params = self._queue_sql(model, prompt_version, False)
        return int(self._one(sql.SQL("SELECT count(*) ") + query, params))

    @staticmethod
    def _queue_sql(
        model: str | None, prompt_version: str | None, rejected_only: bool
    ) -> tuple[sql.Composable, dict[str, Any]]:
        query = _QUEUE_FROM + (_QUEUE_NOT_DONE_ANY if model is None else _QUEUE_NOT_DONE_MODEL)
        if rejected_only:
            query = query + _QUEUE_REJECTED
        return query, {
            "kinds": list(SUMMARISED_KINDS),
            "statuses": list(SEARCHABLE_STATUSES),
            "model": model,
            "prompt": prompt_version,
        }

    def save_summary(self, row: Mapping[str, Any]) -> bool:
        """Insert one `research.ai_summary` row; a rejected row never keeps model text."""
        values = dict(row)
        if values.get("state") != "passed":
            for name in _SUMMARY_TEXT:
                values[name] = None
            values["design_disagrees_with_index"] = False
        if isinstance(values.get("limitations"), str):
            values["limitations"] = Jsonb(json.loads(values["limitations"]))
        elif values.get("limitations") is not None:
            values["limitations"] = Jsonb(list(values["limitations"]))
        cursor = self.conn.execute(
            _INSERT_SUMMARY, {name: values.get(name) for name in _SUMMARY_COLUMNS}
        )
        return cursor.rowcount == 1

    # ------------------------------------------------------------------ literature intervals

    @staticmethod
    def _interval_queue_sql(
        scope: str,
        since: datetime | None,
        extractor: str | None,
        model: str | None,
        prefilter: str | None,
    ) -> tuple[sql.Composable, dict[str, Any]]:
        """`new`: not read, seen in a source since `since` (the daily step 10b); `backfill`: not
        read; `reextract`: not read by this prompt and model, nor `no_cue` by this pre-filter."""
        if scope not in INTERVAL_SCOPES or (scope == "new") != (since is not None):
            raise StoreError("queue-arguments-invalid")
        if scope == "reextract" and None in (extractor, model, prefilter):
            raise StoreError("queue-arguments-invalid")
        query = _INTERVAL_QUEUE_FROM + (
            _INTERVAL_NOT_DONE_VERSION if scope == "reextract" else _INTERVAL_NOT_DONE_ANY
        )
        if scope == "new":
            query = query + _INTERVAL_RECENT
        params = {
            "basis": INTERVAL_BASIS,
            "since": since,
            "extractor": extractor,
            "model": model,
            "prefilter": prefilter,
        }
        return query, params

    def interval_queue(
        self,
        limit: int,
        *,
        scope: str,
        since: datetime | None = None,
        extractor: str | None = None,
        model: str | None = None,
        prefilter: str | None = None,
        after: tuple[uuid.UUID, datetime] | None = None,
    ) -> list[tuple[uuid.UUID, datetime]]:
        """(item_id, first_seen_at) of queued items, newest first. `after` is the last pair of
        the previous page (keyset), so one walk sees every item once even when nothing is
        written for it (a dry run, an input refusal, an item still in flight)."""
        query, params = self._interval_queue_sql(scope, since, extractor, model, prefilter)
        if after is not None:
            query = query + _INTERVAL_AFTER
            params.update({"after_id": after[0], "after_at": after[1]})
        params["limit"] = limit
        statement = (
            sql.SQL("SELECT i.item_id, i.first_seen_at ")
            + query
            + sql.SQL(" ORDER BY i.first_seen_at DESC, i.item_id DESC LIMIT %(limit)s")
        )
        return [(row[0], row[1]) for row in self.conn.execute(statement, params).fetchall()]

    def interval_queue_length(
        self,
        *,
        scope: str,
        since: datetime | None = None,
        extractor: str | None = None,
        model: str | None = None,
        prefilter: str | None = None,
    ) -> int:
        query, params = self._interval_queue_sql(scope, since, extractor, model, prefilter)
        return int(self._one(sql.SQL("SELECT count(*) ") + query, params))

    def item_exam_topics(self, item_id: uuid.UUID) -> list[str]:
        """The item's enabled exam topics, the ones a reading lists (§5.3)."""
        rows = self.conn.execute(
            "SELECT t.topic_key FROM research.item_topic t JOIN research.topic p"
            " ON p.topic_key = t.topic_key WHERE t.item_id = %s AND p.enabled"
            " AND starts_with(t.topic_key, 'exam:') ORDER BY t.topic_key",
            (item_id,),
        ).fetchall()
        return [row[0] for row in rows]

    def summary_design(self, item_id: uuid.UUID, content_sha256: bytes) -> str | None:
        """The design of a passed summary of this version, if any (A-7 laboratory or animal)."""
        return self._one(
            "SELECT design FROM research.ai_summary WHERE item_id = %s AND content_sha256 = %s"
            " AND state = 'passed' AND design IS NOT NULL ORDER BY created_at DESC LIMIT 1",
            (item_id, content_sha256),
        )

    def save_interval_extraction(
        self, extraction: Mapping[str, Any], mentions: Sequence[Mapping[str, Any]] = ()
    ) -> None:
        """Store one reading and replace every older reading of the item, in one transaction
        (§5.5: one reading per item). StoreError with a fixed code when refused.

        Checked here, as no CHECK can: mentions only for a `passed` reading (and at least one);
        each mention belongs to the reading and names one of its topics; at most 5 per topic
        and 12 in all; no two share topic, quote and interval.
        """
        row = dict(extraction)
        if set(row) != set(_INTERVAL_EXTRACTION_COLUMNS) or row["state"] not in _INTERVAL_STATES:
            raise StoreError("interval-record-invalid")
        mention_rows = [dict(mention) for mention in mentions]
        if (row["state"] == "passed") != bool(mention_rows):
            raise StoreError("interval-mentions-inconsistent")
        topics = set(row["topic_keys"])
        per_topic: Counter = Counter()
        seen: set[tuple[str, str, str]] = set()
        for mention in mention_rows:
            if set(mention) != set(_INTERVAL_MENTION_COLUMNS):
                raise StoreError("interval-record-invalid")
            if any(mention[name] != row[name] for name in _INTERVAL_KEY):
                raise StoreError("interval-mentions-inconsistent")
            if mention["topic_key"] not in topics:
                raise StoreError("interval-mention-topic")
            per_topic[mention["topic_key"]] += 1
            key = (mention["topic_key"], mention["quote"], mention["interval_as_printed"])
            if key in seen:
                raise StoreError("interval-mention-duplicate")
            seen.add(key)
        if len(mention_rows) > _INTERVAL_MAX_MENTIONS or any(
            count > _INTERVAL_MAX_PER_TOPIC for count in per_topic.values()
        ):
            raise StoreError("interval-mentions-too-many")
        row["topic_keys"] = list(row["topic_keys"])
        row["rejection_codes"] = list(row["rejection_codes"])
        try:
            with self.conn.transaction():
                self.conn.execute(
                    "DELETE FROM research.interval_extraction WHERE item_id = %s",
                    (row["item_id"],),
                )
                self.conn.execute(_INSERT_INTERVAL_EXTRACTION, row)
                for mention in mention_rows:
                    self.conn.execute(_INSERT_INTERVAL_MENTION, mention)
        except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as error:
            # The class name only: the message may quote the values.
            raise StoreError(f"db:{type(error).__name__.lower()}") from None

    def purge_intervals(self) -> dict[str, int]:
        """Every interval reading and mention (`research_daily purge-intervals`, §12). The spend
        ledger stays, and so do the owner's evidence snapshots (they live in phi_local)."""
        with self.conn.transaction():
            mentions = int(self._one("SELECT count(*) FROM research.interval_mention"))
            extractions = self.conn.execute("DELETE FROM research.interval_extraction").rowcount
        return {"extractions": extractions, "mentions": mentions}

    def interval_status(self, *, since: datetime) -> dict[str, Any]:
        """Counts only (§12): readings by state, rejection codes, mentions, queues."""
        states = self.conn.execute(
            "SELECT state, count(*) FROM research.interval_extraction GROUP BY state ORDER BY state"
        ).fetchall()
        rejection = self.conn.execute(
            "SELECT code, count(*) FROM research.interval_extraction, unnest(rejection_codes)"
            " AS code GROUP BY code ORDER BY count(*) DESC, code LIMIT 20"
        ).fetchall()
        unparsed = self._one(
            "SELECT count(*) FROM research.interval_extraction"
            " WHERE 'interval-unparsed' = ANY(rejection_codes)"
        )
        mentions = self._one("SELECT count(*) FROM research.interval_mention")
        return {
            "extractions": {state: int(count) for state, count in states},
            "rejection_codes": {code: int(count) for code, count in rejection},
            "interval_unparsed": int(unparsed),
            "mentions": int(mentions),
            "queue": {
                "new": self.interval_queue_length(scope="new", since=since),
                "backfill": self.interval_queue_length(scope="backfill"),
            },
        }

    # ---- reading, for the dashboard (EXAMS-09, as phi_research_ui)

    def _located_mentions(self, statement: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        rows = [
            dict(zip(_LISTED_FIELDS, row, strict=True))
            for row in self.conn.execute(
                statement,
                {"statuses": list(SEARCHABLE_STATUSES), "kinds": list(SUMMARISED_KINDS), **params},
            ).fetchall()
        ]
        if not rows:
            return []
        texts = {
            (item_id, part, ordinal): body
            for item_id, part, ordinal, body in self.conn.execute(
                "SELECT item_id, part, ordinal, body FROM research.item_text"
                " WHERE item_id = ANY(%s)",
                (sorted({row["item_id"] for row in rows}),),
            ).fetchall()
        }
        return [row for row in rows if _located(row, texts)]

    def interval_mentions(
        self, topic_key: str, *, limit: int = MAX_LISTED_MENTIONS
    ) -> list[dict[str, Any]]:
        """One topic's listable mentions (§5.6, section 8), each with its item's citation fields.

        Depends only on the topic key. Retracted, withdrawn, hidden, trial and animal items are
        left out. `quote`, `interval_as_printed` and `population_span` equal the spans located
        again in the stored text (`research.item_text`, or the title) at the recorded offsets; a
        mention whose spans no longer match is left out (M7). `interval_offset` is the interval's
        position within `quote`.

        Ordered preprints last, then newest publication date, item and ordinal, which keeps the
        cut at `limit` stable. The page's own order (peer review, "Not curated", indexed
        publication type, date; A-6, M7) is applied by the route over this list.
        """
        if not isinstance(topic_key, str) or not topic_key.startswith("exam:"):
            return []
        limit = max(1, min(int(limit), MAX_LISTED_MENTIONS))
        statement = (
            _LISTED_MENTION + " AND m.topic_key = %(topic)s ORDER BY (i.kind = 'preprint'),"
            " i.published_date DESC NULLS LAST, m.item_id, m.ordinal LIMIT %(limit)s"
        )
        return self._located_mentions(statement, {"topic": topic_key, "limit": limit})

    def interval_items_indexed(self, topic_key: str) -> int:
        """N of the empty state: library items tagged with the topic (no owner data)."""
        return int(
            self._one(
                "SELECT count(*) FROM research.item_topic t JOIN research.item i"
                " ON i.item_id = t.item_id WHERE t.topic_key = %s AND i.status = ANY(%s)"
                " AND i.kind = ANY(%s)",
                (topic_key, list(SEARCHABLE_STATUSES), list(SUMMARISED_KINDS)),
            )
        )

    def mention_snapshot(self, mention_id: uuid.UUID | str) -> dict[str, Any] | None:
        """The exam-plan evidence snapshot of one listable mention (§6.1), or None.

        Keys are exactly `personal_clinical.EVIDENCE_FIELDS`; text is read back from the stored
        source (M7), never from the browser. Title and journal are shortened to the snapshot's
        limits with a final ellipsis; at most 16 indexed publication types are kept.
        """
        try:
            wanted = uuid.UUID(str(mention_id))
        except ValueError:
            return None
        found = self._located_mentions(
            _LISTED_MENTION + " AND m.mention_id = %(id)s", {"id": wanted}
        )
        if not found:
            return None
        row = found[0]
        published = row["published_date"]
        return {
            "mention_id": str(row["mention_id"]),
            "canonical_key": row["canonical_key"],
            "title": _clip(row["title"], _SNAPSHOT_TITLE),
            "journal": None if row["journal"] is None else _clip(row["journal"], _SNAPSHOT_JOURNAL),
            "year": None if published is None else published.year,
            "study_type": [
                _clip(kind, _SNAPSHOT_TYPE)
                for kind in list(row["study_type"] or ())[:_SNAPSHOT_TYPES]
            ],
            "is_preprint": row["kind"] == "preprint",
            "quote": row["quote"],
            "interval_as_printed": row["interval_as_printed"],
            "every_low": row["every_low"],
            "every_high": row["every_high"],
            "unit": row["unit"],
            "population": row["population"],
            "population_span": row["population_span"],
            "basis": row["basis"],
            "model": row["model"],
            "extractor": row["extractor"],
            "extracted_at": row["extracted_at"].isoformat(),
        }

    # ------------------------------------------------------------------ spend ledger import

    def import_ledger(self, records: Sequence[spend.ModelRequestRecord]) -> int:
        """Copy JSONL ledger rows (RESEARCH-08/09 commands) into `model_request`, once each.

        A row counts as present when a stored row has every column equal; equal rows in the
        file are copied as many times as they occur. Rerunning copies nothing new.
        """
        wanted = Counter(_ledger_key(record) for record in records)
        by_key = {_ledger_key(record): record for record in records}
        inserted = 0
        with self.conn.transaction():
            for key, count in sorted(wanted.items(), key=lambda pair: str(pair[0])):
                record = by_key[key]
                row = record.as_row()
                present = int(
                    self._one(
                        "SELECT count(*) FROM research.model_request WHERE at = %(at)s"
                        " AND feature = %(feature)s AND model = %(model)s"
                        " AND provider IS NOT DISTINCT FROM %(provider)s"
                        " AND prompt_tokens IS NOT DISTINCT FROM %(prompt_tokens)s"
                        " AND completion_tokens IS NOT DISTINCT FROM %(completion_tokens)s"
                        " AND cached_tokens IS NOT DISTINCT FROM %(cached_tokens)s"
                        " AND cost_usd = %(cost_usd)s AND item_count = %(item_count)s"
                        " AND item_ids = %(item_ids)s::uuid[]"
                        " AND includes_owner_question = %(includes_owner_question)s"
                        " AND question_chars IS NOT DISTINCT FROM %(question_chars)s"
                        " AND http_status IS NOT DISTINCT FROM %(http_status)s"
                        " AND outcome = %(outcome)s",
                        row,
                    )
                )
                for _ in range(max(count - present, 0)):
                    self.conn.execute(spend.INSERT_SQL, row)
                    inserted += 1
        return inserted

    # ------------------------------------------------------------------ status

    def status(self, now: datetime) -> dict[str, Any]:
        """Counts and ages only: never a title, abstract, identifier or summary text."""
        runs = self.conn.execute(
            "SELECT run_id, started_at, finished_at, outcome, cardinality(error_codes)"
            " FROM research.fetch_run ORDER BY run_id DESC LIMIT 5"
        ).fetchall()
        consecutive = 0
        for _, _, _, outcome, _ in runs:
            if outcome == "done":
                break
            consecutive += 1
        cursor_rows = self.conn.execute(
            "SELECT source_id, count(*), min(covered_until), max(covered_until)"
            " FROM research.fetch_cursor GROUP BY source_id ORDER BY source_id"
        ).fetchall()
        today = now.astimezone(UTC).date()
        items = self.conn.execute(
            "SELECT kind, status, count(*) FROM research.item GROUP BY kind, status"
            " ORDER BY kind, status"
        ).fetchall()
        chunks = self.conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE indexed_build IS NULL) FROM research.chunk"
        ).fetchone()
        index = self.conn.execute(
            "SELECT build, mode, outcome, finished_at FROM research.index_run"
            " ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        hosts = self.conn.execute(
            "SELECT host, count(*) FROM research.outbound_request WHERE at >= %s"
            " GROUP BY host ORDER BY host",
            (now - timedelta(days=30),),
        ).fetchall()
        summaries = self.conn.execute(
            "SELECT state, count(*) FROM research.ai_summary GROUP BY state ORDER BY state"
        ).fetchall()
        rejection = self.conn.execute(
            "SELECT code, count(*) FROM research.ai_summary, unnest(rejection_codes) AS code"
            " GROUP BY code ORDER BY count(*) DESC, code LIMIT 20"
        ).fetchall()

        def age(moment: datetime | None) -> float | None:
            if moment is None:
                return None
            return round((now - moment).total_seconds() / 3600, 1)

        return {
            "runs": [
                {
                    "run_id": run_id,
                    "age_hours": age(started),
                    "minutes": None
                    if finished is None
                    else round((finished - started).total_seconds() / 60, 1),
                    "outcome": outcome,
                    "error_count": errors,
                }
                for run_id, started, finished, outcome, errors in runs
            ],
            "consecutive_not_done": consecutive,
            "cursors": {
                source: {
                    "pairs": int(count),
                    "oldest_days": (today - oldest).days,
                    "newest_days": (today - newest).days,
                }
                for source, count, oldest, newest in cursor_rows
            },
            "items": {f"{kind}:{status}": int(count) for kind, status, count in items},
            "chunks": {"total": int(chunks[0]), "unindexed": int(chunks[1])},
            "index": None
            if index is None
            else {
                "build": index[0],
                "mode": index[1],
                "outcome": index[2],
                "age_hours": age(index[3]),
            },
            "outbound_requests_30d": {host: int(count) for host, count in hosts},
            "summaries": {state: int(count) for state, count in summaries},
            "rejection_codes": {code: int(count) for code, count in rejection},
            "summary_queue": self.queue_length(),
        }


def _ledger_key(record: spend.ModelRequestRecord) -> str:
    return json.dumps(record.to_json(), sort_keys=True, separators=(",", ":"))


class BorrowedConnection:
    """A long-lived autocommit connection handed out as a context manager that does not close.

    `spend.PostgresLedger` and the outbound recorder open `with connect() as conn` for every
    call; this keeps one connection for the run instead of one per model request.
    """

    def __init__(self, conn):
        if not getattr(conn, "autocommit", False):
            raise StoreError("store-connection-not-autocommit")
        self.conn = conn

    def __call__(self) -> "BorrowedConnection":
        return self

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc: object) -> None:
        return None
