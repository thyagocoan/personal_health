"""Synthetic lab-report corpus for the OCR comparison (CONT-11 and CONT-12).

Every name, value and date is invented by a seeded generator. Each report is written as a
PDF with a text layer and then turned into image-only "scans": the pages are rasterised with
poppler's ``pdftoppm`` to greyscale JPEG at 200 and 300 dpi, and each JPEG is placed on a new
page rotated by 0, 0.7 or 1.5 degrees with mild speckle noise drawn over it. No real report,
image or person is used.

The ground truth (``manifest.json``) comes from the generator itself: the printed lines of
every page and the rows each report printed, and the SHA-256 of every scan PDF as written
(version 3). The scan PDF around its page images is deterministic: `is_scan` rebuilds it from
the images it holds and the replayed speckle noise, so ``api.ocr_eval_recorder`` can refuse a
scan file that this generator did not write (security review L-1). Only the Python standard library and
``pdftoppm`` are needed, so the script runs inside the ``phi-web`` image::

    python generate.py --out /corpus            # 60 reports, 6 scans each
    python generate.py --out /corpus --footnotes # plus a 7th scan with footnote markers
    python generate.py --out /corpus --text-only # text-layer PDFs and the manifest only
    python generate.py --out /stress --stress     # worst-case PDFs for the memory limit

``--stress`` writes five 16-page PDFs at the pre-flight caps of CONTAINER_PLATFORM.md 8.1
(16 pages, sides up to 5,000 pt) for measuring the child address-space limit: dense small text
on 1,008 pt and 5,000 pt square pages (OCR draws both at the 4,200 px cap), one 600 dpi text
scan shared by every page, a 20,000 x 20,000 px Flate image that inflates to 400 MB, and
incompressible noise. They have no ground truth.

The text-layer PDFs and the manifest are pure Python. ``api.ocr_eval`` reads the corpus.
"""

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from datetime import date, timedelta
from pathlib import Path

FORMAT = "phi-ocr-synthetic/1"
# 2 adds the footnote variant (OCR-AGREE-09); the six scans of version 1 are unchanged.
# 3 records each scan's SHA-256 in the manifest (security review L-1); no file changes.
GENERATOR_VERSION = 3
SEED = 20261212
REPORTS = 60
DPIS = (200, 300)
ROTATIONS = (0.0, 0.7, 1.5)
JPEG_QUALITY = 60
SPECKS = 350
PAGE_WIDTH, PAGE_HEIGHT = 595, 842  # A4 in points
FONT_SIZE = 10
LINE_STEP = 16
TOP = 790
BOTTOM = 70
COLUMNS = (56, 250, 310, 390, 500)  # name, value, unit, range, flag
# Superscript footnote markers (WinAnsi has these three); never part of a value (H1).
FOOTNOTE_MARKERS = ("\u00b9", "\u00b2", "\u00b3")
FOOTNOTE_DPI = 300
FOOTNOTE_ROTATION = 0.0
FOOTNOTE_SUFFIX = "-fn"
PDFTOPPM_SECONDS = 60

