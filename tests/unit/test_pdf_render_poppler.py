"""Poppler rendering and the sandboxed child runner (CONT-11), with fake tools only.

Poppler and Tesseract are not installed on the Windows development host, so every child
process here is either the running Python interpreter or a fake that writes what pdftoppm
would write. Every PDF is synthetic.
"""

import os
import stat
import sys
import time
from pathlib import Path

import pytest

from api import clinical_exams
from api import pdf_render_poppler as poppler

_PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
_JPEG = b"\xff\xd8\xff" + b"synthetic"
_PDF = b"%PDF-1.4\n% synthetic fixture\n"


def _info(pages=3, sizes=((595, 842),)):
    lines = ["Title:          synthetic", f"Pages:          {pages}"]
    for number, (width, height) in enumerate(sizes, start=1):
        lines.append(f"Page    {number} size: {width} x {height} pts (A4)")
        lines.append(f"Page    {number} rot:  0")
    return "\n".join(lines).encode()


# --------------------------------------------------------------------------- lookup


def test_tools_come_from_absolute_path_entries_only(tmp_path, monkeypatch):
    name = "pdftoppm.exe" if sys.platform == "win32" else "pdftoppm"
    current, tools = tmp_path / "current", tmp_path / "tools"
    current.mkdir()
    tools.mkdir()
    for folder in (current, tools):
        (folder / name).write_bytes(b"synthetic")
        (folder / name).chmod(0o755)
    monkeypatch.chdir(current)
    monkeypatch.setenv("PATH", os.pathsep.join(["relative", str(current), str(tools)]))
    assert poppler.find_tool("pdftoppm") == str((tools / name).resolve())
    monkeypatch.setenv("PATH", "relative")
    assert poppler.find_tool("pdftoppm") is None
    assert poppler.can_render() is False


def test_page_info_takes_the_last_count_and_rejects_bad_sizes():
    spoofed = (
        "Title:          Pages:          1\n"
        "Pages:          1\n"
        "Page    1 size: 1 x 1 pts\n"
        "Pages:          4\n"
        "Page    1 size: 595.28 x 841.89 pts (A4)\n"
        "Page    2 size: 99999 x 10 pts\n"
        "Page    3 size: 0 x 10 pts\n"
        "Page    9 size: 595 x 842 pts\n"
    )
    info = poppler.parse_pdf_info(spoofed, last_page=16)
    assert info.pages == 4
    # The real size printed last replaces the spoofed one; oversize, zero and out-of-range
    # pages have no size.
    assert info.sizes == {1: (595.28, 841.89)}
    assert poppler.parse_pdf_info("Pages: 0\n", last_page=1) is None
    assert poppler.parse_pdf_info("Pages: 100000\n", last_page=1) is None
    assert poppler.parse_pdf_info("Title: synthetic\n", last_page=1) is None
    assert poppler.parse_pdf_info("Pages:          2\n", last_page=1).sizes == {}


# --------------------------------------------------------------------------- child limits


def test_children_run_without_a_shell_and_their_output_is_capped():
    python = sys.executable
    assert poppler.run_bounded([python, "-c", "print('ok', end='')"], 20, limit=10) == b"ok"
    assert poppler.run_bounded([python, "-c", "print('x' * 50)"], 20, limit=10) is None
    assert poppler.run_bounded([python, "-c", "raise SystemExit(3)"], 20, limit=10) is None
    assert poppler.run_bounded([python, "-c", "pass"], 0, limit=10) is None
    assert poppler.run_bounded([str(Path("missing-tool"))], 5, limit=10) is None
    started = time.monotonic()
    slow = [python, "-c", "import time; time.sleep(30)"]
    assert poppler.run_bounded(slow, 1, limit=10) is None
    assert time.monotonic() - started < 10
    # Children see one OpenMP thread.
    probe = [python, "-c", "import os; print(os.environ.get('OMP_THREAD_LIMIT'), end='')"]
    assert poppler.run_bounded(probe, 20, limit=10) == b"1"


