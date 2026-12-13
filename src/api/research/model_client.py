"""OpenRouter client for the public research layer (ADR-016 rev2; RESEARCH_LAYER §5.2, §6.4–6.6).

One host, `openrouter.ai`, over HTTPS with certificate checks and no redirects. Six routes:

| Route | Key | Use |
|---|---|---|
| `POST /api/v1/chat/completions` | yes | summaries, Ask AI expand, re-rank and answer |
| `POST /api/v1/embeddings` | yes | bulk passage embedding (`embed_bulk`) |
| `GET /api/v1/key` | yes | key-side limit and usage for the status card |
| `GET /api/v1/models`, `/api/v1/embeddings/models`, `/api/v1/endpoints/zdr` | no | price and ZDR refresh |

Every chat and embedding request carries `provider: {"data_collection": "deny", "zdr": true,
"require_parameters": true}` (the `openrouter_client.PROVIDER_POLICY` values), names exactly one
model and never a `models` fallback list. A response served by another model, or by a provider
that is not in the model's ZDR endpoint list, is discarded. Requests carry no Referer, no title
header and a generic User-Agent.

Before each attempt the model must be in a fresh price table (`spend.PriceTable`) and allowed,
every optional parameter sent must be supported by at least one of its ZDR endpoints, and the
worst-case cost must fit the caps (`spend.SpendGuard`). Each attempt writes one
`model_request` record with the provider's `usage.cost`.

Only passages are embedded here, always with the e5 "passage: " prefix and L2-normalised after
the call, as the local adapter does (`embedding.E5Embedder`). Questions are never embedded by
a hosted model.

Model output is untrusted: sizes, counts, types, dimensions and finiteness are checked, and the
chat content must parse as one JSON object. Field validation is the caller's (RESEARCH-09).
Any other failure while reading a 200 reply is recorded at the worst case as `invalid-response`.

Every reservation ends in one of three ways: settled (the ledger row is written), released
(nothing was sent) or held (the ledger write failed: the call fails with `ledger-write-failed`
and the worst case keeps counting against the caps). A held write also sets the
`spend.SpendGuard` ledger latch (CHAT-02, M5): no further hosted call of any feature is reserved,
and so none is sent, until the unwritten record can be written (`ledger-unavailable`, with
nothing sent).

Vendor facts, checked 11 December 2026:

- Embeddings: `POST /api/v1/embeddings` with `model`, `input` (string or array of strings) and
  `provider` (`ProviderPreferences`, including `zdr`, `data_collection`, `require_parameters`);
  the response has `data[].embedding`, `data[].index`, `model` and `usage.prompt_tokens`,
  `usage.total_tokens` and `usage.cost` —
  https://openrouter.ai/docs/api/api-reference/embeddings/create-embeddings
- Hosted `intfloat/multilingual-e5-large` (canonical slug
  `intfloat/multilingual-e5-large-20251117`), $0.01 per million input tokens, one ZDR endpoint
  (DeepInfra, fp32), no supported optional parameters, so none are sent —
  https://openrouter.ai/api/v1/embeddings/models and https://openrouter.ai/api/v1/endpoints/zdr
- Structured outputs: `response_format: {"type": "json_schema", "json_schema": {"name",
  "strict": true, "schema"}}`, support per endpoint, with `require_parameters: true` —
  https://openrouter.ai/docs/guides/features/structured-outputs
- Provider routing: `zdr`, `data_collection: "deny"`, `require_parameters` —
  https://openrouter.ai/docs/guides/routing/provider-selection
- Usage, including `cost` and `prompt_tokens_details.cached_tokens`, is in every response —
  https://openrouter.ai/docs/guides/administration/usage-accounting
- Errors: 402 no credits, 429 rate limited, 502 model down, 503 no provider meets the routing
  requirements, and errors during generation may arrive with status 200 —
  https://openrouter.ai/docs/api/reference/errors-and-debugging
- `GET /api/v1/key`: `limit`, `limit_remaining`, `usage_daily`, `usage_monthly` —
  https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key

Ask me (`askme_answer`, ASK_ME §9.2, C3, C11; ASKME-03):

- **Strict routing (M4).** An `askme_answer` call, and any call that carries owner items
  (`owner_item_count`), adds `only` (the base routing slugs of the model's ZDR endpoints, all of
  which have `safety_retention: false` or the model is refused) and `allow_fallbacks: false` to
  the provider block. The reply must then name a provider whose endpoint was in `only`; a reply
  without a provider is refused there (it is still recorded, at its cost).
- **Retries (M1).** `askme_answer` never retries 402 or 429; 408, 500, 502 and 504 are retried
  up to `MAX_ATTEMPTS` (`FEATURE_RETRY_STATUSES`).
- **Result.** `ChatResult.providers` and `ModelClientError.providers` list the provider each
  recorded attempt reported (None when it named none); `ChatResult.attempts` is the count.
- **Key (C3, M1).** `select_askme_key`: the `askme` key file when present, else the shared Ask
  file; a present file that cannot be read is a refusal, never a fallback; no environment or
  `.env` fallback in container mode.
- **Key status (L5).** `KeyStatusCache` calls `GET /api/v1/key` at most once per key every
  5 minutes and reports `no_limit` when no limit applies.
- **Prices (C11).** `DashboardPrices` fetches the keyless model and ZDR lists itself and keeps
  the table in memory only (refreshed after 24 hours; `PriceTable.require` refuses it after 36);
  it never reads a price file another process wrote.
- **Price file (M1, CONT-08b).** `refresh_price_file` writes the dashboard's own table to
  `UiConfig.price_file` (container mode: `config-ui/ai/dashboard-model-prices.json`) from the
  same keyless lists, for Ask AI, which reads its prices from that file; `price_file_due` says
  when it is missing or 24 hours old. The platform calls it at start-up and daily.
- **Egress (H1, CONT-08b).** In container mode `https_transport` tunnels through the egress
  proxy named by `HTTPS_PROXY` (`openrouter_client.https_connection`); on the host it connects
  directly, as before.

Vendor facts re-checked 12 December 2026 for ASKME-03:

- Endpoint slugs have the shape `provider[/variant][/region][/tier]`; a base slug in `only`
  matches every eligible endpoint of that provider except tier endpoints; without `order` and
  with `allow_fallbacks: false` the request is served only by the top-ranked provider —
  https://openrouter.ai/docs/guides/routing/provider-selection
- The ZDR list entries (`PublicEndpoint`) carry `provider_name` (a display name, such as
  "OpenAI") and `tag` (the endpoint slug, such as "openai"), plus `safety_retention`; `only`
  takes provider slugs and is merged with the account's allowed providers —
  https://openrouter.ai/docs/openapi/openapi.yaml (`PublicEndpoint`, `/endpoints/zdr`,
  `ProviderPreferences`)
- Safety Retention endpoints are in the ZDR list and are used only if the account allows
  Safety Retention — https://openrouter.ai/docs/guides/features/zdr
- `GET /api/v1/key`: `limit` and `limit_remaining` describe only the key's own limit;
  `effective_budget` is the budget (guardrail, workspace or key) that blocks first, null when
  nothing is budgeted; `label` may be a shortened form of the key itself
  ("sk-or-v1-au7...890" in the published example), so it is never read here —
  https://openrouter.ai/docs/openapi/openapi.yaml (`/key`)
"""

