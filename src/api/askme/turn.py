"""The Ask me turn engine: prepare, the persist-before-send turn and refusals (ASKME-08).

Design: docs/architecture/ASK_ME.md §2.2, §5, §6, §8.1 (`prepare` and `turns`), §9.2 (M1),
C1, M2, M5, N3, L3; ADR-022. The routes (`routes.py`) call :class:`TurnEngine` in a worker
thread; nothing here is asynchronous.

**Before anything is sent** (both routes): the switches are re-read (`askme.enabled`, and for
own data `askme.owner_data_enabled`), the conversation is read, and with own data the sharing
gate is read fresh (the latch, then `health.sharing_state`; unreadable counts as stopped, N3).
The question goes through `rules.askme_question` and `rules.check` with the earlier questions
of the conversation and the owner's listed medicine names. With own data off the typed
question is also scanned by the patterns-only `identifiers.Scanner` and **nothing but the Ask
me history is read** (`context.Sources(askme=store)`), so two owners send the same bytes for
the same question. A block is 422 `presend_blocked` (nothing saved). A refusal sends nothing:
`prepare` returns it, and `POST /turns` saves it as one final `refused` turn (no share row,
`receipt.sent` false, `own_data` recorded).

**The turn, in this order** (§2.2; each step refuses before the next):

1. switches and the sharing gate (fresh read; own data only);
2. the velocity bound (M1: `min_seconds` and `per_hour` from `AskMeStore.velocity()` only,
   N5; the hour counter is in process, seeded once from the `askme_answer` ledger rows of the
   last hour) and at most 2 turns in the process: 429 `askme_velocity` with `retry_after`;
3. the conversation's turn lock (`AskMeStore.turn_lock`, in process and advisory, L3): 409
   `turn_in_progress`;
4. the context (§4), the papers (local hybrid search of the question clipped to 300
   characters, with the search's local catalogue expansions; of the first
   `PAPER_CANDIDATES` results with an abstract, those whose local e5 relevance to the question
   is at or above `PAPER_FLOOR`, in search order, at most 8; none when the relevance cannot be
   computed) and the request (`answer.build_request`); with own data and preview on, the
   rebuilt preview hash must match the single-use preview (409 `preview_required` or
   `preview_changed`, M5). The turn records its `papers_outcome`: "sent", "below_floor" (no
   result, none with an abstract, or none at or above the floor) or "relevance_unavailable"
   (the local relevance model gave no usable figure). **With no paper and own data off, or
   own data on and no owner record in the context** (HS-BATCH-3 M1 and D1; earlier turns do
   not count) the turn ends here: it is saved as a final `refused` turn with `verdict`
   "no_papers", `receipt.sent` false and the text `texts.nothing_sent_text(papers_outcome,
   own_data=...)`,
   answered 200; no key or price is read, nothing is sent, spent or written to the ledger, and
   the velocity start is given back;
5. the key at use time, the price and the worst case; `SpendGuard.turn` (no cap for Ask me, but
   the ledger latch): 503 `ledger`;
6. `begin_turn` saves the turn as pending with its sealed receipt draft and, with own data, the
   share row in the same transaction (the store re-reads `sharing_state` there). It is given
   the conversation revision read in step 1, so a conversation changed meanwhile (a category
   removed, own data turned off, consent given again) is 409 `conversation_changed` and
   nothing is saved or sent;
7. the send through a per-turn transport that, before **every** attempt, re-reads the sharing
   gate with own data (a stop between attempts ends the turn: saved `failed` with
   `failure: "sharing_stopped"`, 403 `sharing_stopped`), parses the exact request bytes, checks
   they are the ones the first attempt sent, that there are exactly the system message built
   for this turn and one user message carrying the previewed question, earlier turns and
   block, and runs `context.final_scan` on the payload parsed from those bytes (M5, L2, L4);
8. `answer.validate(own_data=...)`; a validator that raises saves the turn `rejected` with
   code `schema-invalid` (the send was paid, so the turn is never left pending);
9. `finish_turn` with the saved turn and the share completion `{status, attempts, providers,
   cost_usd}`, tried once more on failure, then once with a plain `failed` turn, so the share
   completion is closed whenever the store can write at all.

**Consent (M2).** With own data, `prepare` and `turns` refuse 403 `consent_outdated`
(`{"askme": "consent_outdated", "consent": "global" | "conversation"}`) unless the version of
the newest global consent (`AskMeStore.settings()["consent"]`) and the version the
conversation's own data was turned on with (`conversation.consent_version`) both equal
`texts.GLOBAL_CONSENT_VERSION`, so raising that version stops own-data sends until the owner
reads the new text again.

402 and 429 from OpenRouter are not retried (`model_client.FEATURE_RETRY_STATUSES`) and are
saved as `failed` with `failure: "key_limit"`, answered with the same HTTP status. A timeout is
saved and answered 504, other provider failures 502. A ledger write that fails stops the call
(`ledger-write-failed`), and the guard's latch then refuses every later hosted call (503
`ledger`). If the process stops after step 6 the turn stays pending and reads as
`outcome_unknown`.

Nothing here logs, and no error carries the question, a record or model text.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from ..localdb import askme_store
from ..localdb.contracts import LocalStorageError, RevisionConflict
from ..research import ask, model_client, search, spend
from . import answer, context, identifiers, rules, texts

MAX_IN_FLIGHT = 2
TURN_DEADLINE_SECONDS = 150.0
SEARCH_CHARS = search.MAX_QUERY_CHARS
SEARCH_LIMIT = ask.SEARCH_LIMIT
MAX_PAPERS = ask.ANSWER_ITEMS
ABSTRACT_CHARS = ask.ANSWER_TEXT_CHARS
#: The relevance floor of the papers (§2.2 step 5): the cosine of the local e5-large vectors of
#: the question (`query: `) and of a paper's title and abstract as sent (`passage: `). This is
#: the one frozen relevance floor of the design, `askme.free_text_floor` (§3.6, frozen by
#: ASKME-05 at 0.81 for the same model and prefixes, `owner_index.FREE_TEXT_FLOOR`; a test
#: keeps the two equal). It was benchmarked on the owner's records, not on abstracts.
PAPER_FLOOR = 0.81
#: How many search results with an abstract are scored against the floor (search order).
PAPER_CANDIDATES = 2 * MAX_PAPERS
#: The share row's provider policy: ZDR endpoints only, `only` list, no fallbacks (M4).
PROVIDER_POLICY = "zdr_strict"
#: The input bound for the status figure before a question exists: the largest system prompt,
#: block, earlier turns, papers and question this build sends, as UTF-8 bytes, plus overhead.
STATUS_INPUT_BOUND = (
    answer.MAX_PROMPT_BYTES
    + 4 * (answer.MAX_BLOCK_CHARS + answer.MAX_EARLIER_CHARS + answer.MAX_QUESTION_CHARS)
    + 4 * answer.MAX_PAPERS * (answer.MAX_ABSTRACT_CHARS + 600)
    + model_client.CHAT_OVERHEAD_TOKENS
)
KEY_LIMIT_CODES = frozenset({"credits-exhausted", "rate-limited"})
LEDGER_CODES = frozenset({"ledger-write-failed", "ledger-unavailable", "ledger-invalid"})
MISMATCH_CODES = frozenset({"provider-not-compliant", "model-mismatch"})
PRICE_CODES = frozenset(
    {
        "prices-stale",
        "model-not-priced",
        "model-kind-mismatch",
        "parameter-unsupported",
        "spend-control-missing",
    }
)
_PROVIDER_SLUG = re.compile(r"[a-z0-9][a-z0-9._/-]{0,59}")
_RESEARCH_REASON = re.compile(r"[a-z0-9_-]{1,40}")

# Item category -> the page's record kind (askme_ui.js `recordKinds`).
RECORD_KINDS = {
    "blood result": "blood_result",
    "activity": "activity",
    "sleep": "activity",
    "heart": "activity",
    "blood pressure": "blood_pressure",
    "body": "body",
    "workout": "workout",
    "medicine": "medicine",
    "medicine dose": "medicine_dose",
    "journal note": "journal_note",
    "profile": "profile",
    "document text": "document_text",
}
# The §4.2 field names per item category, by position (askme_ui.js `fieldOrder` names).
FIELD_NAMES = {
    "blood result": (
        "test", "value", "unit", "printed_range", "printed_flag", "position", "date",
        "verification", "source",
    ),
    "blood pressure": ("date", "part_of_day", "systolic", "diastolic", "unit"),
    "body": ("metric", "value", "unit", "date"),
    "workout": (
        "date", "type", "duration_min", "distance_km", "average_heart_rate", "active_energy_kcal",
    ),
    "medicine": (
        "kind", "name", "form", "amount_as_entered", "schedule_as_entered", "started", "stopped",
        "doses_logged_in_window", "last_dose_logged",
    ),
    "medicine dose": ("name", "date", "amount_as_entered"),
    "journal note": ("date", "tags", "text"),
    "document text": ("document", "page", "read_by", "text"),
}  # fmt: skip
_NAMED_FIELD = re.compile(r"([a-z][a-z ]{0,30}): (.*)", re.DOTALL)
_PAPER_FIELDS = (
    "title", "journal", "published_date", "kind", "is_preprint", "pmid", "pmcid", "doi",
    "nct_id", "status", "population_tag", "review",
)  # fmt: skip


# --------------------------------------------------------------------------- errors


class TurnError(Exception):
    """A fixed HTTP answer: ``{"askme": code, **extra}`` with ``status``. Never a value."""

    def __init__(self, status: int, code: str, extra: Mapping[str, Any] | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = dict(extra or {})

    def body(self) -> dict[str, Any]:
        return {"askme": self.code, **self.extra}


class ResearchDown(Exception):
    """`phi_research` (search or abstracts) cannot answer: 503 with a `research` key."""

    def __init__(self, reason: str = "unavailable"):
        super().__init__(reason)
        self.reason = reason if _RESEARCH_REASON.fullmatch(str(reason)) else "unavailable"


class PayloadChanged(Exception):
    """An attempt would have sent other bytes than the first, or a user message that is not the
    previewed one (M5). Raised by the per-turn transport before anything leaves."""


class SharingStoppedMidTurn(Exception):
    """M3: sharing was stopped (or its state could not be read) before an attempt of an
    own-data turn. Raised by the per-turn transport before that attempt leaves."""


# --------------------------------------------------------------------------- ports


class ResearchPort(Protocol):
    """The research library, local only. Raises :class:`ResearchDown`."""

    def search(self, q: str, *, limit: int) -> list[Mapping[str, Any]]: ...

    def abstracts(self, item_ids: Sequence[str]) -> Mapping[str, str]: ...

    def relevance(self, question: str, passages: Sequence[str]) -> Sequence[float] | None:
        """The local e5 cosine of `question` and each passage, or None when it cannot be
        computed (no model). Never a hosted call."""
        ...


class SwitchesPort(Protocol):
    def read(self) -> Any: ...


# --------------------------------------------------------------------------- velocity (M1)


def ledger_send_times(ledger: Any, since: datetime) -> list[datetime]:
    """The times of the `askme_answer` ledger rows since `since`, for a `MemoryLedger` or a
    `JsonlLedger`. Each row is one attempt, so a turn may count up to 3 times: the seed
    over-counts, never under-counts. Other ledgers raise TypeError."""
    if isinstance(ledger, spend.MemoryLedger):
        records = ledger.records
    elif isinstance(ledger, spend.JsonlLedger):
        records = ledger.records()
    else:
        raise TypeError("ledger-kind")
    return sorted(r.at for r in records if r.feature == answer.FEATURE and r.at >= since)


_SEND_TIMES_SQL = (
    "SELECT at FROM research.model_request WHERE feature = %(feature)s AND at >= %(since)s"
    " ORDER BY at"
)


def postgres_send_times(connect: Callable[[], Any]) -> Callable[[datetime], list[datetime]]:
    """A seed source over `research.model_request` as `phi_research_ui` (SELECT is granted)."""

    def read(since: datetime) -> list[datetime]:
        with connect() as conn:
            rows = conn.execute(
                _SEND_TIMES_SQL, {"feature": answer.FEATURE, "since": since}
            ).fetchall()
        return [row[0] for row in rows]

    return read


class VelocityLimiter:
    """M1: at most one send start every `min_seconds` and `per_hour` in a rolling hour, and at
    most `MAX_IN_FLIGHT` turns at once in this process. In memory (C1, L3); seeded once from
    `seed(since)` (the ledger rows of the last hour). A seed that fails refuses (503 `ledger`)
    and is tried again on the next request."""

    def __init__(
        self,
        *,
        seed: Callable[[datetime], Iterable[datetime]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        in_flight: int = MAX_IN_FLIGHT,
    ):
        self._seed = seed
        self._clock = clock
        self._now = now
        self._lock = threading.Lock()
        self._starts: deque[float] = deque()
        self._seeded = seed is None
        self._in_flight = 0
        self._max_in_flight = in_flight

    def _ensure_seeded(self) -> None:
        if self._seeded:
            return
        wall = self._now()
        try:
            times = list(self._seed(wall - timedelta(hours=1)))  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - fail closed; the cause is dropped
            raise TurnError(503, "ledger") from None
        mono = self._clock()
        for at in sorted(t for t in times if isinstance(t, datetime)):
            age = (wall - at.astimezone(UTC)).total_seconds()
            if 0 <= age < 3600:
                self._starts.append(mono - age)
        self._seeded = True

    def _expire(self, now: float) -> None:
        while self._starts and now - self._starts[0] >= 3600:
            self._starts.popleft()

    def used_last_hour(self) -> int:
        with self._lock:
            self._expire(self._clock())
            return len(self._starts)

    def acquire(self, min_seconds: int, per_hour: int) -> float:
        """Count a send start now and take an in-flight slot; returns the start's token.
        Raises 429 `askme_velocity` with `retry_after` (whole seconds, at least 1)."""
        with self._lock:
            self._ensure_seeded()
            now = self._clock()
            self._expire(now)
            wait = 0.0
            if self._starts:
                wait = max(wait, self._starts[-1] + min_seconds - now)
            if len(self._starts) >= per_hour:
                wait = max(wait, self._starts[len(self._starts) - per_hour] + 3600 - now)
            if self._in_flight >= self._max_in_flight:
                wait = max(wait, float(min_seconds))
            if wait > 0:
                raise TurnError(429, "askme_velocity", {"retry_after": max(1, int(-(-wait // 1)))})
            self._starts.append(now)
            self._in_flight += 1
            return now

    def release(self, token: float, *, sent: bool) -> None:
        """End the turn's slot. A turn that sent nothing gives its start back."""
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            if not sent:
                try:
                    self._starts.remove(token)
                except ValueError:
                    pass


