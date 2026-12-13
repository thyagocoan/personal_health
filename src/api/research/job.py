"""The daily research job (RESEARCH_LAYER §3, §5, §6.4, §6.6; ADR-016 decisions 2, 3 and 6).

A deterministic job, not an agent. Every outbound literature request is built from the
repository topic file, a fixed scope and a date window, or carries identifiers the services
themselves returned (§2.2). The job never reads `phi_local`, the private profile or anything
owner-specific; summaries are written for every new in-scope paper, so the model provider
learns nothing about what the owner reads.

Steps of `run` (§3.2):

1. Preflight: topic file, database identity and migrations, run lock, model file hashes,
   Qdrant separation, the JSONL spend ledger import, the OpenRouter price and ZDR refresh.
2. PubMed per topic, ClinicalTrials.gov per topic and the refresh of known trials, the
   medRxiv and bioRxiv whole feeds matched locally, corrections (PubMed notices and Crossref,
   topic-free), enrichment by identifier (Europe PMC, OpenAlex, Crossref `updated-by`), and the
   links between preprints and their journal versions.
3. Removal of the chunks and Qdrant points of items the owner hid (§3.5, RESEARCH-11b; their
   text and summaries stay so unhiding needs no fetch or spend), chunking, the incremental
   Qdrant index (local model; hosted bulk only behind the parity gate), and removal of
   retracted and withdrawn items' text, chunks and summaries.
4. AI summaries of the queue within the spend caps (§6.4). Hidden items are not queued. What
   is left stays queued.
4b. (Step 10b, PANEL_EXAM_PLANNING §5.1) Literature intervals, only when `ai.intervals.enabled`:
   every exam-tagged item new or changed in the last 30 days and not read yet goes through the
   local pre-filter (`interval_extract.prefilter`, no egress; trial records, animal or
   laboratory studies and retracted or withdrawn items are recorded as `no_cue`, A-7), and
   only items with an interval cue are sent, within what the summaries left of the caps and the
   interval sub-cap. The queue depends only on public text, never on the owner's tests (EX-T1).
5. Retention (outbound requests 90 days; model requests and run records two years) and the
   run record, which keeps the job key's `limit_remaining` for the dashboard status card.

Other commands: `status` and `verify` (§8, read-only checks), `purge-ai` (ADR-016 rollback:
delete every stored AI summary), `intervals` (step 4b on its own: the daily queue, `backfill`,
`reextract` or `dry_run`) and `purge-intervals` (delete every interval reading).

SIGINT during the interval step (the platform's cancel, CONTAINER_PLATFORM §4.5) lets the
requests in flight finish, so each is recorded in `model_request` and its reading stored, then
sends and writes nothing more and ends the command with exit 2 (`interrupted`).

Cursors move only after a source and topic window succeeded, so an interrupted or failed
pair is fetched again next time. Items are written one transaction each and every write is
idempotent, so the job is safe to rerun and to interrupt at any point.

Exit codes (§3.1): 0 done; 2 partial (a source, topic, index or AI step failed and its cursor
or queue did not move, or the run was interrupted); 3 configuration, schema, identity, model
hash or Qdrant separation check failed; 4 storage or network unavailable, or another run holds
the lock.
"""

import contextlib
import dataclasses
import json
import signal
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element

from . import (
    ai_summary,
    chunking,
    config,
    egress,
    embedding,
    index,
    interval_extract,
    interval_phrases,
    model_client,
    normalise,
    run_progress,
    spend,
    store,
    topics,
)
from .config import JobConfig
from .egress import EgressClient, FetchError
from .normalise import Item, Link
from .sources import Window, biorxiv, crossref, ctgov, europepmc, openalex, pubmed
from .store import Store, StoreError

EXIT_DONE = 0
EXIT_PARTIAL = 2
EXIT_CONFIG = 3
EXIT_UNAVAILABLE = 4

OVERLAP_DAYS = 2
YEAR_PIECE_DAYS = 366
FEED_PIECE_DAYS = 31
# A feed window this short is a daily increment, for which journal versions are also read.
INCREMENT_DAYS = 14
ENRICH_LOOKBACK = timedelta(days=30)
MAX_TRIAL_REFRESH = 5_000
MAX_EUROPEPMC_PMIDS = 20_000
MAX_OPENALEX_DOIS = 40_000
MAX_CROSSREF_UPDATE_DOIS = 8_000
MAX_NOTICE_PMIDS = 2_000
CHUNK_BATCH = 500
HOSTED_EMBED_THRESHOLD = 500
STORAGE_RETRY_SECONDS = 10.0
NETWORK_CODES = frozenset({"network", "timeout", "network-disabled"})
CAP_CODES = frozenset({"daily-cap", "monthly-cap"})
# Why summaries may be off without the run counting as partial: switched off by the owner, or
# no key configured at all. Anything else (a stale price table, a broken key file) is a failure.
NOT_A_FAILURE = frozenset({"ai-disabled", "key-missing"})
# PubMed notices entered in the window (topic-free). Their CommentsCorrections name the record
# they retract, correct or flag; only records already in the corpus are touched (§3.2 step 6).
CORRECTION_TERM = (
    '"retraction of publication"[pt] OR "published erratum"[pt] OR "expression of concern"[pt]'
)
_NOTICE_REFS = {
    "RetractionOf": ("retraction_in", "retracted"),
    "ErratumFor": ("erratum_in", "corrected"),
    "ExpressionOfConcernFor": ("concern_in", "concern"),
}
_SEVERITY = {status: rank for rank, status in enumerate(normalise.STATUSES)}
_UNAVAILABLE_STORE_CODES = frozenset({"storage-unavailable"})
# The models the job itself calls; the Ask models are priced for the dashboard only (§6.5).
JOB_FEATURES = ("summary", "embed_bulk")
# RT13: known defects before this Qdrant release.
QDRANT_MIN_VERSION = (1, 20, 3)
# Literature intervals (PANEL_EXAM_PLANNING §5, step 4b / 10b).
INTERVAL_MODES = ("backfill", "reextract", "dry_run")
# The daily step reads items new or changed in a source this recently.
INTERVAL_LOOKBACK = timedelta(days=30)
INTERVAL_PAGE = 200
# A progress report (`intervals.item_batch`) after every this many items considered.
INTERVAL_BATCH = 50
# The manual command's own time budget, inside the platform kind's 240 minutes (CP1).
INTERVALS_MAX_MINUTES = 230
INTERVAL_CAP_CODES = frozenset({"daily-cap", "monthly-cap", "intervals-daily-cap"})
# CP2 `progress_keys`; every value is an integer.
INTERVAL_PROGRESS_KEYS = (
    "candidates", "excluded", "no_cue", "sent", "passed", "none_found", "rejected", "queued",
    "spend_microusd",
)  # fmt: skip
# Seconds the main thread waits for a finished request before looking at SIGINT again.
_WAIT_SECONDS = 0.5

# progress(code, counts): `code` is one of intervals.start, intervals.item_batch,
# intervals.cap_reached, intervals.done; `counts` maps INTERVAL_PROGRESS_KEYS to integers.
# The daily run and `resummarise` also report (CONT-08): codes RUN_PROGRESS_CODES and
# summaries.item / resummarise.done, with RUN_PROGRESS_KEYS; every value is an integer.
ProgressCallback = Callable[[str, Mapping[str, int]], None]
# The platform's `research.daily` count keys (CONTAINER_PLATFORM §4.6), each explained in
# `run_progress.py`. RESEARCH-LIVE added the per-stage counters after `spend_microusd`.
RUN_PROGRESS_KEYS = run_progress.RUN_PROGRESS_KEYS
RUN_PROGRESS_CODES = ("run.start", "run.sources", "run.index", "run.summaries", "run.done")
# Within a step, at most one report a second (RESEARCH-LIVE): `sources.batch` after each source
# and topic window, `chunks.batch` after each chunk batch, `index.batch` after each Qdrant batch
# and `summaries.item` after each summary.
BATCH_PROGRESS_CODES = run_progress.BATCH_PROGRESS_CODES
# Pause codes that mean "no OpenRouter key", for `summaries_skipped_no_key`.
NO_KEY_CODES = frozenset({"key-missing"})
NO_KEY_PREFIXES = ("job-key-", "lab-")
# RESEARCH-BATCH: the egress client's run budget (§3.3). A window refused by it is skipped, not
# failed: its cursor stays, so the next run fetches it.
RUN_CAP_CODES = frozenset({"run-byte-cap", "run-request-cap"})
NEW_ITEMS_CAP = "new-items-cap"
VECTORISE_CAP = "vectorise-cap"
# RESEARCH-TIMEBOX: the run's time budget (`run.max_minutes`, §3.1: 85 minutes inside the
# task's 90) is split so that a slow step cannot starve the steps after it. Chunks and vectors
# stop cleanly between batches when the minutes left fall to what the later steps keep: the
# summaries `max(10 min, 20 %)`, the interval reading (when it is on) `max(5 min, 10 %)` and
# the finish (requests in flight, purge, retention, the run record) 5 minutes. A step stopped
# by the budget is a cap (`time-budget`), not a failure; the rest stays queued for the next run.
TIME_BUDGET = "time-budget"
# Whatever research.json says, the budget is never more than this: the platform's
# `research.daily` limit is 180 minutes (`api.platform.research_jobs`), and the job closes its
# own run well before the platform kills it (pinned by a test).
MAX_RUN_MINUTES = 150
FINISH_RESERVE_MINUTES = 5.0
SUMMARY_RESERVE_MINUTES = 10.0
SUMMARY_RESERVE_SHARE = 0.2
INTERVAL_RESERVE_MINUTES = 5.0
INTERVAL_RESERVE_SHARE = 0.1
# The reserves never take more than this share of a small budget (scaled down together).
RESERVE_MAX_SHARE = 0.5
# The stages timed for the per-document rates, in run order.
TIMED_STAGES = ("sources", "chunks", "vectors", "summaries")
# RESEARCH-BATCH-2: with a new-papers cap and no enrichment cap, each enricher handles this
# run's new papers and at least this many from its backlog (`max(new papers, slice)`).
ENRICH_BACKLOG_SLICE = 100
ENRICH_CODE = "sources.enrich"
# RESEARCH-LIBRARY-DETAILS: the authors and sponsors backfill's own progress code.
DETAILS_CODE = "sources.details"
# The enrichers whose backlog is walked from a cursor kept in the run record.
ENRICH_QUEUES = ("europepmc", "openalex", "ctgov")
# RESEARCH-LIBRARY-DETAILS (migration 0009): papers stored before authors and sponsors were
# recorded are read again a slice per run (`max_enrich_per_run` lowers it), through requests
# the job already makes: PubMed efetch (200 a request), ClinicalTrials.gov by ID (100) and
# OpenAlex by DOI (50) for papers with no PubMed record. Reported as `details_backfilled`.
DETAILS_PER_RUN = 2_000
# The sources whose records carry authors or a sponsor; what they give is saved on every store.
DETAIL_SOURCES = frozenset({"pubmed", "biorxiv", "ctgov"})


class JobError(Exception):
    """Stops the command with a fixed code and an exit status."""

    def __init__(self, code: str, exit_code: int):
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


@dataclass
class Deps:
    """Everything with a side effect, injectable for tests (no network, no model, no clock)."""

    connect: Callable[..., Any] | None = None  # connect(autocommit: bool) -> psycopg connection
    egress_transport: egress.Transport | None = None
    model_transport: model_client.Transport | None = None
    qdrant: index.QdrantClient | None = None
    embedder: embedding.Embedder | None = None
    token_counter: Callable[[str], int] | None = None
    verify_model: Callable[[], None] | None = None
    lab_key: config.LabKeySource | None = None
    topic_set: topics.TopicSet | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    storage_wait_seconds: float = 600.0
    egress_sleep: Callable[[float], None] | None = None
    # The platform's progress hook (CONTAINER_PLATFORM §4.6, filled in by CONT-08). None: the
    # job reports nothing beyond its output, as before. Called with codes and integers only.
    progress: ProgressCallback | None = None


@dataclass
class Report:
    command: str
    exit_code: int = EXIT_DONE
    outcome: str = "done"
    run_id: int | None = None
    counts: dict[str, Any] = field(default_factory=dict)
    error_codes: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        data = {
            "command": self.command,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "run_id": self.run_id,
            "error_codes": self.error_codes,
            "notices": self.notices,
            "counts": self.counts,
        }
        data.update(self.details)
        return data


# ---------------------------------------------------------------------- windows


