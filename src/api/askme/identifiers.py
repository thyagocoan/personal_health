"""Ask me identifiers: the sources, the scan and the redaction (ASK_ME.md 4.4; ADR-022; ASKME-06).

Nothing that identifies the owner leaves the PC. This module knows the owner's identifiers
(``load``), finds them and the identifier patterns in text (``Scanner.scan``), and removes them
from journal and document text (``Scanner.redact``). ``askme/context.py`` uses it to build the
records block, and the turn (ASKME-08) uses it for the typed question and the final body scan.

**Sources (``load``), fail closed (M2).** Each source tells "none recorded" (an empty value) from
"could not read" (any error, or a value of the wrong shape): the latter raises
:class:`IdentifierSourcesUnavailable` (503 ``identifier_sources_unavailable``) naming the source
by a fixed code, and nothing is sent.

| Source | Read | Identifiers |
|---|---|---|
| ``profile`` | ``profile.get()`` | display name, location, date of birth |
| ``clinical`` | ``clinical.status()["documents"]`` | every document title and filename |
| ``apple_health`` | ``sync.source_labels()`` (frozenset) | device and source names |
| ``owner_list`` | ``askme.settings()`` | ``never_send`` words, ``name_variants`` (H1.1) |

**Matching (H1.6).** Text is NFKC-normalised, then lower-cased with accents removed. Every owner
identifier matches whatever its length: the display name, each name variant, each token of the
name and of the variants (except the particles ``da de do das dos e del la y`` on their own), the
location, every never-send word, every document title and filename, and every source label. An
identifier matches as a whole folded string bounded by token edges at both ends (for one under 6
characters that is a whole token). The only exception is for the typed question: a document
title that is itself a catalogue test or panel name (``clinical_exams.exam_key_for_name``, for
example "Hemograma") does not block it. The final body scan reads the question the same way,
since the bytes are the same; everywhere else (block lines, journal and document text, earlier
turns) titles match.

**Patterns (all owner-derived text).** Email; URL (``http(s)://``, ``ftp://``, ``www.`` and bare
domains); phone (8 or more digits in groups of at most 5 joined by single separators; a 1-digit
group only as a ``-`` check digit); CPF; CNS (15 digits); ID numbers (8 or more digits in a row,
not after PMID, PMCID, DOI, NCT or ISRCTN); CRM, COREN, CRF and the other council numbers; CEP;
an honorific with up to four capitalised names (``ask._NAME_HONORIFIC`` widened, plus the
``Sr(a)`` form); and the date of birth in ISO, day-first, compact and written forms (Portuguese,
English and Spanish). **Dates are not identifiers (D2):** a run that is only a calendar date with
a real month (1-12) and day (1-31), ISO or day-first with a 4-digit year, is masked before the
number rules run, so "2026-03-02" never reads as a phone or an ID.

**Journal and document text, extra rules (H1.3-H1.5).**

* Label-anchored redaction: from a label to the end of its line, everything (the label too) is
  replaced. Labels are folded, may end with ``:`` or ``.``, and cover Portuguese, English and
  Spanish (``LABELS``). ``Para`` counts only at the start of a line followed by ``:``.
* Runs of 5 or more digits, and codes ``[A-Z]{1,3}-?\\d{5,}``, unless followed by a decimal part
  or a unit.
* OCR text (``method = "ocr"``): name and variant tokens of 5 or more characters also match at
  edit distance 1 or less, and the date of birth also matches with the OCR confusions 0/O, 1/l
  (and I) and 5/S.

``redact`` replaces every match with ``[removed]``; the caller then scans the result again and
withholds the item on any remaining hit. Hits carry fixed codes and positions only. Nothing here
logs, and no exception or ``repr`` carries an identifier or a value.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from .. import clinical_exams
from ..research import index as research_index
from . import rules

REMOVED = "[removed]"
#: The 422 check code for an identifier in the typed question (2.2 step 3).
IDENTIFIER = "identifier"
SOURCES_UNAVAILABLE = "identifier_sources_unavailable"
AFTER_BUILD = "identifier_after_build"
SOURCES = ("profile", "clinical", "apple_health", "owner_list")
#: Name particles that are never identifiers on their own (H1.6); they still match inside the
#: whole name.
PARTICLES = frozenset({"da", "de", "do", "das", "dos", "e", "del", "la", "y"})
SHORT_IDENTIFIER = 6
FUZZY_MIN_CHARS = 5
#: Shown with the 422 check. Signed wording (HS-BATCH-3 Minor 1).
IDENTIFIER_REASON = (
    "This question holds something that looks like a personal identifier: a name, date of "
    "birth, address, contact detail or ID number, a document title or file name, a device name, "
    "or a word on your Never send these words list. It was not sent. Remove it and ask again."
)

# Fixed hit codes (never the matched text).
OWNER_KINDS = ("name", "location", "never_send", "document_title", "filename", "source_label")
PATTERN_CODES = (
    "birth_date",
    "email",
    "url",
    "phone",
    "cpf",
    "cns",
    "id_number",
    "council_number",
    "cep",
    "honorific_name",
    "label",
    "number_run",
    "code",
)


class IdentifierError(Exception):
    """Base of the errors here. ``code`` is fixed; the message is the code only."""

    code = "identifier_error"

    def __init__(self, detail: str | None = None):
        super().__init__(self.code)
        self.detail = detail


class IdentifierSourcesUnavailable(IdentifierError):
    """An identifier source could not be read (M2): 503, nothing is sent. ``detail`` is the
    source code (``SOURCES``)."""

    code = SOURCES_UNAVAILABLE


class IdentifierAfterBuild(IdentifierError):
    """The final body scan found an identifier (L2 bug trap): 500, nothing is sent. ``detail``
    is the part (``question``, ``earlier`` or ``records``)."""

    code = AFTER_BUILD


# --------------------------------------------------------------------------- sources


@dataclass(frozen=True, repr=False, eq=False)
class Identifiers:
    """The owner's identifiers for one turn. Held in memory only; ``repr`` shows nothing."""

    display_name: str | None = None
    name_variants: tuple[str, ...] = ()
    date_of_birth: date | None = None
    location: str | None = None
    titles: tuple[str, ...] = ()
    filenames: tuple[str, ...] = ()
    source_labels: tuple[str, ...] = ()
    never_send: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return "Identifiers(<not shown>)"

    @property
    def name_and_birth_date(self) -> bool:
        """H1.1: journal notes and document text need both, so this PC can remove them."""
        return bool(self.display_name and self.display_name.strip()) and (
            self.date_of_birth is not None
        )


