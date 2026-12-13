"""Engine choice and dispatch in clinical_exams (CONT-11), for the sequenced patch.

Goes with clinical_exams_dispatch.patch; suggested home tests/unit/test_ocr_dispatch.py.
Every PDF and value is synthetic; the `ocr` service is a fake connection.
"""

import json
from base64 import b64encode
from pathlib import Path

import pytest

from api import clinical_exams, ocr_service

_PDF = b"%PDF-1.4\n% synthetic fixture\n"
_PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
_OCR_PAGE = (
    f"{clinical_exams.OCR_LINES_MARKER}\n"
    "100 100 600 140\tLaboratory report\n"
    "100 200 400 240\tFerritin\n"
    "900 202 960 242\t80\n"
    "1100 199 1220 239\tng/mL"
)


_RENDER_URL = "http://ocr-render:8080"


def _engine(monkeypatch, engine=None, url=None, runtime=None, render=None):
    for name, value in (
        ("PHI_OCR_ENGINE", engine),
        ("PHI_OCR_URL", url),
        ("PHI_RUNTIME", runtime),
        ("PHI_OCR_RENDER_URL", render),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("engine", "runtime", "expected"),
    [
        # Host mode (`PHI_RUNTIME` unset or not `container`) is unchanged.
        (None, None, "windows"),
        ("", None, "windows"),
        ("windows", None, "windows"),
        ("TESSERACT", None, "tesseract"),
        ("none", None, "none"),
        ("typo", None, "none"),
        (None, "host", "windows"),
        # Container mode: OCR is off unless Tesseract is chosen explicitly (OCR-AGREE-01, F2).
        (None, "container", "none"),
        ("", "container", "none"),
        ("  ", " Container ", "none"),
        ("tesseract", "container", "tesseract"),
        (" Tesseract ", "CONTAINER", "tesseract"),
        ("none", "container", "none"),
        # Fails closed: an unknown value, and `windows` (no Windows OCR in the containers).
        ("typo", "container", "none"),
        ("windows", "container", "none"),
        ("tesseract,windows", "container", "none"),
    ],
)
def test_engine_selection_contract(monkeypatch, engine, runtime, expected):
    # The single-use render service is configured (C1); the next test covers its absence.
    _engine(monkeypatch, engine=engine, runtime=runtime, render=_RENDER_URL)
    assert clinical_exams.ocr_engine() == expected


@pytest.mark.parametrize(
    ("runtime", "url", "render", "expected"),
    [
        # Container mode: Tesseract needs a render service apart from `ocr` (C1, 3.1).
        ("container", "http://ocr:8080", _RENDER_URL, "tesseract"),
        ("container", "http://ocr:8080", None, "none"),
        ("container", "http://ocr:8080", "ftp://ocr-render", "none"),
        # Routing rendering back to `ocr` keeps the AI check but never agreement mode (14).
        ("container", "http://ocr:8080", "http://ocr:8080/", "none"),
        ("container", "http://ocr", "http://OCR:80", "none"),
        # Host mode with `PHI_OCR_URL` follows the same rule (OCR-AGREE-07 decision).
        (None, "http://ocr:8080", _RENDER_URL, "tesseract"),
        (None, "http://ocr:8080", None, "none"),
        (None, "http://ocr:8080", "http://ocr:8080", "none"),
        # The Windows host without `PHI_OCR_URL` is unchanged.
        (None, None, None, "tesseract"),
    ],
)
def test_tesseract_needs_a_separate_render_service(
    monkeypatch, caplog, runtime, url, render, expected
):
    monkeypatch.setattr(clinical_exams, "_render_missing_logged", False)
    _engine(monkeypatch, engine="tesseract", url=url, runtime=runtime, render=render)
    with caplog.at_level("WARNING", logger="api.clinical_exams"):
        assert clinical_exams.ocr_engine() == expected
        clinical_exams.ocr_engine()
    logged = [record.getMessage() for record in caplog.records]
    if expected == "none":
        # The reason code, once per process, and nothing else.
        assert logged == ["Scanned-PDF OCR is off: ocr-render-missing"]
    else:
        assert logged == []