def stage_deadlines(max_minutes: float, *, intervals: bool = False) -> dict[str, float]:
    """Minutes since the run started after which each step starts no more work (RESEARCH-TIMEBOX).

    `fetch` and `vectors` (chunks too) keep the summaries', the interval reading's (only when
    `intervals`) and the finish's reserves; `summaries` keeps the last two; `intervals` the
    finish only; `budget` is the whole, at most `MAX_RUN_MINUTES`.
    """
    budget = float(min(max_minutes, MAX_RUN_MINUTES))
    finish = FINISH_RESERVE_MINUTES
    summaries = max(SUMMARY_RESERVE_MINUTES, SUMMARY_RESERVE_SHARE * budget)
    reading = max(INTERVAL_RESERVE_MINUTES, INTERVAL_RESERVE_SHARE * budget) if intervals else 0.0
    scale = min(1.0, RESERVE_MAX_SHARE * budget / (finish + summaries + reading))
    finish, summaries, reading = finish * scale, summaries * scale, reading * scale
    vectors = budget - finish - reading - summaries
    return {
        "budget": budget,
        "fetch": vectors,
        "vectors": vectors,
        "summaries": budget - finish - reading,
        "intervals": budget - finish,
    }


def pieces(start: date, end: date, days: int) -> list[Window]:
    """Inclusive windows of at most `days` days covering start..end, oldest first."""
    out: list[Window] = []
    current = start
    while current <= end:
        stop = min(current + timedelta(days=days - 1), end)
        out.append(Window(current, stop))
        current = stop + timedelta(days=1)
    return out


def window_start(cursor: date | None, today: date, backfill_start: date) -> date:
    """From the cursor minus the overlap, or the backfill start on the first run (§3.2 step 2)."""
    if cursor is None:
        return min(backfill_start, today)
    return min(cursor - timedelta(days=OVERLAP_DAYS), today)


