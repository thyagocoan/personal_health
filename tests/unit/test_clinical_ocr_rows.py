"""Scanned reports read by OCR: printed rows rebuilt from line positions, on synthetic text only.

Every name, value, date and identifier below is invented. The pages imitate a scanned pathology
report with a "name, value, unit, range" table and a second table beside it. Windows OCR returns
such a table column by column, so names, values and ranges reach the reader on separate lines.
The OCR script now prints each line's box; `clinical_exams.ocr_rows` puts the rows back together.
"""

from api import clinical_exams

_HEIGHT = 20


def _boxes(cells, drift=0):
    """Print cells as the OCR script does: column by column, each with its box.

    `cells` are (left, top, text). Boxes of one printed row rarely share a height exactly;
    `drift` lowers each box by that many pixels for every 100 pixels to the right.
    """
    lines = [clinical_exams.OCR_LINES_MARKER]
    for left, top, text in sorted(cells):
        width = 9 * len(text)
        lowered = round(left * drift / 100)
        lines.append(f"{left} {top + lowered} {left + width} {top + lowered + _HEIGHT}\t{text}")
    return "\n".join(lines)


def _row(top, *cells):
    return [(left, top, text) for left, text in cells]


_HEADER = [
    *_row(40, (60, "SYNTHETIC, PERSON")),
    *_row(80, (60, "Name of Test:"), (260, "FULL BLOOD EXAMINATION")),
    *_row(
        120,
        (60, "Requested :"),
        (200, "13/03/2024"),
        (380, "Collected :"),
        (520, "14/03/2024"),
        (700, "Reported :"),
        (840, "15/03/2024"),
    ),
    *_row(160, (60, "FULL BLOOD EXAMINATION")),
]
# A haematology table on the left and a differential beside it, as the scanned page prints them.
_BLOOD_PAGE = [
    *_HEADER,
    *_row(200, (60, "Haemoglobin:"), (300, "151"), (380, "g/L"), (480, "(130-180)")),
    *_row(200, (700, "WHITE CELL COUNT:"), (900, "6.1"), (960, "(4.0-11.0)")),
    *_row(240, (60, "PCV:"), (300, "0.45 L/L"), (480, "(0.40-0.54)")),
    *_row(240, (700, "Lymphocytes:"), (900, "2.0"), (960, "(1.0-4.0)")),
    *_row(280, (60, "MCH:"), (300, "30"), (380, "pg"), (480, "(27-32)")),
    # A name whose value was lost must not take the value of the test printed beside it.
    *_row(300, (60, "MCHC"), (700, "Basophils:"), (900, "0.1"), (960, "(0.0-0.2)")),
    *_row(340, (60, "PLATELETS"), (300, "250"), (480, "(150-450)")),
]
_CHEMISTRY_PAGE = [
    *_HEADER[:1],
    *_row(80, (60, "Name of Test:"), (260, "GENERAL BIOCHEMISTRY")),
    *_HEADER[2:3],
    *_row(160, (480, "Ref. Range")),
    *_row(200, (60, "Urea"), (300, "5.2"), (380, "mmol/L"), (480, "(3.0-8.0)")),
    *_row(240, (60, "Creatinine"), (300, "81"), (380, "umol/L"), (480, "(60-110)")),
    # The value of this row did not survive the scan; it must not borrow a neighbour's.
    *_row(280, (60, "Total Protein"), (480, "(60-80)")),
    *_row(320, (60, "Albumin"), (300, "44"), (380, "g/L"), (480, "(35-50)")),
]
# A range is only read at the end of a row, so a row with a second table beside it keeps its
# value and unit but not its range.
_EXPECTED_BLOOD = [
    ("haemoglobin", "151", "g/L", None),
    ("haematocrit", "0.45", "L/L", None),
    ("mch", "30", "pg", "27-32"),
    ("platelets", "250", "", "150-450"),
]
_EXPECTED_CHEMISTRY = [
    ("urea", "5.2", "mmol/L", "3.0-8.0"),
    ("creatinine", "81", "umol/L", "60-110"),
    ("albumin", "44", "g/L", "35-50"),
]


def _rows(findings):
    return [
        (row["exam_key"], row["value"], row["unit"], row.get("reference_range"))
        for row in findings["candidates"]
    ]


def _column_order(cells):
    """What the previous OCR script printed: the same lines, without boxes."""
    return "\n".join(text for _, _, text in sorted(cells))


def test_column_by_column_ocr_text_reads_no_rows():
    # The defect: the previous OCR output kept names and values apart, so nothing was read.
    findings = clinical_exams.classify_exam_text(_column_order(_BLOOD_PAGE))
    assert findings["kind"] == "lab" and findings["candidates"] == []


