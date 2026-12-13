"""Tesseract OCR, the OCR service and its client, engine choice and the comparison tool.

CONT-11. Tesseract and poppler are not installed on the Windows development host, so the
children are fakes that answer as pdfinfo, pdftoppm and tesseract would. The OCR service is
exercised in-process with FastAPI's test client and fake jobs; the one real endpoint check
needs pdftotext and is skipped without it. Every PDF, name and value is synthetic.
"""

import importlib.util
import json
import random
import time
from pathlib import Path

import pytest

from api import clinical_exams, ocr_eval, ocr_tesseract
from api import pdf_render_poppler as poppler

_PDF = b"%PDF-1.4\n% synthetic fixture\n"
_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)
_GENERATOR = Path(__file__).resolve().parents[1] / "fixtures" / "ocr_synthetic" / "generate.py"


def _word(block, line, word, left, top, width, height, text, *, par=1, level=5):
    return "\t".join(
        str(value)
        for value in (level, 1, block, par, line, word, left, top, width, height, 91.5, text)
    )


def _tsv(*rows):
    return "\n".join([_HEADER, *rows]) + "\n"


# --------------------------------------------------------------------------- TSV to rows


def test_tsv_words_become_line_boxes_in_the_windows_format():
    tsv = _tsv(
        "1\t1\t0\t0\t0\t0\t0\t0\t2480\t3508\t-1\t",
        _word(1, 1, 1, 100, 200, 180, 40, "Hemoglobina"),
        _word(1, 1, 2, 900, 202, 80, 40, "14,1"),
        _word(1, 1, 3, 1100, 201, 90, 41, "g/dL"),
        _word(1, 2, 1, 100, 260, 120, 40, "Glicose"),
        _word(1, 2, 2, 230, 260, 10, 40, " "),
        _word(1, 2, 3, 250, 262, 60, 38, "92\x0c\x00"),
        "5\t1\t1\t1\t3\t1\tx\t0\t10\t10\t90\tbroken",
        "5\t1\t1\t1\t3\t1\t0\t0\t0\t10\t90\tzero-width",
        "short\trow",
    )
    lines = ocr_tesseract.tsv_lines(tsv)
    # One line per Tesseract line; wide gaps keep several spaces, as layout text does.
    assert lines[0].startswith("100 200 1190 242\tHemoglobina")
    assert "Hemoglobina" + " " * 30 + "14,1" in lines[0]
    assert lines[1] == "100 260 310 300\tGlicose  92"
    assert len(lines) == 2
    page = ocr_tesseract.page_text(tsv)
    assert page.split("\n")[0] == clinical_exams.OCR_LINES_MARKER
    # The shared row rebuilder reads it like the Windows script's output.
    rows = clinical_exams.ocr_rows(page).split("\n")
    assert rows[0].split() == ["Hemoglobina", "14,1", "g/dL"] and rows[1] == "Glicose  92"


def test_lines_in_other_blocks_on_the_same_row_are_joined_by_the_row_rebuilder():
    tsv = _tsv(
        _word(1, 1, 1, 100, 200, 200, 40, "Ferritina"),
        _word(2, 1, 1, 900, 204, 60, 40, "80"),
        _word(3, 1, 1, 1100, 198, 110, 40, "ng/mL"),
    )
    page = ocr_tesseract.page_text(tsv)
    assert len(page.split("\n")) == 4
    findings = clinical_exams.classify_exam_text(
        "Laboratory report\n" + clinical_exams.ocr_rows(page)
    )
    assert [(row["exam_key"], row["value"], row["unit"]) for row in findings["candidates"]] == [
        ("ferritin", "80", "ng/mL")
    ]


