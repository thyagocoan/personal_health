import os
import struct
import sys
import time
from base64 import b64encode
from datetime import date, timedelta
from pathlib import Path

import pytest

from api import clinical_exams


def test_brazilian_test_request_distinguishes_requested_items_from_mentions():
    findings = clinical_exams.classify_exam_text(
        "Histórico: ferritina\n"
        "SOLICITAÇÃO DE EXAMES\n"
        "1. Hemograma completo\n"
        "40302580 - Creatinina\n"
        "Colesterol total, HDL-colesterol, LDL-colesterol e triglicerídeos\n"
        "Não solicitar vitamina D\n"
        "Observações: exames anteriores\n"
        "Potássio\n"
    )
    assert findings["kind"] == "request"
    assert findings["candidates"] == []
    assert [exam["key"] for exam in findings["request_exams"]] == [
        "full_blood_count",
        "creatinine",
        "total_cholesterol",
        "hdl",
        "ldl",
        "triglycerides",
    ]
    assert {"ferritin", "potassium", "vitamin_d"} <= {item["key"] for item in findings["exams"]}


def test_portuguese_results_retain_actual_value_unit_comparators_and_page():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\n"
        "Data da coleta: 13/02/2011\n"
        "Hemoglobina: 15,5 g/dL  [11,1 a 19,9]\n"
        "Creatinina\nResultado: ≤0,50 mg/dL\n"
        "Valor de referência: 0,50 a 1,50 mg/dL\n"
        "Ferritina: ≥22 ng/mL\n"
        "Sódio: 111 mmol/L - 199 mmol/L\n"
        "Zinco: 111,0 µg/dL\n"
        "\f"
        "Resultado: 33,3 ng/mL\n"
        "Colhido em 15/02/2011\n"
        "Vitamina D 44,4 ng/mL\n"
    )
    assert findings["kind"] == "lab" and findings["request_exams"] == []
    assert "report_date" not in findings
    rows = {candidate["exam_key"]: candidate for candidate in findings["candidates"]}
    assert set(rows) == {"haemoglobin", "creatinine", "ferritin", "zinc", "vitamin_d"}
    assert rows["haemoglobin"]["reference_range"] == "11,1 a 19,9"
    assert rows["creatinine"]["value"] == "≤0,50"
    assert rows["ferritin"]["value"] == "≥22"
    assert rows["zinc"]["unit"] == "µg/dL"
    assert rows["vitamin_d"]["date"] == "2011-02-15"
    assert rows["vitamin_d"]["source_page"] == 2


def test_does_not_guess_ambiguous_english_dates_or_results_without_units():
    findings = clinical_exams.classify_exam_text(
        "Synthetic pathology report\nCollection date: 02/03/2011\n"
        "Platelet count 10^9/L\nFerritin 22\n"
        "Tissue transglutaminase IgA: non-reactive\nVitamin B12 88 pmol/L\n"
    )
    assert findings["kind"] == "lab"
    assert "report_date" not in findings
    assert [candidate["value"] for candidate in findings["candidates"]] == [
        "non-reactive",
        "88",
    ]
    assert all("date" not in candidate for candidate in findings["candidates"])


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("PRESCRIÇÃO MÉDICA\nTomar 1 comprimido", "prescription"),
        ("Ressonância magnética\nRelatório", "imaging"),
        ("Atestado médico\nConsulta", "other"),
        ("\f\n", "unknown"),
    ],
)
def test_non_pathology_documents_stay_out_of_candidate_results(text, kind):
    findings = clinical_exams.classify_exam_text(text)
    assert findings["kind"] == kind
    assert not findings["candidates"] and not findings["request_exams"]


def _synthetic_pdf(pages=(("Laboratory report", "Creatinine: 0.80 mg/dL"),), size=12) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for lines in pages:
        text = b" 0 -40 Td ".join(b"(" + line.encode("ascii") + b") Tj" for line in lines)
        stream = b"BT /F1 %d Tf 45 700 Td " % size + text + b" ET"
        number = len(objects) + 1
        kids.append(b"%d 0 R" % number)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (number + 1)
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    result = b"%PDF-1.4\n"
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


@pytest.mark.skipif(
    not clinical_exams._pdftotext_path(), reason="Local PDF text utility unavailable"
)
def test_reads_pdf_with_installed_extractor_and_removes_transient_file(tmp_path):
    assert clinical_exams.inspect_pdf(_synthetic_pdf())["extraction"] == "manual"
    findings = clinical_exams.inspect_pdf(_synthetic_pdf(), private_directory=tmp_path)
    assert findings["kind"] == "lab" and findings["method"] == "text"
    assert findings["candidates"][0]["value"] == "0.80"
    assert list(tmp_path.iterdir()) == []