# key, Portuguese name, English name, Portuguese unit, English unit, low, high, decimals,
# then the printed reference: ("between", lower, upper), ("below", limit) or ("above", limit).
CATALOGUE = (
    (
        "haemoglobin",
        "Hemoglobina",
        "Haemoglobin",
        "g/dL",
        "g/dL",
        10.5,
        18.5,
        1,
        ("between", 13.5, 17.5),
    ),
    ("glucose", "Glicose", "Glucose", "mg/dL", "mg/dL", 65, 140, 0, ("between", 70, 99)),
    (
        "creatinine",
        "Creatinina",
        "Creatinine",
        "mg/dL",
        "mg/dL",
        0.5,
        1.6,
        2,
        ("between", 0.7, 1.3),
    ),
    ("urea", "Ureia", "Urea", "mg/dL", "mg/dL", 12, 60, 0, ("between", 15, 45)),
    ("sodium", "Sódio", "Sodium", "mmol/L", "mmol/L", 130, 150, 0, ("between", 135, 145)),
    ("potassium", "Potássio", "Potassium", "mmol/L", "mmol/L", 3.2, 5.6, 1, ("between", 3.5, 5.1)),
    ("ferritin", "Ferritina", "Ferritin", "ng/mL", "ng/mL", 15, 450, 0, ("between", 30, 400)),
    ("tsh", "TSH", "TSH", "mUI/L", "mIU/L", 0.3, 5.5, 2, ("between", 0.45, 4.5)),
    ("free_t4", "T4 livre", "Free T4", "ng/dL", "ng/dL", 0.7, 1.9, 2, ("between", 0.89, 1.76)),
    (
        "total_cholesterol",
        "Colesterol total",
        "Total cholesterol",
        "mg/dL",
        "mg/dL",
        140,
        260,
        0,
        ("below", 190),
    ),
    ("hdl", "Colesterol HDL", "HDL cholesterol", "mg/dL", "mg/dL", 30, 80, 0, ("above", 40)),
    ("ldl", "Colesterol LDL", "LDL cholesterol", "mg/dL", "mg/dL", 60, 190, 0, ("below", 130)),
    (
        "triglycerides",
        "Triglicerídeos",
        "Triglycerides",
        "mg/dL",
        "mg/dL",
        50,
        260,
        0,
        ("below", 150),
    ),
    ("alt", "ALT", "ALT", "U/L", "U/L", 8, 70, 0, ("below", 41)),
    ("ast", "AST", "AST", "U/L", "U/L", 8, 60, 0, ("below", 40)),
    ("albumin", "Albumina", "Albumin", "g/dL", "g/dL", 3.2, 5.3, 1, ("between", 3.5, 5.2)),
    ("uric_acid", "Ácido úrico", "Uric acid", "mg/dL", "mg/dL", 2.5, 8.5, 1, ("between", 3.4, 7.0)),
    ("magnesium", "Magnésio", "Magnesium", "mg/dL", "mg/dL", 1.5, 2.8, 1, ("between", 1.6, 2.6)),
    ("b12", "Vitamina B12", "Vitamin B12", "pg/mL", "pg/mL", 150, 900, 0, ("between", 197, 771)),
    ("a1c", "Hemoglobina glicada", "HbA1c", "%", "%", 4.6, 7.2, 1, ("below", 5.7)),
)

_TEXT = {
    "pt-BR": {
        "lab": "Laboratório Sintético de Análises Clínicas",
        "patient": "Paciente: PESSOA SINTÉTICA {number:03d}",
        "date": "Data da coleta: {date}",
        "title": "Resultado de exames",
        "header": ("Exame", "Resultado", "Unidade", "Valores de referência", ""),
        "section": "BIOQUÍMICA",
        "page": "Página {page} de {pages}",
    },
    "en-US": {
        "lab": "Synthetic Pathology Laboratory",
        "patient": "Patient: SYNTHETIC PERSON {number:03d}",
        "date": "Collected: {date}",
        "title": "Laboratory report",
        "header": ("Test", "Result", "Units", "Reference range", ""),
        "section": "BIOCHEMISTRY",
        "page": "Page {page} of {pages}",
    },
}


def _number(value: float, decimals: int, language: str) -> str:
    text = f"{value:.{decimals}f}"
    return text.replace(".", ",") if language == "pt-BR" else text


def _reference(reference: tuple, decimals: int, language: str) -> str:
    kind, *limits = reference
    printed = [_number(limit, decimals, language) for limit in limits]
    if kind == "between":
        joiner = " a " if language == "pt-BR" else " - "
        return printed[0] + joiner + printed[1]
    return ("< " if kind == "below" else "> ") + printed[0]


def _flag(value: float, reference: tuple) -> str:
    kind, *limits = reference
    if kind == "between":
        return "L" if value < limits[0] else "H" if value > limits[1] else ""
    if kind == "below":
        return "H" if value >= limits[0] else ""
    return "L" if value <= limits[0] else ""