def _read(source: str, call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception:  # noqa: BLE001 - any failure is "could not read" (M2), never "none"
        raise IdentifierSourcesUnavailable(source) from None


def _optional_text(value: Any, source: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IdentifierSourcesUnavailable(source)
    value = value.strip()
    return value or None


def _texts(values: Any, source: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str | bytes) or not isinstance(values, Iterable):
        raise IdentifierSourcesUnavailable(source)
    found = []
    for value in values:
        text = _optional_text(value, source)
        if text is not None:
            found.append(text)
    return tuple(dict.fromkeys(found))


def load(*, profile: Any, clinical: Any, sync: Any, askme: Any) -> Identifiers:
    """Read every identifier source (4.4). Raises :class:`IdentifierSourcesUnavailable` when
    one cannot be read; an empty source is fine."""
    owner = _read("profile", lambda: profile.get())
    if owner is not None and not isinstance(owner, Mapping):
        raise IdentifierSourcesUnavailable("profile")
    owner = owner or {}
    name = _optional_text(owner.get("name"), "profile")
    location = _optional_text(owner.get("location"), "profile")
    dob_text = _optional_text(owner.get("dob"), "profile")
    birth = None
    if dob_text is not None:
        try:
            birth = date.fromisoformat(dob_text)
        except ValueError:
            raise IdentifierSourcesUnavailable("profile") from None

    status = _read("clinical", lambda: clinical.status())
    documents = status.get("documents") if isinstance(status, Mapping) else None
    if not isinstance(documents, list):
        raise IdentifierSourcesUnavailable("clinical")
    titles, filenames = [], []
    for document in documents:
        if not isinstance(document, Mapping):
            raise IdentifierSourcesUnavailable("clinical")
        titles.extend(_texts([document.get("title")], "clinical"))
        filenames.extend(_texts([document.get("filename")], "clinical"))

    labels = _read("apple_health", lambda: sync.source_labels())
    if not isinstance(labels, frozenset | set):
        raise IdentifierSourcesUnavailable("apple_health")

    settings = _read("owner_list", lambda: askme.settings())
    if not isinstance(settings, Mapping):
        raise IdentifierSourcesUnavailable("owner_list")
    return Identifiers(
        display_name=name,
        name_variants=_texts(settings.get("name_variants"), "owner_list"),
        date_of_birth=birth,
        location=location,
        titles=tuple(dict.fromkeys(titles)),
        filenames=tuple(dict.fromkeys(filenames)),
        source_labels=_texts(sorted(labels, key=str) if labels else (), "apple_health"),
        never_send=_texts(settings.get("never_send"), "owner_list"),
    )


# --------------------------------------------------------------------------- folding


def _fold_char(char: str) -> str:
    if char in "\u2018\u2019\u02bc":
        return "'"
    return research_index.fold(char)


class Folded:
    """Text lower-cased without accents, with a map back to the original positions."""

    def __init__(self, text: str):
        out: list[str] = []
        origin: list[int] = []
        for position, char in enumerate(text):
            for folded in _fold_char(char):
                out.append(folded)
                origin.append(position)
        origin.append(len(text))
        self.source = text
        self.text = "".join(out)
        self._origin = origin

    def span(self, start: int, end: int) -> tuple[int, int]:
        if end <= start:
            return self._origin[start], self._origin[start]
        return self._origin[start], self._origin[end - 1] + 1


def fold(text: str) -> str:
    """NFKC, then lower case without accents, whitespace collapsed (the H1.6 folding)."""
    return " ".join(Folded(unicodedata.normalize("NFKC", text)).text.split())


# --------------------------------------------------------------------------- patterns

# D2 (rules.py HS-BATCH-1): a real calendar shape is a date, not an ID.
_DATE_SHAPE = re.compile(rf"(?<![\w.,-])(?:{rules._DATE_RUN.pattern})(?![\w]|[.,-]\d)")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:\b(?:https?|ftp)://|(?<![\w.])www\.)\S+")
_BARE_DOMAIN = re.compile(
    r"(?<![\w@./-])[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\."
    r"(?:com|org|net|br|io|info|gov|edu|co|me|app|ai)\b(?:/\S*)?"
)
# Digit groups joined by single separators (or parentheses); a double separator such as
# " - " ends the run, so a printed range "30 - 400" is two runs.
_PHONE_RUN = re.compile(r"(?<![\w.,])\+?\(?\d+\)?(?:(?:[ .-]|(?<=\))|(?=\())\(?\d+\)?)*(?![\w])")
# A span of years ("2009-2010") is not a phone number.
_YEAR_RANGE = re.compile(r"(?:19|20)\d{2}[ ]?[-/][ ]?(?:19|20)\d{2}")
_CPF = re.compile(r"(?<![\w.,])\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?![\w]|[.,]\d)")
_CNS = re.compile(r"(?<![\w.,])\d{3}[ ]?\d{4}[ ]?\d{4}[ ]?\d{4}(?![\w]|[.,]\d)")
_ID_RUN = re.compile(r"(?<!\d)\d{8,}(?!\d)")
_ID_PREFIX = re.compile(r"(?:pmid|pmcid|pmc|doi|nct|isrctn)\W{0,3}$")
_COUNCIL = re.compile(
    r"(?<!\w)(?:crm|coren|crf|cro|crp|crn|crefito|crbm)(?!\w)[\s:/.-]*(?:[a-z]{2}(?!\w)[\s:/.-]*)?"
    r"\d[\d.]*(?:[-/\s]*[a-z]{2}(?!\w))?"
)
# A bare eight-digit CEP is an ID run (which keeps the PMID/DOI/NCT exception).
_CEP = re.compile(r"(?<![\w.,])(?:\d{5}|\d{2}\.\d{3})-\d{3}(?![\w]|[.,]\d)")
# D2: a date shape whose month or day is not real ("33.02.2026") is an ID; real ones are
# masked before this runs.
_DATE_LIKE = re.compile(r"(?<![\w.,-])\d{1,4}[-.]\d{1,2}[-.]\d{2,4}(?![\w]|[.,-]\d)")
_NAME_WORD = r"[A-ZÀ-ÖØ-Þ][\w'’-]*"
_PARTICLE = r"(?i:da|de|do|das|dos|e|del|la|y)"
_HONORIFIC = re.compile(
    r"(?<!\w)(?:(?i:dr|dra|mr|mrs|ms|miss|sr|sra|srta|prof|profa|doutor|doutora|doctor|doctora)"
    r"\.?|(?i:sr)[ \t]*\([ \t]*(?i:a)[ \t]*\)\.?)"
    rf"[ \t]+{_NAME_WORD}(?:[ \t]+(?:{_PARTICLE}[ \t]+)?{_NAME_WORD}){{0,3}}"
)
_UNIT_WORDS = (
    "mg|g|kg|mcg|ug|μg|ng|pg|ml|dl|l|mmol|umol|μmol|nmol|pmol|mol|meq|ui|iu|u|mui|miu|uui|μui|uiu|"
    "mm3|mm³|mm|cm|m|km|kcal|cal|kj|steps|passos|pasos|bpm|mmhg|min|h|s|fl|cells|celulas|"
    "copies|copias|unidades|units|mil|x10|x 10|%"
)
_UNIT_AFTER = rf"\s*/?\s*(?:{_UNIT_WORDS})(?![a-z])"
_NUMBER_RUN = re.compile(rf"(?<![\w.,])\d{{5,}}(?![.,]\d)(?!{_UNIT_AFTER})(?!\d)")
_CODE = re.compile(rf"(?<![A-Za-z0-9])[A-Z]{{1,3}}-?\d{{5,}}(?![.,]\d)(?!{_UNIT_AFTER})(?!\d)")

#: Label-anchored redaction (H1.3), folded. Spec labels plus their EN and ES equivalents.
LABELS = (
    # Portuguese
    "paciente",
    "nome",
    "nome social",
    "data de nascimento",
    "nascimento",
    "dn",
    "nasc",
    "rg",
    "cpf",
    "cns",
    "prontuario",
    "registro",
    "atendimento",
    "pedido",
    "protocolo",
    "convenio",
    "plano",
    "carteirinha",
    "matricula",
    "medico",
    "solicitante",
    "crm",
    "endereco",
    "telefone",
    "tel",
    "fone",
    "celular",
    "e-mail",
    "email",
    "sr(a)",
    # English
    "patient",
    "name",
    "date of birth",
    "dob",
    "d.o.b",
    "address",
    "phone",
    "telephone",
    "physician",
    "requested by",
    "mrn",
    "medical record",
    # Spanish
    "nombre",
    "fecha de nacimiento",
    "direccion",
    "telefono",
    "correo",
    "historia clinica",
    "expediente",
    "dni",
)


def _label_pattern() -> re.Pattern:
    parts = []
    for label in sorted(LABELS, key=len, reverse=True):
        body = r"\s+".join(re.escape(word) for word in label.split())
        body = body.replace(r"e\-mail", r"e-?mail")
        head = r"(?<!\w)" if label[0].isalnum() else ""
        tail = r"(?!\w)" if label[-1].isalnum() else ""
        parts.append(head + body + tail)
    return re.compile("|".join(parts))


_LABEL = _label_pattern()
_PARA = re.compile(r"^[ \t]*para[ \t]*:", re.MULTILINE)

_MONTHS = {
    1: ("january", "jan", "janeiro", "enero"),
    2: ("february", "feb", "fevereiro", "fev", "febrero"),
    3: ("march", "mar", "marco", "marzo"),
    4: ("april", "apr", "abril", "abr"),
    5: ("may", "maio", "mai", "mayo"),
    6: ("june", "jun", "junho", "junio"),
    7: ("july", "jul", "julho", "julio"),
    8: ("august", "aug", "agosto", "ago"),
    9: ("september", "sept", "sep", "setembro", "set", "septiembre", "setiembre"),
    10: ("october", "oct", "outubro", "out", "octubre"),
    11: ("november", "nov", "novembro", "noviembre"),
    12: ("december", "dec", "dezembro", "dez", "diciembre", "dic"),
}
_OCR_DIGITS = {"0": "[0o]", "1": "[1li|]", "5": "[5s]"}


def _digits(text: str, ocr: bool) -> str:
    if not ocr:
        return text
    return "".join(_OCR_DIGITS.get(char, re.escape(char)) for char in text)


def _number(value: int, ocr: bool) -> str:
    """A day or month: with or without its leading zero."""
    plain = str(value)
    if value < 10:
        return rf"(?:{_digits('0', ocr)}?{_digits(plain, ocr)})"
    return f"(?:{_digits(plain, ocr)})"


def _birth_patterns(birth: date, ocr: bool) -> re.Pattern:
    day = _number(birth.day, ocr)
    month_number = _number(birth.month, ocr)
    names = "|".join(sorted(_MONTHS[birth.month], key=len, reverse=True))
    month = rf"(?:{month_number}|(?:{names})\.?)"
    month_name = rf"(?:(?:{names})\.?)"
    year4 = _digits(f"{birth.year:04d}", ocr)
    year = rf"(?:{year4}|{_digits(f'{birth.year % 100:02d}', ocr)})"
    sep = r"(?:\s*[-/.]\s*|\s+(?:de|of|del)\s+|\s*,\s*|\s+)"
    ordinal = r"(?:st|nd|rd|th|º|o)?"
    d2 = _digits(f"{birth.day:02d}", ocr)
    m2 = _digits(f"{birth.month:02d}", ocr)
    y2 = _digits(f"{birth.year % 100:02d}", ocr)
    forms = (
        rf"{day}{ordinal}{sep}{month}{sep}{year}",
        rf"{year4}{sep}{month}{sep}{day}",
        rf"{month_name}{sep}{day}{ordinal}{sep}{year}",
        rf"{d2}{m2}{year4}",
        rf"{year4}{m2}{d2}",
        rf"{d2}{m2}{y2}",
    )
    return re.compile(r"(?<![\w])(?:" + "|".join(forms) + r")(?![\w])")


# --------------------------------------------------------------------------- hits


@dataclass(frozen=True)
class Hit:
    """One match: a fixed code and its span in the original text. Never the text itself."""

    code: str
    start: int
    end: int


def _merge(hits: Iterable[Hit]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for start, end in sorted((hit.start, hit.end) for hit in hits if hit.end > hit.start):
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def _within_one(a: str, b: str) -> bool:
    """Levenshtein distance of 1 or less."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) == len(b):
            i += 1
        j += 1
    return edits + (len(b) - j) + (len(a) - i) <= 1


def _term_pattern(term: str) -> str:
    body = r"\s+".join(re.escape(part) for part in term.split())
    head = r"(?<!\w)" if term[:1].isalnum() or term[:1] == "_" else ""
    tail = r"(?!\w)" if term[-1:].isalnum() or term[-1:] == "_" else ""
    return head + body + tail


def _compile_terms(terms: Iterable[str]) -> re.Pattern | None:
    ordered = sorted(set(terms), key=lambda term: (-len(term), term))
    if not ordered:
        return None
    return re.compile("|".join(_term_pattern(term) for term in ordered))


def _name_tokens(name: str) -> list[str]:
    return [token for token in re.split(r"[^\w]+", fold(name)) if token]


class Scanner:
    """The owner's identifiers and the patterns, compiled once per turn.

    ``scan`` returns hits; ``redact`` returns the text with every hit replaced by
    ``[removed]``. ``free_text`` adds the H1.3-H1.5 rules (labels, number runs and codes);
    ``ocr`` adds the fuzzy name and date-of-birth confusions; ``question`` applies the
    catalogue-title exception (the typed question, and the question part of the final scan).
    """

    def __init__(self, identifiers: Identifiers | None = None):
        ids = identifiers or Identifiers()
        self.identifiers = ids
        kinds: dict[str, str] = {}

        def add(term: str | None, kind: str) -> None:
            folded = fold(term) if term else ""
            if folded and folded not in PARTICLES:
                kinds.setdefault(folded, kind)

        names = [ids.display_name, *ids.name_variants]
        tokens: set[str] = set()
        for name in names:
            if not name:
                continue
            add(name, "name")
            for token in _name_tokens(name):
                if token not in PARTICLES:
                    tokens.add(token)
                    add(token, "name")
        add(ids.location, "location")
        for word in ids.never_send:
            add(word, "never_send")
        for label in ids.source_labels:
            add(label, "source_label")
        for filename in ids.filenames:
            add(filename, "filename")
        catalogue_titles: set[str] = set()
        for title in ids.titles:
            folded = fold(title)
            if not folded or folded in PARTICLES:
                continue
            kinds.setdefault(folded, "document_title")
            if clinical_exams.exam_key_for_name(title) is not None:
                catalogue_titles.add(folded)
        # A term that is also a name, word or label keeps that kind, so it still blocks.
        exempt = {term for term in catalogue_titles if kinds.get(term) == "document_title"}
        self._kinds = kinds
        self._all = _compile_terms(kinds)
        self._question = _compile_terms(term for term in kinds if term not in exempt)
        self._fuzzy = sorted(token for token in tokens if len(token) >= FUZZY_MIN_CHARS)
        birth = ids.date_of_birth
        self._birth = _birth_patterns(birth, False) if birth else None
        self._birth_ocr = _birth_patterns(birth, True) if birth else None

    def __repr__(self) -> str:
        return "Scanner(<not shown>)"

    # ----------------------------------------------------------------- scanning

    def _owner_hits(self, folded: Folded, *, question: bool, ocr: bool) -> list[Hit]:
        hits: list[Hit] = []
        pattern = self._question if question else self._all
        if pattern is not None:
            for match in pattern.finditer(folded.text):
                kind = self._kinds.get(" ".join(match[0].split()), "name")
                hits.append(Hit(kind, *folded.span(match.start(), match.end())))
        birth = self._birth_ocr if ocr else self._birth
        if birth is not None:
            for match in birth.finditer(folded.text):
                hits.append(Hit("birth_date", *folded.span(match.start(), match.end())))
        if ocr and self._fuzzy:
            for match in re.finditer(r"\w+", folded.text):
                word = match[0]
                if len(word) >= FUZZY_MIN_CHARS - 1 and any(
                    _within_one(word, token) for token in self._fuzzy
                ):
                    hits.append(Hit("name", *folded.span(match.start(), match.end())))
        return hits

    @staticmethod
    def _pattern_hits(source: str, folded: Folded, *, free_text: bool) -> list[Hit]:
        hits: list[Hit] = []
        text = folded.text
        # D2: real dates are masked so they never read as numbers; "#" breaks every run.
        masked = _DATE_SHAPE.sub(lambda m: "#" * len(m[0]), text)

        def add(code: str, pattern: re.Pattern, target: str) -> None:
            for match in pattern.finditer(target):
                hits.append(Hit(code, *folded.span(match.start(), match.end())))

        add("email", _EMAIL, text)
        add("url", _URL, text)
        add("url", _BARE_DOMAIN, text)
        add("cpf", _CPF, masked)
        add("cns", _CNS, masked)
        add("cep", _CEP, masked)
        add("council_number", _COUNCIL, masked)
        for match in _DATE_LIKE.finditer(masked):
            if sum(char.isdigit() for char in match[0]) >= 8:
                hits.append(Hit("id_number", *folded.span(match.start(), match.end())))
        for match in _ID_RUN.finditer(masked):
            if not _ID_PREFIX.search(masked[: match.start()]):
                hits.append(Hit("id_number", *folded.span(match.start(), match.end())))
        for match in _PHONE_RUN.finditer(masked):
            if _phone(match[0]) and not _ID_PREFIX.search(masked[: match.start()]):
                hits.append(Hit("phone", *folded.span(match.start(), match.end())))
        for match in _HONORIFIC.finditer(source):
            hits.append(Hit("honorific_name", match.start(), match.end()))
        if free_text:
            add("number_run", _NUMBER_RUN, masked)
            for match in _CODE.finditer(source):
                hits.append(Hit("code", match.start(), match.end()))
            hits.extend(_label_hits(folded))
        return hits

    def scan(
        self, text: str, *, free_text: bool = False, ocr: bool = False, question: bool = False
    ) -> list[Hit]:
        """Every hit in ``text``, in order. Positions index ``text`` after NFKC."""
        if not isinstance(text, str):
            raise TypeError("text-invalid")
        source = unicodedata.normalize("NFKC", text)
        folded = Folded(source)
        hits = self._owner_hits(folded, question=question, ocr=ocr)
        hits += self._pattern_hits(source, folded, free_text=free_text)
        return sorted(hits, key=lambda hit: (hit.start, hit.end, hit.code))

    def redact(self, text: str, *, ocr: bool = False) -> tuple[str, int]:
        """Journal or document text with every hit (free-text rules) replaced by
        ``[removed]``, and the number of replacements. Scan the result again before use."""
        source = unicodedata.normalize("NFKC", text)
        spans = _merge(self.scan(source, free_text=True, ocr=ocr))
        if not spans:
            return source, 0
        out, at = [], 0
        for start, end in spans:
            out.append(source[at:start])
            out.append(REMOVED)
            at = end
        out.append(source[at:])
        return "".join(out), len(spans)

    def clean(self, text: str, *, ocr: bool = False) -> tuple[str | None, int]:
        """``redact`` then the re-scan (4.4): the redacted text, or None when an identifier
        still matches (the item is withheld). The count is the number of replacements."""
        redacted, count = self.redact(text, ocr=ocr)
        if self.scan(redacted, free_text=True, ocr=ocr):
            return None, count
        return redacted, count

    # ----------------------------------------------------------------- the question

    def question_checks(self, question: str) -> list[rules.Check]:
        """The typed question (4.4 table): every hit is blocking, 422 ``presend_blocked`` with
        code ``identifier``. The question is never rewritten."""
        hits = self.scan(question, question=True)
        return [
            rules.Check(IDENTIFIER, IDENTIFIER_REASON, start, end) for start, end in _merge(hits)
        ]

    # ----------------------------------------------------------------- the final scan

    def final_scan(
        self, *, question: str, earlier: Sequence[Any] = (), records: Sequence[str] = ()
    ) -> None:
        """L2: the owner-derived parts of the outgoing body, on every attempt. ``earlier`` is
        ``answer.EarlierTurn`` objects or ``{"question", "sentences"}`` mappings; ``records``
        the block lines. Public abstracts are not scanned. Raises :class:`IdentifierAfterBuild`
        on any hit."""
        if self.scan(question, question=True):
            raise IdentifierAfterBuild("question")
        for turn in earlier:
            if isinstance(turn, Mapping):
                texts = [turn.get("question", ""), *turn.get("sentences", ())]
            else:
                texts = [turn.question, *turn.sentences]
            if any(self.scan(text) for text in texts if isinstance(text, str)):
                raise IdentifierAfterBuild("earlier")
        if any(self.scan(line) for line in records):
            raise IdentifierAfterBuild("records")

    def final_scan_payload(self, payload: Mapping[str, Any]) -> None:
        """``final_scan`` over an ``answer.AnswerRequest.payload``: ``question``, ``earlier``
        and the ``records`` lines; ``papers`` are not scanned (L2)."""
        records = payload.get("records") or []
        self.final_scan(
            question=payload.get("question", ""),
            earlier=payload.get("earlier") or [],
            records=[item.get("line", "") for item in records],
        )


def _phone(run: str) -> bool:
    """8 or more digits in at least two groups of 1 to 5 digits, single separators. A group of
    one digit only as a final ``-`` check digit; a ``.`` followed by 1 or 2 digits is a decimal
    part, not a separator."""
    if _YEAR_RANGE.fullmatch(run):
        return False
    groups = re.findall(r"\d+", run)
    if len(groups) < 2 or sum(len(group) for group in groups) < 8:
        return False
    if any(len(group) > 5 for group in groups):
        return False
    if re.search(r"\.\d{1,2}(?!\d)", run):
        return False
    for index, group in enumerate(groups[1:], start=1):
        if len(group) == 1 and not (
            index == len(groups) - 1 and run.rstrip(")").endswith("-" + group)
        ):
            return False
    return True


def _label_hits(folded: Folded) -> list[Hit]:
    """H1.3: from a label to the end of its line (the label included)."""
    hits = []
    text = folded.text
    for pattern in (_LABEL, _PARA):
        for match in pattern.finditer(text):
            end = text.find("\n", match.start())
            end = len(text) if end < 0 else end
            hits.append(Hit("label", *folded.span(match.start(), end)))
    return hits
