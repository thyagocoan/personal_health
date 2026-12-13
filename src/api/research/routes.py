"""The dashboard's research page and its `/v1/research/*` routes (RESEARCH-13).

Design: docs/architecture/RESEARCH_LAYER.md §6.1–§6.6 and §8. Mounted by `api.local_sync` on
the owner app only (loopback, Host and Origin checks there and through `owner_check`).

- Reads `<profile>\\storage\\research-ui.json` (`config.load_ui`) on each request, cached by
  file stamp. Without the file the routes answer 503 with `storage: "not_configured"`; the
  rest of the dashboard is unaffected, and nothing here runs at start-up.
- Connects to `phi_research` as `phi_research_ui` only, one short connection a request.
  Before the first use, and again after any connection failure, the database identity and
  the migration checksums are checked (`Store.check_identity`, `check_migrations`).
- Every 503 carries a fixed reason code and never text from an exception or the driver.
- Ask AI: one `SpendGuard` and one `ModelClient` for the process, so the caps hold across
  requests; the key is `<profile>\\storage\\secrets\\openrouter-ask-key`, the price table is
  the one the daily job keeps in the research home. Any failure that is not an `AskError` is
  a 503 `ai_unavailable` with a code only.
- AI usage (HEALTH-05, HEALTH_PAGE_AND_CHAT §2.4, §3): `GET /v1/research/usage?days=1..90`, the
  questions spend, requests and cost by UTC day and group, and the newest 50 `model_request`
  rows. Only counts, models, providers, costs and outcomes are selected: the table has no text,
  and its item IDs are not read either.
- Research chat (CHAT-04, §7.3): `POST /v1/research/chat` runs `chat.ChatService` with the same
  `SpendGuard` and `ModelClient` as Ask AI, so the questions caps cover both. The turn-token key
  lives as long as the process, across configuration reloads. `chat.enabled` (with
  `ai.enabled`) and `chat.max_turns` are re-read with the file; any failure that is not a
  `ChatError` is a 503 `ai_unavailable` with a code only. Neither the question nor the history
  is logged or echoed.
- Literature intervals (EXAMS-09, PANEL_EXAM_PLANNING §5.6, §8):
  `GET /v1/research/topics/{exam topic}/intervals?limit=1..50`, `ui_store.intervals`. The 503s
  are the ones above; an unknown or disabled topic is 404.
- Owner data (Phase B) is not built: any `owner_data` is refused with 403, `sharing_stopped`
  while the process's stop latch holds (`share_switch.py`; set by `POST
  /v1/research/stop-sharing` here or by the System page's `POST /sharing/stop`) and
  `owner_data_off` otherwise. The switch file is re-read on each such request (M4). With
  PostgreSQL the dashboard gives the latch its persistence hook (ASK_ME M2a, ASKME-09): the
  stop is saved and lasts until the owner resumes sharing on the Ask me page or the System
  page; without it (or when saving failed) it lasts until the dashboard restarts. The
  stop-sharing response says which (`until`, `saved`, `text`).
- The usage route also carries Ask me's spend (`askme_spend`, ASK_ME §9.2), read from the same
  ledger in the same transaction; Ask me has no app cap.
- Library list (RESEARCH-LIBRARY-LIST): `GET /v1/research/library/items`, every stored record
  50 at a time (keyset cursor) with its public metadata and processing state, and per-stage
  totals on the first page (`ui_store.library_items`), reused for 15 s per filter unless the
  request carries `X-Research-Refresh: 1`. Read-only, as `phi_research_ui`. A page has 5 s
  (503 `{"research": "list_timeout"}` past it); totals have 2 s, then an estimate. Known limits:
  the title filter is a substring scan (no title index); a stage filter reads every record,
  and its first page computes the per-record states twice (page and totals); added dates are
  UTC days; authors and sponsors of papers stored before 0009 arrive a batch per daily run, so
  until then they read `details_state: null`.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import (
    ask,
    chat,
    config,
    embedding,
    index,
    model_client,
    search,
    share_switch,
    spend,
    ui_store,
)
from .store import BorrowedConnection, Store, StoreError

PAGE_DIRECTORY = Path(__file__).resolve().parents[1]
PAGES = {
    "/research": ("research_ui.html", "text/html"),
    "/research.js": ("research_ui.js", "text/javascript"),
    "/research.css": ("research_ui.css", "text/css"),
    "/research-chat.js": ("research_chat.js", "text/javascript"),
}
UNAVAILABLE_DETAIL = "Research index unavailable"
RETRY_AFTER_SECONDS = 5
MAX_SEARCH_BYTES = 8 * 1024
MAX_MARK_BYTES = 256
MAX_ASK_BYTES = 16 * 1024
MAX_CHAT_BYTES = 64 * 1024  # §7.3
# SEC-FIX-1 L-3: a request body that has not arrived by then is answered 408, as
# owner_request.read_body does for the record uploads.
BODY_TIMEOUT_SECONDS = 20
SEARCH_KEYS = frozenset({"q", "filters", "limit"})
USAGE_DAYS_DEFAULT = 30
USAGE_DAYS_MAX = 90
USAGE_RECENT = 50
# §2.4 groups. A price-list refresh is none of them: it is reported as "other".
USAGE_GROUPS = (
    ("questions", spend.QUESTION_FEATURES),
    # ASK_ME §9.2: Ask me, uncapped, reported on its own.
    ("askme", spend.ASKME_FEATURES),
    ("summaries", frozenset({"summary"})),
    ("embeddings", frozenset({"embed_bulk"})),
)
USAGE_GROUP_ORDER = ("questions", "askme", "summaries", "embeddings", "other")
# CONT-08c: after a failed refresh of the dashboard's own price file (container mode), no new
# attempt for 10 minutes; the existing file is used meanwhile.
PRICE_RETRY_SECONDS = 600
# Phase B (CHATB-05) adds the owner-data path of the chat; until then `owner_data` is refused
# whatever the switch says, and the status reports it off.
OWNER_DATA_BUILT = False
# `POST /v1/research/stop-sharing` (ASK_ME M2a). Unsigned: for HS-BATCH-3.
STOPPED_UNTIL_RESUMED_TEXT = (
    "Sharing is stopped on this PC. It stays stopped, also after a restart, until you resume it "
    "on the Ask me page or the System page."
)
STOPPED_UNTIL_RESTART_TEXT = (
    "Sharing is stopped on this PC, but the stop could not be saved, so it ends when the "
    "dashboard restarts, which can happen after an update or a crash."
)
# research.topic.topic_key (0002_corpus.sql).
TOPIC_KEY = re.compile(r"(exam|activity|goal|custom):[a-z0-9_]{1,64}")
# `GET /v1/research/library` (RESEARCH-LIVE). The page polls it every few seconds during a run,
# so the library totals and the Qdrant count are reused for this long; the run part is always
# read fresh. The Qdrant count has its own short timeout, so a stuck index cannot hold the page.
LIBRARY_TOTALS_SECONDS = 15.0
LIBRARY_QDRANT_TIMEOUT_SECONDS = 3.0
# The page's "Refresh counts" button sends this header (value "1") to read the totals now,
# skipping the reuse above; the polls never send it. The route takes no query string.
LIBRARY_REFRESH_HEADER = "x-research-refresh"
# RESEARCH-LIBRARY-LIST: at most this many filters' totals are kept for reuse.
LIST_TOTALS_KEPT = 32
# A page that took longer than ui_store.LIST_PAGE_TIMEOUT_MS (RESEARCH-LIBRARY-DETAILS M2).
LIST_TIMEOUT_BODY = {"detail": "Research library list took too long", "research": "list_timeout"}
# `search.mode`: what a search would use now, from the index and the local model state.
LIBRARY_MODEL_STATES = ("present", "missing", "not_configured")
LIBRARY_QDRANT_STATES = ("ok", "no_collection", "not_configured", "unavailable")

# Reasons in the `storage` field of a 503, as the health pages use it (LOCAL_STORAGE §1.4),
# plus the research-only ones.
NOT_CONFIGURED = "not_configured"
CONFIG_INVALID = "config_invalid"
DISABLED = "disabled"
STARTING = "starting"
SCHEMA_BEHIND = "schema_behind"
WRONG_DATABASE = "wrong_database"
UNAVAILABLE = "unavailable"
_SQLSTATE_REASONS = {
    "57P01": STARTING,
    "57P02": STARTING,
    "57P03": STARTING,
    "53300": STARTING,
    "3D000": WRONG_DATABASE,
    "3F000": SCHEMA_BEHIND,
    "42P01": SCHEMA_BEHIND,
    "42703": SCHEMA_BEHIND,
    "42883": SCHEMA_BEHIND,
    "28000": CONFIG_INVALID,
    "28P01": CONFIG_INVALID,
}
_STORE_REASONS = {
    "identity-missing": WRONG_DATABASE,
    "identity-class-mismatch": WRONG_DATABASE,
    "migrations-ahead": SCHEMA_BEHIND,
    "migrations-pending": SCHEMA_BEHIND,
    "migrations-drift": SCHEMA_BEHIND,
}


class ResearchUnavailable(Exception):
    """The research store cannot answer; `reason` is one of the fixed codes above."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class BadRequest(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def database_reason(error: BaseException) -> str:
    """A reason code from a psycopg error: the SQLSTATE and the class only, never the text."""
    sqlstate = getattr(error, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate in _SQLSTATE_REASONS:
        return _SQLSTATE_REASONS[sqlstate]
    import psycopg

    if isinstance(error, psycopg.OperationalError | psycopg.InterfaceError) and (
        sqlstate is None or sqlstate.startswith("08")
    ):
        return STARTING
    return UNAVAILABLE


def unavailable_response(reason: str) -> JSONResponse:
    headers = {"Retry-After": str(RETRY_AFTER_SECONDS)} if reason == STARTING else None
    return JSONResponse(
        {"detail": UNAVAILABLE_DETAIL, "research": "store-unavailable", "storage": reason},
        status_code=503,
        headers=headers,
    )


def _stamp(path: Path | None) -> tuple | None:
    if path is None:
        return None
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def askme_key(
    cfg: config.UiConfig,
    *,
    environ: Mapping[str, str] | None = None,
    fallback: Callable[[], model_client.ApiKey | None] | None = None,
) -> model_client.KeySelection:
    """The Ask me key for this configuration (ASK_ME C3, M1; CONTAINER_PLATFORM §4.10).

    `UiConfig.askme_key_file` (container mode only) first, then the shared Ask key file
    `UiConfig.ask_key_file`; `fallback` (host only) when neither file is present. Container mode
    is on when the process says so or the configuration was loaded in it, so no fallback can run
    there. Returns the key and its source only: never a key label (CONT-08b).
    """
    container = config.container_mode(environ) or cfg.container
    return model_client.select_askme_key(
        cfg.askme_key_file, cfg.ask_key_file, container_mode=container, fallback=fallback
    )


# ---------------------------------------------------------------------- process state


class ResearchRuntime:
    """What the routes share in one process: configuration, readiness, search and Ask AI.

    Tests inject `connect` (returns a psycopg connection as `phi_research_ui`), `qdrant`,
    `embedder`, `model_transport`, `now`, `clock` and `share_latch`; production builds them
    from the file and uses the process's `share_switch.LATCH`.
    """

    def __init__(
        self,
        profile: Path,
        *,
        checkout: Path = config.CHECKOUT,
        connect: Callable[[], Any] | None = None,
        qdrant: index.QdrantClient | None = None,
        embedder: Any = None,
        model_transport: model_client.Transport | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] | None = None,
        share_latch: share_switch.StopLatch | None = None,
        medicine_terms: ask.ListedTerms | None = None,
    ):
        self.profile = Path(profile)
        # EXT-18: the owner's listed medicine names, an opaque zero-argument callable from the
        # dashboard (`medicines.MedicineTerms`); research code imports no local store (HC6).
        self.medicine_terms = medicine_terms
        self._checkout = checkout
        self._connect_override = connect
        self._qdrant_override = qdrant
        self._embedder_override = embedder
        # ASKME-09b: one e5 copy per process and model directory (`load_embedder`).
        self._embedder_lock = threading.Lock()
        self._embedders: dict[Any, Any] = {}
        self._model_transport = model_transport
        self.now = now
        self._clock = clock
        self._lock = threading.RLock()
        self._config: config.UiConfig | None = None
        self._config_stamp: tuple | None = None
        self._config_error: str | None = None
        self._ready = False
        self._searcher: search.Searcher | None = None
        self._searcher_key: tuple | None = None
        self.guard: spend.SpendGuard | None = None
        self._client: model_client.ModelClient | None = None
        self._client_stamp: tuple | None = None
        self._prices_stamp: tuple | None = None
        self._price_failed_at: float | None = None  # CONT-08c: last failed price refresh
        self._ask: ask.AskService | None = None
        self._ask_key: tuple | None = None
        self._chat: chat.ChatService | None = None
        self._chat_key: tuple | None = None
        # One turn-token key for the process (§7.5): a configuration reload rebuilds the chat
        # service but keeps the open conversations valid; a restart ends them.
        self._signer = chat.TurnSigner(clock=clock or time.time)
        self.share_switch = share_switch.OwnerDataSwitch(
            self.profile, checkout=checkout, latch=share_latch or share_switch.LATCH
        )
        # RESEARCH-LIVE: the library totals with the monotonic time they were read, per config.
        self._library: tuple[float, config.UiConfig, dict[str, Any]] | None = None
        # RESEARCH-LIBRARY-LIST: the list's totals per filter, with the time they were read.
        self._list_totals: dict[tuple, tuple[float, config.UiConfig, dict[str, Any]]] = {}

    # ---- configuration

    def config(self) -> config.UiConfig:
        """The current `research-ui.json`, re-read when the file changes.

        The stamp is taken from the file `config.load_ui` reads: `<profile>\\storage` on the
        host, `config-ui/research-ui.json` in container mode (CONT-08c).
        """
        if config.container_mode():
            path = Path(config.CONTAINER.ui_config) / config.UI_CONFIG_FILE
        else:
            path = config.ui_config_path(self.profile)
        stamp = _stamp(path)
        with self._lock:
            if stamp is not None and stamp == self._config_stamp:
                if self._config is None:
                    raise ResearchUnavailable(self._config_error or CONFIG_INVALID)
                return self._config
            if stamp is None:
                self._reset(None, None, NOT_CONFIGURED)
                raise ResearchUnavailable(NOT_CONFIGURED)
            try:
                loaded = config.load_ui(self.profile, checkout=self._checkout)
            except config.ConfigError as error:
                reason = NOT_CONFIGURED if error.code == "ui-config-missing" else CONFIG_INVALID
                self._reset(None, stamp, reason)
                raise ResearchUnavailable(reason) from None
            self._reset(loaded, stamp, None)
            return loaded

    def _reset(self, loaded, stamp, error: str | None) -> None:
        self._config, self._config_stamp, self._config_error = loaded, stamp, error
        self._ready = False
        self._searcher = None
        self._ask = None
        self._chat = None
        if loaded is not None and self.guard is not None:
            self.guard.caps = loaded.ai.caps

    def enabled_config(self) -> config.UiConfig:
        cfg = self.config()
        if not cfg.enabled:
            raise ResearchUnavailable(DISABLED)
        return cfg

    # ---- database

    def connect(self):
        """A new autocommit connection as `phi_research_ui`, used as a context manager."""
        if self._connect_override is not None:
            return self._connect_override()
        import psycopg

        cfg = self.enabled_config()
        try:
            conninfo = cfg.database.conninfo()
        except config.ConfigError:
            raise ResearchUnavailable(CONFIG_INVALID) from None
        return psycopg.connect(conninfo, autocommit=True)

    def ready(self) -> config.UiConfig:
        """The configuration, after the identity and migration checks (once per process)."""
        cfg = self.enabled_config()
        if self._ready:
            return cfg
        try:
            with self.connect() as conn:
                checker = Store(conn)
                checker.check_identity(cfg.data_class)
                checker.check_migrations()
        except StoreError as error:
            raise ResearchUnavailable(_STORE_REASONS.get(error.code, UNAVAILABLE)) from None
        except ResearchUnavailable:
            raise
        except Exception as error:  # noqa: BLE001  psycopg or socket; only the class is read
            raise ResearchUnavailable(self.failure_reason(error)) from None
        with self._lock:
            self._ready = True
        return cfg

    def failure_reason(self, error: BaseException) -> str:
        """After a database failure: the next request checks readiness again."""
        with self._lock:
            self._ready = False
        try:
            return database_reason(error)
        except Exception:  # noqa: BLE001
            return UNAVAILABLE

    # ---- search

    def _qdrant(self, cfg: config.UiConfig) -> index.QdrantClient | None:
        if self._qdrant_override is not None:
            return self._qdrant_override
        # Container mode (M2, CONT-08b): the code constant `qdrant:6333` and the dashboard's
        # read key from its generated secrets; never a host from a file.
        url = config.CONTAINER_QDRANT_URL if cfg.container else cfg.qdrant_url
        if url is None or cfg.qdrant_read_key_file is None:
            return None
        try:
            return index.QdrantClient(url, index.read_qdrant_key(cfg.qdrant_read_key_file))
        except index.QdrantError:
            # The search labels the fallback (`index-not-configured`); PostgreSQL still answers.
            return None

    def _embedder(self, cfg: config.UiConfig) -> Any:
        override = self._embedder_override
        if override is not None:
            # An injected loader is also called once and shared (`embedder`).
            return override if hasattr(override, "embed_queries") else self.embedder
        if cfg.research_home is None:
            return None
        directory = embedding.model_directory(cfg.research_home)

        def load() -> Any:
            # The pinned model is loaded once, on the first meaning-based search, and shared
            # with every other caller in this process (`load_embedder`).
            return self.load_embedder(directory)

        return load

    def load_embedder(self, directory: Path) -> Any:
        """The pinned local e5 model in `directory`, loaded at most once per process and
        directory (thread-safe; a failed load raises and is tried again on the next call).
        The research search and the Ask me owner index share this one copy (ASKME-09b)."""
        with self._embedder_lock:
            found = self._embedders.get(directory)
            if found is None:
                found = embedding.load_local_embedder(directory)
                self._embedders[directory] = found
            return found

    def embedder(self) -> Any:
        """The process's e5 embedder, loaded on first use: the same object the research search
        uses, so `runtime.embedder` is the zero-argument loader other local users take (the
        Ask me owner index). Raises `ResearchUnavailable` without a configuration or
        `research_home`, and the loader's error when the model fails to load."""
        if self._embedder_override is not None:
            override = self._embedder_override
            if hasattr(override, "embed_queries"):
                return override
            with self._embedder_lock:
                if "override" not in self._embedders:
                    self._embedders["override"] = override()
                return self._embedders["override"]
        cfg = self.config()
        if cfg.research_home is None:
            raise ResearchUnavailable(NOT_CONFIGURED)
        return self.load_embedder(embedding.model_directory(cfg.research_home))

    def searcher(self) -> search.Searcher:
        cfg = self.ready()
        with self._lock:
            if self._searcher is None:
                self._searcher = search.Searcher(
                    self.connect, self._qdrant(cfg), embedder=self._embedder(cfg)
                )
            return self._searcher

    # ---- library status (RESEARCH-LIVE)

    def _library_qdrant(self, cfg: config.UiConfig) -> index.QdrantClient | None:
        """The read-only Qdrant client with a short timeout, for the point count only."""
        if self._qdrant_override is not None:
            return self._qdrant_override
        url = config.CONTAINER_QDRANT_URL if cfg.container else cfg.qdrant_url
        if url is None or cfg.qdrant_read_key_file is None:
            return None
        try:
            key = index.read_qdrant_key(cfg.qdrant_read_key_file)
            return index.QdrantClient(url, key, timeout_seconds=LIBRARY_QDRANT_TIMEOUT_SECONDS)
        except index.QdrantError:
            return None

    def _library_index(self, cfg: config.UiConfig) -> dict[str, Any]:
        """`qdrant` and `search` of the library status; codes and one count only."""
        client = self._library_qdrant(cfg)
        points: int | None = None
        if client is None:
            qdrant_state = "not_configured"
        else:
            try:
                points = index.count_points(client, index.ALIAS)
                qdrant_state = "ok" if points is not None else "no_collection"
            except index.QdrantError:
                qdrant_state = "unavailable"
        if cfg.research_home is None:
            model = "not_configured"
        else:
            directory = embedding.model_directory(cfg.research_home)
            model = "present" if embedding.model_files_present(directory) else "missing"
        if qdrant_state != "ok":
            mode = "full_text"
        elif model != "present":
            mode = "sparse_only"
        else:
            mode = "hybrid"
        return {
            "qdrant": {"state": qdrant_state, "collection": index.ALIAS, "points": points},
            "search": {"mode": mode, "model": model},
        }

    def library_totals(self, conn, cfg: config.UiConfig, *, fresh: bool = False) -> dict[str, Any]:
        """The totals, read again when `fresh`, older than `LIBRARY_TOTALS_SECONDS` or the
        config changed (thread-safe; two first readers may both read, which is harmless)."""
        clock = self._clock or time.monotonic
        now = clock()
        with self._lock:
            cached = self._library
        if (
            not fresh
            and cached is not None
            and cached[1] is cfg
            and 0 <= now - cached[0] < LIBRARY_TOTALS_SECONDS
        ):
            return cached[2]
        totals = ui_store.library_totals(conn, now=self.now())
        totals.update(self._library_index(cfg))
        totals["totals_at"] = self.now().isoformat()
        with self._lock:
            self._library = (now, cfg, totals)
        return totals

    def library_items(
        self, conn, cfg: config.UiConfig, query: ui_store.ListQuery, *, fresh: bool = False
    ) -> dict[str, Any]:
        """One page of the library list. The first page's totals are reused for
        `LIBRARY_TOTALS_SECONDS` per filter (the sort does not change them), unless `fresh`."""
        clock = self._clock or time.monotonic
        key = tuple(query.echo().items())
        now = clock()
        with self._lock:
            cached = self._list_totals.get(key)
        reuse = (
            not fresh
            and query.after is None
            and cached is not None
            and cached[1] is cfg
            and 0 <= now - cached[0] < LIBRARY_TOTALS_SECONDS
        )
        listing = ui_store.library_items(conn, query, now=self.now(), with_totals=not reuse)
        if reuse:
            listing["totals"] = cached[2]
        elif listing["totals"] is not None:
            with self._lock:
                if len(self._list_totals) >= LIST_TOTALS_KEPT:
                    self._list_totals.clear()
                self._list_totals[key] = (now, cfg, listing["totals"])
        return listing

    # ---- Ask AI

    def _prices(self, cfg: config.UiConfig) -> spend.PriceTable | None:
        """The Ask AI price table from `cfg.price_file`; None when there is none usable.

        Container mode (CONT-08c, M1 lazy refresh): the dashboard keeps its own file. When it is
        missing, invalid or 24 hours old, it is fetched again (keyless lists, through the egress
        proxy) before loading. A failed refresh is not tried again for `PRICE_RETRY_SECONDS`;
        meanwhile the existing file is used, and `spend` refuses it once it is too old. The
        host never refreshes: its file is the daily job's.
        """
        path = cfg.price_file
        if path is None:
            return None
        if cfg.container:
            clock = self._clock or time.monotonic
            waiting = (
                self._price_failed_at is not None
                and 0 <= clock() - self._price_failed_at < PRICE_RETRY_SECONDS
            )
            if not waiting and model_client.price_file_due(path, now=self.now):
                try:
                    model_client.refresh_price_file(
                        path,
                        model_client.dashboard_price_models(cfg.ai.models),
                        transport=self._model_transport,
                        now=self.now,
                    )
                except Exception:  # noqa: BLE001  any failure backs off; the cause is dropped
                    self._price_failed_at = clock()
                else:
                    self._price_failed_at = None
        try:
            return spend.PriceTable.load(path)
        except spend.SpendError:
            return None

    def _guard(self, cfg: config.UiConfig) -> spend.SpendGuard:
        if self.guard is None:
            self.guard = spend.SpendGuard(
                spend.PostgresLedger(self.connect), cfg.ai.caps, now=self.now
            )
        return self.guard

    def model_client(self, cfg: config.UiConfig) -> model_client.ModelClient | None:
        """The process's Ask AI client; None without a readable key. Prices follow the file."""
        with self._lock:
            key_stamp = _stamp(cfg.ask_key_file)
            if key_stamp is None:
                self._client, self._client_stamp = None, None
                return None
            guard = self._guard(cfg)
            if self._client is None or key_stamp != self._client_stamp:
                try:
                    key = model_client.read_key_file(cfg.ask_key_file)
                except model_client.ModelClientError:
                    self._client, self._client_stamp = None, None
                    return None
                self._client = model_client.ModelClient(
                    key, self._prices(cfg), guard, transport=self._model_transport, now=self.now
                )
                self._client_stamp = key_stamp
                self._prices_stamp = _stamp(cfg.price_file)
            else:
                prices_stamp = _stamp(cfg.price_file)
                # CONT-08c: in container mode a due file also goes through `_prices`, which
                # refreshes it (or backs off); the host follows the file stamp only.
                due = (
                    cfg.container
                    and cfg.price_file is not None
                    and model_client.price_file_due(cfg.price_file, now=self.now)
                )
                if prices_stamp != self._prices_stamp or due:
                    self._client.prices = self._prices(cfg)
                    self._prices_stamp = prices_stamp
            return self._client

    def ask_service(self) -> ask.AskService:
        cfg = self.ready()
        searcher = self.searcher()
        client = self.model_client(cfg) if cfg.ai.enabled else None
        with self._lock:
            key = (cfg, searcher, client)
            same = self._ask_key is not None and all(
                a is b for a, b in zip(key, self._ask_key, strict=True)
            )
            if self._ask is None or not same:
                options: dict[str, Any] = {"enabled": cfg.ai.enabled, "models": cfg.ai.models,
                                           "listed_terms": self.medicine_terms}  # fmt: skip
                if self._clock is not None:
                    options["clock"] = self._clock
                self._ask = ask.AskService(
                    client, searcher, ask.PostgresAbstracts(self.connect), **options
                )
                self._ask_key = key
            return self._ask

    # ---- research chat

    @staticmethod
    def chat_enabled(cfg: config.UiConfig) -> bool:
        """The chat runs under both `chat.enabled` and `ai.enabled` (HD9)."""
        return cfg.ai.enabled and cfg.chat.enabled

    def chat_service(self) -> chat.ChatService:
        """The process's chat service: Ask AI's client and guard, papers re-read by ID."""
        cfg = self.ready()
        searcher = self.searcher()
        client = self.model_client(cfg) if cfg.ai.enabled else None
        with self._lock:
            key = (cfg, searcher, client)
            same = self._chat_key is not None and all(
                a is b for a, b in zip(key, self._chat_key, strict=True)
            )
            if self._chat is None or not same:
                options: dict[str, Any] = {
                    "enabled": self.chat_enabled(cfg),
                    "models": cfg.ai.models,
                    "now": self.now,
                    "listed_terms": self.medicine_terms,
                }
                if self._clock is not None:
                    options["clock"] = self._clock
                service = chat.ChatService(
                    client,
                    searcher,
                    ask.PostgresAbstracts(self.connect),
                    chat.PostgresItems(self.connect),
                    **options,
                )
                service.signer = self._signer
                self._chat, self._chat_key = service, key
            return self._chat

    def turn_worst_case(self) -> str | None:
        """`turn_worst_case_usd` for the status: None without a client or usable prices."""
        try:
            return spend.money(self.chat_service().turn_worst_case())
        except Exception:  # noqa: BLE001  no key, no prices or a refused model: no figure
            return None

    def ledger(self, conn) -> spend.PostgresLedger:
        return spend.PostgresLedger(BorrowedConnection(conn))

    def questions_spend(self, conn, cfg: config.UiConfig) -> dict[str, Any]:
        """The `spend` object of §3 from the ledger, over the caller's connection."""
        return spend.SpendGuard(self.ledger(conn), cfg.ai.caps, now=self.now).questions_spend()

    def askme_spend(self, conn, cfg: config.UiConfig) -> dict[str, Any]:
        """Ask me's spend (ASK_ME §9.2, `SpendGuard.askme_spend`) over the caller's connection."""
        return spend.SpendGuard(self.ledger(conn), cfg.ai.caps, now=self.now).askme_spend()