@pytest.mark.parametrize("engine", [None, "", "windows", "typo"])
def test_host_mode_with_an_ocr_url_makes_no_ocr_candidates_by_default(monkeypatch, engine):
    """L7 on the host too: the service's Tesseract is used only when chosen explicitly."""
    _engine(monkeypatch, engine=engine, url="http://ocr:8080", render=_RENDER_URL)
    assert clinical_exams.ocr_engine() == "none"


class _Service:
    """A fake `ocr` service behind the client's connection factory."""

    def __init__(self, answers):
        self.answers, self.requests = answers, []

    def __call__(self, host, port):
        service = self

        class _Connection:
            class sock:
                @staticmethod
                def settimeout(value):
                    return None

            def connect(self):
                if "connect" in service.answers:
                    raise service.answers["connect"]

            def request(self, method, target, body=None, headers=None):
                service.requests.append((target, body))

            def getresponse(self):
                name = service.requests[-1][0].split("?")[0].rsplit("/", 1)[1]
                body = json.dumps(service.answers[name]).encode()

                class _Answer:
                    status = 200

                    @staticmethod
                    def read(size):
                        return body[:size]

                return _Answer()

            def close(self):
                return None

        return _Connection()


def _text(pages):
    return {
        "format": ocr_service.FORMAT,
        "mode": "layout",
        "page_count": len(pages),
        "text_layer": "present",
        "pages": pages,
    }


def _no_local_tools(monkeypatch):
    monkeypatch.setattr(clinical_exams, "_extract", lambda *a, **k: pytest.fail("local tool"))
    monkeypatch.setattr(clinical_exams.ocr_tesseract, "ocr_pdf", lambda *a, **k: pytest.fail("T"))
    monkeypatch.setattr(
        clinical_exams.pdf_render_poppler, "render_listing", lambda *a, **k: pytest.fail("P")
    )


def test_container_mode_reads_through_the_service_without_writing_a_file(tmp_path, monkeypatch):
    # OCR runs in container mode only when Tesseract is chosen explicitly (OCR-AGREE-01).
    _engine(
        monkeypatch,
        engine="tesseract",
        runtime="container",
        url="http://ocr:8080",
        render=_RENDER_URL,
    )
    service = _Service(
        {
            "text": _text(["Scanned page"]),
            "ocr": {
                "format": ocr_service.FORMAT,
                "text": _OCR_PAGE,
                "pages_read": 1,
                "pages_total": 3,
            },
        }
    )
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["method"] == "ocr" and findings["ocr_engine"] == "tesseract"
    # The pages read and the document's total are kept with the review (OCR_AGREEMENT 4.1, 8).
    assert (findings["ocr_pages_read"], findings["ocr_pages_total"]) == (1, 3)
    assert [(row["exam_key"], row["value"]) for row in findings["candidates"]] == [
        ("ferritin", "80")
    ]
    assert list(tmp_path.iterdir()) == []
    assert {body for _, body in service.requests} == {_PDF}
    assert [target.split("?")[0] for target, _ in service.requests] == ["/v1/text", "/v1/ocr"]

    # A lab report with a text layer is read from the text endpoint alone.
    report = "Laboratory report\nCollected: 14/03/2024\nFerritin 80 ng/mL (30 - 400)\n"
    service.answers["text"] = _text([report])
    service.requests.clear()
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["method"] == "text" and findings["report_date"] == "2024-03-14"
    assert all(target.startswith("/v1/text") for target, _ in service.requests)

    # A path is read into memory and sent the same way.
    path = tmp_path / "copy.pdf"
    path.write_bytes(_PDF)
    assert clinical_exams.inspect_pdf_path(path)["method"] == "text"


def test_an_unavailable_service_keeps_the_upload_for_entry_by_hand(tmp_path, monkeypatch):
    _no_local_tools(monkeypatch)
    for url, answers in (
        (None, {}),
        ("ftp://ocr", {}),
        ("http://ocr:8080", {"connect": ConnectionRefusedError("synthetic")}),
    ):
        _engine(monkeypatch, runtime="container", url=url)
        monkeypatch.setattr(ocr_service, "_connection", _Service(answers))
        findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
        assert findings["extraction"] == "manual" and findings["reason"] == "ocr-unavailable"
    assert list(tmp_path.iterdir()) == []


