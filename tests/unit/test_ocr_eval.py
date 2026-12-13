"""The agreement scoring of `ocr_eval` and the paid-run recorder (OCR-AGREE-09, security M4).

No network: every send goes to a fake transport, and poppler, pdftoppm and Tesseract are fakes.
The corpus is the synthetic generator's output; every name, value and date is invented. The
key in these tests is a canary string, never a real key.
"""

import base64
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path

import pytest

from api import clinical_exams, ocr_agreement, ocr_eval, openrouter_client
from api import ocr_eval_recorder as recorder

_GENERATOR = Path(__file__).resolve().parents[1] / "fixtures" / "ocr_synthetic" / "generate.py"
_JPEG = b"\xff\xd8\xff\xe0\x00\x04xx\xff\xc0\x00\x0b\x08\x01\x2c\x00\xc8\x01\x01\x11\x00"
_PNG = b"\x89PNG\r\n\x1a\n"
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY"
SERVED = openrouter_client.DEFAULT_MODEL


def _generator():
    spec = importlib.util.spec_from_file_location("ocr_synthetic_generate_eval", _GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def generator(monkeypatch):
    module = _generator()
    monkeypatch.setattr(module, "_pdftoppm", lambda: "pdftoppm")
    monkeypatch.setattr(module, "rasterise", lambda *_: _JPEG)
    return module


def _fake_pages(raw: bytes, _work: Path):
    count = raw.count(b"/Type /Page /Parent")
    digest = hashlib.sha256(raw).digest()
    pages = [
        clinical_exams.PageImage(number, "image/png", _PNG + digest + bytes([number]))
        for number in range(1, count + 1)
    ]
    return pages, count


def _perfect_ocr(generator):
    """An OCR engine that reads the printed text exactly, except where told otherwise."""
    errors: dict[str, dict] = {}

    def run(path: Path, report: dict, _seconds: float, _work: Path):
        findings = clinical_exams.classify_exam_text(generator.report_text(report))
        for candidate in findings["candidates"]:
            candidate.update(errors.get(f"{report['id']}:{candidate['exam_key']}", {}))
        return None, findings, len(report["pages"])

    run.errors = errors
    return run


LOCAL_TESSERACT = {"engine": "tesseract", "service": False, "available": True}


@pytest.fixture
def corpus(tmp_path, generator, monkeypatch):
    root = tmp_path / "corpus"
    generator.generate(root, reports=2, footnotes=True)
    ocr = _perfect_ocr(generator)
    monkeypatch.setattr(ocr_eval, "_pipeline_engine", ocr)
    # The effective engine of `pipeline` in this process, as the fake OCR stands for it.
    monkeypatch.setattr(ocr_eval, "pipeline_ocr", lambda: dict(LOCAL_TESSERACT))
    recorder.render(root, renderer=_fake_pages, emit=lambda _: None)
    return root


def _model_row(row: dict, flag: object = "keep") -> dict:
    return {
        "page": row["page"],
        "test_name_as_printed": row["name"],
        "value_as_printed": row["value"],
        "unit_as_printed": row["unit"],
        "reference_range_as_printed": row["reference"],
        "flag_as_printed": row["flag"] if flag == "keep" else flag,
        "collection_date_as_printed": row["date"],
        "section_as_printed": None,
    }


class FakeRouter:
    """Answers each request with the generator's truth for the scan whose pages it carries."""

    def __init__(self, corpus: Path, *, cost: object = 0.01, statuses=(), flag: object = "keep"):
        manifest = json.loads((corpus / "manifest.json").read_text("utf-8"))
        rendered = json.loads((corpus / "pages" / "manifest.json").read_text("utf-8"))
        reports = {report["id"]: report for report in manifest["reports"]}
        self.by_page = {
            page["sha256"]: reports[identifier.split("/")[0]]
            for identifier, entry in rendered["scans"].items()
            for page in entry["pages"]
        }
        self.cost = cost
        self.statuses = list(statuses)
        self.flag = flag
        self.calls = 0
        self.authorisations = []

    def __call__(self, request):
        assert request.host == "openrouter.ai" and request.path == "/api/v1/chat/completions"
        self.calls += 1
        self.authorisations.append(request.headers["Authorization"])
        if self.statuses:
            status = self.statuses.pop(0)
            if status != 200:
                return openrouter_client.Response(status, b"{}")
        body = json.loads(request.body)
        images = [
            part["image_url"]["url"].split(",", 1)[1]
            for part in body["messages"][1]["content"]
            if part["type"] == "image_url"
        ]
        report = self.by_page[hashlib.sha256(base64.b64decode(images[0])).hexdigest()]
        pages = list(range(1, len(images) + 1))
        rows = [_model_row(row, self.flag) for row in ocr_eval.oracle_rows(report, pages)]
        answer = {
            "model": SERVED,
            "choices": [{"message": {"content": json.dumps({"rows": rows})}}],
        }
        if self.cost is not None:
            answer["usage"] = {"cost": self.cost}
        return openrouter_client.Response(200, json.dumps(answer).encode())


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "key.txt"
    path.write_text(CANARY + "\n", encoding="utf-8")
    return path


def _run(corpus, tmp_path, router, **options):
    lines = []
    options.setdefault("key_file", _key_file(tmp_path))
    options.setdefault("out", tmp_path / "run.jsonl")
    summary = recorder.transcribe(
        corpus,
        transport=router,
        clock=lambda: 0.0,
        pause=lambda _: None,
        emit=lines.append,
        **options,
    )
    return summary, lines


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _pages_by_scan(corpus: Path) -> dict[str, int]:
    rendered = json.loads((corpus / "pages" / "manifest.json").read_text("utf-8"))
    return {identifier: len(entry["pages"]) for identifier, entry in rendered["scans"].items()}


# --------------------------------------------------------------------------- generator


def test_footnote_variant_adds_one_scan_and_leaves_the_six_others_byte_identical(
    tmp_path, generator
):
    plain = generator.generate(tmp_path / "plain", reports=3)
    marked = generator.generate(tmp_path / "marked", reports=3, footnotes=True)
    # Version 3 records each scan's SHA-256 (security review L-1); no file changed.
    assert marked["generator"] == generator.GENERATOR_VERSION == 3
    for before, after in zip(plain["reports"], marked["reports"], strict=True):
        assert before["rows"] == after["rows"] and before["pages"] == after["pages"]
        assert len(after["files"]["scans"]) == len(before["files"]["scans"]) + 1 == 7
        for scan in before["files"]["scans"]:
            first = (tmp_path / "plain" / scan["file"]).read_bytes()
            assert first == (tmp_path / "marked" / scan["file"]).read_bytes()
        footnote = after["files"]["scans"][-1]
        assert footnote["file"].endswith("/scan-300-0.0-fn.pdf")
        assert footnote["dpi"] == 300 and footnote["rotation"] == 0.0
        assert footnote["footnotes"], "every report carries at least one marker"
        printed = "\n".join(generator.page_text(page) for page in footnote["pages"])
        assert any(marker in printed for marker in generator.FOOTNOTE_MARKERS)
        # The truth stays the value without the marker, and the extractor reads it so (H1).
        text = "\f".join(generator.page_text(page) for page in footnote["pages"])
        score = ocr_eval.score_document(after, clinical_exams.classify_exam_text(text))
        assert all(score[field].get("wrong", 0) == 0 for field in ocr_eval.FIELDS)
        assert ocr_eval.scan_group(footnote) == "footnotes"
    replay = generator.truth(reports=3, footnotes=True)
    recorder.verify_synthetic(marked, generator, corpus=tmp_path / "marked")
    assert [report["rows"] for report in replay] == [r["rows"] for r in marked["reports"]]


def test_truth_replay_matches_the_full_text_only_corpus(tmp_path):
    generator = _generator()
    manifest = generator.generate(tmp_path, reports=60, scans=False)
    recorder.verify_synthetic(manifest, generator)


def test_a_corpus_that_is_not_the_generators_output_is_refused(tmp_path, generator):
    manifest = generator.generate(tmp_path, reports=2, footnotes=True)
    changed = json.loads(json.dumps(manifest))
    changed["reports"][0]["rows"][0]["value"] = "987,6"
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        recorder.verify_synthetic(changed, generator)
    extra = json.loads(json.dumps(manifest))
    extra["reports"][1]["files"]["scans"].append({"file": "r002/owner-report.pdf"})
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        recorder.verify_synthetic(extra, generator)
    reseeded = json.loads(json.dumps(manifest)) | {"seed": 7}
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        recorder.verify_synthetic(reseeded, generator)


def _replace_manifest(root: Path, change) -> str:
    original = (root / "manifest.json").read_text("utf-8")
    edited = json.loads(original)
    change(edited)
    (root / "manifest.json").write_text(json.dumps(edited, ensure_ascii=False), "utf-8")
    return original


def test_a_scan_file_the_generator_did_not_write_is_refused(tmp_path, generator):
    """Security review L-1: the scan PDFs are tied to the generator, not only the manifest."""
    root = tmp_path / "corpus"
    manifest = generator.generate(root, reports=2, footnotes=True)
    recorder.load_corpus(root, generator=generator)  # the generator's own corpus passes
    first, second = manifest["reports"][0]["files"]["scans"][:2]
    assert first["sha256"] == hashlib.sha256((root / first["file"]).read_bytes()).hexdigest()
    target = root / first["file"]
    original = target.read_bytes()
    # Another valid PDF in its place: another scan of the corpus, or a text-layer PDF.
    for other in ((root / second["file"]).read_bytes(), (root / "r002" / "text.pdf").read_bytes()):
        target.write_bytes(other)
        with pytest.raises(recorder.RecorderError, match="scan-changed"):
            recorder.load_corpus(root, generator=generator)
        # With its hash written into the manifest too, it is still not the generator's scan.
        digest = hashlib.sha256(other).hexdigest()
        saved = _replace_manifest(
            root,
            lambda edited, digest=digest: edited["reports"][0]["files"]["scans"][0].update(
                sha256=digest
            ),
        )
        with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
            recorder.load_corpus(root, generator=generator)
        (root / "manifest.json").write_text(saved, "utf-8")
    target.write_bytes(original)
    recorder.load_corpus(root, generator=generator)
    # A manifest without the scan hashes (generator version 2) is refused.
    saved = _replace_manifest(
        root, lambda edited: edited["reports"][1]["files"]["scans"][-1].pop("sha256")
    )
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        recorder.load_corpus(root, generator=generator)
    (root / "manifest.json").write_text(saved, "utf-8")
    # The text-layer PDF is rebuilt exactly.
    (root / "r001" / "text.pdf").write_bytes((root / "r002" / "text.pdf").read_bytes())
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        recorder.load_corpus(root, generator=generator)


def test_a_scan_swapped_before_rendering_is_never_sent(tmp_path, generator, monkeypatch):
    """The render manifest hashes whatever file it found, so the corpus check must refuse it."""
    root = tmp_path / "corpus"
    manifest = generator.generate(root, reports=1)
    first, second = manifest["reports"][0]["files"]["scans"][:2]
    (root / first["file"]).write_bytes((root / second["file"]).read_bytes())
    recorder.render(root, ocr=None, renderer=_fake_pages, emit=lambda _: None)
    router = FakeRouter(root)
    with pytest.raises(recorder.RecorderError, match="scan-changed"):
        _run(root, tmp_path, router)
    assert router.calls == 0 and not (tmp_path / "run.jsonl").exists()


# --------------------------------------------------------------------------- agreement


def _report(flag: str = "") -> dict:
    return {
        "id": "r900",
        "language": "pt-BR",
        "collection_date": "2024-03-14",
        "pages": [
            [
                ["Laboratório Sintético"],
                ["Paciente: PESSOA SINTÉTICA 900"],
                ["Data da coleta: 14/03/2024"],
                ["Resultado de exames"],
                ["Exame", "Resultado", "Unidade", "Valores de referência", ""],
                ["BIOQUÍMICA"],
                ["Potássio", "5,5", "mmol/L", "3,5 a 5,1", flag],
                ["Glicose", "92", "mg/dL", "70 a 99", ""],
                ["Página 1 de 1"],
            ]
        ],
        "rows": [
            {
                "exam_key": "potassium",
                "value": "5,5",
                "unit": "mmol/L",
                "reference_range": "3,5 a 5,1",
                "printed_flag": flag,
                "page": 1,
            },
            {
                "exam_key": "glucose",
                "value": "92",
                "unit": "mg/dL",
                "reference_range": "70 a 99",
                "printed_flag": "",
                "page": 1,
            },
        ],
    }


def _findings(report: dict, **changes) -> dict:
    findings = clinical_exams.classify_exam_text(
        "\n".join(" ".join(cell for cell in line if cell) for line in report["pages"][0])
    )
    for candidate in findings["candidates"]:
        candidate.update(changes.get(candidate["exam_key"], {}))
    return findings


def test_oracle_accepts_no_wrong_value_and_echo_accepts_the_ocr_error():
    report = _report()
    findings = _findings(report, potassium={"value": "55"})  # the dropped decimal comma
    assert len(findings["candidates"]) == 2
    oracle = ocr_eval.score_agreement(report, findings, ocr_eval.oracle_rows(report, [1]), [1])
    assert oracle["counts"]["accepted"] == 1 and oracle["counts"]["accepted_wrong_value"] == 0
    assert oracle["counts"]["by_hand"] == 1
    disagreed = [row for row in oracle["rows"] if row["status"] == "disagree"]
    assert disagreed[0]["exam"] == "potassium" and disagreed[0]["outcome"] == "value_mismatch"
    echo = ocr_eval.score_agreement(report, findings, ocr_eval.echo_rows(findings, [1]), [1])
    assert echo["counts"]["accepted"] == 2
    assert echo["counts"]["accepted_wrong_value"] == 1 == echo["counts"]["wrong_value"]
    # Outcome codes only: no value, unit or range text in the scored rows.
    assert "55" not in json.dumps(echo["rows"]) and "mmol" not in json.dumps(echo["rows"])


def test_an_accepted_row_missing_a_printed_flag_is_wrong_in_the_flag():
    report = _report(flag="H")
    findings = _findings(report)
    findings["candidates"][0].pop("printed_flag", None)
    rows = ocr_eval.oracle_rows(report, [1])
    rows[0]["flag"] = None  # neither reading has the H the report printed (L1)
    scored = ocr_eval.score_agreement(report, findings, rows, [1])
    assert scored["counts"]["accepted"] == 2
    assert scored["counts"]["accepted_wrong_any"] == 1 == scored["counts"]["wrong_flag"]
    assert scored["counts"]["accepted_wrong_value"] == 0
    unusable = ocr_eval.oracle_rows(_report(flag="H"), [1])
    unusable[0]["flag"] = openrouter_client.FLAG_UNUSABLE
    scored = ocr_eval.score_agreement(
        _report(flag="H"), _findings(_report(flag="H")), unusable, [1]
    )
    assert scored["counts"]["accepted"] == 1 and scored["counts"]["by_hand"] == 1


def test_the_scorer_judges_with_the_product_path(monkeypatch):
    """Review L2: the gate scores what the dashboard would save, not a parallel rule.

    Two readings on this PC of one test that differ only in the printed name are two rows to
    the product (a conflict, nothing saved), but one reading to `compare_strict`."""
    report = _report()
    findings = _findings(report)
    glucose = next(row for row in findings["candidates"] if row["exam_key"] == "glucose")
    findings["candidates"].append({**glucose, "name": "Glicose de jejum"})
    rows = ocr_eval.oracle_rows(report, [1])
    parallel = ocr_agreement.compare_strict(findings, rows, [1])
    assert sum(result.status == "agreed" for result in parallel.results) == 2
    calls = []
    real = ocr_eval.panel_crosscheck.compare

    def spy(*arguments):
        calls.append(arguments[3:])
        return real(*arguments)

    monkeypatch.setattr(ocr_eval.panel_crosscheck, "compare", spy)
    scored = ocr_eval.score_agreement(report, findings, rows, [1])
    assert calls == [("scan-strict", "comma-decimal")]
    assert scored["counts"]["accepted"] == 1  # potassium only
    glucose_rows = [row for row in scored["rows"] if row["exam"] == "glucose"]
    assert [(row["status"], row["reasons"]) for row in glucose_rows] == [
        ("disagree", ["value_mismatch", "duplicate"])
    ] * 2


def test_the_scorer_accepts_nothing_without_an_agreed_date():
    report = _report()
    findings = _findings(report)
    rows = [{**row, "date": "15/03/2024"} for row in ocr_eval.oracle_rows(report, [1])]
    scored = ocr_eval.score_agreement(report, findings, rows, [1])
    assert scored["date"] == "mismatch" and "accepted" not in scored["counts"]
    assert all("date_mismatch" in row["reasons"] for row in scored["rows"])
    assert scored["counts"]["by_hand"] == 2


def test_gate_fails_on_limits_and_passes_only_when_complete():
    def totals(standard_value=0, standard_any=0, footnote_value=0):
        empty = dict.fromkeys(("accepted_wrong_value", "accepted_wrong_any"), 0)
        return {
            "standard": empty
            | {"accepted_wrong_value": standard_value, "accepted_wrong_any": standard_any},
            "footnotes": empty
            | {"accepted_wrong_value": footnote_value, "accepted_wrong_any": footnote_value},
        }

    expected = {"standard": 360, "footnotes": 60}
    done = dict(expected)
    assert ocr_eval.gate(totals(1, 1, 0), expected, done)["verdict"] == "pass"
    assert ocr_eval.gate(totals(2, 2, 0), expected, done)["verdict"] == "fail"
    assert ocr_eval.gate(totals(0, 2, 0), expected, done)["verdict"] == "fail"
    assert ocr_eval.gate(totals(0, 0, 1), expected, done)["verdict"] == "fail"
    partial = {"standard": 120, "footnotes": 0}
    assert ocr_eval.gate(totals(1, 1, 0), expected, partial)["verdict"] == "not-measured"
    assert ocr_eval.gate(totals(2, 2, 0), expected, partial)["verdict"] == "fail"


def test_range_is_scored_by_the_range_rule_and_range_exact_keeps_the_old_count():
    truth = _report()
    findings = _findings(truth, glucose={"reference_range": "(70 a 99)"})
    score = ocr_eval.score_document(truth, findings)
    assert score["range"]["correct"] == 2
    assert score["range_exact"] == {"truth": 2, "correct": 1, "wrong": 1}


def test_agree_engines_on_a_small_generated_corpus(corpus, tmp_path):
    summary, _ = _run(corpus, tmp_path, FakeRouter(corpus))
    assert summary["gate"]["verdict"] == "pass" and summary["stopped"] is None
    assert summary["agreement"]["standard"]["accepted"] > 0
    assert summary["agreement"]["footnotes"]["accepted"] > 0
    result = ocr_eval.evaluate(
        corpus,
        [
            "agree:pipeline+oracle",
            "agree:pipeline+echo",
            f"agree:pipeline+recorded:{tmp_path / 'run.jsonl'}",
        ],
    )["summary"]
    for spec, values in result.items():
        assert values["agreement"]["standard"]["scans"] == 12, spec
        assert values["agreement"]["footnotes"]["scans"] == 2, spec
        assert values["agreement"]["standard"]["accepted_wrong_value"] == 0, spec
        assert values["gate"]["verdict"] == "pass", spec
    assert "| agree:pipeline+oracle | standard | 12 |" in ocr_eval.markdown(result)
    with pytest.raises(ValueError):
        ocr_eval.engine_runner("agree:text+oracle")


# --------------------------------------------------------------------------- recorder


def test_dry_run_sends_nothing_writes_nothing_and_prints_the_worst_case(corpus, tmp_path):
    router = FakeRouter(corpus)
    out = tmp_path / "run.jsonl"
    summary, lines = _run(corpus, tmp_path, router, dry_run=True, key_file=None, out=out)
    pages = sum(_pages_by_scan(corpus).values())
    assert router.calls == 0 and not out.exists()
    assert summary["scans_to_send"] == 14 and summary["pages_to_send"] == pages
    assert summary["worst_case_usd"] == pytest.approx(2 * 0.75 * pages)
    assert json.loads(lines[-1]) == summary
    assert summary["price_source"].startswith("--max-price-per-page")


def test_budget_stop_before_a_send_that_could_pass_it(corpus, tmp_path):
    budget, spent, expected = 1.0, 0.0, 0
    for count in _pages_by_scan(corpus).values():
        if spent + 2 * 0.25 * count > budget:
            break
        spent += 0.2
        expected += 1
    router = FakeRouter(corpus, cost=0.2)
    summary, _ = _run(corpus, tmp_path, router, budget=budget, max_price_per_page=0.25)
    assert summary["stopped"] == "budget" and router.calls == expected < 14
    assert summary["spent"]["total_usd"] == pytest.approx(spent) and spent <= budget
    records = _lines(tmp_path / "run.jsonl")
    assert records[-1]["type"] == "totals" and records[-2]["type"] == "stop"
    assert records[-2]["spent_usd"] + records[-2]["next_worst_case_usd"] > budget
    # A second run on the same file stops before sending anything.
    again, _ = _run(corpus, tmp_path, router, budget=budget, max_price_per_page=0.25)
    assert again["stopped"] == "budget" and router.calls == expected


def test_budget_stop_counts_an_unknown_cost_at_its_worst_case(corpus, tmp_path):
    pages = list(_pages_by_scan(corpus).values())
    # An unknown cost counts as one attempt's worst case (0.25 a page); the reservation for
    # the next send is two attempts. Two sends fit, the third does not.
    budget = 0.9 * pages[0]
    router = FakeRouter(corpus, cost=None)
    summary, _ = _run(
        corpus, tmp_path, router, budget=budget, max_price_per_page=0.25, max_failures=99
    )
    assert router.calls == 2 and summary["stopped"] == "budget"
    scans = [line for line in _lines(tmp_path / "run.jsonl") if line["type"] == "scan"]
    assert [line["cost_counted_usd"] for line in scans] == [0.25 * pages[0], 0.25 * pages[1]]
    assert all(line["cost_reported_usd"] is None for line in scans)
    stop = next(line for line in _lines(tmp_path / "run.jsonl") if line["type"] == "stop")
    assert stop["reason"] == "budget" and stop["spent_usd"] + stop["next_worst_case_usd"] > budget
    assert summary["spent"]["worst_case_usd"] == summary["spent"]["total_usd"] > 0


def test_retries_and_failures_add_the_worst_case_of_each_unreported_attempt(corpus, tmp_path):
    pages = list(_pages_by_scan(corpus).values())
    router = FakeRouter(corpus, cost=0.01, statuses=[500, 200, 400])
    summary, _ = _run(
        corpus, tmp_path, router, reports=1, variants="standard", max_price_per_page=0.25
    )
    scans = [line for line in _lines(tmp_path / "run.jsonl") if line["type"] == "scan"]
    assert scans[0]["requests"] == 2 and scans[0]["status"] == "ok"
    assert scans[0]["cost_counted_usd"] == pytest.approx(0.01 + 0.25 * pages[0])
    assert scans[1]["requests"] == 1 and scans[1]["status"] == "provider-error"
    assert scans[1]["cost_reported_usd"] is None and scans[1]["rows"] is None
    assert scans[1]["cost_counted_usd"] == pytest.approx(0.25 * pages[0])
    assert summary["spent"]["reported_usd"] == pytest.approx(0.01 * 5)
    assert summary["scans"]["statuses"] == {"ok": 5, "provider-error": 1}
    assert summary["gate"]["verdict"] == "not-measured"


def test_resume_never_pays_twice(corpus, tmp_path):
    router = FakeRouter(corpus)
    first, _ = _run(corpus, tmp_path, router, reports=1, variants="standard")
    assert router.calls == 6 and first["scans"]["ok"] == 6
    again, _ = _run(corpus, tmp_path, router, reports=1, variants="standard")
    assert router.calls == 6 and again["spent"] == first["spent"]
    assert again["scans"]["skipped_this_run"] == 6
    wider, _ = _run(corpus, tmp_path, router)
    assert router.calls == 14 and wider["scans"]["ok"] == 14
    assert wider["spent"]["reported_usd"] == pytest.approx(14 * 0.01)
    assert not (tmp_path / "run.jsonl.lock").exists()


def test_a_send_cut_short_is_counted_at_worst_case_and_not_sent_again(corpus, tmp_path):
    class Crash(BaseException):
        pass

    def crashing(_request):
        raise Crash

    with pytest.raises(Crash):
        _run(corpus, tmp_path, crashing, reports=1, variants="300-0.0")
    router = FakeRouter(corpus)
    summary, _ = _run(corpus, tmp_path, router, reports=1, variants="300-0.0")
    worst = 2 * 0.75 * next(iter(_pages_by_scan(corpus).values()))
    assert router.calls == 0 and summary["spent"]["total_usd"] == pytest.approx(worst)
    assert summary["scans"]["statuses"] == {"interrupted": 1}
    retried, _ = _run(corpus, tmp_path, router, reports=1, variants="300-0.0", retry_failed=True)
    assert router.calls == 1 and retried["scans"]["statuses"] == {"ok": 1}
    assert retried["spent"]["total_usd"] == pytest.approx(worst + 0.01)


def test_a_result_line_cut_short_by_a_crash_is_dropped_and_counted(corpus, tmp_path):
    router = FakeRouter(corpus)
    _run(corpus, tmp_path, router, reports=1, variants="200-0.0")
    out = tmp_path / "run.jsonl"
    lines = out.read_text("utf-8").splitlines(keepends=True)
    # Keep the header and the send line, and half of the scan line, as a crash would.
    out.write_text(lines[0] + lines[1] + lines[2][: len(lines[2]) // 2], encoding="utf-8")
    summary, _ = _run(corpus, tmp_path, router, reports=1, variants="200-0.0")
    assert router.calls == 1 and summary["scans"]["statuses"] == {"interrupted": 1}
    again, _ = _run(corpus, tmp_path, router, reports=1, variants="200-0.0")
    assert again["spent"] == summary["spent"]
    assert all(json.loads(line) for line in out.read_text("utf-8").splitlines())


def test_the_run_stops_on_a_rejected_key_and_on_repeated_failures(corpus, tmp_path):
    summary, _ = _run(corpus, tmp_path, FakeRouter(corpus, statuses=[401]))
    assert summary["stopped"] == "key-rejected" and summary["scans"]["recorded"] == 1
    summary, _ = _run(
        corpus, tmp_path, FakeRouter(corpus, statuses=[400] * 9), out=tmp_path / "b.jsonl"
    )
    assert summary["stopped"] == "failures" and summary["scans"]["failed"] == 3
    router = FakeRouter(corpus, cost=5.0)  # above the per-page ceiling: the estimate is wrong
    summary, _ = _run(corpus, tmp_path, router, out=tmp_path / "c.jsonl")
    assert summary["stopped"] == "price-ceiling-exceeded" and router.calls == 1


def test_the_run_stops_as_soon_as_the_gate_has_failed(corpus, tmp_path):
    # Both readings drop the decimal mark, as correlated misreads would.
    report = json.loads((corpus / "manifest.json").read_text("utf-8"))["reports"][0]
    rendered = json.loads((corpus / "pages" / "manifest.json").read_text("utf-8"))
    for identifier, entry in rendered["scans"].items():
        if identifier.startswith(report["id"]):
            for candidate in entry["ocr"]["candidates"]:
                candidate["value"] = candidate["value"].replace(",", "").replace(".", "")
    (corpus / "pages" / "manifest.json").write_text(json.dumps(rendered), encoding="utf-8")

    class Echo(FakeRouter):
        def __call__(self, request):
            response = super().__call__(request)
            answer = json.loads(response.body)
            rows = json.loads(answer["choices"][0]["message"]["content"])["rows"]
            for row in rows:
                row["value_as_printed"] = row["value_as_printed"].replace(",", "").replace(".", "")
            answer["choices"][0]["message"]["content"] = json.dumps({"rows": rows})
            return openrouter_client.Response(200, json.dumps(answer).encode())

    router = Echo(corpus)
    summary, _ = _run(corpus, tmp_path, router)
    assert summary["stopped"] == "gate-failed" and summary["gate"]["verdict"] == "fail"
    assert router.calls < 14


def test_inputs_outside_the_corpus_are_refused_before_any_send(corpus, tmp_path):
    router = FakeRouter(corpus)
    with pytest.raises(recorder.RecorderError, match="pages-outside-corpus"):
        _run(corpus, tmp_path, router, pages=tmp_path)
    rendered_path = corpus / "pages" / "manifest.json"
    original = rendered_path.read_text("utf-8")

    rendered = json.loads(original)
    first = next(iter(rendered["scans"].values()))
    first["pages"][0]["file"] = "../../key.txt"
    rendered_path.write_text(json.dumps(rendered), encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="page-outside-render"):
        _run(corpus, tmp_path, router)

    rendered = json.loads(original)
    rendered["scans"]["r001/owner-document"] = next(iter(rendered["scans"].values()))
    rendered_path.write_text(json.dumps(rendered), encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="scan-not-in-corpus"):
        _run(corpus, tmp_path, router)

    rendered_path.write_text(original, encoding="utf-8")
    page = corpus / "pages" / json.loads(original)["scans"]["r001/scan-200-0.0"]["pages"][0]["file"]
    page.write_bytes(_PNG + b"another image")
    with pytest.raises(recorder.RecorderError, match="page-hash-mismatch"):
        _run(corpus, tmp_path, router)

    manifest_path = corpus / "manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest["reports"][0]["rows"][0]["value"] = "987,6"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="corpus-not-synthetic"):
        _run(corpus, tmp_path, router)
    assert router.calls == 0 and not (tmp_path / "run.jsonl").exists()


def test_the_key_comes_only_from_a_key_file_holding_just_the_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"OPENROUTER_API_KEY={CANARY}\n", encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="key-file-refused"):
        recorder.read_key_file(env)
    two = tmp_path / "two.txt"
    two.write_text(f"{CANARY}\nsecond-line-0123456789\n", encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="key-file-invalid"):
        recorder.read_key_file(two)
    with pytest.raises(recorder.RecorderError, match="key-file-missing"):
        recorder.read_key_file(tmp_path / "absent.txt")
    assert recorder.read_key_file(_key_file(tmp_path)) == CANARY


def test_the_key_never_appears_in_output_files_or_logs(
    corpus, tmp_path, monkeypatch, capsys, caplog
):
    caplog.set_level(logging.DEBUG)
    router = FakeRouter(corpus, statuses=[200, 500, 200, 401])
    monkeypatch.setattr(openrouter_client, "_https_transport", router)
    monkeypatch.setattr(openrouter_client, "_pause", lambda _: None)
    key_file = _key_file(tmp_path)
    out = tmp_path / "run.jsonl"
    code = recorder.main(
        [
            "transcribe",
            "--corpus",
            str(corpus),
            "--key-file",
            str(key_file),
            "--out",
            str(out),
            "--dry-run",
        ]
    )
    assert code == 0 and router.calls == 0
    code = recorder.main(
        ["transcribe", "--corpus", str(corpus), "--key-file", str(key_file), "--out", str(out)]
    )
    assert code == 3  # stopped on the rejected key
    assert router.calls == 4 and all(value == f"Bearer {CANARY}" for value in router.authorisations)
    printed = capsys.readouterr()
    written = out.read_text("utf-8")
    for text in (printed.out, printed.err, written, caplog.text):
        assert CANARY not in text and "CANARY" not in text
    assert "Authorization" not in written and "Bearer" not in written
    assert key_file.read_text("utf-8").strip() == CANARY  # left for the lead to delete
    assert recorder.main(["transcribe", "--corpus", str(corpus), "--out", str(out)]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "key-file-missing"}


def test_the_unusable_flag_sentinel_is_never_written(corpus, tmp_path):
    router = FakeRouter(corpus, flag=7)  # a number: unusable, never "no flag" (L1)
    summary, _ = _run(corpus, tmp_path, router, reports=1, variants="200-0.0")
    written = (tmp_path / "run.jsonl").read_text("utf-8")
    assert openrouter_client.FLAG_UNUSABLE not in written
    scan = next(line for line in _lines(tmp_path / "run.jsonl") if line["type"] == "scan")
    assert scan["rows"] and all(
        row["flag"] is None and row["flag_unusable"] for row in scan["rows"]
    )
    # Every flag was unusable, so nothing was accepted and every row goes by hand.
    assert scan["agreement"]["counts"].get("accepted", 0) == 0
    assert summary["agreement"]["standard"]["by_hand"] == scan["agreement"]["counts"]["by_hand"]
    replay = recorder.recorded_readings(tmp_path / "run.jsonl")
    rows, pages = replay["r001/scan-200-0.0"]
    assert pages == list(range(1, len(pages) + 1))
    assert {row["flag"] for row in rows} == {openrouter_client.FLAG_UNUSABLE}
    assert ocr_agreement.flag_token(rows[0]["flag"]) is ocr_agreement.UNUSABLE


def test_a_result_file_from_another_run_is_refused(corpus, tmp_path):
    _run(corpus, tmp_path, FakeRouter(corpus), reports=1, variants="200-0.0")
    with pytest.raises(recorder.RecorderError, match="result-file-other-run"):
        _run(
            corpus,
            tmp_path,
            FakeRouter(corpus),
            model="openai/gpt-synthetic",
            max_price_per_page=0.5,
        )
    (tmp_path / "run.jsonl.lock").write_text("", encoding="utf-8")
    with pytest.raises(recorder.RecorderError, match="result-file-locked"):
        _run(corpus, tmp_path, FakeRouter(corpus))
    with pytest.raises(recorder.RecorderError, match="budget-invalid"):
        _run(corpus, tmp_path, FakeRouter(corpus), budget=42.01)


# --------------------------------------------------------------------------- TASK-047


_SERVICE_VARIABLES = ("PHI_RUNTIME", "PHI_OCR_ENGINE", "PHI_OCR_URL", "PHI_OCR_RENDER_URL")


@pytest.fixture
def bare_corpus(tmp_path, generator, monkeypatch):
    """A generated corpus with no render yet, in a process with no OCR settings."""
    for name in _SERVICE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "corpus"
    generator.generate(root, reports=1, footnotes=True)
    return root


@pytest.mark.parametrize(
    "settings",
    [
        # The phi-ocr image: container mode turns OCR off unless told otherwise.
        {"PHI_RUNTIME": "container"},
        # Tesseract asked for, but no separate render service (C1): still off.
        {"PHI_RUNTIME": "container", "PHI_OCR_ENGINE": "tesseract"},
        {"PHI_OCR_ENGINE": "none"},
    ],
)
def test_render_refuses_pipeline_when_the_effective_engine_is_none(
    bare_corpus, monkeypatch, capsys, settings
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert ocr_eval.pipeline_ocr()["engine"] == "none"
    with pytest.raises(recorder.RecorderError, match="ocr-engine-off"):
        recorder.render(bare_corpus, renderer=_fake_pages, emit=lambda _: None)
    assert not (bare_corpus / "pages" / "manifest.json").exists()
    # The command line refuses with exit 2 and the code, before anything is drawn.
    assert ocr_eval.main(["render", "--corpus", str(bare_corpus)]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "ocr-engine-off"}
    assert not (bare_corpus / "pages").exists()


def test_render_refuses_a_local_engine_that_cannot_run(bare_corpus, monkeypatch):
    monkeypatch.setenv("PHI_OCR_ENGINE", "tesseract")
    monkeypatch.setattr(clinical_exams, "_ocr_available", lambda _engine: False)
    with pytest.raises(recorder.RecorderError, match="ocr-engine-unavailable"):
        recorder.render(bare_corpus, renderer=_fake_pages, emit=lambda _: None)
    monkeypatch.setattr(recorder.ocr_tesseract, "available", lambda: False)
    with pytest.raises(recorder.RecorderError, match="ocr-engine-unavailable"):
        recorder.render(
            bare_corpus, ocr="tesseract:report:4", renderer=_fake_pages, emit=lambda _: None
        )
    assert not (bare_corpus / "pages" / "manifest.json").exists()


def test_render_refuses_an_ocr_service_that_does_not_answer(bare_corpus, monkeypatch):
    monkeypatch.setenv("PHI_RUNTIME", "container")
    monkeypatch.setenv("PHI_OCR_ENGINE", "tesseract")
    monkeypatch.setenv("PHI_OCR_URL", "http://ocr:8080")
    monkeypatch.setenv("PHI_OCR_RENDER_URL", "http://ocr-render:8080")
    calls = []

    def unreachable(_raw, **_options):
        calls.append(1)

    monkeypatch.setattr(clinical_exams.ocr_service, "remote_text", unreachable)
    effective = ocr_eval.pipeline_ocr()
    assert effective == {"engine": "tesseract", "service": True, "available": None}
    with pytest.raises(recorder.RecorderError, match="ocr-service-unreachable"):
        recorder.render(bare_corpus, renderer=_fake_pages, emit=lambda _: None)
    # Refused at the first scan, and no manifest is written.
    assert len(calls) == 1
    assert not (bare_corpus / "pages" / "manifest.json").exists()


def test_the_render_manifest_and_the_result_header_record_the_effective_engine(corpus, tmp_path):
    rendered = json.loads((corpus / "pages" / "manifest.json").read_text("utf-8"))
    assert rendered["ocr_engine"] == "pipeline"
    assert rendered["ocr_effective"] == LOCAL_TESSERACT
    _run(corpus, tmp_path, FakeRouter(corpus), reports=1, variants="200-0.0")
    header = _lines(tmp_path / "run.jsonl")[0]
    assert header["ocr_effective"] == LOCAL_TESSERACT


def test_ocr_measured_needs_an_engine_reading_with_candidates():
    report = _report()
    assert ocr_eval.ocr_measured(_findings(report))
    for reading in (
        None,
        {},
        clinical_exams._manual("ocr-unavailable"),
        clinical_exams._manual("pdf-text-unavailable"),
        {**_findings(report), "candidates": []},
        {**_findings(report), "reason": "ocr-unavailable"},
        {**_findings(report), "candidates": "rows"},
    ):
        assert not ocr_eval.ocr_measured(reading), reading


def _render_with(root: Path, monkeypatch, reading) -> None:
    """Render `root` with an OCR side that reads every scan as `reading(report)` says."""
    monkeypatch.setattr(
        ocr_eval, "_pipeline_engine", lambda _path, report, _s, _w: (None, reading(report), 1)
    )
    monkeypatch.setattr(ocr_eval, "pipeline_ocr", lambda: dict(LOCAL_TESSERACT))
    recorder.render(root, renderer=_fake_pages, emit=lambda _: None, force=True)


@pytest.mark.parametrize(
    "reading",
    [
        # What stage 1 recorded with OCR off: every scan left for entry by hand.
        lambda _report: clinical_exams._manual("pdf-text-unavailable"),
        lambda _report: clinical_exams._manual("pdf-size-limit"),
        # An engine reading with no candidate row.
        lambda report: {**_findings_for(report), "candidates": []},
    ],
)
def test_a_scan_without_an_ocr_reading_is_never_measured_and_never_passes(
    corpus, tmp_path, monkeypatch, reading
):
    _render_with(corpus, monkeypatch, reading)
    router = FakeRouter(corpus)
    summary, _ = _run(corpus, tmp_path, router)
    # Every scan was sent and scored; none was measured, so the gate cannot pass.
    assert router.calls == 14 and summary["scans"]["ok"] == 14
    assert summary["agreement"]["standard"]["accepted"] == 0
    assert summary["agreement"]["standard"]["accepted_wrong_value"] == 0
    assert summary["scans"]["ocr_not_measured"] == 14
    assert summary["gate"]["verdict"] == "not-measured"
    assert summary["gate"]["standard"]["measured_scans"] == 0
    assert summary["gate"]["footnotes"]["measured_scans"] == 0
    # The offline scorer counts it the same way.
    result = ocr_eval.evaluate(
        corpus, ["agree:pipeline+oracle", f"agree:pipeline+recorded:{tmp_path / 'run.jsonl'}"]
    )["summary"]
    for spec, values in result.items():
        assert values["gate"]["verdict"] == "not-measured", spec
        assert values["ocr_not_measured"] == {"standard": 12, "footnotes": 2}, spec
        assert values["ocr_effective"] == LOCAL_TESSERACT, spec


def test_one_scan_without_ocr_candidates_keeps_the_gate_from_passing(
    corpus, tmp_path, generator, monkeypatch
):
    perfect = _perfect_ocr(generator)

    def reading(report):
        _, findings, _ = perfect(None, report, 0, None)
        return findings

    # Every scan of report 2 is read normally; report 1's scans get no candidate row.
    _render_with(
        corpus,
        monkeypatch,
        lambda report: (
            reading(report) if report["id"] != "r001" else {**reading(report), "candidates": []}
        ),
    )
    summary, _ = _run(corpus, tmp_path, FakeRouter(corpus))
    assert summary["scans"]["ocr_not_measured"] == 7
    assert summary["gate"]["standard"]["measured_scans"] == 6
    assert summary["gate"]["verdict"] == "not-measured"


def _findings_for(report: dict) -> dict:
    """An engine reading of a synthetic report, as `classify_exam_text` makes one."""
    return clinical_exams.classify_exam_text(_generator().report_text(report))


def test_a_key_file_inside_a_git_work_tree_is_refused(tmp_path, monkeypatch):
    # This checkout: refused before the file is read (README.md is not a key file).
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.read_key_file(recorder.CHECKOUT / "README.md")
    # A checkout elsewhere, found by its location.
    checkout = tmp_path / "checkout"
    (checkout / "keys").mkdir(parents=True)
    inside = _key_file(checkout / "keys")
    monkeypatch.setattr(recorder, "CHECKOUT", checkout)
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.read_key_file(inside)
    # Any other git work tree, found by its `.git` entry.
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (other / "a" / "b").mkdir(parents=True)
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.read_key_file(_key_file(other / "a" / "b"))
    # The transcribe step refuses it before anything else is read or sent.
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.transcribe(tmp_path, out=tmp_path / "run.jsonl", key_file=inside)
    # Outside every work tree the key is read.
    outside = tmp_path / "outside"
    outside.mkdir()
    assert recorder.read_key_file(_key_file(outside)) == CANARY


def _tree(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_a_forced_render_refused_partway_leaves_the_earlier_render_as_it_was(
    corpus, generator, monkeypatch
):
    before = _tree(corpus / "pages")
    perfect = _perfect_ocr(generator)
    seen = []

    def failing_service(path, report, seconds, work):
        seen.append(path)
        if len(seen) > 3:
            return None, clinical_exams._manual("ocr-unavailable"), 0
        return perfect(path, report, seconds, work)

    def other_pages(raw: bytes, work: Path):
        pages, count = _fake_pages(raw, work)
        changed = [
            clinical_exams.PageImage(page.number, page.media_type, page.data + b"new")
            for page in pages
        ]
        return changed, count

    monkeypatch.setattr(ocr_eval, "_pipeline_engine", failing_service)
    with pytest.raises(recorder.RecorderError, match="ocr-service-unreachable"):
        recorder.render(corpus, renderer=other_pages, force=True, emit=lambda _: None)
    # Refused at the fourth scan: the manifest and every page are the earlier render's, and
    # no staging folder is left behind.
    assert len(seen) == 4
    assert _tree(corpus / "pages") == before
    assert not [path.name for path in corpus.iterdir() if path.name.startswith(".pages-")]

    # A forced render that succeeds replaces the earlier one as a whole.
    monkeypatch.setattr(ocr_eval, "_pipeline_engine", perfect)
    recorder.render(corpus, renderer=other_pages, force=True, emit=lambda _: None)
    after = _tree(corpus / "pages")
    assert after["manifest.json"] != before["manifest.json"]
    assert set(after) == set(before)
    rendered = json.loads(after["manifest.json"])
    page = next(iter(rendered["scans"].values()))["pages"][0]
    assert after[page["file"]].endswith(b"new")
    assert hashlib.sha256(after[page["file"]]).hexdigest() == page["sha256"]
    assert not [path.name for path in corpus.iterdir() if path.name.startswith(".pages-")]


def test_a_work_tree_check_that_cannot_be_made_refuses_the_key_file(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    key = _key_file(outside)

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "exists", denied)
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.read_key_file(key)


def test_a_symlink_to_a_key_file_inside_a_work_tree_is_refused(tmp_path):
    repository = tmp_path / "repository"
    (repository / ".git").mkdir(parents=True)
    target = _key_file(repository)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = outside / "key.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("creating a symbolic link is not permitted here")
    with pytest.raises(recorder.RecorderError, match="key-file-in-work-tree"):
        recorder.read_key_file(link)