def months_before(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    month += 1
    for candidate in range(day.day, 0, -1):
        try:
            return date(year, month, candidate)
        except ValueError:
            continue
    return date(year, month, 1)


# ---------------------------------------------------------------------- PubMed notices


def _text(node: Element | None) -> str | None:
    return None if node is None else "".join(node.itertext())


def parse_notice_targets(body: bytes) -> list[tuple[int, int, str, str]]:
    """(target PMID, notice PMID, relation, status) from an efetch of correction notices."""
    root = egress.parse_xml(body, "PubmedArticleSet")
    found: list[tuple[int, int, str, str]] = []
    for node in root.findall("PubmedArticle"):
        notice = normalise.normalise_pmid(_text(node.find("MedlineCitation/PMID")))
        if notice is None:
            continue
        path = "MedlineCitation/CommentsCorrectionsList/CommentsCorrections"
        for reference in node.findall(path):
            mapped = _NOTICE_REFS.get(reference.get("RefType", ""))
            target = normalise.normalise_pmid(_text(reference.find("PMID")))
            if mapped is None or target is None or target == notice:
                continue
            found.append((target, notice, *mapped))
    return sorted(set(found))


def notice_search(client: EgressClient, window: Window) -> list[int]:
    """PMIDs of correction notices entered in the window; splits windows over 10,000."""
    pending = [window]
    found: set[int] = set()
    while pending:
        part = pending.pop()
        response = client.get(
            pubmed.HOST,
            pubmed.ESEARCH,
            pubmed.esearch_params(CORRECTION_TERM, part),
            kind="json",
            window=(part.start, part.end),
        )
        result = pubmed.parse_esearch(response.body)
        if result.count > pubmed.ESEARCH_RETMAX:
            if part.start == part.end:
                raise pubmed.SourceError("window-too-large")
            middle = part.start + (part.end - part.start) // 2
            pending.append(Window(middle + timedelta(days=1), part.end))
            pending.append(Window(part.start, middle))
            continue
        found.update(result.pmids)
    return sorted(found)


def notice_targets(client: EgressClient, pmids: Sequence[int]) -> list[tuple[int, int, str, str]]:
    found: list[tuple[int, int, str, str]] = []
    ordered = sorted(set(pmids))
    for start in range(0, len(ordered), pubmed.EFETCH_BATCH):
        batch = ordered[start : start + pubmed.EFETCH_BATCH]
        response = client.get(pubmed.HOST, pubmed.EFETCH, pubmed.efetch_params(batch), kind="xml")
        found.extend(parse_notice_targets(response.body))
    return sorted(set(found))


# ---------------------------------------------------------------------- local embedder


class _LazyEmbedder:
    """Loads the pinned local model on first use only (the daily run often has no chunks)."""

    def __init__(self, directory: Path):
        self._directory = directory
        self._model: embedding.E5Embedder | None = None

    def _get(self) -> embedding.E5Embedder:
        if self._model is None:
            self._model = embedding.load_local_embedder(self._directory)
        return self._model

    def embed_passages(self, texts: Sequence[str]):
        return self._get().embed_passages(texts)

    def embed_queries(self, texts: Sequence[str]):
        return self._get().embed_queries(texts)


# ---------------------------------------------------------------------- job


@dataclass
class _Ai:
    """The run's model client, or why there is none."""

    client: model_client.ModelClient | None = None
    guard: spend.SpendGuard | None = None
    prices: spend.PriceTable | None = None
    paused: str | None = None


class Job:
    """One command over one configuration. Not reusable across commands."""

    def __init__(self, cfg: JobConfig, deps: Deps | None = None):
        self.cfg = cfg
        self.deps = deps or Deps()
        self.errors: list[str] = []
        self.notices: list[str] = []
        self.counts: dict[str, Counter] = defaultdict(Counter)
        self.store: Store | None = None
        self._ledger_conn = None
        self._conns: list[Any] = []
        self.run_id: int | None = None
        self.ok_pairs = 0
        self.network_failures = 0
        self.other_failures = 0
        self.ai_failed = False
        self.index_failed = False
        self.enabled: set[str] = set()
        self.backfill_years = cfg.backfill_years
        self.details_openalex: dict[str, Any] | None = None
        self.new_dois: set[str] = set()
        self._ctgov_stamp: datetime | None = None
        self.key_report: dict[str, Any] | None = None
        # Why summaries did not run or stopped (a pause code), for the dashboard status card.
        self.ai_paused: str | None = None
        # Why the interval step did not run or stopped (a code), for the evidence list (§5.6).
        self.interval_paused: str | None = None
        self.interval_spend = Decimal(0)
        # What this command's summaries cost, for the progress hook only.
        self.summary_spend = Decimal(0)
        # Set by SIGINT during the interval step: finish what is in flight, then stop.
        self._cancel = threading.Event()
        self._started = 0.0
        # RESEARCH-LIVE: counters kept out of the report's sections (read by `_run_progress`),
        # the run's egress client while its sources run, and the last batch report's time.
        self.live: Counter = Counter()
        self._egress: EgressClient | None = None
        self._last_report: float | None = None
        # RESEARCH-BATCH: the per-run caps (research.json `run`, or the command's own), why the
        # run stopped early (cap codes, never failures), the source windows and stage times.
        self.max_new_items: int | None = cfg.max_new_items_per_run
        self.max_vectorise: int | None = cfg.max_vectorise_per_run
        self.capped: set[str] = set()
        self._new_count = 0
        self._window_cut = False
        self.windows_total = 0
        self.windows_done = 0
        self.windows_skipped = 0
        self._stage_seconds: dict[str, float] = dict.fromkeys(TIMED_STAGES, 0.0)
        self._stage_started: dict[str, float] = {}
        # RESEARCH-TIMEBOX: when each step stops starting work (minutes since the preflight);
        # `run` sets them again once it knows whether the interval reading will run. The steps
        # a budget stopped with work left: "sources", "chunks", "vectors", "summaries",
        # "intervals".
        self.deadlines = stage_deadlines(cfg.max_minutes)
        self.time_paused: set[str] = set()
        # RESEARCH-BATCH-2: enrichment (Europe PMC, OpenAlex, Crossref updates and the CT.gov
        # refresh) is bounded per run, reported in items, and resumes from cursors.
        self.max_enrich: int | None = cfg.max_enrich_per_run
        self.enrich_done = 0
        self.enrich_total = 0
        self.enrich_cap = 0
        self.new_pmids: set[int] = set()
        self.enrich_cursor: dict[str, Any] = {}
        self._enrich_next: dict[str, Any] = {}
        # RESEARCH-LIBRARY-DETAILS: papers whose authors or sponsor the backfill read this run,
        # and the run's OpenAlex budget, shared by the enrichment and the backfill.
        self.details_done = 0
        self._openalex_budget: openalex.Budget | None = None
        self.details_cursor: dict[str, Any] = {}
        self._details_next: dict[str, Any] = {}

    # ------------------------------------------------------------------ helpers

    def _now(self) -> datetime:
        return self.deps.now()

    def _today(self) -> date:
        return self._now().astimezone(UTC).date()

    def _elapsed_minutes(self) -> float:
        return (self.deps.clock() - self._started) / 60.0

    def _past(self, stage: str) -> bool:
        """Whether the run's time budget leaves `stage` no more time (RESEARCH-TIMEBOX)."""
        return self._elapsed_minutes() >= self.deadlines[stage]

    def _time_budget_reached(self, stage: str) -> None:
        """`stage` stopped at the budget with work left: a cap, never a failure."""
        self.capped.add(TIME_BUDGET)
        self.time_paused.add(stage)

    def _error(self, code: str) -> None:
        if code not in self.errors:
            self.errors.append(code)

    def _notice(self, text: str) -> None:
        if text not in self.notices:
            self.notices.append(text)

    def _connect(self, autocommit: bool):
        if self.deps.connect is not None:
            return self.deps.connect(autocommit)
        import psycopg

        return psycopg.connect(self.cfg.database.conninfo(), autocommit=autocommit)

    def _open_store(self) -> Store:
        """Connect as the job role, waiting for PostgreSQL up to the configured time."""
        import psycopg

        deadline = self.deps.clock() + self.deps.storage_wait_seconds
        while True:
            try:
                conn = self._connect(True)
                break
            except psycopg.OperationalError:
                if self.deps.clock() >= deadline:
                    raise JobError("storage-unavailable", EXIT_UNAVAILABLE) from None
                self.deps.sleep(STORAGE_RETRY_SECONDS)
            except config.ConfigError as error:
                raise JobError(error.code, EXIT_CONFIG) from None
        self._conns.append(conn)
        try:
            self.store = Store(conn)
            self.store.check_identity(self.cfg.expect_class)
            self.store.check_migrations()
        except StoreError as error:
            raise JobError(error.code, EXIT_CONFIG) from None
        except psycopg.errors.InsufficientPrivilege:
            raise JobError("storage-privileges", EXIT_CONFIG) from None
        except psycopg.errors.UndefinedTable:
            raise JobError("migrations-pending", EXIT_CONFIG) from None
        return self.store

    def _ledger_connection(self) -> store.BorrowedConnection:
        if self._ledger_conn is None:
            conn = self._connect(True)
            self._conns.append(conn)
            self._ledger_conn = store.BorrowedConnection(conn)
        return self._ledger_conn

    def close(self) -> None:
        for conn in reversed(self._conns):
            try:
                conn.close()
            except Exception:  # noqa: BLE001,S110 (closing is best effort)
                pass
        self._conns.clear()

    def _topics(self) -> topics.TopicSet:
        if self.deps.topic_set is not None:
            return self.deps.topic_set
        try:
            return topics.load_topics()
        except topics.TopicFileError as error:
            raise JobError(error.code, EXIT_CONFIG) from None

    def _qdrant(self) -> index.QdrantClient:
        if self.deps.qdrant is not None:
            return self.deps.qdrant
        if self.cfg.qdrant_key_file is None:
            raise JobError("qdrant-key-missing", EXIT_CONFIG)
        try:
            key = index.read_qdrant_key(self.cfg.qdrant_key_file)
            return index.QdrantClient(self.cfg.qdrant_url, key)
        except index.QdrantError as error:
            raise JobError(f"qdrant-{error.code}", EXIT_CONFIG) from None

    def _check_qdrant(self, client: index.QdrantClient) -> None:
        deadline = self.deps.clock() + self.deps.storage_wait_seconds
        while True:
            try:
                index.check_separation(client)
                return
            except index.QdrantError as error:
                if error.code == "unreachable":
                    if self.deps.clock() >= deadline:
                        raise JobError("qdrant-unavailable", EXIT_UNAVAILABLE) from None
                    self.deps.sleep(STORAGE_RETRY_SECONDS)
                    continue
                raise JobError(f"qdrant-{error.code}", EXIT_CONFIG) from None

    def _verify_model(self) -> None:
        try:
            if self.deps.verify_model is not None:
                self.deps.verify_model()
            else:
                embedding.verify_model_files(embedding.model_directory(self.cfg.home))
        except embedding.ModelIntegrityError as error:
            raise JobError(f"model-{error.code}", EXIT_CONFIG) from None

    # ------------------------------------------------------------------ AI set-up

    def _import_ledger(self) -> bool:
        """Copy the RESEARCH-08/09 JSONL ledger into `model_request`; False if unreadable."""
        try:
            records = spend.JsonlLedger(self.cfg.ledger_file).records()
        except spend.SpendError as error:
            self._error(f"ledger-import:{error.code}")
            return False
        if records:
            self.counts["ai"]["ledger_rows_imported"] += self.store.import_ledger(records)
        return True

    def _wanted_models(self) -> list[str]:
        """Every configured model: the job's and the dashboard's Ask steps share one table."""
        return sorted(set(self.cfg.ai.models.values()))

    def _job_models(self) -> set[str]:
        models = {self.cfg.ai.models[feature] for feature in JOB_FEATURES}
        if self.cfg.ai.intervals.enabled:
            models.add(self._interval_model())
        return models

    def _interval_model(self) -> str:
        return self.cfg.ai.models.get(interval_extract.FEATURE, interval_extract.DEFAULT_MODEL)

    def _key_report(self, key: model_client.ApiKey | None) -> dict[str, Any]:
        """The key's limit and usage (`GET /api/v1/key`, §6.6); numbers only, never the key."""
        if key is None:
            return {"checked": False, "error": "key-missing"}
        return self._key_info(
            model_client.ModelClient(
                key, transport=self.deps.model_transport, sleep=self.deps.sleep, now=self.deps.now
            )
        )

    def _key_info(self, client: model_client.ModelClient) -> dict[str, Any]:
        try:
            info = client.key_info()
        except model_client.ModelClientError as error:
            return {"checked": False, "error": error.code}
        except Exception:  # noqa: BLE001  the check is informative; it never stops a command
            return {"checked": False, "error": "key-check-failed"}
        return {"checked": True, "checked_at": self._now().isoformat(), **info}

    @staticmethod
    def _refused_models(prices: spend.PriceTable | None, wanted: Iterable[str]) -> dict[str, str]:
        """Configured models the price and ZDR table refuses (§6.6), with the reason code."""
        if prices is None:
            return {}
        return {
            model: price.refusal
            for model, price in sorted(prices.models.items())
            if model in set(wanted) and price.refusal is not None
        }

    def _refresh_prices(self, ledger: spend.Ledger) -> spend.PriceTable | None:
        """Today's price and ZDR table (§3.2 step 1); the saved one if the refresh fails."""
        public = model_client.ModelClient(
            transport=self.deps.model_transport, sleep=self.deps.sleep, now=self.deps.now
        )
        outcome, status = "ok", 200
        try:
            lists = public.fetch_public_lists()
            table = spend.build_price_table(
                lists["models"],
                lists["embedding_models"],
                lists["zdr"],
                self._wanted_models(),
                now=self._now(),
            )
            self.cfg.ai_directory.mkdir(parents=True, exist_ok=True)
            table.save(self.cfg.price_file)
        except model_client.ModelClientError as error:
            outcome, status, table = error.code[:32], error.http_status, None
        except spend.SpendError:
            outcome, status, table = "list-invalid", 200, None
        try:
            ledger.record(
                spend.ModelRequestRecord(
                    at=self._now(),
                    feature="price_refresh",
                    model=spend.PRICE_REFRESH_MODEL,
                    outcome=outcome,
                    includes_owner_question=False,
                    http_status=status,
                )
            )
        except spend.SpendError:
            pass
        if table is not None:
            self.counts["ai"]["price_refresh_ok"] += 1
            return table
        self._error(f"price-refresh:{outcome}")
        try:
            return spend.PriceTable.load(self.cfg.price_file)
        except spend.SpendError:
            return None

    def _setup_ai(self, *, refresh: bool = True) -> _Ai:
        ai = self.cfg.ai
        self._ledger_ok = self._import_ledger()
        if not ai.enabled:
            return _Ai(paused="ai-disabled")
        choice = config.choose_key(self.cfg, **self._lab_key_kwargs())
        if choice.notice:
            self._notice(choice.notice)
        ledger = spend.PostgresLedger(self._ledger_connection())
        guard = spend.SpendGuard(ledger, ai.caps, now=self.deps.now)
        if not self._ledger_ok:
            # Spend already made cannot be counted: refuse rather than spend blind.
            return _Ai(guard=guard, paused="ledger-unreadable")
        table = self._refresh_prices(ledger) if refresh else self._load_prices()
        if choice.key is None:
            return _Ai(guard=guard, prices=table, paused=choice.reason or "key-missing")
        if table is None:
            return _Ai(guard=guard, paused="price-table-missing")
        if not table.fresh(self._now()):
            # The refresh failed and the saved table is older than 36 hours (§6.6).
            return _Ai(guard=guard, prices=table, paused="prices-stale")
        for model, refusal in self._refused_models(table, self._wanted_models()).items():
            if model in self._job_models():
                self._error(f"model-refused:{model}:{refusal}")
            else:
                self._notice(f"Ask AI model refused: {model}: {refusal}")
        client = model_client.ModelClient(
            choice.key,
            table,
            guard,
            transport=self.deps.model_transport,
            sleep=self.deps.sleep,
            now=self.deps.now,
        )
        return _Ai(client=client, guard=guard, prices=table)

    def _load_prices(self) -> spend.PriceTable | None:
        try:
            return spend.PriceTable.load(self.cfg.price_file)
        except spend.SpendError:
            return None

    def _lab_key_kwargs(self) -> dict[str, Any]:
        return {} if self.deps.lab_key is None else {"lab_key": self.deps.lab_key}

    # ------------------------------------------------------------------ storing

    def _store_items(self, source: str, items: Iterable[Item]) -> list[store.Stored]:
        results = []
        for item in items:
            if item.status in store.REMOVED_STATUSES and not self.store.exists(item):
                # A retracted or withdrawn record never seen before is not worth keeping.
                self.counts[source]["skipped_removed"] += 1
                continue
            if self._new_cap_reached() and not self.store.exists(item):
                # RESEARCH-BATCH: no new paper past the cap. The window is cut: its cursor stays,
                # so the next run fetches it again and stores what is left.
                self.capped.add(NEW_ITEMS_CAP)
                self._window_cut = True
                self.counts[source]["skipped_new_cap"] += 1
                continue
            result = self.store.upsert(item, self.run_id, self._now())
            results.append(result)
            if result.item_id is None:
                self.counts[source][f"conflict:{result.state}"] += 1
                continue
            self.counts[source][f"items_{result.state}"] += 1
            if source in DETAIL_SOURCES:
                self.store.save_details(result.item_id, item.authors, item.sponsor, self._now())
            if result.flagged:
                self.live["retractions_flagged"] += 1
            if result.state == "new":
                self._new_count += 1
                if item.doi:
                    self.new_dois.add(item.doi)
                if item.pmid is not None and item.kind == "article":
                    self.new_pmids.add(item.pmid)
        return results

    def _rejected(self, source: str, rejected: Iterable[Any]) -> None:
        for entry in rejected:
            self.counts[source][f"rejected:{entry.code}"] += 1

    def _update_stored(self, item_id, transform: Callable[[Item], Item], source: str) -> None:
        loaded = self.store.load_item(item_id)
        if loaded is None:
            return
        try:
            updated = transform(loaded[0])
        except (normalise.InvalidItem, FetchError) as error:
            self.counts[source][f"rejected:{error.code}"] += 1
            return
        result = self.store.upsert(updated, self.run_id, self._now())
        self.counts[source][f"updated_{result.state}"] += 1
        if result.flagged:
            self.live["retractions_flagged"] += 1

    def _pair(
        self,
        label: str,
        work: Callable[[], None],
        *,
        window: bool = True,
        code: str = "sources.batch",
    ) -> bool:
        """Run one source and topic window; record failures by code, never by text.

        False only for a real failure (the caller stops that topic). A window refused by the
        run's download budget (`RUN_CAP_CODES`) or cut by the new-papers cap is skipped, not
        failed: it is counted in `sources_skipped_cap`, its cursor stays, and True lets the
        caller go on to its next window, which `_skip_window` then counts without a request.
        `window=False` (enrichment) is not a source window and is not counted.
        """
        self._window_cut = False
        try:
            work()
        except FetchError as error:
            if error.code in RUN_CAP_CODES:
                self.capped.add(error.code)
                if window:
                    self.windows_skipped += 1
                self._progress(code, self._run_progress())
                return True
            self._error(f"{label}:{error.code}")
            if error.code in NETWORK_CODES:
                self.network_failures += 1
            else:
                self.other_failures += 1
            if window:
                self.windows_done += 1
            self._progress(code, self._run_progress())
            return False
        finally:
            cut, self._window_cut = self._window_cut, False
        self.ok_pairs += 1
        if window:
            if cut:
                self.windows_skipped += 1
            else:
                self.windows_done += 1
        self._progress(code, self._run_progress())
        return True

    def _new_cap_reached(self) -> bool:
        return self.max_new_items is not None and self._new_count >= self.max_new_items

    def _skip_window(self, *, new_items: bool) -> bool:
        """True (and counted) when a window must not be fetched: the download budget was
        reached, or, for windows that bring new papers, the new-papers cap."""
        if self.capped & RUN_CAP_CODES:
            self.windows_skipped += 1
            return True
        if new_items and self._new_cap_reached():
            self.capped.add(NEW_ITEMS_CAP)
            self.windows_skipped += 1
            return True
        return False

    def _set_cursor(self, source: str, key: str, until: date) -> None:
        """A source's cursor, unless the new-papers cap cut this window (it is fetched again)."""
        if not self._window_cut:
            self.store.set_cursor(source, key, until)

    def _fetch_minutes(self) -> float:
        """`run.fetch_minutes`, but never into the later steps' reserves (RESEARCH-TIMEBOX)."""
        return min(float(self.cfg.fetch_minutes), self.deadlines["fetch"])

    def _fetch_time_left(self) -> bool:
        if self._elapsed_minutes() < self._fetch_minutes():
            return True
        # RESEARCH-TIMEBOX round 2: a cap like the other steps' stops, not a failure. Windows not
        # fetched keep their cursors, so the next run fetches them.
        self._time_budget_reached("sources")
        return False

    # ------------------------------------------------------------------ sources

    # Window plans, shared by the loops below and `_plan_windows` (RESEARCH-BATCH), so the
    # planned `windows_total` is exactly what the loops walk.

    def _topic_windows(self, source: str, topic_set: topics.TopicSet, cursors):
        today = self._today()
        backfill = today - timedelta(days=365 * self.backfill_years or OVERLAP_DAYS)
        for key, topic in topic_set.queries(self.cfg.disabled_groups).items():
            start = window_start(cursors.get((source, key)), today, backfill)
            yield key, topic, pieces(start, today, YEAR_PIECE_DAYS)

    def _feed_windows(self, cursors) -> list[Window]:
        today = self._today()
        months = self.cfg.preprint_backfill_months
        backfill = months_before(today, months) if months else today - timedelta(OVERLAP_DAYS)
        start = window_start(cursors.get((biorxiv.SOURCE_ID, "*")), today, backfill)
        return pieces(start, today, FEED_PIECE_DAYS)

    def _notice_windows(self, source: str, cursors) -> list[Window]:
        today = self._today()
        recent = today - timedelta(days=OVERLAP_DAYS)
        return pieces(window_start(cursors.get((source, "*")), today, recent), today,
                      FEED_PIECE_DAYS)  # fmt: skip

    def _plan_windows(self, topic_set: topics.TopicSet, cursors) -> int:
        """How many source and topic windows the sources step will walk (`windows_total`)."""
        total = 0
        for source in (pubmed.SOURCE_ID, ctgov.SOURCE_ID):
            if source in self.enabled:
                total += sum(len(w) for _, _, w in self._topic_windows(source, topic_set, cursors))
        if ctgov.SOURCE_ID in self.enabled:
            total += 1  # the refresh of known trials
        if (
            biorxiv.SOURCE_ID in self.enabled
            and topic_set.servers()
            and topic_set.queries(self.cfg.disabled_groups)
        ):
            total += len(self._feed_windows(cursors))
        for source in (pubmed.SOURCE_ID, crossref.SOURCE_ID):
            if source in self.enabled:
                total += len(self._notice_windows(source, cursors))
        return total

    def _pubmed(self, client: EgressClient, topic_set: topics.TopicSet, cursors) -> None:
        if pubmed.SOURCE_ID not in self.enabled:
            return
        for key, topic, windows in self._topic_windows(pubmed.SOURCE_ID, topic_set, cursors):
            for window in windows:
                if not self._fetch_time_left():
                    return
                if self._skip_window(new_items=True):
                    continue

                def work(key=key, topic=topic, window=window) -> None:
                    result = pubmed.collect(client, key, topic, topic_set.scope, window)
                    self._rejected(pubmed.SOURCE_ID, result.rejected)
                    self._store_items(pubmed.SOURCE_ID, result.items)
                    self._set_cursor(pubmed.SOURCE_ID, key, window.end)

                if not self._pair(f"pubmed:{key}", work):
                    break

    def _ctgov_stamp_for(self, client: EgressClient) -> datetime:
        if self._ctgov_stamp is None:
            self._ctgov_stamp = ctgov.data_timestamp(client)
        return self._ctgov_stamp

    def _ctgov(self, client: EgressClient, topic_set: topics.TopicSet, cursors) -> None:
        if ctgov.SOURCE_ID not in self.enabled:
            return
        for key, topic, windows in self._topic_windows(ctgov.SOURCE_ID, topic_set, cursors):
            for window in windows:
                if not self._fetch_time_left():
                    return
                if self._skip_window(new_items=True):
                    continue

                def work(key=key, topic=topic, window=window) -> None:
                    stamp = self._ctgov_stamp_for(client)
                    result = ctgov.new_registrations(client, key, topic, window, processed_at=stamp)
                    self._rejected(ctgov.SOURCE_ID, result.rejected)
                    self._store_items(ctgov.SOURCE_ID, result.items)
                    self._set_cursor(ctgov.SOURCE_ID, key, window.end)

                if not self._pair(f"ctgov:{key}", work):
                    break
        if not self._fetch_time_left() or self._skip_window(new_items=False):
            return

        limit = self._enrich_limit(MAX_TRIAL_REFRESH)
        known = self._select("ctgov", limit, [], lambda n, after: self.store.trial_queue(
            n, after=after))  # fmt: skip
        self.enrich_total += len(known)

        def refresh() -> None:
            # RESEARCH-BATCH-2: a bounded, rotating slice of known trials, reported per batch.
            for start in range(0, len(known), ctgov.IDS_BATCH):
                if self.capped & RUN_CAP_CODES:
                    return
                batch = known[start : start + ctgov.IDS_BATCH]
                stamp = self._ctgov_stamp_for(client)
                result = ctgov.by_ids(client, batch, processed_at=stamp)
                self._rejected(ctgov.SOURCE_ID, result.rejected)
                self._store_items(ctgov.SOURCE_ID, result.items)
                self.enrich_done += len(batch)
                # A source window of its own, in the middle of the sources step: its batches
                # report as `sources.batch`, so the stage never goes back.
                self._progress("sources.batch", self._run_progress())

        self._pair("ctgov:refresh", refresh)

    def _preprints(self, client: EgressClient, topic_set: topics.TopicSet, cursors) -> None:
        servers = topic_set.servers()
        if biorxiv.SOURCE_ID not in self.enabled or not servers:
            return
        queries = topic_set.queries(self.cfg.disabled_groups)
        if not queries:
            return
        matcher = biorxiv.TopicMatcher(queries)
        for window in self._feed_windows(cursors):
            if not self._fetch_time_left():
                return
            if self._skip_window(new_items=True):
                continue

            def work(window=window) -> None:
                for server in servers:
                    feed = biorxiv.collect(client, server, window, matcher)
                    self.counts["biorxiv"]["scanned"] += feed.scanned
                    self._rejected(biorxiv.SOURCE_ID, feed.rejected)
                    self._store_items(biorxiv.SOURCE_ID, feed.items)
                    tagged = {item.canonical_key for item in feed.items}
                    for key, item_id in self.store.ids_by_key(feed.withdrawn).items():
                        if key not in tagged:
                            self._update_stored(item_id, _withdrawn, biorxiv.SOURCE_ID)
                    if (window.end - window.start).days < INCREMENT_DAYS:
                        links, refused = biorxiv.publications(client, server, window)
                        self._rejected(biorxiv.SOURCE_ID, refused)
                        stored = self.store.ids_by_key(link.preprint_key for link in links)
                        for link in links:
                            if link.preprint_key in stored:
                                self._update_stored(
                                    stored[link.preprint_key],
                                    lambda item, link=link: biorxiv.apply_published(item, link),
                                    biorxiv.SOURCE_ID,
                                )
                self._set_cursor(biorxiv.SOURCE_ID, "*", window.end)

            if not self._pair("biorxiv:feed", work):
                return

    def _corrections(self, client: EgressClient, cursors) -> None:
        # Corrections touch stored papers only, so the new-papers cap does not stop them.
        if pubmed.SOURCE_ID in self.enabled:
            for window in self._notice_windows(pubmed.SOURCE_ID, cursors):
                if not self._fetch_time_left():
                    return
                if self._skip_window(new_items=False):
                    continue

                def work(window=window) -> None:
                    notices = notice_search(client, window)[:MAX_NOTICE_PMIDS]
                    self.counts["pubmed"]["notices"] += len(notices)
                    targets = notice_targets(client, notices)
                    stored = self.store.ids_by_pmid(target for target, *_ in targets)
                    for target, notice, relation, status in targets:
                        if target in stored:
                            self._update_stored(
                                stored[target],
                                lambda item, n=notice, r=relation, s=status: _flag(
                                    item, s, Link(r, f"pmid:{n}"), pubmed.SOURCE_ID
                                ),
                                pubmed.SOURCE_ID,
                            )
                    self._set_cursor(pubmed.SOURCE_ID, "*", window.end)

                if not self._pair("pubmed:corrections", work):
                    break
        if crossref.SOURCE_ID in self.enabled:
            for window in self._notice_windows(crossref.SOURCE_ID, cursors):
                if not self._fetch_time_left():
                    return
                if self._skip_window(new_items=False):
                    continue

                def work(window=window) -> None:
                    result = crossref.notices(client, window)
                    self._rejected(crossref.SOURCE_ID, result.rejected)
                    self._apply_crossref(result.notices)
                    self._set_cursor(crossref.SOURCE_ID, "*", window.end)

                if not self._pair("crossref:notices", work):
                    break

    def _apply_crossref(self, notices: Iterable[crossref.Notice]) -> None:
        grouped = crossref.by_target(notices)
        self.counts["crossref"]["notices"] += sum(len(group) for group in grouped.values())
        for doi, item_ids in self.store.ids_by_doi(grouped).items():
            for item_id in item_ids:
                self._update_stored(
                    item_id,
                    lambda item, found=grouped[doi]: crossref.apply(item, found),
                    crossref.SOURCE_ID,
                )

    # ------------------------------------------------------------------ enrichment

    def _enrich_limit(self, maximum: int) -> int:
        """Items one enricher may handle this run (RESEARCH-BATCH-2): `max_enrich`, else, with
        a new-papers cap, this run's new papers plus a backlog slice; never above `maximum`."""
        if self.max_enrich is not None:
            limit = min(self.max_enrich, maximum)
        elif self.max_new_items is not None:
            limit = min(max(self._new_count, ENRICH_BACKLOG_SLICE), maximum)
        else:
            return maximum
        self.enrich_cap = max(self.enrich_cap, limit)
        return limit

    def _select(self, name: str, limit: int, new: Sequence[Any], backlog) -> list[Any]:
        """This run's new items first, then the backlog from the queue's cursor, wrapping
        round to its start; the next cursor is the last backlog item taken."""
        chosen = list(new)[:limit]
        left = limit - len(chosen)
        after = self.enrich_cursor.get(name)
        if left <= 0:
            self._enrich_next[name] = after
            return chosen
        skip = set(chosen)
        picked = [x for x in backlog(left + len(skip), after) if x not in skip][:left]
        if len(picked) < left and after is not None:
            seen = skip | set(picked)
            picked += [x for x in backlog(left + len(seen), None) if x not in seen][
                : left - len(picked)
            ]
        self._enrich_next[name] = picked[-1] if picked else None
        return chosen + picked

    def _clean_cursors(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cursors: dict[str, Any] = {}
        pmid = raw.get("europepmc")
        if type(pmid) is int and pmid > 0:
            cursors["europepmc"] = pmid
        for name in ("openalex", "ctgov"):
            value = raw.get(name)
            if isinstance(value, str) and 0 < len(value) <= 300:
                cursors[name] = value
        return cursors

    def _enrich_batches(self, label: str, ids: Sequence[Any], size: int, handle) -> None:
        """`handle(batch)` per batch, one progress report (`sources.enrich`) after each. Stops
        at the download budget, the fetch time budget, a failure or when `handle` says so."""
        for start in range(0, len(ids), size):
            if self.capped & RUN_CAP_CODES or not self._fetch_time_left():
                return
            batch = list(ids[start : start + size])
            outcome: list[bool] = []

            def work(batch=batch, outcome=outcome) -> None:
                outcome.append(handle(batch) is not False)

            if not self._pair(label, work, window=False, code=ENRICH_CODE):
                return
            if not outcome:  # refused by the download budget: not done
                return
            self.enrich_done += len(batch)
            self._progress(ENRICH_CODE, self._run_progress())
            if not outcome[0]:
                return

    def _enrich(self, client: EgressClient) -> None:
        since = self._now() - ENRICH_LOOKBACK
        if europepmc.SOURCE_ID in self.enabled and self._fetch_time_left():
            limit = self._enrich_limit(MAX_EUROPEPMC_PMIDS)
            new = (
                self.store.europepmc_queue(since, limit, ids=sorted(self.new_pmids))
                if self.new_pmids
                else []
            )
            pmids = self._select("europepmc", limit, new, lambda n, after: (
                self.store.europepmc_queue(since, n, after=after)))  # fmt: skip
            self.enrich_total += len(pmids)

            def europe(batch: list[int]) -> None:
                found = europepmc.enrich(client, batch)
                stored = self.store.ids_by_pmid(found)
                for pmid, enrichment in found.items():
                    if pmid in stored:
                        self._update_stored(
                            stored[pmid],
                            lambda item, e=enrichment: europepmc.apply(item, e),
                            europepmc.SOURCE_ID,
                        )
                self.store.mark_enriched(stored.values(), europepmc.SOURCE_ID, self._now())

            self._enrich_batches("europepmc:enrich", pmids, europepmc.BATCH, europe)
        if openalex.SOURCE_ID in self.enabled and self._fetch_time_left():
            budget = self._openalex()
            limit = self._enrich_limit(MAX_OPENALEX_DOIS)
            new = (
                self.store.openalex_queue(since, limit, ids=sorted(self.new_dois))
                if self.new_dois
                else []
            )
            dois = self._select("openalex", limit, new, lambda n, after: (
                self.store.openalex_queue(since, n, after=after)))  # fmt: skip
            self.enrich_total += len(dois)

            def alex(batch: list[str]) -> bool:
                result = openalex.lookup(client, batch, budget)
                self._rejected(openalex.SOURCE_ID, result.rejected)
                answered = []
                for doi, item_ids in self.store.ids_by_doi(result.works).items():
                    for item_id in item_ids:
                        self._update_stored(
                            item_id,
                            lambda item, w=result.works[doi]: openalex.apply(item, w),
                            openalex.SOURCE_ID,
                        )
                        answered.append(item_id)
                self.store.mark_enriched(answered, openalex.SOURCE_ID, self._now())
                if result.stopped is not None:
                    # The keyless budget ran out; the rest stays queued for the next run.
                    self.counts["openalex"][f"stopped:{result.stopped}"] += 1
                    return False
                return True

            self._enrich_batches("openalex:lookup", dois, openalex.BATCH, alex)
            self.details_openalex = budget.snapshot()
        if crossref.SOURCE_ID in self.enabled and self.new_dois and self._fetch_time_left():
            limit = self._enrich_limit(MAX_CROSSREF_UPDATE_DOIS)
            dois = sorted(self.new_dois)[:limit]
            self.enrich_total += len(dois)

            def updates(batch: list[str]) -> None:
                self._apply_crossref(crossref.updates_for(client, batch).notices)

            self._enrich_batches("crossref:updates", dois, crossref.DOI_BATCH, updates)

    def _openalex(self) -> openalex.Budget:
        if self._openalex_budget is None:
            self._openalex_budget = openalex.Budget()
        return self._openalex_budget

    def _details(self, client: EgressClient) -> None:
        """Authors and sponsors of papers stored before they were recorded (0009).

        A slice per run (`DETAILS_PER_RUN`, or `max_enrich_per_run` when lower) per source, each
        walked from its own cursor in the run record and wrapping round to its start, so one
        failing batch never holds the head of a queue. A paper leaves its queue once the source
        returns its record (`found` or `none_listed`); one it does not return is `not_found`
        and asked again on later runs, at most `store.DETAILS_MAX_TRIES` times. This step is a
        backfill: a failure, the run's download budget or the fetch time budget stops it with
        a count in `counts["details"]`, never an error, so the run's outcome does not change.
        """
        limit = DETAILS_PER_RUN if self.max_enrich is None else min(
            self.max_enrich, DETAILS_PER_RUN)  # fmt: skip
        plan = (
            ("pubmed", pubmed.SOURCE_ID, pubmed.EFETCH_BATCH, self._details_pubmed),
            ("ctgov", ctgov.SOURCE_ID, ctgov.IDS_BATCH, self._details_ctgov),
            ("openalex", openalex.SOURCE_ID, openalex.BATCH, self._details_openalex),
        )
        try:
            for group, source, size, handle in plan:
                if source not in self.enabled:
                    continue
                ids = self._details_select(group, limit)
                for start in range(0, len(ids), size):
                    if self.capped & RUN_CAP_CODES:
                        return
                    if self._elapsed_minutes() >= self._fetch_minutes():
                        self.counts["details"]["stopped:fetch-time-budget"] += 1
                        self._time_budget_reached("sources")
                        return
                    batch = list(ids[start : start + size])
                    # The cursor passes the batch whatever happens to it.
                    self._details_next[group] = batch[-1]
                    try:
                        complete = handle(client, batch)
                    except FetchError as error:
                        if error.code in RUN_CAP_CODES:
                            self.capped.add(error.code)
                            return
                        self.counts["details"][f"failed:{group}:{error.code}"] += 1
                        break
                    finally:
                        self._progress(DETAILS_CODE, self._run_progress())
                    if not complete:
                        break
        finally:
            if self._openalex_budget is not None:
                self.details_openalex = self._openalex_budget.snapshot()

    def _details_select(self, group: str, limit: int) -> list[Any]:
        """Up to `limit` identifiers from the group's cursor, wrapping round to its start."""
        after = self.details_cursor.get(group)
        self._details_next[group] = after
        chosen = self.store.details_queue(group, limit, after=after)
        if len(chosen) < limit and after is not None:
            seen = set(chosen)
            again = self.store.details_queue(group, limit, after=None)
            chosen += [value for value in again if value not in seen][: limit - len(chosen)]
        if not chosen:
            self._details_next[group] = None
        return chosen

    def _clean_details_cursors(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cursors: dict[str, Any] = {}
        pmid = raw.get("pubmed")
        if type(pmid) is int and pmid > 0:
            cursors["pubmed"] = pmid
        for name in ("openalex", "ctgov"):
            value = raw.get(name)
            if isinstance(value, str) and 0 < len(value) <= 300:
                cursors[name] = value
        return cursors

    def _details_saved(self, group: str, item_id, authors, sponsor) -> None:
        if self.store.save_details(item_id, authors, sponsor, self._now(), backfill=True):
            self.details_done += 1
            self.counts["details"][f"{group}_read"] += 1

    def _details_missing(self, group: str, item_id) -> None:
        if self.store.details_not_found(item_id):
            self.counts["details"][f"{group}_not_found"] += 1

    def _details_pubmed(self, client: EgressClient, pmids: list[int]) -> bool:
        result = pubmed.fetch(client, pmids)
        self._rejected(pubmed.SOURCE_ID, result.rejected)
        found = {item.pmid: item for item in result.items}
        for pmid, item_id in self.store.ids_by_pmid(pmids).items():
            if pmid in found:
                self._details_saved("pubmed", item_id, found[pmid].authors, None)
            else:
                self._details_missing("pubmed", item_id)
        return True

    def _details_ctgov(self, client: EgressClient, nct_ids: list[str]) -> bool:
        result = ctgov.by_ids(client, nct_ids, processed_at=self._ctgov_stamp_for(client))
        self._rejected(ctgov.SOURCE_ID, result.rejected)
        found = {item.nct_id: item for item in result.items}
        for nct, item_id in self.store.ids_by_nct(nct_ids).items():
            if nct in found:
                self._details_saved("ctgov", item_id, (), found[nct].sponsor)
            else:
                self._details_missing("ctgov", item_id)
        return True

    def _details_openalex(self, client: EgressClient, dois: list[str]) -> bool:
        """False when the OpenAlex budget stopped the lookup: the DOIs not sent stay queued. A
        DOI OpenAlex does not return (not indexed, or one it cannot be asked for) is
        `not_found`, never "none listed"."""
        result = openalex.lookup(client, dois, self._openalex(), select=openalex.SELECT_AUTHORS)
        self._rejected(openalex.SOURCE_ID, result.rejected)
        unsent = {
            entry.identifier[4:]
            for entry in result.rejected
            if entry.identifier and entry.code == result.stopped
        }
        for doi, item_ids in self.store.ids_by_doi(dois).items():
            if doi in unsent:
                continue
            work = result.works.get(doi)
            for item_id in item_ids:
                if work is not None:
                    self._details_saved("openalex", item_id, work.authors, None)
                else:
                    self._details_missing("openalex", item_id)
        if result.stopped is not None:
            self.counts["details"][f"stopped:openalex:{result.stopped}"] += 1
            return False
        return True

    def _link_versions(self) -> None:
        for preprint_id, article_id in self.store.unlinked_preprints():
            preprint = self.store.load_item(preprint_id)
            article = self.store.load_item(article_id)
            if preprint is None or article is None:
                continue
            try:
                linked_preprint, linked_article = normalise.version_links(preprint[0], article[0])
            except normalise.InvalidItem:
                continue
            self.store.upsert(linked_preprint, self.run_id, self._now())
            self.store.upsert(linked_article, self.run_id, self._now())
            self.counts["links"]["preprint_versions"] += 1

    # ------------------------------------------------------------------ chunks and index

    def _token_counter(self) -> Callable[[str], int]:
        if self.deps.token_counter is not None:
            return self.deps.token_counter
        return embedding.load_token_counter(embedding.model_directory(self.cfg.home))

    def _remove_hidden(self, qdrant: index.QdrantClient) -> None:
        """Points and chunks of items the owner hid (§3.5). Chunks go only once no point is
        left, so a failure here leaves them for the next run rather than orphaning points."""
        try:
            for build, item_ids in self.store.hidden_indexed().items():
                if not index.delete_item_points(qdrant, build, item_ids):
                    self.counts["hidden"]["builds_missing"] += 1
                self.store.clear_indexed(build, item_ids)
                self.counts["hidden"]["items_unindexed"] += len(item_ids)
        except index.QdrantError as error:
            self._error(f"hidden:{error.code}")
            self.index_failed = True
        self.counts["hidden"]["chunks_deleted"] += self.store.purge_hidden_chunks()

    def _chunk(self) -> None:
        counter = None
        skipped: list = []
        while True:
            batch = self.store.items_to_chunk(CHUNK_BATCH, skipped)
            if not batch:
                return
            if self._past("vectors"):
                # RESEARCH-TIMEBOX: the rest is chunked next run; the later steps keep their time.
                self._time_budget_reached("chunks")
                return
            counter = counter or self._token_counter()
            for item_id in batch:
                loaded = self.store.load_item(item_id)
                if loaded is None:
                    skipped.append(item_id)
                    continue
                try:
                    chunks = chunking.chunk_item(loaded[0], counter)
                except chunking.ChunkingError as error:
                    self.counts["chunks"][f"failed:{error.code}"] += 1
                    skipped.append(item_id)
                    continue
                self.store.replace_chunks(item_id, chunks, self._now())
                self.counts["chunks"]["items"] += 1
                self.counts["chunks"]["chunks"] += len(chunks)
            self._progress("chunks.batch", self._run_progress())

    def _index(self, qdrant: index.QdrantClient, ai: _Ai) -> None:
        local = self.deps.embedder or _LazyEmbedder(embedding.model_directory(self.cfg.home))
        hosted = None
        pending = self.store.pending_chunks()
        self.counts["index"]["pending_before"] = pending
        self.live["vectors_queue"] = pending
        if (
            ai.client is not None
            and self.cfg.ai.hosted_embedding == "auto"
            and pending >= HOSTED_EMBED_THRESHOLD
        ):
            try:
                gate = index.load_parity_gate(self.cfg.home, model=self.cfg.ai.models["embed_bulk"])
                hosted = index.HostedBulkEmbedder(
                    ai.client,
                    gate,
                    model=self.cfg.ai.models["embed_bulk"],
                    spot_check=local,
                    now=self.deps.now,
                )
            except index.IndexBuildError as error:
                self._notice(f"hosted embedding off: {error.code}")

        def batch_done(counts: Mapping[str, int]) -> None:
            # Vectors written so far by this index run (RESEARCH-LIVE); the report's own
            # `chunks_written` replaces them once the run returns.
            self.live["index_written"] = int(counts.get("chunks_written", 0))
            self._progress("index.batch", self._run_progress())

        indexer = index.Indexer(
            lambda: self._connect(False),
            qdrant,
            local=local,
            hosted=hosted,
            fallback_local=True,
            now=self.deps.now,
            progress=batch_done,
        )
        try:
            report = indexer.run(
                mode="incremental", limit=self.max_vectorise, stop=lambda: self._past("vectors")
            )
        except index.IndexBuildError as error:
            self._error(f"index:{error.code}")
            self.index_failed = True
            return
        except embedding.ModelIntegrityError as error:
            self._error(f"index:model-{error.code}")
            self.index_failed = True
            return
        finally:
            self.live["index_written"] = 0
        for name, value in report.counts.items():
            if isinstance(value, int):
                self.counts["index"][name] += value
        if report.counts.get("limited"):
            # RESEARCH-BATCH: the rest of the backlog waits for the next run (not a failure).
            self.capped.add(VECTORISE_CAP)
        if report.counts.get("time_limited"):
            # RESEARCH-TIMEBOX: stopped between batches to leave the later steps their time.
            self._time_budget_reached("vectors")
        if report.outcome != "done":
            self.index_failed = report.outcome == "failed" or any(
                not code.startswith("hosted-") for code in report.error_codes
            )
            for code in report.error_codes:
                self._error(f"index:{code}")

    # ------------------------------------------------------------------ summaries

    def _paper(self, item_id) -> ai_summary.PaperInput:
        loaded = self.store.load_item(item_id)
        if loaded is None:
            raise ai_summary.SummaryInputError("item-missing")
        item, digest = loaded
        paper = ai_summary.PaperInput.from_item(item, item_id)
        # Keyed by the stored version, which the queue compares against.
        return dataclasses.replace(paper, content_sha256=digest)

    def _save_input_rejection(self, item_id, code: str, model: str, prompt: str) -> None:
        loaded = self.store.load_item(item_id)
        if loaded is None:
            return
        self.store.save_summary(
            {
                "item_id": item_id,
                "content_sha256": loaded[1],
                "model": model,
                "prompt_version": prompt,
                "created_at": self._now(),
                "state": "rejected",
                "rejection_codes": store.codes([f"input:{code}"], 32),
                "basis": "abstract",
                "cost_usd": 0,
            }
        )

    def _summarise(
        self,
        ai: _Ai,
        *,
        resummarise: bool = False,
        rejected_only: bool = False,
        limit: int | None = None,
    ) -> None:
        if ai.client is None:
            reason = ai.paused or "unavailable"
            self._notice(f"AI summaries paused: {reason}")
            if reason in NO_KEY_CODES or reason.startswith(NO_KEY_PREFIXES):
                # RESEARCH-LIVE: what the run would have summarised, had a key been set up.
                self.live["summaries_skipped_no_key"] = self._queue_size()
            if reason not in NOT_A_FAILURE:
                self.ai_failed = True
                self._error(f"summary:{reason}")
            return
        model = self.cfg.ai.models["summary"]
        try:
            prompt = ai_summary.load_prompt()
        except (ai_summary.SummaryInputError, OSError) as error:
            self._error(f"summary:{getattr(error, 'code', 'prompt-unreadable')}")
            self.ai_failed = True
            return
        queue_args = {"model": model, "prompt_version": prompt.version} if resummarise else {}
        self.live["summaries_queue"] = self._queue_size(**queue_args)
        workers = self.cfg.ai.concurrency
        seen: list = []
        done = 0
        stop: str | None = None

        def submit_more(pool, running: dict) -> None:
            want = workers - len(running)
            if want <= 0 or stop is not None:
                return
            if limit is not None and done + len(running) >= limit:
                return
            if self._past("summaries"):
                return
            for item_id in self.store.summary_queue(
                want, rejected_only=rejected_only, offset_after=seen, **queue_args
            ):
                seen.append(item_id)
                try:
                    paper = self._paper(item_id)
                except ai_summary.SummaryInputError as error:
                    self._save_input_rejection(item_id, error.code, model, prompt.version)
                    self.counts["summaries"]["input_rejected"] += 1
                    continue
                future = pool.submit(
                    ai_summary.summarise, ai.client, paper, model=model, prompt=prompt,
                    now=self.deps.now,
                )  # fmt: skip
                running[future] = item_id

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="summary") as pool:
            running: dict[Future, Any] = {}
            submit_more(pool, running)
            while running:
                finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
                for future in finished:
                    running.pop(future)
                    try:
                        outcome = future.result()
                    except ai_summary.SummaryDeferred as error:
                        if stop is None:
                            stop = error.code
                        continue
                    except ai_summary.SummaryInputError as error:
                        self.counts["summaries"][f"input:{error.code}"] += 1
                        continue
                    self.summary_spend += outcome.record.cost_usd
                    if self.store.save_summary(outcome.record.as_row()):
                        self.counts["summaries"][outcome.record.state] += 1
                    done += 1
                    self._progress("summaries.item", self._run_progress())
                submit_more(pool, running)
        if stop is not None:
            self.ai_paused = stop
            if stop in CAP_CODES:
                self._notice(f"AI summaries paused: {stop}")
            else:
                self._error(f"summary:{stop}")
                self.ai_failed = True
        queue_after = self.store.queue_length(**queue_args)
        self.counts["summaries"]["queue_after"] = queue_after
        if stop is None and queue_after and self._past("summaries"):
            # RESEARCH-TIMEBOX: what is left waits for the next run; the finish keeps its time.
            self._notice("AI summaries paused: run time budget")
            self._time_budget_reached("summaries")

    # ------------------------------------------------------------------ literature intervals

    @contextlib.contextmanager
    def _sigint_cancels(self) -> Iterator[None]:
        """While open, SIGINT sets the cancel flag instead of raising KeyboardInterrupt, so a
        request in flight finishes and is recorded (CP2). Only the main thread can do this."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = signal.getsignal(signal.SIGINT)

        def cancel(signum, frame) -> None:
            self._cancel.set()

        signal.signal(signal.SIGINT, cancel)
        try:
            yield
        finally:
            signal.signal(
                signal.SIGINT, previous if previous is not None else signal.default_int_handler
            )

    @contextlib.contextmanager
    def _timed(self, stage: str) -> Iterator[None]:
        """Adds the stage's wall time (by `Deps.clock`) to `stage_seconds_<stage>`."""
        self._stage_started[stage] = self.deps.clock()
        try:
            yield
        finally:
            started = self._stage_started.pop(stage)
            self._stage_seconds[stage] += max(0.0, self.deps.clock() - started)

    def _stage_time(self, stage: str) -> float:
        """Seconds spent in `stage` so far, including the part still running."""
        spent = self._stage_seconds[stage]
        if stage in self._stage_started:
            spent += max(0.0, self.deps.clock() - self._stage_started[stage])
        return spent

    def _queue_size(self, **queue_args: Any) -> int:
        """The summary queue's length, for the progress counters only (best effort)."""
        try:
            return self.store.queue_length(**queue_args)
        except Exception:  # noqa: BLE001  counting never stops the job
            return 0

    def _progress(self, code: str, counts: Mapping[str, int]) -> None:
        """Report `counts` to the platform hook and, during a run, into the open run row.

        Batch codes (`BATCH_PROGRESS_CODES`) are dropped when the last report was less than
        `run_progress.MIN_INTERVAL_SECONDS` ago, so a fast step writes about once a second;
        step codes always go. Neither write can stop the job.
        """
        now = self.deps.clock()
        if (
            code in BATCH_PROGRESS_CODES
            and self._last_report is not None
            and 0 <= now - self._last_report < run_progress.MIN_INTERVAL_SECONDS
        ):
            return
        self._last_report = now
        if self.deps.progress is not None:
            try:
                self.deps.progress(code, dict(counts))
            except Exception:  # noqa: BLE001  reporting never stops the job
                self._notice("progress report failed")
        self._record_live(code)

    def _record_live(self, code: str) -> None:
        """`fetch_run.counts["live"]` of the open run: the stage and the run's counters."""
        stage = run_progress.stage_of(code)
        if self.run_id is None or self.store is None or stage is None:
            return
        live = {
            "stage": stage,
            "updated_at": self._now().isoformat(),
            "counts": self._run_progress(),
        }
        try:
            self.store.save_run_progress(self.run_id, live)
        except Exception:  # noqa: BLE001  the live counters are best effort
            self._notice("live progress record failed")

    def _run_progress(self) -> dict[str, int]:
        """RUN_PROGRESS_KEYS from the run's counters; integers only, no names or text."""

        def counter(name: str) -> Counter:
            # `get`, not `[]`: reading must not add empty sections to the report.
            return self.counts.get(name) or Counter()

        stored = Counter()
        for section in list(self.counts.values()):
            for key, value in section.items():
                if isinstance(key, str) and key.startswith("items_") and isinstance(value, int):
                    stored[key] += value
        requests = sum(v for v in counter("requests").values() if isinstance(v, int))
        if not requests and self._egress is not None:
            # While the sources run, the client's own counters (copied into the report after).
            requests = sum(int(v["requests"]) for v in self._egress.counters().values())
        vectors = counter("index")["chunks_written"] + self.live["index_written"]
        values = {
            "requests": requests,
            "fetched": sum(stored.values()),
            "new_items": stored["items_new"],
            "changed_items": stored["items_changed"],
            "retracted": counter("purged")["texts"],
            "chunks_indexed": vectors,
            "summaries_written": counter("summaries")["passed"],
            "summaries_rejected": counter("summaries")["rejected"],
            "sources_ok": self.ok_pairs,
            "sources_failed": self.network_failures + self.other_failures,
            "spend_microusd": spend.to_microusd(self.summary_spend + self.interval_spend),
            "known_items": stored["items_tagged"] + stored["items_unchanged"],
            "retractions_flagged": self.live["retractions_flagged"],
            "chunks_written": counter("chunks")["chunks"],
            "vectors_queue": self.live["vectors_queue"],
            "vectors_upserted": vectors,
            "summaries_queue": self.live["summaries_queue"],
            "summaries_skipped_no_key": self.live["summaries_skipped_no_key"],
            "failures": len(self.errors),
            "capped": int(bool(self.capped)),
            "new_items_cap": self.max_new_items or 0,
            "vectorise_cap": self.max_vectorise or 0,
            "sources_skipped_cap": self.windows_skipped,
            "windows_done": self.windows_done,
            "windows_total": self.windows_total,
            "download_bytes": self._egress.bytes_in if self._egress is not None else 0,
            "download_cap_bytes": self.cfg.max_download_bytes,
            "enrich_done": self.enrich_done,
            "enrich_total": self.enrich_total,
            "enrich_cap": self.enrich_cap,
            "details_backfilled": self.details_done,
            "sources_time_budget": int("sources" in self.time_paused),
            "chunks_time_budget": int("chunks" in self.time_paused),
            "vectors_time_budget": int("vectors" in self.time_paused),
            "summaries_time_budget": int("summaries" in self.time_paused),
        }
        seconds = {stage: self._stage_time(stage) for stage in TIMED_STAGES}
        for stage, spent in seconds.items():
            values[f"stage_seconds_{stage}"] = spent
        # Milliseconds per item, only once something was done: absent means "not measured".
        attempted = values["summaries_written"] + values["summaries_rejected"]
        for key, spent, done in (
            ("ms_per_new_item", seconds["sources"], values["new_items"]),
            ("ms_per_vector", seconds["vectors"], vectors),
            ("ms_per_summary", seconds["summaries"], attempted),
        ):
            if done > 0:
                values[key] = round(spent * 1000 / done)
        return {key: max(0, int(values[key])) for key in RUN_PROGRESS_KEYS if key in values}

    def _interval_progress(self, queued: int) -> dict[str, int]:
        """CP2 progress values, integers only. `excluded`: A-7 exclusions; `no_cue`: the rest
        of the items the pre-filter did not send; `sent`: items with at least one request."""
        counter = self.counts["intervals"]
        excluded = sum(
            count for key, count in counter.items() if key.startswith("prefilter:excluded-")
        )
        values = {
            "candidates": counter["candidates"],
            "excluded": excluded,
            "no_cue": counter["prefilter:no-cue"] + counter["prefilter:no-text"],
            "sent": counter["sent"],
            "passed": counter["passed"],
            "none_found": counter["none_found"],
            "rejected": counter["rejected"],
            "queued": queued,
            "spend_microusd": spend.to_microusd(self.interval_spend),
        }
        return {key: int(values[key]) for key in INTERVAL_PROGRESS_KEYS}

    def _interval_queue_args(self, scope: str, model: str) -> dict[str, Any]:
        if scope == "new":
            return {"scope": scope, "since": self._now() - INTERVAL_LOOKBACK}
        if scope == "reextract":
            return {
                "scope": scope,
                "extractor": interval_extract.PROMPT_VERSION,
                "model": model,
                "prefilter": interval_extract.PREFILTER_VERSION,
            }
        return {"scope": scope}

    def _interval_ids(self, queue_args: Mapping[str, Any]) -> Iterator[Any]:
        """The queue walked once, newest first, by keyset pages."""
        after = None
        while True:
            page = self.store.interval_queue(INTERVAL_PAGE, after=after, **queue_args)
            yield from (item_id for item_id, _ in page)
            if len(page) < INTERVAL_PAGE:
                return
            after = page[-1]

    def _interval_paper(
        self, item_id, catalogue: interval_phrases.TermCatalogue
    ) -> interval_extract.IntervalPaper | None:
        """The item as the extractor reads it, keyed by its stored version; None (counted)
        when it cannot be read or offered."""
        counter = self.counts["intervals"]
        loaded = self.store.load_item(item_id)
        if loaded is None:
            counter["input:item-missing"] += 1
            return None
        item, digest = loaded
        listed = self.store.item_exam_topics(item_id)
        try:
            item = dataclasses.replace(item, topics=frozenset(listed))
            paper = interval_extract.IntervalPaper.from_item(
                item, item_id, catalogue, summary_design=self.store.summary_design(item_id, digest)
            )
            paper = dataclasses.replace(paper, content_sha256=digest)
        except (interval_extract.IntervalInputError, normalise.InvalidItem) as error:
            counter[f"input:{error.code}"] += 1
            return None
        if set(paper.topic_keys) != set(listed):
            # A tag the catalogue does not know would keep the item queued after every reading,
            # paying again each run: refuse it instead.
            counter["input:topic-not-in-catalogue"] += 1
            return None
        return paper

    def _save_interval(self, extraction, mentions=()) -> bool:
        try:
            self.store.save_interval_extraction(
                extraction.as_row(), [mention.as_row() for mention in mentions]
            )
        except StoreError as error:
            self.counts["intervals"][f"save:{error.code}"] += 1
            self._error(f"intervals:save-{error.code}")
            return False
        return True

    def _intervals(
        self,
        ai: _Ai,
        topic_set: topics.TopicSet,
        *,
        scope: str = "new",
        dry_run: bool = False,
        limit: int | None = None,
        max_minutes: float | None = None,
    ) -> None:
        """Step 4b (10b in PANEL_EXAM_PLANNING): read the queue's items for interval mentions.

        `dry_run` runs the pre-filter only: it sends nothing, writes nothing and needs no key.
        Caps (the job's, the sub-cap, the month's) pause the step without counting as a failure;
        any other deferral leaves the rest queued and makes the command partial (§5.10).
        """
        if not dry_run:
            if not self.cfg.ai.intervals.enabled:
                return  # off (the default): no row, no count, no request
            if ai.client is None:
                reason = ai.paused or "unavailable"
                self.interval_paused = reason
                self._notice(f"Interval extraction paused: {reason}")
                if reason not in NOT_A_FAILURE:
                    self._error(f"intervals:{reason}")
                return
        try:
            catalogue = interval_catalogue(topic_set)
        except ValueError:
            self.interval_paused = "catalogue-invalid"
            self._error("intervals:catalogue-invalid")
            return
        prompt = None
        if not dry_run:
            try:
                prompt = interval_extract.load_prompt()
            except (interval_extract.IntervalInputError, OSError) as error:
                code = getattr(error, "code", "prompt-unreadable")
                self.interval_paused = code
                self._error(f"intervals:{code}")
                return
        counter = self.counts["intervals"]
        model = self._interval_model()
        queue_args = self._interval_queue_args(scope, model)
        budget = self.deadlines["intervals"] if max_minutes is None else max_minutes
        workers = self.cfg.ai.concurrency
        queued_at_start = self.store.interval_queue_length(**queue_args)
        self._progress("intervals.start", self._interval_progress(queued_at_start))

        def left() -> int:
            return max(queued_at_start - counter["candidates"], 0)

        stop: str | None = None
        items = self._interval_ids(queue_args)
        exhausted = False

        def more() -> bool:
            return (
                not exhausted
                and stop is None
                and not self._cancel.is_set()
                and (limit is None or counter["candidates"] < limit)
                and self._elapsed_minutes() < budget
            )

        def consider(pool: ThreadPoolExecutor, running: dict, item_id) -> None:
            counter["candidates"] += 1
            if counter["candidates"] % INTERVAL_BATCH == 0:
                self._progress("intervals.item_batch", self._interval_progress(left()))
            paper = self._interval_paper(item_id, catalogue)
            if paper is None:
                return
            decision = interval_extract.prefilter(paper, catalogue)
            counter[f"prefilter:{decision.code}"] += 1
            if not decision.send:
                if not dry_run:
                    self._save_interval(interval_extract.no_cue_extraction(paper, self.deps.now))
                return
            if dry_run:
                return
            future = pool.submit(
                interval_extract.extract, ai.client, paper, catalogue=catalogue, model=model,
                prompt=prompt, now=self.deps.now,
            )  # fmt: skip
            running[future] = item_id

        def finish(future: Future) -> str | None:
            """Store one finished request; the deferral code when it was deferred."""
            try:
                outcome = future.result()
            except interval_extract.IntervalDeferred as deferred:
                self.interval_spend += deferred.cost_usd
                counter["requests"] += deferred.requests
                counter["sent"] += 1 if deferred.requests else 0
                counter[f"deferred:{deferred.code}"] += 1
                return deferred.code
            except interval_extract.IntervalInputError as error:
                counter[f"input:{error.code}"] += 1
                return None
            extraction = outcome.extraction
            self.interval_spend += extraction.cost_usd
            counter["requests"] += outcome.requests
            counter["sent"] += 1 if outcome.requests else 0
            if self._save_interval(extraction, outcome.mentions):
                counter[extraction.state] += 1
                counter["mentions"] += len(outcome.mentions)
                for code in extraction.rejection_codes:
                    counter[f"rejected:{code}"] += 1
            return None

        with (
            self._sigint_cancels(),
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix="intervals") as pool,
        ):
            running: dict[Future, Any] = {}
            while True:
                while more() and len(running) < workers:
                    item_id = next(items, None)
                    if item_id is None:
                        exhausted = True
                        break
                    consider(pool, running, item_id)
                if not running:
                    break
                finished, _ = wait(
                    list(running), timeout=_WAIT_SECONDS, return_when=FIRST_COMPLETED
                )
                for future in finished:
                    running.pop(future)
                    code = finish(future)
                    if code is not None and stop is None:
                        stop = code
                        if code in INTERVAL_CAP_CODES:
                            self._progress("intervals.cap_reached", self._interval_progress(left()))
        queued = self.store.interval_queue_length(**queue_args)
        counter["queue_after"] = queued
        counter["spend_microusd"] = spend.to_microusd(self.interval_spend)
        if self._cancel.is_set():
            self.interval_paused = "interrupted"
            self._error("interrupted")
        elif stop is not None:
            self.interval_paused = stop
            if stop in INTERVAL_CAP_CODES:
                self._notice(f"Interval extraction paused: {stop}")
            else:
                self._error(f"intervals:{stop}")
        elif queued and self._elapsed_minutes() >= budget:
            self._notice("Interval extraction paused: run time budget")
            self._time_budget_reached("intervals")
        self._progress("intervals.done", self._interval_progress(queued))

    # ------------------------------------------------------------------ commands

    def _preflight(self) -> None:
        self._started = self.deps.clock()
        self._open_store()
        if not self.store.try_lock():
            raise JobError("run-in-progress", EXIT_UNAVAILABLE)
        # RESEARCH-LIVE M1: the lock holder knows every open run row is a killed process's, so
        # the dashboard never shows one as running while this command holds the lock.
        self.store.close_stale_runs(self._now())

    def _finish(self, report: Report, *, outcome_override: str | None = None) -> Report:
        report.error_codes = store.codes(self.errors)
        report.notices = list(self.notices)
        report.counts = {
            name: dict(sorted(counter.items())) for name, counter in sorted(self.counts.items())
        }
        if outcome_override is not None:
            report.outcome = outcome_override
        return report

    def run(
        self,
        *,
        backfill_years: int | None = None,
        max_new_items: int | None = None,
        max_vectorise: int | None = None,
        max_enrich: int | None = None,
    ) -> Report:
        """The daily run. `max_new_items` and `max_vectorise` (the platform's `run_now` params)
        replace research.json's `run.max_new_items_per_run` and `run.max_vectorise_per_run`
        for this run only."""
        report = Report("run")
        self.backfill_years = self.cfg.backfill_years if backfill_years is None else backfill_years
        if max_new_items is not None:
            self.max_new_items = max_new_items
        if max_vectorise is not None:
            self.max_vectorise = max_vectorise
        if max_enrich is not None:
            self.max_enrich = max_enrich
        try:
            topic_set = self._topics()
            self._preflight()
            self._verify_model()
            qdrant = self._qdrant()
            self._check_qdrant(qdrant)
            self.store.sync_sources([source.row() for source in topics.SOURCES])
            self.store.sync_topics(topic_set.rows(self.cfg.disabled_groups))
            self.enabled = self.store.enabled_sources()
            ai = self._setup_ai()
            self.ai_paused = ai.paused
            # RESEARCH-TIMEBOX: the interval reading keeps its share only when it will run.
            self.deadlines = stage_deadlines(
                self.cfg.max_minutes,
                intervals=self.cfg.ai.intervals.enabled and ai.client is not None,
            )
            if self.cfg.max_minutes > MAX_RUN_MINUTES:
                self._notice(f"run time budget limited to {MAX_RUN_MINUTES} minutes")
            if ai.client is not None:
                # One key check a run; the dashboard shows it from the run record (§6.6).
                self.key_report = self._key_info(ai.client)
                if not self.key_report["checked"]:
                    self._notice(f"key check failed: {self.key_report['error']}")
            self.run_id = self.store.open_run(self._now())
            report.run_id = self.run_id
            self._progress("run.start", self._run_progress())
            try:
                self._run_steps(topic_set, qdrant, ai)
            except KeyboardInterrupt:
                self._error("interrupted")
                self._close_run("failed")
                raise
            except JobError as error:
                self._error(error.code)
                self._close_run("failed")
                raise
            except Exception:
                self._error("run-error")
                try:
                    self._close_run("failed")
                except Exception:  # noqa: BLE001,S110 (the original error matters)
                    pass
                raise
            outcome = self._outcome()
            self._close_run(outcome)
            report.outcome = outcome
            report.exit_code = self._exit_code(outcome)
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def _run_steps(self, topic_set: topics.TopicSet, qdrant: index.QdrantClient, ai: _Ai) -> None:
        cursors = self.store.cursors()
        client = EgressClient(
            transport=self.deps.egress_transport,
            sleep=self.deps.egress_sleep or self.deps.sleep,
            now=self.deps.now,
            prior_today=self.store.prior_today(self._now()),
            max_bytes=self.cfg.max_download_bytes,
            recorder=lambda record: self.store.record_outbound(self.run_id, record),
        )
        self._egress = client
        self.enrich_cursor = self._clean_cursors(self.store.enrich_cursors())
        self.details_cursor = self._clean_details_cursors(self.store.details_cursors())
        self.windows_total = self._plan_windows(topic_set, cursors)
        with self._timed("sources"):
            self._pubmed(client, topic_set, cursors)
            self._ctgov(client, topic_set, cursors)
            self._preprints(client, topic_set, cursors)
            self._corrections(client, cursors)
            self._enrich(client)
            self._details(client)
            self._link_versions()
        for code in sorted(self.capped):
            self._notice(f"run limit reached: {code}; the next run continues from here")
        reached = False
        for host, values in client.counters().items():
            if values["requests"]:
                self.counts["requests"][host] += values["requests"]
            reached = reached or values["ok"] > 0
        if not reached and self.network_failures and not self.other_failures:
            # Nothing reached any source: no network (§3.6). Nothing moved.
            raise JobError("network-unavailable", EXIT_UNAVAILABLE)
        self._progress("run.sources", self._run_progress())
        with self._timed("chunks"):
            self._remove_hidden(qdrant)
            self._chunk()
        with self._timed("vectors"):
            self._index(qdrant, ai)
        for code in (VECTORISE_CAP, TIME_BUDGET):
            if code in self.capped:
                self._notice(f"run limit reached: {code}; the next run continues from here")
        purged = self.store.purge_removed()
        for name, value in purged.items():
            self.counts["purged"][name] += value
        self._progress("run.index", self._run_progress())
        with self._timed("summaries"):
            self._summarise(ai)
        self._progress("run.summaries", self._run_progress())
        # Step 10b (PANEL_EXAM_PLANNING §5.1): after the summaries, within what they left.
        self._intervals(ai, topic_set)
        if self._cancel.is_set():
            # SIGINT during the step: the requests in flight are recorded; nothing more is
            # written and the run closes as partial (exit 2).
            return
        self.counts["retention"]["outbound_deleted"] += self.store.prune_outbound(self._now())
        for name, value in self.store.prune_run_records().items():
            self.counts["retention"][f"{name}_deleted"] += value
        self._progress("run.done", self._run_progress())

    def _close_run(self, outcome: str) -> None:
        if self.run_id is None or self.store is None:
            return
        counts = {name: dict(counter) for name, counter in self.counts.items()}
        if getattr(self, "details_openalex", None):
            counts["openalex_budget"] = self.details_openalex
        if self.key_report is not None:
            counts["openrouter_key"] = self.key_report
        counts["ai_state"] = {"enabled": self.cfg.ai.enabled, "paused": self.ai_paused}
        # RESEARCH-LIVE: the final stage counters, as the dashboard's library panel reads them.
        counts["progress"] = self._run_progress()
        # RESEARCH-BATCH: whether a per-run cap stopped part of the work, and the caps used.
        counts["batch"] = {
            "capped": bool(self.capped),
            "reasons": sorted(self.capped),
            "max_new_items": self.max_new_items,
            "max_vectorise": self.max_vectorise,
            "max_download_mb": self.cfg.max_download_mb,
            "max_enrich": self.max_enrich,
            # RESEARCH-TIMEBOX: the minutes this run had and the steps its budget stopped.
            "max_minutes": int(self.deadlines["budget"]),
            "time_paused": sorted(self.time_paused),
        }
        # RESEARCH-BATCH-2: where each enrichment backlog continues next run (None: its start).
        cursor = {**self.enrich_cursor, **self._enrich_next}
        counts["enrich_cursor"] = {name: cursor.get(name) for name in ENRICH_QUEUES}
        # RESEARCH-LIBRARY-DETAILS: where each details queue continues next run.
        details = {**self.details_cursor, **self._details_next}
        counts["details_cursor"] = {name: details.get(name) for name in store.DETAIL_GROUPS}
        # The evidence list's "paused" state (§5.6) reads this from the latest run record.
        counts["interval_state"] = {
            "enabled": self.cfg.ai.intervals.enabled,
            "paused": self.interval_paused,
        }
        self.store.close_run(
            self.run_id,
            finished_at=self._now(),
            outcome=outcome,
            counts=counts,
            error_codes=self.errors,
            ctgov_data_timestamp=self._ctgov_stamp,
        )

    def _outcome(self) -> str:
        if self.errors:
            return "partial"
        return "done"

    def _exit_code(self, outcome: str) -> int:
        return EXIT_DONE if outcome == "done" else EXIT_PARTIAL

    def resummarise(self, *, rejected_only: bool = False, limit: int | None = None) -> Report:
        """Summaries for the configured model and current prompt version, within the caps."""
        report = Report("resummarise")
        try:
            self._preflight()
            ai = self._setup_ai()
            self._summarise(ai, resummarise=True, rejected_only=rejected_only, limit=limit)
            self._progress("resummarise.done", self._run_progress())
            report.outcome = "partial" if self.errors else "done"
            report.exit_code = self._exit_code(report.outcome)
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def dry_run(self, *, backfill_years: int | None = None) -> Report:
        """The plan: windows, queue and spend. Sends nothing, loads no model, writes nothing."""
        report = Report("run --dry-run")
        years = self.cfg.backfill_years if backfill_years is None else backfill_years
        try:
            topic_set = self._topics()
            self._started = self.deps.clock()
            self._open_store()
            cursors = self.store.cursors()
            today = self._today()
            enabled = topic_set.queries(self.cfg.disabled_groups)
            backfill = today - timedelta(days=365 * years or OVERLAP_DAYS)
            plan: dict[str, Any] = {}
            for source in (pubmed.SOURCE_ID, ctgov.SOURCE_ID):
                starts = [
                    window_start(cursors.get((source, key)), today, backfill) for key in enabled
                ]
                plan[source] = {
                    "topics": len(enabled),
                    "first_run_topics": sum((source, key) not in cursors for key in enabled),
                    "windows": sum(len(pieces(s, today, YEAR_PIECE_DAYS)) for s in starts),
                    "longest_window_days": max(((today - s).days + 1 for s in starts), default=0),
                }
            months = self.cfg.preprint_backfill_months
            feed_backfill = months_before(today, months) if months else today - timedelta(2)
            for source, backfill_start, size in (
                (biorxiv.SOURCE_ID, feed_backfill, FEED_PIECE_DAYS),
                (crossref.SOURCE_ID, today - timedelta(OVERLAP_DAYS), FEED_PIECE_DAYS),
            ):
                start = window_start(cursors.get((source, "*")), today, backfill_start)
                plan[source] = {
                    "windows": len(pieces(start, today, size)),
                    "window_days": (today - start).days + 1,
                }
            choice = config.choose_key(self.cfg, **self._lab_key_kwargs())
            if choice.notice:
                self._notice(choice.notice)
            prices = self._load_prices()
            guard = spend.SpendGuard(
                spend.PostgresLedger(self._ledger_connection()), self.cfg.ai.caps, now=self.deps.now
            )
            try:
                again: int | str = self.store.queue_length(
                    model=self.cfg.ai.models["summary"],
                    prompt_version=ai_summary.load_prompt().version,
                )
            except (ai_summary.SummaryInputError, OSError) as error:
                again = getattr(error, "code", "prompt-unreadable")
            report.details = {
                "plan": plan,
                "ai": {
                    "enabled": self.cfg.ai.enabled,
                    "key_source": choice.source,
                    "key_problem": choice.reason,
                    "summary_model": self.cfg.ai.models["summary"],
                    "prices_fresh": bool(prices and prices.fresh(self._now())),
                    "spend": guard.status(),
                    "summary_queue": self.store.queue_length(),
                    "resummarise_queue": again,
                    "pending_chunks": self.store.pending_chunks(),
                    "intervals_enabled": self.cfg.ai.intervals.enabled,
                    "interval_queue": self.store.interval_queue_length(
                        scope="new", since=self._now() - INTERVAL_LOOKBACK
                    ),
                },
                "sends": "nothing (dry run)",
            }
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def status(self) -> Report:
        """Counts and ages only (§8): no title, abstract, identifier or summary text."""
        report = Report("status")
        try:
            self._open_store()
            report.details = {"status": self._status_data()}
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def _status_data(self) -> dict[str, Any]:
        """`status` and the shared half of `verify`: counts, spend, queue, ZDR, key limit."""
        now = self._now()
        data = self.store.status(now)
        choice = config.choose_key(self.cfg, **self._lab_key_kwargs())
        if choice.notice:
            self._notice(choice.notice)
        guard = spend.SpendGuard(
            spend.PostgresLedger(self._ledger_connection()), self.cfg.ai.caps, now=self.deps.now
        )
        prices = self._load_prices()
        try:
            pending_ledger = len(spend.JsonlLedger(self.cfg.ledger_file).records())
        except spend.SpendError as error:
            pending_ledger = error.code
        try:
            gate = index.load_parity_gate(self.cfg.home, model=self.cfg.ai.models["embed_bulk"])
            parity = {"passed": True, "checked_at": gate.checked_at}
        except index.ParityGateError as error:
            parity = {"passed": False, "code": error.code}
        data["ai"] = {
            "enabled": self.cfg.ai.enabled,
            "key_source": choice.source,
            "key_problem": choice.reason,
            "key": self._key_report(choice.key),
            "models_refused": self._refused_models(prices, self._wanted_models()),
            "spend": guard.status(),
            "price_table_age_hours": None
            if prices is None
            else round((now - prices.fetched_at).total_seconds() / 3600, 1),
            "price_table_fresh": bool(prices and prices.fresh(now)),
            "jsonl_ledger_rows": pending_ledger,
            "parity_gate": parity,
        }
        # §12: queue, readings, rejection codes and the parser-unparsed count. The interval
        # spend and its sub-cap are the `intervals-daily-cap` line of `ai.spend`.
        data["intervals"] = {
            "enabled": self.cfg.ai.intervals.enabled,
            "model": self._interval_model(),
            "daily_usd": str(self.cfg.ai.caps.intervals_daily_usd),
            **self.store.interval_status(since=now - INTERVAL_LOOKBACK),
        }
        data["config_file_present"] = self.cfg.config_file_present
        return data

    def verify(self) -> Report:
        """Integrity checks (§8, RT13). Exit 0 when every check passes; 3 when one fails (the
        failed checks are the error codes); 4 when PostgreSQL or Qdrant cannot be reached.

        Read-only: sends nothing to the literature services and spends nothing. The key check
        (`GET /api/v1/key`) is free and reports numbers only.
        """
        report = Report("verify")
        failed: list[str] = []
        checks: dict[str, Any] = {}
        try:
            self._open_store()
            checks["store"] = "ok"
            try:
                self._verify_model()
                checks["model_files"] = "ok"
            except JobError as error:
                failed.append(error.code)
                checks["model_files"] = error.code
            checks["qdrant"] = self._verify_qdrant(self._qdrant(), failed)
            data = self._status_data()
            refused = {
                model: refusal
                for model, refusal in data["ai"]["models_refused"].items()
                if model in self._job_models()
            }
            if self.cfg.ai.enabled and refused:
                failed.append("model-refused")
            if self.cfg.ai.enabled and not data["ai"]["price_table_fresh"]:
                failed.append("prices-stale")
            checks["status"] = data
            report.details = {"checks": checks}
            if failed:
                for code in failed:
                    self._error(code)
                report.outcome = "failed"
                report.exit_code = EXIT_CONFIG
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
            if checks:
                report.details = {"checks": checks}
        finally:
            self.close()
        return self._finish(report)

    def _verify_qdrant(self, qdrant: index.QdrantClient, failed: list[str]) -> dict[str, Any]:
        """Separation, version (RT13), alias, point parity and the payload allowlist."""
        out: dict[str, Any] = {}
        try:
            out["collections"] = len(index.check_separation(qdrant))
            version = index.server_version(qdrant)
            out["version"] = ".".join(str(part) for part in version)
            if version < QDRANT_MIN_VERSION:
                failed.append("qdrant-version-old")
            build = index.alias_target(qdrant)
            out["build"] = build
            if build is None:
                failed.append("qdrant-alias-missing")
                return out
            # Validation embeds nothing; the lazy embedder is never loaded.
            local = self.deps.embedder or _LazyEmbedder(embedding.model_directory(self.cfg.home))
            indexer = index.Indexer(lambda: self._connect(False), qdrant, local=local)
            problems = indexer.validate(build, self.store.conn)
            out["validate"] = problems or "ok"
            failed.extend(f"qdrant-{code}" for code in problems)
        except index.QdrantError as error:
            if error.code == "unreachable":
                raise JobError("qdrant-unavailable", EXIT_UNAVAILABLE) from None
            failed.append(f"qdrant-{error.code}")
            out["error"] = error.code
        return out

    def purge_ai(self, *, confirm: bool) -> Report:
        """Delete every stored AI summary (ADR-016 rollback). Without `confirm`, count only.

        The spend ledger stays. With AI still enabled, the next run summarises the queue again,
        which costs money; the report says so.
        """
        report = Report("purge-ai")
        try:
            self._preflight()
            before = self.store.summary_count()
            details: dict[str, Any] = {"summaries": before, "deleted": 0}
            if not confirm:
                self._error("confirm-required")
                report.outcome = "failed"
                report.exit_code = EXIT_CONFIG
            else:
                details["deleted"] = self.store.purge_ai()
                if self.cfg.ai.enabled:
                    self._notice(
                        "AI is still enabled: the next run summarises these papers again"
                        " within the caps. Set ai.enabled to false to stop that."
                    )
            details["queue_after"] = self.store.queue_length()
            report.details = details
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def intervals(self, *, mode: str | None = None, limit: int | None = None) -> Report:
        """The interval step on its own (PANEL_EXAM_PLANNING §5.1, `research.intervals`).

        `mode` None reads the daily queue (items new or changed in the last 30 days), as step
        10b of `run` does; "backfill" every exam-tagged item not read yet; "reextract" items not
        read by the current prompt and model (or pre-filter); "dry_run" runs the pre-filter over
        the backfill queue and counts: it sends nothing, writes nothing and needs no key, and it
        runs whether or not the feature is on. `limit` stops after that many items.

        Exit 3 `intervals-disabled` when `ai.intervals.enabled` is false (except a dry run).
        """
        if mode is not None and mode not in INTERVAL_MODES:
            raise ValueError("mode-invalid")
        dry = mode == "dry_run"
        scope = {"backfill": "backfill", "reextract": "reextract", "dry_run": "backfill"}.get(
            mode or "", "new"
        )
        report = Report("intervals" + (f" --{mode.replace('_', '-')}" if mode else ""))
        try:
            topic_set = self._topics()
            if dry:
                self._started = self.deps.clock()
                self._open_store()
                ai = _Ai()
            else:
                if not self.cfg.ai.intervals.enabled:
                    raise JobError("intervals-disabled", EXIT_CONFIG)
                self._preflight()
                ai = self._setup_ai()
            self._intervals(
                ai,
                topic_set,
                scope=scope,
                dry_run=dry,
                limit=limit,
                max_minutes=INTERVALS_MAX_MINUTES,
            )
            counter = self.counts.get("intervals", Counter())
            report.outcome = "partial" if self.errors else "done"
            report.exit_code = self._exit_code(report.outcome)
            report.details = {
                "intervals": {
                    "scope": scope,
                    "enabled": self.cfg.ai.intervals.enabled,
                    "paused": self.interval_paused,
                    "progress": self._interval_progress(int(counter.get("queue_after", 0))),
                }
            }
            if dry:
                report.details["sends"] = "nothing (dry run)"
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)

    def purge_intervals(self, *, confirm: bool) -> Report:
        """Delete every interval reading and mention (§12 rollback). Without `confirm`, count.

        The spend ledger stays. The owner's chosen evidence snapshots live in phi_local and are
        not touched. With the feature still on, the next run reads these papers again, which
        costs money; the report says so.
        """
        report = Report("purge-intervals")
        try:
            self._preflight()
            status = self.store.interval_status(since=self._now() - INTERVAL_LOOKBACK)
            details: dict[str, Any] = {
                "extractions": sum(status["extractions"].values()),
                "mentions": status["mentions"],
                "deleted": {"extractions": 0, "mentions": 0},
            }
            if not confirm:
                self._error("confirm-required")
                report.outcome = "failed"
                report.exit_code = EXIT_CONFIG
            else:
                details["deleted"] = self.store.purge_intervals()
                if self.cfg.ai.intervals.enabled:
                    self._notice(
                        "Interval extraction is still on: the next run reads these papers again"
                        " within the caps. Set ai.intervals.enabled to false to stop that."
                    )
            report.details = details
        except JobError as error:
            self._error(error.code)
            report.outcome = "failed"
            report.exit_code = error.exit_code
        finally:
            self.close()
        return self._finish(report)


