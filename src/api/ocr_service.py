"""The `ocr` service and its dashboard client (CONT-11, CONTAINER_PLATFORM.md 8.1, M5, N1).

Poppler and Tesseract parse untrusted PDFs, so in the containers they run in a separate
``ocr`` service with no secrets, no volume, a 768 MB memory limit and an internal network
whose only other member is the dashboard. The dashboard sends the decrypted PDF bytes from
memory and writes no file; every temporary file lives on the service's own tmpfs.

Endpoints (bodies are raw PDF bytes, at most ``MAX_PDF_BYTES``, starting ``%PDF-``):

* ``POST /v1/text?mode=layout|raw&seconds=…`` returns ``{"format", "mode", "page_count",
  "text_layer", "pages"}``: the ``pdftotext`` text of each page with the caps of
  ``clinical_exams._extract`` (page limit, time, output size). ``text_layer`` is ``present``
  when any page has text, else ``absent``.
* ``POST /v1/ocr?language=pt-BR|en-US&seconds=…`` returns ``{"format", "engine", "text",
  "pages_read", "pages_total"}``. ``text`` is the ``@ocr-lines`` page text of
  ``scripts/ocr_windows_pdf.ps1``; the dashboard rebuilds rows with ``ocr_rows``. Only the
  first ``OCR_MAX_PAGES`` pages are read; ``pages_total`` is the document's full count.
* ``POST /v1/render?seconds=…`` returns ``{"format", "listing"}``, the output format of
  ``scripts/render_windows_pdf.ps1``, which the dashboard validates with ``_page_images``.
* ``GET /healthz`` returns ``{"ok": true, "ocr": bool, "render": bool}``.

OCR and render read only the first ``OCR_MAX_PAGES`` and ``RENDER_MAX_PAGES`` pages, as the
Windows scripts do. They refuse a document whose pages to be drawn exceed the pre-flight size
caps (5,000 pt a side, 40 megapixels) with ``413 pdf_too_large`` before anything is drawn. Requests are accepted only from the peer named by
``PHI_OCR_ALLOWED_PEER`` (default ``dashboard``): the name must resolve to exactly one
address inside ``PHI_OCR_NET`` (the ocr-net CIDR), checked again after 60 s; anything else
gets 403. ``/healthz`` is also served to loopback and to the service's own bound address
(``PHI_OCR_BIND_HOST``); ``python -m api.ocr_service --healthcheck`` calls it there. At most ``MAX_CONCURRENT`` jobs run, and a request takes or
queues for its slot before its body is read. ``X-PHI-Priority: interactive`` (an import or
review, the default) goes first; ``background`` (the Ask me index pass) gets at most one
slot, only when no interactive request waits, and ``503 busy`` after 30 s.
The log has a request ID, endpoint, priority, page count, duration and outcome; never text,
file names or image bytes.

The dashboard calls ``remote_text``, ``remote_ocr`` (or ``remote_ocr_reading``, which also
gives the pages read and the document's page count) and ``remote_render``. They read
``PHI_OCR_URL`` (``http://host:port`` only), connect within 2 s, use no proxy and follow no
redirect, cap the response and check its shape, and return None for anything unexpected.
A ``background`` caller gets ``OcrServiceBusy`` when the service is busy, so it can retry.
A refused or reset connection is retried once, for the worker restart that
``--limit-max-requests`` causes.

``remote_text_result``, ``remote_ocr_result``, ``remote_ocr_reading_result`` and
``remote_render_result`` return ``(value or None, reason)`` instead, with ``reason`` from the
closed set ``REASONS`` (see ``Reason``), so a caller such as the Ask me indexer can keep a
document pending when the service is down or busy and mark it failed only when the service
refused it or answered something unusable. They never raise ``OcrServiceBusy``.
``stalled(reason)`` marks an ``unreachable`` where the service took the connection and then
gave no reply, which the indexer counts against the document.

ASK_ME C12: the dashboard process counts the interactive calls (an import or the ADR-014
cross-check) in flight; ``interactive_in_flight()`` reads the count, and the Ask me index
pass waits while it is above zero.

C1 (OCR_AGREEMENT 10.2): page images for the AI check come only from the single-use render
service. ``remote_render`` posts to ``PHI_OCR_RENDER_URL`` (``http://ocr-render:8080``), never
to ``PHI_OCR_URL``, and returns None (``unreachable``) without it. Because that service
restarts after every request, the client waits for it to accept a connection for up to
``RENDER_READY_SECONDS``, trying every ``RENDER_POLL_SECONDS``, before it gives up.
``separate_renderer()`` tells the dashboard whether the render service is apart from the
``ocr`` service, the precondition for Tesseract agreement mode.

``PHI_OCR_ROLE`` limits what one service process serves, as defence in depth against a
misrouted call: ``render`` serves only ``/v1/render`` (``/healthz`` included in the refusal:
any HTTP request would use up its single request, so its healthcheck is a process check);
``ocr`` serves everything but ``/v1/render``. Unset, every path is served, as before. Any
other value stops the service from starting.

A ``render`` process renders once (CONT-14): the first request that passes the peer and path
checks claims it under a lock, and every later one gets ``503 {"detail": "render_used"}``
(the client waits and tries again, at the same URL, within its readiness wait). The process
then ends by one of two paths, whichever comes first, never before
``RENDER_MIN_LIFETIME_SECONDS`` after it started, so Docker's restart backoff never grows:

- uvicorn's own ``--limit-max-requests 1``. uvicorn counts every HTTP request it serves,
  including one the peer or path check refused with 403, so a refused stranger also ends the
  process and restarts ``ocr-render`` without using its render (accepted: only the dashboard
  is on that network). The lifespan then waits out the minimum lifetime, with the listener
  already closed. In the CONT-16 container rehearsal every render process ended this way
  (exit 0, 10 s minimum kept).
- otherwise, once the claimed request's response has been sent, the process sends itself
  SIGTERM for uvicorn's graceful shutdown. This is the fallback when uvicorn runs without the
  limit; it was not seen in the containers, where the limit path always came first.

A SIGTERM or SIGINT from outside still stops it at once.

Run the service with ``uvicorn --factory api.ocr_service:create_app``.
"""