import contextlib
import hmac
import http.client
import json
import math
import os
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

import numpy as np

from . import embedding, spend

HOST = "openrouter.ai"
CHAT_PATH = "/api/v1/chat/completions"
EMBEDDINGS_PATH = "/api/v1/embeddings"
KEY_PATH = "/api/v1/key"
MODELS_PATH = "/api/v1/models"
EMBEDDING_MODELS_PATH = "/api/v1/embeddings/models"
ZDR_PATH = "/api/v1/endpoints/zdr"
ROUTES = frozenset(
    {
        ("POST", CHAT_PATH),
        ("POST", EMBEDDINGS_PATH),
        ("GET", KEY_PATH),
        ("GET", MODELS_PATH),
        ("GET", EMBEDDING_MODELS_PATH),
        ("GET", ZDR_PATH),
    }
)
_KEYED_PATHS = frozenset({CHAT_PATH, EMBEDDINGS_PATH, KEY_PATH})
# Same values as openrouter_client.PROVIDER_POLICY (a test keeps them equal).
PROVIDER_POLICY = MappingProxyType(
    {"data_collection": "deny", "zdr": True, "require_parameters": True}
)
USER_AGENT = "python-http.client"
OFFLINE_VARIABLE = "PHI_RESEARCH_OFFLINE"
CONNECT_SECONDS = 10.0
CHAT_DEADLINE_SECONDS = 120.0
EMBED_DEADLINE_SECONDS = 90.0
GET_DEADLINE_SECONDS = 60.0
MINIMUM_ATTEMPT_SECONDS = 5.0
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 2.0
MAX_RETRY_AFTER_SECONDS = 30.0
RETRY_STATUSES = frozenset({408, 429, 500, 502, 504})
# M1: a per-feature retry set. Ask me never retries 402 (credits) or 429 (rate or key limit).
FEATURE_RETRY_STATUSES: Mapping[str, frozenset[int]] = MappingProxyType(
    {"askme_answer": frozenset({408, 500, 502, 504})}
)
# M4: features whose every send carries `only` and `allow_fallbacks: false`. A call with owner
# items (`owner_item_count`) gets the same routing whatever its feature.
STRICT_ROUTING_FEATURES = frozenset({"askme_answer"})
_ROUTING_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# L5: `GET /api/v1/key` at most once per key in this period.
KEY_STATUS_SECONDS = 300.0
# C11: the dashboard's own lists are refreshed after this; a failed refresh is not retried
# for `LISTS_RETRY_SECONDS`. `spend.PRICE_MAX_AGE` (36 hours) still refuses an old table.
LISTS_REFRESH = timedelta(hours=24)
LISTS_RETRY_SECONDS = 300.0
_MAX_KEY_LIMIT_USD = Decimal(10**9)
MAX_REQUEST_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = MappingProxyType(
    {
        CHAT_PATH: 1024 * 1024,
        EMBEDDINGS_PATH: 16 * 1024 * 1024,
        KEY_PATH: 64 * 1024,
        MODELS_PATH: 16 * 1024 * 1024,
        EMBEDDING_MODELS_PATH: 4 * 1024 * 1024,
        ZDR_PATH: 16 * 1024 * 1024,
    }
)
MAX_MESSAGES = 8
MAX_OUTPUT_TOKENS = 4000
MAX_CONTENT_CHARS = 64_000
MAX_EMBED_BATCH = 64
# Per input: the UTF-8 byte length bounds the token count; two special tokens are added.
EMBED_SPECIAL_TOKENS = 2
# Chat template and structured-output overhead added to the input bound.
CHAT_OVERHEAD_TOKENS = 512
_KEY = re.compile(r"[\x21-\x7e]{16,512}")
_SCHEMA_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SERVED_SUFFIX = re.compile(r"-[0-9]{8}")
_ROLES = frozenset({"system", "user", "assistant"})
# The only `reasoning` values chat() sends (OpenRouter's unified reasoning parameter,
# https://openrouter.ai/docs/guides/best-practices/reasoning-tokens).
REASONING_SETTINGS: tuple[Mapping[str, Any], ...] = (
    MappingProxyType({"effort": "low"}),
    MappingProxyType({"effort": "medium"}),
    MappingProxyType({"effort": "high"}),
    MappingProxyType({"enabled": False}),
)
MAX_KEY_FILE_BYTES = 4096


class ModelClientError(RuntimeError):
    """A failed call, described by a fixed code (and the HTTP status) and nothing else.

    `cost_usd` is what the call's attempts recorded in the spend ledger (0 when nothing was
    sent), so a caller can store the real cost of, say, a truncated reply. `providers` is the
    provider each recorded attempt reported (None when it named none), in order.
    """

    def __init__(
        self,
        code: str,
        http_status: int | None = None,
        requests: int = 0,
        cost_usd: Decimal = Decimal(0),
        providers: tuple[str | None, ...] = (),
    ):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.requests = requests
        self.cost_usd = cost_usd
        self.providers = providers


# ---------------------------------------------------------------------- key


class ApiKey:
    """An OpenRouter key. It never appears in a representation and cannot be pickled."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not isinstance(value, str) or _KEY.fullmatch(value) is None:
            raise ModelClientError("key-invalid")
        self._value = value

    def authorization(self) -> str:
        return f"Bearer {self._value}"

    def same_as(self, other: "ApiKey") -> bool:
        """Whether two keys are the same value (constant time), for the key-status cache."""
        return isinstance(other, ApiKey) and hmac.compare_digest(
            self._value.encode("ascii"), other._value.encode("ascii")
        )

    def __repr__(self) -> str:
        return "ApiKey(<redacted>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("ApiKey cannot be pickled")


def read_key_file(path: Path) -> ApiKey:
    """A key from a one-line secrets file, such as `<research-home>\\secrets\\openrouter-job-key`."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_KEY_FILE_BYTES + 1)
    except FileNotFoundError:
        raise ModelClientError("key-missing") from None
    except OSError:
        raise ModelClientError("key-unreadable") from None
    if len(raw) > MAX_KEY_FILE_BYTES:
        raise ModelClientError("key-invalid")
    try:
        text = raw.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise ModelClientError("key-unreadable") from None
    if not text:
        raise ModelClientError("key-missing")
    return ApiKey(text)


@dataclass(frozen=True)
class KeySelection:
    """The key Ask me uses (C3, M1). `source` is "askme", "shared", "fallback" or "none";
    `reason` is "key-missing" (no key anywhere) or "key-unreadable" (a key is present but
    cannot be read or is malformed: refuse, 503 `key_unreadable`). The key never appears in a
    representation."""

    key: ApiKey | None = field(repr=False)
    source: str
    reason: str | None = None


