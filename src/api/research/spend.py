"""AI spend control for the public research layer (ADR-016 rev2, RD12; RESEARCH_LAYER §6.6).

Local caps, checked before every hosted model call (RD12, lead decision D3; CHAT-02, HD5, HD6):

- the research job (`summary`, `embed_bulk`, `price_refresh`): $2.00 per UTC day by default
  (`daily-cap`);
- the questions group (`QUESTION_FEATURES`: Ask AI `expand`, `rerank`, `answer`; the research
  chat `chat_expand`, `chat_rerank`, `chat_answer`; ADR-019 `nutrition_plan`,
  `nutrition_targets`): $3.00 per UTC day (`questions-daily-cap`) and $15.00 per UTC month
  (`questions-monthly-cap`) by default;
- all capped model spend together (`CAPPED_FEATURES`: the job and the questions group, not
  Ask me): $20.00 per UTC month by default (`monthly-cap`).

The literature-interval extraction (`interval_extract`, PANEL_EXAM_PLANNING §5.8, EXAMS-07) is a
job feature, so the job's daily cap and the monthly cap cover it. It also has its own daily
sub-cap, $0.50 per UTC day by default (`ai.intervals.daily_usd` in research.json,
`intervals-daily-cap`), over `interval_extract` alone. The job integration reports spend as
integer micro-dollars (`to_microusd`, the `spend_microusd` progress value).

Ask me (`askme_answer`, ASK_ME §9.2, ASKME-03) has **no app cap** (owner, 12 December 2026). It
is its own group, `askme`, outside `QUESTION_FEATURES`; no cap code ever refuses it, and its
spend is left out of every cap sum (`daily-cap`, `questions-*`, `monthly-cap` all sum
`CAPPED_FEATURES` or less), so Ask me never pauses the other features. What still applies to
it: one ledger row per attempt, the ledger latch, a fresh price table and the ZDR refusal. Its
spend today, this month and in the last hour is reported by `SpendGuard.askme_spend`. The only
spending bound is the key-side limit at OpenRouter.

A chat turn reserves the worst case of all its steps before its first send (`SpendGuard.turn`);
each step's attempts then draw on that hold, so a turn that fits the caps at its start is not
refused half way for its own steps.

Ledger latch (HEALTH_PAGE_AND_CHAT §7.6, M5): when a ledger write fails after a send, the
reservation stays held, the record is kept in memory, and every later `reserve` first retries
the unwritten records. Until one succeeds no further hosted call of any feature is allowed
(`ledger-unavailable`), so the caps never undercount. A retried write that had in fact landed
counts twice, which errs on the side of the caps.

The two OpenRouter keys keep their own key-side limits as a backstop. Reservations are held per
process, so a call in flight in the job and one in Ask AI can together pass the shared monthly
cap by at most their two worst cases (a fraction of a cent for a summary).

Before a call, the worst case (input bound × the highest input price plus `max_tokens` × the
highest output price, plus any per-request fee, over every compliant endpoint and every price
tier that could apply) is added to what the ledger already holds for the UTC day and month and
to what other calls in this process have reserved. Over a cap the call is refused before
anything is sent (`CapReached`). After the call, the provider's `usage.cost` is recorded; when
it is missing, the worst case is recorded instead.

The price table is rebuilt from three public OpenRouter lists, fetched without a key:

- `GET https://openrouter.ai/api/v1/models` (chat models; pricing in USD per token as strings,
  with `overrides` for long-context tiers) —
  https://openrouter.ai/docs/api/api-reference/models/get-models
- `GET https://openrouter.ai/api/v1/embeddings/models` (embedding models) —
  https://openrouter.ai/docs/api/reference/embeddings
- `GET https://openrouter.ai/api/v1/endpoints/zdr` (every zero-data-retention endpoint, with
  its own pricing, `supported_parameters` and a `safety_retention` flag) —
  https://openrouter.ai/docs/guides/features/zdr

A request with `zdr: true` may still be routed to a Safety Retention endpoint unless the
account is set to "ZDR only" (same page). A model is therefore refused when any of its listed
ZDR endpoints has `safety_retention: true`, when it has no ZDR endpoint, when it is missing from
the catalogue or expired, or when a price cannot be read. Checked 11 December 2026.

Records match `research.model_request` (src/api/research/migrations/0004_ai.sql): feature,
model, provider, token counts, cost, item count and public item IDs, whether the owner's
question was included and only its length. There is no field for a prompt, a question or an
answer.
"""

import contextlib
import contextvars
import dataclasses
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

