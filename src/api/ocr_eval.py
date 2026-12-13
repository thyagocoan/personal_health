"""OCR comparison on the synthetic corpus (CONT-11 tool, CONT-12 gate).

Reads a corpus made by ``tests/fixtures/ocr_synthetic/generate.py`` and runs each engine on
it the way the dashboard would: the engine's page text goes through
``clinical_exams.ocr_rows`` and ``classify_exam_text``, and the candidate rows are compared
with the generator's ground truth. Engines::

    text                         pdftotext on the text-layer PDFs (layout, then content order)
    windows:<pt-BR|en-US|report> scripts/ocr_windows_pdf.ps1 on the scans (Windows host)
    tesseract:<por|eng|por+eng|report>:<3|4|6>
                                 api.ocr_tesseract on the scans (container)
    pipeline                     clinical_exams.inspect_pdf_path on the scans, as configured
    agree:<ocr>+<reader>         rule `scan-strict` (OCR_AGREEMENT 11.4 item 3): the OCR engine
                                 `pipeline` or `tesseract:...` against a second reading, which is
                                 `oracle` (the truth), `echo` (the OCR rows themselves) or
                                 `recorded:<file>` (a vision run of `ocr_eval_recorder`)

``report`` uses each report's own language. For every engine the output has, per field (exam,
value, unit, range, flag, collection date): the truth count, correct, wrong and missing
counts with precision and recall (`range` is compared with `ocr_agreement.ranges_agree`;
`range_exact` keeps the character-exact count of CONT-12); rows the report did not print; the document character
error rate; and seconds per page. Everything printed is a count, and the corpus is
synthetic::

    python -m api.ocr_eval --corpus /corpus --engine tesseract:report:4 --engine text
    python -m api.ocr_eval --corpus C:/corpus --engine windows:report --markdown

An ``agree:`` engine reports, per scan group (the six standard scans and the footnote scan):
rows accepted, wrong values accepted, rows accepted wrong in any compared field, accepted
recall, rows to type by hand, AI-only rows, and the gate verdict of OCR_AGREEMENT 11.4.

``--variants`` takes ``all``, ``standard``, ``footnotes`` or a scan suffix such as ``300-0.0``.
The paid recorder's ``render`` and ``transcribe`` steps are subcommands; see
``api.ocr_eval_recorder``.

``--details FILE`` also writes, per document and engine, the counts and a SHA-256 of the
candidate rows, so two runs (Windows poppler against trixie poppler) can be compared with
``--compare A B``.
"""

import argparse
import hashlib
import json
import re
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from . import clinical_exams, ocr_agreement, ocr_tesseract, panel_crosscheck

FORMAT = "phi-ocr-synthetic/1"
MANIFEST_BYTES = 16 * 1024 * 1024
MAX_REPORTS = 1000
FIELDS = ("exam", "value", "unit", "range", "range_exact", "flag", "date")
_ROW_FIELDS = {
    "value": "value",
    "unit": "unit",
    "range": "reference_range",
    "range_exact": "reference_range",
    "flag": "printed_flag",
}
_TESSERACT_LANGUAGES = {"pt-BR": "por", "en-US": "eng"}
_OCR_ENGINE = r"pipeline|tesseract:(?:por|eng|por\+eng|eng\+por|report):[346]"
_ENGINE = re.compile(rf"text|windows:(?:pt-BR|en-US|report)|{_OCR_ENGINE}")
_AGREE = re.compile(rf"agree:(?P<ocr>{_OCR_ENGINE})\+(?P<reader>oracle|echo|recorded:(?P<file>.+))")
# OCR_AGREEMENT 11.4: on the standard scans at most 1 wrong value and at most 1 row wrong in
# any compared field (L5); on the footnote scans no wrong value (H1).
GROUPS = ("standard", "footnotes")
GATE_LIMITS = {"standard": {"wrong_value": 1, "wrong_any": 1}, "footnotes": {"wrong_value": 0}}
CHECKED_FIELDS = ("exam", "value", "unit", "range", "flag", "date")


# --------------------------------------------------------------------------- measures