def test_sparse_documents_use_bounded_local_windows_ocr(tmp_path, monkeypatch):
    path = tmp_path / "fixture.pdf"
    path.write_bytes(b"%PDF-1.4\n% image fixture")
    command_calls = []

    def extract(arguments, timeout):
        command_calls.append((arguments, timeout))
        if "-Language" not in arguments:
            return ""
        return "Solicitacao de exames\n1. Ferritina"

    monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: str(tmp_path / "pdftotext"))
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: str(tmp_path / "powershell"))
    monkeypatch.setattr(clinical_exams, "_extract", extract)
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["method"] == "ocr" and findings["kind"] == "request"
    assert findings["request_exams"][0]["key"] == "ferritin"
    assert command_calls[-1][0][-4:] == ["-Path", str(path), "-Language", "pt-BR"]
    assert command_calls[-1][1] == clinical_exams.OCR_SECONDS
    # The OCR script receives the same limits the Python side enforces.
    limits = command_calls[-1][0]
    assert limits[limits.index("-MaxBytes") + 1] == str(clinical_exams.MAX_PDF_BYTES)
    assert limits[limits.index("-MaxPages") + 1] == str(clinical_exams.OCR_MAX_PAGES)


def _keys(findings, field):
    return [item["exam_key" if field == "candidates" else "key"] for item in findings[field]]


def test_every_alias_resolves_to_its_own_exam_over_its_full_span():
    checked = 0
    for group, (_, exams) in clinical_exams.EXAM_GROUPS.items():
        for key, labels in exams.items():
            assert clinical_exams._ALIASES[key][0] == group
            for label in labels:
                # A closing bracket, as in "Lp(a)", is the only character outside the match.
                text = clinical_exams.fold_text(label).rstrip(")")
                matches = list(clinical_exams._ALIASES_PATTERN.finditer(text))
                assert [match.span() for match in matches] == [(0, len(text))], label
                assert clinical_exams._exam_key(matches[0]) == key, label
                checked += 1
    assert checked > 300


def test_similar_exam_names_are_not_read_as_other_exams():
    findings = clinical_exams.classify_exam_text(
        "Solicitação de exames\n"
        "Vitamina C\n"
        "Vitamina E\n"
        "Vitamina K\n"
        "T4 livre\n"
        "Lipoproteína de baixa densidade\n"
        "Vitamina D3 2000 UI\n"
    )
    assert _keys(findings, "request_exams") == ["vitamin_c", "free_t4"]
    assert _keys(findings, "exams") == ["vitamin_c", "free_t4"]
    supplement = clinical_exams.classify_exam_text("Vitamina D3 2000 UI")
    assert supplement["exams"] == []
    # The exams themselves are still recognised when written out.
    named = clinical_exams.classify_exam_text(
        "Pedido de exames\nVitamina A\nLipoproteína (a)\nLp(a)\nFerritina\nTGP\n"
    )
    assert _keys(named, "request_exams") == [
        "vitamin_a",
        "lipoprotein_a",
        "ferritin",
        "alt",
    ]
    aliases = {exam["key"]: exam["aliases"] for exam in named["exams"]}
    assert aliases["lipoprotein_a"] == ["lipoproteina a", "lp a"]


def test_result_label_only_pairs_with_the_test_named_directly_above():
    skipped = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nGlicose\nFrutosamina\nResultado: 333 umol/L\n"
    )
    assert skipped["kind"] == "lab" and skipped["candidates"] == []
    paired = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nGlicose\nMaterial: soro\n\nMétodo: enzimático\nResultado: 99 mg/dL\n"
    )
    assert [(row["exam_key"], row["value"]) for row in paired["candidates"]] == [("glucose", "99")]


def test_footnote_marks_do_not_join_values_and_unit_powers_survive():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\n"
        "Creatinina 1,1¹ mg/dL\n"
        "Glicose 99² mg/dL\n"
        "eGFR 77 mL/min/1,73 m²\n"
        "Hemácias 5,5 milhões/mm³\n"
        "Vitamina B₁₂ 444 pg/mL\n"
        "Potassium² 5.5 mmol/L\n"
    )
    assert [(row["exam_key"], row["value"], row["unit"]) for row in findings["candidates"]] == [
        ("creatinine", "1,1", "mg/dL"),
        ("glucose", "99", "mg/dL"),
        ("egfr", "77", "mL/min/1,73 m²"),
        ("red_blood_cells", "5,5", "milhões/mm³"),
        ("b12", "444", "pg/mL"),
        ("potassium", "5.5", "mmol/L"),
    ]