def _present(path: Path) -> bool:
    """Whether something exists at `path` (a broken link counts). A path that cannot even be
    looked at counts as present, so it is refused rather than skipped."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def select_askme_key(
    askme_file: Path | None,
    shared_file: Path | None,
    *,
    container_mode: bool,
    fallback: Callable[[], ApiKey | None] | None = None,
) -> KeySelection:
    """Read the Ask me key at use time (ASK_ME C3, M1; CONTAINER_PLATFORM §4.10).

    Precedence: `askme_file` when present, otherwise `shared_file` (the shared Ask key). A file
    that is present but unreadable, empty or malformed is a refusal (`key-unreadable`), never a
    fall-through to the next source. `fallback` (for example the environment or the checkout's
    `.env`) is consulted only outside container mode and only when neither file is present; in
    container mode it is never called.

    The dashboard calls it through `routes.askme_key`, which passes `UiConfig.askme_key_file`
    and `UiConfig.ask_key_file` (in container mode `/run/phi/keys/keys-dashboard/<name>/key`,
    CONTAINER_PLATFORM §5.3) and `container_mode=config.container_mode()` (CONT-08b). The
    selection carries the key and its source only, never an OpenRouter key label.
    """
    for source, path in (("askme", askme_file), ("shared", shared_file)):
        if path is None or not _present(Path(path)):
            continue
        try:
            return KeySelection(read_key_file(Path(path)), source)
        except ModelClientError:
            return KeySelection(None, source, "key-unreadable")
    if fallback is not None and not container_mode:
        try:
            key = fallback()
        except Exception:  # noqa: BLE001  any failure; its text may quote the key
            return KeySelection(None, "fallback", "key-unreadable")
        if key is None:
            return KeySelection(None, "none", "key-missing")
        if not isinstance(key, ApiKey):
            return KeySelection(None, "fallback", "key-unreadable")
        return KeySelection(key, "fallback")
    return KeySelection(None, "none", "key-missing")


# ---------------------------------------------------------------------- transport


class HttpRequest:
    """One HTTPS request to the router. Headers and body stay out of the representation."""

    __slots__ = ("body", "deadline", "headers", "host", "method", "path")

    def __init__(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes | None, deadline
    ):
        if (method, path) not in ROUTES:
            raise ModelClientError("route-not-allowed")
        self.host = HOST
        self.method = method
        self.path = path
        self.headers = dict(headers)
        self.body = body
        self.deadline = deadline

    def __repr__(self) -> str:
        size = len(self.body) if self.body else 0
        return f"HttpRequest({self.method} {self.host}{self.path}, bytes={size})"


class HttpResponse(NamedTuple):
    status: int
    body: bytes
    headers: Mapping[str, str] = MappingProxyType({})


Transport = Callable[[HttpRequest], HttpResponse]


def _egress_disabled() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or os.environ.get(OFFLINE_VARIABLE) == "1"


def https_transport(request: HttpRequest) -> HttpResponse:
    """Send one request to the fixed host with TLS 1.2 or later, no redirects and a byte cap.

    In container mode the connection is a CONNECT tunnel through the egress proxy named by
    `HTTPS_PROXY` (`openrouter_client.https_connection`, CONTAINER_PLATFORM §3.4 H1); TLS stays
    end to end with `openrouter.ai`. The route check runs first, and an unusable proxy setting
    refuses the request (`proxy-missing`, `proxy-invalid`) before anything is sent.
    """
    if _egress_disabled():
        raise ModelClientError("network-disabled")
    if request.host != HOST or (request.method, request.path) not in ROUTES:
        raise ModelClientError("route-not-allowed")
    # Imported here, not at module load: `api.research.chat`'s import graph stays inside
    # `api.research` (test_chat_privacy). `openrouter_client` is standard library only.
    from .. import openrouter_client

    try:
        openrouter_client.https_proxy()
    except ValueError as error:
        raise ModelClientError(str(error)) from None  # a fixed code, never the value
    remaining = request.deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = openrouter_client.https_connection(
        HOST, timeout=min(CONNECT_SECONDS, remaining), context=context
    )
    limit = MAX_RESPONSE_BYTES[request.path]
    try:
        connection.connect()
        channel = connection.sock

        def allow() -> None:
            left = request.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            channel.settimeout(left)

        allow()
        connection.request(request.method, request.path, body=request.body, headers=request.headers)
        allow()
        response = connection.getresponse()
        body = bytearray()
        while len(body) <= limit:
            allow()
            chunk = response.read1(64 * 1024)
            if not chunk:
                break
            body.extend(chunk)
        headers = {
            name: value
            for name in ("Content-Type", "Retry-After")
            if (value := response.getheader(name)) is not None
        }
        # http.client never follows a redirect; a 3xx is a failure like any other non-200.
        return HttpResponse(response.status, bytes(body), MappingProxyType(headers))
    finally:
        connection.close()


# ---------------------------------------------------------------------- results


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    cost_usd: Decimal | None = None


@dataclass(frozen=True)
class ChatResult:
    """`cost_usd` is everything the call recorded in the ledger, over all its attempts.
    `providers` is the provider each recorded attempt reported (None when it named none), in
    order; the last one served `content`."""

    content: dict[str, Any]
    model: str
    provider: str | None
    usage: Usage
    cost_usd: Decimal
    requests: int
    providers: tuple[str | None, ...] = ()

    @property
    def attempts(self) -> int:
        """The attempts the call made (each one a ledger row): the same as `requests`."""
        return self.requests


@dataclass(frozen=True)
class EmbedResult:
    vectors: np.ndarray  # (n, DIMENSION) float32, L2-normalised
    raw_norms: np.ndarray  # norms before normalisation, to see whether the provider normalises
    model: str
    provider: str | None
    usage: Usage
    cost_usd: Decimal
    requests: int


class _Unusable(Exception):
    """A 200 response that cannot be used; carries the failure class and what it cost."""

    def __init__(self, code: str, usage: "Usage | None" = None, provider: str | None = None):
        super().__init__(code)
        self.code = code
        self.usage = usage
        self.provider = provider


@dataclass(frozen=True)
class _Call:
    feature: str
    model: str
    path: str
    body: bytes
    deadline_seconds: float
    worst_case: Decimal
    price: spend.ModelPrice
    item_count: int
    item_ids: tuple[str, ...]
    question_chars: int | None
    # Owner-data items in the request (`chat(owner_item_count=...)`); None without owner data.
    owner_item_count: int | None = None
    retry_statuses: frozenset[int] = RETRY_STATUSES
    # M4: with strict routing, the providers whose endpoints were in `only`; the reply must
    # name one of them. None: the ZDR provider check of `_check_served` alone.
    allowed_providers: frozenset[str] | None = None


# ---------------------------------------------------------------------- parsing helpers


def _json_body(response: HttpResponse, path: str) -> Any:
    if len(response.body) > MAX_RESPONSE_BYTES[path]:
        raise _Unusable("response-too-large")
    content_type = {k.lower(): v for k, v in response.headers.items()}.get("content-type", "")
    if content_type and content_type.split(";")[0].strip().lower() != "application/json":
        raise _Unusable("invalid-response")
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _Unusable("invalid-response") from None


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _finite(value: Any) -> bool:
    """A finite int or float; an int too large for a float (10**400) is not finite here."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_RESETS = frozenset({"daily", "weekly", "monthly"})


def _limit_amount(value: Any) -> Decimal | None:
    """A key limit in USD from `GET /api/v1/key`: None, or a finite number (a negative
    remainder reads as 0, rounded down to the cent); anything else is an invalid reply."""
    if value is None:
        return None
    if not _finite(value):
        raise ModelClientError("invalid-response", 200)
    try:
        amount = Decimal(str(value))
    except InvalidOperation:  # pragma: no cover - a finite int or float always converts
        raise ModelClientError("invalid-response", 200) from None
    if amount > _MAX_KEY_LIMIT_USD:
        raise ModelClientError("invalid-response", 200)
    return max(amount, Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)