import http.client
import ipaddress
import json
import logging
import math
import os
import signal
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

from . import ocr_tesseract
from . import pdf_render_poppler as poppler

URL_VARIABLE = "PHI_OCR_URL"
RENDER_URL_VARIABLE = "PHI_OCR_RENDER_URL"
ROLE_VARIABLE = "PHI_OCR_ROLE"
ROLE_OCR = "ocr"
ROLE_RENDER = "render"
ROLES = frozenset({ROLE_OCR, ROLE_RENDER})
# The render service restarts after each request; the client waits this long for it (10.2).
# Covers a render process's 10 s minimum lifetime plus its container restart (CONT-14).
RENDER_READY_SECONDS = 20
RENDER_POLL_SECONDS = 0.5
# A render process lives at least this long, so Docker's restart backoff (which doubles for a
# container that ran under 10 s) never grows; it answers RENDER_USED meanwhile.
RENDER_MIN_LIFETIME_SECONDS = 10
RENDER_USED = "render_used"
_STATUS_BODY_BYTES = 4096
PEER_VARIABLE = "PHI_OCR_ALLOWED_PEER"
DEFAULT_PEER = "dashboard"
NET_VARIABLE = "PHI_OCR_NET"
BIND_VARIABLE = "PHI_OCR_BIND_HOST"
PORT_VARIABLE = "PHI_OCR_PORT"
FORMAT = "phi-ocr/1"
TEXT_PATH = "/v1/text"
OCR_PATH = "/v1/ocr"
RENDER_PATH = "/v1/render"
PRIORITY_HEADER = "X-PHI-Priority"
INTERACTIVE = "interactive"
BACKGROUND = "background"
PRIORITIES = frozenset({INTERACTIVE, BACKGROUND})
MAX_CONCURRENT = 2
BACKGROUND_WAIT_SECONDS = 30
INTERACTIVE_WAIT_SECONDS = 60
PEER_REFRESH_SECONDS = 60
LANGUAGES = frozenset(ocr_tesseract.LANGUAGES)
TEXT_MODES = frozenset({"layout", "raw"})
TOO_LARGE = "pdf_too_large"
CONNECT_SECONDS = 2
# Read timeouts of 8.1; a job may also wait for one other job before it starts.
READ_SECONDS = {TEXT_PATH: 30, OCR_PATH: 90, RENDER_PATH: 30}
# JSON escapes and keys on top of the text or listing a response carries.
_JSON_OVERHEAD = 64 * 1024

log = logging.getLogger("phi.ocr")


class OcrServiceBusy(Exception):
    """The service had no slot for a background request; try again later."""


class Reason:
    """The second item of every ``remote_*_result`` answer; ``REASONS`` is the closed set."""

    #: The value passed every check.
    OK = "ok"
    #: Nothing answered: no valid ``PHI_OCR_URL``; the connection refused or reset again after
    #: the one retry; a connect or read timeout; any other socket error (name not found, no
    #: route). The document is fine; try again later. ``stalled(reason)`` tells the case
    #: where the service accepted the connection and then no reply came (a read timeout, or a
    #: reset after connecting, again on the retry) from a service that is simply down.
    UNREACHABLE = "unreachable"
    #: ``503`` from the service: it had no slot within its wait. Try again later.
    BUSY = "busy"
    #: ``413``, ``415`` or ``422`` from the service, or the same input checks failing in the
    #: client before anything is sent: not a PDF, over ``MAX_PDF_BYTES``, an unknown mode,
    #: language or priority, or a time budget under one second.
    REFUSED = "refused"
    #: The reply was over the client's byte cap, or its text, pages or listing over the
    #: content caps.
    OVERSIZED = "oversized"
    #: The reply was not a JSON object of this ``FORMAT``, or a field had the wrong type or an
    #: impossible page count.
    MALFORMED = "malformed"
    #: Anything else: another HTTP status (403, 404, 500 ...) or an HTTP protocol error.
    ERROR = "error"


REASONS = frozenset(
    {
        Reason.OK,
        Reason.UNREACHABLE,
        Reason.BUSY,
        Reason.REFUSED,
        Reason.OVERSIZED,
        Reason.MALFORMED,
        Reason.ERROR,
    }
)


class _Stalled(str):
    """``unreachable`` that compares equal to it but marks a connection that was accepted."""

    __slots__ = ()


_STALLED = _Stalled(Reason.UNREACHABLE)


