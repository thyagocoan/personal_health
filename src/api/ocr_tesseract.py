"""Tesseract OCR for scanned PDFs in the Linux containers (CONT-11).

Replaces ``scripts/ocr_windows_pdf.ps1`` where Windows OCR is not available
(``docs/architecture/CONTAINER_PLATFORM.md`` section 8). For each page, up to the page cap:

1. ``pdftoppm -r <dpi> -gray -png`` draws the page into a private work directory beside the
   transient PDF copy. The resolution is 300 dpi, lowered for very large pages so no image is
   more than ``OCR_LONGEST_SIDE`` pixels on a side.
2. ``tesseract <page> stdout -l <languages> --psm <mode> --dpi <dpi> tsv`` reads it.
3. The words are grouped by Tesseract's ``(block, paragraph, line)`` into line boxes and printed
   in the Windows script's ``@ocr-lines`` format, so ``clinical_exams.ocr_rows`` rebuilds the
   printed rows unchanged.

Only the first ``max_pages`` pages are read, as the Windows script reads only its first
pages; ``OcrReading.pages_total`` keeps the document's full count so the caller can say so.
Before anything is drawn, ``pdfinfo`` checks the pre-flight caps of section 8.1 on those
pages: no page over 5,000 pt a side or 40 megapixels at its resolution; a document over them
is refused. Pages are separated by form feeds, as the Windows script
separates them. A page that cannot be read keeps its place as an empty page, so page numbers
stay right. Pages are read in order until the time cap or the text cap is reached; the pages
read by then are returned. The output is untrusted text for the classifier, never
instructions.
"""

import re
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from . import pdf_render_poppler as poppler

#: Recognition languages of the extractor mapped to Tesseract language data.
LANGUAGES = {"pt-BR": "por", "en-US": "eng"}
#: Language sets the comparison may ask for; anything else is refused.
LANGUAGE_SETS = frozenset({"por", "eng", "por+eng", "eng+por"})
#: Page segmentation: 4 is one column of text of varying sizes, 6 one uniform block, 3 automatic.
PAGE_MODES = frozenset({3, 4, 6})
DEFAULT_PAGE_MODE = 4
OCR_DPI = 300
#: About 300 dpi on a US Legal page; larger pages are drawn at a lower resolution.
OCR_LONGEST_SIDE = 4200
#: Raw TSV for one page; a dense A4 page at 300 dpi is well under 200 KB.
TSV_BYTES = 2 * 1024 * 1024
LINES_MARKER = "@ocr-lines"
# A gap between two words of one line becomes this many spaces at most, as in clinical_exams.
_GAP_SPACES = 40
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_TSV_FIELDS = 12


class OcrReading(NamedTuple):
    #: Pages in ``@ocr-lines`` form separated by form feeds.
    text: str
    pages_read: int
    pages_total: int


def tesseract_path() -> str | None:
    return poppler.find_tool("tesseract")


def available() -> bool:
    return tesseract_path() is not None and poppler.tools() is not None


def tesseract_languages(language: str) -> str | None:
    """`pt-BR` or `en-US`, or a Tesseract language set the comparison names."""
    mapped = LANGUAGES.get(language, language)
    return mapped if mapped in LANGUAGE_SETS else None