def test_posix_children_get_a_small_environment(monkeypatch):
    monkeypatch.setattr(poppler.sys, "platform", "linux")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-secret")
    monkeypatch.setenv("TESSDATA_PREFIX", "/usr/share/tesseract-ocr/5/tessdata")
    environment = poppler.child_environment()
    assert environment == {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "TESSDATA_PREFIX": "/usr/share/tesseract-ocr/5/tessdata",
        "OMP_THREAD_LIMIT": "1",
    }
    monkeypatch.setenv("TESSDATA_PREFIX", "relative")
    assert "TESSDATA_PREFIX" not in poppler.child_environment()


class _FakeProcess:
    """A child whose output pipe stays open until it is killed, when `hang` is set."""

    def __init__(self, arguments, hang=False, **options):
        self.arguments, self.options = arguments, options
        self.pid = 4242
        self.returncode = None
        read, self._write = os.pipe()
        self.stdout = os.fdopen(read, "rb")
        if not hang:
            self._finish(0)

    def _finish(self, code):
        if self._write is not None:
            os.close(self._write)
            self._write = None
        if self.returncode is None:
            self.returncode = code

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._finish(-9)
        self.stdout.close()

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self._finish(-9)


def _capture_popen(monkeypatch, hang=False):
    seen = []

    def popen(arguments, **options):
        seen.append(_FakeProcess(arguments, hang=hang, **options))
        return seen[-1]

    monkeypatch.setattr(poppler.subprocess, "Popen", popen)
    return seen


def test_linux_children_get_kernel_limits_through_prlimit(monkeypatch):
    seen = _capture_popen(monkeypatch)
    killed = []

    def killpg(pid, sig):
        killed.append((pid, sig))
        seen[-1].kill()

    monkeypatch.setattr(poppler.sys, "platform", "linux")
    monkeypatch.setattr(poppler, "find_tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(poppler.os, "killpg", killpg, raising=False)
    limits = poppler.ChildLimits(address_space=1000, cpu_seconds=7, file_bytes=5, open_files=9)
    assert poppler.run_bounded(["/usr/bin/pdfinfo", "x.pdf"], 5, limit=10, limits=limits) == b""
    process = seen[-1]
    assert process.arguments == [
        "/usr/bin/prlimit",
        "--as=1000",
        "--cpu=7",
        "--fsize=5",
        "--nofile=9",
        "--core=0",
        "/usr/bin/pdfinfo",
        "x.pdf",
    ]
    assert process.options["start_new_session"] is True
    assert process.options["preexec_fn"] is None
    assert process.options["env"]["OMP_THREAD_LIMIT"] == "1"
    assert "shell" not in process.options
    # A child that exited normally is not signalled.
    assert killed == []

    # The defaults of section 8.1: 320 MiB, 60 CPU seconds, 128 MiB files, 64 descriptors.
    monkeypatch.delenv(poppler.CHILD_ADDRESS_SPACE_VARIABLE, raising=False)
    poppler.run_bounded(["/usr/bin/tesseract"], 3.2, limit=10)
    assert seen[-1].arguments[1:6] == [
        f"--as={320 * 1024 * 1024}",
        "--cpu=60",
        "--fsize=134217728",
        "--nofile=64",
        "--core=0",
    ]

    # On timeout the whole process group is killed, not just the child.
    _capture_popen(monkeypatch, hang=True)
    seen[:] = []
    hanging = _capture_popen(monkeypatch, hang=True)

    def killpg_hanging(pid, sig):
        killed.append((pid, sig))
        hanging[-1].kill()

    monkeypatch.setattr(poppler.os, "killpg", killpg_hanging, raising=False)
    started = time.monotonic()
    assert poppler.run_bounded(["/usr/bin/pdftoppm"], 0.5, limit=10) is None
    assert time.monotonic() - started < 5
    assert killed == [(4242, 9)]


def test_without_prlimit_the_limits_are_set_before_exec(monkeypatch):
    seen = _capture_popen(monkeypatch)
    applied = []

    class _Resource:
        RLIMIT_AS, RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_CORE = "as", "cpu", "fsize", "core"
        RLIMIT_NOFILE = "nofile"

        @staticmethod
        def setrlimit(kind, values):
            applied.append((kind, values))

    monkeypatch.setattr(poppler.sys, "platform", "linux")
    monkeypatch.setattr(poppler, "find_tool", lambda name: None)
    monkeypatch.setattr(poppler, "resource", _Resource)
    monkeypatch.setattr(poppler.os, "killpg", lambda pid, sig: None, raising=False)
    limits = poppler.ChildLimits(address_space=1000, cpu_seconds=7, file_bytes=5, open_files=9)
    poppler.run_bounded(["/usr/bin/pdfinfo"], 5, limit=10, limits=limits)
    process = seen[-1]
    assert process.arguments == ["/usr/bin/pdfinfo"]
    process.options["preexec_fn"]()
    assert applied == [
        ("as", (1000, 1000)),
        ("cpu", (7, 7)),
        ("fsize", (5, 5)),
        ("nofile", (9, 9)),
        ("core", (0, 0)),
    ]


def test_child_address_space_is_tunable_within_the_memory_budget(monkeypatch):
    monkeypatch.delenv(poppler.CHILD_ADDRESS_SPACE_VARIABLE, raising=False)
    assert poppler.child_address_space() == 320 * 1024 * 1024
    monkeypatch.setenv(poppler.CHILD_ADDRESS_SPACE_VARIABLE, "336")
    assert poppler.child_address_space() == 336 * 1024 * 1024
    for outside in ("337", "319", "288", "128", "-1", "1e3", "lots"):
        monkeypatch.setenv(poppler.CHILD_ADDRESS_SPACE_VARIABLE, outside)
        assert poppler.child_address_space() == 320 * 1024 * 1024
    # Two children at the largest setting leave room for the service (87 MiB measured in
    # CONT-12) in 768 MiB. Tesseract needed up to 315 MiB on the worst synthetic pages.
    assert 2 * poppler.CHILD_ADDRESS_SPACE_BOUNDS_MIB[1] + 87 <= 768
    assert poppler.CHILD_ADDRESS_SPACE_BOUNDS_MIB[0] >= 315


def test_windows_children_are_not_wrapped(monkeypatch):
    seen = _capture_popen(monkeypatch)
    monkeypatch.setattr(poppler.sys, "platform", "win32")
    poppler.run_bounded(["C:/tools/pdfinfo.exe"], 5, limit=10)
    assert seen[-1].arguments == ["C:/tools/pdfinfo.exe"]
    assert seen[-1].options["start_new_session"] is False
    assert seen[-1].options["preexec_fn"] is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process groups")
def test_a_timeout_kills_the_grandchildren_too(tmp_path):
    marker = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time;"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"open({str(marker)!r}, 'w').write(str(child.pid));"
        "time.sleep(60)"
    )
    assert poppler.run_bounded([sys.executable, "-c", script], 2, limit=10) is None
    pid = int(marker.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            # A killed grandchild whose parent died is reparented; where nothing reaps it
            # (a container without an init process) it stays a zombie, which is dead.
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            break
        if state in {"Z", "X"}:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild still running")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux rlimits")