def test_container_mode_renders_through_the_service(tmp_path, monkeypatch):
    _engine(monkeypatch, runtime="container", url="http://ocr:8080", render=_RENDER_URL)
    listing = "pages 4\npage 1 png " + b64encode(_PNG).decode()
    service = _Service({"render": {"format": ocr_service.FORMAT, "listing": listing}})
    hosts = []
    monkeypatch.setattr(
        ocr_service,
        "_connection",
        lambda host, port: hosts.append((host, port)) or service(host, port),
    )
    _no_local_tools(monkeypatch)
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: pytest.fail("Windows"))
    assert clinical_exams.can_render_pdf_pages() is True
    pages, total = clinical_exams.render_pdf_pages(_PDF, private_directory=tmp_path, timeout=9)
    assert total == 4 and pages == [clinical_exams.PageImage(1, "image/png", _PNG)]
    assert service.requests == [("/v1/render?seconds=9", _PDF)]
    # Only the single-use render service draws the pages (C1).
    assert hosts == [("ocr-render", 8080)]
    assert list(tmp_path.iterdir()) == []
    # An invalid listing gives no pages, exactly as an invalid script output does.
    service.answers["render"] = {"format": ocr_service.FORMAT, "listing": "pages 1"}
    assert clinical_exams.render_pdf_pages(_PDF, private_directory=tmp_path) is None
    _engine(monkeypatch, runtime="container")
    assert clinical_exams.can_render_pdf_pages() is False
    # Without `PHI_OCR_RENDER_URL` nothing is rendered, even with the `ocr` service there: the
    # cross-check fails with "render-failed" and sends nothing (OCR_AGREEMENT 14).
    _engine(monkeypatch, runtime="container", url="http://ocr:8080")
    service.requests.clear()
    assert clinical_exams.can_render_pdf_pages() is False
    assert clinical_exams.render_pdf_pages(_PDF, private_directory=tmp_path) is None
    assert service.requests == []


def test_local_tesseract_on_a_linux_host_outside_the_containers(tmp_path, monkeypatch):
    _engine(monkeypatch, engine="tesseract")
    path = tmp_path / "scan.pdf"
    path.write_bytes(_PDF)
    calls = []
    monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: "pdftotext")
    monkeypatch.setattr(clinical_exams, "_extract", lambda arguments, timeout: "")
    monkeypatch.setattr(clinical_exams.ocr_tesseract, "available", lambda: True)
    monkeypatch.setattr(
        clinical_exams.ocr_tesseract,
        "ocr_pdf",
        lambda pdf, **options: calls.append((pdf, options)) or _OCR_PAGE,
    )
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["ocr_engine"] == "tesseract" and calls[0][0] == path.resolve()
    assert calls[0][1] == {
        "language": "pt-BR",
        "timeout": clinical_exams.OCR_SECONDS,
        "max_bytes": clinical_exams.MAX_PDF_BYTES,
        "max_pages": clinical_exams.OCR_MAX_PAGES,
        "limit": clinical_exams.MAX_TEXT_BYTES,
    }
    monkeypatch.setattr(clinical_exams.ocr_tesseract, "available", lambda: False)
    assert clinical_exams.inspect_pdf_path(path)["extraction"] == "manual"

    seen = []

    def render(pdf, **options):
        seen.append((Path(pdf).name, options["max_pages"]))
        return "pages 2\npage 1 png " + b64encode(_PNG).decode()

    monkeypatch.setattr(clinical_exams.pdf_render_poppler, "can_render", lambda: True)
    monkeypatch.setattr(clinical_exams.pdf_render_poppler, "render_listing", render)
    _, total = clinical_exams.render_pdf_pages(_PDF, private_directory=tmp_path)
    assert total == 2 and seen[0][0].startswith(clinical_exams.TRANSIENT_PREFIX)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["scan.pdf"]


def test_windows_ocr_keeps_its_arguments_and_records_its_engine(tmp_path, monkeypatch):
    _engine(monkeypatch)
    path = tmp_path / "scan.pdf"
    path.write_bytes(_PDF)
    seen = []

    def extract(arguments, timeout):
        seen.append(arguments)
        return _OCR_PAGE if "-Language" in arguments else ""

    monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: "pdftotext")
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: "powershell")
    monkeypatch.setattr(clinical_exams, "_extract", extract)
    # The container image does not ship the Windows scripts.
    script = tmp_path / "ocr_windows_pdf.ps1"
    script.write_text("# synthetic", encoding="utf-8")
    monkeypatch.setattr(clinical_exams, "OCR_SCRIPT", script)
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["ocr_engine"] == "windows"
    assert seen[-1][-8:] == [
        "-MaxBytes",
        str(clinical_exams.MAX_PDF_BYTES),
        "-MaxPages",
        str(clinical_exams.OCR_MAX_PAGES),
        "-Path",
        str(path.resolve()),
        "-Language",
        "pt-BR",
    ]
    _engine(monkeypatch, engine="none")
    assert clinical_exams.inspect_pdf_path(path)["extraction"] == "manual"
    assert clinical_exams._renderer() == "windows"