# ---------------------------------------------------------------------- AI usage (§2.4)

_USAGE_BY_DAY_SQL = (
    "SELECT (at AT TIME ZONE 'UTC')::date, feature, count(*), coalesce(sum(cost_usd), 0)"
    " FROM research.model_request WHERE at >= %(start)s AND at < %(end)s"
    " GROUP BY 1, 2"
)
# Named columns only: no item IDs, and the table has no column for any text (0004, 0006).
_USAGE_RECENT_SQL = (
    "SELECT at, feature, model, provider, prompt_tokens, completion_tokens, cost_usd,"
    " item_count, question_chars, owner_item_count, outcome"
    " FROM research.model_request ORDER BY at DESC, request_id DESC LIMIT %(limit)s"
)
USAGE_RECENT_FIELDS = (
    "at", "feature", "model", "provider", "prompt_tokens", "completion_tokens", "cost_usd",
    "item_count", "question_chars", "owner_item_count", "outcome",
)  # fmt: skip


def usage_group(feature: str) -> str:
    for name, features in USAGE_GROUPS:
        if feature in features:
            return name
    return "other"


def usage_report(
    conn,
    *,
    now: datetime,
    days: int,
    spend_of: Callable[[], dict],
    askme_of: Callable[[], dict] | None = None,
) -> dict:
    """§2.4 in one read-only REPEATABLE READ transaction: `spend` (from `spend_of`), requests
    and cost by UTC day and group over the last `days` UTC days (today included), and the
    newest `USAGE_RECENT` requests. Money is a decimal string. With `askme_of`, also
    `askme_spend` (`SpendGuard.askme_spend`: today, this month and the last hour, no cap)."""
    end = spend.day_bounds(now)[1]
    start = end - timedelta(days=days)
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        money = spend_of()
        askme = askme_of() if askme_of is not None else None
        grouped: dict[tuple[str, str], list] = {}
        for day, feature, requests, cost in conn.execute(
            _USAGE_BY_DAY_SQL, {"start": start, "end": end}
        ).fetchall():
            entry = grouped.setdefault((day.isoformat(), usage_group(feature)), [0, Decimal(0)])
            entry[0] += int(requests)
            entry[1] += Decimal(cost)
        rows = conn.execute(_USAGE_RECENT_SQL, {"limit": USAGE_RECENT}).fetchall()
    # Newest day first (ISO dates sort as text), then the groups in the page's order.
    ordered = sorted(grouped.items(), key=lambda kv: USAGE_GROUP_ORDER.index(kv[0][1]))
    ordered.sort(key=lambda kv: kv[0][0], reverse=True)
    by_day = [
        {"day": day, "group": group, "requests": requests, "cost_usd": spend.money(cost)}
        for (day, group), (requests, cost) in ordered
    ]
    recent = []
    for row in rows:
        item = dict(zip(USAGE_RECENT_FIELDS, row, strict=True))
        item["at"] = item["at"].astimezone(UTC).isoformat()
        item["cost_usd"] = spend.money(item["cost_usd"])
        recent.append(item)
    report = {"schema_version": 1, "days": days, "spend": money, "by_day": by_day,
              "recent": recent}  # fmt: skip
    if askme_of is not None:
        report["askme_spend"] = askme
    return report