def test_a_child_over_its_address_space_fails_and_the_caller_carries_on():
    hog = [sys.executable, "-c", "x = bytearray(1024 * 1024 * 1024); print('allocated')"]
    started = time.monotonic()
    assert poppler.run_bounded(hog, 20, limit=100) is None
    assert time.monotonic() - started < 15
    # The caller (the service) is unaffected and the next child runs normally.
    assert poppler.run_bounded([sys.executable, "-c", "print('ok', end='')"], 20, limit=10) == b"ok"


# --------------------------------------------------------------------------- work directories


def test_work_directory_is_private_and_removed(tmp_path):
    with poppler.work_directory(tmp_path) as work:
        (work / "page-1.png").write_bytes(_PNG)
        assert work.name.startswith(poppler.WORK_PREFIX)
        if sys.platform != "win32":
            assert stat.S_IMODE(work.stat().st_mode) == 0o700
    assert list(tmp_path.iterdir()) == []

    stale = tmp_path / (poppler.WORK_PREFIX + "crashed")
    stale.mkdir()
    (stale / "page-1.png").write_bytes(_PNG)
    fresh = tmp_path / (poppler.WORK_PREFIX + "running")
    fresh.mkdir()
    unrelated = tmp_path / "keep"
    unrelated.mkdir()
    old = time.time() - poppler.WORK_MAX_AGE_SECONDS - 5
    os.utime(stale, (old, old))
    os.utime(unrelated, (old, old))
    assert poppler.sweep_work_directories(tmp_path) == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([fresh.name, "keep"])