def build_report(number: int, rng: random.Random) -> dict:
    """One synthetic report: its printed pages (cells per line) and the rows it printed."""
    language = "pt-BR" if number % 2 else "en-US"
    words = _TEXT[language]
    collected = date(2023, 1, 1) + timedelta(days=rng.randrange(0, 700))
    # Days 13 to 28 keep day/month order unambiguous for both languages.
    collected = collected.replace(day=rng.randrange(13, 29))
    page_count = rng.choice((1, 1, 2, 2, 3))
    entries = rng.sample(CATALOGUE, min(len(CATALOGUE), rng.randrange(6, 8) * page_count))
    rows, pages = [], []
    per_page = math.ceil(len(entries) / page_count)
    for page in range(1, page_count + 1):
        lines = [
            (words["lab"],),
            (words["patient"].format(number=number),),
            (words["date"].format(date=collected.strftime("%d/%m/%Y")),),
            (words["title"],),
            words["header"],
            (words["section"],),
        ]
        for entry in entries[(page - 1) * per_page : page * per_page]:
            key, pt_name, en_name, pt_unit, en_unit, low, high, decimals, reference = entry
            value = round(rng.uniform(low, high), decimals)
            unit = pt_unit if language == "pt-BR" else en_unit
            printed = {
                "exam_key": key,
                "value": _number(value, decimals, language),
                "unit": unit,
                "reference_range": _reference(reference, decimals, language),
                "printed_flag": _flag(value, reference),
                "page": page,
            }
            rows.append(printed)
            name = pt_name if language == "pt-BR" else en_name
            lines.append(
                (name, printed["value"], unit, printed["reference_range"], printed["printed_flag"])
            )
        lines.append((words["page"].format(page=page, pages=page_count),))
        pages.append([list(line) for line in lines])
    return {
        "id": f"r{number:03d}",
        "language": language,
        "collection_date": collected.isoformat(),
        "pages": pages,
        "rows": rows,
    }


def page_text(cells: list[list[str]]) -> str:
    """The printed lines of a page as plain text, one line per printed line."""
    return "\n".join(" ".join(cell for cell in line if cell) for line in cells)


def report_text(report: dict) -> str:
    return "\f".join(page_text(page) for page in report["pages"])


# --------------------------------------------------------------------------- footnote variant

_LEGEND = {
    "pt-BR": "{marker} Método: ensaio sintético",
    "en-US": "{marker} Method: synthetic assay",
}
_DATA_LINES_FROM = 6  # lab, patient, date, title, header, section; then one line per row


def footnote_variant(report: dict, seed: int = SEED) -> tuple[list[list[list[str]]], list[dict]]:
    """The report's pages with superscript footnote markers after some values and ranges.

    The marker is a separate character after the printed text ("0,9¹"), and each page that
    uses one prints its legend line above the page number. The truth rows are unchanged: the
    value without the marker (OCR_AGREEMENT 11.4 item 2, security review H1). The choice of
    rows has its own seeded stream, so the six other scans of the corpus stay byte-identical.
    """
    rng = random.Random(f"{seed}:footnotes:{report['id']}")  # noqa: S311, RUF100 - synthetic
    pages = [[list(line) for line in page] for page in report["pages"]]
    marks = []
    by_page: dict[int, list[dict]] = {}
    for row in report["rows"]:
        by_page.setdefault(row["page"], []).append(row)
    for page_number, rows in by_page.items():
        cells = pages[page_number - 1]
        used = []
        for index, row in enumerate(rows):
            if rng.random() >= 0.5:
                continue
            marker = rng.choice(FOOTNOTE_MARKERS)
            fields = rng.choice((("value",), ("reference_range",), ("value", "reference_range")))
            line = cells[_DATA_LINES_FROM + index]
            for field in fields:
                column = 1 if field == "value" else 3
                line[column] += marker
                marks.append({"page": page_number, "exam_key": row["exam_key"], "field": field})
            if marker not in used:
                used.append(marker)
        legend = [[_LEGEND[report["language"]].format(marker=marker)] for marker in used]
        cells[-1:-1] = legend
    if not marks:
        first = report["rows"][0]
        pages[first["page"] - 1][_DATA_LINES_FROM][1] += FOOTNOTE_MARKERS[0]
        pages[first["page"] - 1][-1:-1] = [
            [_LEGEND[report["language"]].format(marker=FOOTNOTE_MARKERS[0])]
        ]
        marks.append({"page": first["page"], "exam_key": first["exam_key"], "field": "value"})
    return pages, marks


# --------------------------------------------------------------------------- PDF writing