#: Builds the process's runtime; tests replace it to inject connections and transports.
RUNTIME_FACTORY: Callable[[Path], ResearchRuntime] = ResearchRuntime


# ---------------------------------------------------------------------- request helpers


async def _json(request: Request, limit: int) -> Any:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise BadRequest(415, "content-type")
    length = request.headers.get("content-length")
    if length and (len(length) > 10 or not length.isdecimal() or int(length) > limit):
        raise BadRequest(413, "body-too-large")
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > limit:
                    raise BadRequest(413, "body-too-large")
    except TimeoutError:
        raise BadRequest(408, "body-timeout") from None
    try:
        return json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BadRequest(400, "body-invalid") from None


def _bad(error: BadRequest) -> JSONResponse:
    return JSONResponse(
        {"detail": "Invalid research request", "research": "invalid_request", "code": error.code},
        status_code=error.status,
    )


def _item_id(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise BadRequest(422, "item-id-invalid") from None
    if str(parsed) != value.lower():
        raise BadRequest(422, "item-id-invalid")
    return parsed


def _not_found(what: str) -> JSONResponse:
    return JSONResponse({"detail": f"No such research {what}", "research": "not_found"}, 404)


# ---------------------------------------------------------------------- router


def create_research_router(
    profile: Path,
    *,
    owner_check: Callable[..., Any],
    owner_exam_keys: Callable[[], set[str]] | None = None,
    runtime: ResearchRuntime | None = None,
    medicine_terms: ask.ListedTerms | None = None,
) -> APIRouter:
    """The page and `/v1/research/*`. `owner_check` is the owner app's request dependency;
    `owner_exam_keys` returns the exam keys of the owner's results (for `mine`), computed in
    this process and never sent anywhere. `medicine_terms` returns the owner's listed medicine
    names, or None while they are not loaded (EXT-18): Ask AI and chat check questions against
    them on this PC and refuse with 503 while they are missing."""
    state = runtime or RUNTIME_FACTORY(Path(profile))
    if medicine_terms is not None:
        state.medicine_terms = medicine_terms
    router = APIRouter(dependencies=[Depends(owner_check)])

    for path, (name, media) in PAGES.items():

        def page(name: str = name, media: str = media) -> FileResponse:
            return FileResponse(PAGE_DIRECTORY / name, media_type=media)

        router.add_api_route(path, page, methods=["GET"], include_in_schema=False)

    async def guarded(work: Callable[[], Any]) -> Any:
        """Run `work` in a thread; map research failures to fixed 503 reasons."""
        try:
            return await run_in_threadpool(work)
        except ResearchUnavailable as error:
            return unavailable_response(error.reason)
        except search.SearchUnavailable as error:
            return unavailable_response(state.failure_reason(error))
        except ui_store.NotFound as error:
            return _not_found(str(error))
        except ui_store.ListQueryError as error:
            return _bad(BadRequest(422, error.code))
        except ui_store.ListTimeout:
            # Not a store failure: readiness is kept and the page says to narrow the filter.
            return JSONResponse(LIST_TIMEOUT_BODY, status_code=503)
        except BadRequest as error:
            return _bad(error)
        except search.SearchError as error:
            return _bad(BadRequest(400, error.code))
        except Exception as error:  # noqa: BLE001  driver or socket; only the class is read
            return unavailable_response(state.failure_reason(error))

    @router.get("/v1/research/status")
    async def research_status():
        def work():
            cfg = state.config()
            if not cfg.enabled:
                return {"enabled": False}
            state.ready()
            with state.connect() as conn:
                report = ui_store.status(
                    conn,
                    now=state.now(),
                    caps=cfg.ai.caps,
                    ledger=state.ledger(conn),
                    models=cfg.ai.models,
                    ask_enabled=cfg.ai.enabled,
                    ask_configured=_stamp(cfg.ask_key_file) is not None,
                )
                # HEALTH_PAGE_AND_CHAT §3: the chat's switches and budget, and the questions
                # spend in the shape of the chat response (§7.3) and the usage route.
                report["spend"] = state.questions_spend(conn, cfg)
            enabled = state.chat_enabled(cfg)
            report["chat"] = {
                "enabled": enabled,
                "owner_data_enabled": (
                    OWNER_DATA_BUILT and enabled and state.share_switch.allowed()
                ),
                "max_turns": cfg.chat.max_turns,
                "turn_worst_case_usd": state.turn_worst_case(),
            }
            return report

        return await guarded(work)

    @router.get("/v1/research/library")
    async def research_library(request: Request):
        # RESEARCH-LIVE: counts and codes only, never a title, a question or an item ID. Takes
        # no query; the page polls it while a run is active.
        if request.query_params:
            return _bad(BadRequest(422, "query-unknown-key"))
        fresh = request.headers.get(LIBRARY_REFRESH_HEADER) == "1"

        def work():
            cfg = state.config()
            if not cfg.enabled:
                return {"enabled": False}
            state.ready()
            with state.connect() as conn:
                totals = state.library_totals(conn, cfg, fresh=fresh)
                runs = ui_store.library_runs(conn, now=state.now())
            return {
                "enabled": True,
                "generated_at": state.now().isoformat(),
                **totals,
                **runs,
            }

        return await guarded(work)

    @router.get("/v1/research/library/items")
    async def research_library_items(request: Request):
        # RESEARCH-LIBRARY-LIST: one page of every stored record with its processing state.
        # Public metadata and the owner's marks only; the query is checked before any
        # connection, and any key not in `ui_store.LIST_KEYS` is a 422.
        try:
            query = ui_store.parse_list_query(request.query_params.multi_items())
        except ui_store.ListQueryError as error:
            return _bad(BadRequest(422, error.code))
        fresh = request.headers.get(LIBRARY_REFRESH_HEADER) == "1"

        def work():
            cfg = state.config()
            if not cfg.enabled:
                return {"enabled": False}
            state.ready()
            with state.connect() as conn:
                listing = state.library_items(conn, cfg, query, fresh=fresh)
            return {"enabled": True, "generated_at": state.now().isoformat(), **listing}

        return await guarded(work)

    @router.get("/v1/research/usage")
    async def research_usage(request: Request):
        params = dict(request.query_params)
        if set(params) - {"days"} or len(request.query_params.multi_items()) > len(params):
            return _bad(BadRequest(422, "query-unknown-key"))
        raw = params.get("days", str(USAGE_DAYS_DEFAULT))
        if not (raw.isascii() and raw.isdecimal() and len(raw) <= 2) or not (
            1 <= int(raw) <= USAGE_DAYS_MAX
        ):
            return _bad(BadRequest(422, "days-invalid"))
        days = int(raw)

        def work():
            cfg = state.ready()
            with state.connect() as conn:
                return usage_report(
                    conn,
                    now=state.now(),
                    days=days,
                    spend_of=lambda: state.questions_spend(conn, cfg),
                    askme_of=lambda: state.askme_spend(conn, cfg),
                )

        return await guarded(work)

    @router.get("/v1/research/topics")
    async def research_topics():
        mine: set[str] | None = None
        if owner_exam_keys is not None:
            try:
                mine = set(await run_in_threadpool(owner_exam_keys))
            except Exception:  # noqa: BLE001  the health store is optional here; `mine` is omitted
                mine = None

        def work():
            state.ready()
            with state.connect() as conn:
                return ui_store.topics(conn, now=state.now(), mine=mine)

        return await guarded(work)

    @router.get("/v1/research/topics/{topic_key}/recent")
    async def research_recent(topic_key: str, request: Request):
        params = dict(request.query_params)
        if set(params) - {"limit"} or len(request.query_params.multi_items()) > len(params):
            return _bad(BadRequest(422, "query-unknown-key"))
        raw = params.get("limit", str(ui_store.RECENT_DEFAULT))
        if not raw.isdecimal() or not 1 <= int(raw) <= ui_store.RECENT_MAX:
            return _bad(BadRequest(422, "limit-invalid"))
        if TOPIC_KEY.fullmatch(topic_key) is None:
            return _bad(BadRequest(422, "topic-invalid"))

        def work():
            state.ready()
            with state.connect() as conn:
                return ui_store.recent(conn, topic_key, limit=int(raw))

        return await guarded(work)

    @router.get("/v1/research/topics/{topic_key}/intervals")
    async def research_intervals(topic_key: str, request: Request):
        # EXAMS-09 (PANEL_EXAM_PLANNING §5.6, §8): the topic key and a limit only; no value,
        # flag, result or plan is accepted. Nothing here logs the path (L6).
        params = dict(request.query_params)
        if set(params) - {"limit"} or len(request.query_params.multi_items()) > len(params):
            return _bad(BadRequest(422, "query-unknown-key"))
        raw = params.get("limit", str(ui_store.INTERVALS_DEFAULT))
        if not (raw.isascii() and raw.isdecimal() and len(raw) <= 3) or not (
            1 <= int(raw) <= ui_store.INTERVALS_MAX
        ):
            return _bad(BadRequest(422, "limit-invalid"))
        if TOPIC_KEY.fullmatch(topic_key) is None or not topic_key.startswith("exam:"):
            return _bad(BadRequest(422, "topic-invalid"))

        def work():
            state.ready()
            with state.connect() as conn:
                return ui_store.intervals(conn, topic_key, limit=int(raw))

        return await guarded(work)

    @router.post("/v1/research/search")
    async def research_search(request: Request):
        try:
            body = await _json(request, MAX_SEARCH_BYTES)
        except BadRequest as error:
            return _bad(error)
        if not isinstance(body, dict) or set(body) - SEARCH_KEYS:
            return _bad(BadRequest(400, "body-unknown-key"))
        limit = body.get("limit", search.DEFAULT_LIMIT)

        def work():
            found = state.searcher().search(body.get("q"), body.get("filters"), limit=limit)
            with state.connect() as conn:
                results = ui_store.attach(conn, found["results"])
            return {
                "notice": ui_store.NOTICE,
                "mode": found["mode"],
                "index": found["index"],
                "results": results,
            }

        return await guarded(work)

    @router.get("/v1/research/items/{item_id}")
    async def research_item(item_id: str):
        try:
            parsed = _item_id(item_id)
        except BadRequest as error:
            return _bad(error)

        def work():
            state.ready()
            with state.connect() as conn:
                return ui_store.item_detail(conn, parsed)

        return await guarded(work)

    @router.put("/v1/research/items/{item_id}/mark")
    async def research_mark(item_id: str, request: Request):
        try:
            parsed = _item_id(item_id)
            body = await _json(request, MAX_MARK_BYTES)
        except BadRequest as error:
            return _bad(error)
        if not isinstance(body, dict) or set(body) != {"mark"}:
            return _bad(BadRequest(400, "body-unknown-key"))
        mark = body["mark"]
        if mark is not None and mark not in ui_store.MARKS:
            return _bad(BadRequest(400, "mark-invalid"))

        def work():
            state.ready()
            with state.connect() as conn:
                return ui_store.set_mark(conn, parsed, mark, now=state.now())

        return await guarded(work)

    @router.post("/v1/research/ask")
    async def research_ask(request: Request):
        try:
            body = await _json(request, MAX_ASK_BYTES)
        except BadRequest as error:
            return _bad(error)

        def work():
            return state.ask_service().ask(body)

        try:
            return await run_in_threadpool(work)
        except ask.AskError as error:
            return JSONResponse(error.payload, status_code=error.status)
        except ResearchUnavailable as error:
            return unavailable_response(error.reason)
        except Exception as error:  # noqa: BLE001  never the exception's text (§6.5)
            state.failure_reason(error)
            return JSONResponse(
                {"detail": "Ask AI unavailable", "research": "ai_unavailable",
                 "code": "internal-error"},
                status_code=503,
            )  # fmt: skip

    @router.post("/v1/research/chat")
    async def research_chat(request: Request):
        try:
            body = await _json(request, MAX_CHAT_BYTES)
        except BadRequest as error:
            return _bad(error)

        def work():
            cfg = state.config()
            if not state.chat_enabled(cfg):
                # Off needs no database: answered before any connection.
                raise chat.ChatError(403, "chat_off")
            if isinstance(body, dict) and body.get("owner_data") is not None:
                # Phase B is not built; the latch and the switch (re-read now, M4) still decide
                # the code, so the page can say which control refused it.
                refusal = state.share_switch.refusal()
                raise chat.ChatError(403, refusal or share_switch.OWNER_DATA_OFF)
            service = state.chat_service()
            limit = cfg.chat.max_turns
            # The configured limit may only be lower than the chat's own; the request is
            # validated first, so the codes come in the chat's order.
            if limit < chat.MAX_TURNS and chat.parse_request(body).turn > limit:
                raise chat.ChatError(409, "turn_limit",
                                     {"research": "turn_limit", "max_turns": limit})  # fmt: skip
            return service.chat(body)

        try:
            return await run_in_threadpool(work)
        except chat.ChatError as error:
            return JSONResponse(error.payload, status_code=error.status)
        except ResearchUnavailable as error:
            return unavailable_response(error.reason)
        except Exception as error:  # noqa: BLE001  never the exception's text, the question or history
            state.failure_reason(error)
            return JSONResponse(
                {"detail": "Research chat unavailable", "research": "ai_unavailable",
                 "code": "internal-error"},
                status_code=503,
            )  # fmt: skip

    @router.post("/v1/research/stop-sharing")
    async def research_stop_sharing():
        # Owner-only and Origin-checked by the router's dependency. No body is read, and no
        # research configuration or database is needed: it must work whatever state research
        # is in. The latch is set at once; its hook (when the dashboard gave it one) saves it.
        latch = state.share_switch.latch
        saved = await run_in_threadpool(latch.stop) and latch.persistent
        if saved:
            return {"sharing": "stopped", "until": "resumed", "saved": True,
                    "text": STOPPED_UNTIL_RESUMED_TEXT}  # fmt: skip
        return {"sharing": "stopped", "until": "restart", "saved": False,
                "text": STOPPED_UNTIL_RESTART_TEXT}  # fmt: skip

    return router