def test_reference_rows_after_a_heading_are_not_draft_results():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\n"
        "Colesterol HDL 33 mg/dL\n"
        "Valores de referencia\n"
        "Colesterol HDL: > 44 mg/dL\n"
        "Colesterol LDL: < 111 mg/dL\n"
        "Sódio: 111 mmol/L - 199 mmol/L\n"
        "\n"
        "Triglicerídeos 155 mg/dL\n"
        "Triglicerídeos: < 166 mg/dL\n"
        "TSH: < 0,01 mUI/L\n"
    )
    assert [(row["exam_key"], row["value"]) for row in findings["candidates"]] == [
        ("hdl", "33"),
        ("triglycerides", "155"),
        ("tsh", "< 0,01"),
    ]
    # A measured value directly under the heading ends the reference block.
    resumed = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nValores de referência:\nFerritina: > 22 ng/mL\nTSH 3,3 mUI/L\n"
        "Ferritina 222 ng/mL\n"
    )
    assert _keys(resumed, "candidates") == ["tsh", "ferritin"]


def test_request_list_survives_page_breaks_and_history_notes():
    findings = clinical_exams.classify_exam_text(
        "Pedido de exames\n"
        "1. Hemograma\n"
        "\f"
        "2. Ferritina - histórico de anemia\n"
        "Vitamina D (history of deficiency)\n"
        "Antecedentes: TSH alterado\n"
        "Creatinina - já realizado\n"
        "\f"
        "Glicose\n"
        "Observações\n"
        "Potássio\n"
        "\f"
        "Sódio\n"
    )
    assert findings["kind"] == "request" and findings["candidates"] == []
    assert [(exam["key"], exam["source_page"]) for exam in findings["request_exams"]] == [
        ("full_blood_count", 1),
        ("ferritin", 2),
        ("vitamin_d", 2),
        ("glucose", 3),
    ]
    # Without any request heading a later page is never treated as a list.
    loose = clinical_exams.classify_exam_text("Consulta\n\fHemograma\nFerritina\n")
    assert loose["request_exams"] == []


def test_values_and_units_keep_the_spelling_of_the_report():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nTSH: 3,3 µUI/mL (1,1 até 9,9)\nVCM 99 fL\n"
        "Antitransglutaminase IgA: Não reagente\n"
    )
    rows = {row["exam_key"]: row for row in findings["candidates"]}
    assert rows["tsh"]["unit"] == "µUI/mL" and rows["tsh"]["reference_range"] == "1,1 até 9,9"
    assert rows["mcv"]["unit"] == "fL"
    assert rows["ttg_iga"]["value"] == "Não reagente" and rows["ttg_iga"]["unit"] == ""


def test_dash_between_name_and_value_is_not_a_minus_sign():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nTSH-3,3 mUI/L\nT4 livre - 1,5 ng/dL\nFerritina – 222 ng/mL\n"
    )
    assert [(row["exam_key"], row["value"]) for row in findings["candidates"]] == [
        ("tsh", "3,3"),
        ("free_t4", "1,5"),
        ("ferritin", "222"),
    ]


@pytest.mark.parametrize(
    "written",
    [
        (date.today() + timedelta(days=1)).strftime("%d/%m/%Y"),
        (date.today() + timedelta(days=1)).isoformat(),
        "13/02/0001",
        "31/12/1899",
    ],
)
def test_collection_dates_outside_a_plausible_range_are_ignored(written):
    findings = clinical_exams.classify_exam_text(
        f"Laudo laboratorial\nData da coleta: {written}\nTSH 3,3 mUI/L\n"
    )
    assert "report_date" not in findings
    assert [row.get("date") for row in findings["candidates"]] == [None]
    today = date.today()
    current = clinical_exams.classify_exam_text(
        f"Laudo laboratorial\nData da coleta: {today:%d/%m/%Y}\nTSH 3,3 mUI/L\n"
    )
    assert current["report_date"] == today.isoformat()