def test_work_directory_location_is_configurable(tmp_path, monkeypatch):
    pdf = tmp_path / "copy.pdf"
    root = tmp_path / "tmpfs"
    root.mkdir()
    monkeypatch.delenv(poppler.WORK_DIR_VARIABLE, raising=False)
    assert poppler.work_parent_for(pdf, None) == tmp_path
    monkeypatch.setenv(poppler.WORK_DIR_VARIABLE, str(root))
    assert poppler.work_parent_for(pdf, None) == root
    assert poppler.work_parent_for(pdf, tmp_path / "explicit") == tmp_path / "explicit"
    for unusable in ("relative/dir", str(tmp_path / "missing")):
        monkeypatch.setenv(poppler.WORK_DIR_VARIABLE, unusable)
        assert poppler.work_parent_for(pdf, None) == tmp_path


# --------------------------------------------------------------------------- render listing


class _FakePoppler:
    """Answers pdfinfo and draws pages the way pdftoppm names them."""

    def __init__(self, pages=3, png=_PNG, jpeg=_JPEG, fail_page=None, size=(595, 842)):
        self.pages, self.png, self.jpeg = pages, png, jpeg
        self.fail_page, self.size = fail_page, size
        self.calls = []

    def __call__(self, arguments, timeout, *, limit, limits=None):
        self.calls.append((arguments, timeout, limits))
        if arguments[0] == "pdfinfo":
            last = int(arguments[arguments.index("-l") + 1])
            return _info(self.pages, [self.size] * min(self.pages, last))
        page = int(arguments[arguments.index("-f") + 1])
        if page == self.fail_page:
            return None
        root = Path(arguments[-1])
        jpeg = "-jpeg" in arguments
        root.with_name(root.name + (".jpg" if jpeg else ".png")).write_bytes(
            self.jpeg if jpeg else self.png
        )
        return b""


def _render(tmp_path, monkeypatch, fake, **caps):
    monkeypatch.setattr(poppler, "tools", lambda: ("pdfinfo", "pdftoppm"))
    monkeypatch.setattr(poppler, "run_bounded", fake)
    pdf = tmp_path / "copy.pdf"
    pdf.write_bytes(_PDF)
    options = {
        "timeout": 45,
        "max_bytes": clinical_exams.MAX_PDF_BYTES,
        "max_pages": clinical_exams.RENDER_MAX_PAGES,
        "longest_side": clinical_exams.RENDER_LONGEST_SIDE,
        "jpeg_above_bytes": clinical_exams.RENDER_JPEG_ABOVE_BYTES,
        "max_page_bytes": clinical_exams.RENDER_PAGE_BYTES,
        "max_total_bytes": clinical_exams.RENDER_TOTAL_BYTES,
    } | caps
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    listing = poppler.render_listing(pdf, work_parent=work, **options)
    assert list(work.iterdir()) == []
    return listing


def test_render_listing_matches_the_windows_script_and_its_validator(tmp_path, monkeypatch):
    fake = _FakePoppler(pages=3)
    listing = _render(tmp_path, monkeypatch, fake)
    pages, total = clinical_exams._page_images(listing)
    assert total == 3 and [page.number for page in pages] == [1, 2, 3]
    assert {page.media_type for page in pages} == {"image/png"}
    draws = [arguments for arguments, _, _ in fake.calls if arguments[0] == "pdftoppm"]
    assert draws[0][:8] == ["pdftoppm", "-q", "-f", "1", "-l", "1", "-singlefile", "-scale-to"]
    assert draws[0][8] == str(clinical_exams.RENDER_LONGEST_SIDE) and "-png" in draws[0]
    # pdfinfo asks for the sizes of every page the caps allow, before anything is drawn.
    info = fake.calls[0][0]
    assert info[:5] == ["pdfinfo", "-f", "1", "-l", str(clinical_exams.RENDER_MAX_PAGES)]


