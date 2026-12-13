"""Poppler page rendering for the Linux containers (CONT-11, CONTAINER_PLATFORM.md section 8).

``pdfinfo`` reads the page count and page sizes and ``pdftoppm`` draws one page at a time
into a private work directory. Two callers use it:

* ``api.ocr_tesseract`` renders greyscale pages for Tesseract.
* ``api.clinical_exams.render_pdf_pages`` renders the page images for the owner-triggered
  vision cross-check (ADR-014). ``render_listing`` prints exactly what
  ``scripts/render_windows_pdf.ps1`` prints, so the same validator reads either renderer.

PDFs are untrusted input. Tools are found on absolute ``PATH`` entries only, never in the
current directory. Every call has a fixed argument list, no shell, a deadline and an output
cap. Page images live in a ``0700`` directory beside the transient PDF copy and are removed
when the call ends; a directory left behind by a crash is removed by the next call.
"""

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from base64 import b64encode
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

try:
    import resource
except ImportError:  # Windows
    resource = None

WORK_PREFIX = "ph-pages-"
WORK_DIR_VARIABLE = "PHI_OCR_TMPDIR"
WORK_MAX_AGE_SECONDS = 120
INFO_BYTES = 64 * 1024
#: The largest page count the render listing header accepts (five digits).
MAX_REPORTED_PAGES = 99_999
#: PDF user space is at most 14 400 units on a side.
MAX_PAGE_POINTS = 14_400.0
JPEG_QUALITY = 90
# Child limits (CONTAINER_PLATFORM.md 8.1). The `ocr` service has 768 MB for
# MAX_CONCURRENT = 2 jobs plus itself, so the address space of one child is 320 MiB and may be
# raised with PHI_OCR_CHILD_AS_MIB up to the bound below. CONT-12 measured the smallest limit
# at which Tesseract still reads worst-case synthetic pages: 299 MiB with `por` and 315 MiB with
# `por+eng`; the service peaked at 87 MiB RSS, so 2 x 336 MiB + 87 MiB stays inside 768 MiB
# (tests/fixtures/ocr_synthetic/RESULTS.md). Lower values would fail those pages.
CHILD_ADDRESS_SPACE_MIB = 320
CHILD_ADDRESS_SPACE_BOUNDS_MIB = (320, 336)
CHILD_ADDRESS_SPACE_VARIABLE = "PHI_OCR_CHILD_AS_MIB"
CHILD_CPU_SECONDS = 60
CHILD_FILE_BYTES = 128 * 1024 * 1024
CHILD_OPEN_FILES = 64
#: The largest page image read back from pdftoppm.
PAGE_IMAGE_BYTES = 64 * 1024 * 1024
#: Pre-flight caps from pdfinfo, before anything is rasterised.
MAX_PAGE_SIDE_POINTS = 5000.0
MAX_PAGE_PIXELS = 40_000_000
# Seconds a killed process gets to exit after its output is read.
_EXIT_SECONDS = 1


def find_tool(name: str) -> str | None:
    """Find a poppler or Tesseract executable on absolute PATH entries, never the cwd."""
    windows = sys.platform == "win32"
    filename = f"{name}.exe" if windows else name
    try:
        current = Path.cwd().resolve()
    except OSError:
        return None
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            candidate = (directory / filename).resolve(strict=True)
        except OSError:
            continue
        if (
            candidate.parent != current
            and candidate.is_file()
            and (windows or os.access(candidate, os.X_OK))
        ):
            return str(candidate)
    return None


def child_address_space() -> int:
    """Bytes of address space for one child: 320 MiB, or PHI_OCR_CHILD_AS_MIB within bounds."""
    value = os.environ.get(CHILD_ADDRESS_SPACE_VARIABLE, "").strip()
    low, high = CHILD_ADDRESS_SPACE_BOUNDS_MIB
    mib = int(value) if value.isdigit() and low <= int(value) <= high else CHILD_ADDRESS_SPACE_MIB
    return mib * 1024 * 1024


class ChildLimits(NamedTuple):
    """Kernel limits for one poppler or Tesseract child (Linux; ignored elsewhere)."""

    #: Address space in bytes (RLIMIT_AS); None means `child_address_space()`.
    address_space: int | None = None
    #: CPU seconds (RLIMIT_CPU); the wall-clock deadline is enforced separately.
    cpu_seconds: int = CHILD_CPU_SECONDS
    #: Largest file the child may write (RLIMIT_FSIZE).
    file_bytes: int = CHILD_FILE_BYTES
    #: Open file descriptors (RLIMIT_NOFILE).
    open_files: int = CHILD_OPEN_FILES