def test_report_that_mentions_requested_exams_is_a_lab_report():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nExames solicitados: ver abaixo\n"
        "Hemograma e ferritina conforme anexo\nResultado: liberado\n"
    )
    assert findings["kind"] == "lab" and findings["report_markers"] is True
    assert findings["request_exams"] == [] and findings["candidates"] == []
    request = clinical_exams.classify_exam_text("Exames solicitados\nHemograma\n")
    assert request["kind"] == "request" and request["report_markers"] is False
    assert request["version"] == clinical_exams.EXTRACTOR_VERSION
    assert clinical_exams.classify_exam_text(" ")["version"] == clinical_exams.EXTRACTOR_VERSION


def test_text_limit_counts_encoded_bytes():
    accented = "é" * (clinical_exams.MAX_TEXT_BYTES // 2 + 1)
    assert len(accented) < clinical_exams.MAX_TEXT_BYTES
    assert clinical_exams.classify_exam_text(accented)["reason"] == "text-limit"
    assert clinical_exams.classify_exam_text("Ferritina " + "e" * 1000)["extraction"] == "review"


class _Clock:
    """Lets a fake extractor consume its whole timeout without waiting."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.calls = []
        monkeypatch.setattr(clinical_exams.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(clinical_exams, "_pdftotext_path", lambda: "pdftotext")
        monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: "powershell")

    def extractor(self, text="", ocr=None, spend=True):
        def extract(arguments, timeout):
            self.calls.append((arguments, timeout))
            if spend:
                self.now += timeout
            return ocr if "-Language" in arguments else text

        return extract


def _fixture_pdf(tmp_path):
    path = tmp_path / "fixture.pdf"
    path.write_bytes(b"%PDF-1.4\n% synthetic fixture")
    return path


def test_slowest_extraction_stays_within_the_upload_budget(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    monkeypatch.setattr(clinical_exams, "_extract", clock.extractor())
    findings = clinical_exams.inspect_pdf_path(_fixture_pdf(tmp_path))
    assert findings["extraction"] == "manual"
    timeouts = [timeout for _, timeout in clock.calls]
    # Text extraction and one full OCR pass fit; a second pass would not, so it is skipped.
    assert timeouts == [clinical_exams.EXTRACTION_SECONDS, clinical_exams.OCR_SECONDS]
    # Each call may overrun by the one second it waits for the process to exit.
    assert sum(timeouts) + len(timeouts) <= 40
    assert clinical_exams.EXTRACTION_BUDGET_SECONDS + 3 <= 40


def test_second_ocr_language_only_gets_the_time_that_is_left(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)

    def extract(arguments, timeout):
        clock.calls.append((arguments, timeout))
        clock.now += 15 if "-Language" in arguments else 6
        return "" if "-Language" not in arguments else "Synthetic words"

    monkeypatch.setattr(clinical_exams, "_extract", extract)
    clinical_exams.inspect_pdf_path(_fixture_pdf(tmp_path))
    assert [timeout for _, timeout in clock.calls] == [
        clinical_exams.EXTRACTION_SECONDS,
        clinical_exams.OCR_SECONDS,
        clinical_exams.EXTRACTION_BUDGET_SECONDS - 6 - 15,
    ]
    assert [arguments[-1] for arguments, _ in clock.calls[1:]] == ["pt-BR", "en-US"]


def test_text_that_names_no_exam_is_also_read_with_ocr_when_short(tmp_path, monkeypatch):
    filler = "Synthetic letterhead and unrelated words. " * 4
    path = _fixture_pdf(tmp_path)

    clock = _Clock(monkeypatch)
    recognised = "Laboratory report\nFerritin 80 ng/mL"
    monkeypatch.setattr(clinical_exams, "_extract", clock.extractor(filler, recognised, False))
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["method"] == "ocr" and findings["kind"] == "lab"

    # OCR that finds nothing either keeps the embedded text result.
    monkeypatch.setattr(clinical_exams, "_extract", clock.extractor(filler, "Synthetic", False))
    findings = clinical_exams.inspect_pdf_path(path)
    assert findings["method"] == "text" and findings["extraction"] == "review"

    for text in (
        filler + "Ferritina mencionada",
        "\f".join([filler] * (clinical_exams.OCR_TEXT_FALLBACK_PAGES + 1)),
    ):
        clock.calls.clear()
        monkeypatch.setattr(clinical_exams, "_extract", clock.extractor(text, recognised, False))
        assert clinical_exams.inspect_pdf_path(path)["method"] == "text"
        assert len(clock.calls) == 1


def test_transient_copy_is_recognisable_and_a_failed_delete_keeps_the_result(tmp_path, monkeypatch):
    seen = []

    def inspect_path(path):
        seen.append((path.name, path.read_bytes()))
        return {"kind": "lab", "extraction": "review"}

    monkeypatch.setattr(clinical_exams, "inspect_pdf_path", inspect_path)
    raw = _synthetic_pdf()
    assert clinical_exams.inspect_pdf(raw, private_directory=tmp_path)["kind"] == "lab"
    assert seen[0][0].startswith(clinical_exams.TRANSIENT_PREFIX) and seen[0][1] == raw
    assert list(tmp_path.iterdir()) == []

    def locked(self, missing_ok=False):
        raise PermissionError("synthetic lock")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", locked)
        assert clinical_exams.inspect_pdf(raw, private_directory=tmp_path)["kind"] == "lab"
    (leftover,) = tmp_path.iterdir()
    assert leftover.name.startswith(clinical_exams.TRANSIENT_PREFIX)

    # A running extraction keeps its fresh copy; an abandoned one is swept.
    unrelated = tmp_path / "clinical.sqlite3"
    unrelated.write_bytes(b"synthetic")
    assert clinical_exams.sweep_transient_copies(tmp_path) == 0 and leftover.exists()
    stale = time.time() - clinical_exams.TRANSIENT_MAX_AGE_SECONDS - 5
    os.utime(leftover, (stale, stale))
    assert clinical_exams.sweep_transient_copies(tmp_path) == 1
    assert list(tmp_path.iterdir()) == [unrelated]


def test_extraction_errors_are_reported_separately_from_cleanup(tmp_path, monkeypatch):
    def unwritable(*arguments, **options):
        raise PermissionError("synthetic")

    monkeypatch.setattr(clinical_exams.tempfile, "NamedTemporaryFile", unwritable)
    findings = clinical_exams.inspect_pdf(_synthetic_pdf(), private_directory=tmp_path)
    assert findings["reason"] == "pdf-text-unavailable"


def test_helper_programs_are_resolved_from_trusted_locations(tmp_path, monkeypatch):
    windows = sys.platform == "win32"
    name = "pdftotext.exe" if windows else "pdftotext"
    current = tmp_path / "current"
    scripts = tmp_path / "scripts"
    tools = tmp_path / "tools"
    for directory in (current, scripts, tools):
        directory.mkdir()
    (current / name).write_bytes(b"synthetic")
    (current / name).chmod(0o755)
    (scripts / ("pdftotext.cmd" if windows else "pdftotext.sh")).write_bytes(b"synthetic")
    monkeypatch.chdir(current)

    def search(*entries):
        monkeypatch.setenv("PATH", os.pathsep.join(str(entry) for entry in entries))
        return clinical_exams._pdftotext_path()

    # Neither the current directory, a relative entry nor a script wrapper is accepted.
    assert search(current, ".", "", "tools", scripts) is None
    (tools / name).write_bytes(b"synthetic")
    (tools / name).chmod(0o755)
    assert search(current, scripts, tools) == str((tools / name).resolve())

    system = tmp_path / "Windows"
    shell = system / "System32" / "WindowsPowerShell" / "v1.0"
    shell.mkdir(parents=True)
    monkeypatch.setattr(clinical_exams.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", str(system))
    assert clinical_exams._powershell_path() is None
    (shell / "powershell.exe").write_bytes(b"synthetic")
    assert clinical_exams._powershell_path() == str(shell / "powershell.exe")
    monkeypatch.setenv("SystemRoot", "relative")
    assert clinical_exams._powershell_path() is None
    monkeypatch.setattr(clinical_exams.sys, "platform", "linux")
    monkeypatch.setenv("SystemRoot", str(system))
    assert clinical_exams._powershell_path() is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR only")
def test_ocr_script_reads_the_first_pages_of_a_long_pdf(tmp_path):
    powershell = clinical_exams._powershell_path()
    if powershell is None:
        pytest.skip("Windows PowerShell unavailable")
    path = tmp_path / "long.pdf"
    pages = [(f"Synthetic page {number}", "Creatinine 0.80 mg/dL") for number in range(1, 6)]
    path.write_bytes(_synthetic_pdf(pages, size=24))
    text = clinical_exams._extract(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(clinical_exams.OCR_SCRIPT),
            "-MaxPages",
            "2",
            "-Path",
            str(path),
            "-Language",
            "en-US",
        ],
        clinical_exams.OCR_SECONDS,
    )
    if text is None:
        pytest.skip("Windows OCR language pack unavailable")
    # Five pages with a two-page limit: the first two are read instead of refusing the file.
    assert text.count("\f") == 1 and "page 1" in text and "page 3" not in text


@pytest.mark.parametrize(
    ("printed", "key"),
    [
        ("Ferritina", "ferritin"),
        ("  - FERRITINA:", "ferritin"),
        ("TSH (Hormônio tireoestimulante)", "tsh"),
        ("Hemoglobina glicada - HbA1c", "a1c"),
        ("Hemoglobina", "haemoglobin"),
        ("Colesterol HDL", "hdl"),
        ("Lp(a)", "lipoprotein_a"),
        ("Vitamina B₁₂", "b12"),
        ("Saturação da transferrina", "transferrin_saturation"),
        # Free PSA has its own key now, apart from total PSA.
        ("PSA livre", "free_psa"),
        # Another test, a qualified test or two tests in one name map to nothing.
        ("PSA livre e total", None),
        ("Creatinina urinária", None),
        ("Ferritina sérica", None),
        ("Índice de saturação de transferrina", None),
        ("Vitamina D3", None),
        ("Sódio e potássio", None),
        ("Sódio / Potássio", None),
        ("Frutosamina", None),
        ("", None),
        ("()", None),
    ],
)
def test_printed_name_maps_to_an_exam_only_when_it_is_that_exam_alone(printed, key):
    assert clinical_exams.exam_key_for_name(printed) == key


def test_every_exam_label_maps_back_to_its_own_exam():
    for group, (_, exams) in clinical_exams.EXAM_GROUPS.items():
        for key, labels in exams.items():
            assert clinical_exams.exam_key_for_name(labels[0]) == key
            assert clinical_exams.exam_label(key) == labels[0]
            assert clinical_exams.exam_group(key) == group
    assert clinical_exams.exam_label("synthetic") is None
    assert clinical_exams.exam_group("synthetic") is None


def _listing(*pages, total=None):
    lines = [f"pages {len(pages) if total is None else total}"]
    for number, (kind, data) in enumerate(pages, start=1):
        lines.append(f"page {number} {kind} {b64encode(data).decode()}")
    return "\r\n".join(lines)


_PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
_JPEG = b"\xff\xd8\xff" + b"synthetic"


def test_render_listing_is_validated_before_any_page_is_used(monkeypatch):
    pages, total = clinical_exams._page_images(_listing(("png", _PNG), ("jpeg", _JPEG), total=7))
    assert total == 7
    assert pages == [
        clinical_exams.PageImage(1, "image/png", _PNG),
        clinical_exams.PageImage(2, "image/jpeg", _JPEG),
    ]
    encoded = b64encode(_PNG).decode()
    for listing in (
        "",
        "pages 1",
        "pages 0\npage 1 png " + encoded,
        "pages 1\npage 2 png " + encoded,
        "pages 1\npage 1 png " + encoded + "\npage 2 png " + encoded,
        "pages 2\npage 1 png " + encoded + "\npage 1 png " + encoded,
        "pages 1\npage 1 gif " + encoded,
        "pages 1\npage 1 jpeg " + encoded,
        "pages 1\npage 1 png not-base64!",
        "pages 1\npage 1 png " + encoded + " extra",
        "pages one\npage 1 png " + encoded,
        _listing(*[("png", _PNG)] * (clinical_exams.RENDER_MAX_PAGES + 1)),
    ):
        assert clinical_exams._page_images(listing) is None, listing[:40]
    monkeypatch.setattr(clinical_exams, "RENDER_PAGE_BYTES", len(_PNG) - 1)
    assert clinical_exams._page_images(_listing(("png", _PNG))) is None
    monkeypatch.setattr(clinical_exams, "RENDER_PAGE_BYTES", len(_PNG))
    monkeypatch.setattr(clinical_exams, "RENDER_TOTAL_BYTES", 2 * len(_PNG) - 1)
    assert clinical_exams._page_images(_listing(("png", _PNG), ("png", _PNG))) is None


def test_rendering_uses_a_swept_transient_copy_and_the_shared_limits(tmp_path, monkeypatch):
    calls = []

    def extract(arguments, timeout, *, limit):
        copy = Path(arguments[arguments.index("-Path") + 1])
        calls.append((arguments, timeout, limit, copy.name, copy.read_bytes()))
        return _listing(("png", _PNG), total=3)

    shell = str(tmp_path / "powershell")
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: shell)
    monkeypatch.setattr(clinical_exams, "_extract", extract)
    raw = _synthetic_pdf()
    pages, total = clinical_exams.render_pdf_pages(raw, private_directory=tmp_path, timeout=7)
    assert total == 3 and [page.number for page in pages] == [1]
    arguments, timeout, limit, name, copied = calls[0]
    assert arguments[0] == shell and str(clinical_exams.RENDER_SCRIPT) in arguments
    assert name.startswith(clinical_exams.TRANSIENT_PREFIX) and name.endswith(".pdf")
    assert copied == raw and timeout == 7 and limit > clinical_exams.RENDER_TOTAL_BYTES
    for option, value in (
        ("-MaxBytes", clinical_exams.MAX_PDF_BYTES),
        ("-MaxPages", clinical_exams.RENDER_MAX_PAGES),
        ("-MaxSide", clinical_exams.RENDER_LONGEST_SIDE),
        ("-JpegAboveBytes", clinical_exams.RENDER_JPEG_ABOVE_BYTES),
        ("-MaxPageBytes", clinical_exams.RENDER_PAGE_BYTES),
        ("-MaxTotalBytes", clinical_exams.RENDER_TOTAL_BYTES),
    ):
        assert arguments[arguments.index(option) + 1] == str(value)
    assert (clinical_exams.RENDER_MAX_PAGES, clinical_exams.RENDER_LONGEST_SIDE) == (16, 2000)
    # Nothing is left in the profile, and nothing but the PDF copy was ever written there.
    assert list(tmp_path.iterdir()) == []

    def locked(self, missing_ok=False):
        raise PermissionError("synthetic lock")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", locked)
        assert clinical_exams.render_pdf_pages(raw, private_directory=tmp_path)[1] == 3
    (leftover,) = tmp_path.iterdir()
    stale = time.time() - clinical_exams.TRANSIENT_MAX_AGE_SECONDS - 5
    os.utime(leftover, (stale, stale))
    assert clinical_exams.sweep_transient_copies(tmp_path) == 1

    # Unusable input, a failed script and a missing renderer all give no pages.
    for unusable in (b"", b"synthetic", b"%PDF-" + b"0" * clinical_exams.MAX_PDF_BYTES):
        assert clinical_exams.render_pdf_pages(unusable, private_directory=tmp_path) is None
    assert clinical_exams.render_pdf_pages(raw, private_directory=None) is None
    assert clinical_exams.render_pdf_pages(raw, private_directory=tmp_path, timeout=0) is None
    monkeypatch.setattr(clinical_exams, "_extract", lambda arguments, timeout, *, limit: None)
    assert clinical_exams.render_pdf_pages(raw, private_directory=tmp_path) is None
    monkeypatch.setattr(clinical_exams, "_powershell_path", lambda: None)
    assert clinical_exams.render_pdf_pages(raw, private_directory=tmp_path) is None
    assert clinical_exams.can_render_pdf_pages() is False
    assert list(tmp_path.iterdir()) == []


def _image_size(page):
    if page.media_type == "image/png":
        return struct.unpack(">II", page.data[16:24])
    return None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows page rendering only")
def test_render_script_draws_real_pages_within_the_caps(tmp_path, monkeypatch):
    if not clinical_exams.can_render_pdf_pages():
        pytest.skip("Windows PowerShell unavailable")
    lines = [(f"Synthetic page {number}", "Creatinine 0.80 mg/dL") for number in range(1, 6)]
    raw = _synthetic_pdf(lines, size=24)
    rendered = clinical_exams.render_pdf_pages(raw, private_directory=tmp_path)
    if rendered is None:
        pytest.skip("Windows PDF renderer unavailable")
    pages, total = rendered
    assert total == 5 and [page.number for page in pages] == [1, 2, 3, 4, 5]
    assert {page.media_type for page in pages} == {"image/png"}
    # US Letter pages come out 2000 pixels tall.
    assert {_image_size(page) for page in pages} == {(1545, 2000)}
    assert list(tmp_path.iterdir()) == []

    # A long document is rendered up to the page cap, and the page count is still reported.
    monkeypatch.setattr(clinical_exams, "RENDER_MAX_PAGES", 2)
    pages, total = clinical_exams.render_pdf_pages(raw, private_directory=tmp_path)
    assert total == 5 and [page.number for page in pages] == [1, 2]
    # The size cap ends the document early as well; pages that fit are still returned.
    monkeypatch.setattr(clinical_exams, "RENDER_MAX_PAGES", 16)
    monkeypatch.setattr(clinical_exams, "RENDER_TOTAL_BYTES", len(pages[0].data) + 1000)
    pages, total = clinical_exams.render_pdf_pages(raw, private_directory=tmp_path)
    assert total == 5 and [page.number for page in pages] == [1]
    # Pages that would be large as PNG are sent as JPEG instead.
    monkeypatch.setattr(clinical_exams, "RENDER_TOTAL_BYTES", 12 * 1024 * 1024)
    monkeypatch.setattr(clinical_exams, "RENDER_JPEG_ABOVE_BYTES", 1)
    pages, _ = clinical_exams.render_pdf_pages(raw, private_directory=tmp_path)
    assert {page.media_type for page in pages} == {"image/jpeg"}
    assert all(page.data.startswith(b"\xff\xd8\xff") for page in pages)
    # A page that is too large either way fails the document instead of sending part of it.
    monkeypatch.setattr(clinical_exams, "RENDER_PAGE_BYTES", 1000)
    assert clinical_exams.render_pdf_pages(raw, private_directory=tmp_path) is None
    assert (
        clinical_exams.render_pdf_pages(b"%PDF-1.4\nsynthetic", private_directory=tmp_path) is None
    )
    assert list(tmp_path.iterdir()) == []


# HEALTH-03C: the flag a report printed after a range, in each row shape that reads one.
_FLAGGED_REPORT = (
    "Synthetic pathology report\n"
    "Collected: 23/04/2011\n"
    "HAEMOGLOBIN 222 g/L (100 - 200) H\n"
    "HCT 0.99 (0.11 - 0.88) H\n"
    "LDL Chol. 3.3 (< 2.2) mmol/L *\n"
    "PLATELETS 99 x10 ^9 /L (111 - 555) l\n"
    "Triglyceride 1.1 (< 2.2) mmol/L\n"
    "URINALYSIS\n"
    "pH 9.5 (1.0-9.0) H\n"
)


def test_the_flag_printed_after_a_range_is_kept_verbatim_beside_the_unchanged_row():
    findings = clinical_exams.classify_exam_text(_FLAGGED_REPORT)
    flags = {row["exam_key"]: row.get("printed_flag") for row in findings["candidates"]}
    assert flags == {
        "haemoglobin": "H",  # after the range that follows the unit
        "haematocrit": "H",  # a unitless ratio and its range
        "ldl": "*",  # the range printed before the unit
        "platelets": "l",  # as printed: never upper-cased or read as "low"
        "triglycerides": None,  # nothing printed: no key at all
        "urine_ph": "H",  # a bare number and its range
    }
    assert "printed_flag" not in next(
        row for row in findings["candidates"] if row["exam_key"] == "triglycerides"
    )
    # Value, unit, range and everything else are read exactly as without the flags.
    plain = clinical_exams.classify_exam_text(
        _FLAGGED_REPORT.replace(") H\n", ")\n").replace(" *\n", "\n").replace(") l\n", ")\n")
    )
    unflagged = [
        {key: value for key, value in row.items() if key != "printed_flag"}
        for row in findings["candidates"]
    ]
    assert unflagged == plain["candidates"]
    assert {key: value for key, value in findings.items() if key != "candidates"} == {
        key: value for key, value in plain.items() if key != "candidates"
    }


def test_a_printed_flag_keeps_the_report_spelling_and_is_never_derived():
    findings = clinical_exams.classify_exam_text(
        "Laudo laboratorial\nData da coleta: 13/02/2011\n"
        # Above its range with no flag printed, and a flag printed beside a value within it.
        "Hemoglobina: 22,2 g/dL 11,1 a 19,9\n"
        "Ferritina 222 ng/mL [22 a 444] *\n"
        "Potássio: 9,9 mmol/L (1,1 - 8,8) Ĥ\n"
    )
    rows = {row["exam_key"]: row for row in findings["candidates"]}
    assert "printed_flag" not in rows["haemoglobin"]
    assert rows["ferritin"]["printed_flag"] == "*"
    # Folded for matching, but kept in the report's own spelling.
    assert rows["potassium"]["printed_flag"] == "Ĥ"
    assert rows["potassium"]["reference_range"] == "1,1 - 8,8"
    assert clinical_exams.MAX_PRINTED_FLAG == 8