def test_pages_are_drawn_at_300_dpi_unless_that_would_be_too_large():
    assert ocr_tesseract.page_dpi((595, 842)) == 300
    assert ocr_tesseract.page_dpi((612, 1008)) == 300
    assert ocr_tesseract.page_dpi((1190, 1684)) == int(4200 * 72 / 1684)
    assert ocr_tesseract.page_dpi((14400, 14400)) == int(4200 * 72 / 14400)
    assert ocr_tesseract.page_dpi((0, 0)) is None
    assert ocr_tesseract.page_dpi(None) is None
    for size in ((595, 842), (1190, 1684), (5000, 300)):
        dpi = ocr_tesseract.page_dpi(size)
        assert max(size) * dpi / 72 <= ocr_tesseract.OCR_LONGEST_SIDE


def test_languages_are_limited_to_portuguese_and_english():
    assert ocr_tesseract.tesseract_languages("pt-BR") == "por"
    assert ocr_tesseract.tesseract_languages("en-US") == "eng"
    assert ocr_tesseract.tesseract_languages("por+eng") == "por+eng"
    for unknown in ("deu", "por+deu", "-l", "por; rm", ""):
        assert ocr_tesseract.tesseract_languages(unknown) is None


# --------------------------------------------------------------------------- reading a PDF