def edit_distance(first: str, second: str) -> int:
    """Levenshtein distance by Hyyrö's bit-parallel method, fast enough for whole pages."""
    if not first:
        return len(second)
    if not second:
        return len(first)
    masks: dict[str, int] = {}
    for index, character in enumerate(first):
        masks[character] = masks.get(character, 0) | (1 << index)
    length = len(first)
    every = (1 << length) - 1
    top = 1 << (length - 1)
    positive, negative, score = every, 0, length
    for character in second:
        equal = masks.get(character, 0)
        vertical = equal | negative
        horizontal = (((equal & positive) + positive) ^ positive) | equal
        up = negative | (~(horizontal | positive) & every)
        down = positive & horizontal
        if up & top:
            score += 1
        elif down & top:
            score -= 1
        up = ((up << 1) | 1) & every
        down = (down << 1) & every
        positive = down | (~(vertical | up) & every)
        negative = up & vertical
    return score


def normalise(text: str) -> str:
    """Lines with single spaces and no blank lines; pages joined as lines."""
    lines = (" ".join(line.split()) for line in text.replace("\f", "\n").splitlines())
    return "\n".join(line for line in lines if line)


def _same(value: object) -> str:
    return " ".join(str(value or "").split())


def _matches(field: str, expected: str, got: str, row: dict) -> bool:
    if field == "range":
        return bool(got) and ocr_agreement.ranges_agree(expected, got, _same(row.get("unit")))
    return got == expected


def score_document(truth: dict, findings: dict) -> dict:
    """Per-field outcome counts for one document against its ground truth."""
    counts = {field: Counter() for field in FIELDS}
    found: dict[str, dict] = {}
    unexpected = 0
    for row in findings.get("candidates") or []:
        key = row.get("exam_key")
        if key in found:
            unexpected += 1
        else:
            found[key] = row
    printed = {row["exam_key"] for row in truth["rows"]}
    unexpected += sum(1 for key in found if key not in printed)
    for row in truth["rows"]:
        candidate = found.get(row["exam_key"])
        counts["exam"]["truth"] += 1
        counts["exam"]["correct" if candidate else "missing"] += 1
        for field, source in _ROW_FIELDS.items():
            expected = _same(row.get(source))
            got = _same(candidate.get(source)) if candidate else ""
            if expected:
                counts[field]["truth"] += 1
            if expected and _matches(field, expected, got, row):
                counts[field]["correct"] += 1
            elif got:
                counts[field]["wrong"] += 1
            elif expected:
                counts[field]["missing"] += 1
    counts["exam"]["wrong"] += unexpected
    date = findings.get("report_date")
    counts["date"]["truth"] += 1
    if date == truth["collection_date"]:
        counts["date"]["correct"] += 1
    elif date:
        counts["date"]["wrong"] += 1
    else:
        counts["date"]["missing"] += 1
    return {field: dict(values) for field, values in counts.items()}