FEATURES = (
    "summary", "embed_bulk", "expand", "rerank", "answer", "price_refresh",
    "chat_expand", "chat_rerank", "chat_answer", "nutrition_plan", "nutrition_targets",
    "interval_extract", "askme_answer",
)  # fmt: skip
JOB_FEATURES = frozenset({"summary", "embed_bulk", "price_refresh", "interval_extract"})
# The features under the interval sub-cap (PANEL_EXAM_PLANNING §5.8); public text only.
INTERVAL_FEATURES = frozenset({"interval_extract"})
# The questions group (CHAT-02, M5): the capped features that send text the owner typed or
# chose. The name ASK_FEATURES is kept for existing callers.
QUESTION_FEATURES = frozenset(
    {"expand", "rerank", "answer", "chat_expand", "chat_rerank", "chat_answer",
     "nutrition_plan", "nutrition_targets"}
)  # fmt: skip
ASK_FEATURES = QUESTION_FEATURES
# The Ask me group (ASK_ME §9.2): no app cap, and not part of any cap sum.
ASKME_FEATURES = frozenset({"askme_answer"})
# `model_request.includes_owner_question` is true exactly for these (0008_askme.sql).
OWNER_QUESTION_FEATURES = QUESTION_FEATURES | ASKME_FEATURES
# M5 with HB-1: owner data may reach only these steps. `chat_answer` never receives it.
OWNER_DATA_FEATURES = frozenset(
    {"chat_expand", "chat_rerank", "nutrition_plan", "nutrition_targets", "askme_answer"}
)
# Every feature some cap covers: what the $20 `monthly-cap` sums. Ask me is not among them.
CAPPED_FEATURES = JOB_FEATURES | QUESTION_FEATURES
# Kept for existing callers (`ui_store`, `ai_eval`), which use it as "spend against the monthly
# cap"; since ASKME-03 it is the capped features, not every feature (`FEATURES` is that).
ALL_FEATURES = CAPPED_FEATURES
CAP_CODES = (
    "daily-cap", "intervals-daily-cap", "questions-daily-cap", "questions-monthly-cap",
    "monthly-cap",
)  # fmt: skip
# RD13 defaults; RESEARCH-11 reads the configured IDs from `ai.models` in research.json.
# `interval_extract`: PANEL_EXAM_PLANNING §5.3 (EXAMS-08 adds the `ai.models` key).
DEFAULT_MODELS = {
    "summary": "anthropic/claude-haiku-5.5",
    "expand": "anthropic/claude-haiku-5.5",
    "rerank": "anthropic/claude-haiku-5.5",
    "answer": "anthropic/claude-sonnet-5.5",
    "embed_bulk": "intfloat/multilingual-e5-large",
    "interval_extract": "anthropic/claude-haiku-5.5",
    # ASK_ME §9: the Ask me answer step; served by Google and Amazon Bedrock ZDR endpoints
    # (OpenRouter ZDR list, as read for the design on 12 Dec 2026).
    "askme_answer": "anthropic/claude-sonnet-5.5",
}
_INTERVAL_KEYS = frozenset({"enabled", "daily_usd"})
# The `model` value of a price refresh record: the public lists, not a model.
PRICE_REFRESH_MODEL = "openrouter/public-lists"
PRICE_TABLE_VERSION = 1
# The lists are checked daily (§6.6); a table older than this refuses every hosted call.
PRICE_MAX_AGE = timedelta(hours=36)
MAX_QUESTION_CHARS = 2000
MAX_ITEM_IDS = 1000
MAX_LEDGER_BYTES = 64 * 1024 * 1024
MAX_PRICE_TABLE_BYTES = 1024 * 1024
_MICRO = Decimal("0.000001")
_COST_LIMIT = Decimal(10000)  # numeric(10, 6)
_INT32 = 2**31 - 1
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
OUTCOME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class SpendError(ValueError):
    """Bad spend input or an unusable ledger or price table; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class CapReached(SpendError):
    """The call would exceed a cap; nothing more was sent. `code` names the cap.

    Raised before a retry, `cost_usd` and `requests` carry what the call's earlier attempts
    recorded in the ledger (0 when the first attempt was refused).
    """

    def __init__(self, code: str, cost_usd: Decimal = Decimal(0), requests: int = 0):
        super().__init__(code)
        self.cost_usd = cost_usd
        self.requests = requests


class PriceError(SpendError):
    """The model may not be called: stale table, refused model or unsupported parameter."""


# ---------------------------------------------------------------------- money


def to_usd(value: Any) -> Decimal:
    """A non-negative, finite amount in USD, rounded up to the micro-dollar the schema stores."""
    if isinstance(value, bool):
        raise SpendError("amount-invalid")
    try:
        amount = Decimal(str(value)) if isinstance(value, float | int) else Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise SpendError("amount-invalid") from None
    if not amount.is_finite() or amount < 0:
        raise SpendError("amount-invalid")
    amount = amount.quantize(_MICRO, rounding=ROUND_CEILING)
    if amount >= _COST_LIMIT:
        raise SpendError("amount-too-large")
    return amount


def to_microusd(value: Any) -> int:
    """An amount as whole micro-dollars (rounded up, as `to_usd`), for integer-only progress
    values such as the interval job's `spend_microusd` (CONTAINER_PLATFORM §4.6)."""
    return int(to_usd(value) / _MICRO)


def _price(value: Any) -> Decimal:
    """A per-token or per-request price from an OpenRouter list (a decimal string)."""
    if value is None:
        return Decimal(0)
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise SpendError("price-invalid")
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        raise SpendError("price-invalid") from None
    # OpenRouter uses negative prices for routers whose price is not known in advance.
    if not price.is_finite() or price < 0 or price > 1:
        raise SpendError("price-invalid")
    return price


