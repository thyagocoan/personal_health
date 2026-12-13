"""Ask me context: the local planner, the records block, earlier turns and the preview hash.

Design: docs/architecture/ASK_ME.md section 4 (4.1 to 4.4), 2.2 steps 4 and 6, 3.6; ADR-022;
ASKME-06. Everything here runs on the PC. Nothing is sent from this module; the turn (ASKME-08)
sends what :func:`build_context` returns, after its own checks.

**One call per prepare or turn.** :func:`build_context` reads the conversation's earlier sent
turns and, with own data on, the owner's identifiers and the store contracts the conversation's
categories allow, and returns a :class:`Context`:

* ``earlier``: the last 4 **sent** turns (4.1) as ``answer.EarlierTurn`` (question and shown
  sentences), at most 12,000 characters. With own data off only turns that used no own data;
  with it on, any. Each turn is scanned (4.4 "Earlier turns") and a hit drops it.
* ``records``: the block items as ``answer.RecordItem`` (R1 to R60), the lines of 4.2,
  ``|``-separated, ordered by category then newest date. ``block`` is the lines joined by
  newlines, at most 12,000 characters and 60 items.
* ``withheld``, ``dropped`` (over the size limit) and ``unavailable`` (H1.1, read failures,
  search off) for the preview; ``counts``, ``field_classes`` and ``receipt()`` for the share log
  and the sealed receipt; ``preview_sha256(paper_ids)`` (M5).

With own data off nothing but the Ask me store's history is read, so two owners send the same
bytes for the same question.

**Planner (4.2), deterministic, no model.** It reads the question and the previous question:

| Category | Matched by | Selection |
|---|---|---|
| Blood results | catalogue test names (``ask._test_spans`` with ``clinical_exams.exam_key_for_name``; a panel means its member tests) or result words ("results", "exames", "lab", ...) | named tests: newest 6 results each, at most 8 tests; result words only: the newest report's results, at most 40 (with a time window: the newest 40 in it) |
| Activity and sleep | the closed ``METRIC_WORDS`` (English, Portuguese, Spanish) | at most 4 metrics; daily rows for a window of 31 days or less (default: the last 7 days), else weekly rows from Monday, newest 26; blood pressure at most 30 readings (default 30 days); body at most 20 measurements (default 90 days); workouts at most 20 (default 30 days) |
| Medicines and notes | the owner's listed names (``ask.fold_listed_terms``), or medicine words for "my medicines"; doses need a named medicine and a dose or log word; journal notes by free-text search | at most 20 entries (current ones for medicine words); at most 30 doses (default 30 days); at most 5 notes, 2,500 characters in total, 800 each |
| Profile and documents | ``PROFILE_WORDS``; document text by free-text search | one profile row; at most 4 chunks, 5,000 characters in total, 1,500 each |

Time words ("last month", "since March", "no último mês", "in 2025") become a date window
(:func:`parse_window`); the model never gets today's date (A-5), and ``planner_date`` is only
hashed. Nothing matched means no block and ``no_records`` (``texts.NO_RECORDS_TEXT``).

**Allowlists (4.2, R7, M3).** Only the fields in the 4.2 table, written by software. Printed
value, unit and range must pass the M3 character allowlist and their length caps; a field that
fails, or a value this PC cannot convert, is written ``<field>: withheld on this PC``. A printed
test name (no ``exam_key``) that fails withholds the whole item. Apple Health missing values are
``no data``, never 0, and a recorded 0 stays 0. An empty printed unit, range or flag is
``none printed`` only when provenance proves a reading found none (:func:`absence_proven`),
otherwise ``not saved`` (HS-BATCH-2 M3). Ranges and flags are the report's own: the
``position`` text is the panels placement against the printed range (``FLAG_WORDS`` and the HP
texts, kept equal to ``panels_ui.js`` and ``health_page.js`` by a unit test); nothing here
computes a range or a flag. Every structured item is scanned too (4.4), and a hit withholds it.
Journal and document text is redacted (``identifiers.Scanner.clean``), then scanned again, and a
remaining hit withholds the item ("may hold an identifier").

**H1.1.** Journal notes and document text are unavailable unless the profile has a display name
and a date of birth (``JOURNAL_UNAVAILABLE_TEXT``, ``DOCUMENTS_UNAVAILABLE_TEXT``).

**Budget order** past 12,000 characters or 60 items: items named in the question first, then
newest, then by search score. The rest are listed as "not sent: over the size limit".

**Bug trap.** The finished question, earlier turns and block are scanned once more (L2); a hit
raises ``identifiers.IdentifierAfterBuild`` (500 ``identifier_after_build``).

**Preview (M5).** ``preview_sha256`` is SHA-256 over ``"phi askme preview v1" || 0x00 ||
conversation_id || 0x00 || canonical JSON {question (NFKC), earlier, block, categories,
include_age_sex, paper_ids, planner_date}``. :class:`PreviewRegistry` keeps ``preview_id ->
(conversation_id, hash, expiry)`` in memory only: single use, bound to the conversation, 10
minutes.

Nothing here logs, and no exception carries a value.
"""

from __future__ import annotations

import calendar
import hmac
import json
import math
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from .. import clinical_exams
from ..research import ask
from . import answer, identifiers, rules, texts

# --------------------------------------------------------------------------- constants

#: The conversation categories (askme_store.CATEGORIES), in the banner's order.
CATEGORIES = ("blood_results", "activity_sleep", "medicines_notes", "profile_documents")
#: The item categories of 4.2 (``answer.CATEGORY_GROUPS``) and the conversation category each
#: belongs to, in block order.
ITEM_CATEGORIES = {
    "blood result": "blood_results",
    "activity": "activity_sleep",
    "sleep": "activity_sleep",
    "heart": "activity_sleep",
    "blood pressure": "activity_sleep",
    "body": "activity_sleep",
    "workout": "activity_sleep",
    "medicine": "medicines_notes",
    "medicine dose": "medicines_notes",
    "journal note": "medicines_notes",
    "profile": "profile_documents",
    "document text": "profile_documents",
}
_ORDER = {category: index for index, category in enumerate(ITEM_CATEGORIES)}
#: ai_share_log field classes (0013) per item category.
FIELD_CLASSES = {
    "blood result": "lab_result",
    "activity": "apple_activity",
    "sleep": "apple_sleep",
    "heart": "apple_heart",
    "blood pressure": "apple_blood_pressure",
    "body": "apple_body",
    "workout": "apple_workout",
    "medicine": "medicine",
    "medicine dose": "medicine_dose",
    "journal note": "journal_text",
    "profile": "profile",
    "document text": "document_text",
}
AGE_SEX_CLASS = "age_sex"
HISTORY_CLASS = "history_with_own_data"
#: Final turn states that were sent to the model (4.1 "sent turns").
SENT_STATES = ("answered", "partial", "insufficient", "rejected")
MAX_EARLIER_TURNS = answer.MAX_EARLIER_TURNS
MAX_EARLIER_CHARS = answer.MAX_EARLIER_CHARS
MAX_BLOCK_CHARS = answer.MAX_BLOCK_CHARS
MAX_ITEMS = answer.MAX_RECORDS
MAX_TESTS = 8
RESULTS_PER_TEST = 6
MAX_REPORT_RESULTS = 40
MAX_METRICS = 4
MAX_DAILY_ROWS = 31
MAX_WEEKLY_ROWS = 26
MAX_PRESSURE = 30
MAX_BODY = 20
MAX_WORKOUTS = 20
MAX_MEDICINES = 20
MAX_DOSES = 30
MAX_NOTES = 5
NOTE_CHARS = 800
NOTES_TOTAL = 2_500
MAX_CHUNKS = 4
CHUNK_CHARS = 1_500
CHUNKS_TOTAL = 5_000
VALUE_CHARS, UNIT_CHARS, RANGE_CHARS, FLAG_CHARS, TEST_CHARS = 24, 16, 48, 8, 60
QUOTED_CHARS = 120
DEFAULT_DAYS = {"aggregate": 7, "pressure": 30, "body": 90, "workout": 30, "dose": 30}
WITHHELD = answer.WITHHELD
NO_DATA = answer.NO_DATA
NONE_PRINTED = answer.NONE_PRINTED
#: HS-BATCH-2 M3: an empty unit, range or flag whose absence on the report is not proven.
NOT_SAVED = "not saved"
#: The agreement rule under which both readings compared every printed field (ADR-024).
SCAN_STRICT = "scan-strict"
CLIP_MARK = " […]"

# R4: the same constants as panels_ui.js `flagWords` and health_page.js (unit test keeps them).
FLAG_WORDS = {
    "below": "Below the range printed on the report",
    "within": "Within the range printed on the report",
    "above": "Above the range printed on the report",
}
UNREADABLE_RANGE_TEXT = (
    "This range could not be read as numbers, so the result is not placed against it."
)
DIFFER_TEXT = (
    "The mark printed on the report and this PC's placement differ. Check the source page."
)
NO_RANGE_TEXT = "No range was saved from the report."
_MARK_ABOVE = re.compile(r"^(?:h|hh|high|alto|↑)$", re.IGNORECASE)
_MARK_BELOW = re.compile(r"^(?:l|ll|low|baixo|↓)$", re.IGNORECASE)