def _unfence(text: str) -> str:
    """The inside of one Markdown code fence (an optional `json` tag dropped), else the text.

    String operations only: a regular expression here backtracked badly on long whitespace.
    """
    if len(text) >= 6 and text.startswith("```") and text.endswith("```"):
        return text[3:-3].removeprefix("json").strip()
    return text


def _usage(data: Mapping[str, Any]) -> Usage:
    usage = data.get("usage")
    if not isinstance(usage, Mapping):
        return Usage()
    details = usage.get("prompt_tokens_details")
    cached = _count(details.get("cached_tokens")) if isinstance(details, Mapping) else None
    cost = usage.get("cost")
    try:
        cost_usd = None if cost is None else spend.to_usd(cost)
    except spend.SpendError:
        cost_usd = None
    return Usage(
        prompt_tokens=_count(usage.get("prompt_tokens")),
        completion_tokens=_count(usage.get("completion_tokens")),
        cached_tokens=cached,
        cost_usd=cost_usd,
    )


def _provider(data: Mapping[str, Any]) -> str | None:
    provider = data.get("provider")
    if isinstance(provider, str) and spend.PROVIDER_NAME.fullmatch(provider):
        return provider
    return None


def _check_served(
    data: Mapping[str, Any],
    price: spend.ModelPrice,
    provider: str | None,
    allowed: frozenset[str] | None = None,
) -> str:
    """The model that answered must be the one asked for; the provider must be a ZDR one.

    With strict routing (`allowed` given, M4) the provider must be named and be one whose
    endpoint was in the request's `only` list."""
    if allowed is not None and (provider is None or provider not in allowed):
        raise _Unusable("provider-not-compliant")
    served = data.get("model")
    if not isinstance(served, str):
        raise _Unusable("model-mismatch")
    allowed = {price.model, price.canonical_slug}
    suffix = served[len(price.model) :]
    if served not in allowed and not (
        served.startswith(price.model) and _SERVED_SUFFIX.fullmatch(suffix)
    ):
        raise _Unusable("model-mismatch")
    if provider is not None and provider not in price.providers:
        raise _Unusable("provider-not-compliant")
    return served


def _chat_content(
    data: Any, price: spend.ModelPrice, allowed: frozenset[str] | None = None
) -> tuple[dict, str, str | None, Usage]:
    if not isinstance(data, Mapping):
        raise _Unusable("invalid-response")
    usage = _usage(data)
    provider = _provider(data)
    try:
        # Errors during generation can arrive with status 200.
        if data.get("error"):
            raise _Unusable("provider-error")
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        if not isinstance(choice, Mapping):
            raise _Unusable("invalid-response")
        if choice.get("error") or choice.get("finish_reason") in {"error", "content_filter"}:
            raise _Unusable("provider-error")
        if choice.get("finish_reason") == "length":
            raise _Unusable("truncated")
        message = choice.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
            raise _Unusable("invalid-response")
        if isinstance(message, Mapping) and message.get("tool_calls"):
            raise _Unusable("invalid-response")
        served = _check_served(data, price, provider, allowed)
        text = _unfence(content.strip())
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            raise _Unusable("invalid-json") from None
        if not isinstance(parsed, dict):
            raise _Unusable("invalid-json")
    except _Unusable as failure:
        raise _Unusable(failure.code, usage, provider) from None
    return parsed, served, provider, usage


def _embedding_vectors(
    data: Any, price: spend.ModelPrice, count: int
) -> tuple[np.ndarray, str, str | None, Usage]:
    if not isinstance(data, Mapping):
        raise _Unusable("invalid-response")
    usage = _usage(data)
    provider = _provider(data)
    try:
        if data.get("error"):
            raise _Unusable("provider-error")
        served = _check_served(data, price, provider)
        items = data.get("data")
        if not isinstance(items, list) or len(items) != count:
            raise _Unusable("count-mismatch")
        rows: list[Any] = [None] * count
        for item in items:
            if not isinstance(item, Mapping):
                raise _Unusable("invalid-response")
            index = item.get("index")
            if type(index) is not int or not 0 <= index < count or rows[index] is not None:
                raise _Unusable("invalid-response")
            vector = item.get("embedding")
            if (
                not isinstance(vector, list)
                or len(vector) != embedding.DIMENSION
                or not all(_finite(value) for value in vector)
            ):
                raise _Unusable("invalid-vector")
            rows[index] = vector
        array = np.asarray(rows, dtype=np.float64)
        if not np.all(np.isfinite(array)):
            raise _Unusable("invalid-vector")
    except _Unusable as failure:
        raise _Unusable(failure.code, usage, provider) from None
    return array, served, provider, usage


def strict_routing(price: spend.ModelPrice) -> tuple[list[str], frozenset[str]]:
    """The `only` list and the allowed reply providers for a strictly routed call (M4).

    Each ZDR endpoint in the price table has a `provider_name` (display name) and a `tag`
    (endpoint slug, `provider[/variant][/region][/tier]`); its base routing slug is the tag's
    first segment. An endpoint whose slug cannot be read is left out of both; when none is
    left the call is refused (`no-routing-slug`). The table holds only models whose every ZDR
    endpoint has `safety_retention: false` (`spend.build_price_table`).
    """
    slugs: set[str] = set()
    providers: set[str] = set()
    for entry in price.prices:
        if entry.provider is None or entry.tag is None:
            continue  # the catalogue's own price row, not an endpoint
        base = entry.tag.split("/", 1)[0]
        if _ROUTING_SLUG.fullmatch(base) is None:
            continue
        slugs.add(base)
        providers.add(entry.provider)
    if not slugs:
        raise ModelClientError("no-routing-slug")
    return sorted(slugs), frozenset(providers)


# ---------------------------------------------------------------------- client


