"""Allow-listed HTTPS egress for the public research job (ADR-016; RESEARCH_LAYER §3.3, §7).

Every outbound request of the daily job goes through `EgressClient.get`. It enforces:

- a fixed host allowlist, a path pattern and a parameter-name allowlist per host;
- GET only, a generic User-Agent, no cookies, no Referer, no email and no keys (RT2, RD9);
- pacing per host below the published rate limits, daily caps per host and run caps (RT10);
- at most three retries on 429 and 5xx, honouring `Retry-After`, with exponential backoff;
- TLS verification, no redirects, identity encoding, content-type checks and byte caps (RT4).

Errors carry a fixed code and never the URL or query. The real transport refuses to run under
pytest, so tests can only use an injected transport. OpenRouter is not served here: its client
is separate (RESEARCH-08).

Container mode (`PHI_RUNTIME=container`; CONTAINER_PLATFORM §3.4 H1, CONT-08b): the real
transport opens its connection through `openrouter_client.https_connection`, a CONNECT tunnel
through the egress proxy named by `HTTPS_PROXY` (TLS and certificate checks stay end to end with
the host). The allowlist checks above, and the transport's own host check, run first; a missing
or malformed proxy setting refuses the request (`proxy-missing`, `proxy-invalid`) before
anything is sent. Outside container mode the connection is direct, as before.
"""

import email.utils
import http.client
import json
import os
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import MappingProxyType
from typing import Any, NamedTuple, NoReturn
from urllib.parse import quote, urlencode
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

USER_AGENT = "python-http.client"
# PubMed asks distributed software for a `tool` name; it names the software, not the owner.
TOOL = "phi-research"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
RUN_MAX_REQUESTS = 5_000
RUN_MAX_BYTES = 512 * 1024 * 1024
MAX_RETRIES = 3
BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0
# A server asking for a longer pause than this ends the request; the source fails for this run.
MAX_RETRY_AFTER_SECONDS = 120.0
TIMEOUT_SECONDS = 30.0
REQUEST_DEADLINE_SECONDS = 120.0
MAX_URL_LENGTH = 4_096
MAX_PARAM_CHARS = 2_000
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Set to "1" to refuse all real egress outside tests, for example on a machine with no consent.
OFFLINE_VARIABLE = "PHI_RESEARCH_OFFLINE"

# Parameter names that would identify the owner or an account. Refused on every host.
FORBIDDEN_PARAMS = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "email",
        "mail",
        "mailto",
        "token",
        "access_token",
        "password",
        "user",
        "username",
        "cookie",
        "session",
    }
)
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ACCEPT = MappingProxyType(
    {
        "json": ("application/json", frozenset({"application/json"})),
        "xml": ("application/xml, text/xml", frozenset({"application/xml", "text/xml"})),
    }
)


@dataclass(frozen=True)
class HostPolicy:
    source_id: str
    min_interval: float
    daily_cap: int
    paths: re.Pattern[str]
    params: frozenset[str]
    kinds: frozenset[str]


# Paces follow RESEARCH_LAYER §3.3. Daily caps leave room for the backfill estimates there.
HOSTS: Mapping[str, HostPolicy] = MappingProxyType(
    {
        "eutils.ncbi.nlm.nih.gov": HostPolicy(
            "pubmed",
            0.5,
            2_500,
            re.compile(r"/entrez/eutils/(?:esearch|efetch)\.fcgi"),
            frozenset(
                {
                    "db",
                    "term",
                    "datetype",
                    "mindate",
                    "maxdate",
                    "retstart",
                    "retmax",
                    "retmode",
                    "rettype",
                    "id",
                    "sort",
                    "tool",
                }
            ),
            frozenset({"json", "xml"}),
        ),
        "www.ebi.ac.uk": HostPolicy(
            "europepmc",
            0.5,
            1_000,
            re.compile(r"/europepmc/webservices/rest/search"),
            frozenset({"query", "resultType", "format", "pageSize", "cursorMark", "synonym"}),
            frozenset({"json"}),
        ),
        "clinicaltrials.gov": HostPolicy(
            "ctgov",
            2.0,
            1_000,
            # `version` carries `dataTimestamp`, the processing date the terms require showing;
            # the `studies` reply does not (checked live on 11 December 2026).
            re.compile(r"/api/v2/(?:studies|version)"),
            frozenset(
                {
                    "query.term",
                    "query.cond",
                    "query.intr",
                    "query.titles",
                    "filter.advanced",
                    "filter.ids",
                    "fields",
                    "format",
                    "pageSize",
                    "pageToken",
                    "countTotal",
                    "sort",
                }
            ),
            frozenset({"json"}),
        ),
        # RESEARCH-06 sources; paths, parameter names and JSON replies checked live on
        # 11 December 2026. bioRxiv publishes no rate limit; 1/s is the design's own pace.
        "api.biorxiv.org": HostPolicy(
            "biorxiv",
            1.0,
            2_000,
            re.compile(
                r"/(?:details|pubs)/(?:medrxiv|biorxiv)"
                r"/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{1,7}(?:/json)?"
            ),
            frozenset(),
            frozenset({"json"}),
        ),
        "api.crossref.org": HostPolicy(
            "crossref",
            1.0,
            500,
            re.compile(r"/works"),
            frozenset({"filter", "rows", "cursor", "select", "sort", "order"}),
            frozenset({"json"}),
        ),
        "api.openalex.org": HostPolicy(
            "openalex",
            0.2,
            1_000,
            re.compile(r"/works"),
            # No `cursor` or `page`: keyless callers get the first page only, so the job never
            # pages (OpenAlex rate limits and authentication page, read 11 December 2026).
            frozenset({"filter", "per_page", "select"}),
            frozenset({"json"}),
        ),
    }
)