class _FakeTools:
    """pdfinfo, pdftoppm and tesseract as fixed-argv fakes on a fake clock."""

    def __init__(self, pages=2, sizes=None, tsv=None, fail=(), seconds=0.0, clock=None):
        self.pages = pages
        self.sizes = sizes or {number: (595, 842) for number in range(1, pages + 1)}
        self.tsv = tsv or {}
        self.fail = set(fail)
        self.seconds, self.clock = seconds, clock
        self.calls = []

    def __call__(self, arguments, timeout, *, limit, limits=None):
        self.calls.append((arguments, timeout, limit, limits))
        if self.clock is not None:
            self.clock[0] += self.seconds
            if self.seconds > timeout:
                return None
        tool = Path(arguments[0]).name
        if tool == "pdfinfo":
            lines = [f"Pages:          {self.pages}"] + [
                f"Page {number:4d} size: {width} x {height} pts"
                for number, (width, height) in self.sizes.items()
            ]
            return "\n".join(lines).encode()
        if tool == "pdftoppm":
            page = int(arguments[arguments.index("-f") + 1])
            if ("draw", page) in self.fail:
                return None
            root = Path(arguments[-1])
            root.with_name(root.name + ".png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
            return b""
        page = int(Path(arguments[1]).stem.split("-")[1])
        if ("read", page) in self.fail:
            return None
        return self.tsv.get(page, _tsv(_word(1, 1, 1, 10, 10, 50, 20, f"Page{page}"))).encode()


def _read(tmp_path, monkeypatch, tools, **options):
    monkeypatch.setattr(ocr_tesseract, "tesseract_path", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(poppler, "tools", lambda: ("/usr/bin/pdfinfo", "/usr/bin/pdftoppm"))
    monkeypatch.setattr(poppler, "run_bounded", tools)
    pdf = tmp_path / "copy.pdf"
    pdf.write_bytes(_PDF)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    settings = {
        "language": "pt-BR",
        "timeout": clinical_exams.OCR_SECONDS,
        "max_bytes": clinical_exams.MAX_PDF_BYTES,
        "max_pages": clinical_exams.OCR_MAX_PAGES,
        "limit": clinical_exams.MAX_TEXT_BYTES,
        "work_parent": work,
    } | options
    reading = ocr_tesseract.read_pdf(pdf, **settings)
    # Page images never outlive the call.
    assert list(work.iterdir()) == []
    return reading


def test_each_page_is_drawn_then_read_with_fixed_arguments_and_caps(tmp_path, monkeypatch):
    tools = _FakeTools(pages=2, sizes={1: (595, 842), 2: (1190, 1684)})
    reading = _read(tmp_path, monkeypatch, tools)
    assert reading.pages_read == 2 and reading.pages_total == 2
    pages = reading.text.split("\f")
    assert [page.split("\n")[0] for page in pages] == [ocr_tesseract.LINES_MARKER] * 2
    assert pages[1].endswith("\tPage2")
    info, draw, read, *_ = (call[0] for call in tools.calls)
    assert info == [
        "/usr/bin/pdfinfo",
        "-f",
        "1",
        "-l",
        str(clinical_exams.OCR_MAX_PAGES),
        str((tmp_path / "copy.pdf").resolve()),
    ]
    assert draw[:7] == ["/usr/bin/pdftoppm", "-q", "-f", "1", "-l", "1", "-singlefile"]
    assert draw[7:11] == ["-r", "300", "-gray", "-png"]
    assert read[0] == "/usr/bin/tesseract" and read[2] == "stdout"
    assert read[3:] == ["-l", "por", "--psm", "4", "--dpi", "300", "tsv"]
    # The A3 page is drawn at a lower resolution so its image stays within the pixel cap.
    second_draw = tools.calls[3][0]
    assert second_draw[second_draw.index("-r") + 1] == str(int(4200 * 72 / 1684))
    # Every child runs with the shared limits of section 8.1 (applied in run_bounded).
    assert {call[3] for call in tools.calls} == {None}
    assert {call[2] for call in tools.calls if call[0][0].endswith("tesseract")} == {
        ocr_tesseract.TSV_BYTES
    }


def test_a_page_that_fails_keeps_its_place_and_caps_end_the_document(tmp_path, monkeypatch):
    tools = _FakeTools(pages=4, fail={("draw", 2), ("read", 3)})
    reading = _read(tmp_path, monkeypatch, tools)
    pages = reading.text.split("\f")
    assert len(pages) == 4 and pages[1] == pages[2] == ocr_tesseract.LINES_MARKER
    assert pages[3].endswith("\tPage4")
    # A document over the page cap is read up to the cap, as the Windows script reads it,
    # and the reading keeps the full page count so the caller can say so.
    tools = _FakeTools(pages=5)
    reading = _read(tmp_path, monkeypatch, tools, max_pages=2)
    assert (reading.pages_read, reading.pages_total) == (2, 5)
    assert len(reading.text.split("\f")) == 2
    # So is one with a page over 5,000 pt a side, or a page without a known size.
    for tools in (
        _FakeTools(pages=1, sizes={1: (5001, 300)}),
        _FakeTools(pages=2, sizes={1: (595, 842)}),
    ):
        assert _read(tmp_path, monkeypatch, tools) is None
        assert len(tools.calls) == 1
    # The text cap keeps whole pages that fit.
    first = len(ocr_tesseract.page_text(_tsv(_word(1, 1, 1, 10, 10, 50, 20, "Page1"))))
    reading = _read(tmp_path, monkeypatch, _FakeTools(pages=3), limit=first + 3)
    assert reading.pages_read == 1


def test_running_out_of_time_keeps_the_pages_already_read(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(poppler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr_tesseract.time, "monotonic", lambda: clock[0])
    tools = _FakeTools(pages=8, seconds=4, clock=clock)
    reading = _read(tmp_path, monkeypatch, tools, timeout=20)
    # pdfinfo, then two tools a page at 4 s each: two pages fit in 20 s.
    assert reading.pages_read == 2 and reading.pages_total == 8
    assert all(call[1] <= 20 for call in tools.calls)
    # With no page read in time there is nothing to return.
    clock[0] = 1000.0
    assert (
        _read(tmp_path, monkeypatch, _FakeTools(pages=2, seconds=7, clock=clock), timeout=10)
        is None
    )


def test_unusable_input_or_missing_tools_read_nothing(tmp_path, monkeypatch):
    tools = _FakeTools()
    assert _read(tmp_path, monkeypatch, tools, language="deu") is None
    assert _read(tmp_path, monkeypatch, tools, page_mode=13) is None
    assert _read(tmp_path, monkeypatch, tools, max_bytes=4) is None
    assert _read(tmp_path, monkeypatch, tools, timeout=0) is None
    blank = _FakeTools(pages=1, tsv={1: _tsv()})
    assert _read(tmp_path, monkeypatch, blank) is None
    monkeypatch.setattr(poppler, "tools", lambda: None)
    pdf = tmp_path / "copy.pdf"
    assert (
        ocr_tesseract.ocr_pdf(pdf, language="pt-BR", timeout=5, max_bytes=100, max_pages=1, limit=9)
        is None
    )
    assert ocr_tesseract.available() is False


# --------------------------------------------------------------------------- comparison tool


def _generator():
    spec = importlib.util.spec_from_file_location("ocr_synthetic_generate", _GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _slow_distance(first, second):
    previous = list(range(len(second) + 1))
    for row, left in enumerate(first, 1):
        current = [row]
        for column, right in enumerate(second, 1):
            current.append(
                min(previous[column] + 1, current[-1] + 1, previous[column - 1] + (left != right))
            )
        previous = current
    return previous[-1]


def test_edit_distance_matches_the_textbook_algorithm():
    rng = random.Random(11)
    for _ in range(300):
        first = "".join(rng.choice("ab c1,") for _ in range(rng.randrange(0, 30)))
        second = "".join(rng.choice("ab c1,") for _ in range(rng.randrange(0, 30)))
        assert ocr_eval.edit_distance(first, second) == _slow_distance(first, second)
    started = time.monotonic()
    page = "Hemoglobina 14,1 g/dL 13,5 a 17,5\n" * 120
    assert ocr_eval.edit_distance(page, page.replace("4", "9")) == page.count("4")
    assert time.monotonic() - started < 5


def test_generated_truth_is_exactly_what_the_reader_finds_in_the_printed_text():
    generator = _generator()
    rng = random.Random(generator.SEED)
    for number in range(1, 61):
        report = generator.build_report(number, rng)
        findings = clinical_exams.classify_exam_text(generator.report_text(report))
        score = ocr_eval.score_document(report, findings)
        for field in ocr_eval.FIELDS:
            assert score[field].get("wrong", 0) == score[field].get("missing", 0) == 0, field
        assert score["exam"]["correct"] == len(report["rows"])
        assert report["language"] in {"pt-BR", "en-US"}
        assert 1 <= len(report["pages"]) <= 3


def test_scoring_counts_wrong_missing_and_unexpected_rows():
    truth = {
        "collection_date": "2024-03-14",
        "rows": [
            {
                "exam_key": "ferritin",
                "value": "80",
                "unit": "ng/mL",
                "reference_range": "30 - 400",
                "printed_flag": "",
            },
            {
                "exam_key": "glucose",
                "value": "92",
                "unit": "mg/dL",
                "reference_range": "70 - 99",
                "printed_flag": "",
            },
        ],
    }
    findings = {
        "report_date": "2024-03-15",
        "candidates": [
            {"exam_key": "ferritin", "value": "86", "unit": "ng/mL", "printed_flag": "H"},
            {"exam_key": "tsh", "value": "2.1", "unit": "mIU/L"},
        ],
    }
    score = ocr_eval.score_document(truth, findings)
    assert score["exam"] == {"truth": 2, "correct": 1, "missing": 1, "wrong": 1}
    assert score["value"] == {"truth": 2, "wrong": 1, "missing": 1}
    assert score["unit"] == {"truth": 2, "correct": 1, "missing": 1}
    assert score["range"] == {"truth": 2, "missing": 2}
    assert score["flag"] == {"wrong": 1}
    assert score["date"] == {"truth": 1, "wrong": 1}
    summary = ocr_eval.summarise(
        [
            {
                "kind": "lab",
                "fields": score,
                "edits": 5,
                "characters": 50,
                "pages_read": 2,
                "pages_total": 3,
                "seconds": 4.0,
            }
        ]
    )
    assert summary["wrong_value_candidates"] == 1 and summary["unexpected_rows"] == 1
    assert summary["fields"]["value"]["precision"] == 0.0
    assert summary["fields"]["exam"]["recall"] == 0.5
    assert summary["cer"] == 0.1 and summary["median_seconds_per_page"] == 2.0
    table = ocr_eval.markdown({"x": summary}).split("\n")
    assert len(table) == 3 and table[2].startswith("| x | 1 | 2/3 | 1 | 1 | 0.1 | 2.0 |")


def test_scan_pages_hold_the_image_turned_around_the_page_centre():
    generator = _generator()
    jpeg = b"\xff\xd8\xff\xe0\x00\x04xx\xff\xc0\x00\x0b\x08\x01\x2c\x00\xc8\x01\x01\x11\x00"
    assert generator.jpeg_size(jpeg) == (200, 300, 1)
    with pytest.raises(ValueError):
        generator.jpeg_size(b"\x89PNG")
    a, b, c, d, e, f = generator.rotation_matrix(1.5, 595, 842)
    centre = (a * 0.5 + c * 0.5 + e, b * 0.5 + d * 0.5 + f)
    assert centre == pytest.approx((297.5, 421.0))
    assert generator.rotation_matrix(0, 595, 842) == pytest.approx((595, 0, 0, 842, 0, 0))
    scan = generator.scan_pdf([jpeg, jpeg], rotation=0.7, rng=random.Random(1))
    assert scan.startswith(b"%PDF-1.4") and scan.rstrip().endswith(b"%%EOF")
    assert scan.count(b"/Subtype /Image") == 2 and b"/DeviceGray" in scan
    assert b"/Count 2" in scan and b"/Filter /DCTDecode" in scan


def test_corpus_paths_must_stay_inside_the_corpus(tmp_path):
    generator = _generator()
    generator.generate(tmp_path, reports=2, scans=False)
    manifest = ocr_eval.load_manifest(tmp_path)
    assert len(manifest["reports"]) == 2
    escaped = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    escaped["reports"][0]["files"]["text"] = "../outside.pdf"
    (tmp_path / "manifest.json").write_text(json.dumps(escaped), encoding="utf-8")
    with pytest.raises(ValueError):
        ocr_eval.load_manifest(tmp_path)
    with pytest.raises(ValueError):
        ocr_eval.engine_runner("tesseract:deu:4")
    assert ocr_eval.engine_runner("tesseract:report:6") is not None
    differences = ocr_eval.compare_details(
        {"text": {"a": {"digest": "1"}, "b": {"digest": "2"}}},
        {"text": {"a": {"digest": "1"}, "b": {"digest": "3"}}},
    )
    assert differences == {"text": {"documents": 2, "different": 1, "names": ["b"]}}


@pytest.mark.skipif(not clinical_exams._pdftotext_path(), reason="pdftotext unavailable")
def test_text_layer_corpus_reads_completely(tmp_path):
    _generator().generate(tmp_path, reports=4, scans=False)
    summary = ocr_eval.evaluate(tmp_path, ["text"])["summary"]["text"]
    assert summary["documents"] == 4 and summary["wrong_value_candidates"] == 0
    assert all(summary["fields"][field]["recall"] == 1.0 for field in ocr_eval.FIELDS)
    assert summary["pages_read"] == summary["pages_total"]


def test_generator_refuses_to_empty_a_folder_that_is_not_a_corpus(tmp_path, capsys):
    (tmp_path / "keep.txt").write_text("synthetic", encoding="utf-8")
    with pytest.raises(SystemExit):
        _generator().main(["--out", str(tmp_path), "--text-only", "--force"])
    assert (tmp_path / "keep.txt").exists()


def test_stress_pages_stay_within_the_pre_flight_caps():
    generator = _generator()
    rng = random.Random(1)
    for side in (1008, 5000):
        pdf = generator.dense_text_pdf(side, rng, pages=2)
        assert pdf.startswith(b"%PDF-") and b"/Count 2" in pdf
        assert b"/MediaBox [0 0 %d %d]" % (side, side) in pdf
        # OCR draws both at the 4,200 px cap, under 40 megapixels.
        size = (float(side), float(side))
        assert max(size) <= poppler.MAX_PAGE_SIDE_POINTS
        assert ocr_tesseract.page_pixels(size) <= poppler.MAX_PAGE_PIXELS
    image = generator._gray_image(4, 4, b"\xff" * 16, b"FlateDecode")
    shared = generator._shared_image_pdf(1008, image, pages=3)
    assert shared.count(b"/Im0 3 0 R") == 3 and len(shared) < 10 * 1024 * 1024