def candidates_digest(findings: dict) -> str:
    rows = [
        {key: row.get(key) for key in ("exam_key", "value", "unit", "reference_range")}
        | {"flag": row.get("printed_flag"), "page": row.get("source_page")}
        for row in findings.get("candidates") or []
    ]
    payload = json.dumps(
        {"kind": findings.get("kind"), "date": findings.get("report_date"), "rows": rows},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarise(results: list[dict]) -> dict:
    """Totals, precision and recall per field, CER and the median seconds per page."""
    totals = {field: Counter() for field in FIELDS}
    edits = characters = pages_read = pages_total = 0
    per_page = []
    for result in results:
        for field in FIELDS:
            totals[field].update(result["fields"][field])
        edits += result["edits"]
        characters += result["characters"]
        pages_read += result["pages_read"]
        pages_total += result["pages_total"]
        if result["pages_read"]:
            per_page.append(result["seconds"] / result["pages_read"])
    fields = {}
    for field, counts in totals.items():
        correct, wrong = counts["correct"], counts["wrong"]
        fields[field] = {
            "truth": counts["truth"],
            "correct": correct,
            "wrong": wrong,
            "missing": counts["missing"],
            "precision": round(correct / (correct + wrong), 4) if correct + wrong else None,
            "recall": round(correct / counts["truth"], 4) if counts["truth"] else None,
        }
    return {
        "documents": len(results),
        "lab_documents": sum(1 for result in results if result["kind"] == "lab"),
        "pages_read": pages_read,
        "pages_total": pages_total,
        "fields": fields,
        "wrong_value_candidates": fields["value"]["wrong"],
        "unexpected_rows": totals["exam"]["wrong"],
        "cer": round(edits / characters, 4) if characters else None,
        "median_seconds_per_page": round(statistics.median(per_page), 3) if per_page else None,
    }


# --------------------------------------------------------------------------- agreement


def scan_id(scan: dict) -> str:
    """The corpus-relative scan file without `.pdf`, as `r001/scan-300-0.0`."""
    return scan["file"].removesuffix(".pdf")


def scan_group(scan: dict) -> str:
    return "footnotes" if scan.get("footnotes") is not None else "standard"


def selected_scans(report: dict, variants: str) -> list[dict]:
    """The report's scans for `--variants`: all, standard, footnotes or a file-name suffix."""
    scans = report["files"]["scans"]
    if variants == "all":
        return list(scans)
    if variants in GROUPS:
        return [scan for scan in scans if scan_group(scan) == variants]
    return [scan for scan in scans if Path(scan["file"]).stem.endswith(variants)]


def printed_date(iso: str) -> str:
    """An ISO date as the synthetic reports print it (day first)."""
    year, month, day = iso.split("-")
    return f"{day}/{month}/{year}"


def oracle_rows(report: dict, pages: list[int]) -> list[dict]:
    """The generator's truth as a transcription: what a perfect second reading would return."""
    rows = []
    by_page: dict[int, int] = {}
    for row in report["rows"]:
        position = by_page.get(row["page"], 0)
        by_page[row["page"]] = position + 1
        if row["page"] not in pages:
            continue
        # The row's printed line: six heading lines, then one line per row in order.
        name = report["pages"][row["page"] - 1][6 + position][0]
        rows.append(
            {
                "page": row["page"],
                "name": name,
                "value": row["value"],
                "unit": row["unit"],
                "reference": row["reference_range"] or None,
                "flag": row["printed_flag"] or None,
                "date": printed_date(report["collection_date"]),
                "section": None,
            }
        )
    return rows


def echo_rows(findings: dict, pages: list[int]) -> list[dict]:
    """The OCR candidates as the second reading: shows what agreement is worth without
    independence (11.4 item 3; expected: the OCR engine's own wrong values are accepted)."""
    date = findings.get("report_date")
    rows = []
    for candidate in findings.get("candidates") or []:
        if not isinstance(candidate, dict) or candidate.get("source_page") not in pages:
            continue
        rows.append(
            {
                "page": candidate["source_page"],
                "name": str(candidate.get("name") or ""),
                "value": str(candidate.get("value") or ""),
                "unit": str(candidate.get("unit") or ""),
                "reference": candidate.get("reference_range") or None,
                "flag": candidate.get("printed_flag") or None,
                "date": printed_date(date)
                if isinstance(date, str) and date.count("-") == 2
                else None,
                "section": None,
            }
        )
    return rows


def _accepted_wrong(
    truth_row: dict | None, candidate: dict, page: int | None, used_date, report: dict, style
) -> list[str]:
    """The compared fields in which an accepted row differs from what the report printed.

    An accepted row with no flag where the report printed one is wrong in the flag (security
    review L1). A row for a test the report did not print is wrong in exam and value.
    """
    if truth_row is None:
        return ["exam", "value"]
    wrong = []
    if truth_row["page"] != page:
        wrong.append("exam")
    expected, got = truth_row["value"], candidate.get("value")
    if not (_same(expected) == _same(got) or ocr_agreement.scan_values_agree(expected, got, style)):
        wrong.append("value")
    unit = truth_row.get("unit") or ""
    if not panel_crosscheck.units_agree(unit, str(candidate.get("unit") or "")):
        wrong.append("unit")
    if not ocr_agreement.ranges_agree(
        truth_row.get("reference_range") or None, candidate.get("reference_range"), unit
    ):
        wrong.append("range")
    if not ocr_agreement.flags_agree(
        truth_row.get("printed_flag") or None, candidate.get("printed_flag")
    ):
        wrong.append("flag")
    if used_date != report["collection_date"]:
        wrong.append("date")
    return wrong


def _scored_row(exam, page, status: str, outcome: str, reasons: list[str]) -> dict:
    return {"exam": exam, "page": page, "status": status, "outcome": outcome, "reasons": reasons}


def product_judgement(review: dict, rows: list[dict], pages: list[int]) -> dict:
    """What the product does with one scan and one second reading (review L2).

    The deployed path, step for step as `panel_crosscheck.run` and both stores take it: the
    number style of `ocr_agreement.strict_number_style`, `panel_crosscheck.compare` under
    `scan-strict`, `panel_crosscheck.resolve_date`, and the candidates
    `panel_crosscheck.agreed_candidates` would save, which is none unless the date agreed.
    `rows` are rows as `openrouter_client.parse_rows` returns them.
    """
    rule = panel_crosscheck.SCAN_STRICT
    candidates = review.get("candidates") or []
    style = ocr_agreement.strict_number_style(review, rows)
    items, unrecognised = panel_crosscheck.compare(candidates, rows, pages, rule, style)
    resolved = panel_crosscheck.resolve_date(review, rows)
    saved = []
    for item in items:
        chosen = panel_crosscheck.agreed_candidates([item], candidates, rule)
        saved.append(chosen[0] if chosen and resolved["used"] is not None else None)
    return {
        "items": items,
        "saved": saved,
        "unrecognised": unrecognised,
        "date": resolved,
        "style": style,
    }


def score_agreement(report: dict, findings: dict | None, rows: list, pages: list[int]) -> dict:
    """Judge one scan as the product does and score every row it would save against the truth.

    The judgement is `product_judgement`, the deployed path (review L2), so the gate counts what
    the dashboard would save. Rows of the second reading that `openrouter_client` would never
    return (`invalid`) and candidates on pages that were not sent (`not_covered`) are counted
    but never compared, as in the product. Returns outcome codes per row (exam key, page,
    status, outcome, reasons and, for accepted rows, the wrong fields) and their counts. Holds no
    value, unit, range or name text.
    """
    review = findings if isinstance(findings, dict) else {}
    candidates = [row for row in review.get("candidates") or [] if isinstance(row, dict)]
    review = {**review, "candidates": candidates}
    listed = rows if isinstance(rows, list) else []
    valid = [row for row in listed if ocr_agreement._valid_model_row(row)]
    judged = product_judgement(review, valid, pages)
    used = judged["date"]["used"]
    truth = {row["exam_key"]: row for row in report["rows"]}
    counts: Counter = Counter()
    scored = []
    for item, candidate in zip(judged["items"], judged["saved"], strict=True):
        outcome, exam, page = item["outcome"], item["exam_key"], item["page"]
        if item["local"] is None:
            reasons = [ocr_agreement.MODEL_ONLY]
            status = ocr_agreement.AI_ONLY
        elif candidate is not None:
            reasons, status = [], ocr_agreement.AGREED
        elif outcome == "local_only":
            reasons = [ocr_agreement.LOCAL_ONLY]
            if exam is None:
                reasons.append(ocr_agreement.UNRECOGNISED)
            status = ocr_agreement.OCR_ONLY
        else:
            reasons = [] if outcome == "agree" else [outcome]
            status = ocr_agreement.DISAGREE
        if item["duplicate"] and status != ocr_agreement.AGREED:
            reasons.append(ocr_agreement.DUPLICATE)
        if used is None and item["local"] is not None:
            reasons.append(ocr_agreement.DATE_MISMATCH)
        row = _scored_row(exam, page, status, outcome, reasons)
        if status == ocr_agreement.AGREED:
            wrong = _accepted_wrong(truth.get(exam), candidate, page, used, report, judged["style"])
            row["wrong"] = wrong
            counts["accepted"] += 1
            counts["accepted_wrong_value"] += "value" in wrong
            counts["accepted_wrong_any"] += bool(wrong)
            counts["accepted_correct"] += not wrong
            for field in wrong:
                counts[f"wrong_{field}"] += 1
        counts[status] += 1
        scored.append(row)
    unrecognised = ocr_agreement.UNRECOGNISED
    for reading in judged["unrecognised"]:
        scored.append(
            _scored_row(None, reading["page"], ocr_agreement.AI_ONLY, unrecognised, [unrecognised])
        )
        counts[ocr_agreement.AI_ONLY] += 1
    invalid = ocr_agreement.INVALID
    for _ in range(len(listed) - len(valid)):
        scored.append(_scored_row(None, None, ocr_agreement.AI_ONLY, invalid, [invalid]))
        counts[ocr_agreement.AI_ONLY] += 1
    sent = set(pages)
    for candidate in candidates:
        if candidate.get("source_page") not in sent:
            page = candidate.get("source_page")
            page = page if type(page) is int else None
            not_covered = ocr_agreement.NOT_COVERED
            scored.append(
                _scored_row(
                    candidate.get("exam_key"),
                    page,
                    ocr_agreement.OCR_ONLY,
                    not_covered,
                    [not_covered],
                )
            )
            counts[ocr_agreement.OCR_ONLY] += 1
    counts["truth_rows"] = len(report["rows"])
    counts["by_hand"] = counts[ocr_agreement.DISAGREE] + counts[ocr_agreement.OCR_ONLY]
    counts["date_agreed"] = int(used is not None)
    return {"counts": dict(counts), "rows": scored, "date": judged["date"]["status"]}


_TOTALS = (
    "truth_rows",
    "accepted",
    "accepted_correct",
    "accepted_wrong_value",
    "accepted_wrong_any",
    "by_hand",
    "ai_only",
    "date_agreed",
    *(f"wrong_{field}" for field in CHECKED_FIELDS),
)


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def agreement_totals(scored: list[dict]) -> dict:
    """Totals per group from `{"group", "counts"}` entries, with the rates the gate reports."""
    totals = {}
    for group in GROUPS:
        found: Counter = Counter()
        scans = 0
        for entry in scored:
            if entry["group"] == group:
                scans += 1
                found.update({key: entry["counts"].get(key, 0) for key in _TOTALS})
        values = {key: found[key] for key in _TOTALS}
        values["scans"] = scans
        values["accepted_recall"] = _rate(found["accepted_correct"], found["truth_rows"])
        values["false_accept_rate"] = _rate(found["accepted_wrong_any"], found["accepted"])
        values["wrong_value_rate"] = _rate(found["accepted_wrong_value"], found["accepted"])
        totals[group] = values
    return totals


def ocr_measured(findings: object) -> bool:
    """Whether a scan's OCR reading can count towards the gate (TASK-047).

    A reading made by hand (`extraction: manual`), one the `ocr` service could not make
    (`ocr-unavailable`), or one with no candidate rows says nothing about the OCR side: with
    no candidate nothing can be accepted, so a scan read that way is never measured, and a
    gate over it is never a pass.
    """
    if not isinstance(findings, dict) or findings.get("extraction") == "manual":
        return False
    if findings.get("reason") == "ocr-unavailable":
        return False
    candidates = findings.get("candidates")
    return isinstance(candidates, list) and any(isinstance(row, dict) for row in candidates)


def pipeline_ocr() -> dict:
    """The OCR engine `pipeline` (`clinical_exams.inspect_pdf_path`) would use in this process.

    `engine` is `clinical_exams.ocr_engine()` (`windows`, `tesseract` or `none`), `service` is
    True when every PDF goes to the `ocr` service (container mode or `PHI_OCR_URL`), and
    `available` says whether the local engine can run; it is None in service mode, where only
    a reading shows whether the service answers.
    """
    engine = clinical_exams.ocr_engine()
    service = clinical_exams._uses_service()
    available = None if service else engine != "none" and clinical_exams._ocr_available(engine)
    return {"engine": engine, "service": service, "available": available}


def gate(totals: dict, expected: dict[str, int], measured: dict[str, int]) -> dict:
    """The verdict of OCR_AGREEMENT 11.4: `fail` as soon as a limit is passed (the counts only
    grow), `pass` only when every scan of both groups was measured, else `not-measured`.

    `measured` counts only scans whose OCR reading `ocr_measured` accepts (TASK-047)."""
    groups = {}
    failed = False
    complete = True
    for group in GROUPS:
        limits = GATE_LIMITS[group]
        over = {
            name: totals[group][f"accepted_{name}"]
            for name, limit in limits.items()
            if totals[group][f"accepted_{name}"] > limit
        }
        done = measured.get(group, 0) >= expected.get(group, 0) > 0
        groups[group] = {
            "expected_scans": expected.get(group, 0),
            "measured_scans": measured.get(group, 0),
            "limits": dict(limits),
            "over_limit": over,
            "complete": done,
        }
        failed = failed or bool(over)
        complete = complete and done
    verdict = "fail" if failed else "pass" if complete else "not-measured"
    return {"verdict": verdict, **groups}


def expected_scans(manifest: dict) -> dict[str, int]:
    found = Counter(
        scan_group(scan) for report in manifest["reports"] for scan in report["files"]["scans"]
    )
    return {group: found[group] for group in GROUPS}


# --------------------------------------------------------------------------- corpus


def load_manifest(corpus: Path) -> dict:
    """Read and check the generator's manifest; paths must stay inside the corpus."""
    manifest_path = corpus / "manifest.json"
    if manifest_path.stat().st_size > MANIFEST_BYTES:
        raise ValueError("manifest too large")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("not an OCR synthetic corpus manifest")
    reports = manifest.get("reports")
    if not isinstance(reports, list) or not 0 < len(reports) <= MAX_REPORTS:
        raise ValueError("bad report list")
    root = corpus.resolve()
    for report in reports:
        files = report["files"]
        for name in [files["text"], *(scan["file"] for scan in files["scans"])]:
            resolved = (root / name).resolve()
            if not resolved.is_relative_to(root) or resolved.suffix != ".pdf":
                raise ValueError("corpus path outside the corpus")
        if report["language"] not in _TESSERACT_LANGUAGES:
            raise ValueError("unknown report language")
    return manifest


def truth_text(report: dict, scan: dict | None = None) -> str:
    """The printed text; a footnote scan prints its own pages (markers and legend lines)."""
    pages = (scan or {}).get("pages") or report["pages"]
    return "\f".join(
        "\n".join(" ".join(cell for cell in line if cell) for line in page) for page in pages
    )


# --------------------------------------------------------------------------- engines


def _text_engine(path: Path, _report: dict, _seconds: float, _work: Path):
    executable = clinical_exams._pdftotext_path()
    if executable is None:
        return None, {"extraction": "manual", "candidates": []}, 0
    text = clinical_exams._extract(
        [executable, "-q", "-layout", "-enc", "UTF-8", "-l", "50", str(path), "-"],
        clinical_exams.EXTRACTION_SECONDS,
    )
    findings = clinical_exams.classify_exam_text(text or "")
    if text and findings.get("report_markers"):
        deadline = time.monotonic() + clinical_exams.EXTRACTION_SECONDS
        findings = clinical_exams._content_order_reading(executable, path, findings, deadline)
    # pdftotext ends every page with a form feed.
    return text, findings, text.rstrip("\f").count("\f") + 1 if text else 0


def _language(choice: str, report: dict, mapping: dict | None = None) -> str:
    language = report["language"] if choice == "report" else choice
    return mapping.get(language, language) if mapping else language


def _windows_ocr(path: Path, language: str, seconds: float) -> str | None:
    """The dashboard's Windows OCR call, with the same script, arguments and caps."""
    powershell = clinical_exams._powershell_path()
    if powershell is None or not clinical_exams.OCR_SCRIPT.is_file():
        return None
    return clinical_exams._extract(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(clinical_exams.OCR_SCRIPT),
            "-MaxBytes",
            str(clinical_exams.MAX_PDF_BYTES),
            "-MaxPages",
            str(clinical_exams.OCR_MAX_PAGES),
            "-Path",
            str(path),
            "-Language",
            language,
        ],
        seconds,
    )