def test_render_listing_keeps_the_page_byte_and_time_caps(tmp_path, monkeypatch):
    # Above the JPEG threshold a page is drawn again as JPEG.
    listing = _render(tmp_path, monkeypatch, _FakePoppler(pages=1), jpeg_above_bytes=4)
    (page,), _ = clinical_exams._page_images(listing)
    assert page.media_type == "image/jpeg" and page.data == _JPEG
    # The total cap ends the document early with the pages that fit.
    pages, total = clinical_exams._page_images(
        _render(tmp_path, monkeypatch, _FakePoppler(pages=3), max_total_bytes=len(_PNG) + 1)
    )
    assert total == 3 and [page.number for page in pages] == [1]
    # A page too large either way fails the document.
    assert (
        _render(tmp_path, monkeypatch, _FakePoppler(pages=2), jpeg_above_bytes=4, max_page_bytes=8)
        is None
    )
    # A page that cannot be drawn fails the document, as the script's error exit does.
    assert _render(tmp_path, monkeypatch, _FakePoppler(pages=2, fail_page=2)) is None
    # No time left fails it as well.
    assert _render(tmp_path, monkeypatch, _FakePoppler(), timeout=0) is None


def test_documents_over_the_pre_flight_caps_are_not_drawn(tmp_path, monkeypatch):
    # More pages than the cap: the first pages are drawn and the header keeps the full count,
    # as the Windows script does.
    fake = _FakePoppler(pages=5)
    pages, total = clinical_exams._page_images(_render(tmp_path, monkeypatch, fake, max_pages=2))
    assert total == 5 and [page.number for page in pages] == [1, 2]
    assert ["-l", "2"] == fake.calls[0][0][3:5]
    # A page over 5,000 pt, or a page without a known size, refuses the document.
    for fake, caps in (
        (_FakePoppler(pages=1, size=(5001, 400)), {}),
        (_FakePoppler(pages=1, size=(0, 400)), {}),
    ):
        assert _render(tmp_path, monkeypatch, fake, **caps) is None
        assert not [call for call in fake.calls if call[0][0] == "pdftoppm"]
    # A page of exactly 5,000 pt drawn 2,000 px long is within both caps.
    assert _render(tmp_path, monkeypatch, _FakePoppler(pages=1, size=(5000, 5000))) is not None


def test_pre_flight_caps_count_pixels_at_the_drawn_size():
    info = poppler.PdfInfo(2, {1: (595, 842), 2: (842, 1191)})
    assert poppler.within_caps(info, max_pages=2, pixels=poppler.scaled_pixels(2000))
    # Only the pages that would be drawn are checked: a huge page after the cap is not.
    huge = poppler.PdfInfo(3, {1: (595, 842), 2: (595, 842), 3: (5001, 5001)})
    assert poppler.within_caps(huge, max_pages=2, pixels=poppler.scaled_pixels(2000))
    assert not poppler.within_caps(huge, max_pages=3, pixels=poppler.scaled_pixels(2000))
    assert not poppler.within_caps(poppler.PdfInfo(0, {}), max_pages=2, pixels=lambda size: 1)
    # 300 dpi on an A3 page is about 17 megapixels; 40 megapixels is the cap.
    assert poppler.within_caps(info, max_pages=2, pixels=lambda size: 40_000_000)
    assert not poppler.within_caps(info, max_pages=2, pixels=lambda size: 40_000_001)
    assert not poppler.within_caps(
        poppler.PdfInfo(2, {1: (595, 842)}), max_pages=2, pixels=lambda size: 1
    )


def test_render_listing_refuses_unusable_input(tmp_path, monkeypatch):
    monkeypatch.setattr(poppler, "tools", lambda: None)
    pdf = tmp_path / "copy.pdf"
    pdf.write_bytes(_PDF)
    caps = {
        "timeout": 5,
        "max_bytes": 100,
        "max_pages": 1,
        "longest_side": 2000,
        "jpeg_above_bytes": 1,
        "max_page_bytes": 1,
        "max_total_bytes": 1,
    }
    assert poppler.render_listing(pdf, **caps) is None
    monkeypatch.setattr(poppler, "tools", lambda: ("pdfinfo", "pdftoppm"))
    monkeypatch.setattr(poppler, "run_bounded", lambda *a, **k: None)
    assert poppler.render_listing(pdf, **caps) is None
    assert poppler.render_listing(pdf, **(caps | {"max_bytes": 4})) is None
    assert poppler.render_listing(tmp_path / "missing.pdf", **caps) is None
    assert poppler.render_listing(pdf, **(caps | {"longest_side": 10})) is None