# Preview and receipt texts (local only, never sent). For the texts owner (ASKME-07): the
# two H1.1 texts are verbatim from 4.2; the others are proposed and not yet signed.
JOURNAL_UNAVAILABLE_TEXT = (
    "Category unavailable: add your name and date of birth on the Profile page so this PC can "
    "remove them from notes."
)
DOCUMENTS_UNAVAILABLE_TEXT = (
    "Category unavailable: add your name and date of birth on the Profile page so this PC can "
    "remove them from documents."
)
OVER_LIMIT_TEXT = "not sent: over the size limit"
# HS-BATCH-3 2b: the `what` of an unavailable free-text entry, so a page names the part of the
# category that was not sent (notes or document text), not the whole category.
FREE_TEXT = {"medicines_notes": "journal notes", "profile_documents": "document text"}
REASON_TEXTS = {
    "identifier": "May hold an identifier, so it was not sent.",
    "characters": "This field holds characters this PC does not send.",
    "unit": "This value's unit could not be read on this PC, so it was not sent.",
    "size": OVER_LIMIT_TEXT,
    "read_failed": "This could not be read on this PC, so nothing from it was sent.",
    # HS-BATCH-3 2b-2: the entry's `what` names the part ("journal notes", "document text").
    "search_unavailable": "Could not be searched on this PC right now, so none were sent.",
    "no_name_and_birth_date": JOURNAL_UNAVAILABLE_TEXT,
}

PREVIEW_DOMAIN = b"phi askme preview v1"
PREVIEW_TTL_SECONDS = 600.0
PREVIEW_CAPACITY = 256

# --------------------------------------------------------------------------- errors


class ContextError(Exception):
    """The context could not be built; nothing was sent. ``code`` is fixed (503 unless noted):
    ``conversation_invalid`` (a bug, 500), ``conversation_unreadable``, ``history_unavailable``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class QuestionBlocked(ContextError):
    """The typed question holds an identifier (4.4): 422 ``presend_blocked`` with ``checks``
    (code ``identifier``). The question is never rewritten."""

    def __init__(self, checks: Sequence[rules.Check]):
        super().__init__("presend_blocked")
        self.checks = tuple(checks)


# --------------------------------------------------------------------------- sources


@dataclass(frozen=True)
class Sources:
    """Read-only store handles (duck-typed; the PostgreSQL stores in container mode).

    Methods used: ``askme.history`` and ``askme.settings``; ``clinical.panels`` and
    ``clinical.status``; ``sync.daily_history``, ``sync.metric_history``,
    ``sync.list_workouts`` and ``sync.source_labels``; ``profile.get``; ``planning.profile``;
    ``medicines.list``, ``medicines.lane`` and ``medicines.doses``; ``owner_index.search`` and
    ``owner_index.index_recent_journal``. A missing handle counts as unreadable.
    """

    askme: Any
    clinical: Any = None
    sync: Any = None
    profile: Any = None
    planning: Any = None
    medicines: Any = None
    owner_index: Any = None


# --------------------------------------------------------------------------- time words


@dataclass(frozen=True)
class Window:
    first: date
    last: date

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1

    def holds(self, day: date | None) -> bool:
        return day is not None and self.first <= day <= self.last


_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "um": 1,
    "uma": 1,
    "dois": 2,
    "duas": 2,
    "tres": 3,
    "quatro": 4,
    "cinco": 5,
    "seis": 6,
    "sete": 7,
    "oito": 8,
    "nove": 9,
    "dez": 10,
    "onze": 11,
    "doze": 12,
    "uno": 1,
    "una": 1,
    "dos": 2,
    "cuatro": 4,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
    "diez": 10,
    "doce": 12,
}
_MONTH_NAMES = {
    "january": 1,
    "janeiro": 1,
    "enero": 1,
    "february": 2,
    "fevereiro": 2,
    "febrero": 2,
    "march": 3,
    "marco": 3,
    "marzo": 3,
    "april": 4,
    "abril": 4,
    "may": 5,
    "maio": 5,
    "mayo": 5,
    "june": 6,
    "junho": 6,
    "junio": 6,
    "july": 7,
    "julho": 7,
    "julio": 7,
    "august": 8,
    "agosto": 8,
    "september": 9,
    "setembro": 9,
    "septiembre": 9,
    "setiembre": 9,
    "october": 10,
    "outubro": 10,
    "octubre": 10,
    "november": 11,
    "novembro": 11,
    "noviembre": 11,
    "december": 12,
    "dezembro": 12,
    "diciembre": 12,
}
_MONTH = "(?P<month>" + "|".join(sorted(_MONTH_NAMES, key=len, reverse=True)) + ")"
_YEAR = r"(?P<year>(?:19|20)\d{2})"
_COUNT = r"(?P<count>\d{1,3}|" + "|".join(_NUMBER_WORDS) + ")"
_UNIT = r"(?P<unit>days?|dias?|weeks?|semanas?|months?|mes|meses|years?|anos?|ano)"
_LAST = r"(?:last|past|previous|ultim[oa]s?|pasad[oa]s?|passad[oa]s?)"
_SINCE = r"(?:since|desde|from|after|a partir de)"
_IN = r"(?:in|em|en|no|na|during|durante|of|de|del|for|para)"
_WINDOW_RULES: tuple[tuple[str, re.Pattern], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("since_iso", rf"\b{_SINCE}\s+(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\b"),
        ("on_iso", r"\b(?P<iso>\d{4}-\d{2}-\d{2})\b"),
        ("last_n", rf"\b{_LAST}\s+{_COUNT}\s+{_UNIT}\b"),
        ("n_ago", rf"\b{_COUNT}\s+{_UNIT}\s+(?:ago|atras)\b"),
        ("today", r"\b(?:today|hoje|hoy)\b"),
        ("yesterday", r"\b(?:yesterday|ontem|ayer)\b"),
        ("this_week", r"\b(?:this\s+week|esta\s+semana)\b"),
        ("last_week", r"\b(?:last\s+week|previous\s+week|semana\s+passada|semana\s+pasada)\b"),
        ("past_week", r"\b(?:past\s+week|ultima\s+semana)\b"),
        ("this_month", r"\b(?:this\s+month|este\s+mes|neste\s+mes)\b"),
        ("last_month", r"\b(?:last\s+month|previous\s+month|mes\s+passado|mes\s+pasado)\b"),
        ("past_month", r"\b(?:past\s+month|ultimo\s+mes)\b"),
        ("this_year", r"\b(?:this\s+year|este\s+ano|neste\s+ano)\b"),
        ("last_year", r"\b(?:last\s+year|previous\s+year|ano\s+passado|ano\s+pasado)\b"),
        ("past_year", r"\b(?:past\s+year|ultimo\s+ano)\b"),
        ("since_month", rf"\b{_SINCE}\s+{_MONTH}(?:\s+(?:de\s+|of\s+|del\s+)?{_YEAR})?\b"),
        ("in_month", rf"\b{_IN}\s+{_MONTH}(?:\s+(?:de\s+|of\s+|del\s+)?{_YEAR})?\b"),
        ("since_year", rf"\b{_SINCE}\s+{_YEAR}\b"),
        ("in_year", rf"\b{_IN}\s+{_YEAR}\b"),
    )
)


def _months_back(day: date, months: int) -> date:
    month = day.month - months
    year = day.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _month_window(year: int, month: int) -> Window:
    return Window(date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]))


def parse_window(text: str, today: date) -> Window | None:
    """The date window the question's time words name, or None (4.2). Never after ``today``."""
    folded = rules.fold(text)
    for name, pattern in _WINDOW_RULES:
        match = pattern.search(folded)
        if match is None:
            continue
        window = _window_for(name, match, today)
        if window is None:
            continue
        last = min(window.last, today)
        if window.first > last:
            continue
        return Window(window.first, last)
    return None


def _window_for(name: str, match: re.Match, today: date) -> Window | None:
    groups = match.groupdict()
    if name in ("since_iso", "on_iso"):
        try:
            day = date.fromisoformat(groups["iso"])
        except ValueError:
            return None
        return Window(day, today if name == "since_iso" else day)
    if name in ("last_n", "n_ago"):
        raw = groups["count"]
        count = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
        if count < 1:
            return None
        unit = groups["unit"]
        if unit.startswith(("day", "dia")):
            first = today - timedelta(days=count - 1)
        elif unit.startswith(("week", "semana")):
            first = today - timedelta(days=7 * count - 1)
        elif unit.startswith(("month", "mes")):
            first = _months_back(today, count) + timedelta(days=1)
        else:
            first = _months_back(today, 12 * count) + timedelta(days=1)
        return Window(max(first, date(1900, 1, 1)), today)
    if name == "today":
        return Window(today, today)
    if name == "yesterday":
        return Window(today - timedelta(days=1), today - timedelta(days=1))
    monday = today - timedelta(days=today.weekday())
    if name == "this_week":
        return Window(monday, today)
    if name == "last_week":
        return Window(monday - timedelta(days=7), monday - timedelta(days=1))
    if name == "past_week":
        return Window(today - timedelta(days=6), today)
    if name == "this_month":
        return Window(today.replace(day=1), today)
    if name == "last_month":
        previous = today.replace(day=1) - timedelta(days=1)
        return _month_window(previous.year, previous.month)
    if name == "past_month":
        return Window(_months_back(today, 1) + timedelta(days=1), today)
    if name == "this_year":
        return Window(date(today.year, 1, 1), today)
    if name == "last_year":
        return Window(date(today.year - 1, 1, 1), date(today.year - 1, 12, 31))
    if name == "past_year":
        return Window(_months_back(today, 12) + timedelta(days=1), today)
    if name in ("since_month", "in_month"):
        month = _MONTH_NAMES[groups["month"]]
        year = int(groups["year"]) if groups.get("year") else None
        if year is None:
            year = today.year if month <= today.month else today.year - 1
        if name == "since_month":
            return Window(date(year, month, 1), today)
        return _month_window(year, month)
    if name == "since_year":
        return Window(date(int(groups["year"]), 1, 1), today)
    if name == "in_year":
        year = int(groups["year"])
        return Window(date(year, 1, 1), date(year, 12, 31))
    return None


# --------------------------------------------------------------------------- vocabulary


def _phrases(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in text.split(",") if part.strip())