class _Word(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int
    text: str


def tsv_lines(tsv: str) -> list[str]:
    """Turn Tesseract TSV into ``left top right bottom<TAB>text`` lines, one per OCR line.

    Only word rows (level 5) with text and a box are used. Words keep Tesseract's reading
    order inside a line; a wide gap between two words becomes several spaces, as the layout
    text of a PDF would print it.
    """
    lines: dict[tuple[int, int, int, int], list[_Word]] = {}
    for row in tsv.splitlines()[1:]:
        fields = row.split("\t")
        if len(fields) != _TSV_FIELDS or fields[0] != "5":
            continue
        try:
            page, block, paragraph, line, _, left, top, width, height = map(int, fields[1:10])
        except ValueError:
            continue
        text = _CONTROL.sub(" ", fields[11]).strip()
        if not text or width <= 0 or height <= 0 or left < 0 or top < 0:
            continue
        word = _Word(left, top, left + width, top + height, text)
        lines.setdefault((page, block, paragraph, line), []).append(word)
    printed = []
    for words in lines.values():
        left = min(word.left for word in words)
        top = min(word.top for word in words)
        right = max(word.right for word in words)
        bottom = max(word.bottom for word in words)
        if max(right, bottom) > 999_999:
            continue
        # A character is about half as wide as the line is high.
        width = max(1, (bottom - top) / 2)
        text, edge = "", None
        for word in words:
            if edge is not None:
                gap = round((word.left - edge) / width)
                text += " " * min(_GAP_SPACES, max(1, gap))
            text += word.text
            edge = word.right if edge is None else max(edge, word.right)
        printed.append(f"{left} {top} {right} {bottom}\t{text}")
    return printed


def page_text(tsv: str) -> str:
    return "\n".join([LINES_MARKER, *tsv_lines(tsv)])


def page_dpi(size: tuple[float, float] | None) -> int | None:
    """300 dpi, or less so that the longest side stays within OCR_LONGEST_SIDE pixels."""
    if size is None:
        return None
    longest = max(size)
    if not 0 < longest <= poppler.MAX_PAGE_POINTS:
        return None
    # Rounded down, so the pixel cap holds even for a huge page drawn at a low resolution.
    return max(1, min(OCR_DPI, int(OCR_LONGEST_SIDE * 72 / longest)))


def page_pixels(size: tuple[float, float]) -> float:
    """Pixels Tesseract's page image has at the resolution `page_dpi` picks."""
    dpi = page_dpi(size) or 0
    return (size[0] * dpi / 72) * (size[1] * dpi / 72)


def read_pdf(
    path: Path,
    *,
    language: str,
    timeout: float,
    max_bytes: int,
    max_pages: int,
    limit: int,
    page_mode: int = DEFAULT_PAGE_MODE,
    work_parent: Path | None = None,
) -> OcrReading | None:
    """OCR the first pages of a PDF; None when nothing could be read.

    `work_parent` holds the private page-image directory. Without it, `PHI_OCR_TMPDIR` is
    used, else the folder of the PDF, which for the dashboard is the private transient
    directory of the PDF copy.
    """
    deadline = time.monotonic() + timeout
    languages = tesseract_languages(language)
    tesseract = tesseract_path()
    found = poppler.tools()
    if (
        languages is None
        or page_mode not in PAGE_MODES
        or tesseract is None
        or found is None
        or timeout <= 0
        or max_pages < 1
        or limit < 1
    ):
        return None
    pdfinfo, pdftoppm = found
    pdf = poppler.usable_pdf(path, max_bytes)
    if pdf is None:
        return None
    info = poppler.pdf_info(pdfinfo, pdf, poppler.remaining(deadline), last_page=max_pages)
    if info is None or not poppler.within_caps(info, max_pages=max_pages, pixels=page_pixels):
        return None
    pages: list[str] = []
    size = 0
    try:
        with poppler.work_directory(poppler.work_parent_for(pdf, work_parent)) as work:
            for number in range(1, min(info.pages, max_pages) + 1):
                if poppler.remaining(deadline) <= 0:
                    break
                text = _read_page(
                    pdftoppm,
                    tesseract,
                    pdf,
                    number,
                    work,
                    deadline,
                    dpi=page_dpi(info.sizes.get(number)),
                    languages=languages,
                    page_mode=page_mode,
                )
                if text is None:
                    # Out of time part-way through the page: keep the pages already read.
                    break
                # Page separators count towards the cap as well.
                added = len(text.encode("utf-8")) + (1 if pages else 0)
                if size + added > limit:
                    break
                size += added
                pages.append(text)
    except OSError:
        return None
    if not any(page != LINES_MARKER for page in pages):
        return None
    return OcrReading("\f".join(pages), len(pages), info.pages)


def _read_page(
    pdftoppm: str,
    tesseract: str,
    pdf: Path,
    number: int,
    work: Path,
    deadline: float,
    *,
    dpi: int | None,
    languages: str,
    page_mode: int,
) -> str | None:
    """One page as ``@ocr-lines`` text; an unreadable page is empty, None means out of time."""
    if dpi is None:
        return LINES_MARKER
    drawn = poppler.draw_page(
        pdftoppm,
        pdf,
        number,
        work / f"page-{number}",
        poppler.remaining(deadline),
        options=["-r", str(dpi), "-gray", "-png"],
        suffix=".png",
    )
    if drawn is None:
        return None if poppler.remaining(deadline) <= 0 else LINES_MARKER
    image, image_bytes = drawn
    try:
        if image_bytes > poppler.PAGE_IMAGE_BYTES:
            return LINES_MARKER
        tsv = poppler.run_bounded(
            [
                tesseract,
                str(image),
                "stdout",
                "-l",
                languages,
                "--psm",
                str(page_mode),
                "--dpi",
                str(dpi),
                "tsv",
            ],
            poppler.remaining(deadline),
            limit=TSV_BYTES,
        )
    finally:
        with suppress(OSError):
            image.unlink(missing_ok=True)
    if tsv is None:
        return None if poppler.remaining(deadline) <= 0 else LINES_MARKER
    return page_text(tsv.decode("utf-8", errors="replace"))


def ocr_pdf(
    path: Path,
    *,
    language: str,
    timeout: float,
    max_bytes: int,
    max_pages: int,
    limit: int,
) -> str | None:
    """The text the dashboard's OCR fallback reads, in the Windows script's format."""
    reading = read_pdf(
        path,
        language=language,
        timeout=timeout,
        max_bytes=max_bytes,
        max_pages=max_pages,
        limit=limit,
    )
    return reading.text if reading else None