def _windows_engine(choice: str):
    def run(path: Path, report: dict, seconds: float, _work: Path):
        text = _windows_ocr(path, _language(choice, report), seconds)
        rows = clinical_exams.ocr_rows(text) if text else ""
        pages = min(len(report["pages"]), clinical_exams.OCR_MAX_PAGES) if text else 0
        return rows, clinical_exams.classify_exam_text(rows), pages

    return run


def _tesseract_engine(choice: str, mode: int):
    def run(path: Path, report: dict, seconds: float, work: Path):
        reading = ocr_tesseract.read_pdf(
            path,
            language=_language(choice, report, _TESSERACT_LANGUAGES),
            timeout=seconds,
            max_bytes=clinical_exams.MAX_PDF_BYTES,
            max_pages=clinical_exams.OCR_MAX_PAGES,
            limit=clinical_exams.MAX_TEXT_BYTES,
            page_mode=mode,
            work_parent=work,
        )
        rows = clinical_exams.ocr_rows(reading.text) if reading else ""
        return rows, clinical_exams.classify_exam_text(rows), reading.pages_read if reading else 0

    return run


def _pipeline_engine(path: Path, report: dict, _seconds: float, work: Path):
    copy = work / "pipeline.pdf"
    shutil.copyfile(path, copy)
    try:
        findings = clinical_exams.inspect_pdf_path(copy, language=report["language"])
    finally:
        copy.unlink(missing_ok=True)
    pages = len(report["pages"]) if findings.get("method") else 0
    return None, findings, pages