#: Closed metric vocabulary (4.2), folded, English, Portuguese and Spanish -> metric keys.
METRIC_WORDS: dict[str, tuple[str, ...]] = {
    "steps": _phrases("steps, step count, passos, pasos"),
    "active_energy": _phrases(
        "active energy, active calories, calories burned, energia ativa, calorias ativas, "
        "energia activa, calorias activas, calorias quemadas, calorias gastas"
    ),
    "exercise_minutes": _phrases(
        "exercise minutes, exercise, exercicio, exercicios, ejercicio, ejercicios"
    ),
    "distance": _phrases("distance, distancia, km"),
    "sleep": _phrases("sleep, slept, sleeping, sono, dormi, dormir, sueno, dormido"),
    "resting_heart_rate": _phrases(
        "resting heart rate, heart rate, pulse, frequencia cardiaca, batimentos, "
        "frecuencia cardiaca, pulso, bpm"
    ),
    "hrv": _phrases(
        "hrv, heart rate variability, variabilidade da frequencia cardiaca, "
        "variabilidad de la frecuencia cardiaca"
    ),
    "blood_pressure": _phrases(
        "blood pressure, pressao arterial, pressao, presion arterial, systolic, diastolic, "
        "sistolica, diastolica"
    ),
    "weight": _phrases("weight, body weight, body mass, peso, massa corporal"),
    "body_fat": _phrases("body fat, gordura corporal, percentual de gordura, grasa corporal"),
    "workouts": _phrases(
        "workout, workouts, treino, treinos, entrenamiento, entrenamientos, run, runs, running, "
        "corrida, corridas, caminhada, caminhadas, ride, rides, cycling, swim, swims, swimming, "
        "natacao"
    ),
    "activity": _phrases("activity, atividade, actividad, apple health"),
}
_ACTIVITY_SET = ("steps", "active_energy", "exercise_minutes")
RESULT_WORDS = _phrases(
    "result, results, resultado, resultados, lab, labs, laboratory, laboratorio, blood test, "
    "blood tests, bloodwork, blood work, exame, exames, examen, examenes, analise, analises, "
    "analisis, test results"
)
PROFILE_WORDS = _phrases(
    "profile, perfil, my age, how old, idade, edad, height, altura, estatura, goal, goals, meta, "
    "metas, objetivo, objetivos, training plan, plano de treino, plan de entrenamiento, sex, sexo"
)
DOSE_WORDS = _phrases(
    "dose, doses, dosis, logged, log, took, taken, tomei, tomou, tomado, tomados, registrei, "
    "registrado, registrados, tome, registre"
)