@dataclass(frozen=True)
class Caps:
    """`ask_*` are the questions-group caps (Ask AI, chat, nutrition; the names are kept for
    the existing `research.json` keys). `ask_monthly_usd=None` means no questions-month cap,
    which only code can ask for: in the configuration a null takes the default (HD6).

    `intervals_daily_usd` is the interval extraction's daily sub-cap (PANEL_EXAM_PLANNING
    §5.8), checked in addition to the job's daily cap and the monthly cap."""

    daily_usd: Decimal = Decimal("2.00")
    monthly_usd: Decimal = Decimal("20.00")
    ask_daily_usd: Decimal = Decimal("3.00")
    ask_monthly_usd: Decimal | None = Decimal("15.00")
    intervals_daily_usd: Decimal = Decimal("0.50")

    def __post_init__(self):
        for name in (
            "daily_usd", "monthly_usd", "ask_daily_usd", "ask_monthly_usd", "intervals_daily_usd",
        ):  # fmt: skip
            value = getattr(self, name)
            if value is None and name == "ask_monthly_usd":
                continue
            object.__setattr__(self, name, to_usd(value))

    @classmethod
    def from_config(cls, ai: Mapping[str, Any]) -> "Caps":
        """From the `ai` object of research.json; absent keys keep the defaults.

        An `ask_monthly_usd` of null also takes the default ($15.00, HD6): the configuration
        example of RESEARCH-11 wrote null, and that must not silently drop the owner's cap.
        The interval sub-cap is `ai.intervals.daily_usd`; a null there takes the default too.
        """
        defaults = cls()
        monthly_questions = ai.get("ask_monthly_usd")
        intervals = ai.get("intervals")
        if intervals is None:
            intervals = {}
        if not isinstance(intervals, Mapping) or not set(intervals) <= _INTERVAL_KEYS:
            raise SpendError("caps-invalid")
        intervals_daily = intervals.get("daily_usd")
        return cls(
            daily_usd=ai.get("daily_usd", defaults.daily_usd),
            monthly_usd=ai.get("monthly_usd", defaults.monthly_usd),
            ask_daily_usd=ai.get("ask_daily_usd", defaults.ask_daily_usd),
            ask_monthly_usd=(
                defaults.ask_monthly_usd if monthly_questions is None else monthly_questions
            ),
            intervals_daily_usd=(
                defaults.intervals_daily_usd if intervals_daily is None else intervals_daily
            ),
        )


def feature_group(feature: str) -> str:
    if feature in JOB_FEATURES:
        return "job"
    if feature in QUESTION_FEATURES:
        return "questions"
    if feature in ASKME_FEATURES:
        return "askme"
    raise SpendError("feature-invalid")


def includes_owner_question(feature: str) -> bool:
    """`model_request.includes_owner_question` for a feature: the questions group (M5) and the
    Ask me answer, which is not in that group but always carries the typed question."""
    return feature in OWNER_QUESTION_FEATURES


def day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """The UTC day containing `now`, as [start, end)."""
    now = _utc(now)
    start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """The UTC month containing `now`, as [start, end)."""
    now = _utc(now)
    start = datetime(now.year, now.month, 1, tzinfo=UTC)
    end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=UTC)
    return start, end


def _utc(moment: datetime) -> datetime:
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise SpendError("time-not-aware")
    return moment.astimezone(UTC)


def resets_at(code: str, now: datetime) -> datetime:
    """When the cap named by a `CapReached` code next resets: the end of the UTC day for the
    daily caps, of the UTC month for the monthly ones."""
    if code in ("daily-cap", "intervals-daily-cap", "questions-daily-cap"):
        return day_bounds(now)[1]
    if code in ("monthly-cap", "questions-monthly-cap"):
        return month_bounds(now)[1]
    raise SpendError("cap-invalid")


def money(amount: Decimal) -> str:
    """A USD amount as a decimal string for the API: at least two places, no trailing zeros
    beyond them ("3.00", "0.42", "0.0213")."""
    text = format(to_usd(amount).normalize(), "f")
    whole, _, cents = text.partition(".")
    return f"{whole}.{cents.ljust(2, '0')}"


# ---------------------------------------------------------------------- records


@dataclass(frozen=True)
class ModelRequestRecord:
    """One row of `research.model_request`; validated against the table's checks."""

    at: datetime
    feature: str
    model: str
    outcome: str
    includes_owner_question: bool
    cost_usd: Decimal = Decimal(0)
    provider: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    item_count: int = 0
    item_ids: tuple[str, ...] = ()
    question_chars: int | None = None
    http_status: int | None = None
    # CHAT-01 columns (M5): owner data only on the expand, re-rank and nutrition steps.
    includes_owner_data: bool = False
    owner_item_count: int | None = None

    def __post_init__(self):
        object.__setattr__(self, "at", _utc(self.at))
        if self.feature not in FEATURES:
            raise SpendError("feature-invalid")
        if not isinstance(self.model, str) or MODEL_ID.fullmatch(self.model) is None:
            raise SpendError("model-invalid")
        if self.provider is not None and (
            not isinstance(self.provider, str) or PROVIDER_NAME.fullmatch(self.provider) is None
        ):
            raise SpendError("provider-invalid")
        if not isinstance(self.outcome, str) or OUTCOME.fullmatch(self.outcome) is None:
            raise SpendError("outcome-invalid")
        object.__setattr__(self, "cost_usd", to_usd(self.cost_usd))
        for name in ("prompt_tokens", "completion_tokens", "cached_tokens"):
            value = getattr(self, name)
            if value is not None and not _count(value):
                raise SpendError("tokens-invalid")
        if not _count(self.item_count):
            raise SpendError("item-count-invalid")
        ids = tuple(self.item_ids)
        if len(ids) > min(self.item_count, MAX_ITEM_IDS) or any(
            not isinstance(item, str) or _UUID.fullmatch(item) is None for item in ids
        ):
            raise SpendError("item-ids-invalid")
        # M3 (0008_askme.sql): an Ask me row never lists the papers sent; item_count counts them.
        if ids and self.feature in ASKME_FEATURES:
            raise SpendError("item-ids-invalid")
        object.__setattr__(self, "item_ids", ids)
        if self.includes_owner_question is not includes_owner_question(self.feature):
            raise SpendError("owner-question-flag-invalid")
        if self.includes_owner_question:
            if not _count(self.question_chars) or not 1 <= self.question_chars <= (
                MAX_QUESTION_CHARS
            ):
                raise SpendError("question-chars-invalid")
        elif self.question_chars is not None:
            raise SpendError("question-chars-invalid")
        if self.http_status is not None and (
            not _count(self.http_status) or not 100 <= self.http_status <= 599
        ):
            raise SpendError("http-status-invalid")
        if type(self.includes_owner_data) is not bool:
            raise SpendError("owner-data-flag-invalid")
        if self.includes_owner_data:
            if self.feature not in OWNER_DATA_FEATURES:
                raise SpendError("owner-data-flag-invalid")
            if not _count(self.owner_item_count) or self.owner_item_count < 1:
                raise SpendError("owner-item-count-invalid")
        elif self.owner_item_count is not None:
            raise SpendError("owner-item-count-invalid")

    def as_row(self) -> dict[str, Any]:
        """Parameters for `INSERT_SQL` (or `INSERT_OWNER_SQL`, which also names the CHAT-01
        columns); `INSERT_SQL` leaves them to their defaults."""
        return {
            "at": self.at,
            "feature": self.feature,
            "model": self.model,
            "provider": self.provider,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": self.cost_usd,
            "item_count": self.item_count,
            "item_ids": list(self.item_ids),
            "includes_owner_question": self.includes_owner_question,
            "question_chars": self.question_chars,
            "http_status": self.http_status,
            "outcome": self.outcome,
            "includes_owner_data": self.includes_owner_data,
            "owner_item_count": self.owner_item_count,
        }

    def to_json(self) -> dict[str, Any]:
        row = self.as_row()
        row["at"] = self.at.isoformat()
        row["cost_usd"] = str(self.cost_usd)
        return row

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ModelRequestRecord":
        # Lines written before CHAT-02 lack the two owner-data fields.
        if not isinstance(data, Mapping) or set(data) not in (
            set(_RECORD_FIELDS),
            set(_RECORD_FIELDS) - set(_OWNER_FIELDS),
        ):
            raise SpendError("ledger-invalid")
        values = dict(data)
        try:
            values["at"] = datetime.fromisoformat(values["at"])
        except (TypeError, ValueError):
            raise SpendError("ledger-invalid") from None
        values["item_ids"] = tuple(values["item_ids"] or ())
        return cls(**values)


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _INT32