def engine_runner(spec: str):
    agree = _AGREE.fullmatch(spec)
    if agree:
        return engine_runner(agree["ocr"])
    if not _ENGINE.fullmatch(spec):
        raise ValueError(f"unknown engine {spec!r}")
    if spec == "text":
        return _text_engine
    if spec == "pipeline":
        return _pipeline_engine
    parts = spec.split(":")
    if parts[0] == "windows":
        return _windows_engine(parts[1])
    return _tesseract_engine(parts[1], int(parts[2]))


def evaluate(
    corpus: Path,
    engines: list[str],
    *,
    seconds: float = clinical_exams.OCR_SECONDS,
    reports: int | None = None,
    variants: str = "all",
) -> dict:
    manifest = load_manifest(corpus)
    chosen = manifest["reports"][:reports] if reports else manifest["reports"]
    summary, details = {}, {}
    with tempfile.TemporaryDirectory(prefix="ph-ocr-eval-") as temporary:
        work = Path(temporary)
        for spec in engines:
            run = engine_runner(spec)
            agree = _AGREE.fullmatch(spec)
            if agree:
                summary[spec] = _evaluate_agreement(
                    corpus, manifest, chosen, agree, run, seconds, variants, work
                )
                continue
            results = []
            for report in chosen:
                files = report["files"]
                if spec == "text":
                    documents = [{"file": files["text"]}]
                else:
                    documents = selected_scans(report, variants)
                for document in documents:
                    name = document["file"]
                    expected = normalise(truth_text(report, document))
                    started = time.monotonic()
                    text, findings, pages = run(corpus / name, report, seconds, work)
                    elapsed = time.monotonic() - started
                    result = {
                        "kind": findings.get("kind"),
                        "fields": score_document(report, findings),
                        "edits": edit_distance(expected, normalise(text or "")),
                        "characters": len(expected),
                        "pages_read": pages,
                        "pages_total": len(report["pages"]),
                        "seconds": elapsed,
                    }
                    results.append(result)
                    details.setdefault(spec, {})[name] = {
                        "digest": candidates_digest(findings),
                        "fields": result["fields"],
                        "pages_read": pages,
                    }
            summary[spec] = summarise(results)
    return {"summary": summary, "details": details}