class FetchError(Exception):
    """A research fetch failure, described by a fixed code and nothing else."""

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status


class EgressError(FetchError):
    """A request refused before sending, or a transport or HTTP failure."""


class MalformedResponse(FetchError):
    """A response body that is not the document the source promised."""


class EgressRequest(NamedTuple):
    host: str
    target: str
    headers: Mapping[str, str]
    timeout: float
    max_bytes: int

    def __repr__(self) -> str:
        # The query is constant and public, but it stays out of logs on principle (RT9).
        return f"EgressRequest(host={self.host!r}, path={self.target.partition('?')[0]!r})"


class EgressResponse(NamedTuple):
    status: int
    headers: Mapping[str, str]
    body: bytes


class RequestRecord(NamedTuple):
    """One attempt, in the shape of `research.outbound_request` (no query string)."""

    at: datetime
    host: str
    path: str
    topic_key: str | None
    window_from: date | None
    window_to: date | None
    http_status: int | None
    bytes_in: int
    outcome: str
    attempt: int


Transport = Callable[[EgressRequest], EgressResponse]
Recorder = Callable[[RequestRecord], None]


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _egress_disabled() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or os.environ.get(OFFLINE_VARIABLE) == "1"


def _connection(host: str, timeout: float) -> http.client.HTTPSConnection:
    """Direct to `host`:443 on the host; through the egress proxy in container mode (H1)."""
    # Imported here, not at module load: `api.research.chat`'s import graph stays inside
    # `api.research` (test_chat_privacy). `openrouter_client` is standard library only.
    from .. import openrouter_client

    try:
        openrouter_client.https_proxy()
    except ValueError as error:
        # A fixed code (`proxy-missing`, `proxy-invalid`), never the setting's value.
        raise EgressError(str(error)) from None
    return openrouter_client.https_connection(host, timeout=timeout, context=_tls_context())


def https_transport(request: EgressRequest) -> EgressResponse:
    """Send one GET to an allow-listed host with certificate checks and no redirects."""
    if _egress_disabled():
        raise EgressError("network-disabled")
    if request.host not in HOSTS:
        raise EgressError("host-not-allowed")
    deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    connection = _connection(request.host, request.timeout)
    try:
        connection.request("GET", request.target, headers=dict(request.headers))
        response = connection.getresponse()
        headers: dict[str, str] = {}
        for name, value in response.getheaders():
            lowered = name.lower()
            # Cookies are never kept or sent back.
            if lowered == "set-cookie":
                continue
            headers[lowered] = f"{headers[lowered]}, {value}" if lowered in headers else value
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > request.max_bytes:
            raise EgressError("response-too-large", response.status)
        body = bytearray()
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > request.max_bytes:
                raise EgressError("response-too-large", response.status)
        # http.client never follows a redirect; the client rejects any 3xx.
        return EgressResponse(response.status, MappingProxyType(headers), bytes(body))
    finally:
        connection.close()