def test_rows_are_rebuilt_from_line_positions():
    text = clinical_exams.ocr_rows(_boxes(_BLOOD_PAGE) + "\f" + _boxes(_CHEMISTRY_PAGE))
    pages = text.split("\f")
    assert len(pages) == 2
    lines = pages[0].splitlines()
    assert lines[0] == "SYNTHETIC, PERSON"
    # Each printed row comes back on one line, left to right, with its gaps kept as spaces.
    haemoglobin = next(line for line in lines if line.startswith("Haemoglobin"))
    assert haemoglobin.split() == [
        "Haemoglobin:",
        "151",
        "g/L",
        "(130-180)",
        "WHITE",
        "CELL",
        "COUNT:",
        "6.1",
        "(4.0-11.0)",
    ]
    assert "Haemoglobin:" + " " * 13 + "151" in haemoglobin
    findings = clinical_exams.classify_exam_text(text)
    assert findings["kind"] == "lab" and findings["report_date"] == "2024-03-14"
    assert _rows(findings) == _EXPECTED_BLOOD + _EXPECTED_CHEMISTRY
    # Tests beside the main table are not paired with values by guesswork.
    assert {"white_blood_cells", "lymphocytes", "basophils", "mchc", "total_protein"}.isdisjoint(
        row["exam_key"] for row in findings["candidates"]
    )


def test_boxes_of_one_row_may_sit_slightly_apart():
    # Windows OCR reports the boxes of a slanted scan already straightened, a pixel or two apart.
    text = clinical_exams.ocr_rows(_boxes(_BLOOD_PAGE, drift=1))
    assert _rows(clinical_exams.classify_exam_text(text)) == _EXPECTED_BLOOD
    # Further apart, the far parts of a row break away onto lines of their own; whatever is
    # still read keeps its own value, never a neighbour's.
    printed = {
        "haemoglobin": ("151", "g/L", "130-180"),
        "haematocrit": ("0.45", "L/L", "0.40-0.54"),
        "mch": ("30", "pg", "27-32"),
        "platelets": ("250", "", "150-450"),
        "white_blood_cells": ("6.1", "", "4.0-11.0"),
        "lymphocytes": ("2.0", "", "1.0-4.0"),
        "basophils": ("0.1", "", "0.0-0.2"),
    }
    for drift in (2, 3, 5):
        split = clinical_exams.ocr_rows(_boxes(_BLOOD_PAGE, drift=drift))
        read = _rows(clinical_exams.classify_exam_text(split))
        assert read != _EXPECTED_BLOOD, drift
        for key, value, unit, reference in read:
            assert (value, unit) == printed[key][:2] and reference in (None, printed[key][2])


def test_lines_on_different_rows_are_never_joined():
    page = _boxes([(60, 100, "Urea"), (300, 100 + _HEIGHT // 2 + 1, "5.2 mmol/L (3.0-8.0)")])
    assert clinical_exams.ocr_rows(page).splitlines() == ["Urea", "5.2 mmol/L (3.0-8.0)"]
    page = _boxes([(60, 100, "Urea"), (300, 100 + _HEIGHT // 2, "5.2 mmol/L (3.0-8.0)")])
    assert clinical_exams.ocr_rows(page).splitlines() == [
        "Urea" + " " * 20 + "5.2 mmol/L (3.0-8.0)"
    ]


def test_text_without_boxes_is_used_as_it_came():
    plain = "Laboratory report\nUrea 5.2 mmol/L (3.0-8.0)\n\fSecond page"
    assert clinical_exams.ocr_rows(plain) == plain
    assert clinical_exams.ocr_rows("") == ""
    # Malformed or empty boxes are dropped; a page with the marker and no lines is empty.
    marker = clinical_exams.OCR_LINES_MARKER
    page = f"{marker}\n10 10 5 30\tbackwards\n10 10 50 30\t   \nnot a box\n10 10 50 30\tUrea"
    assert clinical_exams.ocr_rows(page) == "Urea"
    assert clinical_exams.ocr_rows(marker) == ""
    # The marker only counts as the first line of a page.
    late = f"Laboratory report\n{marker}\n10 10 50 30\tUrea"
    assert clinical_exams.ocr_rows(late) == late


def test_ocr_boxes_are_read_through_the_pdf_path(tmp_path, monkeypatch):
    path = tmp_path / "scanned.pdf"
    path.write_bytes(b"%PDF-1.4\n% synthetic scanned fixture")
    shell = tmp_path / "powershell"
    calls = []

    def extract(arguments, timeout):
        calls.append(arguments)
        if "-Language" in arguments:
            return _boxes(_BLOOD_PAGE) + "\f" + _boxes(_CHEMISTRY_PAGE)
        return ""

    monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: str(tmp_path / "pdftotext"))
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: str(shell))
    monkeypatch.setattr(clinical_exams, "_extract", extract)
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["method"] == "ocr" and findings["kind"] == "lab"
    assert _rows(findings) == _EXPECTED_BLOOD + _EXPECTED_CHEMISTRY
    assert {row["date"] for row in findings["candidates"]} == {"2024-03-14"}
    assert findings["version"] == clinical_exams.EXTRACTOR_VERSION
    assert calls[-1][calls[-1].index("-Language") + 1] == "pt-BR"