# ---------------------------------------------------------------------- literature intervals


def interval_catalogue(topic_set: topics.TopicSet) -> interval_phrases.TermCatalogue:
    """The quote-term catalogue of the topic set the job runs with. For the repository topic
    file this equals `interval_phrases.load_catalogue()`; the quote-term extras of topics the set
    does not hold are left out. ValueError on an unusable vocabulary."""
    local: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for key, topic in topic_set.topics.items():
        if key.startswith("exam:"):
            local[key] = list(topic.query.get("local_match") or ())
            labels[key] = topic.label
    extras = {
        key: terms for key, terms in interval_phrases.QUOTE_TERM_EXTRAS.items() if key in local
    }
    return interval_phrases.TermCatalogue.build(local, labels, extras)


# ---------------------------------------------------------------------- item transforms


def _withdrawn(item: Item) -> Item:
    return _flag(item, "withdrawn", None, biorxiv.SOURCE_ID)


def _flag(item: Item, status: str, link: Link | None, source: str) -> Item:
    """The item with a status no lower than `status`, the notice link and its source."""
    new_status = item.status if _SEVERITY[item.status] >= _SEVERITY[status] else status
    links = item.links + ((link,) if link is not None else ())
    return dataclasses.replace(
        item,
        status=new_status,
        links=links,
        status_sources=tuple(set(item.status_sources) | {source}),
    )


def report_text(report: Report) -> str:
    return json.dumps(report.as_json(), indent=2, sort_keys=False, default=str)