# --------------------------------------------------------------------------- the transport


class GuardedTransport:
    """The per-turn transport (M3, M5, L2, L4). Before every attempt: with own data, the sharing
    gate (`stopped`, read fresh: the latch, then `health.sharing_state`); the exact request
    bytes, the same as the first attempt's; exactly two messages, the system message built for
    this turn and one user message carrying the previewed question, earlier turns and block; and
    the final identifier scan of the payload parsed from those bytes. Counts the attempts that
    reached the inner transport."""

    def __init__(
        self,
        inner: model_client.Transport,
        built: context.Context,
        request: answer.AnswerRequest,
        *,
        stopped: Callable[[], bool] | None = None,
    ):
        self._inner = inner
        self._context = built
        self._request = request
        self._stopped = stopped
        self._body: bytes | None = None
        self._payload: dict[str, Any] | None = None
        self.attempts = 0

    def _parse(self, body: bytes) -> dict[str, Any]:
        """The user payload parsed from the exact request bytes, after the message checks."""
        try:
            data = json.loads(body.decode("utf-8"))
            messages = data["messages"]
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            raise PayloadChanged from None
        if not isinstance(messages, list) or len(messages) != 2:
            raise PayloadChanged
        if messages[0] != self._request.messages[0]:
            raise PayloadChanged
        user = messages[1]
        if not isinstance(user, dict) or user.get("role") != "user":
            raise PayloadChanged
        content = user.get("content")
        if content != self._request.user_content:
            raise PayloadChanged
        marker = answer.MARKER_PREFIX + self._request.code
        head, tail = f"{marker} BEGIN\n", f"\n{marker} END"
        if not (content.startswith(head) and content.endswith(tail)):
            raise PayloadChanged
        try:
            payload = json.loads(content[len(head) : -len(tail)])
        except ValueError:
            raise PayloadChanged from None
        if not isinstance(payload, dict):
            raise PayloadChanged
        built = self._context
        earlier = [{"question": t.question, "sentences": list(t.sentences)} for t in built.earlier]
        records = payload.get("records") or []
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise PayloadChanged
        lines = "\n".join(str(item.get("line")) for item in records)
        if (
            payload.get("question") != built.question
            or payload.get("earlier") != earlier
            or lines != built.block
        ):
            raise PayloadChanged
        return payload

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        if self._stopped is not None and self._stopped():
            raise SharingStoppedMidTurn
        body = request.body or b""
        if self._body is None:
            self._payload = self._parse(body)
            self._body = body
        elif body != self._body:
            raise PayloadChanged
        # L4: the scan reads what leaves, the payload parsed from these exact bytes.
        self._context.final_scan(self._payload)
        self.attempts += 1
        return self._inner(request)