_REPORT = "Laboratory report\nCollected: 14/03/2024\nFerritin 80 ng/mL (30 - 400)\n"


def _no_ocr_service(*, text_pages):
    """A fake `ocr` service whose `/v1/ocr` answer would give a candidate if it were asked."""
    listing = "pages 3\npage 1 png " + b64encode(_PNG).decode()
    return _Service(
        {
            "text": _text(text_pages),
            "ocr": {
                "format": ocr_service.FORMAT,
                "text": _OCR_PAGE,
                "pages_read": 1,
                "pages_total": 1,
            },
            "render": {"format": ocr_service.FORMAT, "listing": listing},
        }
    )


@pytest.mark.parametrize("engine", [None, "none", "typo", "windows"])
def test_container_mode_without_tesseract_makes_no_ocr_candidates(tmp_path, monkeypatch, engine):
    """OCR-AGREE-01: the default, `none` and any other value never call `/v1/ocr`."""
    _engine(
        monkeypatch, engine=engine, runtime="container", url="http://ocr:8080", render=_RENDER_URL
    )
    service = _no_ocr_service(text_pages=["Scanned page"])
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: pytest.fail("Windows"))

    # A scanned PDF: the text layer is still asked for, OCR is not; nothing is pre-filled.
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["candidates"] == [] and findings["method"] != "ocr"
    assert "ocr_engine" not in findings
    assert [target.split("?")[0] for target, _ in service.requests] == ["/v1/text"]

    # Rendering for the ADR-014 AI check still goes to the service.
    service.requests.clear()
    assert clinical_exams.can_render_pdf_pages() is True
    pages, total = clinical_exams.render_pdf_pages(_PDF, private_directory=tmp_path, timeout=9)
    assert total == 3 and pages == [clinical_exams.PageImage(1, "image/png", _PNG)]
    assert service.requests == [("/v1/render?seconds=9", _PDF)]
    assert list(tmp_path.iterdir()) == []


def test_container_mode_without_tesseract_still_reads_a_text_layer(tmp_path, monkeypatch):
    _engine(monkeypatch, runtime="container", url="http://ocr:8080")
    service = _no_ocr_service(text_pages=[_REPORT])
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["method"] == "text" and findings["report_date"] == "2024-03-14"
    assert [(row["exam_key"], row["value"]) for row in findings["candidates"]] == [
        ("ferritin", "80")
    ]
    assert all(target.startswith("/v1/text") for target, _ in service.requests)
    assert list(tmp_path.iterdir()) == []


def test_host_mode_with_an_ocr_url_reads_ocr_only_when_chosen(tmp_path, monkeypatch):
    """Changed deliberately (OCR-AGREE-07): `PHI_OCR_URL` on the host used to ask `/v1/ocr`
    by default. It now follows the container rule: Tesseract only when chosen explicitly and
    with a separate render service (L7, C1)."""
    _engine(monkeypatch, url="http://ocr:8080")
    service = _no_ocr_service(text_pages=["Scanned page"])
    monkeypatch.setattr(ocr_service, "_connection", service)
    _no_local_tools(monkeypatch)
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["candidates"] == [] and "ocr_engine" not in findings
    assert [target.split("?")[0] for target, _ in service.requests] == ["/v1/text"]
    _engine(monkeypatch, engine="tesseract", url="http://ocr:8080", render=_RENDER_URL)
    service.requests.clear()
    findings = clinical_exams.inspect_pdf(_PDF, private_directory=tmp_path)
    assert findings["method"] == "ocr" and findings["ocr_engine"] == "tesseract"
    assert [target.split("?")[0] for target, _ in service.requests] == ["/v1/text", "/v1/ocr"]