def _find(phrases: Sequence[str], folded: str) -> int | None:
    """The first position of any phrase as whole words, or None."""
    found = [
        match.start()
        for phrase in phrases
        if (match := re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", folded))
    ]
    return min(found) if found else None


def metrics_in(text: str) -> list[str]:
    """The metric keys the text names, in order of first appearance (``activity`` expands)."""
    folded = rules.fold(text)
    found: list[tuple[int, str]] = []
    for key, phrases in METRIC_WORDS.items():
        position = _find(phrases, folded)
        if position is not None:
            found.append((position, key))
    keys: list[str] = []
    for _, key in sorted(found):
        for metric in _ACTIVITY_SET if key == "activity" else (key,):
            if metric not in keys:
                keys.append(metric)
    if "hrv" in keys and "resting_heart_rate" in keys:
        # "heart rate variability" holds "heart rate"; a lone HRV question is not about both.
        folded_hrv = re.sub(r"heart rate variability", " ", folded)
        if _find(METRIC_WORDS["resting_heart_rate"], folded_hrv) is None:
            keys.remove("resting_heart_rate")
    return keys


def tests_in(text: str) -> tuple[list[str], set[int]]:
    """The catalogue exam keys the text names (panels expanded to their members), in order,
    and the folded token indexes they cover."""
    folded = ask._Folded(text)
    keys: list[str] = []
    covered: set[int] = set()
    for start, end in ask._test_spans(folded):
        phrase = " ".join(token.text for token in folded.tokens[start:end])
        key = clinical_exams.exam_key_for_name(phrase)
        if key is None:
            continue
        covered |= set(range(start, end))
        for member in clinical_exams.PANEL_MEMBERS.get(key, (key,)):
            if member not in keys:
                keys.append(member)
    return keys, covered


def _medicine_word(text: str, covered: set[int]) -> bool:
    folded = ask._Folded(text)
    return any(
        token.text in ask.MEDICINE_WORDS
        for index, token in enumerate(folded.tokens)
        if index not in covered
    )


def _listed_matches(text: str, names: Mapping[str, str]) -> list[str]:
    """Medicine IDs whose listed name the text names (as ``ask`` matches listed terms)."""
    tokens = [token.text for token in ask._Folded(text).tokens]
    found = []
    for medicine_id, name in names.items():
        for phrase in ask.fold_listed_terms([name]):
            size = len(phrase)
            if any(tuple(tokens[i : i + size]) == phrase for i in range(len(tokens) - size + 1)):
                found.append(medicine_id)
                break
    return found


# --------------------------------------------------------------------------- allowlists

_M3_PUNCT = set(" .,<>≤≥=-–%/µμ()")
_UNIT_WORDS = ask._words(
    "m u mu ui miu mlu uiu uui mui iu pg ng ug mg g l dl ml mmol umol nmol pmol mol meq kui "
    "kpa mosm x mil milhoes celulas cells mm cm h min fl s sec seg seconds kg mcg cel copies "
    "copias to and a ate"
)
_TEST_NAME = re.compile(r"[\w \-()/,.%]{1,60}")


def m3_allowed(text: str) -> bool:
    """HEALTH_PAGE_AND_CHAT 9.1 M3: digits (superscripts count), space, ``. , < > ≤ ≥ = - – % / µ
    ( )``, and letter runs that are catalogue unit words or "to" and "and"."""
    for char in text:
        if char.isdigit() or char in _M3_PUNCT or (char.isascii() and char.isalpha()):
            continue
        return False
    words = re.findall(r"[A-Za-z]+", text)
    return all(word.casefold() in _UNIT_WORDS for word in words)


def _printed(value: Any, limit: int) -> str | None:
    """A printed field that passes M3 and its cap, or None (withheld)."""
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    if not text or len(text) > limit or "|" in text or not m3_allowed(text):
        return None
    return text


def _flag_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    if not text or len(text) > FLAG_CHARS:
        return None
    if all(char.isalpha() or char in "*+-!()↑↓ " for char in text):
        return text
    return None


def _quoted(value: Any, limit: int = QUOTED_CHARS) -> str | None:
    """Owner-typed text for a quoted field: one line, no ``|`` or ``"``, within ``limit``."""
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    text = text.replace("|", "/").replace('"', "'")
    if any(unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs") for char in text):
        return None
    return text[:limit].rstrip() if text else None


def _closed(value: Any, pattern: str = r"[a-z][a-z_ ]{0,39}") -> str | None:
    if isinstance(value, str) and re.fullmatch(pattern, value):
        return value.replace("_", " ")
    return None


def _number_text(value: Any, digits: int) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value):
        return None
    if digits == 0:
        return str(round(value))
    return f"{value:.{digits}f}"


def _iso_day(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _clip(text: str, limit: int) -> str:
    """At most ``limit`` characters, cut at a sentence end with ``[…]`` (4.2)."""
    if len(text) <= limit:
        return text
    room = limit - len(CLIP_MARK)
    head = text[:room]
    cut = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if cut >= room // 3:
        head = head[: cut + 1]
    elif " " in head:
        head = head[: head.rfind(" ")]
    return head.rstrip() + CLIP_MARK


# --------------------------------------------------------------------------- items


@dataclass
class _Candidate:
    category: str
    fields: list[str]
    record: dict
    day: date | None = None
    named: bool = False
    score: float = 0.0
    order: tuple = ()
    what: str = ""
    field_class: str | None = None

    @property
    def group(self) -> str:
        return ITEM_CATEGORIES[self.category]

    def line(self, ref: str) -> str:
        return " | ".join([ref, self.category, *self.fields])

    def budget_key(self) -> tuple:
        ordinal = self.day.toordinal() if self.day else 0
        return (not self.named, -ordinal, -self.score, _ORDER[self.category], self.order)

    def block_key(self) -> tuple:
        ordinal = self.day.toordinal() if self.day else 0
        return (_ORDER[self.category], -ordinal, self.order)


@dataclass(frozen=True)
class SentItem:
    """One R item exactly as sent, for the sealed receipt (R11)."""

    ref: str
    category: str
    line: str
    record: dict

    @property
    def group(self) -> str:
        """The conversation category. Age and sex go with blood results: they are sent only
        beside a blood result and under that conversation's switch (4.2)."""
        if self.record.get("part") == "age_sex":
            return "blood_results"
        return ITEM_CATEGORIES[self.category]

    def receipt(self) -> dict:
        return {
            "ref": self.ref,
            "category": self.category,
            "record": dict(self.record),
            "fields": self.line.split(" | ")[2:],
        }


def _notice(kind: str, category: str, reason: str, *, what: str = "", field: str | None = None):
    entry = {
        "kind": kind,
        "category": category,
        "reason": reason,
        "text": REASON_TEXTS.get(reason, REASON_TEXTS["read_failed"]),
    }
    if what:
        entry["what"] = what
    if field is not None:
        entry["field"] = field
    return entry


class _Builder:
    """One build. Collects candidates, withheld fields and items, and unavailable parts."""

    def __init__(
        self,
        sources: Sources,
        scanner: identifiers.Scanner,
        conversation: dict,
        question: str,
        previous: str | None,
        today: date,
        zone: ZoneInfo,
    ):
        self.sources = sources
        self.scanner = scanner
        self.conversation = conversation
        self.question = question
        self.previous = previous
        self.today = today
        self.zone = zone
        self.window = parse_window(question, today) or (
            parse_window(previous, today) if previous else None
        )
        self.candidates: list[_Candidate] = []
        self.withheld: list[dict] = []
        self.unavailable: list[dict] = []
        self.dropped_free: list[dict] = []

    # ----------------------------------------------------------------- helpers

    def _read(self, group: str, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except Exception:  # noqa: BLE001 - a read failure sends less, never more
            if not any(
                entry["category"] == group and entry["reason"] == "read_failed"
                for entry in self.unavailable
            ):
                self.unavailable.append(_notice("unavailable", group, "read_failed"))
            return None

    def _default_window(self, kind: str) -> Window:
        if self.window is not None:
            return self.window
        return Window(self.today - timedelta(days=DEFAULT_DAYS[kind] - 1), self.today)

    def add(self, candidate: _Candidate, *, scan: bool = True) -> None:
        """Keep a structured item unless the scan hits it (4.4: a hit withholds the item)."""
        if scan and self.scanner.scan(" | ".join(candidate.fields)):
            self.withheld.append(
                _notice("item", candidate.category, "identifier", what=candidate.what)
            )
            return
        self.candidates.append(candidate)

    def withhold_field(self, category: str, name: str, reason: str, what: str) -> str:
        self.withheld.append(_notice("field", category, reason, what=what, field=name))
        return f"{name}: {WITHHELD}"

    # ----------------------------------------------------------------- blood results

    def blood_results(self) -> None:
        current = tests_in(self.question)[0]
        previous = tests_in(self.previous)[0] if self.previous else []
        keys = list(dict.fromkeys([*current, *previous]))[:MAX_TESTS]
        generic = _find(RESULT_WORDS, rules.fold(self.question)) is not None or (
            bool(self.previous) and _find(RESULT_WORDS, rules.fold(self.previous)) is not None
        )
        if not keys and not generic:
            return
        clinical = self.sources.clinical
        panels = self._read("blood_results", lambda: clinical.panels())
        status = self._read("blood_results", lambda: clinical.status())
        if not isinstance(panels, Mapping) or not isinstance(status, Mapping):
            return
        documents = {
            entry.get("id"): entry
            for entry in status.get("documents") or []
            if isinstance(entry, Mapping)
        }
        rows = []
        for group in panels.get("groups") or []:
            for test in group.get("tests") or []:
                for row in test.get("results") or []:
                    rows.append((test, row))
        rows.sort(key=lambda pair: _iso_day(pair[1].get("date")) or date.min, reverse=True)
        if self.window is not None:
            rows = [pair for pair in rows if self.window.holds(_iso_day(pair[1].get("date")))]
        chosen: list[tuple[dict, dict, bool]] = []
        if keys:
            for key in keys:
                found = [pair for pair in rows if pair[0].get("exam_key") == key]
                chosen += [(t, r, key in current) for t, r in found[:RESULTS_PER_TEST]]
        elif rows:
            if self.window is None:
                newest = rows[0][1]
                report = newest.get("document_id")
                day = newest.get("date")
                rows = [
                    pair
                    for pair in rows
                    if (
                        pair[1].get("document_id") == report
                        if report
                        else not pair[1].get("document_id") and pair[1].get("date") == day
                    )
                ]
            chosen = [(t, r, False) for t, r in rows[:MAX_REPORT_RESULTS]]
        before = len(self.candidates)
        for test, row, named in chosen:
            self._blood_item(test, row, named, documents)
        if len(self.candidates) > before and self.conversation["include_age_sex"]:
            self._age_sex()

    def _blood_item(self, test: Mapping, row: Mapping, named: bool, documents: Mapping) -> None:
        key = test.get("exam_key")
        day = _iso_day(row.get("date"))
        label = clinical_exams.exam_label(key) if isinstance(key, str) else None
        what = f"{label or 'a test'}, {day.isoformat() if day else 'no date saved'}"
        if label is None:
            name = test.get("name")
            if not isinstance(name, str) or not _TEST_NAME.fullmatch(" ".join(name.split())):
                self.withheld.append(_notice("item", "blood result", "characters", what=what))
                return
            label = " ".join(name.split())
        category = "blood result"
        value = _printed(row.get("value"), VALUE_CHARS) or self.withhold_field(
            category, "value", "characters", what
        )
        document = row.get("document_id")
        entry = documents.get(document) if document else None

        def empty(field: str) -> str:
            proven = absence_proven(field, row, entry)
            return NONE_PRINTED if proven else NOT_SAVED

        unit_raw = row.get("unit")
        if not unit_raw:
            unit = f"unit: {empty('unit')}"
        else:
            unit = _printed(unit_raw, UNIT_CHARS) or self.withhold_field(
                category, "unit", "characters", what
            )
        reference = row.get("reference")
        if not reference:
            printed_range = f"printed range: {empty('range')}"
        else:
            text = _printed(reference, RANGE_CHARS)
            printed_range = (
                f"printed range: {text}"
                if text
                else self.withhold_field(category, "printed range", "characters", what)
            )
        mark = row.get("printed_flag")
        if not mark:
            printed_flag = f"printed flag: {empty('flag')}"
        else:
            text = _flag_text(mark)
            printed_flag = (
                f"printed flag: {text}"
                if text
                else self.withhold_field(category, "printed flag", "characters", what)
            )
        if document:
            doc_day = _iso_day(entry.get("date")) if isinstance(entry, Mapping) else None
            source = (
                f"lab report dated {doc_day.isoformat()}"
                if doc_day
                else "lab report with no date saved"
            )
        else:
            source = "entered by you"
        fields = [
            label,
            value,
            unit,
            printed_range,
            printed_flag,
            f"position: {position(row)}",
            day.isoformat() if day else "date: not saved",
            "machine-checked" if row.get("verification") == "machine-checked" else "you verified",
            source,
        ]
        record = {
            "kind": "lab_result",
            "id": row.get("id"),
            "exam_key": key,
            "document_id": document,
        }
        self.add(
            _Candidate(
                category,
                fields,
                record,
                day,
                named,
                order=(label.casefold(), str(row.get("id"))),
                what=what,
                field_class="lab_result",
            )
        )

    def _age_sex(self) -> None:
        fields = self._age_sex_fields()
        if fields is None:
            return
        self.add(
            _Candidate(
                "profile",
                fields,
                {"kind": "profile", "part": "age_sex"},
                None,
                True,
                order=(0,),
                what="age and sex",
                field_class=AGE_SEX_CLASS,
            )
        )

    def _age_sex_fields(self) -> list[str] | None:
        profile = self._read("profile_documents", lambda: self.sources.profile.get())
        planning = self._read("profile_documents", lambda: self.sources.planning.profile())
        if (profile is not None and not isinstance(profile, Mapping)) or (
            planning is not None and not isinstance(planning, Mapping)
        ):
            return None
        birth = _iso_day((profile or {}).get("dob"))
        if birth is not None and birth <= self.today:
            years = (
                self.today.year
                - birth.year
                - ((self.today.month, self.today.day) < (birth.month, birth.day))
            )
            age = f"age: {years}"
        else:
            age = "age: not recorded"
        sex = (planning or {}).get("sex_for_reference")
        sex_text = sex if sex in ("female", "male") else "not stated"
        return [age, f"sex for reference: {sex_text}"]

    # ----------------------------------------------------------------- Apple Health

    def apple(self, metrics: Sequence[str], named: set[str]) -> None:
        aggregates = [m for m in metrics if m in AGGREGATES]
        if aggregates:
            self._aggregates(aggregates, named)
        if "blood_pressure" in metrics:
            self._pressure("blood_pressure" in named)
        body = [m for m in metrics if m in BODY]
        if body:
            self._body(body, named)
        if "workouts" in metrics:
            self._workouts("workouts" in named)

    def _aggregates(self, metrics: Sequence[str], named: set[str]) -> None:
        window = self._default_window("aggregate")
        daily = window.days <= MAX_DAILY_ROWS
        if not daily:
            first = max(window.first, window.last - timedelta(days=7 * MAX_WEEKLY_ROWS + 6))
            window = Window(first, window.last)
        sync = self.sources.sync
        history = None
        if any(AGGREGATES[m].daily_field for m in metrics):
            history = self._read(
                "activity_sleep", lambda: sync.daily_history(self.zone, window.first, window.last)
            )
        for metric in metrics:
            spec = AGGREGATES[metric]
            if spec.daily_field:
                if not isinstance(history, list):
                    continue
                values = {
                    _iso_day(row.get("day")): row.get(spec.daily_field)
                    for row in history
                    if isinstance(row, Mapping)
                }
            else:
                payload = self._read(
                    "activity_sleep",
                    lambda spec=spec: sync.metric_history(
                        spec.family, self.zone, window.first, window.last
                    ),
                )
                if not isinstance(payload, Mapping):
                    continue
                values = _family_values(payload)
            for period, fields, day in _aggregate_rows(spec, values, window, daily):
                self.add(
                    _Candidate(
                        spec.category,
                        [spec.label, period, *fields],
                        {
                            "kind": "apple_aggregate",
                            "metric": metric,
                            "period": "day" if daily else "week",
                            "start": day.isoformat(),
                        },
                        day,
                        metric in named,
                        order=(spec.order,),
                        what=f"{spec.label}, {day.isoformat()}",
                        field_class=FIELD_CLASSES[spec.category],
                    )
                )

    def _pressure(self, named: bool) -> None:
        window = self._default_window("pressure")
        first = max(window.first, window.last - timedelta(days=365))
        payload = self._read(
            "activity_sleep",
            lambda: self.sources.sync.metric_history(
                "blood_pressure", self.zone, first, window.last
            ),
        )
        if not isinstance(payload, Mapping):
            return
        readings = [r for r in payload.get("readings") or [] if isinstance(r, Mapping)]
        readings.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
        kept = 0
        for reading in readings:
            moment = _moment(reading.get("at"))
            if moment is None or kept >= MAX_PRESSURE:
                continue
            parts = []
            for part in ("systolic", "diastolic"):
                value = reading.get(part)
                if value is None:
                    parts.append(f"{part}: {NO_DATA}")
                elif isinstance(value, Mapping) and value.get("state") == "ok":
                    text = _number_text(value.get("canonical_value"), 0)
                    parts.append(f"{part}: {text}" if text else f"{part}: {NO_DATA}")
                else:
                    parts.append(f"{part}: {WITHHELD}")
            if all(text.endswith((WITHHELD, NO_DATA)) for text in parts):
                continue
            day = moment.date()
            fields = [day.isoformat(), f"part of day: {_part_of_day(moment)}", *parts, "mmHg"]
            kept += 1
            self.add(
                _Candidate(
                    "blood pressure",
                    fields,
                    {
                        "kind": "apple_blood_pressure",
                        "date": day.isoformat(),
                        "part_of_day": _part_of_day(moment),
                    },
                    day,
                    named,
                    order=(),
                    what=f"blood pressure, {day.isoformat()}",
                    field_class="apple_blood_pressure",
                )
            )

    def _body(self, metrics: Sequence[str], named: set[str]) -> None:
        window = self._default_window("body")
        first = max(window.first, window.last - timedelta(days=365))
        found: list[tuple[date, str, str]] = []
        for metric in metrics:
            spec = BODY[metric]
            payload = self._read(
                "activity_sleep",
                lambda spec=spec: self.sources.sync.metric_history(
                    spec.family, self.zone, first, window.last
                ),
            )
            if not isinstance(payload, Mapping):
                continue
            for day, value in _family_values(payload).items():
                text = _number_text(value, spec.digits)
                if day is not None and text is not None:
                    found.append((day, metric, text))
        found.sort(reverse=True)
        for day, metric, text in found[:MAX_BODY]:
            spec = BODY[metric]
            self.add(
                _Candidate(
                    "body",
                    [spec.label, text, spec.unit, day.isoformat()],
                    {"kind": "apple_body", "metric": metric, "date": day.isoformat()},
                    day,
                    metric in named,
                    order=(spec.order,),
                    what=f"{spec.label}, {day.isoformat()}",
                    field_class="apple_body",
                )
            )

    def _workouts(self, named: bool) -> None:
        window = self._default_window("workout")
        cursor = None
        kept = 0
        for _ in range(5):
            page = self._read(
                "activity_sleep",
                lambda cursor=cursor: self.sources.sync.list_workouts(
                    cursor=cursor, limit=100, timezone=self.zone
                ),
            )
            if not isinstance(page, Mapping):
                return
            older = False
            for workout in page.get("workouts") or []:
                if not isinstance(workout, Mapping):
                    continue
                day = _iso_day(workout.get("local_date"))
                if day is None or day > window.last:
                    continue
                if day < window.first:
                    older = True
                    break
                if kept >= MAX_WORKOUTS:
                    return
                kept += 1
                self._workout_item(workout, day, named)
            cursor = page.get("next_cursor")
            if older or not cursor:
                return

    def _workout_item(self, workout: Mapping, day: date, named: bool) -> None:
        what = f"workout, {day.isoformat()}"
        kind = _closed(workout.get("activity")) or "other"
        duration = workout.get("duration_seconds")
        minutes = (
            _number_text(duration / 60, 0)
            if isinstance(duration, int | float) and not isinstance(duration, bool)
            else None
        )
        fields = [day.isoformat(), kind, f"duration min: {minutes or NO_DATA}"]
        for name, key, unit, scale, digits in (
            ("distance km", "distance", "km", {"m": 0.001, "km": 1.0}, 1),
            ("average heart rate", "avg_heart_rate", "bpm", {"bpm": 1.0, "count/min": 1.0}, 0),
            ("active energy kcal", "active_energy", "kcal", {"kcal": 1.0, "cal": 0.001}, 0),
        ):
            quantity = workout.get(key)
            if quantity is None:
                fields.append(f"{name}: {NO_DATA}")
                continue
            factor = scale.get(quantity.get("unit")) if isinstance(quantity, Mapping) else None
            value = quantity.get("value") if isinstance(quantity, Mapping) else None
            text = (
                _number_text(value * factor, digits)
                if factor is not None
                and isinstance(value, int | float)
                and not isinstance(value, bool)
                else None
            )
            fields.append(
                f"{name}: {text}" if text else self.withhold_field("workout", name, "unit", what)
            )
        self.add(
            _Candidate(
                "workout",
                fields,
                {"kind": "apple_workout", "id": workout.get("ref"), "date": day.isoformat()},
                day,
                named,
                order=(str(workout.get("ref")),),
                what=what,
                field_class="apple_workout",
            )
        )

    # ----------------------------------------------------------------- medicines

    def medicines(self) -> None:
        store = self.sources.medicines
        entries = None
        covered = tests_in(self.question)[1]
        if store is not None:
            entries = self._read("medicines_notes", lambda: store.list(self.today))
        if not isinstance(entries, list):
            if store is None:
                self.unavailable.append(_notice("unavailable", "medicines_notes", "read_failed"))
            return
        entries = [entry for entry in entries if isinstance(entry, Mapping)]
        names = {
            str(entry.get("id")): entry.get("name")
            for entry in entries
            if isinstance(entry.get("name"), str)
        }
        named_now = _listed_matches(self.question, names)
        named_before = _listed_matches(self.previous, names) if self.previous else []
        chosen_ids = list(dict.fromkeys([*named_now, *named_before]))
        if not chosen_ids and (
            _medicine_word(self.question, covered)
            or (self.previous and _medicine_word(self.previous, tests_in(self.previous)[1]))
        ):
            chosen_ids = [
                str(entry.get("id"))
                for entry in entries
                if entry.get("dated") in ("current", "no_dates")
            ]
        chosen_ids = chosen_ids[:MAX_MEDICINES]
        if not chosen_ids:
            return
        window = self._default_window("dose")
        lane = self._read("medicines_notes", lambda: store.lane(window.first, window.last))
        counts: dict[str, int] = {}
        if isinstance(lane, Mapping):
            for item in lane.get("medicines") or []:
                if isinstance(item, Mapping):
                    counts[str(item.get("id"))] = len(item.get("doses") or [])
        by_id = {str(entry.get("id")): entry for entry in entries}
        for medicine_id in chosen_ids:
            entry = by_id.get(medicine_id)
            if entry is not None:
                self._medicine_item(
                    entry,
                    medicine_id in named_now,
                    counts.get(medicine_id, 0) if isinstance(lane, Mapping) else None,
                )
        logs = _find(DOSE_WORDS, rules.fold(self.question)) is not None
        if logs:
            for medicine_id in named_now:
                self._doses(by_id[medicine_id], window)

    def _medicine_item(self, entry: Mapping, named: bool, count: int | None) -> None:
        what = "a medicine or supplement"
        kind = entry.get("kind") if entry.get("kind") in ("medicine", "supplement") else None
        form = _closed(entry.get("form"), r"[a-z]{1,20}")
        name = _quoted(entry.get("name"))
        if kind is None or form is None or name is None:
            self.withheld.append(_notice("item", "medicine", "characters", what=what))
            return
        amount = _quoted(entry.get("amount_text"))
        schedule = _quoted(entry.get("schedule_text"))
        start = _iso_day(entry.get("start_date"))
        stop = _iso_day(entry.get("stop_date"))
        last = _iso_day(entry.get("last_dose_on"))
        fields = [
            kind,
            name,
            form,
            f'amount as entered: "{amount}"' if amount else "amount as entered: not entered",
            f'schedule as entered: "{schedule}"'
            if schedule
            else "schedule as entered: not entered",
            f"started {start.isoformat()}" if start else "started: not set",
            f"stopped {stop.isoformat()}" if stop else "no stop date entered",
            f"doses logged in window: {count}"
            if count is not None
            else f"doses logged in window: {WITHHELD}",
            f"last dose logged {last.isoformat()}" if last else "no dose logged",
        ]
        self.add(
            _Candidate(
                "medicine",
                fields,
                {"kind": "medicine", "id": entry.get("id")},
                last or start,
                named,
                order=(name.casefold(),),
                what=what,
                field_class="medicine",
            )
        )

    def _doses(self, entry: Mapping, window: Window) -> None:
        name = _quoted(entry.get("name"))
        page = self._read(
            "medicines_notes", lambda: self.sources.medicines.doses(entry.get("id"), None, 200)
        )
        if name is None or not isinstance(page, Mapping):
            return
        kept = 0
        for dose in page.get("doses") or []:
            if not isinstance(dose, Mapping):
                continue
            day = _iso_day(dose.get("taken_on"))
            if not window.holds(day) or kept >= MAX_DOSES:
                continue
            kept += 1
            amount = _quoted(dose.get("amount_text"))
            fields = [
                name,
                day.isoformat(),
                f'amount as entered: "{amount}"' if amount else "amount as entered: not entered",
            ]
            self.add(
                _Candidate(
                    "medicine dose",
                    fields,
                    {
                        "kind": "medicine_dose",
                        "id": dose.get("id"),
                        "medicine_id": entry.get("id"),
                        "date": day.isoformat(),
                    },
                    day,
                    True,
                    order=(name.casefold(),),
                    what="a logged dose",
                    field_class="medicine_dose",
                )
            )

    # ----------------------------------------------------------------- profile

    def profile(self) -> None:
        current = _find(PROFILE_WORDS, rules.fold(self.question)) is not None
        before = bool(self.previous) and _find(PROFILE_WORDS, rules.fold(self.previous)) is not None
        if not (current or before):
            return
        base = self._age_sex_fields()
        profile = self._read("profile_documents", lambda: self.sources.profile.get())
        if base is None or (profile is not None and not isinstance(profile, Mapping)):
            return
        profile = profile or {}
        fields = list(base)
        for name, key, at, digits in (
            ("height cm", "height_cm", "height_at", 0),
            ("weight kg", "weight_kg", "weight_at", 1),
        ):
            text = _number_text(profile.get(key), digits)
            day = _iso_day(profile.get(at))
            if text is None:
                fields.append(f"{name}: not recorded")
            else:
                fields.append(f"{name}: {text}" + (f" ({day.isoformat()})" if day else ""))
        goals = []
        for metric, label in GOAL_LABELS.items():
            value = profile.get("goal_" + metric)
            text = _number_text(value, 1 if metric in ("sleep_hours", "distance_km") else 0)
            if text is not None and value > 0:
                goals.append(f"{label} {text}")
        fields.append("daily goals: " + ("; ".join(goals) if goals else "none set"))
        plan = profile.get("training_plan")
        sessions = []
        if isinstance(plan, Mapping):
            for weekday in WEEKDAYS:
                day = plan.get(weekday)
                if not isinstance(day, Mapping):
                    continue
                kind = _closed(day.get("type"), r"[a-z]{1,12}")
                minutes = _number_text(day.get("minutes"), 0)
                intensity = _closed(day.get("intensity"), r"[a-z]{1,12}")
                if kind is None:
                    continue
                part = f"{weekday} {kind}"
                if minutes and kind != "rest":
                    part += f" {minutes} min"
                if intensity and kind != "rest":
                    part += f" {intensity}"
                sessions.append(part)
        fields.append("training plan: " + ("; ".join(sessions) if sessions else "none set"))
        self.add(
            _Candidate(
                "profile",
                fields,
                {"kind": "profile", "part": "profile"},
                None,
                current,
                order=(1,),
                what="profile",
                field_class="profile",
            )
        )

    # ----------------------------------------------------------------- free text

    def free_text(self, journal: bool, documents: bool) -> None:
        index = self.sources.owner_index
        if index is None:
            for group, on in (("medicines_notes", journal), ("profile_documents", documents)):
                if on:
                    self.unavailable.append(
                        _notice("unavailable", group, "search_unavailable", what=FREE_TEXT[group])
                    )
            return
        if journal:
            with suppress(Exception):  # the refresh never blocks a turn
                index.index_recent_journal()
        questions = [self.question] + ([self.previous] if self.previous else [])
        window = (self.window.first, self.window.last) if self.window else None
        for on, kind, group, limit in (
            (journal, "journal", "medicines_notes", MAX_NOTES),
            (documents, "document", "profile_documents", MAX_CHUNKS),
        ):
            if not on:
                continue
            try:
                result = index.search(questions, kinds={kind}, window=window, limit=limit)
            except Exception:  # noqa: BLE001 - search off sends less, never more
                result = None
            if result is None or not getattr(result, "available", False):
                self.unavailable.append(
                    _notice("unavailable", group, "search_unavailable", what=FREE_TEXT[group])
                )
                continue
            if kind == "journal":
                self._notes(result.hits)
            else:
                self._chunks(result.hits)

    def _clean(self, text: Any, *, ocr: bool) -> str | None:
        if not isinstance(text, str):
            return None
        cleaned, _ = self.scanner.clean(text, ocr=ocr)
        if cleaned is None:
            return None
        cleaned = " ".join(cleaned.split()).replace("|", "/").replace('"', "'")
        if any(unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs") for char in cleaned):
            return None
        return cleaned

    def _notes(self, hits: Sequence[Any]) -> None:
        total = 0
        for hit in hits[:MAX_NOTES]:
            day = _iso_day(hit.source_date)
            what = f"journal note, {day.isoformat() if day else 'no date saved'}"
            text = self._clean(hit.text, ocr=False)
            tags = [self._clean(tag, ocr=False) for tag in hit.tags]
            if text is None or any(tag is None for tag in tags):
                self.withheld.append(_notice("item", "journal note", "identifier", what=what))
                continue
            text = _clip(text, NOTE_CHARS)
            if total + len(text) > NOTES_TOTAL:
                self.dropped_free.append(_notice("dropped", "journal note", "size", what=what))
                continue
            total += len(text)
            tag_text = ", ".join(tag for tag in tags if tag) or "none"
            fields = [
                day.isoformat() if day else "date: not saved",
                f"tags: {tag_text}",
                f'"{text}"',
            ]
            self.add(
                _Candidate(
                    "journal note",
                    fields,
                    {"kind": "journal_entry", "id": hit.source_id, "chunk_id": hit.chunk_id},
                    day,
                    False,
                    float(hit.score),
                    order=(hit.source_id, hit.ordinal),
                    what=what,
                    field_class="journal_text",
                ),
                scan=False,
            )

    def _chunks(self, hits: Sequence[Any]) -> None:
        total = 0
        for hit in hits[:MAX_CHUNKS]:
            day = _iso_day(hit.source_date)
            ocr = hit.method == "ocr"
            kind = _closed(hit.category, r"[a-z][a-z_]{0,23}") or "other"
            document = (
                f"document: {kind} document dated {day.isoformat()}"
                if day
                else f"document: {kind} document with no date saved"
            )
            what = document.removeprefix("document: ")
            text = self._clean(hit.text, ocr=ocr)
            if text is None:
                self.withheld.append(_notice("item", "document text", "identifier", what=what))
                continue
            text = _clip(text, CHUNK_CHARS)
            if total + len(text) > CHUNKS_TOTAL:
                self.dropped_free.append(_notice("dropped", "document text", "size", what=what))
                continue
            total += len(text)
            page = (
                f"page {hit.page}" if isinstance(hit.page, int) and hit.page > 0 else "page: none"
            )
            read_by = (
                "read by: OCR on this PC (may contain reading errors)"
                if ocr
                else "read by: text layer"
            )
            fields = [document, page, read_by, f'"{text}"']
            self.add(
                _Candidate(
                    "document text",
                    fields,
                    {
                        "kind": "document",
                        "id": hit.source_id,
                        "page": hit.page,
                        "chunk_id": hit.chunk_id,
                        "ocr": ocr,
                    },
                    day,
                    False,
                    float(hit.score),
                    order=(hit.source_id, hit.ordinal),
                    what=what,
                    field_class="document_text",
                ),
                scan=False,
            )


# --------------------------------------------------------------------------- Apple specs


@dataclass(frozen=True)
class _Aggregate:
    category: str
    label: str
    unit: str
    digits: int
    order: int
    daily_field: str | None = None
    family: str | None = None
    min_max: bool = False


AGGREGATES = {
    "steps": _Aggregate("activity", "steps per day", "steps", 0, 0, daily_field="steps"),
    "active_energy": _Aggregate(
        "activity", "active energy per day", "kcal", 0, 1, daily_field="active_energy_kcal"
    ),
    "exercise_minutes": _Aggregate(
        "activity", "exercise minutes per day", "min", 0, 2, daily_field="exercise_minutes"
    ),
    "distance": _Aggregate(
        "activity", "walking and running distance per day", "km", 1, 3, daily_field="distance_km"
    ),
    "sleep": _Aggregate("sleep", "sleep per night", "hours", 1, 4, daily_field="sleep_hours"),
    "resting_heart_rate": _Aggregate(
        "heart",
        "resting heart rate",
        "beats per minute",
        0,
        5,
        family="resting_heart_rate",
        min_max=True,
    ),
    "hrv": _Aggregate(
        "heart", "heart rate variability (SDNN)", "ms", 0, 6, family="hrv_sdnn", min_max=True
    ),
}


@dataclass(frozen=True)
class _Body:
    label: str
    unit: str
    digits: int
    order: int
    family: str


BODY = {
    "weight": _Body("weight", "kg", 1, 0, "body_mass"),
    "body_fat": _Body("body fat", "%", 1, 1, "body_fat"),
}
GOAL_LABELS = {
    "steps": "steps",
    "active_energy_kcal": "active energy kcal",
    "exercise_minutes": "exercise minutes",
    "sleep_hours": "sleep hours",
    "distance_km": "distance km",
    "basal_energy_kcal": "resting energy kcal",
}
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _family_values(payload: Mapping) -> dict[date | None, float | None]:
    """Day -> value from a ``metric_history`` payload: ``ok`` points only; anything else is
    no data (never 0)."""
    values: dict[date | None, float | None] = {}
    for entry in payload.get("days") or []:
        if not isinstance(entry, Mapping):
            continue
        point = entry.get("point")
        value = None
        if isinstance(point, Mapping) and point.get("state") == "ok":
            raw = point.get("value")
            if isinstance(raw, int | float) and not isinstance(raw, bool):
                value = float(raw)
        values[_iso_day(entry.get("day"))] = value
    return values


def _aggregate_rows(spec: _Aggregate, values: Mapping, window: Window, daily: bool):
    """(period text, value fields, period start) per day or Monday week, newest first."""
    usable = {
        day: float(value)
        for day, value in values.items()
        if day is not None
        and isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    }
    rows = []
    if daily:
        day = window.last
        while day >= window.first and len(rows) < MAX_DAILY_ROWS:
            value = usable.get(day)
            text = _number_text(value, spec.digits) if value is not None else None
            rows.append(
                (
                    day.isoformat(),
                    [text or NO_DATA, spec.unit, f"days with data {1 if text else 0} of 1"],
                    day,
                )
            )
            day -= timedelta(days=1)
        return rows
    start = window.last - timedelta(days=window.last.weekday())
    while start + timedelta(days=6) >= window.first and len(rows) < MAX_WEEKLY_ROWS:
        days = [
            start + timedelta(days=offset)
            for offset in range(7)
            if window.holds(start + timedelta(days=offset))
        ]
        found = [usable[day] for day in days if day in usable]
        if found:
            fields = [f"mean {_number_text(sum(found) / len(found), spec.digits)}"]
            if spec.min_max:
                fields += [
                    f"min {_number_text(min(found), spec.digits)}",
                    f"max {_number_text(max(found), spec.digits)}",
                ]
        else:
            fields = [NO_DATA]
        fields += [spec.unit, f"days with data {len(found)} of {len(days)}"]
        rows.append((f"week of {start.isoformat()}", fields, start))
        start -= timedelta(days=7)
    return rows


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _part_of_day(moment: datetime) -> str:
    """Morning 04:00-11:59, afternoon 12:00-17:59, evening otherwise; never a time."""
    if 4 <= moment.hour < 12:
        return "morning"
    if 12 <= moment.hour < 18:
        return "afternoon"
    return "evening"


def absence_proven(field: str, row: Mapping, document: Mapping | None) -> bool:
    """HS-BATCH-2 M3: may an empty ``unit``, ``range`` or ``flag`` be written ``none printed``?

    Only when provenance proves that a reading looked at that column and found nothing;
    otherwise the line says ``not saved``. Proven:

    * any field of a machine-checked row from a document whose cross-check ran under
      ``scan-strict`` (both readings compared unit, range and flag, so an agreed empty field
      was empty in both). The rule is read from the document's ``crosscheck.rule`` or
      ``agreement.rule`` when the store reports one (none does yet);
    * the unit of any machine-checked row (ADR-014 value-unit: both readings agreed on it);
    * the range of a machine-checked row from a text-layer document (``extraction_method``
      ``text``): it was imported from this PC's text-layer reading of the whole line.

    Not proven: hand-entered rows, owner approvals (they may be AI drafts, which read no flag),
    and the flag of a value-unit row (the flag was never compared, and rows saved before
    HEALTH-03C never kept one)."""
    if not isinstance(document, Mapping) or not row.get("document_id"):
        return False
    if row.get("verification") != "machine-checked":
        return False
    rules_seen = {
        (document.get(key) or {}).get("rule")
        for key in ("crosscheck", "agreement")
        if isinstance(document.get(key), Mapping)
    }
    if SCAN_STRICT in rules_seen:
        return True
    if field == "unit":
        return True
    if field == "range":
        return document.get("extraction_method") == "text"
    return False


def position(row: Mapping) -> str:
    """R4: the panels placement text for a result (panels_ui.js ``positionNode``, ``printedMark``
    and ``rangeLine``; HP-1). The placement is the store's, against the printed range only."""
    flag = row.get("flag")
    mark = row.get("printed_flag")
    mark = mark.strip() if isinstance(mark, str) else ""
    side = "above" if _MARK_ABOVE.match(mark) else "below" if _MARK_BELOW.match(mark) else None
    if flag in FLAG_WORDS and side is not None and side != flag:
        return DIFFER_TEXT
    if flag in FLAG_WORDS:
        return FLAG_WORDS[flag]
    if row.get("reference"):
        return UNREADABLE_RANGE_TEXT
    return NO_RANGE_TEXT


# --------------------------------------------------------------------------- earlier turns


def _sentences(turn: Mapping, section: str) -> list[str]:
    if turn.get(f"{section}_withheld") is True:
        return []
    found = []
    for entry in turn.get(section) or []:
        text = entry.get("text") if isinstance(entry, Mapping) else entry
        if isinstance(entry, Mapping) and entry.get("withheld") is True:
            continue
        if isinstance(text, str) and 1 <= len(text) <= answer.MAX_SENTENCE_CHARS:
            found.append(text)
    return found


def earlier_turns(
    history: Sequence[Mapping], *, own_data: bool, scanner: identifiers.Scanner
) -> tuple[list[tuple[answer.EarlierTurn, bool]], int]:
    """4.1: the last 4 sent turns to send again, oldest first, with whether each used own data,
    and how many were dropped by the scan. With own data off only turns that used none.

    Each turn is ``{"question", "state", "own_data", "records", "research"}`` as saved by the
    turn (ASKME-08): ``records`` and ``research`` hold the shown sentences (strings or
    ``{"text"}``; an entry or section marked withheld is left out). A turn without ``own_data``
    counts as having used it."""
    chosen: list[tuple[answer.EarlierTurn, bool]] = []
    dropped = 0
    for turn in reversed(list(history)):
        if len(chosen) >= MAX_EARLIER_TURNS:
            break
        if not isinstance(turn, Mapping) or turn.get("state") not in SENT_STATES:
            continue
        used = turn.get("own_data") is not False
        if used and not own_data:
            continue
        question = turn.get("question")
        if not isinstance(question, str) or not 1 <= len(question) <= answer.MAX_QUESTION_CHARS:
            continue
        sentences = (_sentences(turn, "records") + _sentences(turn, "research"))[
            : answer.MAX_EARLIER_SENTENCES
        ]
        texts_ = [question, *sentences]
        if any(scanner.scan(text) for text in texts_):
            dropped += 1
            continue
        chosen.append((answer.EarlierTurn(question, tuple(sentences)), used))
    chosen.reverse()
    while (
        chosen
        and sum(len(t.question) + sum(len(s) for s in t.sentences) for t, _ in chosen)
        > MAX_EARLIER_CHARS
    ):
        chosen.pop(0)
    return chosen, dropped


# --------------------------------------------------------------------------- preview


def canonical_conversation_id(conversation_id: str) -> str:
    try:
        return str(UUID(str(conversation_id)))
    except ValueError:
        raise ContextError("conversation_invalid") from None


def preview_sha256(
    conversation_id: str,
    *,
    question: str,
    earlier: Sequence[answer.EarlierTurn],
    block: str,
    categories: Sequence[str],
    include_age_sex: bool,
    paper_ids: Sequence[str],
    planner_date: date,
) -> str:
    """M5: SHA-256("phi askme preview v1" || 0x00 || conversation_id || 0x00 || canonical JSON
    {question (NFKC), earlier, block, categories, include_age_sex, paper_ids, planner_date})."""
    body = {
        "question": unicodedata.normalize("NFKC", question),
        "earlier": [{"question": t.question, "sentences": list(t.sentences)} for t in earlier],
        "block": block,
        "categories": [c for c in CATEGORIES if c in set(categories)],
        "include_age_sex": bool(include_age_sex),
        "paper_ids": [str(paper) for paper in paper_ids],
        "planner_date": planner_date.isoformat(),
    }
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = sha256()
    digest.update(PREVIEW_DOMAIN + b"\x00")
    digest.update(canonical_conversation_id(conversation_id).encode("ascii") + b"\x00")
    digest.update(canonical.encode("utf-8"))
    return digest.hexdigest()


class PreviewRegistry:
    """``preview_id -> (conversation_id, hash, expiry)``, in memory only (M5, ADR-018 L1).

    Single use: ``check`` removes the entry whatever the outcome. Bound to the conversation and
    expiring after ``ttl`` seconds. At ``capacity`` entries the expired and then the oldest go.
    """

    OK, UNKNOWN, CHANGED = "ok", "unknown", "changed"

    def __init__(
        self,
        *,
        ttl: float = PREVIEW_TTL_SECONDS,
        capacity: int = PREVIEW_CAPACITY,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ttl = ttl
        self._capacity = capacity
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, str, float]] = {}

    def __repr__(self) -> str:
        return f"PreviewRegistry({len(self._entries)} entries)"

    def __len__(self) -> int:
        return len(self._entries)

    def issue(self, conversation_id: str, digest: str) -> str:
        conversation = canonical_conversation_id(conversation_id)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ContextError("preview_invalid")
        preview_id = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            for key in [k for k, (_, _, expiry) in self._entries.items() if expiry <= now]:
                del self._entries[key]
            while len(self._entries) >= self._capacity:
                del self._entries[next(iter(self._entries))]
            self._entries[preview_id] = (conversation, digest, now + self._ttl)
        return preview_id

    def check(self, preview_id: Any, conversation_id: str, rebuilt: str) -> str:
        """``ok`` when the stored hash equals ``rebuilt`` (constant time); ``unknown`` for a
        missing, used, expired or other-conversation preview; ``changed`` otherwise. The
        entry is consumed. The turn answers 409 ``preview_changed`` for both failures."""
        if not isinstance(preview_id, str) or len(preview_id) > 64:
            return self.UNKNOWN
        conversation = canonical_conversation_id(conversation_id)
        with self._lock:
            entry = self._entries.pop(preview_id, None)
        if entry is None:
            return self.UNKNOWN
        owner, digest, expiry = entry
        if expiry <= self._clock() or not hmac.compare_digest(owner, conversation):
            return self.UNKNOWN
        if not isinstance(rebuilt, str) or not hmac.compare_digest(
            digest.encode("ascii"), rebuilt.encode("ascii", "replace")
        ):
            return self.CHANGED
        return self.OK

    def drop_conversation(self, conversation_id: str) -> int:
        """Forget every preview of a deleted conversation (7.5). Returns how many."""
        conversation = canonical_conversation_id(conversation_id)
        with self._lock:
            keys = [k for k, (owner, _, _) in self._entries.items() if owner == conversation]
            for key in keys:
                del self._entries[key]
        return len(keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


# --------------------------------------------------------------------------- the context


@dataclass(frozen=True, eq=False)
class Context:
    """What one turn sends from this PC besides the papers (4.1), and what the preview and the
    receipt show. Built by :func:`build_context`."""

    conversation_id: str
    own_data: bool
    question: str
    planner_date: date
    window: Window | None
    categories: tuple[str, ...]
    include_age_sex: bool
    earlier: tuple[answer.EarlierTurn, ...]
    earlier_own_data: bool
    history_dropped: int
    items: tuple[SentItem, ...]
    withheld: tuple[dict, ...] = ()
    dropped: tuple[dict, ...] = ()
    unavailable: tuple[dict, ...] = ()
    field_classes: tuple[str, ...] = ()
    scanner: identifiers.Scanner = field(default_factory=identifiers.Scanner, repr=False)

    @property
    def records(self) -> tuple[answer.RecordItem, ...]:
        return tuple(answer.RecordItem(i.ref, i.category, i.line) for i in self.items)

    @property
    def block(self) -> str:
        return "\n".join(item.line for item in self.items)

    @property
    def history_turns(self) -> int:
        return len(self.earlier)

    @property
    def no_records(self) -> bool:
        """Own data on and nothing matched or passed: ``texts.NO_RECORDS_TEXT``."""
        return self.own_data and not self.items

    @property
    def question_chars(self) -> int:
        return len(self.question)

    @property
    def counts(self) -> dict[str, int]:
        """Items per conversation category (the share log and the preview)."""
        counts = dict.fromkeys(CATEGORIES, 0)
        for item in self.items:
            counts[item.group] += 1
        return counts

    @property
    def item_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.items:
            counts[item.category] = counts.get(item.category, 0) + 1
        return counts

    @property
    def used_categories(self) -> tuple[str, ...]:
        return tuple(c for c, n in self.counts.items() if n)

    @property
    def notices(self) -> tuple[str, ...]:
        """``symptom`` when the block holds a journal note (rules.py "Send")."""
        return (texts.SYMPTOM,) if any(i.category == "journal note" for i in self.items) else ()

    def preview_sha256(self, paper_ids: Sequence[str] = ()) -> str:
        return preview_sha256(
            self.conversation_id,
            question=self.question,
            earlier=self.earlier,
            block=self.block,
            categories=self.categories,
            include_age_sex=self.include_age_sex,
            paper_ids=paper_ids,
            planner_date=self.planner_date,
        )

    def preview(self, paper_ids: Sequence[str] = ()) -> dict:
        """The prepare route's preview body, without ``preview_id``, papers and cost (the turn
        adds those): the exact question, earlier turns and block, and what was not sent."""
        return {
            "preview_sha256": self.preview_sha256(paper_ids),
            "question": self.question,
            "question_chars": self.question_chars,
            "earlier": [
                {"question": t.question, "sentences": list(t.sentences)} for t in self.earlier
            ],
            "history_turns": self.history_turns,
            "block": self.block,
            "categories": list(self.used_categories),
            "counts": self.counts,
            "withheld": [dict(entry) for entry in self.withheld],
            "dropped": [dict(entry) for entry in self.dropped],
            "unavailable": [dict(entry) for entry in self.unavailable],
            "no_records": self.no_records,
        }

    def receipt(self) -> dict:
        """The receipt draft sealed with the pending turn (4.3, R11). The turn adds paper IDs,
        model, providers, attempts and cost."""
        return {
            "block": self.block if self.items else "none",
            "items": [item.receipt() for item in self.items],
            "categories": list(self.used_categories),
            "counts": self.counts,
            "withheld": [dict(entry) for entry in self.withheld],
            "dropped": [dict(entry) for entry in self.dropped],
            "unavailable": [dict(entry) for entry in self.unavailable],
            "history_turns": self.history_turns,
            "question_chars": self.question_chars,
            "planner_date": self.planner_date.isoformat(),
        }

    def share_fields(self) -> dict:
        """The content-free share-log part (7.3): field classes and the item count."""
        return {"field_classes": list(self.field_classes), "item_count": len(self.items)}

    def final_scan(self, payload: Mapping[str, Any] | None = None) -> None:
        """L2 bug trap before every attempt: the owner-derived parts of ``payload`` (an
        ``AnswerRequest.payload``), or of this context. Raises ``IdentifierAfterBuild``."""
        if payload is None:
            self.scanner.final_scan(
                question=self.question,
                earlier=self.earlier,
                records=[item.line for item in self.items],
            )
        else:
            self.scanner.final_scan_payload(payload)


def _conversation(conversation: Mapping[str, Any]) -> dict:
    if not isinstance(conversation, Mapping):
        raise ContextError("conversation_invalid")
    if conversation.get("readable") is False:
        raise ContextError("conversation_unreadable")
    categories = conversation.get("categories")
    own_data = conversation.get("own_data")
    include = conversation.get("include_age_sex")
    if (
        type(own_data) is not bool
        or type(include) is not bool
        or isinstance(categories, str)
        or not isinstance(categories, Sequence)
        or not set(categories) <= set(CATEGORIES)
    ):
        raise ContextError("conversation_invalid")
    return {
        "id": canonical_conversation_id(conversation.get("id")),
        "own_data": own_data,
        "categories": tuple(c for c in CATEGORIES if c in set(categories)),
        "include_age_sex": include,
    }


def build_context(
    sources: Sources,
    conversation: Mapping[str, Any],
    question: str,
    *,
    planner_date: date,
    timezone: ZoneInfo,
    ids: identifiers.Identifiers | None = None,
) -> Context:
    """Steps 4 and 6 of 2.2 for one prepare or turn (see the module notes).

    ``conversation`` is the store's conversation object (``id``, ``own_data``, ``categories``,
    ``include_age_sex``); ``question`` the checked question (``rules.askme_question``);
    ``planner_date`` the local date the planner resolves time words with (never sent);
    ``timezone`` the owner's zone for the Apple Health days. With own data on, ``ids`` are the
    turn's identifiers (``identifiers.load``) or are loaded here. With it off nothing but the
    Ask me history is read, and ``ids`` (if given) only feed the earlier-turn and final scans.

    Raises :class:`ContextError`, :class:`QuestionBlocked`,
    ``identifiers.IdentifierSourcesUnavailable`` and ``identifiers.IdentifierAfterBuild``.
    """
    conv = _conversation(conversation)
    if not isinstance(question, str) or not question:
        raise ContextError("question_invalid")
    if conv["own_data"] and ids is None:
        ids = identifiers.load(
            profile=sources.profile,
            clinical=sources.clinical,
            sync=sources.sync,
            askme=sources.askme,
        )
    scanner = identifiers.Scanner(ids)
    if conv["own_data"]:
        checks = scanner.question_checks(question)
        if checks:
            raise QuestionBlocked(checks)
    try:
        history = sources.askme.history(conv["id"], SENT_STATES, 200)
    except Exception:  # noqa: BLE001 - fixed code only
        raise ContextError("history_unavailable") from None
    chosen, dropped = earlier_turns(history or [], own_data=conv["own_data"], scanner=scanner)
    earlier = tuple(turn for turn, _ in chosen)
    earlier_own = any(used for _, used in chosen)
    previous = next(
        (
            turn.get("question")
            for turn in reversed(list(history or []))
            if isinstance(turn, Mapping) and isinstance(turn.get("question"), str)
        ),
        None,
    )
    items: tuple[SentItem, ...] = ()
    window: Window | None = None
    withheld: list[dict] = []
    dropped_items: list[dict] = []
    unavailable: list[dict] = []
    if conv["own_data"]:
        builder = _Builder(sources, scanner, conv, question, previous, planner_date, timezone)
        on = set(conv["categories"])
        if "blood_results" in on:
            builder.blood_results()
        if "activity_sleep" in on:
            metrics = metrics_in(question)
            named = set(metrics)
            for metric in metrics_in(previous) if previous else []:
                if metric not in metrics:
                    metrics.append(metric)
            builder.apple(metrics[:MAX_METRICS], named)
        if "medicines_notes" in on:
            builder.medicines()
        if "profile_documents" in on:
            builder.profile()
        journal = "medicines_notes" in on
        documents = "profile_documents" in on
        if (journal or documents) and not (ids is not None and ids.name_and_birth_date):
            if journal:
                builder.unavailable.append(
                    {
                        **_notice(
                            "unavailable",
                            "medicines_notes",
                            "no_name_and_birth_date",
                            what=FREE_TEXT["medicines_notes"],
                        ),
                        "text": JOURNAL_UNAVAILABLE_TEXT,
                    }
                )
            if documents:
                builder.unavailable.append(
                    {
                        **_notice(
                            "unavailable",
                            "profile_documents",
                            "no_name_and_birth_date",
                            what=FREE_TEXT["profile_documents"],
                        ),
                        "text": DOCUMENTS_UNAVAILABLE_TEXT,
                    }
                )
            journal = documents = False
        if journal or documents:
            builder.free_text(journal, documents)
        items, dropped_items = _assemble(builder.candidates)
        dropped_items = builder.dropped_free + dropped_items
        withheld = builder.withheld
        unavailable = builder.unavailable
        window = builder.window
    classes = list(dict.fromkeys(_class_of(item) for item in items))
    if earlier_own:
        classes.append(HISTORY_CLASS)
    context = Context(
        conversation_id=conv["id"],
        own_data=conv["own_data"],
        question=question,
        planner_date=planner_date,
        window=window,
        categories=conv["categories"],
        include_age_sex=conv["include_age_sex"],
        earlier=earlier,
        earlier_own_data=earlier_own,
        history_dropped=dropped,
        items=items,
        withheld=tuple(withheld),
        dropped=tuple(dropped_items),
        unavailable=tuple(unavailable),
        field_classes=tuple(classes),
        scanner=scanner,
    )
    context.final_scan()
    return context


def _class_of(item: SentItem) -> str:
    if item.record.get("part") == "age_sex":
        return AGE_SEX_CLASS
    return FIELD_CLASSES[item.category]


def _assemble(candidates: list[_Candidate]) -> tuple[tuple[SentItem, ...], list[dict]]:
    """Budget order (named, newest, score) within 12,000 characters and 60 items; then block
    order (category, newest) and refs R1.. ."""
    kept: list[_Candidate] = []
    dropped: list[dict] = []
    total = 0
    for candidate in sorted(candidates, key=_Candidate.budget_key):
        size = len(candidate.line("R60")) + (1 if kept else 0)
        if len(kept) >= MAX_ITEMS or total + size > MAX_BLOCK_CHARS:
            dropped.append(_notice("dropped", candidate.category, "size", what=candidate.what))
            continue
        kept.append(candidate)
        total += size
    kept.sort(key=_Candidate.block_key)
    items = tuple(
        SentItem(f"R{index}", c.category, c.line(f"R{index}"), c.record)
        for index, c in enumerate(kept, start=1)
    )
    return items, dropped