_RECORD_FIELDS = (
    "at",
    "feature",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "cost_usd",
    "item_count",
    "item_ids",
    "includes_owner_question",
    "question_chars",
    "http_status",
    "outcome",
    "includes_owner_data",
    "owner_item_count",
)
_OWNER_FIELDS = ("includes_owner_data", "owner_item_count")

INSERT_SQL = (
    "INSERT INTO research.model_request (at, feature, model, provider, prompt_tokens, "
    "completion_tokens, cached_tokens, cost_usd, item_count, item_ids, includes_owner_question, "
    "question_chars, http_status, outcome) VALUES (%(at)s, %(feature)s, %(model)s, %(provider)s, "
    "%(prompt_tokens)s, %(completion_tokens)s, %(cached_tokens)s, %(cost_usd)s, %(item_count)s, "
    "%(item_ids)s::uuid[], %(includes_owner_question)s, %(question_chars)s, %(http_status)s, "
    "%(outcome)s)"
)
# Rows with owner data name the CHAT-01 columns; on a schema without them the insert fails,
# and the ledger latch then stops further sends (fail closed).
INSERT_OWNER_SQL = (
    "INSERT INTO research.model_request (at, feature, model, provider, prompt_tokens, "
    "completion_tokens, cached_tokens, cost_usd, item_count, item_ids, includes_owner_question, "
    "question_chars, http_status, outcome, includes_owner_data, owner_item_count) VALUES "
    "(%(at)s, %(feature)s, %(model)s, %(provider)s, %(prompt_tokens)s, %(completion_tokens)s, "
    "%(cached_tokens)s, %(cost_usd)s, %(item_count)s, %(item_ids)s::uuid[], "
    "%(includes_owner_question)s, %(question_chars)s, %(http_status)s, %(outcome)s, "
    "%(includes_owner_data)s, %(owner_item_count)s)"
)
SPENT_SQL = (
    "SELECT coalesce(sum(cost_usd), 0) FROM research.model_request "
    "WHERE feature = ANY(%(features)s) AND at >= %(start)s AND at < %(end)s"
)


# ---------------------------------------------------------------------- ledgers


class Ledger(Protocol):
    def spent(self, features: Iterable[str], start: datetime, end: datetime) -> Decimal: ...

    def record(self, record: ModelRequestRecord) -> None: ...


class MemoryLedger:
    """In-process ledger for tests and dry runs."""

    def __init__(self, records: Iterable[ModelRequestRecord] = ()):
        self.records: list[ModelRequestRecord] = list(records)

    def spent(self, features: Iterable[str], start: datetime, end: datetime) -> Decimal:
        wanted = set(features)
        return sum(
            (r.cost_usd for r in self.records if r.feature in wanted and start <= r.at < end),
            Decimal(0),
        )

    def record(self, record: ModelRequestRecord) -> None:
        self.records.append(record)