def _evaluate_agreement(corpus, manifest, chosen, agree, run, seconds, variants, work) -> dict:
    """One `agree:` engine over the chosen scans; the reader decides the second reading."""
    reader = agree["reader"]
    recorded = None
    if agree["file"]:
        from . import ocr_eval_recorder  # the recorder imports this module

        recorded = ocr_eval_recorder.recorded_readings(Path(agree["file"]))
    scored, missing = [], 0
    measured: Counter = Counter()
    unmeasured: Counter = Counter()
    for report in chosen:
        for scan in selected_scans(report, variants):
            _, findings, _ = run(corpus / scan["file"], report, seconds, work)
            pages = list(range(1, min(len(report["pages"]), clinical_exams.RENDER_MAX_PAGES) + 1))
            if reader == "oracle":
                rows = oracle_rows(report, pages)
            elif reader == "echo":
                rows = echo_rows(findings, pages)
            else:
                reading = recorded.get(scan_id(scan))
                if reading is None:
                    missing += 1
                    continue
                rows, pages = reading
            result = score_agreement(report, findings, rows, pages)
            scored.append({"group": scan_group(scan), "counts": result["counts"]})
            # A scan read by hand, or with no OCR candidate, is scored but never measured.
            if ocr_measured(findings):
                measured[scan_group(scan)] += 1
            else:
                unmeasured[scan_group(scan)] += 1
    totals = agreement_totals(scored)
    found = {
        "agreement": totals,
        "not_recorded": missing,
        "ocr_not_measured": {group: unmeasured[group] for group in GROUPS},
        "gate": gate(totals, expected_scans(manifest), measured),
    }
    if agree["ocr"] == "pipeline":
        found["ocr_effective"] = pipeline_ocr()
    return found