# --------------------------------------------------------------------------- shapes


def _field_pairs(category: str, fields: Sequence[str], record: Mapping) -> list[list[str]]:
    """Positional §4.2 fields as ``[name, value]`` pairs for the page's "Records used"."""
    pairs: list[list[str]] = []
    if category in ("activity", "sleep", "heart"):
        values = list(fields)
        names: list[str] = ["metric", "period"]
        middle = values[2:-2] if len(values) > 4 else values[2:3]
        pairs = [[n, v] for n, v in zip(names, values[:2], strict=False)]
        if middle:
            pairs.append(["value", ", ".join(middle)])
        if len(values) > 4:
            pairs.append(["unit", values[-2]])
            pairs.append(["days_with_data", values[-1]])
        elif len(values) == 4:
            pairs.append(["unit", values[3]])
        return pairs
    names = FIELD_NAMES.get(category, ())
    for index, raw in enumerate(fields):
        match = _NAMED_FIELD.fullmatch(raw)
        label = match[1].replace(" ", "_") if match else None
        if category == "profile" or index >= len(names):
            name = label or f"field_{index + 1}"
            value = match[2] if match else raw
        else:
            name = names[index]
            value = match[2] if match and label == name else raw
        pairs.append([name, value])
    return pairs


def _record_link(record: Mapping) -> str | None:
    kind = record.get("kind")
    if kind == "lab_result":
        return "/panels"
    if kind in ("medicine", "medicine_dose"):
        return "/medicines"
    if kind == "document":
        return "/records"
    day = record.get("date") or record.get("start")
    if kind in ("apple_aggregate", "apple_blood_pressure", "apple_body", "apple_workout"):
        if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            return f"/timeline?date={day}"
        return "/timeline"
    return None