def stalled(reason: str) -> bool:
    """True for an ``unreachable`` reason where the service accepted the connection and then
    gave no reply: a read timeout, or a reset after connecting, again on the retry.

    False for every other reason, including a service that is simply down (connection
    refused, connect timeout, name not found, no ``PHI_OCR_URL``). Such a stall can be caused
    by the document itself (a job that kills or hangs the service's worker), so a caller may
    count it against the document; a service that is down says nothing about the document.
    """
    return isinstance(reason, _Stalled)


class _InFlight:
    """Thread-safe count of the interactive client calls running in this process (C12)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0

    def value(self) -> int:
        with self._lock:
            return self._count

    @contextmanager
    def counting(self, priority: str) -> Iterator[None]:
        if priority != INTERACTIVE:
            yield
            return
        with self._lock:
            self._count += 1
        try:
            yield
        finally:
            with self._lock:
                self._count -= 1


_interactive = _InFlight()


def interactive_in_flight() -> int:
    """ASK_ME C12: interactive ``remote_*`` calls running in this process at this moment.

    Every interactive (the default priority) ``remote_text``, ``remote_ocr``,
    ``remote_ocr_reading`` and ``remote_render`` call, and their ``*_result`` variants, counts
    once from entry to return or raise. Background calls are not counted. The Ask me indexer
    waits while this is above zero.
    """
    return _interactive.value()


# --------------------------------------------------------------------------- client


def service_url(value: str | None) -> str | None:
    """`http://host[:port]` with nothing else, or None when the value is not that."""
    if not value:
        return None
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        return None
    return f"http://{parts.hostname}" + (f":{port}" if port else "")


def configured_url() -> str | None:
    return service_url(os.environ.get(URL_VARIABLE, ""))


def configured_render_url() -> str | None:
    """`PHI_OCR_RENDER_URL` as a plain service URL, or None (C1)."""
    return service_url(os.environ.get(RENDER_URL_VARIABLE, ""))


def _endpoint(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "", parts.port or 80


def separate_renderer() -> bool:
    """True when `PHI_OCR_RENDER_URL` names a render service apart from `PHI_OCR_URL`.

    The precondition for Tesseract agreement mode (C1): the AI's page images must not come
    from the process that read the page with Tesseract. A render URL equal to the `ocr` URL
    (the same host name and port) routes rendering back to `ocr`, which keeps the AI check but
    not agreement mode (OCR_AGREEMENT 14). Two names for one service cannot be told apart here.
    """
    render = configured_render_url()
    if render is None:
        return False
    ocr = configured_url()
    return ocr is None or _endpoint(render) != _endpoint(ocr)


def _connection(host: str, port: int) -> http.client.HTTPConnection:
    # http.client uses no proxy settings and follows no redirect.
    return http.client.HTTPConnection(host, port, timeout=CONNECT_SECONDS)


def _caps():
    from . import clinical_exams

    return clinical_exams


def _pdf_bytes(data: object, max_bytes: int) -> bool:
    return isinstance(data, bytes) and 0 < len(data) <= max_bytes and data.startswith(b"%PDF-")


def _whole_seconds(timeout: float) -> int:
    return math.floor(timeout) if math.isfinite(timeout) and timeout >= 1 else 0


_REFUSED_STATUSES = frozenset({413, 415, 422})


def _post(
    path: str,
    query: dict,
    data: bytes,
    seconds: int,
    limit: int,
    priority: str,
    *,
    render: bool = False,
) -> tuple[dict | None, str]:
    """POST the PDF to the configured service; ``(decoded JSON object or None, reason)``.

    With `render`, the request goes to the render service (``PHI_OCR_RENDER_URL``, C1). A
    connection that cannot be made, or a ``503 render_used`` from a process that has had its
    one request, is tried again every ``RENDER_POLL_SECONDS`` for up to
    ``RENDER_READY_SECONDS`` while that single-use service restarts, always at the same URL.
    """
    if priority not in PRIORITIES or not seconds or not _pdf_bytes(data, _caps().MAX_PDF_BYTES):
        return None, Reason.REFUSED
    base = configured_render_url() if render else configured_url()
    if base is None:
        return None, Reason.UNREACHABLE
    parts = urlsplit(base)
    status, body = 0, None
    ready_by = time.monotonic() + RENDER_READY_SECONDS if render else None
    # One retry when the connection is refused or reset: the service's worker restarts
    # after a fixed number of requests (uvicorn --limit-max-requests), briefly.
    attempt = 0
    while True:
        try:
            status, body = _exchange(parts, path, query, data, seconds, limit, priority)
        except _AfterConnect as failure:  # read timeout, reset or abort once connected
            if attempt or not isinstance(failure.error, _RESTART_ERRORS):
                return None, _STALLED
            attempt += 1
        except OSError as failure:  # refused, reset, connect timeout, name not found, no route
            if ready_by is not None and time.monotonic() + RENDER_POLL_SECONDS < ready_by:
                # The render service is restarting after its last request: wait for it.
                time.sleep(RENDER_POLL_SECONDS)
                continue
            if attempt or not isinstance(failure, _RESTART_ERRORS):
                return None, Reason.UNREACHABLE
            attempt += 1
        except (http.client.HTTPException, ValueError):
            return None, Reason.ERROR
        else:
            if ready_by is None or not (status == 503 and _render_used(body)):
                break
            if time.monotonic() + RENDER_POLL_SECONDS >= ready_by:
                return None, Reason.BUSY
            # The render process has had its single request and exits soon: wait for the next.
            time.sleep(RENDER_POLL_SECONDS)
    if status == 503:
        return None, Reason.BUSY
    if status in _REFUSED_STATUSES:
        return None, Reason.REFUSED
    if status != 200 or body is None:
        return None, Reason.ERROR
    if len(body) > limit:
        return None, Reason.OVERSIZED
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return None, Reason.MALFORMED
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        return None, Reason.MALFORMED
    return payload, Reason.OK


_RESTART_ERRORS = (ConnectionRefusedError, ConnectionResetError, BrokenPipeError)


def _render_used(body: bytes | None) -> bool:
    """Whether a 503 body is the render service's ``{"detail": "render_used"}``."""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and payload.get("detail") == RENDER_USED