class ModelClient:
    """Chat, embeddings and the public lists over the one allow-listed host.

    `key`, `prices` and `guard` are needed for chat and embeddings only; the public lists are
    fetched without a key. Tests inject `transport`, `clock`, `sleep` and `now`.
    """

    def __init__(
        self,
        key: ApiKey | None = None,
        prices: spend.PriceTable | None = None,
        guard: spend.SpendGuard | None = None,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        if key is not None and not isinstance(key, ApiKey):
            raise ModelClientError("key-invalid")
        self._key = key
        self.prices = prices
        self.guard = guard
        self._transport = transport or https_transport
        self._clock = clock
        self._sleep = sleep
        self._now = now

    def __repr__(self) -> str:
        return f"ModelClient(host={HOST!r}, keyed={self._key is not None})"

    # ---- headers and transport

    def _headers(self, path: str, has_body: bool) -> dict[str, str]:
        # Only what the API needs: no Referer, no X-Title, nothing that names the app or owner.
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Connection": "close",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        if path in _KEYED_PATHS:
            if self._key is None:
                raise ModelClientError("key-missing")
            headers["Authorization"] = self._key.authorization()
        return headers

    def _retry_pause(self, response: HttpResponse | None, attempt: int) -> float:
        pause = BACKOFF_SECONDS * (2 ** (attempt - 1))
        if response is not None:
            headers = {k.lower(): v for k, v in response.headers.items()}
            value = str(headers.get("retry-after", "")).strip()
            # ASCII digits only: "²" and other Unicode digits pass isdigit() but not float().
            if value.isascii() and value.isdigit():
                pause = max(pause, float(value))
        return min(pause, MAX_RETRY_AFTER_SECONDS)

    def _pause(self, response: HttpResponse | None, attempt: int, deadline: float) -> None:
        """Sleep before the next attempt, never past the deadline and never a negative time."""
        pause = self._retry_pause(response, attempt)
        self._sleep(max(0.0, min(pause, deadline - self._clock())))

    @staticmethod
    def _status_code(status: int) -> str:
        return {
            400: "request-rejected",
            401: "key-rejected",
            402: "credits-exhausted",
            403: "forbidden",
            404: "model-unavailable",
            408: "provider-timeout",
            429: "rate-limited",
            503: "no-compliant-provider",
        }.get(status, "provider-error" if status >= 500 else "unexpected-status")

    # ---- public lists (no key)

    def _get_json(self, path: str) -> Any:
        deadline = self._clock() + GET_DEADLINE_SECONDS
        request = HttpRequest("GET", path, self._headers(path, False), None, deadline)
        code, status = "provider-error", None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if deadline - self._clock() < MINIMUM_ATTEMPT_SECONDS:
                raise ModelClientError("timeout", status, attempt - 1)
            response = None
            try:
                response = self._transport(request)
            except TimeoutError:
                raise ModelClientError("timeout", None, attempt) from None
            except (OSError, http.client.HTTPException):
                code, status = "network-error", None
            if response is not None:
                status = response.status
                if status == 200:
                    try:
                        return _json_body(response, path)
                    except _Unusable as failure:
                        raise ModelClientError(failure.code, status, attempt) from None
                code = self._status_code(status)
                if status not in RETRY_STATUSES:
                    raise ModelClientError(code, status, attempt)
            if attempt < MAX_ATTEMPTS:
                self._pause(response, attempt, deadline)
        raise ModelClientError(code, status, MAX_ATTEMPTS)

    def fetch_public_lists(self) -> dict[str, Any]:
        """The chat models, embedding models and ZDR endpoint lists, fetched without a key."""
        return {
            "models": self._get_json(MODELS_PATH),
            "embedding_models": self._get_json(EMBEDDING_MODELS_PATH),
            "zdr": self._get_json(ZDR_PATH),
        }

    def fetch_chat_lists(self) -> dict[str, Any]:
        """The chat models and ZDR endpoint lists, fetched without a key (C11: what the
        dashboard needs to price an Ask me call; no embedding list)."""
        return {"models": self._get_json(MODELS_PATH), "zdr": self._get_json(ZDR_PATH)}

    def key_limit(self) -> dict[str, Any]:
        """The spending limit that applies to this key first (L5), for the Ask me key status.

        `effective_budget` (the guardrail, workspace or key budget that blocks first) is used
        when present, else the key's own `limit` and `limit_remaining`. Returns `limit_usd` and
        `limit_remaining_usd` as Decimals (None: no limit) and `limit_reset` ("daily",
        "weekly", "monthly" or None). The label, IDs and usage figures are not read.
        """
        data = self._get_json(KEY_PATH)
        info = data.get("data") if isinstance(data, Mapping) else None
        if not isinstance(info, Mapping):
            raise ModelClientError("invalid-response", 200)
        budget = info.get("effective_budget")
        if budget is not None and not isinstance(budget, Mapping):
            raise ModelClientError("invalid-response", 200)
        if budget is not None and budget.get("limit_usd") is not None:
            names = ("limit_usd", "remaining_usd", "reset_interval")
            source = budget
        else:
            names = ("limit", "limit_remaining", "limit_reset")
            source = info
        limit = _limit_amount(source.get(names[0]))
        remaining = _limit_amount(source.get(names[1])) if limit is not None else None
        reset = source.get(names[2])
        return {
            "limit_usd": limit,
            "limit_remaining_usd": remaining,
            "limit_reset": reset if limit is not None and reset in _RESETS else None,
        }

    def key_info(self) -> dict[str, Any]:
        """Key-side limit and usage in USD, for the status card. Labels and IDs are dropped."""
        data = self._get_json(KEY_PATH)
        info = data.get("data") if isinstance(data, Mapping) else None
        if not isinstance(info, Mapping):
            raise ModelClientError("invalid-response", 200)
        report = {}
        for name in ("limit", "limit_remaining", "usage_daily", "usage_monthly"):
            value = info.get(name)
            if value is None or _finite(value):
                report[name] = value
            else:
                raise ModelClientError("invalid-response", 200)
        reset = info.get("limit_reset")
        report["limit_reset"] = reset if reset in (None, "daily", "weekly", "monthly") else None
        return report

    # ---- priced calls

    def _require(self, model: str, kind: str, parameters: Sequence[str]) -> spend.ModelPrice:
        if self.prices is None or self.guard is None:
            raise ModelClientError("spend-control-missing")
        if self._key is None:
            raise ModelClientError("key-missing")
        try:
            return self.prices.require(model, self._now(), parameters, kind=kind)
        except spend.PriceError as error:
            raise ModelClientError(error.code) from None

    def _record(
        self,
        call: _Call,
        reservation: spend.Reservation,
        *,
        outcome: str,
        cost: Decimal,
        status: int | None,
        usage: Usage | None = None,
        provider: str | None = None,
    ) -> Decimal:
        """Settle one attempt in the ledger; returns the cost as stored (micro-dollar, rounded up).

        `includes_owner_question` follows the questions group (`spend.includes_owner_question`,
        M5). `includes_owner_data` is true exactly when the call carried owner items, which the
        record allows only for `spend.OWNER_DATA_FEATURES` (never `chat_answer`, HB-1). A
        record that fails those checks is not written and its reservation stays held.
        """
        usage = usage or Usage()
        owner_items = call.owner_item_count
        record = spend.ModelRequestRecord(
            at=self._now(),
            feature=call.feature,
            model=call.model,
            provider=provider,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cached_tokens=usage.cached_tokens,
            cost_usd=cost,
            item_count=call.item_count,
            item_ids=call.item_ids,
            includes_owner_question=spend.includes_owner_question(call.feature),
            question_chars=call.question_chars,
            http_status=status,
            outcome=outcome,
            includes_owner_data=owner_items is not None,
            owner_item_count=owner_items,
        )
        self.guard.settle(reservation, record)
        return record.cost_usd

    def _send(
        self, call: _Call, parse: Callable[[Any], tuple]
    ) -> tuple[tuple, Decimal, int, tuple[str | None, ...]]:
        """Send with retries; each attempt is reserved against the caps and then recorded.

        Returns the parsed reply, what all attempts recorded in the ledger, the attempt count
        and the provider each recorded attempt reported. Every ModelClientError raised here
        carries that recorded cost and those providers as well, and so
        does a CapReached raised before a retry (`cost_usd`, `requests`): the earlier attempts
        are already in the ledger by then.
        """
        deadline = self._clock() + call.deadline_seconds
        request = HttpRequest(
            "POST", call.path, self._headers(call.path, True), call.body, deadline
        )
        code, status = "provider-error", None
        spent = Decimal(0)
        # The provider each recorded attempt reported (None when it named none).
        providers: list[str | None] = []
        # Tokens of reservations that are settled, released or deliberately held.
        closed: set[int] = set()

        def failed(code: str, http_status: int | None, attempts: int) -> ModelClientError:
            return ModelClientError(code, http_status, attempts, spent, tuple(providers))

        def record(
            reservation: spend.Reservation, attempt: int, cost: Decimal, **fields: Any
        ) -> None:
            nonlocal spent
            closed.add(reservation.token)
            try:
                stored = self._record(call, reservation, cost=cost, **fields)
            except Exception:  # noqa: BLE001  any ledger failure; its text may quote the record
                # The reservation stays held, so this process keeps counting the worst case
                # against the caps; the call fails rather than spend without a ledger row.
                providers.append(fields.get("provider"))
                raise failed("ledger-write-failed", fields.get("status"), attempt) from None
            spent += stored
            providers.append(fields.get("provider"))

        for attempt in range(1, MAX_ATTEMPTS + 1):
            if deadline - self._clock() < MINIMUM_ATTEMPT_SECONDS:
                raise failed("timeout", status, attempt - 1)
            try:
                reservation = self.guard.reserve(call.feature, call.worst_case)
            except spend.CapReached as reached:
                # Raised only after the earlier attempts were written to the ledger.
                reached.cost_usd = spent
                reached.requests = attempt - 1
                raise
            except spend.SpendError as error:
                # The ledger cannot be read: refuse rather than spend blind.
                raise failed(error.code, None, attempt - 1) from None
            try:
                response = None
                try:
                    response = self._transport(request)
                except TimeoutError:
                    # The provider may have done the work: count the worst case.
                    record(reservation, attempt, call.worst_case, outcome="timeout", status=None)
                    raise failed("timeout", None, attempt) from None
                except (OSError, http.client.HTTPException):
                    # The error text is dropped: it may quote the request. Whether the provider
                    # saw the request is unknown, so the worst case is counted.
                    code, status = "network-error", None
                    record(reservation, attempt, call.worst_case, outcome=code, status=None)
                except BaseException:
                    # Refused before sending (network disabled, route not allowed) or
                    # interrupted.
                    closed.add(reservation.token)
                    self.guard.release(reservation)
                    raise
                if response is not None:
                    status = response.status
                    if status == 200:
                        try:
                            parsed = parse(_json_body(response, call.path))
                        except _Unusable as failure:
                            usage = failure.usage or Usage()
                            cost = usage.cost_usd if usage.cost_usd is not None else call.worst_case
                            record(reservation, attempt, cost, outcome=failure.code,
                                   status=status, usage=usage, provider=failure.provider)  # fmt: skip
                            raise failed(failure.code, status, attempt) from None
                        except Exception:  # noqa: BLE001  e.g. OverflowError on a hostile reply
                            record(reservation, attempt, call.worst_case,
                                   outcome="invalid-response", status=status)  # fmt: skip
                            raise failed("invalid-response", status, attempt) from None
                        usage = parsed[-1]
                        cost = usage.cost_usd if usage.cost_usd is not None else call.worst_case
                        record(reservation, attempt, cost, outcome="ok", status=status,
                               usage=usage, provider=parsed[2])  # fmt: skip
                        return parsed, spent, attempt, tuple(providers)
                    code = self._status_code(status)
                    # OpenRouter does not bill a request it rejects or cannot route.
                    record(reservation, attempt, Decimal(0), outcome=code, status=status)
                    # The feature's retry set (M1: Ask me never retries 402 or 429).
                    if status not in call.retry_statuses:
                        raise failed(code, status, attempt)
            finally:
                if reservation.token not in closed:
                    # An unexpected failure after sending: count the worst case. If even that
                    # cannot be written, the reservation stays held.
                    closed.add(reservation.token)
                    with contextlib.suppress(Exception):
                        spent += self._record(call, reservation, cost=call.worst_case,
                                              outcome="invalid-response", status=None)  # fmt: skip
                        providers.append(None)
            if attempt < MAX_ATTEMPTS:
                self._pause(response, attempt, deadline)
        raise failed(code, status, MAX_ATTEMPTS)

    def chat(
        self,
        *,
        feature: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        schema_name: str,
        schema: Mapping[str, Any],
        max_tokens: int,
        item_ids: Sequence[str] = (),
        item_count: int | None = None,
        question_chars: int | None = None,
        temperature: float | None = None,
        reasoning: Mapping[str, Any] | None = None,
        owner_item_count: int | None = None,
    ) -> ChatResult:
        """One structured-output chat completion; returns the parsed JSON object.

        `question_chars` is the length of the owner's question and is required exactly for the
        features that carry a typed question (`spend.includes_owner_question`; the record
        rules decide). The question itself is never recorded.

        `owner_item_count` (1 or more) marks a call that carries owner data; only
        `spend.OWNER_DATA_FEATURES` may (the record refuses others before anything is sent).
        Such a call, and every `askme_answer` call, is strictly routed (M4): `only` the model's
        ZDR provider slugs and `allow_fallbacks: false`, and the reply must name one of those
        providers. `askme_answer` uses its own retry set (no retry on 402 or 429, M1).

        `reasoning` is one of `REASONING_SETTINGS`. Unless the price table lists `reasoning`
        for one of the model's ZDR endpoints, the call is refused before anything is sent
        (`parameter-unsupported`); a caller that wants to send it only when possible checks
        the table first, as Ask AI does. With `require_parameters`, OpenRouter then routes only
        to endpoints that accept it. Reasoning tokens count towards `max_tokens`, so the worst
        case still assumes `max_tokens` of output.
        """
        if feature not in spend.FEATURES or feature in {"embed_bulk", "price_refresh"}:
            raise ModelClientError("feature-invalid")
        if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
            raise ModelClientError("max-tokens-invalid")
        if not isinstance(schema_name, str) or _SCHEMA_NAME.fullmatch(schema_name) is None:
            raise ModelClientError("schema-invalid")
        if not isinstance(schema, Mapping) or schema.get("type") != "object":
            raise ModelClientError("schema-invalid")
        checked = _check_messages(messages)
        body: dict[str, Any] = {
            "model": model,
            "messages": checked,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": dict(schema)},
            },
            "provider": dict(PROVIDER_POLICY),
            "max_tokens": max_tokens,
        }
        parameters = ["max_tokens", "response_format"]
        if temperature is not None:
            if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
                raise ModelClientError("temperature-invalid")
            body["temperature"] = temperature
            parameters.append("temperature")
        if reasoning is not None:
            body["reasoning"] = _check_reasoning(reasoning)
            parameters.append("reasoning")
        price = self._require(model, "chat", parameters)
        allowed = None
        if feature in STRICT_ROUTING_FEATURES or owner_item_count is not None:
            only, allowed = strict_routing(price)
            body["provider"] = {**PROVIDER_POLICY, "only": only, "allow_fallbacks": False}
        encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_REQUEST_BYTES:
            raise ModelClientError("request-too-large")
        # Every token is at least one byte, so the body's size bounds the prompt tokens.
        input_bound = len(encoded) + CHAT_OVERHEAD_TOKENS
        call = self._call(
            feature, model, CHAT_PATH, encoded, CHAT_DEADLINE_SECONDS, price,
            spend.worst_case_usd(price, input_bound, max_tokens),
            item_ids, item_count, question_chars,
            owner_item_count=owner_item_count, allowed_providers=allowed,
        )  # fmt: skip
        (content, served, provider, usage), cost, requests, providers = self._send(
            call, lambda data: _chat_content(data, price, allowed)
        )
        return ChatResult(content, served, provider, usage, cost, requests, providers)

    def embed_passages(self, texts: Sequence[str], *, model: str) -> EmbedResult:
        """Embed public passages with the "passage: " prefix; returns L2-normalised vectors."""
        if isinstance(texts, str):
            raise ModelClientError("input-not-a-list")
        batch = list(texts)
        if not batch or len(batch) > MAX_EMBED_BATCH:
            raise ModelClientError("batch-size-invalid")
        for text in batch:
            if not isinstance(text, str) or not text.strip():
                raise ModelClientError("input-empty")
            if len(text) > embedding.MAX_PASSAGE_CHARS:
                raise ModelClientError("input-too-long")
        prefixed = [embedding.PASSAGE_PREFIX + text for text in batch]
        price = self._require(model, "embedding", ())
        body = {"model": model, "input": prefixed, "provider": dict(PROVIDER_POLICY)}
        encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_REQUEST_BYTES:
            raise ModelClientError("request-too-large")
        input_bound = sum(len(text.encode("utf-8")) + EMBED_SPECIAL_TOKENS for text in prefixed)
        call = self._call(
            "embed_bulk", model, EMBEDDINGS_PATH, encoded, EMBED_DEADLINE_SECONDS, price,
            spend.worst_case_usd(price, input_bound, 0), (), len(batch), None,
        )  # fmt: skip
        (raw, served, provider, usage), cost, requests, _providers = self._send(
            call, lambda data: _embedding_vectors(data, price, len(batch))
        )
        norms = np.linalg.norm(raw, axis=1)
        try:
            vectors = embedding.l2_normalise(raw)
        except embedding.EmbeddingError as error:
            raise ModelClientError(error.code, 200, requests) from None
        return EmbedResult(vectors, norms, served, provider, usage, cost, requests)

    def _call(
        self,
        feature: str,
        model: str,
        path: str,
        body: bytes,
        deadline_seconds: float,
        price: spend.ModelPrice,
        worst_case: Decimal,
        item_ids: Sequence[str],
        item_count: int | None,
        question_chars: int | None,
        *,
        owner_item_count: int | None = None,
        allowed_providers: frozenset[str] | None = None,
    ) -> _Call:
        ids = tuple(item_ids)
        count = len(ids) if item_count is None else item_count
        try:
            # Validate the record shape now, so a bad call fails before anything is sent.
            spend.ModelRequestRecord(
                at=self._now(),
                feature=feature,
                model=model,
                outcome="ok",
                includes_owner_question=spend.includes_owner_question(feature),
                item_count=count,
                item_ids=ids,
                question_chars=question_chars,
                includes_owner_data=owner_item_count is not None,
                owner_item_count=owner_item_count,
            )
        except spend.SpendError as error:
            raise ModelClientError(error.code) from None
        return _Call(
            feature, model, path, body, deadline_seconds, worst_case, price, count, ids,
            question_chars, owner_item_count,
            FEATURE_RETRY_STATUSES.get(feature, RETRY_STATUSES), allowed_providers,
        )  # fmt: skip