def _pdf_string(text: str) -> bytes:
    raw = text.encode("cp1252")
    return b"(" + raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def _pdf(objects: list[bytes]) -> bytes:
    """Number the objects from 1; object 1 is the catalogue and object 2 the page tree."""
    result = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    offsets = []
    for index, data in enumerate(objects, 1):
        offsets.append(len(result))
        result += b"%d 0 obj\n" % index + data + b"\nendobj\n"
    xref = len(result)
    result += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    result += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    result += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    result += b"startxref\n%d\n%%%%EOF\n" % xref
    return result


def _stream(content: bytes, extra: bytes = b"") -> bytes:
    return b"<< /Length %d%s >>\nstream\n" % (len(content), extra) + content + b"\nendstream"


def text_pdf(pages: list[list[list[str]]]) -> bytes:
    """A PDF with a real text layer: Helvetica, WinAnsi encoding, one cell per column."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    kids = []
    for cells in pages:
        content = b""
        for row, line in enumerate(cells):
            y = TOP - row * LINE_STEP
            if y < BOTTOM:
                raise ValueError("page overflow")
            for x, cell in zip(COLUMNS, line, strict=False):
                if cell:
                    content += b"BT /F1 %d Tf %d %d Td " % (FONT_SIZE, x, y)
                    content += _pdf_string(cell) + b" Tj ET\n"
        number = len(objects) + 1
        kids.append(b"%d 0 R" % number)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>"
            % (PAGE_WIDTH, PAGE_HEIGHT, number + 1)
        )
        objects.append(_stream(content))
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    return _pdf(objects)


_SOF = {0xC0, 0xC1, 0xC2}


def jpeg_size(data: bytes) -> tuple[int, int, int]:
    """Width, height and components of a baseline or progressive JPEG."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG")
    position = 2
    while position + 4 <= len(data):
        if data[position] != 0xFF:
            raise ValueError("bad JPEG marker")
        marker = data[position + 1]
        length = int.from_bytes(data[position + 2 : position + 4], "big")
        if marker in _SOF and position + 10 <= len(data):
            height = int.from_bytes(data[position + 5 : position + 7], "big")
            width = int.from_bytes(data[position + 7 : position + 9], "big")
            return width, height, data[position + 9]
        position += 2 + length
    raise ValueError("no JPEG frame header")


def rotation_matrix(degrees: float, width: float, height: float) -> tuple[float, ...]:
    """Map the unit image square onto the page, turned by `degrees` around the page centre."""
    angle = math.radians(degrees)
    cos, sin = math.cos(angle), math.sin(angle)
    centre_x, centre_y = width / 2, height / 2
    return (
        width * cos,
        width * sin,
        -height * sin,
        height * cos,
        centre_x - (centre_x * cos - centre_y * sin),
        centre_y - (centre_x * sin + centre_y * cos),
    )


def specks(rng: random.Random) -> bytes:
    """The speckle noise drawn over one scanned page. It is the only use of the generator's
    random stream outside `build_report`, so `truth` can replay the stream without pdftoppm."""
    content = b""
    for _ in range(SPECKS):
        size = rng.uniform(0.3, 0.9)
        shade = rng.choice((b"0 g", b"0.35 g", b"1 g"))
        x, y = rng.uniform(0, PAGE_WIDTH), rng.uniform(0, PAGE_HEIGHT)
        content += shade + b" %.2f %.2f %.2f %.2f re f\n" % (x, y, size, size)
    return content


def scan_pdf(jpegs: list[bytes], *, rotation: float, rng: random.Random) -> bytes:
    """Image-only pages: each JPEG drawn turned by `rotation` degrees, with speckle noise."""
    return _scan_pdf(jpegs, rotation, [specks(rng) for _ in jpegs])