def compare_details(first: dict, second: dict) -> dict:
    """Documents whose candidate rows differ between two `--details` files, per engine."""
    differences = {}
    for spec in sorted(set(first) & set(second)):
        names = sorted(set(first[spec]) | set(second[spec]))
        changed = [
            name
            for name in names
            if first[spec].get(name, {}).get("digest") != second[spec].get(name, {}).get("digest")
        ]
        differences[spec] = {"documents": len(names), "different": len(changed), "names": changed}
    return differences


def agreement_markdown(summary: dict) -> str:
    lines = [
        (
            "| Engine | Group | Scans | Accepted | Wrong values | Wrong any field | Recall "
            "| By hand | AI only | Gate |"
        ),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for spec, result in summary.items():
        for group in GROUPS:
            values = result["agreement"][group]
            cells = [
                spec,
                group,
                str(values["scans"]),
                str(values["accepted"]),
                str(values["accepted_wrong_value"]),
                str(values["accepted_wrong_any"]),
                str(values["accepted_recall"]),
                str(values["by_hand"]),
                str(values["ai_only"]),
                result["gate"]["verdict"],
            ]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def markdown(summary: dict) -> str:
    agreement = {spec: result for spec, result in summary.items() if "agreement" in result}
    summary = {spec: result for spec, result in summary.items() if "agreement" not in result}
    tables = []
    if summary:
        tables.append(_field_markdown(summary))
    if agreement:
        tables.append(agreement_markdown(agreement))
    return "\n\n".join(tables)


def _field_markdown(summary: dict) -> str:
    lines = [
        "| Engine | Docs | Pages read | Wrong values | Unexpected rows | CER | s/page |"
        + "".join(f" {field} P/R |" for field in FIELDS),
        "|---|---|---|---|---|---|---|" + "---|" * len(FIELDS),
    ]
    for spec, result in summary.items():
        cells = [
            spec,
            str(result["documents"]),
            f"{result['pages_read']}/{result['pages_total']}",
            str(result["wrong_value_candidates"]),
            str(result["unexpected_rows"]),
            str(result["cer"]),
            str(result["median_seconds_per_page"]),
        ]
        for field in FIELDS:
            values = result["fields"][field]
            cells.append(f"{values['precision']}/{values['recall']}")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["render"], ["transcribe"]):
        from . import ocr_eval_recorder  # the recorder imports this module

        return ocr_eval_recorder.main(argv)
    parser = argparse.ArgumentParser(description="OCR comparison on the synthetic corpus")
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--engine", action="append", default=[])
    parser.add_argument("--seconds", type=float, default=clinical_exams.OCR_SECONDS)
    parser.add_argument("--reports", type=int)
    parser.add_argument(
        "--variants", default="all", help="all, standard, footnotes or a suffix like 300-0.0"
    )
    parser.add_argument("--details", type=Path)
    parser.add_argument("--markdown", action="store_true")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("A", "B"))
    arguments = parser.parse_args(argv)
    if arguments.compare:
        first, second = (json.loads(path.read_text("utf-8")) for path in arguments.compare)
        print(json.dumps(compare_details(first, second), indent=1))
        return 0
    if arguments.corpus is None:
        parser.error("--corpus is required")
    if not 0 < arguments.seconds <= 600:
        parser.error("--seconds must be between 0 and 600")
    try:
        for spec in arguments.engine or ["text", "pipeline"]:
            engine_runner(spec)
    except ValueError as error:
        parser.error(str(error))
    result = evaluate(
        arguments.corpus,
        arguments.engine or ["text", "pipeline"],
        seconds=arguments.seconds,
        reports=arguments.reports,
        variants=arguments.variants,
    )
    if arguments.details:
        arguments.details.write_text(json.dumps(result["details"], indent=1), encoding="utf-8")
    if arguments.markdown:
        print(markdown(result["summary"]))
    else:
        json.dump(result["summary"], sys.stdout, indent=1)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