class _AfterConnect(Exception):
    """A socket error after the connection was accepted; ``error`` is the original."""

    def __init__(self, error: OSError):
        super().__init__(type(error).__name__)
        self.error = error


def _read_seconds(path: str, seconds: int) -> float:
    """Read timeout of 8.1; a job may also wait for one other job before it starts."""
    return max(READ_SECONDS[path], 2 * seconds + 3)


def _exchange(
    parts, path: str, query: dict, data: bytes, seconds: int, limit: int, priority: str
) -> tuple[int, bytes | None]:
    """One request: ``(status, body)``.

    The body of a 200 is capped at limit + 1 bytes and that of a 503 at 4 KiB (to tell
    ``busy`` from ``render_used``); any other status has no body.
    """
    connection = _connection(parts.hostname, parts.port or 80)
    try:
        connection.connect()
        try:
            connection.sock.settimeout(_read_seconds(path, seconds))
            connection.request(
                "POST",
                f"{path}?{urlencode(query)}",
                body=data,
                headers={"Content-Type": "application/pdf", PRIORITY_HEADER: priority},
            )
            response = connection.getresponse()
            if response.status == 503:
                return 503, response.read(_STATUS_BODY_BYTES)
            if response.status != 200:
                return response.status, None
            return 200, response.read(limit + 1)
        except OSError as error:
            raise _AfterConnect(error) from error
    finally:
        connection.close()


def _legacy(value, reason: str, priority: str):
    """The None-returning form: a background caller still hears ``OcrServiceBusy``."""
    if reason == Reason.BUSY and priority == BACKGROUND:
        raise OcrServiceBusy
    return value


class TextLayer(NamedTuple):
    #: pdftotext text of each page, at most MAX_PAGES pages.
    pages: list[str]
    #: Pages in the document, from pdfinfo (0 when pdfinfo could not tell).
    page_count: int


def _text_result(
    data: bytes, mode: str, timeout: float | None, priority: str
) -> tuple[TextLayer | None, str]:
    caps = _caps()
    limit = caps.MAX_TEXT_BYTES
    seconds = _whole_seconds(caps.EXTRACTION_SECONDS if timeout is None else timeout)
    if mode not in TEXT_MODES:
        return None, Reason.REFUSED
    payload, reason = _post(
        TEXT_PATH,
        {"mode": mode, "seconds": seconds},
        data,
        seconds,
        limit * 6 + _JSON_OVERHEAD,
        priority,
    )
    if payload is None:
        return None, reason
    pages, count = payload.get("pages"), payload.get("page_count")
    if (
        not isinstance(pages, list)
        or not all(isinstance(page, str) for page in pages)
        or type(count) is not int
        or not 0 <= count <= poppler.MAX_REPORTED_PAGES
    ):
        return None, Reason.MALFORMED
    if (
        len(pages) > caps.MAX_PAGES
        or sum(len(page.encode("utf-8")) + 1 for page in pages) > limit + 1
    ):
        return None, Reason.OVERSIZED
    return TextLayer(pages, count), Reason.OK


