"""The `/v1/askme/*` routes (docs/architecture/ASK_ME.md §8.1; ADR-022; ASKME-08).

Mounted by `api.local_sync` on the owner app only (ASKME-09), with the page files `GET /askme`,
`/askme.js` and `/askme.css` (served in every storage state). Every route depends on
the owner app's `owner_check` (loopback bind, Host, Origin and `Sec-Fetch-Site` on writes);
nothing is added or removed. Bodies are limited to 16 KiB with a 20-second body timeout (408),
and every response carries `Cache-Control: no-store`. Error bodies are `{"askme": "<code>"}`
with fixed codes only, plus the shared 503 bodies: `{"detail": "Local storage unavailable",
"storage": reason}` (`LocalStorageUnavailable.public_body`) and the research page's
`{"detail": "Research index unavailable", "research": "store-unavailable", "storage": reason}`.
No route echoes input, logs the question or puts it in a URL.

`GET /v1/askme/velocity` and `PUT /v1/askme/velocity` are the System API's (CONT-09,
`platform/system_routes.py`) and are not repeated here.

Built with :func:`create_askme_router`. The process's pieces (the `AskMeStore`, the research
runtime shared with `/v1/research/*`, the stop latch, the single-process guard, the index and
its thread) are passed in, so tests inject fakes and nothing here starts a thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ..localdb import askme_store
from ..localdb.contracts import (
    LocalStorageError,
    LocalStorageUnavailable,
    RevisionConflict,
)
from ..research import ask, config, embedding, model_client, search, share_switch, spend
from ..research import routes as research_routes
from . import answer, context, rules, texts
from .ledger import LedgerError
from .settings import (
    ProcessGuard,
    SharingGate,
    SwitchesUnavailable,
    SwitchFile,
    persist_to,
    resume_sharing,
)
from .turn import (
    TURN_DEADLINE_SECONDS,
    ResearchDown,
    TurnEngine,
    TurnError,
    VelocityLimiter,
    postgres_send_times,
    present_turn,
)

SCHEMA_VERSION = 1
PAGE_DIRECTORY = Path(__file__).resolve().parents[1]
#: The page files (§8.1, ASKME-10): fixed names, nothing in the request chooses a file.
PAGES = {
    "/askme": ("askme_ui.html", "text/html"),
    "/askme.js": ("askme_ui.js", "text/javascript"),
    "/askme.css": ("askme_ui.css", "text/css"),
}
MAX_BODY_BYTES = 16 * 1024
BODY_TIMEOUT_SECONDS = 20
NO_STORE = {"Cache-Control": "no-store"}
DELETE_ALL_CONFIRMATION = "delete all conversations"
RESUME_CONFIRMATION = "resume sharing"
LIST_DEFAULT = 50
RATE_LIMIT_SQLSTATE = "54000"
_CONVERSATION_FIELDS = frozenset(
    {"title", "own_data", "categories", "include_age_sex", "preview_each_turn"}
)


# --------------------------------------------------------------------------- responses


def _json(body: Any, status: int = 200, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={**NO_STORE, **(headers or {})})


def _code(status: int, code: str, **extra: Any) -> JSONResponse:
    headers = None
    if code == "askme_velocity" and isinstance(extra.get("retry_after"), int):
        headers = {"Retry-After": str(extra["retry_after"])}
    return _json({"askme": code, **extra}, status, headers)


def _empty(status: int) -> Response:
    return Response(status_code=status, headers=NO_STORE)


def _storage(error: LocalStorageError) -> JSONResponse:
    if error.sqlstate == RATE_LIMIT_SQLSTATE:
        return _code(429, "rate_limited")
    if isinstance(error, LocalStorageUnavailable):
        return _json(error.public_body(), 503, error.headers())
    return _json({**error.public_body(), "askme": "storage_error"}, 503)


def _research(reason: str) -> JSONResponse:
    response = research_routes.unavailable_response(reason)
    response.headers.update(NO_STORE)
    return response


class _BadBody(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


async def _body(request: Request) -> Any:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise _BadBody(415, "content_type")
    length = request.headers.get("content-length")
    if length and (len(length) > 10 or not length.isdecimal() or int(length) > MAX_BODY_BYTES):
        raise _BadBody(413, "body_too_large")
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    raise _BadBody(413, "body_too_large")
    except TimeoutError:
        raise _BadBody(408, "body_timeout") from None
    try:
        return json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _BadBody(400, "body_invalid") from None


def _query(request: Request, allowed: set[str]) -> dict[str, str]:
    params = dict(request.query_params)
    if set(params) - allowed or len(request.query_params.multi_items()) > len(params):
        raise TurnError(422, "query_invalid")
    return params


def _whole(raw: str | None, low: int, high: int, default: int | None = None) -> int:
    if raw is None and default is not None:
        return default
    if raw is None or not (raw.isascii() and raw.isdecimal() and len(raw) <= 10):
        raise TurnError(422, "query_invalid")
    value = int(raw)
    if not low <= value <= high:
        raise TurnError(422, "query_invalid")
    return value


# --------------------------------------------------------------------------- research port


class RuntimeResearch:
    """`turn.ResearchPort` over the research page's `ResearchRuntime` (local search and
    abstracts as `phi_research_ui`; no egress). Failures become :class:`ResearchDown`."""

    def __init__(self, runtime: research_routes.ResearchRuntime):
        self._runtime = runtime

    def _down(self, error: BaseException) -> ResearchDown:
        if isinstance(error, research_routes.ResearchUnavailable):
            return ResearchDown(error.reason)
        return ResearchDown(self._runtime.failure_reason(error))

    def ready(self) -> None:
        try:
            self._runtime.ready()
        except Exception as error:  # noqa: BLE001 - a reason code only
            raise self._down(error) from None

    def search(self, q: str, *, limit: int) -> list[Mapping[str, Any]]:
        try:
            found = self._runtime.searcher().search(q, None, limit=limit)
        except search.SearchError:
            return []  # a question the search refuses finds no papers; nothing else changes
        except Exception as error:  # noqa: BLE001
            raise self._down(error) from None
        return list(found.get("results") or [])

    def abstracts(self, item_ids) -> Mapping[str, str]:
        try:
            return ask.PostgresAbstracts(self._runtime.connect)(item_ids)
        except Exception as error:  # noqa: BLE001
            raise self._down(error) from None

    def relevance(self, question: str, passages) -> list[float] | None:
        """The cosine of the local e5 vectors of `question` (`query: `) and each passage
        (`passage: `), with the runtime's one e5 copy; None when the model cannot be loaded or
        fails (the turn then sends no paper). No hosted call."""
        try:
            model = self._runtime.embedder()
            query = embedding.l2_normalise(model.embed_queries([question]))
            vectors = embedding.l2_normalise(model.embed_passages(list(passages)))
            return [float(value) for value in (vectors @ query[0])]
        except Exception:  # noqa: BLE001 - no figure: no paper is sent
            return None


class AskMePrices:
    """The dashboard's own price table for the Ask me model (C11, `DashboardPrices`), rebuilt
    when the configured model changes. `transport` is the dashboard's egress: None is
    `model_client.https_transport`, which in container mode tunnels through `HTTPS_PROXY` (the
    dashboard's egress proxy listener, `openrouter.ai` only).

    The table refreshes lazily on use once 24 hours old, and a failed refresh is retried after a
    back-off (`DashboardPrices`). :meth:`refresh` is the periodic refresh the dashboard runs in
    the background (ASKME-09), so a request rarely waits for the lists and a table never goes
    stale (36 hours, 503 `prices`) just because nobody asked."""

    def __init__(self, transport: model_client.Transport | None = None, **options: Any):
        self._transport = transport
        self._options = options
        self._lock = threading.Lock()
        self._model: str | None = None
        self._table: model_client.DashboardPrices | None = None

    def __call__(self, model: str) -> spend.PriceTable:
        with self._lock:
            if self._table is None or self._model != model:
                self._table = model_client.DashboardPrices(
                    (model,), transport=self._transport, **self._options
                )
                self._model = model
            table = self._table
        return table.table()

    def refresh(self, model: Callable[[], str]) -> bool:
        """Refresh the table for `model()` when it is due; True when a usable table is held.
        Never raises (the next request or refresh tries again)."""
        try:
            self(model())
        except Exception:  # noqa: BLE001 - a fixed code is answered on use (503 `prices`)
            return False
        return True


def askme_model(cfg: config.UiConfig) -> str:
    return cfg.ai.models.get(answer.FEATURE) or spend.DEFAULT_MODELS[answer.FEATURE]


# --------------------------------------------------------------------------- the router


def create_askme_router(
    profile: Path,
    *,
    owner_check: Callable[..., Any],
    store: Any | None,
    sources: Callable[[], context.Sources] | None = None,
    runtime: research_routes.ResearchRuntime | None = None,
    latch: share_switch.StopLatch = share_switch.LATCH,
    process: ProcessGuard | None = None,
    index: Any = None,
    index_thread: Any = None,
    timezone: Callable[[], ZoneInfo] = lambda: ZoneInfo("UTC"),
    medicine_terms: ask.ListedTerms | None = None,
    transport: model_client.Transport | None = None,
    key_fallback: Callable[[], model_client.ApiKey | None] | None = None,
    key_status: Callable[[model_client.KeySelection], Mapping[str, Any]] | None = None,
    switches: SwitchFile | None = None,
    engine: TurnEngine | None = None,
    prices: AskMePrices | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> APIRouter:
    """The Ask me API and page. `store` is the process's `AskMeStore`, or None when the storage
    backend is not PostgreSQL (every API route then answers 503 `askme_requires_postgresql`;
    the page is still served and shows it). `runtime` is the research page's runtime: pass the
    **same** instance the research router uses, so Ask me and Ask AI share one `SpendGuard` and
    its ledger latch. `sources` returns the read-only store handles of the owner's records
    (`context.Sources`). `latch` gets the persistence hook `store.set_sharing` when it has none.
    `process` is the L3 guard (None: not checked). `index` and `index_thread` are the owner
    index and its thread (status and rebuild). `prices` is the price table the dashboard also
    refreshes in the background (ASKME-09); None builds one over `transport`."""
    state_runtime = runtime or research_routes.RUNTIME_FACTORY(Path(profile))
    if medicine_terms is not None:
        state_runtime.medicine_terms = medicine_terms
    switch_file = switches or SwitchFile(profile)
    gate = SharingGate(latch, store)
    if store is not None and not latch.persistent:
        persist_to(latch, store)
    status_cache = None
    if key_status is None:
        status_cache = model_client.KeyStatusCache(transport=transport)

    def select_key() -> model_client.KeySelection:
        try:
            cfg = state_runtime.config()
        except Exception:  # noqa: BLE001 - no configuration: no key
            return model_client.KeySelection(None, "none", "key-missing")
        return research_routes.askme_key(cfg, fallback=key_fallback)

    def key_report(selection: model_client.KeySelection) -> dict[str, Any]:
        if key_status is not None:
            report = dict(key_status(selection))
        else:
            report = status_cache.status(selection).as_dict()  # type: ignore[union-attr]
        report.pop("label", None)  # never shown: it can hold a fragment of the key
        return report

    def key_file(selection: model_client.KeySelection) -> Path | None:
        try:
            cfg = state_runtime.config()
        except Exception:  # noqa: BLE001
            return None
        if selection.source == "askme":
            return cfg.askme_key_file
        if selection.source == "shared":
            return cfg.ask_key_file
        return None

    def current_model() -> str:
        return askme_model(state_runtime.config())

    prices = prices or AskMePrices(transport)
    research = RuntimeResearch(state_runtime)
    if engine is None and store is not None:
        engine = TurnEngine(
            store=store,
            sources=sources or (lambda: context.Sources(askme=store)),
            research=research,
            switches=switch_file,
            gate=gate,
            key=select_key,
            prices=lambda: prices(current_model()),
            guard=lambda: state_runtime._guard(state_runtime.ready()),
            model=current_model,
            transport=transport,
            medicine_terms=medicine_terms or state_runtime.medicine_terms,
            velocity=VelocityLimiter(seed=postgres_send_times(state_runtime.connect), now=now),
            timezone=timezone,
            now=now,
        )

    router = APIRouter(dependencies=[Depends(owner_check)])

    for path, (name, media) in PAGES.items():
        # The page files (§8.1), served whatever the storage state: the page shows the 503s.

        def page(name: str = name, media: str = media) -> FileResponse:
            return FileResponse(PAGE_DIRECTORY / name, media_type=media)

        router.add_api_route(path, page, methods=["GET"], include_in_schema=False)

    def available() -> JSONResponse | None:
        if store is None or engine is None:
            return _code(503, "askme_requires_postgresql")
        if process is not None and not process.acquire():
            if process.reason == "multi_process":
                return _code(503, "askme_multi_process")
            return _json(LocalStorageUnavailable("unavailable").public_body(), 503)
        return None

    async def guarded(work: Callable[[], Any]) -> Any:
        refused = available()
        if refused is not None:
            return refused
        try:
            result = await run_in_threadpool(work)
        except TurnError as error:
            return _code(error.status, error.code, **error.extra)
        except _BadBody as error:
            return _code(error.status, error.code)
        except ResearchDown as error:
            return _research(error.reason)
        except research_routes.ResearchUnavailable as error:
            return _research(error.reason)
        except RevisionConflict:
            return _code(409, "revision_conflict")
        except askme_store.InvalidAskMeInput:
            return _code(422, "invalid")
        except askme_store.SharingStopped:
            return _code(403, "sharing_stopped")
        except askme_store.TurnInProgress:
            return _code(409, "turn_in_progress")
        except askme_store.TurnLimit:
            return _code(409, "turn_limit")
        except askme_store.ConversationLimit:
            return _code(409, "conversation_limit")
        except askme_store.Unreadable:
            return _code(409, "unreadable")
        except askme_store.AskMeStoreError as error:
            return _code(409, error.code)
        except LedgerError:
            return _code(503, "ledger_unavailable")
        except LocalStorageError as error:
            return _storage(error)
        if isinstance(result, Response):
            result.headers.update(NO_STORE)
            return result
        return _json(result)

    # ----------------------------------------------------------------- status and switches

    def sharing_report() -> dict[str, Any]:
        """`{stopped, changed_at, saved}`. `saved` is False while an in-memory stop is not
        recorded in `health.sharing_state` (M2a: it then lasts until restart only)."""
        try:
            persisted = store.sharing_state()
        except Exception:  # noqa: BLE001 - unreadable counts as stopped (N3)
            persisted = None
        recorded = persisted is not None and bool(persisted["stopped"])
        return {
            "stopped": latch.stopped or persisted is None or recorded,
            "changed_at": None if persisted is None else persisted.get("changed_at"),
            "saved": not latch.stopped or recorded,
        }

    def changed_since(set_at: str | None, seen: Any) -> bool:
        """M2c: the key file is newer than the last acknowledgement. Never acknowledged (no
        earlier key was ever seen) is not a change (D8): the caller records the present key as
        seen, so a later replacement is shown."""
        if not set_at:
            return False
        if not isinstance(seen, str):
            return False
        try:
            return datetime.fromisoformat(set_at) > datetime.fromisoformat(seen)
        except ValueError:
            return False

    def index_report() -> dict[str, Any] | None:
        if index is None:
            return None
        try:
            counts = dict(index.status())
        except Exception:  # noqa: BLE001
            return None
        last = counts.get("last_pass")
        at = last.get("at") if isinstance(last, Mapping) else None
        return {
            "journal_pending": counts.get("journal_pending"),
            "documents_pending": counts.get("documents_pending"),
            "documents_ocr": counts.get("documents_ocr"),
            "documents_no_text": counts.get("documents_no_text"),
            "last_run": (
                datetime.fromtimestamp(at, UTC).isoformat() if isinstance(at, int | float) else None
            ),
            "last_outcome": last.get("outcome") if isinstance(last, Mapping) else None,
        }

    def status_work() -> dict[str, Any]:
        if engine is None:  # `available()` answered already; kept for the type checker
            raise TurnError(503, "askme_requires_postgresql")
        switch = switch_file.read()
        storage_reason = "ok"
        try:
            velocity = store.velocity()
            notice = store.own_data_on_notice()
            settings = store.settings()
        except LocalStorageUnavailable as error:
            storage_reason, velocity, notice, settings = error.reason, None, None, None
        except Exception:  # noqa: BLE001 - unreadable rows or other failures
            storage_reason, velocity, notice, settings = "unavailable", None, None, None
        research_reason = "ok"
        try:
            research.ready()
        except ResearchDown as error:
            research_reason = error.reason
        selection = select_key()
        try:
            key = key_report(selection)
        except Exception:  # noqa: BLE001
            key = {"source": selection.source, "state": "unverified", "no_limit": False}
        path = key_file(selection)
        set_at = None
        if path is not None:
            try:
                set_at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
            except OSError:
                set_at = None
        key["set_at"] = set_at
        key["changed_since_seen"] = settings is not None and changed_since(
            set_at, settings.get("key_seen_at")
        )
        if settings is not None and set_at and settings.get("key_seen_at") is None:
            # D8: the first key this PC sees is the baseline, not a change. Best effort: a
            # failed write leaves no notice now and records the baseline on a later read.
            with contextlib.suppress(Exception):
                store.acknowledge("key_changed", set_at)
        ledger_latched = False
        try:
            ledger_latched = state_runtime._guard(state_runtime.ready()).ledger_latched
        except Exception:  # noqa: BLE001 - research down is reported as research
            ledger_latched = False
        if not switch.enabled:
            sending = "off"
        elif storage_reason != "ok":
            sending = "storage"
        elif research_reason != "ok":
            sending = "research"
        elif selection.key is None:
            sending = "no_key"
        elif ledger_latched:
            sending = "ledger"
        else:
            sending = "ok"
        sharing = sharing_report()
        if sharing["stopped"]:
            owner_data = "sharing_stopped"
        elif switch.enabled and switch.owner_data_enabled:
            owner_data = "allowed"
        else:
            owner_data = "off"
        return {
            "schema_version": SCHEMA_VERSION,
            # The consent version this build expects (ASKME-10b: the page compares it with the
            # version it shows and refuses to send on a mismatch).
            "consent_version": texts.GLOBAL_CONSENT_VERSION,
            "enabled": switch.enabled,
            "sending": sending,
            "owner_data": owner_data,
            "storage": storage_reason,
            "research": research_reason,
            "spend": engine.spend(),
            "key": key,
            "velocity": None
            if velocity is None
            else {
                "min_seconds": velocity["min_seconds"],
                "per_hour": velocity["per_hour"],
                "alert_usd_per_hour": velocity["alert_usd_per_hour"],
                "used_last_hour": engine.velocity.used_last_hour(),
            },
            "sharing": sharing,
            "switches": switch.as_dict(),
            "own_data_on_notice": notice,
            "turn_worst_case_usd": engine.worst_case_usd(),
            "index": index_report(),
            "limits": {"question_chars": rules.MAX_QUESTION_CHARS, "turns": askme_store.MAX_TURNS},
        }

    @router.get("/v1/askme/status")
    async def askme_status():
        return await guarded(status_work)

    @router.get("/v1/askme/switches")
    async def askme_switches():
        return await guarded(lambda: switch_file.read().as_dict())

    @router.put("/v1/askme/switches")
    async def askme_switches_put(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)
        allowed = {"revision", "enabled", "owner_data_enabled", "consent", "consent_version"}

        def work():
            if not isinstance(body, dict) or not set(body) <= allowed:
                raise TurnError(422, "invalid")
            revision = body.get("revision")
            changes = {k: body[k] for k in ("enabled", "owner_data_enabled") if k in body}
            if type(revision) is not int or revision < 0 or not changes:
                raise TurnError(422, "invalid")
            if not all(type(value) is bool for value in changes.values()):
                raise TurnError(422, "invalid")
            current = switch_file.read()
            if not current.readable:
                raise TurnError(503, "switches_unavailable")
            turning_on = (
                changes.get("owner_data_enabled") is True and not current.owner_data_enabled
            )
            turning_off = changes.get("owner_data_enabled") is False and current.owner_data_enabled
            # ASKME-13-FIX: consent given again while the switch is already on (after the text
            # version was raised) is recorded too, so the stored version follows it; without
            # this the owner's sends stay `consent_outdated` while the PUT reports success.
            renewing = (
                changes.get("owner_data_enabled") is True
                and current.owner_data_enabled
                and body.get("consent") is True
            )
            if (turning_on or renewing) and (
                body.get("consent") is not True
                or body.get("consent_version") != texts.GLOBAL_CONSENT_VERSION
            ):
                raise TurnError(409, "consent_required")
            if current.revision != revision:
                raise RevisionConflict
            if turning_on or renewing:
                # The consent row (with the version shown) first: nothing turns on unlogged.
                # A renewal is the same `consent_global_on` row kind (the share log's CHECK
                # allows no other) and seals the new version in the settings row.
                store.log_consent("consent_global_on", consent_version=texts.GLOBAL_CONSENT_VERSION)
            try:
                written = switch_file.write(changes, revision)
            except SwitchesUnavailable as error:
                raise TurnError(503, error.code) from None
            payload = written.as_dict()
            if turning_off:
                # Off always lands first; the row follows, and a failed row is reported.
                try:
                    store.log_consent("consent_global_off")
                except Exception:  # noqa: BLE001
                    payload["logged"] = False
            return payload

        return await guarded(work)

    # ----------------------------------------------------------------- conversations

    @router.get("/v1/askme/conversations")
    async def askme_conversations(request: Request):
        def work():
            params = _query(request, {"before", "limit"})
            limit = _whole(params.get("limit"), 1, 100, LIST_DEFAULT)
            before = params.get("before")
            if before is not None and len(before) > 80:
                raise TurnError(422, "query_invalid")
            return store.list_conversations(before, limit)

        return await guarded(work)

    @router.post("/v1/askme/conversations")
    async def askme_create(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            if not isinstance(body, dict) or not set(body) <= {"preview_each_turn"}:
                raise TurnError(422, "invalid")
            created = store.create_conversation(preview_each_turn=body.get("preview_each_turn"))
            return _json(created, 201)

        return await guarded(work)

    @router.get("/v1/askme/conversations/{conversation_id}")
    async def askme_conversation(conversation_id: str):
        def work():
            found = store.conversation(conversation_id)
            if found is None:
                raise TurnError(404, "not_found")
            return {
                "conversation": found["conversation"],
                "turns": [present_turn(turn) for turn in found["turns"]],
            }

        return await guarded(work)

    @router.patch("/v1/askme/conversations/{conversation_id}")
    async def askme_patch(conversation_id: str, request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            allowed = _CONVERSATION_FIELDS | {"revision", "consent", "consent_version"}
            if not isinstance(body, dict) or not set(body) <= allowed:
                raise TurnError(422, "invalid")
            fields = {k: v for k, v in body.items() if k in _CONVERSATION_FIELDS}
            revision = body.get("revision")
            if type(revision) is not int or revision < 0 or not fields:
                raise TurnError(422, "invalid")
            found = store.conversation(conversation_id)
            if found is None:
                raise TurnError(404, "not_found")
            current = found["conversation"]
            if current.get("readable") is False:
                raise TurnError(409, "conversation_unreadable")
            consented = (
                body.get("consent") is True
                and body.get("consent_version") == texts.GLOBAL_CONSENT_VERSION
            )
            turning_on = fields.get("own_data") is True and current.get("own_data") is not True
            stays_on = current.get("own_data") is True and fields.get("own_data") is not False
            categories = fields.get("categories")
            grows = isinstance(categories, list) and bool(
                set(map(str, categories)) - set(current.get("categories") or [])
            )
            if turning_on:
                switch = switch_file.read()
                if not (switch.enabled and switch.owner_data_enabled):
                    raise TurnError(403, "owner_data_off")
                if gate.stopped():
                    raise TurnError(403, "sharing_stopped")
                if not consented:
                    raise TurnError(409, "consent_required")
            elif stays_on and grows and not consented:
                raise TurnError(409, "consent_required")
            elif stays_on and consented:
                # A consent given again (or for added categories) needs the global switch on,
                # as turning own data on does (lead decision, ASKME-13-FIX).
                switch = switch_file.read()
                if not (switch.enabled and switch.owner_data_enabled):
                    raise TurnError(403, "owner_data_off")
            # M2: a consent given with this change is sealed with the conversation (the store
            # keeps it only while own data is on), and own-data sends need it to be this
            # build's version. `{own_data: true, consent, consent_version}` on a conversation
            # whose own data is on records the consent again.
            updated = store.update_conversation(
                conversation_id,
                fields,
                revision,
                consent_version=texts.GLOBAL_CONSENT_VERSION if consented else None,
            )
            if updated is None:
                raise TurnError(404, "not_found")
            return updated

        return await guarded(work)

    @router.delete("/v1/askme/conversations/{conversation_id}")
    async def askme_delete(conversation_id: str, request: Request):
        def work():
            params = _query(request, {"revision"})
            revision = _whole(params.get("revision"), 0, 2**31 - 1)
            if not store.delete_conversation(conversation_id, revision):
                raise TurnError(404, "not_found")
            try:
                engine.previews.drop_conversation(conversation_id)
            except context.ContextError:
                pass
            return _empty(204)

        return await guarded(work)

    @router.delete("/v1/askme/conversations")
    async def askme_delete_all(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            if not isinstance(body, dict) or body != {"confirm": DELETE_ALL_CONFIRMATION}:
                raise TurnError(422, "confirm_required")
            deleted = store.delete_all()
            engine.previews.clear()
            return {"deleted": deleted}

        return await guarded(work)

    # ----------------------------------------------------------------- prepare and turns

    @router.post("/v1/askme/conversations/{conversation_id}/prepare")
    async def askme_prepare(conversation_id: str, request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)
        return await guarded(lambda: engine.prepare(conversation_id, body))

    @router.post("/v1/askme/conversations/{conversation_id}/turns")
    async def askme_turn(conversation_id: str, request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            status, payload = engine.turn(conversation_id, body)
            return _json(payload, status)

        task = asyncio.ensure_future(guarded(work))
        try:
            # The turn keeps running in its thread past the deadline and saves its result;
            # the page then reads it from the conversation (pending or final).
            return await asyncio.wait_for(asyncio.shield(task), TURN_DEADLINE_SECONDS)
        except TimeoutError:
            return _code(504, "timeout")

    # ----------------------------------------------------------------- index

    @router.get("/v1/askme/index")
    async def askme_index():
        def work():
            report = index_report()
            if report is None:
                raise TurnError(503, "index_unavailable")
            return report

        return await guarded(work)

    @router.post("/v1/askme/index/rebuild")
    async def askme_index_rebuild():
        def work():
            if index_thread is None:
                raise TurnError(503, "index_unavailable")
            index_thread.request_rebuild()
            return _json({"rebuild": "requested"}, 202)

        return await guarded(work)

    # ----------------------------------------------------------------- settings and shares

    @router.get("/v1/askme/settings")
    async def askme_settings():
        def work():
            found = store.settings()
            return {
                "revision": found["revision"],
                "never_send": found["never_send"],
                "name_variants": found["name_variants"],
                "preview_default": found["preview_default"],
            }

        return await guarded(work)

    @router.put("/v1/askme/settings")
    async def askme_settings_put(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            if not isinstance(body, dict) or "revision" not in body:
                raise TurnError(422, "invalid")
            fields = {k: v for k, v in body.items() if k != "revision"}
            saved = store.save_settings(fields, body["revision"])
            return {
                "revision": saved["revision"],
                "never_send": saved["never_send"],
                "name_variants": saved["name_variants"],
                "preview_default": saved["preview_default"],
            }

        return await guarded(work)

    @router.get("/v1/askme/shares")
    async def askme_shares(request: Request):
        def work():
            params = _query(request, {"days", "before"})
            days = _whole(params.get("days"), 1, 90, 30)
            # HS-BATCH-4: `before` is a `next_before` token from an earlier answer (keyset
            # paging of `recent`); anything else is 422 `cursor_invalid`.
            before = params.get("before")
            if before is not None:
                try:
                    askme_store.parse_share_cursor(before)
                except askme_store.InvalidAskMeInput:
                    raise TurnError(422, "cursor_invalid") from None
            return store.shares(days, timezone(), before=before)

        return await guarded(work)

    @router.post("/v1/askme/acknowledge")
    async def askme_acknowledge(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            if not isinstance(body, dict) or set(body) != {"notice", "at"}:
                raise TurnError(422, "invalid")
            store.acknowledge(body["notice"], body["at"])
            return _empty(204)

        return await guarded(work)

    # ----------------------------------------------------------------- sharing (M2a)

    @router.post("/v1/askme/resume-sharing")
    async def askme_resume(request: Request):
        try:
            body = await _body(request)
        except _BadBody as error:
            return _code(error.status, error.code)

        def work():
            if not isinstance(body, dict) or body != {"confirm": RESUME_CONFIRMATION}:
                raise TurnError(422, "confirm_required")
            try:
                # The one resume path (also the System page's): writes `health.sharing_state`
                # and the `sharing_resumed` row first, then clears the latch; a failure leaves
                # sharing stopped.
                found = resume_sharing(latch, store)
            except share_switch.LatchNotPersisted:
                raise TurnError(503, "latch_unavailable") from None
            except askme_store.Unreadable:
                raise TurnError(503, "sharing_state_unreadable") from None
            return {"sharing": {"stopped": found["stopped"], "changed_at": found["changed_at"]}}

        return await guarded(work)

    return router


__all__ = [
    "AskMePrices",
    "RuntimeResearch",
    "askme_model",
    "create_askme_router",
]