class JsonlLedger:
    """Append-only JSON lines file, for command-line runs before the research store exists.

    A line that cannot be read makes the whole ledger unusable (`ledger-invalid`), so a damaged
    file refuses hosted calls rather than under-counting spend.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def records(self) -> list[ModelRequestRecord]:
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(MAX_LEDGER_BYTES + 1)
        except FileNotFoundError:
            return []
        if len(raw) > MAX_LEDGER_BYTES:
            raise SpendError("ledger-too-large")
        try:
            lines = raw.decode("utf-8").splitlines()
            return [ModelRequestRecord.from_json(json.loads(line)) for line in lines if line]
        except (UnicodeDecodeError, ValueError, TypeError):
            # SpendError is a ValueError: an invalid record also lands here.
            raise SpendError("ledger-invalid") from None

    def spent(self, features: Iterable[str], start: datetime, end: datetime) -> Decimal:
        return MemoryLedger(self.records()).spent(features, start, end)

    def record(self, record: ModelRequestRecord) -> None:
        # `research_daily` imports these lines with INSERT_SQL, which would drop the owner-data
        # flag: such a row may only go to the database (fail closed).
        if record.includes_owner_data:
            raise SpendError("owner-data-needs-database")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record.to_json(), separators=(",", ":"), sort_keys=True) + "\n"
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


class PostgresLedger:
    """`research.model_request` through a DB-API connection factory (psycopg 3).

    `connect()` returns a connection usable as a context manager that commits on success, as
    psycopg's does. Both the job and the UI role have SELECT and INSERT on the table
    (0004_ai.sql), so either can sum the shared monthly spend.
    """

    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect

    def spent(self, features: Iterable[str], start: datetime, end: datetime) -> Decimal:
        params = {"features": sorted(set(features)), "start": _utc(start), "end": _utc(end)}
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(SPENT_SQL, params)
            row = cursor.fetchone()
        if not row or row[0] is None:
            raise SpendError("ledger-invalid")
        return to_usd(row[0])

    def record(self, record: ModelRequestRecord) -> None:
        sql = INSERT_OWNER_SQL if record.includes_owner_data else INSERT_SQL
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(sql, record.as_row())


# ---------------------------------------------------------------------- caps


@dataclass(frozen=True)
class Reservation:
    """A hold against the caps. A call made inside `SpendGuard.turn` draws `drawn` of its
    amount from the turn's hold (`parent`); only the rest was checked against the caps."""

    group: str
    feature: str
    amount: Decimal
    token: int
    parent: int | None = None
    drawn: Decimal = Decimal(0)