def _check_reasoning(reasoning: Any) -> dict[str, Any]:
    """A copy of an allowed reasoning setting, or ModelClientError("reasoning-invalid")."""
    if not isinstance(reasoning, Mapping):
        raise ModelClientError("reasoning-invalid")
    setting = dict(reasoning)
    for allowed in REASONING_SETTINGS:
        if setting.keys() == allowed.keys() and all(
            type(setting[key]) is type(allowed[key]) and setting[key] == allowed[key]
            for key in allowed
        ):
            return dict(allowed)
    raise ModelClientError("reasoning-invalid")


def _check_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Plain text messages only: no images, files, tools or unknown keys."""
    if isinstance(messages, str | bytes) or not isinstance(messages, Sequence):
        raise ModelClientError("messages-invalid")
    if not 1 <= len(messages) <= MAX_MESSAGES:
        raise ModelClientError("messages-invalid")
    checked = []
    for message in messages:
        if not isinstance(message, Mapping) or set(message) != {"role", "content"}:
            raise ModelClientError("messages-invalid")
        if message["role"] not in _ROLES:
            raise ModelClientError("messages-invalid")
        content = message["content"]
        if isinstance(content, str):
            if not content:
                raise ModelClientError("messages-invalid")
            checked.append({"role": message["role"], "content": content})
            continue
        if isinstance(content, str | bytes) or not isinstance(content, Sequence) or not content:
            raise ModelClientError("messages-invalid")
        parts = []
        for part in content:
            if not isinstance(part, Mapping) or part.get("type") != "text":
                raise ModelClientError("messages-invalid")
            if not set(part) <= {"type", "text", "cache_control"}:
                raise ModelClientError("messages-invalid")
            if not isinstance(part.get("text"), str) or not part["text"]:
                raise ModelClientError("messages-invalid")
            entry = {"type": "text", "text": part["text"]}
            if "cache_control" in part:
                if dict(part["cache_control"]) != {"type": "ephemeral"}:
                    raise ModelClientError("messages-invalid")
                entry["cache_control"] = {"type": "ephemeral"}
            parts.append(entry)
        checked.append({"role": message["role"], "content": parts})
    return checked


# ---------------------------------------------------------------------- Ask me key status (L5)


@dataclass(frozen=True)
class KeyStatus:
    """What the Ask me page and /system may show about the key in use (ASK_ME §8.1 `key`).

    `state` is one of:

    - "limited": a limit applies (`limit_usd`, `limit_remaining_usd`, `limit_reset`);
    - "no_limit": `GET /api/v1/key` reported no limit and no budget (M1);
    - "missing" or "unreadable": no usable key (`KeySelection.reason`), nothing was sent;
    - "unverified": the key call failed (`code`, for example "key-rejected" or "timeout").

    Amounts are decimal strings in USD, rounded down to the cent. The key's label, prefix,
    suffix, length or hash are never part of it."""

    source: str
    state: str
    limit_usd: str | None = None
    limit_remaining_usd: str | None = None
    limit_reset: str | None = None
    code: str | None = None
    checked_at: datetime | None = None

    @property
    def no_limit(self) -> bool:
        return self.state == "no_limit"

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "state": self.state,
            "no_limit": self.no_limit,
            "limit_usd": self.limit_usd,
            "limit_remaining_usd": self.limit_remaining_usd,
            "limit_reset": self.limit_reset,
            "code": self.code,
            "checked_at": None if self.checked_at is None else self.checked_at.isoformat(),
        }


def _cents(amount: Decimal | None) -> str | None:
    return None if amount is None else format(amount, "f")


class KeyStatusCache:
    """`GET /api/v1/key` at most once per key every `seconds` (5 minutes, L5).

    Entries are keyed by the selection's source and compared by key value, so a changed key
    file is checked again at once; `invalidate` drops entries after a key write. Failures are
    cached for the same period, so a failing key is not re-tried on every page load. One call
    at a time per cache; tests inject `transport`, `clock`, `sleep` and `now`.
    """

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        seconds: float = KEY_STATUS_SECONDS,
    ):
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._seconds = seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[ApiKey, float, KeyStatus]] = {}

    def status(self, selection: KeySelection) -> KeyStatus:
        if selection.key is None:
            state = "unreadable" if selection.reason == "key-unreadable" else "missing"
            return KeyStatus(selection.source, state, code=selection.reason)
        with self._lock:
            entry = self._entries.get(selection.source)
            if entry is not None:
                key, at, status = entry
                if key.same_as(selection.key) and 0 <= self._clock() - at < self._seconds:
                    return status
            client = ModelClient(
                selection.key, transport=self._transport, clock=self._clock,
                sleep=self._sleep, now=self._now,
            )  # fmt: skip
            checked = _utc_now(self._now)
            try:
                limit = client.key_limit()
            except ModelClientError as error:
                status = KeyStatus(selection.source, "unverified", code=error.code,
                                   checked_at=checked)  # fmt: skip
            else:
                if limit["limit_usd"] is None:
                    status = KeyStatus(selection.source, "no_limit", checked_at=checked)
                else:
                    status = KeyStatus(
                        selection.source, "limited",
                        limit_usd=_cents(limit["limit_usd"]),
                        limit_remaining_usd=_cents(limit["limit_remaining_usd"]),
                        limit_reset=limit["limit_reset"], checked_at=checked,
                    )  # fmt: skip
            self._entries[selection.source] = (selection.key, self._clock(), status)
            return status

    def invalidate(self, source: str | None = None) -> None:
        """Forget one source's entry (or all), so the next status call checks the key again."""
        with self._lock:
            if source is None:
                self._entries.clear()
            else:
                self._entries.pop(source, None)


