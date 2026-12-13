"""ASKME-06: identifier sources, scan and redaction (ASK_ME.md 4.4, H1.1 to H1.6, M2, L2).

Synthetic data only. The canary owner matches the ASKME-05 document fixtures
(``tests/fixtures/askme/documents``) and ``tests/fixtures/askme/owners/owner_a.json``.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from api.askme import identifiers as idm
from api.askme import rules

ROOT = Path(__file__).resolve().parents[3]
DOCUMENTS = ROOT / "tests" / "fixtures" / "askme" / "documents"
OWNERS = ROOT / "tests" / "fixtures" / "askme" / "owners"
OWNER = json.loads((OWNERS / "owner_a.json").read_text(encoding="utf-8"))
CANARY = OWNER["canary"]


def owner_ids(**changes) -> idm.Identifiers:
    fields = {
        "display_name": OWNER["profile"]["name"],
        "name_variants": tuple(OWNER["settings"]["name_variants"]),
        "date_of_birth": date.fromisoformat(OWNER["profile"]["dob"]),
        "location": OWNER["profile"]["location"],
        "titles": tuple(d["title"] for d in OWNER["documents"]),
        "filenames": tuple(d["filename"] for d in OWNER["documents"]),
        "source_labels": tuple(OWNER["source_labels"]),
        "never_send": tuple(OWNER["settings"]["never_send"]),
    }
    fields.update(changes)
    return idm.Identifiers(**fields)


@pytest.fixture(scope="module")
def scanner() -> idm.Scanner:
    return idm.Scanner(owner_ids())


def codes(hits) -> list[str]:
    return [hit.code for hit in hits]


def fixture_pages() -> list[tuple[str, str, bool]]:
    pages = []
    for path in sorted(DOCUMENTS.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["synthetic"] is True
        for page in data["pages"]:
            pages.append((path.stem, page, data["service"] == "ocr"))
    return pages


# --------------------------------------------------------------------------- sources (M2)


class Profile:
    def __init__(self, value=None, fail=False):
        self.value, self.fail = value, fail

    def get(self):
        if self.fail:
            raise RuntimeError("synthetic failure")
        return self.value


class Clinical:
    def __init__(self, documents=(), fail=False, payload=None):
        self.documents, self.fail, self.payload = list(documents), fail, payload

    def status(self):
        if self.fail:
            raise RuntimeError("synthetic failure")
        return self.payload if self.payload is not None else {"documents": self.documents}


class Sync:
    def __init__(self, labels=frozenset(), fail=False):
        self.labels, self.fail = labels, fail

    def source_labels(self):
        if self.fail:
            raise RuntimeError("synthetic failure")
        return self.labels


class Settings:
    def __init__(self, value=None, fail=False):
        self.value = value if value is not None else {"never_send": [], "name_variants": []}
        self.fail = fail

    def settings(self):
        if self.fail:
            raise RuntimeError("synthetic failure")
        return self.value


def sources(**changes) -> dict:
    base = {
        "profile": Profile(OWNER["profile"]),
        "clinical": Clinical(OWNER["documents"]),
        "sync": Sync(frozenset(OWNER["source_labels"])),
        "askme": Settings(OWNER["settings"]),
    }
    base.update(changes)
    return base


def test_load_reads_every_source():
    ids = idm.load(**sources())
    assert ids.display_name == CANARY["name"]
    assert ids.date_of_birth == date(1983, 4, 7)
    assert ids.location == CANARY["location"]
    assert set(ids.titles) == {d["title"] for d in OWNER["documents"]}
    assert set(ids.filenames) == {d["filename"] for d in OWNER["documents"]}
    assert set(ids.source_labels) == set(OWNER["source_labels"])
    assert ids.never_send == tuple(OWNER["settings"]["never_send"])
    assert ids.name_variants == tuple(OWNER["settings"]["name_variants"])
    assert ids.name_and_birth_date


def test_none_recorded_is_not_could_not_read():
    ids = idm.load(
        profile=Profile(None), clinical=Clinical([]), sync=Sync(frozenset()), askme=Settings()
    )
    assert ids.display_name is None and ids.date_of_birth is None
    assert ids.titles == ids.filenames == ids.source_labels == ids.never_send == ()
    assert not ids.name_and_birth_date


@pytest.mark.parametrize(
    ("source", "change"),
    [
        ("profile", {"profile": Profile(fail=True)}),
        ("profile", {"profile": Profile("not a mapping")}),
        ("profile", {"profile": Profile({"name": "X", "dob": "07/04/1983"})}),
        ("profile", {"profile": Profile({"name": 12})}),
        ("profile", {"profile": object()}),
        ("clinical", {"clinical": Clinical(fail=True)}),
        ("clinical", {"clinical": Clinical(payload={"documents": "x"})}),
        ("clinical", {"clinical": Clinical(payload={"results": []})}),
        ("clinical", {"clinical": Clinical([{"title": 5, "filename": "a.pdf"}])}),
        ("apple_health", {"sync": Sync(fail=True)}),
        ("apple_health", {"sync": Sync(["a list is not the contract"])}),
        ("apple_health", {"sync": Sync(frozenset({3}))}),
        ("apple_health", {"sync": object()}),
        ("owner_list", {"askme": Settings(fail=True)}),
        ("owner_list", {"askme": Settings({"never_send": "word", "name_variants": []})}),
    ],
)
def test_an_unreadable_source_fails_closed(source, change):
    with pytest.raises(idm.IdentifierSourcesUnavailable) as caught:
        idm.load(**sources(**change))
    assert caught.value.code == "identifier_sources_unavailable"
    assert caught.value.detail == source
    assert str(caught.value) == "identifier_sources_unavailable"
    assert caught.value.__cause__ is None


def test_no_identifier_in_repr_or_exceptions():
    ids = owner_ids()
    assert "Quenildo" not in repr(ids) and "1983" not in repr(ids)
    assert "Quenildo" not in repr(idm.Scanner(ids))
    error = idm.IdentifierAfterBuild("question")
    assert str(error) == "identifier_after_build" and error.detail == "question"


# --------------------------------------------------------------------------- H1.6 matching


def test_every_identifier_matches_whatever_its_length():
    ids = idm.Identifiers(display_name="Li Wu da Costa", titles=("Synthetic lab",))
    scanner = idm.Scanner(ids)
    # A 2-character name token is a whole token, never part of a word.
    assert codes(scanner.scan("Li said hello")) == ["name"]
    assert scanner.scan("lipid and lithium") == []
    assert codes(scanner.scan("met WU today")) == ["name"]
    # Particles never match alone, but the whole name does.
    assert scanner.scan("dose da manha de hoje") == []
    assert "name" in codes(scanner.scan("Li Wu da Costa wrote"))
    # A title of 6 or more characters matches as a whole folded string, accent- and
    # case-folded, bounded by token edges.
    assert codes(scanner.scan("my SYNTHETIC   lab results")) == ["document_title"]
    assert scanner.scan("my synthetic labs") == []
    assert scanner.scan("a synthetic test lab") == []


def test_folding_matches_accents_and_case():
    scanner = idm.Scanner(idm.Identifiers(display_name="José Ñandú", location="São Paulo"))
    assert codes(scanner.scan("JOSE went to sao paulo")) == ["name", "location"]
    assert codes(scanner.scan("ñandu")) == ["name"]


def test_every_kind_of_identifier_is_found(scanner):
    found = {
        "Quenildo": "name",
        "the paixeiro file": "name",
        "Cidade Exemplo": "location",
        "bairro modelo": "never_send",
        "Vizinho Zorvaldo": "never_send",
        "laudo-pv-2026-03.pdf": "filename",
        "Exames Alvorada Q.V.P.": "document_title",
        "relogio de quenildo": "source_label",
        "Apple Watch Sintetico": "source_label",
    }
    for text, kind in found.items():
        assert kind in codes(scanner.scan(text)), text


def test_the_title_exception_is_only_for_a_catalogue_title_in_the_typed_question(scanner):
    # "Hemograma" is a document title and a catalogue panel name.
    assert scanner.question_checks("What did my hemograma show?") == []
    assert codes(scanner.scan("What did my hemograma show?")) == ["document_title"]
    # The same title in a note is redacted, and a non-catalogue title still blocks.
    assert scanner.redact("Fiz o hemograma hoje.")[0] == "Fiz o [removed] hoje."
    assert scanner.question_checks("What is in Receita sintetica?")
    # Filenames and names never have the exception.
    named = idm.Scanner(idm.Identifiers(display_name="Ferritina Souza", titles=("Ferritina",)))
    assert named.question_checks("my ferritina results")
    assert idm.Scanner(idm.Identifiers(filenames=("Hemograma",))).question_checks("hemograma?")


def test_question_checks_are_fixed_422_checks(scanner):
    checks = scanner.question_checks("Is Quenildo born 07/04/1983 ok?")
    assert checks and all(isinstance(c, rules.Check) for c in checks)
    assert {c.code for c in checks} == {"identifier"}
    assert all(c.message == idm.IDENTIFIER_REASON for c in checks)
    assert [(c.start, c.end) for c in checks] == [(3, 11), (17, 27)]


def test_the_identifier_reason_is_the_signed_wording():
    assert idm.IDENTIFIER_REASON == (
        "This question holds something that looks like a personal identifier: a name, date of"
        " birth, address, contact detail or ID number, a document title or file name, a device"
        " name, or a word on your Never send these words list. It was not sent. Remove it and"
        " ask again."
    )


# --------------------------------------------------------------------------- patterns


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("write to someone@example.org now", "email"),
        ("see https://example.org/x", "url"),
        ("see www.lab-sintetico.example", "url"),
        ("see lab-sintetico.com.br", "url"),
        ("call (11) 5555-0142", "phone"),
        ("call +55 11 98765-4321", "phone"),
        ("card 7731 0042 9981", "phone"),
        ("rg 12.345.678-9", "phone"),
        ("cpf 123.456.789-09", "cpf"),
        ("cpf 12345678909", "id_number"),
        ("cns 123 4567 8901 2345", "cns"),
        ("id 88213907", "id_number"),
        ("CRM 991122-SP", "council_number"),
        ("coren-sp 12345", "council_number"),
        ("CEP 01234-567", "cep"),
        ("CEP 01.234-567", "cep"),
        ("Dra. Ofélia Rimbauld signed", "honorific_name"),
        ("DR. XAVIER PLUMBEO", "honorific_name"),
        ("Sr(a). QUENILDO VARGASTROM, apresentar", "honorific_name"),
        ("born 1983-04-07", "birth_date"),
        ("born 07/04/1983", "birth_date"),
        ("born 7/4/83", "birth_date"),
        ("born 07.04.1983", "birth_date"),
        ("born 7 de abril de 1983", "birth_date"),
        ("born April 7, 1983", "birth_date"),
        ("born 7th April 1983", "birth_date"),
        ("nacido el 7 de abril de 1983", "birth_date"),
        ("born 07041983", "birth_date"),
    ],
)
def test_patterns(scanner, text, code):
    assert code in codes(scanner.scan(text)), codes(scanner.scan(text))


@pytest.mark.parametrize(
    "text",
    [
        "my ferritin on 2026-03-02",
        "between 02.03.2026 and 2026-09-11",
        "collected 02/03/2026 07:40",
        "printed range: 150000 - 450000",
        "printed range: 30 - 400",
        "values 13.5 12.0 15.5",
        "studies from 2009-2010",
        "PMID 12345678",
        "NCT01234567",
        "steps 10432 on 2026-12-10",
        "R1 | blood result | Ferritin | 25 | ng/mL | printed range: 30 a 400 | 2026-03-02",
        "platelets 250.000 /mm3",
    ],
)
def test_dates_ranges_and_values_are_not_identifiers(text):
    # D2: an ISO or day-first date with a real month and day is never read as an ID.
    assert idm.Scanner().scan(text) == []


@pytest.mark.parametrize(
    "text", ["ref 2026-13-02", "ref 2026-02-32", "ref 33.02.2026", "ref 12.13.2026"]
)
def test_a_date_shape_without_a_real_month_and_day_is_an_id(text):
    assert idm.Scanner().scan(text)


def test_the_birth_date_never_hides_behind_the_date_rule(scanner):
    assert codes(scanner.scan("on 1983-04-07")) == ["birth_date"]
    assert scanner.scan("on 1983-04-08") == []


# --------------------------------------------------------------------------- free text


@pytest.mark.parametrize("label", idm.LABELS)
def test_every_label_redacts_to_the_end_of_its_line(label):
    scanner = idm.Scanner()
    text = f"Kept line one.\n{label.title()}: Wxyz Qrst 4821\nKept line two."
    redacted, count = scanner.redact(text)
    assert redacted == "Kept line one.\n[removed]\nKept line two.", label
    assert count == 1


@pytest.mark.parametrize(
    "text",
    [
        "PACIENTE: Wxyz",
        "Nome social: Wxyz",
        "Data de Nascimento: 01/02/2000",
        "Prontuário PRT-0000001",
        "Convênio: Plano Ouro",
        "Médico solicitante: Wxyz",
        "Endereço: Rua Wxyz",
        "E-mail: x",
        "Fecha de nacimiento: x",
        "Dirección: x",
        "Teléfono: x",
        "DOB. 01/02/2000",
        "Sr(a). Wxyz",
    ],
)
def test_labels_are_case_and_accent_folded_in_three_languages(text):
    assert idm.Scanner().redact(text)[0] == "[removed]"


def test_para_is_a_label_only_at_a_line_start_with_a_colon():
    scanner = idm.Scanner()
    assert scanner.redact("Para: Wxyz Qrst")[0] == "[removed]"
    assert scanner.redact("  para : Wxyz")[0] == "[removed]"
    kept = "Tomar para dor de cabeça.\nPara melhorar o sono."
    assert scanner.redact(kept) == (kept, 0)


def test_number_runs_and_codes_unless_a_unit_or_decimal_follows():
    scanner = idm.Scanner()
    assert scanner.redact("Lote 4471932 aberto")[0] == "Lote [removed] aberto"
    assert scanner.redact("ref 12345.")[0] == "ref [removed]."
    assert scanner.redact("code PRT4471932 and AB-00123 kept")[0] == (
        "code [removed] and [removed] kept"
    )
    for kept in (
        "Leucocitos 12345 /mm3",
        "Plaquetas 250000 mm3",
        "steps 12345 steps",
        "valor 12345,6 g",
        "volume 12345.6",
        "1234 is four digits",
        "B12 and T4",
    ):
        assert scanner.redact(kept) == (kept, 0), kept
    # Not applied outside journal and document text.
    assert scanner.scan("Pedido 4471932") == []


def test_ocr_text_matches_names_at_edit_distance_one_and_birth_date_confusions(scanner):
    ocr = "Pacienle: QUENILD0 VARGASTR0M PAIXElRO nasc O7/O4/l983 and 07/04/1S83"
    redacted, _ = scanner.redact(ocr, ocr=True)
    for token in CANARY["name_tokens"]:
        assert token not in redacted.casefold()
    assert "1983" not in redacted and "l983" not in redacted and "1S83" not in redacted
    # Not without the OCR rules: a misread name is just a word there.
    assert "QUENILD0" in scanner.redact("x QUENILD0 x")[0]
    # Short tokens (under 5 characters) are never fuzzy.
    short = idm.Scanner(idm.Identifiers(display_name="Ana Lu"))
    assert short.redact("Ama Lo", ocr=True) == ("Ama Lo", 0)
    # Distance 2 is not matched.
    assert "QUENIL00" in scanner.redact("QUENIL00", ocr=True)[0]


@pytest.mark.parametrize(("stem", "page", "ocr"), fixture_pages())
def test_document_fixtures_lose_every_canary(scanner, stem, page, ocr):
    """§3.2 fixtures without the zone rules (worst case): the canary name, date of birth,
    record number and physicians are absent after redaction, and the re-scan is clean."""
    cleaned, count = scanner.clean(page, ocr=ocr)
    assert cleaned is not None and count > 0, stem
    folded = idm.fold(cleaned)
    for token in CANARY["name_tokens"]:
        assert token not in folded, (stem, token)
    for form in ("07/04/1983", "o7/04/1983", "1983"):
        assert form not in folded, (stem, form)
    assert CANARY["record_digits"] not in cleaned and "447i932" not in folded
    for physician in CANARY["physicians"]:
        assert physician.casefold() not in folded, (stem, physician)
    assert scanner.scan(cleaned, free_text=True, ocr=ocr) == []


def test_the_prescription_name_after_sr_a_and_para_is_removed(scanner):
    data = json.loads((DOCUMENTS / "prescription.json").read_text(encoding="utf-8"))
    for line in data["mid_page_identifier_lines"]:
        cleaned, _ = scanner.clean(line)
        assert "quenildo" not in idm.fold(cleaned) and "vargastrom" not in idm.fold(cleaned)
    # Even for an owner with no name recorded, the labels and the honorific remove them.
    bare = idm.Scanner()
    for line in data["mid_page_identifier_lines"]:
        assert "vargastrom" not in idm.fold(bare.redact(line)[0])


def test_clean_withholds_when_the_rescan_still_hits():
    # A name token that is the redaction marker's own word: every redaction leaves a hit.
    scanner = idm.Scanner(idm.Identifiers(display_name="Removed Wxyz"))
    assert scanner.clean("Paciente: Wxyz") == (None, 1)
    assert scanner.clean("Nothing to remove here.") == ("Nothing to remove here.", 0)


def test_never_send_words_are_redacted_from_free_text(scanner):
    assert scanner.redact("Ran with vizinho zorvaldo again")[0] == "Ran with [removed] again"


# --------------------------------------------------------------------------- final scan (L2)


def test_the_final_scan_covers_owner_derived_parts_only(scanner):
    payload = {
        "question": "What did my hemograma show?",
        "earlier": [{"question": "And ferritin?", "sentences": ["Ferritin was 25 [R1]."]}],
        "records": [{"ref": "R1", "line": "R1 | blood result | Ferritin | 25 | 2026-09-11"}],
        # L2: abstracts are not scanned for owner tokens.
        "papers": [{"ref": "P1", "abstract": "Quenildo et al. studied 1983-04-07 cohorts."}],
    }
    scanner.final_scan_payload(payload)
    for part, change in (
        ("question", {"question": "Quenildo here"}),
        ("earlier", {"earlier": [{"question": "q", "sentences": ["Bairro Modelo"]}]}),
        ("records", {"records": [{"ref": "R1", "line": "R1 | profile | Cidade Exemplo"}]}),
    ):
        with pytest.raises(idm.IdentifierAfterBuild) as caught:
            scanner.final_scan_payload({**payload, **change})
        assert caught.value.detail == part
        assert str(caught.value) == "identifier_after_build"


def test_titles_match_in_earlier_turns_and_records(scanner):
    with pytest.raises(idm.IdentifierAfterBuild):
        scanner.final_scan(question="ok", earlier=[{"question": "my hemograma?", "sentences": []}])
    with pytest.raises(idm.IdentifierAfterBuild):
        scanner.final_scan(question="ok", records=['R1 | journal note | x | "hemograma"'])