class SpendGuard:
    """Checks caps before a call and records its cost after it.

    Each cap sums the ledger and this process's open reservations over its own features: the
    job's daily cap over the job's features, the questions caps over the questions group, the
    monthly cap over every capped feature (`CAPPED_FEATURES`). An Ask me call (group `askme`) is
    checked against no cap, and its reservations and ledger rows count toward none; it still
    goes through the ledger latch.
    """

    def __init__(
        self,
        ledger: Ledger,
        caps: Caps | None = None,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.ledger = ledger
        self.caps = caps or Caps()
        self._now = now
        self._lock = threading.Lock()
        self._reserved: dict[int, Reservation] = {}
        self._next = 0
        # Records whose ledger write failed after a send, with their held reservations (M5).
        self._unwritten: list[tuple[Reservation, ModelRequestRecord]] = []
        # The open turn of this context (thread or task), as a reservation token.
        self._turn: contextvars.ContextVar[int | None] = contextvars.ContextVar(
            f"spend_turn_{id(self)}", default=None
        )

    def _limits(
        self, group: str, now: datetime, feature: str | None = None
    ) -> list[tuple[str, Decimal, datetime, datetime, frozenset[str]]]:
        """The caps a call of `group` is checked against; an interval call (or `feature=None`
        with group "job", for the status report) also gets the interval sub-cap. The `askme`
        group has none (ASK_ME §9.2)."""
        if group == "askme":
            return []
        day = day_bounds(now)
        month = month_bounds(now)
        if group == "job":
            limits = [("daily-cap", self.caps.daily_usd, *day, JOB_FEATURES)]
            if feature is None or feature in INTERVAL_FEATURES:
                limits.append(
                    ("intervals-daily-cap", self.caps.intervals_daily_usd, *day, INTERVAL_FEATURES)
                )
        else:
            limits = [("questions-daily-cap", self.caps.ask_daily_usd, *day, QUESTION_FEATURES)]
            if self.caps.ask_monthly_usd is not None:
                limits.append(
                    ("questions-monthly-cap", self.caps.ask_monthly_usd, *month, QUESTION_FEATURES)
                )
        limits.append(("monthly-cap", self.caps.monthly_usd, *month, CAPPED_FEATURES))
        return limits

    # ---- ledger latch (M5)

    @property
    def ledger_latched(self) -> bool:
        """True while a record written after a send is still missing from the ledger."""
        with self._lock:
            return bool(self._unwritten)

    def _write_unwritten(self) -> None:
        """Retry the unwritten records in order; call with the lock held."""
        while self._unwritten:
            reservation, record = self._unwritten[0]
            try:
                self.ledger.record(record)
            except Exception:  # noqa: BLE001  any ledger failure; its text may quote the record
                raise SpendError("ledger-unavailable") from None
            self._unwritten.pop(0)
            self._reserved.pop(reservation.token, None)

    # ---- reservations

    def reserve(self, feature: str, worst_case_usd: Decimal) -> Reservation:
        """Hold the worst case against every cap that covers the feature, or raise CapReached.

        Refused with `ledger-unavailable` while the ledger latch is set and the unwritten
        records still cannot be written. An `askme_answer` reservation is checked against no
        cap (and reads no ledger sum), but the latch applies to it as to every feature.
        """
        group = feature_group(feature)
        amount = to_usd(worst_case_usd)
        with self._lock:
            self._write_unwritten()
            parent = self._reserved.get(self._turn.get() or -1)
            drawn = Decimal(0)
            if parent is not None and parent.group == group:
                drawn = min(amount, parent.amount)
            now = _utc(self._now())
            for code, cap, start, end, features in self._limits(group, now, feature):
                held = sum(
                    (r.amount for r in self._reserved.values() if r.feature in features),
                    Decimal(0),
                )
                # The drawn part moves from the turn's hold to this call: already counted.
                if self.ledger.spent(features, start, end) + held + amount - drawn > cap:
                    raise CapReached(code)
            self._next += 1
            reservation = Reservation(
                group, feature, amount, self._next,
                parent.token if drawn else None, drawn,
            )  # fmt: skip
            if drawn:
                self._reserved[parent.token] = dataclasses.replace(
                    parent, amount=parent.amount - drawn
                )
            self._reserved[reservation.token] = reservation
            return reservation

    def _close(self, reservation: Reservation, *, refund: bool) -> None:
        with self._lock:
            if self._reserved.pop(reservation.token, None) is None:
                return
            parent = self._reserved.get(reservation.parent or -1)
            if refund and parent is not None and reservation.drawn:
                # Nothing was sent: the drawn part goes back to the open turn.
                self._reserved[parent.token] = dataclasses.replace(
                    parent, amount=parent.amount + reservation.drawn
                )

    def release(self, reservation: Reservation) -> None:
        """Nothing was sent: drop the hold (a drawn part returns to its open turn)."""
        self._close(reservation, refund=True)

    def settle(self, reservation: Reservation, record: ModelRequestRecord) -> None:
        """Record what the call cost, then release its reservation.

        If the ledger write fails the reservation stays held, so the worst case keeps counting
        against the caps in this process, and the latch is set: no further `reserve` succeeds
        until the record can be written (M5). The error is raised again for the caller.
        """
        if record.feature != reservation.feature:
            raise SpendError("feature-mismatch")
        try:
            self.ledger.record(record)
        except BaseException:
            with self._lock:
                self._unwritten.append((reservation, record))
            raise
        self._close(reservation, refund=False)

    @contextlib.contextmanager
    def turn(self, worst_case_usd: Decimal, feature: str = "chat_answer") -> Iterator[Reservation]:
        """Hold a whole chat turn's worst case before its first send (HEALTH_PAGE_AND_CHAT §7.4).

        Raises CapReached (or `ledger-unavailable`) before anything is sent. Inside the block,
        calls of the same group in this context draw on the hold first; whatever is left is
        released when the block ends. Turns do not nest.

        An Ask me turn (`feature="askme_answer"`) is checked against no cap: its hold only
        registers the worst case and passes through the ledger latch (ASK_ME §2.2 step 7).
        """
        if feature_group(feature) not in ("questions", "askme"):
            raise SpendError("feature-invalid")
        if self._turn.get() is not None:
            raise SpendError("turn-nested")
        reservation = self.reserve(feature, worst_case_usd)
        context = self._turn.set(reservation.token)
        try:
            yield reservation
        finally:
            self._turn.reset(context)
            self._close(reservation, refund=False)

    def held_usd(self) -> Decimal:
        """The total of this process's open reservations."""
        with self._lock:
            return sum((r.amount for r in self._reserved.values()), Decimal(0))

    def status(self) -> dict[str, Any]:
        """Spend against each cap, for `research_daily status` and the status route."""
        now = _utc(self._now())
        report = {}
        for group in ("job", "questions"):
            for code, cap, start, end, features in self._limits(group, now):
                if code not in report:
                    spent = self.ledger.spent(features, start, end)
                    report[code] = {"spent_usd": str(spent), "cap_usd": str(cap)}
        return report

    def questions_spend(self) -> dict[str, Any]:
        """The `spend` object of the chat and usage contracts (HEALTH_PAGE_AND_CHAT §3, §7.3):
        ledger sums as decimal strings, caps, and the UTC reset times."""
        now = _utc(self._now())
        day, month = day_bounds(now), month_bounds(now)
        monthly_questions = self.caps.ask_monthly_usd
        return {
            "questions_today_usd": money(self.ledger.spent(QUESTION_FEATURES, *day)),
            "questions_daily_cap_usd": money(self.caps.ask_daily_usd),
            "questions_month_usd": money(self.ledger.spent(QUESTION_FEATURES, *month)),
            "questions_monthly_cap_usd": (
                None if monthly_questions is None else money(monthly_questions)
            ),
            # What the $20 cap counts: Ask me spend is not in it (ASK_ME §9.2).
            "month_usd": money(self.ledger.spent(CAPPED_FEATURES, *month)),
            "monthly_cap_usd": money(self.caps.monthly_usd),
            "day_resets_at": day[1].isoformat(),
            "month_resets_at": month[1].isoformat(),
        }

    def askme_spend(self) -> dict[str, Any]:
        """Ask me spend from the ledger (ASK_ME §8.1 `spend`, §9.2): the UTC day, the UTC month
        and the last hour (the window of the non-blocking alert, whose threshold is the
        caller's). `cap` is always None: Ask me has no app cap. Open reservations are not
        included."""
        now = _utc(self._now())
        day, month = day_bounds(now), month_bounds(now)
        # The hour up to and including `now` ([start, end) with end just after now).
        hour = (now - timedelta(hours=1), now + timedelta(microseconds=1))
        return {
            "askme_today_usd": money(self.ledger.spent(ASKME_FEATURES, *day)),
            "askme_month_usd": money(self.ledger.spent(ASKME_FEATURES, *month)),
            "last_hour_usd": money(self.ledger.spent(ASKME_FEATURES, *hour)),
            "cap": None,
            "day_resets_at": day[1].isoformat(),
            "month_resets_at": month[1].isoformat(),
        }


# ---------------------------------------------------------------------- prices


@dataclass(frozen=True)
class Tier:
    """Prices that apply from `min_prompt_tokens` input tokens upwards."""

    min_prompt_tokens: int
    input_usd: Decimal
    output_usd: Decimal


@dataclass(frozen=True)
class EndpointPrice:
    """The worst-case prices of one endpoint (or of the catalogue entry, `provider=None`).

    `input_usd` is the highest of the prompt and cache-write prices; `output_usd` the highest
    of the completion and internal-reasoning prices. Discounts are ignored.
    """

    provider: str | None
    tag: str | None
    input_usd: Decimal
    output_usd: Decimal
    request_usd: Decimal = Decimal(0)
    tiers: tuple[Tier, ...] = ()

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        input_usd, output_usd = self.input_usd, self.output_usd
        for tier in self.tiers:
            if input_tokens >= tier.min_prompt_tokens:
                input_usd = max(input_usd, tier.input_usd)
                output_usd = max(output_usd, tier.output_usd)
        return input_usd * input_tokens + output_usd * output_tokens + self.request_usd


@dataclass(frozen=True)
class ModelPrice:
    model: str
    kind: str  # "chat" or "embedding"
    canonical_slug: str | None = None
    refusal: str | None = None
    providers: tuple[str, ...] = ()
    parameters: frozenset[str] = frozenset()
    context_length: int | None = None
    prices: tuple[EndpointPrice, ...] = ()

    @property
    def compliant(self) -> bool:
        return self.refusal is None and bool(self.prices)


def worst_case_usd(price: ModelPrice, input_tokens: int, output_tokens: int) -> Decimal:
    """The most the call can cost on any compliant endpoint, rounded up to a micro-dollar."""
    if not price.compliant:
        raise PriceError(price.refusal or "model-not-priced")
    if not _count(input_tokens) or not _count(output_tokens):
        raise SpendError("tokens-invalid")
    worst = max(entry.cost(input_tokens, output_tokens) for entry in price.prices)
    return to_usd(worst)


@dataclass(frozen=True)
class PriceTable:
    fetched_at: datetime
    models: Mapping[str, ModelPrice] = field(default_factory=dict)

    def fresh(self, now: datetime) -> bool:
        age = _utc(now) - _utc(self.fetched_at)
        return timedelta(0) <= age <= PRICE_MAX_AGE

    def require(
        self, model: str, now: datetime, parameters: Iterable[str] = (), kind: str | None = None
    ) -> ModelPrice:
        """The price of an allowed model, or PriceError naming why it may not be called."""
        if not self.fresh(now):
            raise PriceError("prices-stale")
        price = self.models.get(model)
        if price is None:
            raise PriceError("model-not-priced")
        if price.refusal is not None:
            raise PriceError(price.refusal)
        if not price.prices:
            raise PriceError("model-not-priced")
        if kind is not None and price.kind != kind:
            raise PriceError("model-kind-mismatch")
        if not set(parameters) <= price.parameters:
            raise PriceError("parameter-unsupported")
        return price

    # ---- serialisation

    def to_json(self) -> dict[str, Any]:
        return {
            "version": PRICE_TABLE_VERSION,
            "fetched_at": _utc(self.fetched_at).isoformat(),
            "models": {name: _model_to_json(price) for name, price in sorted(self.models.items())},
        }

    @classmethod
    def from_json(cls, data: Any) -> "PriceTable":
        try:
            if data["version"] != PRICE_TABLE_VERSION:
                raise SpendError("price-table-version")
            models = {name: _model_from_json(item) for name, item in data["models"].items()}
            if any(name != price.model for name, price in models.items()):
                raise SpendError("price-table-invalid")
            return cls(_utc(datetime.fromisoformat(data["fetched_at"])), models)
        except SpendError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            raise SpendError("price-table-invalid") from None

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        partial.write_text(json.dumps(self.to_json(), indent=1, sort_keys=True), "utf-8")
        os.replace(partial, path)

    @classmethod
    def load(cls, path: Path) -> "PriceTable":
        try:
            with Path(path).open("rb") as handle:
                raw = handle.read(MAX_PRICE_TABLE_BYTES + 1)
        except FileNotFoundError:
            raise SpendError("price-table-missing") from None
        if len(raw) > MAX_PRICE_TABLE_BYTES:
            raise SpendError("price-table-invalid")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SpendError("price-table-invalid") from None
        return cls.from_json(data)


def _model_to_json(price: ModelPrice) -> dict[str, Any]:
    return {
        "model": price.model,
        "kind": price.kind,
        "canonical_slug": price.canonical_slug,
        "refusal": price.refusal,
        "providers": list(price.providers),
        "parameters": sorted(price.parameters),
        "context_length": price.context_length,
        "prices": [
            {
                "provider": entry.provider,
                "tag": entry.tag,
                "input_usd": str(entry.input_usd),
                "output_usd": str(entry.output_usd),
                "request_usd": str(entry.request_usd),
                "tiers": [
                    [tier.min_prompt_tokens, str(tier.input_usd), str(tier.output_usd)]
                    for tier in entry.tiers
                ],
            }
            for entry in price.prices
        ],
    }


def _model_from_json(item: Mapping[str, Any]) -> ModelPrice:
    model = item["model"]
    if not isinstance(model, str) or MODEL_ID.fullmatch(model) is None:
        raise SpendError("price-table-invalid")
    if item["kind"] not in ("chat", "embedding"):
        raise SpendError("price-table-invalid")
    refusal = item["refusal"]
    if refusal is not None and (not isinstance(refusal, str) or not OUTCOME.fullmatch(refusal)):
        raise SpendError("price-table-invalid")
    context = item["context_length"]
    if context is not None and not _count(context):
        raise SpendError("price-table-invalid")
    return ModelPrice(
        model=model,
        kind=item["kind"],
        canonical_slug=_optional_model(item["canonical_slug"]),
        refusal=refusal,
        providers=tuple(_provider(name) for name in item["providers"]),
        parameters=frozenset(_parameter(name) for name in item["parameters"]),
        context_length=context,
        prices=tuple(
            EndpointPrice(
                provider=None if entry["provider"] is None else _provider(entry["provider"]),
                tag=None if entry["tag"] is None else _tag(entry["tag"]),
                input_usd=_price(entry["input_usd"]),
                output_usd=_price(entry["output_usd"]),
                request_usd=_price(entry["request_usd"]),
                tiers=tuple(
                    Tier(_tier_floor(floor), _price(input_usd), _price(output_usd))
                    for floor, input_usd, output_usd in entry["tiers"]
                ),
            )
            for entry in item["prices"]
        ),
    )


_PARAMETER = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,63}")