def _scan_pdf(jpegs: list[bytes], rotation: float, noise: list[bytes]) -> bytes:
    """`scan_pdf` with the speckle noise of each page given (one `specks` result per page)."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for jpeg, page_noise in zip(jpegs, noise, strict=True):
        width, height, components = jpeg_size(jpeg)
        space = {1: b"/DeviceGray", 3: b"/DeviceRGB"}.get(components)
        if space is None:
            raise ValueError("unsupported JPEG colour space")
        image = len(objects) + 1
        objects.append(
            _stream(
                jpeg,
                b" /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s "
                b"/BitsPerComponent 8 /Filter /DCTDecode" % (width, height, space),
            )
        )
        matrix = rotation_matrix(rotation, PAGE_WIDTH, PAGE_HEIGHT)
        content = b"q " + " ".join(f"{value:.5f}" for value in matrix).encode() + b" cm /Im0 Do Q\n"
        content += page_noise
        page = len(objects) + 1
        kids.append(b"%d 0 R" % page)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /XObject << /Im0 %d 0 R >> >> /Contents %d 0 R >>"
            % (PAGE_WIDTH, PAGE_HEIGHT, image, page + 1)
        )
        objects.append(_stream(content))
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    return _pdf(objects)


# The head of one page image of `scan_pdf`, as `_stream` writes it.
_SCAN_IMAGE = re.compile(rb"<< /Length (\d{1,9}) /Type /XObject /Subtype /Image [^>]*>>\nstream\n")


def scan_jpegs(data: bytes) -> list[bytes]:
    """The page images of a scan written by `scan_pdf`, in page order (read, never decoded)."""
    jpegs, position = [], 0
    while (found := _SCAN_IMAGE.search(data, position)) is not None:
        end = found.end() + int(found[1])
        jpegs.append(data[found.end() : end])
        position = end
    return jpegs


def is_scan(data: bytes, *, rotation: float, noise: list[bytes]) -> bool:
    """True only when `data` is byte for byte the PDF `scan_pdf` writes around the page images
    it holds, turned by `rotation`, with this speckle noise (one entry per page, from
    `truth(noise=True)`). Any other PDF, a real report included, is refused. The page images
    themselves are not redrawn: that needs the same poppler build."""
    jpegs = scan_jpegs(data)
    if not jpegs or len(jpegs) != len(noise):
        return False
    try:
        return _scan_pdf(jpegs, rotation, noise) == data
    except ValueError:
        return False


def _pdftoppm() -> str:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(entry):
            continue
        candidate = Path(entry, "pdftoppm.exe" if sys.platform == "win32" else "pdftoppm")
        if candidate.is_file():
            return str(candidate)
    raise SystemExit("pdftoppm (poppler-utils) is needed to make the scans; use --text-only")


def rasterise(pdftoppm: str, pdf: Path, page: int, dpi: int, work: Path) -> bytes:
    root = work / f"page-{page}-{dpi}"
    subprocess.run(  # noqa: S603, RUF100 - fixed argv, no shell
        [
            pdftoppm,
            "-q",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-r",
            str(dpi),
            "-gray",
            "-jpeg",
            "-jpegopt",
            f"quality={JPEG_QUALITY}",
            str(pdf),
            str(root),
        ],
        check=True,
        timeout=PDFTOPPM_SECONDS,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    image = root.with_suffix(".jpg")
    try:
        return image.read_bytes()
    finally:
        image.unlink(missing_ok=True)


def _scan_name(dpi: int, rotation: float, suffix: str = "") -> str:
    return f"scan-{dpi}-{rotation:.1f}{suffix}.pdf"


def generate(
    out: Path,
    *,
    reports: int = REPORTS,
    seed: int = SEED,
    scans: bool = True,
    footnotes: bool = False,
) -> dict:
    """Write the corpus and its manifest. `footnotes` adds a seventh scan per report (300 dpi,
    rotation 0) drawn from `footnote_variant`; it needs scans, and it changes no other file."""
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)  # noqa: S311, RUF100 - synthetic data, not security
    pdftoppm = _pdftoppm() if scans else None
    manifest = {"format": FORMAT, "generator": GENERATOR_VERSION, "seed": seed, "reports": []}
    with tempfile.TemporaryDirectory(prefix="ocr-synthetic-") as temporary:
        work = Path(temporary)
        for number in range(1, reports + 1):
            report = build_report(number, rng)
            folder = out / report["id"]
            folder.mkdir(exist_ok=True)
            text_file = folder / "text.pdf"
            text_file.write_bytes(text_pdf(report["pages"]))
            files = {"text": f"{report['id']}/text.pdf", "scans": []}
            if pdftoppm:
                for dpi in DPIS:
                    jpegs = [
                        rasterise(pdftoppm, text_file, page, dpi, work)
                        for page in range(1, len(report["pages"]) + 1)
                    ]
                    for rotation in ROTATIONS:
                        name = _scan_name(dpi, rotation)
                        data = scan_pdf(jpegs, rotation=rotation, rng=rng)
                        (folder / name).write_bytes(data)
                        files["scans"].append(
                            {
                                "file": f"{report['id']}/{name}",
                                "dpi": dpi,
                                "rotation": rotation,
                                "sha256": hashlib.sha256(data).hexdigest(),
                            }
                        )
                if footnotes:
                    files["scans"].append(_footnote_scan(pdftoppm, report, seed, folder, work))
            manifest["reports"].append(report | {"files": files})
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return manifest


def _footnote_scan(pdftoppm: str, report: dict, seed: int, folder: Path, work: Path) -> dict:
    pages, marks = footnote_variant(report, seed)
    source = work / f"{report['id']}-footnotes.pdf"
    source.write_bytes(text_pdf(pages))
    try:
        jpegs = [
            rasterise(pdftoppm, source, page, FOOTNOTE_DPI, work)
            for page in range(1, len(pages) + 1)
        ]
    finally:
        source.unlink(missing_ok=True)
    # Its own speckle stream, so the main stream (and every other scan) is unchanged.
    noise = random.Random(f"{seed}:footnote-specks:{report['id']}")  # noqa: S311, RUF100
    name = _scan_name(FOOTNOTE_DPI, FOOTNOTE_ROTATION, FOOTNOTE_SUFFIX)
    data = scan_pdf(jpegs, rotation=FOOTNOTE_ROTATION, rng=noise)
    (folder / name).write_bytes(data)
    return {
        "file": f"{report['id']}/{name}",
        "dpi": FOOTNOTE_DPI,
        "rotation": FOOTNOTE_ROTATION,
        "sha256": hashlib.sha256(data).hexdigest(),
        "footnotes": marks,
        "pages": pages,
    }


def truth(
    *,
    reports: int = REPORTS,
    seed: int = SEED,
    scans: bool = True,
    footnotes: bool = False,
    noise: bool = False,
) -> list[dict]:
    """What `generate` would write to the manifest, without drawing anything.

    The random stream is replayed exactly: `build_report`, then `specks` once per page of each
    of the six scans. `api.ocr_eval_recorder` uses it to refuse a corpus that is not this
    generator's synthetic output. With `noise`, each scan also names its `rotation` and the
    speckle `noise` of each page, which `is_scan` needs to check the scan file's bytes.
    """
    rng = random.Random(seed)  # noqa: S311, RUF100 - synthetic data, not security
    expected = []
    for number in range(1, reports + 1):
        report = build_report(number, rng)
        names = []
        if scans:
            for dpi in DPIS:
                for rotation in ROTATIONS:
                    drawn = [specks(rng) for _ in report["pages"]]
                    names.append({"file": f"{report['id']}/{_scan_name(dpi, rotation)}"})
                    if noise:
                        names[-1] |= {"rotation": rotation, "noise": drawn}
            if footnotes:
                pages, marks = footnote_variant(report, seed)
                name = _scan_name(FOOTNOTE_DPI, FOOTNOTE_ROTATION, FOOTNOTE_SUFFIX)
                names.append({"file": f"{report['id']}/{name}", "footnotes": marks, "pages": pages})
                if noise:
                    own = random.Random(f"{seed}:footnote-specks:{report['id']}")  # noqa: S311, RUF100
                    drawn = [specks(own) for _ in pages]
                    names[-1] |= {"rotation": FOOTNOTE_ROTATION, "noise": drawn}
        expected.append(report | {"scans": names})
    return expected


# --------------------------------------------------------------------------- stress PDFs

STRESS_PAGES = 16
STRESS_FONT = 7


def _shared_image_pdf(side: int, image: bytes, *, pages: int = STRESS_PAGES) -> bytes:
    """`pages` square pages of `side` pt that all draw one image XObject over the whole page."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", image]
    content = _stream(b"q %d 0 0 %d 0 0 cm /Im0 Do Q\n" % (side, side))
    objects.append(content)
    kids = []
    for _ in range(pages):
        kids.append(b"%d 0 R" % (len(objects) + 1))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /XObject << /Im0 3 0 R >> >> /Contents 4 0 R >>" % (side, side)
        )
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % pages
    return _pdf(objects)


