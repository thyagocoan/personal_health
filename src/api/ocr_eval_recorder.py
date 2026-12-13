"""The paid vision run on the synthetic OCR corpus (OCR_AGREEMENT 11.4 item 4, security M4).

Two steps, both reached as subcommands of ``api.ocr_eval``.

``render`` (inside ``phi-ocr`` with ``--network none``; needs poppler, and Tesseract for the
OCR side) draws every scan of the corpus with the dashboard's poppler path at the production
caps, writes the page images under ``<corpus>/pages/`` and a **render manifest** holding the
corpus seed, the generator version, the SHA-256 of the corpus manifest, of every scan PDF and
of every page image, and the OCR engine's candidate rows for each scan::

    python -m api.ocr_eval render --corpus /corpus --ocr pipeline

``render`` fails closed on the OCR side (TASK-047): ``--ocr pipeline`` is refused (exit 2) when
the effective engine is ``none`` (``ocr-engine-off``; in the ``phi-ocr`` image pass
``-e PHI_RUNTIME= -e PHI_OCR_ENGINE=tesseract``), when the local engine cannot run
(``ocr-engine-unavailable``) and when the ``ocr`` service does not answer
(``ocr-service-unreachable``). The manifest records the effective engine (``ocr_effective``).

``transcribe`` (on the host) sends each scan's page images once, with the production prompt,
model and provider policy, through ``openrouter_client.transcribe``, and appends one line per
scan to a result file::

    uv run --locked python -m api.ocr_eval transcribe --corpus C:/corpus \\
        --key-file <KEYFILE> --out <FILE> --reports 20 --variants standard --dry-run

What ``transcribe`` enforces:

- **Synthetic corpus only.** The corpus manifest must be exactly what the checkout's generator
  (``tests/fixtures/ocr_synthetic/generate.py``) writes for its seed, replayed without drawing.
  Every file's bytes are checked too (security review L-1): ``text.pdf`` is rebuilt exactly,
  and each scan PDF must have the SHA-256 the manifest records and be exactly the PDF the
  generator writes around the page images it holds, with the replayed speckle noise.
  The page directory must be inside the corpus. Every scan in the render manifest must be a
  scan file listed in the corpus manifest, with the same PDF hash, and every page image must
  have the hash the render manifest gives; the bytes are hashed when they are read for the
  send, and those bytes are what is sent.
- **Key from one file.** ``--key-file`` is the only key source: never the environment and
  never ``.env``. The key is never printed, logged or written; the file is left in place. A
  key file inside the checkout or any other git work tree is refused, so it can never be
  committed.
- **Measured scans only.** The gate counts a scan as measured only when its OCR reading in
  the render manifest was made by an engine and has candidate rows (``ocr_eval.ocr_measured``).
- **Budget.** Before each send the worst case of that send is reserved: ``MAX_ATTEMPTS``
  attempts (the client sends a scan at most twice) times the pages times
  ``--max-price-per-page``. The run stops, and says so in the file, when the spend so far plus
  that reservation would pass ``--budget-usd``. After the send the spend grows by the
  response's ``usage.cost`` when it is reported, plus the worst case of every other attempt;
  a send without a reported cost counts at its worst case. ``--budget-usd`` is capped at
  ``MAX_BUDGET_USD``, the owner's approval (O1), and covers every run on the same file.
- **Prices.** ``openrouter_client`` has no price lookup, so no catalogue is fetched; the
  per-page ceiling is ``--max-price-per-page``. Its default (``DEFAULT_MAX_PRICE_PER_PAGE``)
  bounds one attempt on one page of the default model at its highest listed price, output at
  ``MAX_OUTPUT_TOKENS`` included (see the constant). Another ``--model`` needs an explicit
  ceiling.
- **Resumable.** A scan already recorded as ``ok`` is never sent again. A failed scan is sent
  again only with ``--retry-failed``. A send whose result was never written (a crash) is
  recorded as ``interrupted`` at its worst case and treated as failed.
- **Stops early.** On a rejected key, on ``--max-failures`` failures in a row, on a reported
  cost above the ceiling, and, unless ``--no-stop-on-gate-fail``, as soon as the gate has
  failed (11.4 staging).

The result file holds JSON lines: a header (model, prompt version, render manifest hash, ...),
``send`` lines (a reservation written before each send), ``scan`` lines (scan ID, pages,
requests, status, served model, reported and counted cost, the model's rows of the synthetic
page, and the agreement outcome codes), ``interrupted``, ``stop`` and ``totals`` lines. It
holds no key, no response header, no generation or request ID, and never the unusable-flag
sentinel (an unusable flag is stored as ``flag: null`` with ``flag_unusable: true``).

``--dry-run`` does everything except the HTTP send: it checks the corpus, the render manifest,
every page hash and the key file (when given), builds every request against a fake transport
that answers with no rows, writes nothing, and prints the planned worst-case spend.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from . import (
    clinical_exams,
    ocr_eval,
    ocr_tesseract,
    openrouter_client,
    panel_crosscheck,
    pdf_render_poppler,
)

RENDER_FORMAT = "phi-ocr-render/1"
RESULT_FORMAT = "phi-ocr-vision-run/1"
RENDER_DIRECTORY = "pages"
RENDER_MANIFEST = "manifest.json"
CHECKOUT = Path(__file__).resolve().parents[2]
GENERATOR = CHECKOUT / "tests" / "fixtures" / "ocr_synthetic" / "generate.py"
# Owner decision O1 (12 December 2026): estimate about $21, at most $42, on the owner's key.
DEFAULT_BUDGET_USD = 42.0
MAX_BUDGET_USD = 42.0
# One attempt on one page of anthropic/claude-opus-5.5 at its highest listed endpoint price
# (anthropic/fast: $8 per M input tokens, $40 per M output tokens; the ZDR endpoints list $4
# and $20), checked 12 December 2026 at
# https://openrouter.ai/api/v1/models/anthropic/claude-opus-5.5/endpoints and
# https://openrouter.ai/api/v1/endpoints/zdr: MAX_OUTPUT_TOKENS (16,000) x $40/M = $0.64, which
# leaves $0.11 for about 13,750 input tokens (a 2,000 px page is about 5,000 image tokens).
DEFAULT_MAX_PRICE_PER_PAGE = 0.75
MAX_PRICE_PER_PAGE = 5.0
# `openrouter_client.transcribe` sends the pages at most twice (one retry).
MAX_ATTEMPTS = 2
DEFAULT_MAX_FAILURES = 3
# The design's estimate, $21 for 707 pages ($42 at the highest listed price); report only.
ESTIMATE_PER_PAGE_USD = (0.03, 0.06)
MAX_RENDER_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024 * 1024
_HEX64 = frozenset("0123456789abcdef")
_MEDIA = {"image/png": (".png", b"\x89PNG\r\n\x1a\n"), "image/jpeg": (".jpg", b"\xff\xd8\xff")}
_CANDIDATE_KEYS = (
    "exam_key",
    "name",
    "value",
    "unit",
    "reference_range",
    "printed_flag",
    "source_page",
    "date",
)
_FINDING_KEYS = (
    "kind",
    "extraction",
    "reason",
    "language",
    "number_style",
    "report_date",
    "method",
)
_DRY_RUN_KEY = "dry-run-placeholder-key-not-a-secret"  # noqa: S105, RUF100 - not a key


class RecorderError(Exception):
    """A refusal with a fixed code. It never carries a key, a file's content or a body."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def prompt_version() -> str:
    """A digest of everything that shapes the request except the pages and the model."""
    material = json.dumps(
        [
            openrouter_client.SYSTEM_PROMPT,
            openrouter_client.USER_PROMPT,
            openrouter_client.RESPONSE_SCHEMA,
            openrouter_client.PROVIDER_POLICY,
            openrouter_client.MAX_OUTPUT_TOKENS,
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return "sha256:" + sha256(material.encode("utf-8"))[:16]


# --------------------------------------------------------------------------- key file


def _in_work_tree(path: Path) -> bool:
    """True when `path` lies in this checkout or under any folder holding a `.git` entry.

    A folder that cannot be checked (`PermissionError` or any other `OSError`) counts as a
    work tree, so the key file is refused rather than read (fail closed).
    """
    try:
        checkout = CHECKOUT.resolve()
        if path == checkout or path.is_relative_to(checkout):
            return True
        return any((folder / ".git").exists() for folder in path.parents)
    except OSError:
        return True


def read_key_file(path: Path) -> str:
    """The key from a file holding nothing else; never `.env` or the launch script.

    A key file inside the checkout, or inside any other git work tree, is refused
    (`key-file-in-work-tree`) before it is read, so a temporary key file can never be
    committed.
    """
    if path.name.lower() in {".env", "launch-claude.ps1"}:
        raise RecorderError("key-file-refused")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise RecorderError("key-file-missing") from None
    if resolved == openrouter_client.DEFAULT_ENV_FILE.resolve() or resolved.suffix == ".ps1":
        raise RecorderError("key-file-refused")
    if _in_work_tree(resolved):
        raise RecorderError("key-file-in-work-tree")
    if not resolved.is_file():
        raise RecorderError("key-file-missing")
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(openrouter_client.MAX_KEY_FILE_BYTES + 1)
    except OSError:
        raise RecorderError("key-file-unreadable") from None
    if len(raw) > openrouter_client.MAX_KEY_FILE_BYTES:
        raise RecorderError("key-file-invalid")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RecorderError("key-file-invalid") from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or openrouter_client._KEY.fullmatch(lines[0]) is None:
        raise RecorderError("key-file-invalid")
    return lines[0]


# --------------------------------------------------------------------------- corpus checks


def load_generator(path: Path = GENERATOR):
    if not path.is_file():
        raise RecorderError("generator-missing")
    spec = importlib.util.spec_from_file_location("ocr_synthetic_generate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scan_truth(scan: dict) -> dict:
    found = {"file": scan.get("file")}
    if "footnotes" in scan:
        found |= {"footnotes": scan["footnotes"], "pages": scan.get("pages")}
    return found


def _listed_truth(scan: dict) -> dict:
    """A scan of `generator.truth(noise=True)` as the manifest lists it."""
    return {key: value for key, value in scan.items() if key not in ("rotation", "noise")}


def _read_corpus_file(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(clinical_exams.MAX_PDF_BYTES + 1)
    except OSError:
        raise RecorderError("scan-not-in-corpus") from None
    if len(data) > clinical_exams.MAX_PDF_BYTES:
        raise RecorderError("corpus-not-synthetic")
    return data


def _verify_files(corpus: Path, got: dict, want: dict, generator) -> None:
    """The bytes of one report's files are the generator's (security review L-1).

    `text.pdf` is rebuilt exactly from the printed lines. Each scan PDF must have the SHA-256
    the manifest records for it (else `scan-changed`) and be byte for byte the PDF the
    generator writes around the page images it holds, with the replayed speckle noise (else
    `corpus-not-synthetic`): another PDF, a real report included, is refused. A manifest
    without a scan hash (generator version 2 or older) is refused; generate the corpus again.
    """
    root = corpus.resolve()
    if _read_corpus_file(root / got["files"]["text"]) != generator.text_pdf(want["pages"]):
        raise RecorderError("corpus-not-synthetic")
    for scan, expected in zip(got["files"]["scans"], want["scans"], strict=True):
        digest = scan.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= _HEX64:
            raise RecorderError("corpus-not-synthetic")
        data = _read_corpus_file(root / scan["file"])
        if sha256(data) != digest:
            raise RecorderError("scan-changed")
        if not generator.is_scan(data, rotation=expected["rotation"], noise=expected["noise"]):
            raise RecorderError("corpus-not-synthetic")


def verify_synthetic(manifest: dict, generator=None, *, corpus: Path | None = None) -> None:
    """Refuse a corpus manifest that is not exactly the generator's output for its seed.

    The generator's random stream is replayed without drawing, so this needs no poppler. It
    compares every report's language, date, printed lines and rows, and the list of scan
    files (with the footnote marks of the footnote scan): a manifest that lists another file,
    or describes other content, is refused. With `corpus` it also checks the files' bytes
    (`_verify_files`, security review L-1); `load_corpus`, the path of every paid run, always
    passes it.
    """
    generator = generator or load_generator()
    reports = manifest["reports"]
    seed = manifest.get("seed")
    if type(seed) is not int:
        raise RecorderError("corpus-not-synthetic")
    scans = any(report["files"]["scans"] for report in reports)
    footnotes = any(
        ocr_eval.scan_group(scan) == "footnotes"
        for report in reports
        for scan in report["files"]["scans"]
    )
    expected = generator.truth(
        reports=len(reports), seed=seed, scans=scans, footnotes=footnotes, noise=True
    )
    for got, want in zip(reports, expected, strict=True):
        for key in ("id", "language", "collection_date", "pages", "rows"):
            if got.get(key) != want[key]:
                raise RecorderError("corpus-not-synthetic")
        if got["files"].get("text") != f"{want['id']}/text.pdf":
            raise RecorderError("corpus-not-synthetic")
        listed = [_listed_truth(scan) for scan in want["scans"]]
        if [_scan_truth(scan) for scan in got["files"]["scans"]] != listed:
            raise RecorderError("corpus-not-synthetic")
        if corpus is not None:
            _verify_files(corpus, got, want, generator)


def load_corpus(corpus: Path, *, synthetic_check: bool = True, generator=None):
    """The corpus manifest and its SHA-256, after `ocr_eval.load_manifest`'s path checks."""
    try:
        manifest = ocr_eval.load_manifest(corpus)
        raw = (corpus / "manifest.json").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        raise RecorderError("corpus-invalid") from None
    if synthetic_check:
        verify_synthetic(manifest, generator, corpus=corpus)
    return manifest, sha256(raw)


def corpus_scans(manifest: dict) -> dict[str, tuple[dict, dict]]:
    return {
        ocr_eval.scan_id(scan): (report, scan)
        for report in manifest["reports"]
        for scan in report["files"]["scans"]
    }


def _inside(root: Path, relative: object) -> Path:
    if not isinstance(relative, str) or not relative:
        raise RecorderError("page-outside-render")
    candidate = root / relative
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root) or candidate.is_symlink():
        raise RecorderError("page-outside-render")
    return resolved


def pages_directory(corpus: Path, pages: Path | None) -> Path:
    root = corpus.resolve()
    folder = (pages or root / RENDER_DIRECTORY).resolve()
    if folder == root or not folder.is_relative_to(root):
        raise RecorderError("pages-outside-corpus")
    return folder


def load_render(corpus: Path, folder: Path, manifest: dict, manifest_sha: str) -> tuple[dict, str]:
    """The render manifest and its SHA-256, checked against the corpus (M4)."""
    path = folder / RENDER_MANIFEST
    try:
        if path.stat().st_size > MAX_RENDER_MANIFEST_BYTES:
            raise RecorderError("render-manifest-invalid")
        raw = path.read_bytes()
        render = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        raise RecorderError("render-manifest-missing") from None
    except (OSError, ValueError):
        raise RecorderError("render-manifest-invalid") from None
    if (
        not isinstance(render, dict)
        or render.get("format") != RENDER_FORMAT
        or not isinstance(render.get("scans"), dict)
    ):
        raise RecorderError("render-manifest-invalid")
    if render.get("corpus_manifest_sha256") != manifest_sha or render.get("seed") != manifest.get(
        "seed"
    ):
        raise RecorderError("render-manifest-other-corpus")
    listed = corpus_scans(manifest)
    root = corpus.resolve()
    for identifier, entry in render["scans"].items():
        if identifier not in listed or not isinstance(entry, dict):
            raise RecorderError("scan-not-in-corpus")
        scan = listed[identifier][1]
        if entry.get("file") != scan["file"]:
            raise RecorderError("scan-not-in-corpus")
        try:
            pdf = (root / scan["file"]).read_bytes()
        except OSError:
            raise RecorderError("scan-not-in-corpus") from None
        if entry.get("pdf_sha256") != sha256(pdf):
            raise RecorderError("scan-changed")
        pages = entry.get("pages")
        if not isinstance(pages, list) or len(pages) > clinical_exams.RENDER_MAX_PAGES:
            raise RecorderError("render-manifest-invalid")
        for number, page in enumerate(pages, 1):
            if (
                not isinstance(page, dict)
                or page.get("number") != number
                or page.get("media_type") not in _MEDIA
                or not isinstance(page.get("sha256"), str)
                or len(page["sha256"]) != 64
                or not set(page["sha256"]) <= _HEX64
            ):
                raise RecorderError("render-manifest-invalid")
            _inside(folder, page.get("file"))
    return render, sha256(raw)


def page_images(folder: Path, entry: dict) -> list[clinical_exams.PageImage]:
    """Read a scan's page images; each must have the render manifest's hash (M4)."""
    images, total = [], 0
    for page in entry["pages"]:
        path = _inside(folder, page["file"])
        try:
            with path.open("rb") as handle:
                data = handle.read(clinical_exams.RENDER_PAGE_BYTES + 1)
        except OSError:
            raise RecorderError("page-missing") from None
        signature = _MEDIA[page["media_type"]][1]
        if (
            len(data) > clinical_exams.RENDER_PAGE_BYTES
            or not data.startswith(signature)
            or sha256(data) != page["sha256"]
        ):
            raise RecorderError("page-hash-mismatch")
        total += len(data)
        if total > clinical_exams.RENDER_TOTAL_BYTES:
            raise RecorderError("page-hash-mismatch")
        images.append(clinical_exams.PageImage(page["number"], page["media_type"], data))
    return images


# --------------------------------------------------------------------------- render


def ocr_findings(findings: dict) -> dict:
    """The parts of an OCR reading the agreement rule reads: candidate rows and the date."""
    kept = {key: findings.get(key) for key in _FINDING_KEYS if key in findings}
    kept["candidates"] = [
        {key: row[key] for key in _CANDIDATE_KEYS if key in row}
        for row in findings.get("candidates") or []
        if isinstance(row, dict)
    ]
    return kept


def _poppler_pages(raw: bytes, work: Path):
    return clinical_exams._render_with_poppler(raw, work, clinical_exams.RENDER_SECONDS)


def render(
    corpus: Path,
    *,
    ocr: str | None = "pipeline",
    force: bool = False,
    renderer: Callable | None = None,
    seconds: float = clinical_exams.OCR_SECONDS,
    emit: Callable[[str], None] = print,
) -> dict:
    """Draw every scan's pages and write the render manifest; nothing leaves the computer.

    Fail closed on the OCR side (TASK-047): with `pipeline`, a process whose effective engine
    is `none` (container mode without `PHI_OCR_ENGINE=tesseract` and a separate renderer, or
    `PHI_OCR_ENGINE=none`) is refused with `ocr-engine-off`, a local engine that cannot run
    with `ocr-engine-unavailable`, and an `ocr` service that does not answer with
    `ocr-service-unreachable` (at the first scan it leaves for entry by hand that way). A
    `tesseract:` engine needs Tesseract here. The effective engine is written to the manifest
    as `ocr_effective`. A refused render writes no manifest.
    """
    try:
        manifest = ocr_eval.load_manifest(corpus)
        manifest_raw = (corpus / "manifest.json").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        raise RecorderError("corpus-invalid") from None
    if ocr is not None and not re.fullmatch(ocr_eval._OCR_ENGINE, ocr):
        raise RecorderError("ocr-engine-invalid")
    effective = _effective_ocr(ocr)
    if renderer is None:
        if not pdf_render_poppler.can_render():
            raise RecorderError("poppler-missing")
        renderer = _poppler_pages
    run = ocr_eval.engine_runner(ocr) if ocr else None
    root = corpus.resolve()
    folder = pages_directory(root, None)
    target = folder / RENDER_MANIFEST
    if target.exists() and not force:
        raise RecorderError("render-exists")
    # Everything is drawn into a sibling folder and swapped in only when the whole render
    # succeeded, so a render refused partway (`--force` included) leaves the earlier render
    # exactly as it was, or no render at all.
    staging = Path(tempfile.mkdtemp(prefix=".pages-render-", dir=root))
    try:
        summary = _render_into(
            staging, root, manifest, manifest_raw, ocr, effective, renderer, run, seconds
        )
        _swap_in(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    emit(json.dumps(summary))
    return summary


def _swap_in(staging: Path, folder: Path) -> None:
    """Replace `folder` with `staging`; the earlier folder is removed only after the swap."""
    old = None
    if folder.exists():
        old = folder.with_name(f".pages-old-{os.urandom(6).hex()}")
        os.replace(folder, old)
    try:
        os.replace(staging, folder)
    except OSError:
        if old is not None:
            os.replace(old, folder)
        raise
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


def _render_into(
    folder: Path,
    root: Path,
    manifest: dict,
    manifest_raw: bytes,
    ocr: str | None,
    effective: dict | None,
    renderer: Callable,
    run: Callable | None,
    seconds: float,
) -> dict:
    """Draw every scan into `folder` and write its render manifest there; the summary."""
    target = folder / RENDER_MANIFEST
    scans, pages_drawn, failed = {}, 0, 0
    with tempfile.TemporaryDirectory(prefix="ph-ocr-render-") as temporary:
        work = Path(temporary)
        for report in manifest["reports"]:
            for scan in report["files"]["scans"]:
                identifier = ocr_eval.scan_id(scan)
                pdf = root / scan["file"]
                raw = pdf.read_bytes()
                result = renderer(raw, work)
                entries = []
                if result is not None:
                    pages, total = result
                    (folder / identifier).mkdir(parents=True, exist_ok=True)
                    for page in pages:
                        name = f"{identifier}/page-{page.number}{_MEDIA[page.media_type][0]}"
                        (folder / name).write_bytes(page.data)
                        entries.append(
                            {
                                "number": page.number,
                                "media_type": page.media_type,
                                "file": name,
                                "sha256": sha256(page.data),
                                "bytes": len(page.data),
                            }
                        )
                else:
                    total = None
                    failed += 1
                pages_drawn += len(entries)
                found = None
                if run is not None:
                    _, reading, _ = run(pdf, report, seconds, work)
                    found = ocr_findings(reading)
                    if found.get("reason") == "ocr-unavailable":
                        raise RecorderError("ocr-service-unreachable")
                scans[identifier] = {
                    "file": scan["file"],
                    "pdf_sha256": sha256(raw),
                    "pages_total": total,
                    "pages": entries,
                    "ocr": found,
                }
    document = {
        "format": RENDER_FORMAT,
        "created_at": _now(),
        "corpus_manifest_sha256": sha256(manifest_raw),
        "seed": manifest.get("seed"),
        "generator": manifest.get("generator", 1),
        "renderer": {
            "name": "poppler",
            "longest_side": clinical_exams.RENDER_LONGEST_SIDE,
            "max_pages": clinical_exams.RENDER_MAX_PAGES,
            "jpeg_above_bytes": clinical_exams.RENDER_JPEG_ABOVE_BYTES,
            "jpeg_quality": pdf_render_poppler.JPEG_QUALITY,
        },
        "ocr_engine": ocr,
        "ocr_effective": effective,
        "scans": scans,
    }
    partial = target.with_name(target.name + ".partial")
    partial.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    os.replace(partial, target)
    summary = {
        "scans": len(scans),
        "pages": pages_drawn,
        "render_failed": failed,
        "ocr": ocr,
        "ocr_effective": effective,
        "ocr_not_measured": sum(not ocr_eval.ocr_measured(entry["ocr"]) for entry in scans.values())
        if ocr
        else None,
    }
    return summary


def _effective_ocr(ocr: str | None) -> dict | None:
    """The OCR engine a render will use, or RecorderError when it would read nothing."""
    if ocr is None:
        return None
    if ocr == "pipeline":
        effective = ocr_eval.pipeline_ocr()
        if effective["engine"] == "none":
            raise RecorderError("ocr-engine-off")
        if effective["available"] is False:
            raise RecorderError("ocr-engine-unavailable")
        return effective
    if not ocr_tesseract.available():
        raise RecorderError("ocr-engine-unavailable")
    return {"engine": "tesseract", "service": False, "available": True}


# --------------------------------------------------------------------------- result file


def stored_row(row: dict) -> dict:
    """A transcription row as written: the unusable-flag sentinel is never stored (L1)."""
    flag = row.get("flag")
    unusable = flag == openrouter_client.FLAG_UNUSABLE
    return {
        "page": row.get("page"),
        "name": row.get("name"),
        "value": row.get("value"),
        "unit": row.get("unit"),
        "reference": row.get("reference"),
        "flag": None if unusable else flag,
        "flag_unusable": unusable,
        "date": row.get("date"),
        "section": row.get("section"),
    }


def restored_row(row: dict) -> dict:
    """A stored row as the agreement rule reads it, with an unusable flag unusable again."""
    found = {key: row.get(key) for key in ("page", "name", "value", "unit", "reference")}
    found["flag"] = openrouter_client.FLAG_UNUSABLE if row.get("flag_unusable") else row.get("flag")
    found["date"] = row.get("date")
    found["section"] = row.get("section")
    return found


def read_lines(path: Path) -> list[dict]:
    """The result file's lines; a final line cut short by a crash is ignored."""
    try:
        if path.stat().st_size > MAX_RESULT_BYTES:
            raise RecorderError("result-file-invalid")
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        raise RecorderError("result-file-invalid") from None
    raw = text.split("\n")
    lines = []
    for index, line in enumerate(raw):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            if index == len(raw) - 1:
                break  # the last write never finished
            raise RecorderError("result-file-invalid") from None
        if not isinstance(value, dict):
            raise RecorderError("result-file-invalid")
        lines.append(value)
    if lines and (lines[0].get("type") != "header" or lines[0].get("format") != RESULT_FORMAT):
        raise RecorderError("result-file-invalid")
    return lines


class RunState:
    """Spend and the latest result per scan, rebuilt from the result file."""

    def __init__(self, lines: list[dict]):
        self.header = lines[0] if lines else None
        self.results: dict[str, dict] = {}
        self.reported = 0.0
        self.counted = 0.0
        self.pending: dict[str, dict] = {}
        for line in lines[1:]:
            kind = line.get("type")
            if kind == "send":
                if line["scan"] in self.pending:
                    self._interrupt(self.pending[line["scan"]])
                self.pending[line["scan"]] = line
            elif kind in {"scan", "interrupted"}:
                self.pending.pop(line["scan"], None)
                self.add(line)

    def _interrupt(self, send: dict) -> dict:
        line = {
            "type": "interrupted",
            "scan": send["scan"],
            "group": send.get("group"),
            "pages": send.get("pages"),
            "status": "interrupted",
            "requests": None,
            "cost_reported_usd": None,
            "cost_counted_usd": send["worst_case_usd"],
        }
        self.add(line)
        return line

    def interrupt_pending(self) -> list[dict]:
        """Sends that have no result: counted at their worst case and marked interrupted."""
        lines = [self._interrupt(send) for send in self.pending.values()]
        self.pending = {}
        return lines

    def add(self, line: dict) -> None:
        self.results[line["scan"]] = line
        self.counted += float(line.get("cost_counted_usd") or 0.0)
        if line.get("cost_reported_usd") is not None:
            self.reported += float(line["cost_reported_usd"])

    @property
    def spent(self) -> float:
        return self.counted + sum(float(send["worst_case_usd"]) for send in self.pending.values())


def _trim_unfinished(path: Path) -> None:
    """Drop a last line that a crash left unfinished, so the next line starts cleanly. Its
    `send` line stays, so the send is still counted (as interrupted, at its worst case)."""
    try:
        with path.open("r+b") as handle:
            data = handle.read()
            if data and not data.endswith(b"\n"):
                handle.truncate(data.rfind(b"\n") + 1)
    except FileNotFoundError:
        return


def _append(path: Path, line: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def recorded_readings(path: Path) -> dict[str, tuple[list[dict], list[int]]]:
    """The latest `ok` transcription per scan ID, as rows and the pages sent (for replays)."""
    state = RunState(read_lines(path))
    return {
        identifier: ([restored_row(row) for row in line["rows"]], list(line["pages_sent"]))
        for identifier, line in state.results.items()
        if line.get("status") == "ok" and isinstance(line.get("rows"), list)
    }


def counted_cost(requests: int, reported: float | None, worst_attempt: float) -> float:
    """The spend counted for one send: the reported cost of the response that was read, or
    its worst case when none was reported, plus the worst case of every other attempt."""
    if requests <= 0:
        return 0.0
    first = worst_attempt if reported is None else reported
    return round(first + (requests - 1) * worst_attempt, 6)


def totals(state: RunState, manifest: dict, render_manifest: dict, budget: float) -> dict:
    """Spend, scans and the gate of OCR_AGREEMENT 11.4 from the latest result per scan.

    A scan counts as measured only when its send is `ok` and its OCR reading in the render
    manifest is one `ocr_eval.ocr_measured` accepts: a reading by hand, `ocr-unavailable`, or
    one with no candidate row is scored but never measured (TASK-047), so a gate over it reads
    `not-measured`, never `pass`. `scans.ocr_not_measured` counts those scans.
    """
    statuses = Counter(line.get("status") for line in state.results.values())
    scored, measured, pages_known, reported_known = [], Counter(), 0, 0.0
    unmeasured = 0
    readings = render_manifest.get("scans") if isinstance(render_manifest, dict) else None
    readings = readings if isinstance(readings, dict) else {}
    for identifier, line in state.results.items():
        if line.get("status") != "ok":
            continue
        if line.get("requests") == 1 and line.get("cost_reported_usd") is not None:
            pages_known += line["pages"]
            reported_known += line["cost_reported_usd"]
        if line.get("agreement") is not None:
            scored.append({"group": line["group"], "counts": line["agreement"]["counts"]})
            entry = readings.get(identifier)
            if isinstance(entry, dict) and ocr_eval.ocr_measured(entry.get("ocr")):
                measured[line["group"]] += 1
            else:
                unmeasured += 1
    agreement = ocr_eval.agreement_totals(scored)
    if render_manifest.get("ocr_engine"):
        verdict = ocr_eval.gate(agreement, ocr_eval.expected_scans(manifest), measured)
    else:
        verdict = {"verdict": "not-measured", "reason": "no-ocr-readings"}
    return {
        "type": "totals",
        "at": _now(),
        "spent": {
            "reported_usd": round(state.reported, 6),
            "worst_case_usd": round(state.spent - state.reported, 6),
            "total_usd": round(state.spent, 6),
        },
        "budget_usd": budget,
        "scans": {
            "recorded": len(state.results),
            "ok": statuses.get("ok", 0),
            "failed": sum(count for status, count in statuses.items() if status != "ok"),
            "statuses": dict(statuses),
            "expected": ocr_eval.expected_scans(manifest),
            "ocr_not_measured": unmeasured,
        },
        "cost_per_page_reported_usd": (
            round(reported_known / pages_known, 6) if pages_known else None
        ),
        "agreement": agreement,
        "gate": verdict,
    }


# --------------------------------------------------------------------------- transcribe


def _dry_run_transport(request: openrouter_client.Request) -> openrouter_client.Response:
    if request.host != openrouter_client.HOST or request.path != openrouter_client.PATH:
        raise ValueError("unexpected destination")
    content = json.dumps({"rows": []})
    body = {"model": "dry-run/none", "choices": [{"message": {"content": content}}]}
    return openrouter_client.Response(200, json.dumps(body).encode())


def _plan(manifest: dict, render_manifest: dict, reports: int | None, variants: str):
    chosen = manifest["reports"][:reports] if reports else manifest["reports"]
    for report in chosen:
        for scan in ocr_eval.selected_scans(report, variants):
            identifier = ocr_eval.scan_id(scan)
            entry = render_manifest["scans"].get(identifier)
            yield report, scan, identifier, entry


def _header(model, manifest, manifest_sha, render_manifest, render_sha) -> dict:
    return {
        "type": "header",
        "format": RESULT_FORMAT,
        "created_at": _now(),
        "model": model,
        "prompt_version": prompt_version(),
        "max_output_tokens": openrouter_client.MAX_OUTPUT_TOKENS,
        "provider": dict(openrouter_client.PROVIDER_POLICY),
        "corpus_manifest_sha256": manifest_sha,
        "render_manifest_sha256": render_sha,
        "renderer": render_manifest.get("renderer"),
        "ocr_engine": render_manifest.get("ocr_engine"),
        "ocr_effective": render_manifest.get("ocr_effective"),
        "seed": manifest.get("seed"),
        "generator": manifest.get("generator", 1),
    }


_MATCHING = (
    "format",
    "model",
    "prompt_version",
    "corpus_manifest_sha256",
    "render_manifest_sha256",
)


def transcribe(
    corpus: Path,
    *,
    out: Path,
    key_file: Path | None,
    pages: Path | None = None,
    budget: float = DEFAULT_BUDGET_USD,
    max_price_per_page: float = DEFAULT_MAX_PRICE_PER_PAGE,
    model: str = openrouter_client.DEFAULT_MODEL,
    reports: int | None = None,
    variants: str = "all",
    retry_failed: bool = False,
    max_failures: int = DEFAULT_MAX_FAILURES,
    stop_on_gate_fail: bool = True,
    dry_run: bool = False,
    transport: openrouter_client.Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] | None = None,
    generator=None,
    emit: Callable[[str], None] = print,
) -> dict:
    """Run (or plan, with `dry_run`) the paid transcription of the selected scans."""
    if not 0 < budget <= MAX_BUDGET_USD:
        raise RecorderError("budget-invalid")
    if not 0 < max_price_per_page <= MAX_PRICE_PER_PAGE:
        raise RecorderError("price-invalid")
    if openrouter_client._MODEL.fullmatch(model) is None:
        raise RecorderError("model-invalid")
    if (
        variants not in {"all", *ocr_eval.GROUPS}
        and not variants.replace("-", "").replace(".", "").isalnum()
    ):
        raise RecorderError("variants-invalid")
    if key_file is None and not dry_run:
        raise RecorderError("key-file-missing")
    key = read_key_file(key_file) if key_file is not None else None
    if dry_run:
        key, transport = _DRY_RUN_KEY, _dry_run_transport
    config = openrouter_client.Config(key, model)
    del key

    manifest, manifest_sha = load_corpus(corpus, generator=generator)
    folder = pages_directory(corpus, pages)
    render_manifest, render_sha = load_render(corpus, folder, manifest, manifest_sha)
    plan = list(_plan(manifest, render_manifest, reports, variants))
    if not plan:
        raise RecorderError("nothing-selected")
    # Every selected page is checked before anything is sent, and again when it is sent.
    for _, _, _, entry in plan:
        if entry is not None:
            page_images(folder, entry)

    header = _header(model, manifest, manifest_sha, render_manifest, render_sha)
    # One run per result file: the lock is taken before the file is read.
    lock = out.with_name(out.name + ".lock")
    if not dry_run:
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise RecorderError("result-file-locked") from None
        os.close(descriptor)
    try:
        lines = read_lines(out)
        if lines and any(lines[0].get(name) != header[name] for name in _MATCHING):
            raise RecorderError("result-file-other-run")
        state = RunState(lines)
        if not dry_run:
            _trim_unfinished(out)
            if not lines:
                _append(out, header)
            for line in state.interrupt_pending():
                _append(out, line)
        result = _run(
            plan,
            state,
            config=config,
            folder=folder,
            out=out,
            manifest=manifest,
            render_manifest=render_manifest,
            budget=budget,
            max_price_per_page=max_price_per_page,
            retry_failed=retry_failed,
            max_failures=max_failures,
            stop_on_gate_fail=stop_on_gate_fail,
            dry_run=dry_run,
            transport=transport,
            clock=clock,
            pause=pause,
            emit=emit,
        )
    finally:
        if not dry_run:
            lock.unlink(missing_ok=True)
    return result


def _run(
    plan,
    state: RunState,
    *,
    config,
    folder,
    out,
    manifest,
    render_manifest,
    budget,
    max_price_per_page,
    retry_failed,
    max_failures,
    stop_on_gate_fail,
    dry_run,
    transport,
    clock,
    pause,
    emit,
) -> dict:
    write = (lambda line: None) if dry_run else (lambda line: _append(out, line))
    measure = bool(render_manifest.get("ocr_engine"))
    skipped, not_rendered, to_send, pages_to_send = 0, 0, 0, 0
    planned, fits, simulated = 0.0, 0, state.spent
    failures_in_row = 0
    stopped = None
    for report, scan, identifier, entry in plan:
        previous = state.results.get(identifier)
        if previous is not None and (previous.get("status") == "ok" or not retry_failed):
            skipped += 1
            continue
        if entry is None or not entry["pages"]:
            not_rendered += 1
            continue
        count = len(entry["pages"])
        worst_attempt = round(count * max_price_per_page, 6)
        worst_send = round(MAX_ATTEMPTS * worst_attempt, 6)
        if dry_run:
            to_send += 1
            pages_to_send += count
            planned += worst_send
            if simulated + worst_send <= budget:
                simulated += worst_send
                fits += 1
        elif state.spent + worst_send > budget:
            stopped = {"reason": "budget", "next_worst_case_usd": worst_send}
            break
        images = page_images(folder, entry)
        group = ocr_eval.scan_group(scan)
        write(
            {
                "type": "send",
                "scan": identifier,
                "group": group,
                "pages": count,
                "worst_case_usd": worst_send,
                "at": _now(),
            }
        )
        rows, served, stop_after = None, None, None
        try:
            reading = openrouter_client.transcribe(
                config,
                images,
                deadline=clock() + openrouter_client.TOTAL_SECONDS,
                transport=transport,
                clock=clock,
                pause=pause,
            )
            status, requests, reported = "ok", reading.requests, reading.cost
            rows, served = panel_crosscheck._without_nul(reading.rows), reading.model
        except openrouter_client.ProviderFailure as failure:
            status, requests, reported = failure.reason, failure.requests, failure.cost
        except Exception:  # noqa: BLE001 - counted at its worst case; no text is kept
            status, requests, reported = "error-internal", MAX_ATTEMPTS, None
            stop_after = "error"
        if dry_run:
            continue
        counted = counted_cost(requests, reported, worst_attempt)
        pages_sent = [image.number for image in images]
        agreement = None
        if status == "ok" and measure:
            agreement = ocr_eval.score_agreement(report, entry.get("ocr"), rows, pages_sent)
        line = {
            "type": "scan",
            "scan": identifier,
            "group": group,
            "report": report["id"],
            "pages": count,
            "pages_sent": pages_sent,
            "requests": requests,
            "status": status,
            "model": served,
            "cost_reported_usd": reported,
            "cost_counted_usd": counted,
            "worst_case_attempt_usd": worst_attempt,
            "rows": [stored_row(row) for row in rows] if rows is not None else None,
            "agreement": agreement,
            "at": _now(),
        }
        write(line)
        state.add(line)
        emit(
            json.dumps(
                {
                    "scan": identifier,
                    "status": status,
                    "pages": count,
                    "requests": requests,
                    "counted_usd": counted,
                    "spent_usd": round(state.spent, 6),
                }
            )
        )
        failures_in_row = 0 if status == "ok" else failures_in_row + 1
        if stop_after:
            stopped = {"reason": stop_after}
        elif status == "provider-rejected-key":
            stopped = {"reason": "key-rejected"}
        elif reported is not None and reported > worst_attempt:
            stopped = {"reason": "price-ceiling-exceeded"}
        elif failures_in_row >= max_failures:
            stopped = {"reason": "failures"}
        elif stop_on_gate_fail and measure:
            running = totals(state, manifest, render_manifest, budget)
            if running["gate"]["verdict"] == "fail":
                stopped = {"reason": "gate-failed"}
        if stopped:
            break

    if dry_run:
        summary = {
            "dry_run": True,
            "price_source": "--max-price-per-page (openrouter_client has no price lookup)",
            "max_price_per_page_usd": max_price_per_page,
            "attempts_per_send": MAX_ATTEMPTS,
            "scans_selected": len(plan),
            "scans_already_recorded": skipped,
            "scans_not_rendered": not_rendered,
            "scans_to_send": to_send,
            "pages_to_send": pages_to_send,
            "recorded_spend_usd": round(state.spent, 6),
            "budget_usd": budget,
            "worst_case_usd": round(planned, 6),
            "scans_within_budget_at_worst_case": fits,
            "estimate_usd": [round(pages_to_send * rate, 2) for rate in ESTIMATE_PER_PAGE_USD],
        }
        emit(json.dumps(summary))
        return summary
    if stopped:
        stopped = {
            "type": "stop",
            **stopped,
            "spent_usd": round(state.spent, 6),
            "budget_usd": budget,
            "at": _now(),
        }
        write(stopped)
    summary = totals(state, manifest, render_manifest, budget)
    summary["stopped"] = stopped["reason"] if stopped else None
    summary["scans"]["skipped_this_run"] = skipped
    summary["scans"]["not_rendered"] = not_rendered
    write(summary)
    emit(json.dumps(summary))
    return summary


# --------------------------------------------------------------------------- command line


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m api.ocr_eval", description=__doc__.split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    drawing = commands.add_parser("render", help="draw pages and OCR readings (no network)")
    drawing.add_argument("--corpus", type=Path, required=True)
    drawing.add_argument("--ocr", default="pipeline", help="pipeline, tesseract:..., or none")
    drawing.add_argument("--seconds", type=float, default=clinical_exams.OCR_SECONDS)
    drawing.add_argument("--force", action="store_true", help="replace an earlier render")
    sending = commands.add_parser("transcribe", help="the paid vision run (host)")
    sending.add_argument("--corpus", type=Path, required=True)
    sending.add_argument("--pages", type=Path, help="default <corpus>/pages")
    sending.add_argument("--key-file", type=Path)
    sending.add_argument("--out", type=Path, required=True)
    sending.add_argument("--budget-usd", type=float, default=DEFAULT_BUDGET_USD)
    sending.add_argument("--max-price-per-page", type=float)
    sending.add_argument("--model", default=openrouter_client.DEFAULT_MODEL)
    sending.add_argument("--reports", type=_positive_int)
    sending.add_argument("--variants", default="all")
    sending.add_argument("--retry-failed", action="store_true")
    sending.add_argument("--max-failures", type=_positive_int, default=DEFAULT_MAX_FAILURES)
    sending.add_argument("--no-stop-on-gate-fail", action="store_true")
    sending.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "render":
            if not 0 < arguments.seconds <= 600:
                parser.error("--seconds must be between 0 and 600")
            render(
                arguments.corpus,
                ocr=None if arguments.ocr == "none" else arguments.ocr,
                force=arguments.force,
                seconds=arguments.seconds,
            )
            return 0
        price = arguments.max_price_per_page
        if price is None:
            if arguments.model != openrouter_client.DEFAULT_MODEL:
                raise RecorderError("price-needed-for-model")
            price = DEFAULT_MAX_PRICE_PER_PAGE
        summary = transcribe(
            arguments.corpus,
            out=arguments.out,
            key_file=arguments.key_file,
            pages=arguments.pages,
            budget=arguments.budget_usd,
            max_price_per_page=price,
            model=arguments.model,
            reports=arguments.reports,
            variants=arguments.variants,
            retry_failed=arguments.retry_failed,
            max_failures=arguments.max_failures,
            stop_on_gate_fail=not arguments.no_stop_on_gate_fail,
            dry_run=arguments.dry_run,
        )
    except RecorderError as error:
        print(json.dumps({"error": error.code}), file=sys.stderr)
        return 2
    return 0 if summary.get("dry_run") or summary.get("stopped") in {None, "gate-failed"} else 3