def _optional_model(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or MODEL_ID.fullmatch(value) is None:
        raise SpendError("price-table-invalid")
    return value


def _provider(value: Any) -> str:
    if not isinstance(value, str) or PROVIDER_NAME.fullmatch(value) is None:
        raise SpendError("provider-invalid")
    return value


def _tag(value: Any) -> str:
    if not isinstance(value, str) or _TAG.fullmatch(value) is None:
        raise SpendError("price-invalid")
    return value


def _parameter(value: Any) -> str:
    if not isinstance(value, str) or _PARAMETER.fullmatch(value) is None:
        raise SpendError("price-invalid")
    return value


def _tier_floor(value: Any) -> int:
    if not _count(value):
        raise SpendError("price-invalid")
    return value


def _endpoint_price(pricing: Any, provider: str | None, tag: str | None) -> EndpointPrice:
    if not isinstance(pricing, Mapping):
        raise SpendError("price-invalid")

    def side(entry: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
        input_usd = max(
            _price(entry.get(name))
            for name in ("prompt", "input_cache_write", "input_cache_write_1h", "input_cache_read")
        )
        output_usd = max(_price(entry.get(name)) for name in ("completion", "internal_reasoning"))
        return input_usd, output_usd

    if "prompt" not in pricing or "completion" not in pricing:
        raise SpendError("price-invalid")
    input_usd, output_usd = side(pricing)
    tiers = []
    overrides = pricing.get("overrides") or []
    if not isinstance(overrides, list):
        raise SpendError("price-invalid")
    for override in overrides:
        if not isinstance(override, Mapping):
            raise SpendError("price-invalid")
        # An override without a token threshold (a time window, say) is assumed always to apply.
        floor = override.get("min_prompt_tokens", 0)
        tier_input, tier_output = side({**pricing, **override})
        tiers.append(Tier(_tier_floor(floor), tier_input, tier_output))
    return EndpointPrice(
        provider=provider,
        tag=tag,
        input_usd=input_usd,
        output_usd=output_usd,
        request_usd=_price(pricing.get("request")),
        tiers=tuple(tiers),
    )


def _listed(payload: Any) -> list[Mapping[str, Any]]:
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, list):
        raise SpendError("list-invalid")
    return [entry for entry in data if isinstance(entry, Mapping)]


def _refused(model: str, kind: str, reason: str, **extra: Any) -> ModelPrice:
    return ModelPrice(model=model, kind=kind, refusal=reason, **extra)


def build_price_table(
    models_payload: Any,
    embedding_models_payload: Any,
    zdr_payload: Any,
    wanted: Iterable[str],
    *,
    now: datetime,
) -> PriceTable:
    """Price every wanted model from the three public lists; refuse what is not compliant."""
    catalogue: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for kind, payload in (("chat", models_payload), ("embedding", embedding_models_payload)):
        for entry in _listed(payload):
            if isinstance(entry.get("id"), str):
                catalogue.setdefault(entry["id"], (kind, entry))
    endpoints: dict[str, list[Mapping[str, Any]]] = {}
    for entry in _listed(zdr_payload):
        if isinstance(entry.get("model_id"), str):
            endpoints.setdefault(entry["model_id"], []).append(entry)
    today = _utc(now).date()
    table = {}
    for model in sorted(set(wanted)):
        if not isinstance(model, str) or MODEL_ID.fullmatch(model) is None:
            raise SpendError("model-invalid")
        listed = catalogue.get(model)
        if listed is None:
            table[model] = _refused(model, "chat", "not-in-catalogue")
            continue
        kind, entry = listed
        table[model] = _price_model(model, kind, entry, endpoints.get(model, []), today)
    return PriceTable(_utc(now), table)


def _price_model(
    model: str,
    kind: str,
    entry: Mapping[str, Any],
    zdr: Sequence[Mapping[str, Any]],
    today: date,
) -> ModelPrice:
    slug = entry.get("canonical_slug")
    slug = slug if isinstance(slug, str) and MODEL_ID.fullmatch(slug) else None
    context = entry.get("context_length")
    context = context if _count(context) else None
    expiry = entry.get("expiration_date")
    if expiry:
        try:
            expired = date.fromisoformat(str(expiry)[:10]) <= today
        except ValueError:
            expired = True
        if expired:
            return _refused(model, kind, "model-expired", canonical_slug=slug)
    if not zdr:
        return _refused(model, kind, "no-zdr-endpoint", canonical_slug=slug)
    if any(endpoint.get("safety_retention") is not False for endpoint in zdr):
        return _refused(model, kind, "safety-retention-endpoint", canonical_slug=slug)
    try:
        prices = [_endpoint_price(entry.get("pricing"), None, None)]
        providers, parameters = [], set()
        for endpoint in zdr:
            provider = _provider(endpoint.get("provider_name"))
            tag = endpoint.get("tag")
            prices.append(_endpoint_price(endpoint.get("pricing"), provider, _tag(tag)))
            providers.append(provider)
            listed = endpoint.get("supported_parameters") or []
            if not isinstance(listed, list):
                raise SpendError("price-invalid")
            parameters.update(_parameter(name) for name in listed)
    except SpendError:
        return _refused(model, kind, "price-unreadable", canonical_slug=slug)
    return ModelPrice(
        model=model,
        kind=kind,
        canonical_slug=slug,
        providers=tuple(sorted(set(providers))),
        parameters=frozenset(parameters),
        context_length=context,
        prices=tuple(prices),
    )