def dense_text_pdf(side: int, rng: random.Random, *, pages: int = STRESS_PAGES) -> bytes:
    """Square pages of `side` pt filled with 7 pt rows of lab-like cells, Flate-compressed."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    kids = []
    columns = range(20, side - 60, 60)
    for _ in range(pages):
        content = bytearray()
        for y in range(side - 20, 20, -(STRESS_FONT + 2)):
            content += b"BT /F1 %d Tf " % STRESS_FONT
            for x in columns:
                entry = rng.choice(CATALOGUE)
                cell = f"{entry[2][:6]} {rng.uniform(entry[5], entry[6]):.1f}"
                content += b"1 0 0 1 %d %d Tm " % (x, y) + _pdf_string(cell) + b" Tj "
            content += b"ET\n"
        number = len(objects) + 1
        kids.append(b"%d 0 R" % number)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (side, side, number + 1)
        )
        objects.append(_stream(zlib.compress(bytes(content), 9), b" /Filter /FlateDecode"))
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % pages
    return _pdf(objects)


def _gray_image(
    width: int, height: int, data: bytes, filter_name: bytes, *, components: int = 1
) -> bytes:
    space = {1: b"/DeviceGray", 3: b"/DeviceRGB"}[components]
    return _stream(
        data,
        b" /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s "
        b"/BitsPerComponent 8 /Filter /%s" % (width, height, space, filter_name),
    )


def stress(out: Path, *, seed: int = SEED) -> dict:
    """Write the worst-case PDFs for the memory measurement; returns their names and bytes."""
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)  # noqa: S311, RUF100 - synthetic data, not security
    files = {
        "text-1008.pdf": dense_text_pdf(1008, rng),
        "text-5000.pdf": dense_text_pdf(5000, rng),
    }
    with tempfile.TemporaryDirectory(prefix="ocr-stress-") as temporary:
        work = Path(temporary)
        one_page = work / "page.pdf"
        one_page.write_bytes(dense_text_pdf(1008, rng, pages=1))
        # 1,008 pt at 600 dpi is 8,400 px a side (70 megapixels) in the file.
        scan = rasterise(_pdftoppm(), one_page, 1, 600, work)
    width, height, components = jpeg_size(scan)
    files["scan-600dpi.pdf"] = _shared_image_pdf(
        1008, _gray_image(width, height, scan, b"DCTDecode", components=components)
    )
    side = 20_000
    white = zlib.compress(b"\xff" * (side * side), 9)
    files["flate-400mb.pdf"] = _shared_image_pdf(
        1008, _gray_image(side, side, white, b"FlateDecode")
    )
    noise_side = 2_000
    noise = zlib.compress(rng.randbytes(noise_side * noise_side), 1)
    files["noise.pdf"] = _shared_image_pdf(
        1008, _gray_image(noise_side, noise_side, noise, b"FlateDecode")
    )
    for name, data in files.items():
        (out / name).write_bytes(data)
    return {name: len(data) for name, data in files.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reports", type=int, default=REPORTS)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--text-only", action="store_true")
    parser.add_argument(
        "--footnotes", action="store_true", help="add the footnote scan variant (OCR-AGREE-09)"
    )
    parser.add_argument("--force", action="store_true", help="empty --out first")
    parser.add_argument("--stress", action="store_true", help="worst-case PDFs only")
    arguments = parser.parse_args(argv)
    if arguments.stress:
        print(json.dumps(stress(arguments.out.resolve(), seed=arguments.seed)))
        return 0
    if not 1 <= arguments.reports <= 500:
        parser.error("--reports must be between 1 and 500")
    out = arguments.out.resolve()
    if out.exists() and any(out.iterdir()):
        if not arguments.force:
            parser.error("--out is not empty; pass --force to replace it")
        if not (out / "manifest.json").is_file():
            parser.error("--out does not hold a corpus; refusing to empty it")
        shutil.rmtree(out)
    if arguments.footnotes and arguments.text_only:
        parser.error("--footnotes needs the scans; drop --text-only")
    manifest = generate(
        out,
        reports=arguments.reports,
        seed=arguments.seed,
        scans=not arguments.text_only,
        footnotes=arguments.footnotes,
    )
    scans = sum(len(report["files"]["scans"]) for report in manifest["reports"])
    rows = sum(len(report["rows"]) for report in manifest["reports"])
    print(json.dumps({"reports": len(manifest["reports"]), "rows": rows, "scans": scans}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