def remote_text_result(
    data: bytes,
    *,
    mode: str = "layout",
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> tuple[TextLayer | None, str]:
    """``remote_text`` with its reason: ``(TextLayer, "ok")`` or ``(None, reason)``."""
    with _interactive.counting(priority):
        return _text_result(data, mode, timeout, priority)


def remote_text(
    data: bytes,
    *,
    mode: str = "layout",
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> TextLayer | None:
    """The text layer of an in-memory PDF (`layout`, or `raw` content order)."""
    layer, reason = remote_text_result(data, mode=mode, timeout=timeout, priority=priority)
    return _legacy(layer, reason, priority)


def _ocr_reading_result(
    data: bytes, language: str, timeout: float | None, priority: str
) -> tuple[ocr_tesseract.OcrReading | None, str]:
    caps = _caps()
    limit = caps.MAX_TEXT_BYTES
    seconds = _whole_seconds(caps.OCR_SECONDS if timeout is None else timeout)
    if language not in LANGUAGES:
        return None, Reason.REFUSED
    payload, reason = _post(
        OCR_PATH,
        {"language": language, "seconds": seconds},
        data,
        seconds,
        limit * 6 + _JSON_OVERHEAD,
        priority,
    )
    if payload is None:
        return None, reason
    text = payload.get("text")
    if not isinstance(text, str):
        return None, Reason.MALFORMED
    if len(text.encode("utf-8")) > limit:
        return None, Reason.OVERSIZED
    read, total = payload.get("pages_read"), payload.get("pages_total")
    pages = text.count("\f") + 1
    if (
        type(read) is not int
        or type(total) is not int
        or not 1 <= read <= min(caps.OCR_MAX_PAGES, total)
        or total > poppler.MAX_REPORTED_PAGES
        or pages != read
    ):
        return None, Reason.MALFORMED
    return ocr_tesseract.OcrReading(text, read, total), Reason.OK


def remote_ocr_reading_result(
    data: bytes,
    *,
    language: str,
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> tuple[ocr_tesseract.OcrReading | None, str]:
    """``remote_ocr_reading`` with its reason: ``(OcrReading, "ok")`` or ``(None, reason)``."""
    with _interactive.counting(priority):
        return _ocr_reading_result(data, language, timeout, priority)


def remote_ocr_reading(
    data: bytes,
    *,
    language: str,
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> ocr_tesseract.OcrReading | None:
    """Tesseract `@ocr-lines` text of an in-memory PDF with the pages read and the total.

    Only the first ``OCR_MAX_PAGES`` pages are read; ``pages_total`` above ``pages_read``
    lets the caller say that the rest of a long document was not read.
    """
    reading, reason = remote_ocr_reading_result(
        data, language=language, timeout=timeout, priority=priority
    )
    return _legacy(reading, reason, priority)


def remote_ocr_result(
    data: bytes,
    *,
    language: str,
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> tuple[str | None, str]:
    """``remote_ocr`` with its reason: ``(text, "ok")`` or ``(None, reason)``."""
    reading, reason = remote_ocr_reading_result(
        data, language=language, timeout=timeout, priority=priority
    )
    return (reading.text if reading else None), reason


def remote_ocr(
    data: bytes,
    *,
    language: str,
    timeout: float | None = None,
    priority: str = INTERACTIVE,
) -> str | None:
    """Tesseract `@ocr-lines` text of an in-memory PDF; rebuild the rows with `ocr_rows`."""
    text, reason = remote_ocr_result(data, language=language, timeout=timeout, priority=priority)
    return _legacy(text, reason, priority)


def _render_result(data: bytes, timeout: float | None, priority: str) -> tuple[str | None, str]:
    caps = _caps()
    limit = caps.RENDER_TOTAL_BYTES * 4 // 3 + 64 * 1024
    seconds = _whole_seconds(caps.RENDER_SECONDS if timeout is None else timeout)
    # Only the single-use render service draws pages for the AI check (C1).
    payload, reason = _post(
        RENDER_PATH,
        {"seconds": seconds},
        data,
        seconds,
        limit + _JSON_OVERHEAD,
        priority,
        render=True,
    )
    if payload is None:
        return None, reason
    listing = payload.get("listing")
    if not isinstance(listing, str):
        return None, Reason.MALFORMED
    if len(listing) > limit:
        return None, Reason.OVERSIZED
    return listing, Reason.OK


def remote_render_result(
    data: bytes, *, timeout: float | None = None, priority: str = INTERACTIVE
) -> tuple[str | None, str]:
    """``remote_render`` with its reason: ``(listing, "ok")`` or ``(None, reason)``."""
    with _interactive.counting(priority):
        return _render_result(data, timeout, priority)


def remote_render(
    data: bytes, *, timeout: float | None = None, priority: str = INTERACTIVE
) -> str | None:
    """Rendered pages of an in-memory PDF, in the render script's listing format.

    Drawn by the render service at ``PHI_OCR_RENDER_URL`` only; None without it (C1).
    """
    listing, reason = remote_render_result(data, timeout=timeout, priority=priority)
    return _legacy(listing, reason, priority)


# --------------------------------------------------------------------------- service jobs


def _work_root() -> Path:
    return poppler.configured_work_root() or Path(tempfile.gettempdir())


def run_on_copy(data: bytes, job):
    """Write the PDF into a fresh private directory on the tmpfs, run `job`, remove it all."""
    if not _pdf_bytes(data, _caps().MAX_PDF_BYTES):
        return None
    with poppler.work_directory(_work_root()) as work:
        path = work / "document.pdf"
        with path.open("xb") as handle:
            handle.write(data)
        return job(path, work)


def _refused(path: Path, deadline: float, *, max_pages: int, pixels) -> bool:
    """True when pdfinfo shows a page to be drawn over the pre-flight size caps of 8.1."""
    found = poppler.tools()
    if found is None:
        return False
    info = poppler.pdf_info(found[0], path, poppler.remaining(deadline), last_page=max_pages)
    return info is not None and not poppler.within_caps(info, max_pages=max_pages, pixels=pixels)


def text_job(data: bytes, *, mode: str, seconds: float) -> dict:
    """pdftotext with the caps of `clinical_exams._extract`, plus the page count."""
    caps = _caps()
    deadline = time.monotonic() + seconds

    def job(path: Path, _work: Path):
        executable = poppler.find_tool("pdftotext")
        if executable is None:
            return None
        found = poppler.tools()
        info = (
            poppler.pdf_info(found[0], path, poppler.remaining(deadline), last_page=1)
            if found
            else None
        )
        output = poppler.run_bounded(
            [
                executable,
                "-q",
                f"-{mode}",
                "-enc",
                "UTF-8",
                "-l",
                str(caps.MAX_PAGES),
                str(path),
                "-",
            ],
            poppler.remaining(deadline),
            limit=caps.MAX_TEXT_BYTES,
        )
        if output is None:
            return None
        pages = output.decode("utf-8-sig", errors="replace").split("\f")
        # pdftotext ends every page with a form feed.
        if pages and not pages[-1]:
            pages.pop()
        return pages[: caps.MAX_PAGES], info.pages if info else 0

    result = run_on_copy(data, job)
    pages, count = result if result else (None, 0)
    return {
        "format": FORMAT,
        "mode": mode,
        "page_count": count,
        "text_layer": "present" if pages and any(page.strip() for page in pages) else "absent",
        "pages": pages,
    }


def ocr_job(data: bytes, *, language: str, seconds: float) -> dict:
    caps = _caps()
    deadline = time.monotonic() + seconds

    def job(path: Path, work: Path):
        if _refused(path, deadline, max_pages=caps.OCR_MAX_PAGES, pixels=ocr_tesseract.page_pixels):
            return TOO_LARGE
        return ocr_tesseract.read_pdf(
            path,
            language=language,
            timeout=poppler.remaining(deadline),
            max_bytes=caps.MAX_PDF_BYTES,
            max_pages=caps.OCR_MAX_PAGES,
            limit=caps.MAX_TEXT_BYTES,
            work_parent=work,
        )

    reading = run_on_copy(data, job)
    if reading == TOO_LARGE:
        return {"format": FORMAT, "error": TOO_LARGE}
    return {
        "format": FORMAT,
        "engine": "tesseract",
        "text": reading.text if reading else None,
        "pages_read": reading.pages_read if reading else 0,
        "pages_total": reading.pages_total if reading else 0,
    }


def render_job(data: bytes, *, seconds: float) -> dict:
    caps = _caps()
    deadline = time.monotonic() + seconds

    def job(path: Path, work: Path):
        pixels = poppler.scaled_pixels(caps.RENDER_LONGEST_SIDE)
        if _refused(path, deadline, max_pages=caps.RENDER_MAX_PAGES, pixels=pixels):
            return TOO_LARGE
        return poppler.render_listing(
            path,
            work_parent=work,
            timeout=poppler.remaining(deadline),
            max_bytes=caps.MAX_PDF_BYTES,
            max_pages=caps.RENDER_MAX_PAGES,
            longest_side=caps.RENDER_LONGEST_SIDE,
            jpeg_above_bytes=caps.RENDER_JPEG_ABOVE_BYTES,
            max_page_bytes=caps.RENDER_PAGE_BYTES,
            max_total_bytes=caps.RENDER_TOTAL_BYTES,
        )

    listing = run_on_copy(data, job)
    if listing == TOO_LARGE:
        return {"format": FORMAT, "error": TOO_LARGE}
    return {"format": FORMAT, "listing": listing}


# --------------------------------------------------------------------------- admission


class Scheduler:
    """Two slots; interactive requests first, background work in one slot at most."""

    def __init__(self, slots: int = MAX_CONCURRENT):
        self._condition = threading.Condition()
        self.slots = slots
        self.running = 0
        self.background = 0
        self.waiting_interactive = 0

    def acquire(self, priority: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            if priority == INTERACTIVE:
                self.waiting_interactive += 1
                try:
                    if not self._wait(deadline, lambda: self.running < self.slots):
                        return False
                    self.running += 1
                    return True
                finally:
                    self.waiting_interactive -= 1
                    self._condition.notify_all()
            admitted = self._wait(
                deadline,
                lambda: (
                    self.running < self.slots
                    and self.background == 0
                    and self.waiting_interactive == 0
                ),
            )
            if admitted:
                self.running += 1
                self.background += 1
            return admitted

    def _wait(self, deadline: float, ready) -> bool:
        while not ready():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self._condition.wait(left)
        return True

    def release(self, priority: str) -> None:
        with self._condition:
            self.running -= 1
            if priority == BACKGROUND:
                self.background -= 1
            self._condition.notify_all()


def _resolve(name: str) -> frozenset[str]:
    try:
        answers = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except OSError:
        return frozenset()
    return frozenset(answer[4][0] for answer in answers)


def _network(value: str | None) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network((value or "").strip(), strict=False) if value else None
    except ValueError:
        return None


def _address(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip())) if value else None
    except ValueError:
        return None


class PeerRule:
    """Only the dashboard: its service name must resolve to exactly one address in ocr-net.

    The name is resolved again after 60 s. No subnet, no answer, several answers or an
    answer outside the subnet all admit nobody (fail closed). `/healthz` is also served to
    loopback and to the service's own bound address, for the container's health check.
    """

    def __init__(self, name: str | None, network: str | None = None, own: str | None = None):
        self.name = (name or "").strip()
        self.network = _network(network)
        self.own = _address(own)
        self._lock = threading.Lock()
        self._addresses: frozenset[str] = frozenset()
        self._checked = -math.inf

    def addresses(self) -> frozenset[str]:
        if not self.name or self.network is None:
            return frozenset()
        with self._lock:
            if time.monotonic() - self._checked >= PEER_REFRESH_SECONDS:
                self._addresses = self._lookup()
                self._checked = time.monotonic()
            return self._addresses

    def _lookup(self) -> frozenset[str]:
        answers = _resolve(self.name)
        if len(answers) != 1:
            return frozenset()
        (answer,) = answers
        address = _address(answer)
        if address is None or ipaddress.ip_address(address) not in self.network:
            return frozenset()
        return frozenset({address})

    def allows(self, host: str | None, path: str) -> bool:
        if host is None:
            return False
        if path == "/healthz" and host in {"127.0.0.1", "::1", self.own}:
            return True
        return _address(host) in self.addresses()


def healthcheck(timeout: float = 3) -> int:
    """`python -m api.ocr_service --healthcheck`: 0 when /healthz on the bound address is ok."""
    host = _address(os.environ.get(BIND_VARIABLE)) or "127.0.0.1"
    port = os.environ.get(PORT_VARIABLE, "8080").strip()
    if not port.isdigit() or not 0 < int(port) < 65536:
        return 1
    connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        payload = json.loads(response.read(4096)) if response.status == 200 else None
    except (OSError, http.client.HTTPException, ValueError):
        return 1
    finally:
        connection.close()
    return 0 if isinstance(payload, dict) and payload.get("ok") is True else 1


# --------------------------------------------------------------------------- app


def service_role() -> str | None:
    """`PHI_OCR_ROLE`: "ocr", "render", or None when unset (every path served, as before).

    Any other value is a configuration error and stops the service from starting.
    """
    value = os.environ.get(ROLE_VARIABLE, "").strip().lower()
    if not value:
        return None
    if value not in ROLES:
        raise ValueError(f"{ROLE_VARIABLE} must be one of: {', '.join(sorted(ROLES))}")
    return value


def _end_process() -> None:
    """Ask the server to stop as ``docker stop`` would: uvicorn shuts down gracefully."""
    os.kill(os.getpid(), signal.SIGTERM)


class RenderOnce:
    """The single use of one ``render`` process (C1, CONT-14).

    ``claim()`` is True for exactly one request, under a lock, however many arrive at once.
    ``finish()``, called once that request's response has been sent, ends the process when
    ``RENDER_MIN_LIFETIME_SECONDS`` have passed since it started, so Docker's restart backoff
    never grows; ``stop()`` (a SIGTERM or SIGINT, see ``watch_signals``) cancels that wait at
    once. The process ends through `end` (``_end_process`` by default, a graceful SIGTERM).
    That self-SIGTERM is the fallback: under ``--limit-max-requests 1`` uvicorn usually shuts
    down first, and ``hold()`` in the lifespan keeps the minimum lifetime for that path (the
    only one seen in the CONT-16 container rehearsal).
    """

    def __init__(self, *, clock=time.monotonic, end=None, min_lifetime: float | None = None):
        self._clock = clock
        self._started = clock()
        self._min_lifetime = RENDER_MIN_LIFETIME_SECONDS if min_lifetime is None else min_lifetime
        # Bound now, so a later change to the module function cannot reach a waiting thread.
        self._end = _end_process if end is None else end
        self._lock = threading.Lock()
        self._claimed = False
        self._ending = False
        self._stopped = threading.Event()

    def claim(self) -> bool:
        with self._lock:
            if self._claimed:
                return False
            self._claimed = True
            return True

    def remaining(self) -> float:
        """Seconds until the minimum lifetime has passed (0 once it has)."""
        return max(0.0, self._started + self._min_lifetime - self._clock())

    def stop(self) -> None:
        self._stopped.set()

    def stopped(self) -> bool:
        return self._stopped.is_set()

    def finish(self) -> threading.Thread | None:
        """Schedule the end of the process; the thread is returned the first time only."""
        with self._lock:
            if self._ending:
                return None
            self._ending = True
        thread = threading.Thread(target=self._end_after_lifetime, name="render-once", daemon=True)
        thread.start()
        return thread

    def _end_after_lifetime(self) -> None:
        if not self._stopped.wait(self.remaining()):
            self._end()

    async def hold(self) -> None:
        """Wait out the minimum lifetime unless a stop came; for a shutdown not caused here."""
        import asyncio

        while not self.stopped() and (left := self.remaining()) > 0:
            await asyncio.sleep(min(left, 0.1))

    def watch_signals(self):
        """Chain SIGTERM and SIGINT to ``stop()``; returns a function restoring the handlers.

        Under uvicorn the previous handlers are its own, which still run. Off the main thread
        (where Python cannot set handlers) nothing is changed.
        """
        previous = {}
        for number in (signal.SIGTERM, signal.SIGINT):
            try:
                previous[number] = signal.signal(number, self._chained(signal.getsignal(number)))
            except (ValueError, OSError):  # not the main thread
                break

        def restore() -> None:
            for number, handler in previous.items():
                try:
                    signal.signal(number, handler)
                except (ValueError, OSError):
                    pass

        return restore

    def _chained(self, before):
        def handler(number, frame):
            self.stop()
            if callable(before):
                before(number, frame)
            elif before == signal.SIG_DFL:
                signal.signal(number, signal.SIG_DFL)
                signal.raise_signal(number)

        return handler


class _SingleRender:
    """ASGI guard of a ``render`` process: one request renders, every later one is refused.

    It sits inside the peer and path checks, so a refused stranger or a misrouted path does
    not claim the render. uvicorn's ``--limit-max-requests 1`` still counts that refused
    request, so it ends and restarts the process all the same (accepted: only the dashboard is
    on that network). A later request gets ``503 {"detail": "render_used"}`` without
    reaching the app, after its body is read and dropped (up to the PDF cap) so the client is
    not cut off mid-send. The process is told to end once the first response has been sent.
    """

    def __init__(self, app, *, once: RenderOnce, max_body: int):
        self.app = app
        self.once = once
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self.once.claim():
            await self._refuse(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.once.finish()

    async def _refuse(self, scope, receive, send) -> None:
        from starlette.responses import JSONResponse

        read = 0
        while read <= self.max_body:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            read += len(message.get("body", b""))
            if not message.get("more_body", False):
                break
        answer = JSONResponse(
            {"detail": RENDER_USED}, status_code=503, headers={"Connection": "close"}
        )
        await answer(scope, receive, send)


def serves(role: str | None, path: str) -> bool:
    """Whether a service process of `role` answers `path` (C1, OCR_AGREEMENT 10.2)."""
    if role == ROLE_RENDER:
        return path == RENDER_PATH
    if role == ROLE_OCR:
        return path != RENDER_PATH
    return True


def create_app():
    """The internal service. It has no secrets and serves only the dashboard."""
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse

    caps = _caps()
    role = service_role()
    once = RenderOnce() if role == ROLE_RENDER else None

    @asynccontextmanager
    async def lifespan(_app):
        restore = once.watch_signals()
        try:
            yield
        finally:
            # A shutdown not started here (uvicorn --limit-max-requests, which also counts a
            # refused 403 request; the usual path in containers) still keeps the minimum
            # lifetime; a SIGTERM or SIGINT ends it at once.
            await once.hold()
            restore()

    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan if once else None
    )
    app.state.render_once = once
    if once is not None:
        # Added first, so it runs inside the peer and path check below.
        app.add_middleware(_SingleRender, once=once, max_body=caps.MAX_PDF_BYTES)
    scheduler = Scheduler()
    peers = PeerRule(
        os.environ.get(PEER_VARIABLE) or DEFAULT_PEER,
        os.environ.get(NET_VARIABLE),
        os.environ.get(BIND_VARIABLE),
    )

    @app.middleware("http")
    async def only_the_dashboard(request: Request, call_next):
        host = request.client.host if request.client else None
        if not peers.allows(host, request.url.path):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        if not serves(role, request.url.path):
            # A call routed to the wrong service (C1, defence in depth).
            return JSONResponse({"detail": "not_served"}, status_code=404)
        return await call_next(request)

    async def bounded_pdf(request: Request) -> bytes:
        limit = caps.MAX_PDF_BYTES
        declared = request.headers.get("content-length", "")
        if declared and (not declared.isdigit() or len(declared) > 20 or int(declared) > limit):
            raise HTTPException(413, "too_large")
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > limit:
                raise HTTPException(413, "too_large")
            payload.extend(chunk)
        if not payload.startswith(b"%PDF-"):
            raise HTTPException(415, "not_pdf")
        return bytes(payload)

    def budget(seconds: float, cap: float) -> float:
        if not math.isfinite(seconds) or not 0 < seconds <= cap:
            raise HTTPException(422, "seconds")
        return seconds

    def priority_of(request: Request) -> str:
        priority = request.headers.get(PRIORITY_HEADER, INTERACTIVE).strip().lower()
        if priority not in PRIORITIES:
            raise HTTPException(422, "priority")
        return priority

    async def run(request: Request, endpoint: str, priority: str, function, **options):
        wait = BACKGROUND_WAIT_SECONDS if priority == BACKGROUND else INTERACTIVE_WAIT_SECONDS
        started = time.monotonic()
        request_id = uuid.uuid4().hex[:12]
        # The slot is taken before the body is read, so queued requests hold no PDF in memory.
        if not await run_in_threadpool(scheduler.acquire, priority, wait):
            log.info("ocr %s %s %s pages=0 ms=0 outcome=busy", request_id, endpoint, priority)
            raise HTTPException(503, "busy")
        result, pages, outcome = {}, 0, "error"
        try:
            data = await bounded_pdf(request)
            result = await run_in_threadpool(function, data, **options)
            pages = result.get("pages_total") or result.get("page_count") or 0
            outcome = result.get("error") or (
                "ok" if any(result.get(key) for key in ("text", "listing", "pages")) else "empty"
            )
        finally:
            scheduler.release(priority)
            log.info(
                "ocr %s %s %s pages=%d ms=%d outcome=%s",
                request_id,
                endpoint,
                priority,
                pages,
                (time.monotonic() - started) * 1000,
                outcome,
            )
        if result.get("error") == TOO_LARGE:
            return JSONResponse(result, status_code=413)
        return result

    @app.get("/healthz")
    def health() -> dict:
        return {"ok": True, "ocr": ocr_tesseract.available(), "render": poppler.can_render()}

    @app.post(TEXT_PATH)
    async def text(request: Request, mode: str = "layout", seconds: float = 0):
        if mode not in TEXT_MODES:
            raise HTTPException(422, "mode")
        allowed = budget(seconds, caps.EXTRACTION_SECONDS)
        return await run(
            request, "text", priority_of(request), text_job, mode=mode, seconds=allowed
        )

    @app.post(OCR_PATH)
    async def ocr(request: Request, language: str = "pt-BR", seconds: float = 0):
        if language not in LANGUAGES:
            raise HTTPException(422, "language")
        allowed = budget(seconds, caps.OCR_SECONDS)
        return await run(
            request, "ocr", priority_of(request), ocr_job, language=language, seconds=allowed
        )

    @app.post(RENDER_PATH)
    async def render(request: Request, seconds: float = 0):
        allowed = budget(seconds, caps.RENDER_SECONDS)
        return await run(request, "render", priority_of(request), render_job, seconds=allowed)

    return app


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["--healthcheck"]:
        raise SystemExit(healthcheck())
    raise SystemExit("usage: python -m api.ocr_service --healthcheck")
