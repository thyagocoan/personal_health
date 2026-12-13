"""OCR-AGREE-12: the agreement mode on Medical records and Blood panels in a real browser.

Opt-in: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration/test_ocr_agree12_browser.py``.
Needs Node and the Playwright package under ``src/web/node_modules`` with its Chromium
(``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel). ``PHI_TEST_BROWSER_LOG`` may name a folder
for screenshots and the driver's results.

The harness serves the real owner app (``create_app(home, config, owner=True)``) from a temporary
profile on an ephemeral loopback port, with the SQLite clinical store. Only these are replaced:

- ``clinical_exams.inspect_pdf``: returns a synthetic Tesseract review per uploaded file;
- the cross-check transport and page renderer: a fake AI model and fake page images;
- the cross-check configuration: a synthetic key in a temporary ``.env``;
- ``share_switch.LATCH``: a private "Stop all sharing" latch.

Every value is synthetic. Nothing contacts ports 3110, 8743 or 8745, OpenRouter or any other
host; requests to any other origin are aborted and recorded.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from base64 import b64encode
from pathlib import Path
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

import pytest
from fastapi import Request

CHECKOUT = Path(__file__).resolve().parents[2]
WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"
VIEWS = (320, 1280)

needs_browser = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

KEY = "sk-or-v1-" + "synthetic0" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic page image"

# ----------------------------------------------------------------------- section 6 texts

BY_HAND_REFUSAL = (
    "This row was read from a scanned page and was not saved by the two-reading check. Enter "
    "the value by hand from the report."
)
OFF_STATE = (
    "This scanned report was read on this PC. Readings of scanned pages can be wrong, so no "
    "values are offered here; they are used only to compare with an AI reading. You can run the "
    "AI check on Blood panels (it asks before sending the pages off this PC), then type any "
    "values it does not save. Run the check before typing values, so a result is not saved twice."
)
CHECK_INTRO = (
    "For a scanned report, a value is saved only when both readings give the same test, value, "
    "unit, printed range and flag, and the same collection date. Everything else is listed for "
    "you to enter by hand from the report."
)
NEITHER_SAVED = "Neither reading was saved. Type the value as printed on the report."
STRICT_MEANS = (
    "Machine-checked means two separate readings of the page gave the same test, value, unit, "
    "printed range and printed flag, and the same collection date."
)
BOTH_CAN = "Both can misread the same line, so check the original if a value matters to you."
RESULTS_NOTE = (
    "Machine-checked means two separate readings of the page gave the same value and unit, and "
    "the same collection date. Both can misread the same line, so check the original if a value "
    "matters to you."
)
BADGE = "Machine-checked: two readings agreed"
SHARING_STOPPED = (
    "Sharing is stopped on this PC, so nothing was sent. The check can run once sharing is "
    "resumed on the Ask me page or the System page."
)
SHARING_STOPPED_DURING = (
    "Sharing was stopped during the check. The pages may have reached OpenRouter once; no "
    "further attempt was made and no values were saved."
)
REVIEW_CHANGED = (
    "This report was read again while the check ran, so nothing was saved. The pages had "
    "already been sent to OpenRouter; the send is listed under Sent off this PC. Run the check "
    "again."
)
# OCR-AGREE-12 D1: rows to type by hand, counted apart from values to review.
BY_HAND_COUNT = "{} results to enter by hand from the report"
REMOVE_BY_HAND = "Its list of {} results to enter by hand is removed too."
CHECK_FIRST = (
    "If you plan to run the AI check on Blood panels, run it before typing values, so a result "
    "is not saved twice."
)
LINK_NOTE = (
    "For Ferritin, page 1 of “Synthetic scan G”. Type the name, value, unit and range as printed "
    "on that page. Your result is saved with that report, so a later AI check will not save its "
    "own reading for this test on this page."
)
NAME_REFUSAL = (
    "The test name you typed is not TSH. Type the name as printed for this row, or use Unlink "
    "from the report to save it on its own."
)
REMOVE_TYPED = (
    "This report has a result you saved from it. Remove that result under Lab results first."
)
ALREADY_ENTERED = (
    "A result for this test on that page of the report is already entered. To enter it again, "
    "remove the saved result under Lab results first."
)
ENTERED_IN_CHECK = (
    "You already saved a result for this test on this page; it is under Lab results. The check "
    "did not save its own reading, and the readings below were not saved."
)
ENTERED_DIFFERS = " If they differ from your result, check the report."
RECORDS_NOT_SAVED = (
    "These readings were not saved. If they differ from the result you saved, check the report."
)
IMPORT_SCANNED = (
    " It is a scanned report read on this PC, which found {} tests. Readings of scanned pages "
    "can be wrong, so no values are offered from them; they are used only to compare with an AI "
    "reading. Run the check before typing values, so a result is not saved twice."
)
SEND_STOPPED = "Stopped: sharing was stopped during the check"
SEND_CHANGED = "Saved nothing: the report was read again during the check"
STRICT_DETAIL_START = (
    "Machine-checked, not checked by you. Two readings of page 1 gave the same test, value, "
    "unit, printed range and printed flag, or both found none: one by OCR on this PC and one by "
    "an AI model from the page image. Both can make the same mistake, so check it against the "
    "report. Source: Synthetic scan A, page 1, collected "
)
REASONS = {
    "tsh": "The two readings did not agree on the value.",
    "glucose": "The two readings did not agree on the value.",
    "zinc": "The two readings did not agree on the unit.",
    "creatinine": "The two readings did not agree on the printed range.",
    "sodium": "The two readings did not agree on the printed range.",
    "potassium": "The two readings did not agree on the printed flag.",
    "urea": "The two readings did not agree on the printed flag.",
}

# ----------------------------------------------------------------------- synthetic reports

STRICT_TEXT = (
    "Laudo laboratorial\nData da coleta: 13/02/2011\n"
    "Ferritina 222 ng/mL  [22 a 444]\n"
    "TSH: 3,3 mUI/L\n"
    "Glicose 88 mg/dL\n"
    "Zinco: 111,0 µg/dL\n"
    "Creatinina: 1,3 mg/dL  [0,5 a 1,5]\n"
    "Sódio: 140 mEq/L  [135 a 145]\n"
    "Potássio: 5,4 mEq/L\n"
    "Ureia: 60 mg/dL\n"
    "Hemoglobina glicada: 0 %\n"
    "Ácido úrico: 13,2 mg/dL  [2,5 a 7,0]\n"
)
SODIUM_TEXT = "Laudo laboratorial\nData da coleta: 13/02/2011\nSódio: 140 mEq/L  [135 a 145]\n"


def model_row(name, value, unit="", reference=None, flag=None, page=1):
    return {
        "page": page,
        "test_name_as_printed": name,
        "value_as_printed": value,
        "unit_as_printed": unit,
        "reference_range_as_printed": reference,
        "flag_as_printed": flag,
        "collection_date_as_printed": "13/02/2011",
    }


STRICT_READING = [
    model_row("Ferritina", "222", "ng/mL", reference="22 a 444"),
    model_row("TSH", "33", "mUI/L"),
    model_row("Glicose", "5,500", "mg/dL"),
    model_row("Zinco", "111,0", "mg/dL"),
    model_row("Creatinina", "1,3", "mg/dL"),
    model_row("Sódio", "140", "mEq/L", reference="135-145"),
    model_row("Potássio", "5,4", "mEq/L", flag="H"),
    model_row("Ureia", "60", "mg/dL", flag="h"),
    model_row("Hemoglobina glicada", "0", "%"),
    model_row("Ácido úrico", "13.2", "mg/dL", reference="2,5 a 7,0", flag="H"),
]
# A value on page 2, which this PC did not read: an AI draft with the flag the model read.
PAGE_TWO_DRAFT = model_row("Vitamina B12", "350", "pg/mL", reference="200 a 900", flag="L", page=2)
READINGS = {
    "A": [*STRICT_READING, PAGE_TWO_DRAFT],
    "B": STRICT_READING,
    "D": [model_row("Sódio", "140", "mEq/L", reference="135 a 145")],
    "E": STRICT_READING,
}


def _review(text, *, read, total, strict=True):
    from api import clinical_exams

    review = {
        **clinical_exams.classify_exam_text(text),
        "method": "ocr",
        "ocr_engine": "tesseract",
        "ocr_pages_read": read,
        "ocr_pages_total": total,
    }
    if strict:
        rows = {row["exam_key"]: row for row in review["candidates"]}
        rows["glucose"]["value"] = "5500"
        rows["urea"]["printed_flag"] = "H"
        rows["uric_acid"]["printed_flag"] = "H"
    return review


def reviews():
    return {
        # Checked during set-up: page 1 of 2 read.
        "A": _review(STRICT_TEXT, read=1, total=2),
        # Not checked: the off state, 2 of 5 pages read.
        "B": _review(STRICT_TEXT, read=2, total=5),
        # Nothing read on this PC: 0 of 2 pages.
        "C": _review("Laudo laboratorial\n", read=0, total=2, strict=False),
        # One agreed row, entered by hand too: the duplicate notice.
        "D": _review(SODIUM_TEXT, read=1, total=1, strict=False),
        # Read again while its check runs: review-changed.
        "E": _review(STRICT_TEXT, read=1, total=1),
        # Imported on Blood panels by the driver: the scanned-report import message (D1).
        "F": _review(STRICT_TEXT, read=1, total=1),
        # Ferritin typed from "Enter by hand", then checked: no second result (review M1).
        "G": _review(STRICT_TEXT, read=1, total=1),
    }


def pdf(name):
    return b"%PDF-1.4\n% synthetic scan " + name.encode() + b"\n%%EOF"


# ----------------------------------------------------------------------- harness


class Fakes:
    """The replaced pieces, and their test controls."""

    def __init__(self, home):
        from api.research import share_switch

        self.home = home
        self.reviews = reviews()
        self.reading = "A"
        self.mode = "ok"
        self.requests = 0
        # A no-op persistence hook, so the harness can resume as the Ask me page would.
        self.latch = share_switch.StopLatch(persist=lambda stopped: None)
        self.ids = {}

    def inspect(self, raw, *, private_directory):
        for name, review in self.reviews.items():
            if raw == pdf(name):
                return copy.deepcopy(review)
        raise AssertionError("unexpected upload")

    def render(self, raw, *, private_directory, timeout):
        from api.clinical_exams import PageImage

        return [PageImage(1, "image/png", PNG), PageImage(2, "image/png", PNG)], 2

    def transport(self, sent):
        from api import personal_clinical
        from api.openrouter_client import Response

        self.requests += 1
        if self.mode == "stop-during":
            # "Stop all sharing" pressed after the first send, which then fails: no retry.
            self.latch.stop()
            return Response(503, b"")
        if self.mode == "review-changed":
            # The stored review is read again, as text, while the check runs.
            from api.personal_clinical import ClinicalStore

            store = ClinicalStore(self.home)
            identifier = self.ids[self.reading]
            review = copy.deepcopy(store.document(identifier)[0]["_review"])
            review["method"] = "text"
            real = personal_clinical._replaces
            personal_clinical._replaces = lambda previous, new: True
            try:
                assert store._replace_review(identifier, review) == ["refreshed"]
            finally:
                personal_clinical._replaces = real
        rows = READINGS[self.reading]
        content = json.dumps({"rows": rows})
        body = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        return Response(200, json.dumps(body).encode())

    def control(self, body):
        if "reading" in body:
            self.reading = body["reading"]
        if "mode" in body:
            self.mode = body["mode"]
        if body.get("stop"):
            self.latch.stop()
        if body.get("resume"):
            self.latch.resume()
        return self.state()

    def state(self):
        return {
            "mode": self.mode,
            "reading": self.reading,
            "requests": self.requests,
            "stopped": self.latch.stopped,
        }


def _send(base, method, path, *, data=None, headers=None):
    request = UrlRequest(base + path, method=method, data=data)
    request.add_header("Origin", base)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    with urlopen(request, timeout=30) as answer:
        return answer.status, json.loads(answer.read() or b"null")


def _json(base, method, path, body):
    data = json.dumps(body).encode()
    return _send(base, method, path, data=data, headers={"Content-Type": "application/json"})


def _upload(base, name):
    fields = {
        "category": "lab",
        "title": f"Synthetic scan {name}",
        "date": "2011-02-13",
        "filename": f"synthetic-scan-{name.lower()}.pdf",
    }
    metadata = b64encode(json.dumps(fields).encode()).decode("ascii")
    status, record = _send(
        base,
        "POST",
        "/v1/clinical/documents",
        data=pdf(name),
        headers={"Content-Type": "application/pdf", "X-Clinical-Metadata": metadata},
    )
    assert status == 201
    return record["id"]


def serve(work: Path):
    """Start the owner app with the fakes; yields ``(base, fakes)``."""
    import uvicorn
    from fastapi.responses import JSONResponse

    from api import clinical_exams, local_sync, openrouter_client
    from api.local_sync import create_app, create_profile
    from api.research import share_switch

    env_file = work / "synthetic.env"
    env_file.write_text(f"# synthetic\nOPENROUTER_API_KEY={KEY}\nOPENROUTER_MODEL=\n", "utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}
    fakes = Fakes(home)

    def refuse(*arguments, **options):
        raise AssertionError("the harness tried to reach OpenRouter")

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        for name in ("PHI_RUNTIME", "PHI_OCR_ENGINE", "PHI_OCR_URL", "PHI_OCR_RENDER_URL"):
            patch.delenv(name, raising=False)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(openrouter_client, "_https_transport", refuse)
        patch.setattr(openrouter_client, "_pause", lambda seconds: None)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        patch.setattr(share_switch, "LATCH", fakes.latch)
        patch.setattr(clinical_exams, "inspect_pdf", fakes.inspect)
        real_router = local_sync.create_clinical_router
        patch.setattr(
            local_sync,
            "create_clinical_router",
            lambda router_home, **options: real_router(
                router_home,
                env_file=env_file,
                crosscheck_transport=fakes.transport,
                render_pages=fakes.render,
                **options,
            ),
        )
        app = create_app(home, config, owner=True)

        def state():
            return JSONResponse(fakes.state())

        async def control(request: Request):
            return JSONResponse(fakes.control(await request.json()))

        app.add_api_route("/__test/state", state, methods=["GET"], include_in_schema=False)
        app.add_api_route("/__test/control", control, methods=["POST"], include_in_schema=False)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        try:
            yield f"http://127.0.0.1:{port}", fakes
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


def seed(base, fakes):
    for name in ("A", "B", "C", "D", "E", "G"):
        fakes.ids[name] = _upload(base, name)
    for name in ("A", "D"):
        fakes.reading = name
        status, result = _json(
            base, "POST", f"/v1/clinical/documents/{fakes.ids[name]}/crosscheck", {"consent": True}
        )
        assert status == 200 and result["agreement_rule"] == "scan-strict"
    # Sodium entered by hand for the same date as the machine-checked one (R5).
    status, _ = _json(
        base,
        "POST",
        "/v1/clinical/results",
        {
            "date": "2011-02-13",
            "name": "Sodium",
            "value": "141",
            "unit": "mEq/L",
            "reference_range": "135 a 145",
        },
    )
    assert status == 201
    fakes.reading = "B"


def run_node(work: Path, config: dict, name: str) -> dict:
    script = work / f"{name}-driver.mjs"
    script.write_text(DRIVER, encoding="utf-8")
    path = work / f"{name}-config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=400,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
    result = json.loads(lines[-1])
    log_dir = os.environ.get(LOG_DIR)
    if log_dir:
        (Path(log_dir) / f"{name}.json").write_text(json.dumps(result, indent=1), "utf-8")
    assert "error" not in result, (result["error"], result.get("step"), result.get("console"))
    return result


# ----------------------------------------------------------------------- the test


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_agreement_mode_on_records_and_blood_panels(tmp_path, width):
    log_dir = os.environ.get(LOG_DIR)
    for base, fakes in serve(tmp_path):
        seed(base, fakes)
        config = {
            "base": base,
            "packageJson": str(WEB_PACKAGE),
            "width": width,
            "ids": fakes.ids,
            "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
        }
        r = run_node(tmp_path, config, f"ocr-agree12-{width}")
        final = fakes.state()

    # Nothing left the harness, and no page error.
    assert r["external"] == [] and r["pageErrors"] == [] and r["console"] == []
    assert all(value <= 0 for value in r["overflow"].values()), r["overflow"]

    # Medical records, off state (B6): tests and pages, no values, nothing selectable.
    off = r["off"]
    assert OFF_STATE in off["notes"]
    assert any(
        note.startswith("Only the first 2 of 5 pages were read on this PC") for note in off["notes"]
    )
    assert off["legend"] == "Tests found on this scan"
    assert off["checkboxes"] == 0 and off["saveHidden"] is True
    assert len(off["rows"]) == 10
    assert all(row.endswith("· page 1 · enter by hand from the report.") for row in off["leads"])
    for value in ("5500", "3,3", "111,0", "13,2", "140"):
        assert value not in off["listText"], value
    assert off["entryOpen"] is True and off["entryFocused"] is True and off["entryValue"] == ""

    # D1: rows to type by hand are never counted as values to review, in the documents list or
    # the remove question; the AI draft of document A is the only value waiting for approval.
    listed = r["recordsList"]
    assert listed["B"]["flags"] == [BY_HAND_COUNT.format(10)]
    assert listed["A"]["flags"] == ["1 value to review", BY_HAND_COUNT.format(7)]
    assert REMOVE_BY_HAND.format(10) in listed["B"]["remove"]
    assert "detected value" not in listed["B"]["remove"]
    assert r["savedMessages"] == [
        "Document saved. " + BY_HAND_COUNT.format(10) + ". " + CHECK_FIRST,
        "Document saved. 1 value to review. 1 result to enter by hand from the report. "
        + CHECK_FIRST,
        # Already checked: the run-the-check-first sentence is not repeated.
        "Document saved. 1 value to review. " + BY_HAND_COUNT.format(7) + ".",
        "Document saved. 2 values to review.",
    ]

    # Medical records after the check (B5): one reason each, both readings as text.
    checked = r["checked"]
    assert CHECK_INTRO in checked["notes"] and OFF_STATE not in checked["notes"]
    assert any(note.startswith("Only page 1 of 2 was read on this PC") for note in checked["notes"])
    rows = checked["byHand"]
    assert {row["name"] for row in rows} == {
        "TSH", "Glucose", "Zinc", "Creatinine", "Sodium", "Potassium", "Urea",
    }  # fmt: skip
    names = {"TSH": "tsh", "Glucose": "glucose", "Zinc": "zinc", "Creatinine": "creatinine",
             "Sodium": "sodium", "Potassium": "potassium", "Urea": "urea"}  # fmt: skip
    for row in rows:
        assert row["reasons"] == [REASONS[names[row["name"]]]], row
        assert row["text"].count("Read on this PC by OCR, not checked: ") == 1, row
        assert row["text"].count("Read by the AI model, not checked: ") == 1, row
        assert NEITHER_SAVED in row["text"], row
        # The button's visible text, then the test name for screen readers.
        assert row["checkbox"] is False and row["button"] == f"Enter by hand · {row['name']}", row
    potassium = next(row for row in rows if row["name"] == "Potassium")
    assert (
        "Read on this PC by OCR, not checked: 5,4 mEq/L · no printed range · no printed flag"
        in (potassium["text"])
    )
    assert (
        "Read by the AI model, not checked: 5,4 mEq/L · no printed range · printed flag H"
        in (potassium["text"])
    )
    assert checked["saved"] == 3
    assert "Flag as read by AI: L" in checked["drafts"]
    # A crafted approval of a by-hand row shows the signed-off 409 text.
    assert checked["refusal"]["status"] == 409
    assert checked["refusal"]["error"] == BY_HAND_REFUSAL
    assert checked["nothingSaved"] is True
    # Nothing read on this PC: the short notice.
    assert any(note.startswith("No pages of this file were read on this PC") for note in r["none"])
    # The results list: badge, the scan-strict mark, and the static note.
    assert r["records"]["note"] == RESULTS_NOTE
    assert r["records"]["ferritinBadges"] == [BADGE, "Range and flag compared too"]

    # Blood panels: the scan-strict range and flag lines, the zero, and the duplicate notice.
    panels = r["panels"]
    assert "Range on the report, the same in both readings: 22 a 444" in panels["ferritin"]
    assert "Range and flag compared too" in panels["ferritin"] and BADGE in panels["ferritin"]
    assert "Neither reading found a range printed for this result." in panels["a1c"]
    assert panels["a1cValue"] == "0%"
    assert "Flag printed on the report: H" in panels["uricAcid"]
    assert "Printed after the range" not in panels["uricAcid"]
    assert panels["duplicate"].startswith("Two results for Sodium on ")
    assert panels["duplicate"].endswith(
        ": one entered by you, one machine-checked. Check them against the report."
    )
    assert panels["strictDetail"].startswith(STRICT_DETAIL_START)
    assert RESULTS_NOTE in panels["notes"]
    # D1 on Blood panels: no test row says a by-hand row waits "once you approve it".
    assert panels["pending"] == []
    assert panels["documents"]["B"]["meta"].endswith(" · " + BY_HAND_COUNT.format(10))
    assert "waiting for your review" not in panels["documents"]["B"]["meta"]
    assert panels["documents"]["B"]["links"] == ["Enter by hand in Medical records"]
    assert panels["documents"]["A"]["meta"].endswith(
        " · 1 value waiting for your review · " + BY_HAND_COUNT.format(7)
    )
    assert panels["documents"]["A"]["links"] == ["Review in Medical records"]

    # The check on Blood panels under the full rule (B5, the summary sentence).
    summary = r["summary"]
    assert summary["title"] == "Check finished: Synthetic scan B"
    assert STRICT_MEANS + " " + BOTH_CAN in summary["text"]
    assert CHECK_INTRO in summary["text"]
    assert summary["figures"]["Saved as machine-checked"] == "3"
    assert summary["figures"]["To enter by hand"] == "7"
    assert summary["figures"]["Pages sent"] == "2 of 2"
    assert summary["byHandRows"] == 7 and summary["neither"] == 7
    assert summary["links"] == ["See the results to enter by hand"]
    assert (
        "Read on this PC by OCR, not checked: 3,3 mUI/L · no printed range · no printed flag"
        in (summary["text"])
    )

    # Refused and stopped checks, and their send-log statuses.
    assert r["stopBefore"] == SHARING_STOPPED
    assert r["stopDuring"] == SHARING_STOPPED_DURING
    assert r["changed"] == REVIEW_CHANGED
    assert SEND_STOPPED in r["egress"] and SEND_CHANGED in r["egress"]
    # Stop before: no send. Stop during: one send, no retry. Review changed: one send.
    assert r["requests"] == {"stopBefore": 0, "stopDuring": 1, "changed": 1}
    assert final["stopped"] is False

    # Enter by hand from a by-hand row (D1, code review M1 option a): the result is saved with
    # the row's report, page and test; the row reads as entered; the count drops; a second
    # entry is refused; nothing is pre-filled.
    entry = r["entry"]
    assert entry["linkShown"] is True and entry["linkText"] == LINK_NOTE
    assert entry["focused"] == "result-name"
    assert entry["nameValue"] == entry["valueValue"] == ""
    assert entry["status"] == "Lab result saved." and entry["linkHidden"] is True
    assert entry["entered"] == [
        {"lead": "Ferritin · page 1 · saved by you (see Lab results).", "button": False}
    ]
    assert entry["stillByHand"] == 9
    assert entry["flags"] == [BY_HAND_COUNT.format(9)]
    assert entry["refusal"] == ALREADY_ENTERED
    assert entry["typedResults"] == [["ferritin", "81", "owner"]]
    assert entry["unlinked"] is True
    assert entry["removeText"] == REMOVE_TYPED
    assert entry["nameRefusal"] == NAME_REFUSAL
    assert entry["linkBefore"] is True and entry["linkAfterSwitch"] is True
    # The later check: Ferritin agrees but is left as typed; no second result.
    entered = r["entered"]
    assert entered["figures"]["Saved as machine-checked"] == "2"
    assert entered["figures"]["Already saved by you"] == "1"
    assert entered["figures"]["To enter by hand"] == "7"
    assert "Saved by you" in entered["ferritin"]
    # 81 typed against 80 read twice: the third sentence, then both readings (HS M1).
    lines = entered["ferritinLines"]
    assert lines[0] == ENTERED_IN_CHECK + ENTERED_DIFFERS
    assert lines[1].startswith("Read on this PC by OCR, not checked: 222 ng/mL")
    assert lines[2].startswith("Read by the AI model, not checked: 222 ng/mL")
    assert len(lines) == 3
    assert NEITHER_SAVED not in entered["ferritin"]
    # The same readings under the entered row in Medical records.
    (local, model, note) = entered["recordsRow"]
    assert local.startswith("Read on this PC by OCR, not checked: 222 ng/mL")
    assert model.startswith("Read by the AI model, not checked: 222 ng/mL")
    assert note == RECORDS_NOT_SAVED
    assert entered["results"] == [
        ["a1c", "0", "machine-checked"],
        ["ferritin", "81", "owner"],
        ["uric_acid", "13,2", "machine-checked"],
    ]

    # A scanned report imported on Blood panels (D1 item 6): tests found, no values offered.
    assert r["importMessage"] == "Report saved: “synthetic-scan-f”." + IMPORT_SCANNED.format(10)
    assert r["importError"] == ""
    assert r["importOther"] == [
        "Report saved: “Synthetic text report”. 2 values were read from it on this PC.",
        (
            "Report saved: “Synthetic empty report”. No values could be read from it on this PC, "
            "so a check could not save any. You can enter results in Medical records."
        ),
    ]


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const ids = config.ids
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], external: [], overflow: {}, requests: {} }
let step = "start"

const control = async (body) => {
  const response = await fetch(base.origin + "/__test/control", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error("control failed " + response.status)
  return response.json()
}

try {
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin) {
      out.external.push(url.href)
      return route.abort()
    }
    return route.continue()
  })
  const page = await context.newPage()
  page.on("console", (message) => {
    // Deliberate refusals: 409 and 403 of the checks, and the 422 of a typed name of another test.
    const deliberate = /status of 409|status of 403/.test(message.text()) ||
      (step === "enter-by-hand" && /status of 422/.test(message.text()))
    if (message.type() === "error" && !deliberate) out.console.push(step + ": " + message.text())
  })
  page.on("pageerror", (error) => out.pageErrors.push(step + ": " + String(error)))

  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    if (config.screenshots) await page.screenshot({ path: join(config.screenshots, `ocr-agree12-${config.width}-${name}.png`), fullPage: true })
  }
  const notes = () => page.evaluate(() => [...document.querySelectorAll("#review-panel p, #review-panel li")]
    .filter((node) => node.closest("#review-form") === null && node.closest("#review-exams") === null)
    .map((node) => node.textContent.trim()).filter(Boolean))
  const openReview = async (id) => {
    await page.goto(base.origin + "/records#review-" + id)
    await page.waitForFunction(() => {
      const text = document.querySelector("#review-panel")?.textContent ?? ""
      return text.length > 0 && !text.includes("Loading document review")
    })
    await page.waitForTimeout(150)
  }

  // ----- Medical records, off state: document B, not checked yet.
  step = "off"
  await openReview(ids.B)
  await page.waitForSelector("#review-candidates li.by-hand")
  out.off = await page.evaluate(() => {
    const list = document.querySelector("#review-candidates")
    return {
      legend: document.querySelector("#review-legend").textContent,
      checkboxes: document.querySelectorAll("#review-form input[type=checkbox]").length,
      saveHidden: document.querySelector("#review-save").hidden,
      rows: [...list.querySelectorAll("li.by-hand")].map((li) => li.textContent),
      leads: [...list.querySelectorAll(".by-hand-lead")].map((node) => node.textContent),
      listText: list.textContent,
    }
  })
  out.off.notes = await notes()
  // The documents list: values to review and results to enter by hand are counted apart (D1).
  const recordsRow = (id) => page.evaluate((value) => {
    const row = document.getElementById("clinical-document-" + value)
    return row ? {
      flags: [...row.querySelectorAll(":scope > p.item-flag")].map((node) => node.textContent),
      remove: document.getElementById("confirm-document-" + value + "-text")?.textContent ?? null,
    } : null
  }, id)
  await page.waitForSelector("#clinical-document-" + ids.B)
  out.recordsList = { A: await recordsRow(ids.A), B: await recordsRow(ids.B) }
  // The upload message, from upload answers shaped like the real document summary.
  out.savedMessages = await page.evaluate(() => [
    savedDocumentMessage({ pending_count: 0, by_hand_count: 10, crosscheck: null }, true),
    savedDocumentMessage({ pending_count: 1, by_hand_count: 1 }, true),
    savedDocumentMessage({ pending_count: 1, by_hand_count: 7, crosscheck: { at: "2011-02-13T00:00:00Z" } }, true),
    savedDocumentMessage({ pending_count: 2, by_hand_count: 0 }, true),
  ])
  await overflow("records-off")
  await page.click("#review-candidates li.by-hand .by-hand-entry")
  out.off.entryOpen = await page.evaluate(() => document.querySelector("#result-entry").open)
  out.off.entryFocused = await page.evaluate(() => document.activeElement?.id === "result-name")
  out.off.entryValue = await page.inputValue("#result-name")

  // ----- Medical records after the check: document A.
  step = "checked"
  await openReview(ids.A)
  await page.waitForSelector("#review-candidates li.by-hand")
  out.checked = await page.evaluate(() => {
    const rows = [...document.querySelectorAll("#review-candidates li.by-hand")].map((li) => ({
      name: li.querySelector("strong").textContent,
      reasons: [...li.querySelectorAll(".by-hand-reason")].map((node) => node.textContent),
      text: li.textContent,
      checkbox: li.querySelector("input") !== null,
      button: li.querySelector(".by-hand-entry")?.textContent.trim() ?? null,
    }))
    return {
      byHand: rows,
      saved: [...document.querySelectorAll("#review-candidates li")].filter((li) => li.textContent.includes("Already saved")).length,
      drafts: document.querySelector("#review-draft-candidates").textContent,
    }
  })
  out.checked.notes = await notes()
  await overflow("records-checked")

  // A crafted approval: the review is answered once without the by-hand marks on TSH, so the
  // page offers a checkbox; the server must still refuse it with the 409 text.
  step = "refusal"
  const reviewPath = "/v1/clinical/documents/" + ids.A + "/review"
  let crafted = false
  await page.route("**" + reviewPath, async (route) => {
    if (crafted || route.request().method() !== "GET") return route.continue()
    crafted = true
    const response = await route.fetch()
    const body = await response.json()
    for (const row of body.candidates) {
      if (row.exam_key === "tsh") {
        delete row.by_hand
        row.value = "3,3"
        row.unit = "mUI/L"
        row.date = "2011-02-13"
      }
    }
    return route.fulfill({ response, json: body })
  })
  const before = await (await fetch(base.origin + "/v1/clinical/status", { headers: { origin: base.origin } })).json()
  // A fresh document, so the review is fetched again through the route above.
  await page.goto("about:blank")
  await openReview(ids.A)
  // The TSH row only: the AI draft on page 2 has a checkbox of its own.
  const tshBox = '#review-candidates li:has(strong:text-is("TSH")) input[type=checkbox]'
  await page.waitForSelector(tshBox)
  await page.check(tshBox)
  await page.fill("#review-date", "2011-02-13")
  const answer = page.waitForResponse((response) => response.url().endsWith(reviewPath) && response.request().method() === "POST")
  await page.click("#review-save button[type=submit]")
  const refused = await answer
  out.checked.refusal = { status: refused.status(), body: await refused.text() }
  await page.waitForFunction(() => (document.querySelector("#review-error")?.textContent ?? "").length > 0, null, { timeout: 5000 }).catch(() => {})
  out.checked.refusal.error = (await page.textContent("#review-error")).trim()
  out.checked.refusal.status_line = (await page.textContent("#review-status")).trim()
  const after = await (await fetch(base.origin + "/v1/clinical/status", { headers: { origin: base.origin } })).json()
  out.checked.nothingSaved = JSON.stringify(before.results) === JSON.stringify(after.results)
  await overflow("records-refusal")
  await page.unroute("**" + reviewPath)

  // ----- Nothing read on this PC: document C.
  step = "none"
  await openReview(ids.C)
  out.none = await notes()

  // ----- The results list on Medical records.
  step = "records-results"
  out.records = await page.evaluate(() => {
    const note = document.querySelector("#results-machine-note")
    const ferritin = [...document.querySelectorAll("#results li")].find((li) => li.textContent.includes("Ferritin"))
    return {
      note: note.hidden ? null : note.textContent.trim(),
      ferritinBadges: ferritin ? [...ferritin.querySelectorAll(".result-badge .tag")].map((node) => node.textContent) : [],
    }
  })

  // ----- Blood panels.
  step = "panels"
  await page.goto(base.origin + "/panels")
  await page.waitForSelector("li.test")
  await page.waitForSelector("[data-check]")
  const rowText = (name) => page.evaluate((n) => {
    const row = [...document.querySelectorAll("li.test")].find((li) => li.querySelector(".test-name h3")?.textContent.trim() === n)
    return row ? row.textContent : ""
  }, name)
  out.panels = {
    ferritin: await rowText("Ferritin"),
    a1c: await rowText("HbA1c"),
    uricAcid: await rowText("Uric acid"),
  }
  out.panels.a1cValue = await page.evaluate(() => {
    const row = [...document.querySelectorAll("li.test")].find((li) => li.querySelector(".test-name h3")?.textContent.trim() === "HbA1c")
    return row?.querySelector(".test-value")?.textContent ?? null
  })
  out.panels.duplicate = await page.evaluate(() => document.querySelector(".duplicate-notice")?.textContent ?? "")
  out.panels.notes = await page.evaluate(() => [...document.querySelectorAll("p")].map((node) => node.textContent.trim()))
  // Saved lab reports and the per-test pending lines: by-hand rows are never values to approve.
  const panelsDocument = (id) => page.evaluate((value) => {
    const row = document.querySelector(`#documents [data-check="${value}"]`)?.closest("li")
    return row ? {
      meta: row.querySelector(".item-meta")?.textContent ?? "",
      links: [...row.querySelectorAll(":scope > a")].map((node) => node.textContent),
    } : null
  }, id)
  out.panels.documents = { A: await panelsDocument(ids.A), B: await panelsDocument(ids.B) }
  // The next-date lines show once the exam plan has loaded; pending lines come with them.
  await page.waitForSelector("li.test .plan-row-next")
  out.panels.pending = await page.evaluate(() => [...document.querySelectorAll(".plan-pending")].map((node) => ({
    test: node.closest("li.test")?.querySelector(".test-name h3")?.textContent.trim() ?? null,
    text: node.querySelector("p")?.textContent ?? "",
  })))
  // The details of Ferritin: the history with the scan-strict detail (B2).
  await page.evaluate(() => {
    const row = [...document.querySelectorAll("li.test")].find((li) => li.querySelector(".test-name h3")?.textContent.trim() === "Ferritin")
    row.querySelector(".test-toggle").click()
  })
  const ferritinDetail = '[id$="-ferritin-details"] .strict-detail'
  await page.waitForSelector(ferritinDetail)
  out.panels.strictDetail = (await page.textContent(ferritinDetail)).trim()
  await overflow("panels")

  // The check of document B under the full rule.
  step = "check"
  const summaryText = () => page.evaluate(() => document.querySelector("#check-summary-body").textContent)
  const waitSummary = async () => {
    await page.waitForFunction(() => !document.querySelector("#check-summary").hidden && document.querySelector("#progress").hidden)
  }
  await page.click(`[data-check="${ids.B}"]`)
  await page.waitForSelector("#consent:not([hidden])")
  await overflow("consent")
  await page.click("#consent-send")
  await waitSummary()
  await page.evaluate(() => { for (const node of document.querySelectorAll("#check-summary details")) node.open = true })
  out.summary = await page.evaluate(() => {
    const figures = {}
    for (const item of document.querySelectorAll("#check-summary dl.figures > div")) {
      figures[item.querySelector("dt").textContent] = item.querySelector("dd").textContent
    }
    const items = [...document.querySelectorAll("#check-summary ul.items > li")]
    return {
      title: document.querySelector("#check-summary-title").textContent,
      text: document.querySelector("#check-summary-body").textContent,
      links: [...document.querySelectorAll("#check-summary-body a")].map((node) => node.textContent),
      figures,
      byHandRows: items.filter((li) => li.textContent.includes("To enter by hand")).length,
      neither: items.filter((li) => li.textContent.includes("Neither reading was saved. Type the value as printed on the report.")).length,
    }
  })
  await overflow("check-summary")

  const requestsNow = async () => (await control({})).requests
  const checkAgain = async (id) => {
    const start = await requestsNow()
    await page.waitForFunction((value) => !document.querySelector(`[data-check="${value}"]`)?.hasAttribute("aria-disabled"), id)
    await page.click(`[data-check="${id}"]`)
    await waitSummary()
    const text = (await summaryText()).trim()
    return { text, sent: (await requestsNow()) - start }
  }

  step = "stop-before"
  await control({ stop: true })
  let result = await checkAgain(ids.B)
  out.stopBefore = result.text
  out.requests.stopBefore = result.sent
  await overflow("stop-before")
  await control({ resume: true })

  step = "stop-during"
  await control({ mode: "stop-during" })
  result = await checkAgain(ids.B)
  out.stopDuring = result.text
  out.requests.stopDuring = result.sent
  await control({ mode: "ok", resume: true })

  step = "review-changed"
  await control({ mode: "review-changed", reading: "E" })
  await page.reload()
  await page.waitForSelector(`[data-check="${ids.E}"]`)
  await page.click(`[data-check="${ids.E}"]`)
  await page.waitForSelector("#consent:not([hidden])")
  const start = await requestsNow()
  await page.click("#consent-send")
  await waitSummary()
  out.changed = (await summaryText()).trim()
  out.requests.changed = (await requestsNow()) - start
  await control({ mode: "ok" })
  await overflow("review-changed")

  step = "egress"
  await page.click("#egress-summary")
  await page.waitForFunction(() => document.querySelectorAll("#egress-details tr").length > 1)
  out.egress = await page.evaluate(() => document.querySelector("#egress-details").textContent)
  await overflow("egress")

  // A scanned report imported on Blood panels: the import message names tests, not values (D1).
  step = "import"
  await page.setInputFiles("#import-file", {
    name: "synthetic-scan-f.pdf", mimeType: "application/pdf",
    buffer: Buffer.from("%PDF-1.4\n% synthetic scan F\n%%EOF"),
  })
  await page.click("#import-submit")
  await page.waitForFunction(() => (document.querySelector("#import-status")?.textContent ?? "").startsWith("Report saved"))
  out.importMessage = (await page.textContent("#import-status")).trim()
  out.importError = (await page.textContent("#import-error")).trim()
  // The other cases keep their text.
  out.importOther = await page.evaluate(() => [
    importMessage({ title: "Synthetic text report", candidate_count: 2, by_hand_count: 0 }, true),
    importMessage({ title: "Synthetic empty report", candidate_count: 0 }, true),
  ])
  await overflow("import")

  // ----- Enter by hand from a by-hand row, linked to it (D1, code review M1): document G.
  step = "enter-by-hand"
  await page.goto("about:blank")
  await openReview(ids.G)
  await page.waitForSelector("#review-candidates li.by-hand .by-hand-entry")
  await page.click('#review-candidates li.by-hand:has(strong:text-is("Ferritin")) .by-hand-entry')
  out.entry = await page.evaluate(() => ({
    linkShown: !document.querySelector("#result-link").hidden,
    linkText: document.querySelector("#result-link-text").textContent,
    focused: document.activeElement?.id ?? null,
    nameValue: document.querySelector("#result-name").value,
    valueValue: document.querySelector("#result-value").value,
  }))
  await overflow("enter-by-hand")
  if (config.screenshots) {
    await page.locator("#result-entry").screenshot({
      path: join(config.screenshots, `ocr-agree12-${config.width}-result-link.png`),
      style: ".health-skip-link{display:none!important}",
    })
  }
  const typeFerritin = async (value) => {
    await page.fill("#result-name", "Ferritin")
    await page.fill("#result-date", "2011-02-13")
    await page.fill("#result-value", value)
    await page.fill("#result-unit", "ng/mL")
    await page.click("#result-form button[type=submit]")
  }
  await typeFerritin("81")
  await page.waitForSelector("#review-candidates li.by-hand.entered")
  await page.waitForFunction((id) => [...document.querySelectorAll("#clinical-document-" + id + " > p.item-flag")]
    .some((node) => node.textContent.startsWith("9 ")), ids.G)
  Object.assign(out.entry, await page.evaluate(() => ({
    status: document.querySelector("#result-status").textContent.trim(),
    linkHidden: document.querySelector("#result-link").hidden,
    entered: [...document.querySelectorAll("#review-candidates li.by-hand.entered")].map((li) => ({
      lead: li.querySelector(".by-hand-lead").textContent, button: li.querySelector("button") !== null,
    })),
    stillByHand: document.querySelectorAll("#review-candidates li.by-hand:not(.entered) .by-hand-entry").length,
  })))
  out.entry.flags = (await recordsRow(ids.G)).flags
  await overflow("entered")
  if (config.screenshots) {
    await page.locator("#review-candidates li.by-hand.entered").screenshot({
      path: join(config.screenshots, `ocr-agree12-${config.width}-entered-row.png`),
      style: ".health-skip-link{display:none!important}",
    })
  }
  // A crafted second entry for the same row: refused with the server's own sentence.
  await page.evaluate((id) => setByHandLink({
    document_id: id, source_page: 1, exam_key: "ferritin", name: "Ferritin", page: 1, title: "Synthetic scan G",
  }), ids.G)
  await typeFerritin("82")
  await page.waitForFunction(() => (document.querySelector("#result-error")?.textContent ?? "").length > 0)
  out.entry.refusal = (await page.textContent("#result-error")).trim()
  out.entry.typedResults = (await (await fetch(base.origin + "/v1/clinical/status", { headers: { origin: base.origin } })).json())
    .results.filter((result) => result.document_id === ids.G).map((result) => [result.exam_key, result.value, result.verification])
  await page.click("#result-link-clear")
  out.entry.unlinked = await page.evaluate(() => document.querySelector("#result-link").hidden &&
    document.activeElement?.id === "result-name")
  // The remove question of a report with a typed result (HS m1).
  out.entry.removeText = (await recordsRow(ids.G)).remove
  // A typed name of another test is refused for this row (HS M2a, CR3).
  await page.click('#review-candidates li.by-hand:has(strong:text-is("TSH")) .by-hand-entry')
  await typeFerritin("3,3")
  await page.waitForFunction(() => (document.querySelector("#result-error")?.textContent ?? "").includes("is not TSH"))
  out.entry.nameRefusal = (await page.textContent("#result-error")).trim()
  // Opening another review drops the link (CR3).
  out.entry.linkBefore = await page.evaluate(() => !document.querySelector("#result-link").hidden)
  await page.click("#clinical-document-" + ids.B + "-review")
  await page.waitForFunction(() => document.querySelector("#review-title")?.textContent.includes("Synthetic scan B"))
  out.entry.linkAfterSwitch = await page.evaluate(() => document.querySelector("#result-link").hidden)

  // The check of document G on Blood panels: Ferritin agrees but is not saved again.
  step = "check-entered"
  await control({ mode: "ok", reading: "B" })
  await page.goto(base.origin + "/panels")
  await page.waitForSelector(`[data-check="${ids.G}"]`)
  await page.click(`[data-check="${ids.G}"]`)
  await page.waitForSelector("#consent:not([hidden])")
  await page.click("#consent-send")
  await waitSummary()
  await page.evaluate(() => { for (const node of document.querySelectorAll("#check-summary details")) node.open = true })
  out.entered = await page.evaluate(() => {
    const figures = {}
    for (const item of document.querySelectorAll("#check-summary dl.figures > div")) {
      figures[item.querySelector("dt").textContent] = item.querySelector("dd").textContent
    }
    const ferritin = [...document.querySelectorAll("#check-summary ul.items > li")].find((li) => li.querySelector("strong")?.textContent === "Ferritin")
    return {
      figures,
      ferritin: ferritin ? ferritin.textContent : "",
      ferritinLines: ferritin ? [...ferritin.querySelectorAll("p.compare")].map((node) => node.textContent) : [],
    }
  })
  out.entered.results = (await (await fetch(base.origin + "/v1/clinical/status", { headers: { origin: base.origin } })).json())
    .results.filter((result) => result.document_id === ids.G).map((result) => [result.exam_key, result.value, result.verification]).sort()
  await overflow("check-entered")
  // Medical records after that check: the entered row shows both readings as text (HS M1).
  step = "records-entered"
  await page.goto("about:blank")
  await openReview(ids.G)
  await page.waitForSelector("#review-candidates li.by-hand.entered")
  out.entered.recordsRow = await page.evaluate(() => [...document.querySelectorAll("#review-candidates li.by-hand.entered .item-meta")]
    .map((node) => node.textContent))
  await overflow("records-entered")
  step = "done"
} catch (error) {
  out.error = String(error && error.stack || error)
  out.step = step
} finally {
  await browser.close()
  console.log(JSON.stringify(out))
}
"""