def _retry_after(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


def _media_type(headers: Mapping[str, str]) -> str:
    return headers.get("content-type", "").partition(";")[0].strip().lower()


class _HostState:
    __slots__ = (
        "bytes_in",
        "day",
        "day_count",
        "failed",
        "last_status",
        "next_at",
        "ok",
        "refused",
        "requests",
        "retried",
    )

    def __init__(self, day: date, day_count: int):
        self.day = day
        self.day_count = day_count
        self.next_at = float("-inf")
        self.requests = 0
        self.ok = 0
        self.retried = 0
        self.failed = 0
        self.refused = 0
        self.bytes_in = 0
        self.last_status: int | None = None


class EgressClient:
    """Paced, capped GET requests to the allow-listed research hosts.

    `prior_today` seeds the per-host count for the current UTC day from earlier runs (the job
    reads it from `research.outbound_request`). `recorder` receives every attempt. One client
    sends one request at a time, which also keeps one connection per host.
    """

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        hosts: Mapping[str, HostPolicy] = HOSTS,
        prior_today: Mapping[str, int] | None = None,
        max_requests: int = RUN_MAX_REQUESTS,
        max_bytes: int = RUN_MAX_BYTES,
        recorder: Recorder | None = None,
    ):
        for host in hosts:
            if host not in HOSTS:
                raise ValueError("hosts must be a subset of the research allowlist")
        self._transport = transport or https_transport
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._hosts = hosts
        self._max_requests = max_requests
        self._max_bytes = max_bytes
        self._recorder = recorder
        self._lock = threading.Lock()
        today = now().date()
        seeded = prior_today or {}
        self._state = {host: _HostState(today, int(seeded.get(host, 0))) for host in hosts}
        self.requests = 0
        self.bytes_in = 0

    def counters(self) -> dict[str, dict[str, Any]]:
        """Per-host counts for this run, for the status page."""
        with self._lock:
            return {
                host: {
                    "source_id": self._hosts[host].source_id,
                    "requests": state.requests,
                    "ok": state.ok,
                    "retried": state.retried,
                    "failed": state.failed,
                    "refused": state.refused,
                    "bytes_in": state.bytes_in,
                    "today": state.day_count,
                    "daily_cap": self._hosts[host].daily_cap,
                    "last_status": state.last_status,
                }
                for host, state in self._state.items()
            }

    def _target(self, host: str, path: str, params: Sequence[tuple[str, str]]) -> str:
        policy = self._hosts.get(host)
        if policy is None:
            raise EgressError("host-not-allowed")
        if not isinstance(path, str) or policy.paths.fullmatch(path) is None:
            raise EgressError("path-not-allowed")
        for name, value in params:
            if not isinstance(name, str) or not isinstance(value, str):
                raise EgressError("parameter-invalid")
            if name.lower() in FORBIDDEN_PARAMS or _EMAIL.search(value):
                raise EgressError("parameter-forbidden")
            if name not in policy.params:
                raise EgressError("parameter-not-allowed")
            if len(value) > MAX_PARAM_CHARS or _CONTROL.search(value):
                raise EgressError("parameter-invalid")
        query = urlencode(list(params), quote_via=quote, safe="")
        target = f"{path}?{query}" if query else path
        if len(target) > MAX_URL_LENGTH:
            raise EgressError("url-too-long")
        return target

    def _refuse(self, state: _HostState | None, code: str) -> NoReturn:
        if state is not None:
            state.refused += 1
        raise EgressError(code)

    def _record(self, record: RequestRecord) -> None:
        if self._recorder is not None:
            self._recorder(record)

    def get(
        self,
        host: str,
        path: str,
        params: Sequence[tuple[str, str]] = (),
        *,
        kind: str,
        topic_key: str | None = None,
        window: tuple[date, date] | None = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> EgressResponse:
        """GET `path` on `host`; returns a 2xx response of the expected kind or raises."""
        with self._lock:
            return self._get(host, path, params, kind, topic_key, window, max_bytes)

    def _get(
        self,
        host: str,
        path: str,
        params: Sequence[tuple[str, str]],
        kind: str,
        topic_key: str | None,
        window: tuple[date, date] | None,
        max_bytes: int,
    ) -> EgressResponse:
        state = self._state.get(host)
        try:
            target = self._target(host, path, params)
        except EgressError as error:
            self._refuse(state, error.code)
        if state is None:
            raise EgressError("host-not-allowed")
        policy = self._hosts[host]
        if kind not in policy.kinds:
            self._refuse(state, "kind-not-allowed")
        accept, media_types = _ACCEPT[kind]
        max_bytes = min(max_bytes, MAX_RESPONSE_BYTES)
        request = EgressRequest(
            host,
            target,
            MappingProxyType(
                {
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                }
            ),
            TIMEOUT_SECONDS,
            max_bytes,
        )
        window_from, window_to = window if window is not None else (None, None)
        attempt = 0
        while True:
            attempt += 1
            today = self._now().date()
            if state.day != today:
                state.day, state.day_count = today, 0
            if self.requests >= self._max_requests:
                self._refuse(state, "run-request-cap")
            if self.bytes_in >= self._max_bytes:
                self._refuse(state, "run-byte-cap")
            if state.day_count >= policy.daily_cap:
                self._refuse(state, "daily-cap")
            wait = state.next_at - self._clock()
            if wait > 0:
                self._sleep(wait)
            state.next_at = self._clock() + policy.min_interval
            self.requests += 1
            state.requests += 1
            state.day_count += 1
            status: int | None = None
            size = 0
            code = "ok"
            retry_in: float | None = None
            try:
                response = self._transport(request)
            except EgressError as error:
                code = error.code
                status = error.status
                response = None
            except TimeoutError:
                code = "timeout"
                response = None
                retry_in = 0.0
            except (OSError, http.client.HTTPException):
                # The error text is dropped: it may quote the destination.
                code = "network"
                response = None
                retry_in = 0.0
            if response is not None:
                status = response.status
                size = len(response.body)
                code, retry_in = self._classify(response, kind, media_types, max_bytes)
            self.bytes_in += size
            state.bytes_in += size
            state.last_status = status
            self._record(
                RequestRecord(
                    self._now(),
                    host,
                    path,
                    topic_key,
                    window_from,
                    window_to,
                    status,
                    size,
                    code,
                    attempt,
                )
            )
            if code == "ok" and response is not None:
                state.ok += 1
                return response
            if retry_in is not None and attempt <= MAX_RETRIES:
                backoff = min(BACKOFF_SECONDS * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
                state.next_at = max(state.next_at, self._clock() + max(retry_in, backoff))
                state.retried += 1
                continue
            state.failed += 1
            raise EgressError(code, status)

    def _classify(
        self, response: EgressResponse, kind: str, media_types: frozenset[str], max_bytes: int
    ) -> tuple[str, float | None]:
        """The outcome code, and a delay when the request may be retried."""
        status = response.status
        if 200 <= status < 300:
            if len(response.body) > max_bytes:
                return "response-too-large", None
            encoding = response.headers.get("content-encoding", "identity").strip().lower()
            if encoding not in {"", "identity"}:
                return "content-encoding", None
            if _media_type(response.headers) not in media_types:
                return "content-type", None
            return "ok", None
        if 300 <= status < 400:
            return "redirect", None
        if status in RETRY_STATUSES:
            code = "rate-limited" if status == 429 else "server-error"
            delay = _retry_after(response.headers.get("retry-after"), self._now())
            if delay is not None and delay > MAX_RETRY_AFTER_SECONDS:
                return code, None
            return code, delay or 0.0
        return "http-status", None


# ---------------------------------------------------------------------------------------------
# Response decoding with the RT4 limits. Sources call these on `EgressResponse.body`.


def parse_json(body: bytes) -> Any:
    """Strict UTF-8 JSON; refuses NaN and Infinity, and deep nesting through RecursionError."""

    def refuse_constant(_: str) -> NoReturn:
        raise ValueError

    try:
        return json.loads(body.decode("utf-8"), parse_constant=refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise MalformedResponse("malformed-json") from None


MAX_XML_ELEMENTS = 400_000
MAX_XML_DEPTH = 64


def _refuse_xml(*_: object) -> NoReturn:
    raise MalformedResponse("xml-declaration-refused")


def parse_xml(body: bytes, root: str) -> Element:
    """Parse a bounded XML document whose root element is `root`.

    A DOCTYPE naming the root with only an external identifier is allowed, because NCBI sends
    one on every efetch reply; it is never fetched. Internal subsets, entity and notation
    declarations, external entity references and undefined entities are refused.
    """
    builder = TreeBuilder()
    parser = expat.ParserCreate("UTF-8")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def doctype(name: str, _system: str | None, _public: str | None, internal: int) -> None:
        if name != root or internal:
            _refuse_xml()

    parser.StartDoctypeDeclHandler = doctype
    parser.EntityDeclHandler = _refuse_xml
    parser.UnparsedEntityDeclHandler = _refuse_xml
    parser.NotationDeclHandler = _refuse_xml
    parser.ExternalEntityRefHandler = _refuse_xml
    parser.SkippedEntityHandler = _refuse_xml
    depth = 0
    elements = 0

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, elements
        depth += 1
        elements += 1
        if depth > MAX_XML_DEPTH or elements > MAX_XML_ELEMENTS:
            raise MalformedResponse("xml-too-large")
        if depth == 1 and name != root:
            raise MalformedResponse("xml-unexpected-root")
        builder.start(name, attrs)

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(name)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    try:
        parser.Parse(body, True)
        document = builder.close()
    except (expat.ExpatError, LookupError, ValueError):
        raise MalformedResponse("malformed-xml") from None
    return document