def _utc_now(now: Callable[[], datetime]) -> datetime:
    moment = now()
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise ModelClientError("time-not-aware")
    return moment.astimezone(UTC)


# ---------------------------------------------------------------------- dashboard prices (C11)


class DashboardPrices:
    """The dashboard's own price and ZDR table for Ask me (ASK_ME C11, M4; CONT §4.11).

    Built in memory from the keyless `models` and `endpoints/zdr` lists this process fetches
    itself; there is no file path, so a price or ZDR file written by `research-worker` (or
    anyone else) is never read. `table()` refreshes after `LISTS_REFRESH` (24 hours) or after
    `invalidate()` (a key change). A failed refresh keeps the previous table and is not retried
    for `LISTS_RETRY_SECONDS`; the table's own freshness rule (`spend.PRICE_MAX_AGE`, 36 hours)
    then refuses calls (`prices-stale`) once it is too old. With no table at all a failed
    refresh raises the fetch's code. Each refresh writes no ledger row: the lists are free.
    """

    def __init__(
        self,
        wanted: Iterable[str],
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        refresh: timedelta = LISTS_REFRESH,
        retry_seconds: float = LISTS_RETRY_SECONDS,
    ):
        self._wanted = tuple(sorted(set(wanted)))
        if not self._wanted or any(
            not isinstance(model, str) or spend.MODEL_ID.fullmatch(model) is None
            for model in self._wanted
        ):
            raise ModelClientError("model-invalid")
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._refresh = refresh
        self._retry_seconds = retry_seconds
        self._lock = threading.Lock()
        self._table: spend.PriceTable | None = None
        self._failed_at: float | None = None
        self._due = True

    def _stale(self, now: datetime) -> bool:
        if self._due or self._table is None:
            return True
        age = now - self._table.fetched_at
        return age >= self._refresh or age < timedelta(0)

    def table(self) -> spend.PriceTable:
        with self._lock:
            now = _utc_now(self._now)
            if not self._stale(now):
                return self._table
            waiting = (
                self._failed_at is not None
                and 0 <= self._clock() - self._failed_at < self._retry_seconds
            )
            if not waiting:
                client = ModelClient(
                    None, transport=self._transport, clock=self._clock, sleep=self._sleep,
                    now=self._now,
                )  # fmt: skip
                try:
                    lists = client.fetch_chat_lists()
                    self._table = spend.build_price_table(
                        lists["models"], {"data": []}, lists["zdr"], self._wanted, now=now
                    )
                except (ModelClientError, spend.SpendError) as error:
                    self._failed_at = self._clock()
                    if self._table is None:
                        raise ModelClientError(error.code) from None
                else:
                    self._failed_at = None
                    self._due = False
            if self._table is None:
                raise ModelClientError("prices-unavailable")
            return self._table

    def invalidate(self) -> None:
        """Refresh on the next `table()` call (for example after a key change)."""
        with self._lock:
            self._due = True
            self._failed_at = None