def record_refs(items: Sequence[Mapping]) -> list[dict[str, Any]]:
    """`record_refs` (§8.1, R11) from the sealed receipt items: what was sent, never live data.
    `current` is not given: this build has no record rebuild (ASKME-06 decision 8)."""
    refs = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        category = item.get("category")
        record = item.get("record") if isinstance(item.get("record"), Mapping) else {}
        fields = [str(f) for f in item.get("fields") or []]
        entry: dict[str, Any] = {
            "ref": item.get("ref"),
            "category": RECORD_KINDS.get(category, "other"),
            "fields": _field_pairs(str(category), fields, record),
        }
        link = _record_link(record)
        if link:
            entry["link"] = link
        if record.get("kind") == "document":
            entry["read_by"] = "ocr" if record.get("ocr") else "text_layer"
        refs.append(entry)
    return refs


def present_turn(turn: Mapping[str, Any]) -> dict[str, Any]:
    """A saved turn as the routes return it: `record_refs` built from the sealed receipt, the
    receipt without its items (record IDs stay sealed; `receipt.sent` says whether anything
    left this PC) and `papers_outcome` (one of `texts.PAPERS_OUTCOMES`, or None)."""
    out = {key: value for key, value in turn.items() if key != "receipt"}
    # HS-BATCH-3 M1: always present; null for a turn saved before it existed or one refused by
    # the rules before any paper was searched.
    outcome = turn.get("papers_outcome")
    out["papers_outcome"] = outcome if outcome in texts.PAPERS_OUTCOMES else None
    receipt = turn.get("receipt")
    if isinstance(receipt, Mapping):
        shown = {key: value for key, value in receipt.items() if key != "items"}
        out["receipt"] = shown
        items = receipt.get("items")
        if turn.get("own_data") is True and isinstance(items, list):
            out["record_refs"] = record_refs(items)
    return out


def _paper(paper: ask.Paper) -> dict[str, Any]:
    item = paper.item
    shown = {name: item.get(name) for name in _PAPER_FIELDS if item.get(name) is not None}
    shown["ref"] = paper.ref
    shown["badges"] = ask.item_badges(item)
    return shown


def _slug(provider: str | None) -> str | None:
    if not isinstance(provider, str):
        return None
    slug = re.sub(r"[^a-z0-9._/-]+", "-", provider.casefold()).strip("-")[:60]
    return slug if _PROVIDER_SLUG.fullmatch(slug) else None


def _providers(providers: Iterable[str | None]) -> list[str]:
    return [slug for slug in (_slug(p) for p in providers) if slug][:3]