def child_environment() -> dict[str, str]:
    """A small environment for children: one OpenMP thread, no inherited secrets on POSIX."""
    if sys.platform == "win32":
        # Windows tools need the system variables; nothing here runs in the container.
        return os.environ | {"OMP_THREAD_LIMIT": "1"}
    environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
    if os.environ.get("TESSDATA_PREFIX", "").startswith("/"):
        environment["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
    return environment | {"OMP_THREAD_LIMIT": "1"}


def _limited(arguments: list[str], limits: ChildLimits) -> tuple[list[str], Callable | None]:
    """Apply `limits` to the child on Linux; elsewhere the arguments are returned unchanged.

    util-linux `prlimit` sets them before it execs the tool, so no Python code runs in the
    forked child. Without `prlimit`, a `preexec_fn` calls `resource.setrlimit`, bound here in
    the parent, so the child imports nothing between fork and exec.
    """
    if not sys.platform.startswith("linux"):
        return arguments, None
    values = (
        ("as", limits.address_space or child_address_space()),
        ("cpu", max(1, limits.cpu_seconds)),
        ("fsize", max(0, limits.file_bytes)),
        ("nofile", max(8, limits.open_files)),
        ("core", 0),
    )
    prlimit = find_tool("prlimit")
    if prlimit is not None:
        return [prlimit, *(f"--{name}={value}" for name, value in values), *arguments], None
    if resource is None:
        return arguments, None
    setrlimit = resource.setrlimit
    kinds = {
        "as": resource.RLIMIT_AS,
        "cpu": resource.RLIMIT_CPU,
        "fsize": resource.RLIMIT_FSIZE,
        "nofile": resource.RLIMIT_NOFILE,
        "core": resource.RLIMIT_CORE,
    }
    pairs = tuple((kinds[name], value) for name, value in values)

    def apply() -> None:
        for kind, value in pairs:
            setrlimit(kind, (value, value))

    return arguments, apply


def _kill(process: subprocess.Popen) -> None:
    """Kill the child and everything it started: it leads its own session on POSIX."""
    if process.poll() is not None:
        return
    if sys.platform != "win32":
        with suppress(OSError):
            os.killpg(process.pid, getattr(signal, "SIGKILL", 9))
    with suppress(OSError):
        process.kill()


def run_bounded(
    arguments: list[str],
    timeout: float,
    *,
    limit: int,
    limits: ChildLimits | None = None,
) -> bytes | None:
    """Run a fixed argument list with no shell; None on failure, timeout or too much output.

    The child gets a new session (setsid), a small environment with one OpenMP thread and,
    on Linux, address-space, CPU-time, file-size, open-file and core limits through `prlimit`.
    On timeout the whole process group is killed.
    """
    if timeout <= 0:
        return None
    limits = limits or ChildLimits()
    arguments, limiter = _limited(arguments, limits)
    try:
        # Callers pass a resolved executable from `find_tool` and a fixed argv layout.
        with (
            subprocess.Popen(  # noqa: S603, RUF100
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=child_environment(),
                start_new_session=sys.platform != "win32",
                # Only when util-linux prlimit is missing; see `_limited`.
                preexec_fn=limiter,  # noqa: PLW1509
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            try:
                if process.stdout is None:
                    return None
                read = pool.submit(process.stdout.read, limit + 1)
                content = read.result(timeout=timeout)
                if len(content) > limit or process.wait(timeout=_EXIT_SECONDS):
                    return None
            except (TimeoutError, subprocess.TimeoutExpired):
                return None
            finally:
                _kill(process)
    except OSError:
        return None
    return content


def configured_work_root() -> Path | None:
    """`PHI_OCR_TMPDIR`: an absolute directory (a tmpfs in the containers) for page images."""
    value = os.environ.get(WORK_DIR_VARIABLE, "").strip()
    if not value:
        return None
    root = Path(value)
    return root if root.is_absolute() and root.is_dir() else None


def work_parent_for(pdf: Path, explicit: Path | None) -> Path:
    """The caller's directory, else `PHI_OCR_TMPDIR`, else the folder of the PDF copy."""
    return explicit or configured_work_root() or pdf.parent


def remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def sweep_work_directories(parent: Path, *, minimum_age: float = WORK_MAX_AGE_SECONDS) -> int:
    """Remove page-image directories left behind by a crash; returns how many went."""
    removed = 0
    newest = time.time() - minimum_age
    try:
        leftovers = list(parent.glob(WORK_PREFIX + "*"))
    except OSError:
        return removed
    for leftover in leftovers:
        try:
            status = leftover.lstat()
            if not stat.S_ISDIR(status.st_mode) or status.st_mtime > newest:
                continue
            shutil.rmtree(leftover)
            removed += 1
        except OSError:
            continue
    return removed


@contextmanager
def work_directory(parent: Path) -> Iterator[Path]:
    """A private (0700) directory under `parent`, removed with everything in it afterwards."""
    sweep_work_directories(parent)
    directory = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=parent))
    try:
        yield directory
    finally:
        # A failed removal leaves the directory to the next sweep.
        with suppress(OSError):
            shutil.rmtree(directory)


class PdfInfo(NamedTuple):
    pages: int
    #: Page number to (width, height) in points, for the pages that were asked for.
    sizes: dict[int, tuple[float, float]]


_PAGES = re.compile(r"^Pages:[ \t]+(\d{1,9})[ \t]*$", re.MULTILINE)
_PAGE_SIZE = re.compile(
    r"^Page[ \t]+(\d{1,5})[ \t]+size:[ \t]+(\d{1,6}(?:\.\d{1,6})?)[ \t]+x[ \t]+"
    r"(\d{1,6}(?:\.\d{1,6})?)[ \t]+pts",
    re.MULTILINE,
)


def parse_pdf_info(listing: str, *, last_page: int) -> PdfInfo | None:
    """Read the page count and page sizes from `pdfinfo -f 1 -l <last_page>` output.

    Document metadata (title, author) is printed before these lines and may itself contain
    text shaped like them, so the last match wins: poppler prints the real values last.
    """
    counts = _PAGES.findall(listing)
    if not counts:
        return None
    pages = int(counts[-1])
    if not 1 <= pages <= MAX_REPORTED_PAGES:
        return None
    sizes = {}
    for number, width, height in _PAGE_SIZE.findall(listing):
        page = int(number)
        size = (float(width), float(height))
        if 1 <= page <= min(pages, last_page) and all(0 < side <= MAX_PAGE_POINTS for side in size):
            sizes[page] = size
    return PdfInfo(pages, sizes)


def within_caps(info: PdfInfo, *, max_pages: int, pixels) -> bool:
    """The pre-flight check before any rasterising (8.1): page size and pixels.

    Only the first `max_pages` pages are ever drawn, as the Windows scripts read only their
    first pages, so a longer document is not refused for its length (lead decision on
    CONT-11). `pixels(size)` is the number of pixels the caller would draw for a page of that
    size. Every page that would be drawn must have a known size, at most 5,000 pt a side and
    40 megapixels drawn.
    """
    if info.pages < 1 or max_pages < 1:
        return False
    for page in range(1, min(info.pages, max_pages) + 1):
        size = info.sizes.get(page)
        if size is None or max(size) > MAX_PAGE_SIDE_POINTS or pixels(size) > MAX_PAGE_PIXELS:
            return False
    return True


def scaled_pixels(longest_side: int):
    """Pixels of a page drawn with `pdftoppm -scale-to longest_side`."""

    def pixels(size: tuple[float, float]) -> float:
        scale = longest_side / max(size)
        return size[0] * scale * size[1] * scale

    return pixels


def pdf_info(pdfinfo: str, path: Path, timeout: float, *, last_page: int) -> PdfInfo | None:
    output = run_bounded(
        [pdfinfo, "-f", "1", "-l", str(max(1, last_page)), str(path)], timeout, limit=INFO_BYTES
    )
    if output is None:
        return None
    return parse_pdf_info(output.decode("utf-8", errors="replace"), last_page=last_page)


def draw_page(
    pdftoppm: str,
    path: Path,
    page: int,
    root: Path,
    timeout: float,
    *,
    options: list[str],
    suffix: str,
) -> tuple[Path, int] | None:
    """Draw one page to `root` + `suffix`; the image path and size, or None on failure.

    The caller removes the image. pdftoppm writes nothing to standard output here, so any
    output at all fails the page.
    """
    image = root.with_name(root.name + suffix)
    output = run_bounded(
        [
            pdftoppm,
            "-q",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            *options,
            str(path),
            str(root),
        ],
        timeout,
        limit=0,
    )
    try:
        status = image.lstat()
    except OSError:
        return None
    if output is None or not stat.S_ISREG(status.st_mode) or status.st_size <= 0:
        with suppress(OSError):
            image.unlink(missing_ok=True)
        return None
    return image, status.st_size


class Rendered(NamedTuple):
    #: The image bytes, or None when the image is larger than the cap.
    data: bytes | None
    size: int


def render_page(
    pdftoppm: str,
    path: Path,
    page: int,
    root: Path,
    timeout: float,
    *,
    options: list[str],
    suffix: str,
    max_bytes: int,
) -> Rendered | None:
    """Draw one page and read it back into memory; the file is removed either way.

    None when pdftoppm fails or runs out of time. An image over `max_bytes` is not read and
    comes back with its size only.
    """
    drawn = draw_page(pdftoppm, path, page, root, timeout, options=options, suffix=suffix)
    if drawn is None:
        return None
    image, size = drawn
    try:
        if size > max_bytes:
            return Rendered(None, size)
        with image.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        return Rendered(data, len(data)) if len(data) <= max_bytes else Rendered(None, len(data))
    except OSError:
        return None
    finally:
        with suppress(OSError):
            image.unlink(missing_ok=True)


def tools() -> tuple[str, str] | None:
    pdfinfo, pdftoppm = find_tool("pdfinfo"), find_tool("pdftoppm")
    return (pdfinfo, pdftoppm) if pdfinfo and pdftoppm else None


def can_render() -> bool:
    return tools() is not None


def usable_pdf(path: Path, max_bytes: int) -> Path | None:
    try:
        path = path.resolve(strict=True)
        status = path.stat()
    except OSError:
        return None
    if not path.is_absolute() or not stat.S_ISREG(status.st_mode):
        return None
    return path if 0 < status.st_size <= max_bytes else None


def render_listing(
    path: Path,
    *,
    work_parent: Path | None = None,
    timeout: float,
    max_bytes: int,
    max_pages: int,
    longest_side: int,
    jpeg_above_bytes: int,
    max_page_bytes: int,
    max_total_bytes: int,
) -> str | None:
    """Render the first pages as `render_windows_pdf.ps1` does, in its output format.

    Prints ``pages <count>`` and one ``page <n> <png|jpeg> <base64>`` line per page. Pages are
    PNG with the longest side at `longest_side` pixels, or JPEG when the PNG is larger than
    `jpeg_above_bytes`. A page larger than `max_page_bytes` either way fails the document; the
    total cap ends it early with the pages that fit. Running out of time fails it, as a
    timed-out script does. Only the first `max_pages` pages are drawn and ``pages`` gives the
    document's full count, as in the script. A page over the pre-flight size caps
    (`within_caps`) refuses the document before any page is drawn.
    """
    deadline = time.monotonic() + timeout
    found = tools()
    if (
        found is None
        or timeout <= 0
        or max_pages < 1
        or longest_side < 200
        or max_page_bytes < 1
        or max_total_bytes < 1
    ):
        return None
    pdfinfo, pdftoppm = found
    pdf = usable_pdf(path, max_bytes)
    if pdf is None:
        return None
    info = pdf_info(pdfinfo, pdf, remaining(deadline), last_page=max_pages)
    if info is None or not within_caps(
        info, max_pages=max_pages, pixels=scaled_pixels(longest_side)
    ):
        return None
    lines = [f"pages {info.pages}"]
    total = 0
    scale = ["-scale-to", str(longest_side)]
    try:
        with work_directory(work_parent_for(pdf, work_parent)) as work:
            for page in range(1, min(info.pages, max_pages) + 1):
                root = work / f"page-{page}"
                png = render_page(
                    pdftoppm,
                    pdf,
                    page,
                    root,
                    remaining(deadline),
                    options=[*scale, "-png"],
                    suffix=".png",
                    max_bytes=max_page_bytes,
                )
                if png is None:
                    return None
                kind, data = "png", png.data
                if png.size > jpeg_above_bytes:
                    # Text pages stay lossless; scanned pages, which make large PNG files,
                    # become JPEG.
                    jpeg = render_page(
                        pdftoppm,
                        pdf,
                        page,
                        root,
                        remaining(deadline),
                        options=[*scale, "-jpeg", "-jpegopt", f"quality={JPEG_QUALITY}"],
                        suffix=".jpg",
                        max_bytes=max_page_bytes,
                    )
                    if jpeg is None:
                        return None
                    kind, data = "jpeg", jpeg.data
                if data is None:
                    # Too large either way: fail the document instead of sending part of a page.
                    return None
                if total + len(data) > max_total_bytes:
                    break
                total += len(data)
                lines.append(f"page {page} {kind} {b64encode(data).decode('ascii')}")
    except OSError:
        return None
    return "\n".join(lines) if len(lines) > 1 else None