# ---------------------------------------------------------------------- dashboard price file (M1)


def dashboard_price_models(models: Mapping[str, str]) -> tuple[str, ...]:
    """The models the dashboard's own price file covers: the model of every configured feature
    (`UiConfig.ai.models`, which carries the defaults, `askme_answer` included) except the bulk
    embedding model; the dashboard never calls a hosted embedding."""
    return tuple(sorted({model for feature, model in models.items() if feature != "embed_bulk"}))


def price_file_due(
    path: Path,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    refresh: timedelta = LISTS_REFRESH,
) -> bool:
    """Whether the price file at `path` needs a refresh: missing, unreadable or invalid, dated
    in the future, or at least `refresh` (24 hours) old."""
    moment = _utc_now(now)
    try:
        table = spend.PriceTable.load(Path(path))
    except (OSError, spend.SpendError):
        return True
    age = moment - table.fetched_at
    return age >= refresh or age < timedelta(0)


def refresh_price_file(
    path: Path,
    wanted: Iterable[str],
    *,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> spend.PriceTable:
    """Write the dashboard's own price table (CONTAINER_PLATFORM §4.11 M1; CONT-08b).

    `path` is `UiConfig.price_file` in container mode (`config-ui/ai/dashboard-model-prices.json`,
    never the worker-written `ai/model-prices.json`). The keyless chat model and ZDR lists are
    fetched by this process through `transport` (default `https_transport`, which in container
    mode tunnels through the dashboard's egress proxy, `HTTPS_PROXY`, listener 3129), priced for
    `wanted` with `spend.build_price_table`, and written atomically. No key is sent and no ledger
    row is written: the lists are free (as `DashboardPrices`). A failure raises ModelClientError
    with a fixed code and leaves the existing file as it was.
    """
    models = tuple(sorted(set(wanted)))
    if not models or any(
        not isinstance(model, str) or spend.MODEL_ID.fullmatch(model) is None for model in models
    ):
        raise ModelClientError("model-invalid")
    moment = _utc_now(now)
    client = ModelClient(None, transport=transport, clock=clock, sleep=sleep, now=now)
    lists = client.fetch_chat_lists()
    try:
        table = spend.build_price_table(
            lists["models"], {"data": []}, lists["zdr"], models, now=moment
        )
    except spend.SpendError as error:
        raise ModelClientError(error.code) from None
    try:
        table.save(Path(path))
    except OSError:
        raise ModelClientError("price-file-unwritable") from None
    return table