def _cost(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return format(spend.to_usd(Decimal(value)), "f")
    except Exception:  # noqa: BLE001 - an odd figure is not stored
        return None


def _sentences(section: answer.SectionResult) -> list[dict[str, Any]]:
    return [{"text": s.text, "sources": list(s.refs)} for s in section.shown]


# --------------------------------------------------------------------------- the engine


def _held_back(built: context.Context) -> dict[str, list[dict]]:
    """The context's `withheld`, `dropped` and `unavailable` entries (HS-BATCH-3 m-B), in the
    shape `Context.preview()` and `Context.receipt()` give them: each ``{"kind", "category",
    "reason", "text"}`` with optional ``"what"`` and ``"field"``."""
    receipt = built.receipt()
    return {name: list(receipt[name]) for name in ("withheld", "dropped", "unavailable")}


def _schema_invalid() -> answer.AnswerResult:
    """The result of a paid answer that could not be checked (L3): both sections withheld."""
    bad = answer.SectionResult(withheld=True, codes=("schema-invalid",))
    return answer.AnswerResult("rejected", None, bad, bad, ("schema-invalid",))


@dataclass
class _Plan:
    """The checked request of one prepare or turn."""

    question: str
    own_data: bool
    conversation: dict
    outcome: rules.RuleOutcome


@dataclass
class _Built:
    context: context.Context
    papers: dict[str, ask.Paper]
    request: answer.AnswerRequest
    digest: str
    notices: list[str]
    papers_outcome: str


class TurnEngine:
    """Prepare and turn for one process. Every dependency is injected (tests use fakes)."""

    def __init__(
        self,
        *,
        store: Any,
        sources: Callable[[], context.Sources],
        research: ResearchPort,
        switches: SwitchesPort,
        gate: Any,
        key: Callable[[], model_client.KeySelection],
        prices: Callable[[], spend.PriceTable],
        guard: Callable[[], spend.SpendGuard],
        model: Callable[[], str],
        transport: model_client.Transport | None = None,
        medicine_terms: ask.ListedTerms | None = None,
        previews: context.PreviewRegistry | None = None,
        velocity: VelocityLimiter | None = None,
        timezone: Callable[[], ZoneInfo] = lambda: ZoneInfo("UTC"),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        prompt: Callable[[], answer.AskMePrompt] = answer.load_prompt,
        marker: Callable[[], str | None] = lambda: None,
        client_options: Mapping[str, Any] | None = None,
    ):
        self.store = store
        self.sources = sources
        self.research = research
        self.switches = switches
        self.gate = gate
        self.key = key
        self.prices = prices
        self.guard = guard
        self.model = model
        self.transport = transport
        self.medicine_terms = medicine_terms
        self.previews = previews or context.PreviewRegistry()
        self.velocity = velocity or VelocityLimiter()
        self.timezone = timezone
        self.now = now
        self._prompt_loader = prompt
        self._prompt: answer.AskMePrompt | None = None
        self.marker = marker
        self._client_options = dict(client_options or {})

    # ----------------------------------------------------------------- shared checks

    def _prompt_now(self) -> answer.AskMePrompt:
        if self._prompt is None:
            try:
                self._prompt = self._prompt_loader()
            except Exception:  # noqa: BLE001 - a missing or edited prompt refuses
                raise TurnError(503, "prompt_unavailable") from None
        return self._prompt

    def _question(self, body: Any, keys: frozenset[str]) -> tuple[str, Mapping]:
        if not isinstance(body, Mapping) or not set(body) <= keys or "q" not in body:
            raise TurnError(422, "invalid")
        try:
            return rules.askme_question(body["q"]), body
        except rules.RulesError:
            raise TurnError(422, "question_invalid") from None

    def _conversation(self, conversation_id: str) -> dict:
        found = self.store.conversation(conversation_id)
        if found is None:
            raise TurnError(404, "not_found")
        conversation = found["conversation"]
        if conversation.get("readable") is False:
            raise TurnError(409, "conversation_unreadable")
        return conversation

    def _listed_terms(self, own_data: bool) -> frozenset:
        try:
            return ask.current_listed_terms(self.medicine_terms)
        except ask.AskError:
            if own_data:
                # §8.1: 503 only with own data off; with it on the notice just lacks the names.
                return frozenset()
            raise TurnError(503, "medicine_list_unavailable") from None

    def _check_consent(self, conversation: Mapping[str, Any]) -> None:
        """M2: own data needs the consent of this build's text version, globally and for the
        conversation. 403 `consent_outdated` with `consent` "global" or "conversation"."""
        try:
            stored = self.store.settings().get("consent")
        except askme_store.Unreadable:
            raise TurnError(503, "settings_unreadable") from None
        version = stored.get("version") if isinstance(stored, Mapping) else None
        if version != texts.GLOBAL_CONSENT_VERSION:
            raise TurnError(403, "consent_outdated", {"consent": "global"})
        if conversation.get("consent_version") != texts.GLOBAL_CONSENT_VERSION:
            raise TurnError(403, "consent_outdated", {"consent": "conversation"})

    def _plan(self, conversation_id: str, body: Any, keys: frozenset[str]) -> _Plan:
        question, body = self._question(body, keys)
        requested = body.get("own_data", True)
        if type(requested) is not bool:
            raise TurnError(422, "invalid")
        switches = self.switches.read()
        if not switches.enabled:
            raise TurnError(403, "askme_off")
        conversation = self._conversation(conversation_id)
        own_data = conversation.get("own_data") is True and requested
        if own_data:
            if not switches.owner_data_enabled:
                raise TurnError(403, "owner_data_off")
            if self.gate.stopped():
                raise TurnError(403, "sharing_stopped")
            self._check_consent(conversation)
        terms = self._listed_terms(own_data)
        try:
            history = self.store.history(conversation["id"], context.SENT_STATES, 200)
        except LocalStorageError:
            raise
        except Exception:  # noqa: BLE001 - fixed code only
            raise TurnError(503, "history_unavailable") from None
        chosen, _ = context.earlier_turns(
            history or [], own_data=own_data, scanner=identifiers.Scanner()
        )
        outcome = rules.check(
            question,
            "on" if own_data else "off",
            [turn.question for turn, _ in chosen],
            terms,
        )
        if outcome.outcome == rules.SEND and not own_data:
            # ASKME-06 decision 1: off mode scans the typed question with the patterns only.
            checks = identifiers.Scanner().question_checks(question)
            if checks:
                outcome = rules.RuleOutcome(rules.BLOCK, checks=tuple(checks))
        if outcome.outcome == rules.BLOCK:
            raise TurnError(
                422, "presend_blocked", {"checks": [check.to_json() for check in outcome.checks]}
            )
        return _Plan(question, own_data, conversation, outcome)

    def _planner_date(self) -> date:
        return self.now().astimezone(self.timezone()).date()

    def _papers(self, question: str) -> tuple[dict[str, ask.Paper], str]:
        """§2.2 step 5: the papers above the relevance floor, in search order, at most 8, and
        the papers outcome (`texts.PAPERS_OUTCOMES`): "sent" when at least one passed,
        "relevance_unavailable" when the local relevance model gave no usable figure, else
        "below_floor" (no result, none with an abstract, or none at or above the floor)."""
        q = question[:SEARCH_CHARS]
        results = [
            item
            for item in self.research.search(q, limit=SEARCH_LIMIT) or []
            if isinstance(item, Mapping)
        ]
        ids = [str(item.get("item_id")) for item in results]
        texts_ = self.research.abstracts(ids) if ids else {}
        candidates = []
        for item in results:
            text = texts_.get(str(item.get("item_id")))
            if isinstance(text, str) and text.strip():
                candidates.append((item, ask._clip(text, ABSTRACT_CHARS)))
            if len(candidates) >= PAPER_CANDIDATES:
                break
        if not candidates:
            return {}, texts.PAPERS_BELOW_FLOOR
        passages = [
            "\n".join(part for part in (str(item.get("title") or "").strip(), text) if part)
            for item, text in candidates
        ]
        try:
            scores = self.research.relevance(q, passages)
        except ResearchDown:
            raise
        except Exception:  # noqa: BLE001 - no relevance figure: no paper is sent
            scores = None
        if scores is None or len(scores) != len(candidates):
            return {}, texts.PAPERS_RELEVANCE_UNAVAILABLE
        chosen = [
            (item, text)
            for (item, text), score in zip(candidates, scores, strict=True)
            if isinstance(score, int | float)
            and not isinstance(score, bool)
            and math.isfinite(score)
            and score >= PAPER_FLOOR
        ][:MAX_PAPERS]
        if not chosen:
            return {}, texts.PAPERS_BELOW_FLOOR
        papers = {
            f"P{n}": ask.Paper(f"P{n}", item, text) for n, (item, text) in enumerate(chosen, 1)
        }
        return papers, texts.PAPERS_SENT

    def _build(self, plan: _Plan) -> _Built:
        conversation = plan.conversation
        inner = dict(conversation)
        inner["own_data"] = plan.own_data
        sources = self.sources() if plan.own_data else context.Sources(askme=self.store)
        try:
            built = context.build_context(
                sources,
                inner,
                plan.question,
                planner_date=self._planner_date(),
                timezone=self.timezone(),
            )
        except context.QuestionBlocked as error:
            raise TurnError(
                422, "presend_blocked", {"checks": [c.to_json() for c in error.checks]}
            ) from None
        except identifiers.IdentifierSourcesUnavailable:
            raise TurnError(503, "identifier_sources_unavailable") from None
        except identifiers.IdentifierAfterBuild:
            raise TurnError(500, "identifier_after_build") from None
        except context.ContextError as error:
            status = 500 if error.code == "conversation_invalid" else 503
            if error.code == "conversation_unreadable":
                status = 409
            raise TurnError(status, error.code) from None
        papers, papers_outcome = self._papers(plan.question)
        try:
            request = answer.build_request(
                self._prompt_now(),
                plan.question,
                earlier=built.earlier,
                records=built.records,
                papers=papers,
                code=self.marker(),
                owner_history=plan.own_data and built.earlier_own_data,
            )
        except answer.AnswerBuildError:
            raise TurnError(500, "request_invalid") from None
        notices = list(dict.fromkeys([*plan.outcome.notices, *built.notices]))
        if any(item.category == "blood result" for item in built.items):
            notices.append("ranges_own_reports")
        digest = built.preview_sha256([str(p.item.get("item_id")) for p in papers.values()])
        return _Built(built, papers, request, digest, notices, papers_outcome)

    def _price(self) -> tuple[spend.PriceTable, str, spend.ModelPrice]:
        """The price table, the model and its price; 503 `prices` when none is usable."""
        try:
            model = self.model()
            table = self.prices()
            price = table.require(model, self.now(), ["max_tokens", "response_format"], kind="chat")
        except Exception:  # noqa: BLE001 - stale, missing or refused: a fixed code
            raise TurnError(503, "prices") from None
        return table, model, price

    @staticmethod
    def _worst(price: Any, request: answer.AnswerRequest | None) -> Decimal:
        if request is None:
            bound = STATUS_INPUT_BOUND
        else:
            encoded = json.dumps(
                {"messages": request.messages, "schema": request.schema},
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            bound = len(encoded) + 2048 + model_client.CHAT_OVERHEAD_TOKENS
        return spend.worst_case_usd(price, bound, answer.MAX_TOKENS)

    def worst_case_usd(self, request: answer.AnswerRequest | None = None) -> str | None:
        """One attempt's worst case as decimal text, or None without usable prices."""
        try:
            _, _, price = self._price()
            return spend.money(self._worst(price, request))
        except Exception:  # noqa: BLE001 - no figure
            return None

    def spend(self) -> dict[str, Any] | None:
        """`guard.askme_spend()` with `alert_last_hour` (M1); None when it cannot be read."""
        try:
            report = dict(self.guard().askme_spend())
        except Exception:  # noqa: BLE001
            return None
        try:
            alert = Decimal(self.store.velocity()["alert_usd_per_hour"])
            report["alert_last_hour"] = Decimal(report["last_hour_usd"]) >= alert
        except Exception:  # noqa: BLE001
            report["alert_last_hour"] = None
        return report

    # ----------------------------------------------------------------- prepare

    def prepare(self, conversation_id: str, body: Any) -> dict[str, Any]:
        plan = self._plan(conversation_id, body, frozenset({"q", "own_data"}))
        if plan.outcome.outcome == rules.REFUSE:
            return self._refusal_answer(plan)
        built = self._build(plan)
        if self._no_papers(plan, built):
            # HS-BATCH-3 M1: the turn would not be sent; nothing is previewed.
            return {
                "outcome": "refuse",
                "own_data": plan.own_data,
                "refusal": {
                    "code": texts.NO_PAPERS_VERDICT,
                    "text": texts.nothing_sent_text(built.papers_outcome, own_data=plan.own_data),
                },
                "notices": built.notices,
                "papers_outcome": built.papers_outcome,
                # HS-BATCH-3 m-B: what the context held back, as `preview` lists it.
                **_held_back(built.context),
                "turn_worst_case_usd": None,
            }
        preview = built.context.preview([str(p.item.get("item_id")) for p in built.papers.values()])
        preview["preview_id"] = self.previews.issue(plan.conversation["id"], built.digest)
        preview["papers"] = [_paper(p) for p in built.papers.values()]
        return {
            "outcome": "send",
            "own_data": plan.own_data,
            "preview": preview,
            "notices": built.notices,
            "papers_outcome": built.papers_outcome,
            "turn_worst_case_usd": self.worst_case_usd(built.request),
        }

    @staticmethod
    def _no_papers(plan: _Plan, built: _Built) -> bool:
        """HS-BATCH-3 M1 and D1: no paper to send, and own data off or no owner record in the
        context (earlier turns do not count): the turn is answered on this PC."""
        return not built.papers and (not plan.own_data or not built.context.items)

    @staticmethod
    def _refusal_fields(outcome: rules.RuleOutcome) -> dict[str, Any]:
        refusal = outcome.refusal or ""
        verdict = {"off-range": "decision", "off-personal": "personal"}.get(refusal, refusal)
        notices = list(outcome.notices)
        if refusal == "off-range":
            notices.append("off_range")
        return {"verdict": verdict, "text": " ".join(outcome.texts), "notices": notices}

    def _refusal_answer(self, plan: _Plan) -> dict[str, Any]:
        fields = self._refusal_fields(plan.outcome)
        return {
            "outcome": "refuse",
            "own_data": plan.own_data,
            "refusal": {"code": fields["verdict"], "text": fields["text"]},
            "notices": fields["notices"],
            "turn_worst_case_usd": None,
        }

    # ----------------------------------------------------------------- turn

    def turn(self, conversation_id: str, body: Any) -> tuple[int, dict[str, Any]]:
        """`POST /v1/askme/conversations/{id}/turns`. Returns (HTTP status, body)."""
        plan = self._plan(
            conversation_id, body, frozenset({"q", "preview_id", "preview_sha256", "own_data"})
        )
        if plan.outcome.outcome == rules.REFUSE:
            return 200, {"turn": present_turn(self._save_refusal(plan)), "spend": self.spend()}
        try:
            velocity = self.store.velocity()
        except askme_store.Unreadable:
            raise TurnError(503, "settings_unreadable") from None
        token = self.velocity.acquire(velocity["min_seconds"], velocity["per_hour"])
        # A send start is counted from `begin_turn` on (step 6); before it the start is given
        # back, so a refused or failed preparation does not use the owner's hourly bound.
        progress = {"begun": False}
        try:
            with self.store.turn_lock(plan.conversation["id"]):
                return self._locked_turn(plan, body, progress)
        finally:
            self.velocity.release(token, sent=progress["begun"])

    def _save_refusal(self, plan: _Plan) -> dict[str, Any]:
        fields = self._refusal_fields(plan.outcome)
        turn = {
            "question": plan.question,
            "state": "refused",
            "own_data": plan.own_data,
            **fields,
            "receipt": {"sent": False},
        }
        return self._saved_final(plan, turn)

    def _saved_final(self, plan: _Plan, turn: dict[str, Any]) -> dict[str, Any]:
        """A turn that sent nothing (a rule refusal or a local no-answer), saved final
        (`pending=False`), as the store returns it. Given the conversation revision read in
        `_plan`, as the pending path is (HS-BATCH-3 review L3): a conversation changed
        meanwhile is 409 `conversation_changed` and nothing is saved."""
        try:
            saved = self.store.begin_turn(
                plan.conversation["id"],
                turn,
                pending=False,
                revision=plan.conversation["revision"],
            )
        except RevisionConflict:
            raise TurnError(409, "conversation_changed") from None
        if saved is None:
            raise TurnError(404, "not_found")
        return {
            **turn,
            "turn_id": saved["turn_id"],
            "ordinal": saved["ordinal"],
            "created_at": saved["created_at"],
            "pending": False,
            "readable": True,
        }

    def _save_no_papers(self, plan: _Plan, built: _Built) -> dict[str, Any]:
        """HS-BATCH-3 M1 and D1: the local no-answer of a turn without papers (and, with own
        data on, without owner records), saved final like a refusal (no share row,
        `receipt.sent` false)."""
        turn = {
            "question": plan.question,
            "state": "refused",
            "own_data": plan.own_data,
            "verdict": texts.NO_PAPERS_VERDICT,
            "text": texts.nothing_sent_text(built.papers_outcome, own_data=plan.own_data),
            "notices": built.notices,
            "papers_outcome": built.papers_outcome,
            # HS-BATCH-3 m-B: what the context held back, where a sent turn's receipt has it.
            "receipt": {"sent": False, **_held_back(built.context)},
        }
        return self._saved_final(plan, turn)

    def _check_preview(self, plan: _Plan, body: Mapping, built: _Built) -> None:
        if not (plan.own_data and plan.conversation.get("preview_each_turn") is True):
            return
        preview_id = body.get("preview_id")
        if preview_id is None:
            raise TurnError(409, "preview_required")
        sha = body.get("preview_sha256")
        if sha is not None and sha != built.digest:
            self.previews.check(preview_id, plan.conversation["id"], "0" * 64)
            raise TurnError(409, "preview_changed")
        if self.previews.check(preview_id, plan.conversation["id"], built.digest) != "ok":
            raise TurnError(409, "preview_changed")

    def _locked_turn(
        self, plan: _Plan, body: Mapping, progress: dict[str, bool]
    ) -> tuple[int, dict[str, Any]]:
        built = self._build(plan)
        if self._no_papers(plan, built):
            # HS-BATCH-3 M1 and D1: before the preview check, the key, the price, the spend
            # guard and `begin_turn` with a pending turn: nothing is sent, spent or written to the ledger.
            return 200, {"turn": present_turn(self._save_no_papers(plan, built)),
                         "spend": self.spend()}  # fmt: skip
        self._check_preview(plan, body, built)
        selection = self.key()
        if selection.key is None:
            code = "key_unreadable" if selection.reason == "key-unreadable" else "no_key"
            raise TurnError(503, code)
        table, model, price = self._price()
        try:
            per_attempt = self._worst(price, built.request)
        except Exception:  # noqa: BLE001
            raise TurnError(503, "prices") from None
        guard = self.guard()
        if guard.ledger_latched:
            raise TurnError(503, "ledger")
        if plan.own_data and self.gate.stopped():
            raise TurnError(403, "sharing_stopped")
        with ExitStack() as stack:
            try:
                stack.enter_context(
                    guard.turn(per_attempt * model_client.MAX_ATTEMPTS, feature=answer.FEATURE)
                )
            except (spend.SpendError, spend.CapReached):
                raise TurnError(503, "ledger") from None
            return self._send(plan, built, selection.key, table, model, guard, progress)

    def _receipt_draft(self, plan: _Plan, built: _Built, model: str) -> dict[str, Any]:
        receipt = built.context.receipt()
        receipt.update(
            sent=True,
            item_ids=[str(p.item.get("item_id")) for p in built.papers.values()],
            model=model,
        )
        return receipt

    def _send(
        self,
        plan: _Plan,
        built: _Built,
        key: model_client.ApiKey,
        table: spend.PriceTable,
        model: str,
        guard: spend.SpendGuard,
        progress: dict[str, bool],
    ) -> tuple[int, dict[str, Any]]:
        conversation_id = plan.conversation["id"]
        receipt = self._receipt_draft(plan, built, model)
        share = None
        if plan.own_data:
            classes = list(dict.fromkeys([*built.context.field_classes,
                                          *plan.outcome.field_classes]))  # fmt: skip
            share = {
                "model": model,
                "provider_policy": PROVIDER_POLICY,
                "field_classes": classes,
                "item_count": len(built.context.items),
                "question_chars": built.request.question_chars,
            }
        pending = {
            "question": plan.question,
            "state": "pending",
            "own_data": plan.own_data,
            "notices": built.notices,
            "papers_outcome": built.papers_outcome,
            "receipt": receipt,
        }
        try:
            begun = self.store.begin_turn(
                conversation_id,
                pending,
                pending=True,
                share=share,
                revision=plan.conversation["revision"],
            )
        except askme_store.SharingStopped:
            raise TurnError(403, "sharing_stopped") from None
        except (askme_store.OwnDataOff, RevisionConflict):
            # M1: the conversation changed after it was read (a category removed, own data
            # turned off, consent given again): nothing is saved or sent.
            raise TurnError(409, "conversation_changed") from None
        if begun is None:
            raise TurnError(404, "not_found")
        progress["begun"] = True
        transport = GuardedTransport(
            self.transport or model_client.https_transport,
            built.context,
            built.request,
            stopped=self.gate.stopped if plan.own_data else None,
        )
        client = model_client.ModelClient(
            key, table, guard, transport=transport, now=self.now, **self._client_options
        )
        status = 200
        failure: str | None = None
        code: str | None = None
        completion_status = "sent"
        attempts, providers, cost = 0, [], None
        result: answer.AnswerResult | None = None
        try:
            chat = answer.send(client, model=model, request=built.request)
        except model_client.ModelClientError as error:
            attempts = min(error.requests, model_client.MAX_ATTEMPTS)
            providers = _providers(error.providers)
            cost = _cost(error.cost_usd)
            completion_status = "provider_mismatch" if error.code in MISMATCH_CODES else "failed"
            if error.code in KEY_LIMIT_CODES or error.http_status in (402, 429):
                failure, status = "key_limit", error.http_status or 429
                code = "key_limit"
            elif error.code in LEDGER_CODES:
                failure, status, code = "ledger", 503, "ledger"
            elif error.code == "timeout":
                failure, status, code = "timeout", 504, "timeout"
            elif error.code in PRICE_CODES and attempts == 0:
                failure, status, code = "unavailable", 503, "prices"
            else:
                failure, status, code = "unavailable", 502, "unavailable"
        except SharingStoppedMidTurn:
            # M3: stopped between attempts (or before the first): no further attempt.
            attempts = transport.attempts
            completion_status = "failed"
            failure, status, code = "sharing_stopped", 403, "sharing_stopped"
        except (identifiers.IdentifierAfterBuild, PayloadChanged) as error:
            attempts = transport.attempts
            completion_status = "failed"
            failure, status = "blocked", 500
            code = (
                "identifier_after_build"
                if isinstance(error, identifiers.IdentifierAfterBuild)
                else "payload_changed"
            )
        except (spend.CapReached, spend.SpendError):
            attempts = transport.attempts
            completion_status = "failed" if attempts == 0 else "outcome_unknown"
            failure, status, code = "ledger", 503, "ledger"
        except Exception:  # noqa: BLE001 - whether it went out is not known
            attempts = transport.attempts
            completion_status = "outcome_unknown" if attempts else "failed"
            failure, status, code = "unavailable", 502, "unavailable"
        else:
            attempts = min(chat.attempts, model_client.MAX_ATTEMPTS)
            providers = _providers(chat.providers)
            cost = _cost(chat.cost_usd)
            try:
                result = answer.validate(
                    chat.content,
                    question=plan.question,
                    records=built.context.records,
                    papers=built.papers,
                    earlier=built.context.earlier,
                    own_data=plan.own_data,
                )
            except Exception:  # noqa: BLE001 - L3: a paid answer that cannot be checked
                result = _schema_invalid()
        receipt.update(sent=attempts > 0, attempts=attempts, providers=providers, cost_usd=cost)
        try:
            final = self._final_turn(plan, built, receipt, result, failure)
        except Exception:  # noqa: BLE001 - L3: never leave a sent turn pending
            final = self._final_turn(plan, built, receipt, _schema_invalid(), failure)
        completion = None
        if share is not None:
            if completion_status == "sent" and failure is not None:
                completion_status = "failed"
            completion = {
                "status": completion_status,
                "attempts": attempts,
                "providers": providers,
                "cost_usd": cost,
            }
        saved = self._finish(
            conversation_id, begun, final, completion, plan, receipt, built.papers_outcome
        )
        if saved is None:  # the conversation was deleted meanwhile; the completion is written
            saved = {
                **final,
                "turn_id": begun["turn_id"],
                "ordinal": begun["ordinal"],
                "created_at": begun["created_at"],
                "pending": False,
                "readable": True,
            }
        payload: dict[str, Any] = {"turn": present_turn(saved), "spend": self.spend()}
        if code is not None:
            payload = {"askme": code, **payload}
        return status, payload

    def _finish(
        self,
        conversation_id: str,
        begun: Mapping[str, Any],
        final: dict[str, Any],
        completion: dict[str, Any] | None,
        plan: _Plan,
        receipt: dict[str, Any],
        papers_outcome: str,
    ) -> dict[str, Any] | None:
        """L3: `finish_turn`, tried again once with the same turn, then once with a plain
        `failed` turn (a turn the store refuses, such as one too large, still closes its share
        completion). A turn already final (the earlier try committed) counts as saved. The
        last failure propagates: the turn then stays pending and reads `outcome_unknown`."""
        plain = {
            "question": plan.question,
            "own_data": plan.own_data,
            "state": "failed",
            "failure": "unavailable",
            "text": ask.UNAVAILABLE_TEXT,
            "papers_outcome": papers_outcome,
            "receipt": receipt,
        }
        tries = (final, final, plain)
        for number, turn_object in enumerate(tries, 1):
            try:
                return self.store.finish_turn(
                    conversation_id,
                    begun["turn_id"],
                    turn_object,
                    share_id=begun["share_id"],
                    completion=completion,
                )
            except askme_store.TurnNotPending:
                if number == 1:
                    raise
                return None
            except Exception:  # tried again; the last failure propagates
                if number == len(tries):
                    raise
        return None  # pragma: no cover - the loop returns or raises

    def _final_turn(
        self,
        plan: _Plan,
        built: _Built,
        receipt: dict[str, Any],
        result: answer.AnswerResult | None,
        failure: str | None,
    ) -> dict[str, Any]:
        papers = [_paper(p) for p in built.papers.values()]
        turn: dict[str, Any] = {
            "question": plan.question,
            "own_data": plan.own_data,
            "notices": built.notices,
            "papers": papers,
            "papers_outcome": built.papers_outcome,
            "receipt": receipt,
        }
        if result is None:
            turn.update(state="failed", failure=failure, text=ask.UNAVAILABLE_TEXT)
            return turn
        if result.state in answer.REFUSAL_VERDICTS:
            # The model judged the question a diagnosis or decision question (§6.3): saved as
            # refused, but it was sent (receipt.sent true), with the fixed text.
            turn.update(state="refused", verdict=result.state, text=result.fixed_text,
                        refused_by="model")  # fmt: skip
            return turn
        cited = set(result.research.refs)
        turn.update(
            state=result.state,
            verdict=result.verdict,
            records=_sentences(result.records),
            research=_sentences(result.research),
            withheld=[
                name
                for name, section in (("records", result.records), ("research", result.research))
                if section.withheld
            ],
            codes=list(result.codes)
            + [c for s in (result.records, result.research) for c in s.codes],
            citations=[paper for paper in papers if paper["ref"] in cited],
            label=result.label() if result.state in ("answered", "partial") else None,
        )
        if result.fixed_text:
            turn["text"] = result.fixed_text
        return turn


__all__ = [
    "MAX_IN_FLIGHT",
    "PAPER_FLOOR",
    "GuardedTransport",
    "PayloadChanged",
    "ResearchDown",
    "SharingStoppedMidTurn",
    "TurnEngine",
    "TurnError",
    "VelocityLimiter",
    "ledger_send_times",
    "postgres_send_times",
    "present_turn",
    "record_refs",
]
