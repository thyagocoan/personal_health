"""Deterministic reading of repeat-testing intervals in public text (PANEL_EXAM_PLANNING §5.2, §5.4).

Used by the local pre-filter (no egress) and by the validators of `interval_extract`. Nothing
here calls a model or reads owner data; every input is public text or the repository's own
vocabulary.

- `parse_interval` reads one `interval_as_printed` phrase ("every 3 to 6 months", "a cada 6
  meses", "cada 2 años", "annually", "semestral", "3-6-monthly", "twice a year") into
  `Interval(low, high, unit)`, or None. Units stay as printed: "every 12 months" is 12 months.
- `find_intervals` lists every interval phrase in a text, for the pre-filter and the checks.
  Non-intervals are not read: "at 3 and 6 months", "a 3-month follow-up", "6 weeks after
  starting treatment", "biannual" (twice a year or every two years).
- `sentence_spans` splits text into sentences, capped at `MAX_SENTENCE_CHARS` (L7).
- `negation_cues` is the B2 list; `observed_practice_cues` flags how often tests were done in
  the people a study observed (prompt exclusion 6).
- `TermCatalogue` holds, per exam topic, the quote terms: the topic's `local_match` terms from
  `topic_queries.json` plus `QUOTE_TERM_EXTRAS` (common forms such as "A1C", "eGFR", "INR",
  "PSA", "PCR" and Spanish names that `local_match` misses; coverage note §4). The extras are a
  separate list so preprint tagging, which reads `local_match`, does not change.

Linear time (L7, security review): every pattern is applied to folded text with single spaces,
and every quantifier is bounded (`{0,n}`, `?`, fixed alternations), so one match attempt does a
bounded amount of work and a whole scan is linear in the input. Sentences are cut at 1,000
characters. A unit test runs each scan on pathological 100 kB inputs within a time budget.
"""

import functools
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ..clinical_exams import INTERVAL_LIMITS
from . import topics as topic_file

UNITS = ("days", "weeks", "months", "years")
MAX_SENTENCE_CHARS = 1000
MAX_TERM_CHARS = 80

# ---------------------------------------------------------------------- folding


def fold(text: str) -> str:
    """Lower-case, accent-free text with single spaces, plain hyphens and straight apostrophes.

    Format characters are dropped. The same folding as `sources.biorxiv.fold` (which tags items
    by `local_match`), plus the dropped format characters and apostrophes.
    """
    return folded_with_map(text)[0]


def folded_with_map(text: str, *, fold_case: bool = True) -> tuple[str, list[int], list[int]]:
    """Normalised text and, for each of its characters, the [start, end) of the source characters
    it came from.

    `fold_case=True`: NFKD, combining marks and format characters dropped, dashes as "-",
    curly apostrophes as "'", lower case, whitespace collapsed (matching).
    `fold_case=False`: NFKC, format characters dropped, whitespace collapsed (the verbatim check
    of §5.4, case and accents kept).

    A base character and its combining marks are one cluster; every output character maps to
    its cluster, so a match in the output maps back to whole source characters.
    """
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    form = "NFKD" if fold_case else "NFKC"
    length = len(text)
    i = 0
    while i < length:
        j = i + 1
        while j < length and unicodedata.combining(text[j]):
            j += 1
        cluster = "".join(c for c in text[i:j] if unicodedata.category(c) != "Cf")
        i, start = j, i
        if not cluster:
            continue
        for char in unicodedata.normalize(form, cluster):
            category = unicodedata.category(char)
            if category == "Cf" or (fold_case and category == "Mn"):
                continue
            if char.isspace():
                if out and out[-1] == " ":
                    ends[-1] = j
                    continue
                if not out:
                    continue
                char = " "
            elif fold_case:
                if category == "Pd":
                    char = "-"
                elif char in "\u2018\u2019":
                    char = "'"
                else:
                    char = char.lower()
            for piece in char:  # lower() may lengthen a character
                out.append(piece)
                starts.append(start)
                ends.append(j)
    if out and out[-1] == " ":
        out.pop()
        starts.pop()
        ends.pop()
    return "".join(out), starts, ends


def locate(needle: str, haystack: str, *, fold_case: bool = False) -> tuple[int, int] | None:
    """[start, end) in `haystack` of the first place `needle` occurs after normalisation, or
    None. With `fold_case=False` this is the §5.4 verbatim rule (NFKC, no format characters,
    whitespace collapsed, case kept)."""
    wanted = folded_with_map(needle, fold_case=fold_case)[0]
    if not wanted:
        return None
    text, starts, ends = folded_with_map(haystack, fold_case=fold_case)
    at = text.find(wanted)
    if at < 0:
        return None
    return starts[at], ends[at + len(wanted) - 1]


# ---------------------------------------------------------------------- interval phrases


class Interval(NamedTuple):
    low: int
    high: int | None
    unit: str

    def within_limits(self) -> bool:
        """`clinical_exams.INTERVAL_LIMITS`, and a range's high end above its low end."""
        limit = INTERVAL_LIMITS.get(self.unit)
        if limit is None or not 1 <= self.low <= limit:
            return False
        return self.high is None or self.low < self.high <= limit


class IntervalMatch(NamedTuple):
    """An interval phrase found in folded text: its [start, end) there and its reading."""

    start: int
    end: int
    interval: Interval


_NUMBER_WORDS = {
    # English ("once" is left out: in Spanish it is eleven, in English one time).
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "eighteen": 18, "twenty": 20,
    "thirty": 30,
    # Portuguese
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6,
    "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "dezoito": 18,
    "vinte": 20, "trinta": 30,
    # Spanish (tres, cinco and seis as above)
    "uno": 1, "un": 1, "una": 1, "dos": 2, "cuatro": 4, "siete": 7, "ocho": 8, "nueve": 9,
    "diez": 10, "doce": 12, "dieciocho": 18, "veinte": 20, "treinta": 30,
}  # fmt: skip
_UNIT_WORDS = {
    **dict.fromkeys(("day", "days", "dia", "dias"), "days"),
    **dict.fromkeys(("week", "weeks", "semana", "semanas"), "weeks"),
    **dict.fromkeys(("month", "months", "mes", "meses"), "months"),
    **dict.fromkeys(("year", "years", "ano", "anos"), "years"),
}
_LY_WORDS = {"weekly": "weeks", "monthly": "months", "yearly": "years"}
# One word, one interval. "biannual", "bianual", "biennial", "bimonthly" and "biweekly" are
# left out on purpose: each is read both ways (twice a period, or every two periods).
_FREQUENCY_WORDS = {
    **dict.fromkeys(
        ("annual", "annually", "yearly", "anual", "anuais", "anuales", "anualmente"), (1, "years")
    ),
    **dict.fromkeys(
        (
            "semiannual", "semiannually", "semi-annual", "semi-annually", "half-yearly",
            "semestral", "semestrais", "semestrales", "semestralmente",
        ),
        (6, "months"),
    ),
    **dict.fromkeys(
        ("quadrimestral", "quadrimestrais", "cuatrimestral", "cuatrimestrales"), (4, "months")
    ),
    **dict.fromkeys(
        ("quarterly", "trimestral", "trimestrais", "trimestrales", "trimestralmente"),
        (3, "months"),
    ),
    **dict.fromkeys(("bimestral", "bimestrais", "bimestrales", "bimestralmente"), (2, "months")),
    **dict.fromkeys(
        ("monthly", "mensal", "mensais", "mensalmente", "mensual", "mensuales", "mensualmente"),
        (1, "months"),
    ),
    **dict.fromkeys(("fortnightly", "quinzenal", "quincenal"), (2, "weeks")),
    **dict.fromkeys(
        ("weekly", "semanal", "semanais", "semanales", "semanalmente"), (1, "weeks")
    ),
}  # fmt: skip
# "K times per unit": K per year gives 12 / K months (once a year is one year).
_TIMES_WORDS = {
    "once": 1, "twice": 2, "thrice": 3,
    "uma vez": 1, "duas vezes": 2, "tres vezes": 3, "quatro vezes": 4,
    "una vez": 1, "dos veces": 2, "tres veces": 3, "cuatro veces": 4,
}  # fmt: skip


def _alternation(words: Iterable[str]) -> str:
    return "|".join(re.escape(word) for word in sorted(set(words), key=lambda w: (-len(w), w)))


_B = r"(?<![a-z0-9])"  # word start
_E = r"(?![a-z0-9])"  # word end
_NUM = r"(?:(?<![0-9.,])[0-9]{1,3}(?![0-9]|[.,][0-9])|" + _alternation(_NUMBER_WORDS) + ")"
_UNIT = "(?P<u>" + _alternation(_UNIT_WORDS) + ")"
_UNIT_ONE = "(?P<u>day|dia|week|semana|month|mes|year|ano)"
# Range separators between two numbers: "3 to 6", "3-6", "3 a 6", "3 ate 6", "3 hasta 6",
# "3- to 6-". "or" is not one ("every 3 or 6 months" names two intervals).
_RANGE = r"(?: ?- ?| to | a | ate | hasta |- to )"
_EVERY = r"(?:every|a cada|cada)"
_PER = r"(?:a|an|per|each|every|por|ao|al|a cada|cada)"
_TIMES = (
    "(?P<k>" + _alternation(_TIMES_WORDS) + "|" + rf"(?P<kn>{_NUM}) (?:times|vezes|veces)" + ")"
)

_FORMS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        # every 6 months, every 3 to 6 months, a cada 3 a 6 meses, cada 2 anos
        rf"{_B}{_EVERY} (?P<n>{_NUM})(?:{_RANGE}(?P<m>{_NUM}))? {_UNIT}{_E}",
        # every year, cada ano, a cada mes
        rf"{_B}{_EVERY} {_UNIT_ONE}{_E}",
        # every other year, every second year
        rf"{_B}every (?:other|second) (?P<two>day|week|month|year){_E}",
        # de 3 em 3 meses (Portuguese: every 3 months)
        rf"{_B}de (?P<n>{_NUM}) em (?P<same>{_NUM}) {_UNIT}{_E}",
        # 3-monthly, 6 monthly, 3-6-monthly, 3- to 6-monthly
        rf"{_B}(?P<n>{_NUM})(?:{_RANGE}(?P<m>{_NUM}))?(?:-| )?(?P<ly>weekly|monthly|yearly){_E}",
        # 6-month intervals, 6- to 12-month intervals
        rf"{_B}(?P<n>{_NUM})(?:{_RANGE}(?P<m>{_NUM}))?(?:-| ){_UNIT_ONE} intervals?{_E}",
        # at intervals of 3 to 6 months, intervalos de 6 meses
        (
            rf"{_B}(?:intervals?|intervalos?) (?:of|de) (?P<n>{_NUM})(?:{_RANGE}(?P<m>{_NUM}))?"
            rf" {_UNIT}{_E}"
        ),
        # twice a year, once per month, uma vez por ano, dos veces al ano, 4 times a year
        rf"{_B}{_TIMES} {_PER} {_UNIT_ONE}{_E}",
        # twice yearly, once-yearly, twice annually
        rf"{_B}(?P<k2>once|twice)(?:-| )(?P<per>yearly|annually|monthly|weekly){_E}",
        # annually, semestral, quarterly (not part of "3-monthly" or "semi-annual")
        r"(?<![a-z0-9-])(?P<f>" + _alternation(_FREQUENCY_WORDS) + r")(?![a-z0-9-])",
    )
)
_PER_UNIT = {"yearly": "years", "annually": "years", "monthly": "months", "weekly": "weeks"}


def _number(word: str) -> int:
    return int(word) if word.isdigit() else _NUMBER_WORDS[word]


def _times(count: int, unit: str) -> Interval | None:
    if count == 1:
        return Interval(1, None, unit)
    if unit == "years" and 12 % count == 0:
        return Interval(12 // count, None, "months")
    return None


def _reading(match: re.Match[str]) -> Interval | None:
    groups = match.groupdict()
    if groups.get("f"):
        low, unit = _FREQUENCY_WORDS[groups["f"]]
        return Interval(low, None, unit)
    if groups.get("two"):
        return Interval(2, None, _UNIT_WORDS[groups["two"]])
    if groups.get("k2"):
        return _times(1 if groups["k2"] == "once" else 2, _PER_UNIT[groups["per"]])
    if groups.get("k") is not None:
        count = _number(groups["kn"]) if groups.get("kn") else _TIMES_WORDS[groups["k"]]
        return _times(count, _UNIT_WORDS[groups["u"]])
    unit = _LY_WORDS[groups["ly"]] if groups.get("ly") else _UNIT_WORDS[groups["u"]]
    low = _number(groups["n"]) if groups.get("n") else 1
    if groups.get("same") and _number(groups["same"]) != low:
        return None
    high = _number(groups["m"]) if groups.get("m") else None
    if high is not None and high <= low:
        return None
    if low < 1:
        return None
    return Interval(low, high, unit)


def find_intervals_folded(folded: str) -> list[IntervalMatch]:
    """Interval phrases in already folded text; overlapping readings keep the earliest, then
    the longest.

    A phrase that has an interval's shape but no reading ("twice monthly", "every 6 to 3
    months", "de 3 em 6 meses") still covers its words, so a shorter phrase inside it
    ("monthly") is not read on its own; it yields nothing.
    """
    found: list[tuple[int, int, int, Interval | None]] = []
    for order, pattern in enumerate(_FORMS):
        for match in pattern.finditer(folded):
            found.append((match.start(), -match.end(), order, _reading(match)))
    matches: list[IntervalMatch] = []
    covered = -1
    for start, negative_end, _order, reading in sorted(found, key=lambda f: f[:3]):
        if start < covered:
            continue
        covered = -negative_end
        if reading is not None:
            matches.append(IntervalMatch(start, covered, reading))
    return matches


def find_intervals(text: str) -> list[IntervalMatch]:
    """Interval phrases in `text`; spans index `fold(text)`."""
    return find_intervals_folded(fold(text))


def parse_interval(phrase: str) -> Interval | None:
    """The one interval an `interval_as_printed` phrase states, or None (none, or more than
    one). Limits are not applied here: see `Interval.within_limits`."""
    if not isinstance(phrase, str) or not phrase.strip() or len(phrase) > 200:
        return None
    matches = find_intervals(phrase)
    return matches[0].interval if len(matches) == 1 else None


# ---------------------------------------------------------------------- sentences

_BOUNDARY = re.compile(r"[.!?]{1,3}[ \t]{1,40}|[\r\n]{1,40}")
_OPENERS = "\"'(['\u2018\u201c\u00bf\u00a1"


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """[start, end) of each sentence of `text`, in its own characters.

    A sentence ends at ".", "!" or "?" followed by a space and a capital, a digit or an opening
    quote or bracket, or at a line break. A sentence longer than `MAX_SENTENCE_CHARS` is cut
    into pieces of that length (L7).
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        end = match.end()
        if match.group()[0] not in "\r\n":
            following = text[end : end + 1]
            if not following or not (
                following.isupper() or following.isdigit() or following in _OPENERS
            ):
                continue
        spans.append((start, end))
        start = end
    spans.append((start, len(text)))
    pieces: list[tuple[int, int]] = []
    for begin, finish in spans:
        while begin < finish and text[begin].isspace():
            begin += 1
        while finish > begin and text[finish - 1].isspace():
            finish -= 1
        for piece in range(begin, finish, MAX_SENTENCE_CHARS):
            pieces.append((piece, min(piece + MAX_SENTENCE_CHARS, finish)))
    return pieces


def sentences(text: str) -> list[str]:
    return [text[start:end] for start, end in sentence_spans(text)]


# ---------------------------------------------------------------------- cues

# B2 (health-safety review EXAMS-00H), exactly as signed, folded and word-bounded. "nao" also
# covers "não" after folding. Added here, stricter than the signed list: "cannot" and "n't".
NEGATION_CUES = (
    "not", "no", "never", "against", "insufficient", "unnecessary", "no need",
    "discourag*", "uncertain", "unclear", "nao", "nunca", "sem necessidade",
    "no se recomienda", "innecesari*", "cannot", "n't",
)  # fmt: skip
# How often tests were done in the people a study observed or audited (prompt exclusion 6). A
# deliberately broad list: a false rejection only loses one mention.
OBSERVED_PRACTICE_CUES = (
    "were tested", "was tested", "were retested", "were measured", "was measured",
    "were monitored", "was monitored", "were screened", "was screened", "were checked",
    "was checked", "were performed", "was performed", "underwent", "median", "mean",
    "average", "on average", "most patients", "most participants", "majority of patients",
    "majority of participants", "% of patients", "% of participants",
    "foram testados", "foram testadas", "foram monitorados", "foram monitoradas",
    "foram submetidos", "foram submetidas", "mediana", "em media", "maioria dos pacientes",
    "maioria dos participantes", "fueron evaluados", "fueron monitorizados",
    "fueron sometidos", "se realizaron", "en promedio", "mayoria de los pacientes",
    "mayoria de los participantes",
)  # fmt: skip


def _cue_pattern(cues: Iterable[str]) -> re.Pattern[str]:
    parts = []
    for cue in sorted(set(cues), key=lambda c: (-len(c), c)):
        if cue.endswith("*"):
            parts.append(re.escape(cue[:-1]) + "[a-z]{0,20}")
        else:
            parts.append(re.escape(cue))
    # "n't" and "% of ..." start with a non-letter: the word-start check applies to letters only.
    return re.compile(r"(?:(?<![a-z0-9])|(?=n't|%))(?:" + "|".join(parts) + r")(?![a-z0-9])")


_NEGATION = _cue_pattern(NEGATION_CUES)
_OBSERVED = _cue_pattern(OBSERVED_PRACTICE_CUES)


def negation_cues(folded: str) -> list[str]:
    """The B2 cues in already folded text."""
    return [match.group() for match in _NEGATION.finditer(folded)]


def observed_practice_cues(folded: str) -> list[str]:
    return [match.group() for match in _OBSERVED.finditer(folded)]


# Pre-filter cue words (§5.2), as folded word prefixes: a cue word within a few words of a
# number followed by a time unit sends the item. Spanish and Portuguese forms after folding.
_CUE_WORD = re.compile(
    r"(?<![a-z0-9])(?:interval[a-z]{0,4}|repeat[a-z]{0,4}|repet[a-z]{0,4}|retest[a-z]{0,4}|"
    r"monitor[a-z]{0,8}|follow|seguimiento|seguimento|screen[a-z]{0,4}|surveil[a-z]{0,6}|"
    r"annual[a-z]{0,4}|anual[a-z]{0,5}|yearly|every|cada|rastreio|cribado)(?![a-z0-9])"
)
_COUNT_UNIT = re.compile(
    r"(?<![a-z0-9.,])(?:[0-9]{1,3}|" + _alternation(_NUMBER_WORDS) + r")(?:-| )?"
    r"(?:" + _alternation([*_UNIT_WORDS, *_LY_WORDS]) + r")(?![a-z0-9])"
)
CUE_DISTANCE_CHARS = 40


def has_cue(folded: str) -> bool:
    """A §5.2 cue: a cue word at most `CUE_DISTANCE_CHARS` characters from a number and a time
    unit, in already folded text."""
    cues = [match.span() for match in _CUE_WORD.finditer(folded)]
    if not cues:
        return False
    counts = [match.span() for match in _COUNT_UNIT.finditer(folded)]
    # Both lists are in text order: a linear merge.
    j = 0
    for start, end in cues:
        while j < len(counts) and counts[j][1] < start - CUE_DISTANCE_CHARS:
            j += 1
        if j < len(counts) and counts[j][0] <= end + CUE_DISTANCE_CHARS:
            return True
    return False


# ---------------------------------------------------------------------- quote terms

# Forms `local_match` misses (coverage note §4, lead decision for EXAMS-07), folded. Used only
# by the interval checks and the pre-filter, never for tagging.
QUOTE_TERM_EXTRAS: Mapping[str, tuple[str, ...]] = {
    "exam:a1c": (
        "a1c", "hemoglobin a1c", "haemoglobin a1c", "glycosylated hemoglobin",
        "glycosylated haemoglobin", "hemoglobina glicosilada", "hemoglobina glucosilada",
        "hemoglobina a1c",
    ),
    "exam:egfr": (
        "egfr", "filtrado glomerular estimado", "tasa de filtrado glomerular",
        "tasa de filtracion glomerular", "taxa de filtracao glomerular estimada", "tfge",
    ),
    "exam:creatinine": ("creatinine", "creatinina serica"),
    "exam:inr": (
        "inr", "razon normalizada internacional", "razao normalizada internacional",
    ),
    "exam:psa": ("psa", "antigeno prostatico especifico", "antigeno prostatico"),
    "exam:platelets": ("recuento de plaquetas", "platelets", "plaquetas"),
    "exam:glucose": (
        "glucemia en ayunas", "glucosa en ayunas", "glucosa plasmatica en ayunas",
        "glicemia em jejum", "glicose de jejum", "fasting blood glucose",
    ),
    "exam:crp": ("crp", "pcr", "proteina c reactiva", "proteina c-reactiva"),
    "exam:ldl": ("ldl",),
    "exam:hdl": ("hdl",),
    "exam:non_hdl": ("non-hdl",),
    "exam:potassium": ("potassium", "potasio", "potassio"),
}  # fmt: skip


class TermMatch(NamedTuple):
    start: int
    end: int
    term: str
    topics: frozenset[str]


@dataclass(frozen=True)
class TermCatalogue:
    """Quote terms of every exam topic, and one matcher over all of them (for ER2)."""

    terms_by_topic: Mapping[str, tuple[str, ...]]
    labels: Mapping[str, str]
    pattern: re.Pattern[str]
    owners: Mapping[str, frozenset[str]]

    @classmethod
    def build(
        cls,
        local_match: Mapping[str, Iterable[str]],
        labels: Mapping[str, str] | None = None,
        extras: Mapping[str, Iterable[str]] = QUOTE_TERM_EXTRAS,
    ) -> "TermCatalogue":
        terms_by_topic: dict[str, tuple[str, ...]] = {}
        owners: dict[str, set[str]] = {}
        for key in sorted(local_match):
            if not key.startswith("exam:"):
                continue
            terms = [*local_match[key], *extras.get(key, ())]
            for term in terms:
                if not isinstance(term, str) or not 0 < len(term) <= MAX_TERM_CHARS:
                    raise ValueError("term-invalid")
                if fold(term) != term:
                    raise ValueError("term-not-folded")
                owners.setdefault(term, set()).add(key)
            terms_by_topic[key] = tuple(dict.fromkeys(terms))
        unknown = set(extras) - set(terms_by_topic)
        if unknown:
            raise ValueError("extra-topic-unknown")
        if not owners:
            raise ValueError("no-terms")
        # A lookahead finds the longest term at every word start, so terms that overlap
        # ("urine albumin" inside "urine albumin-to-creatinine ratio") are all seen.
        if any(not term[0].isalnum() for term in owners):
            raise ValueError("term-invalid")
        pattern = re.compile(_B + "(?=[a-z0-9])(?=(" + _alternation(owners) + ")" + _E + ")")
        return cls(
            terms_by_topic=terms_by_topic,
            labels=dict(labels or {}),
            pattern=pattern,
            owners={term: frozenset(keys) for term, keys in owners.items()},
        )

    def __contains__(self, topic_key: object) -> bool:
        return topic_key in self.terms_by_topic

    def terms(self, topic_key: str) -> tuple[str, ...]:
        return self.terms_by_topic[topic_key]

    def label(self, topic_key: str) -> str:
        return self.labels.get(topic_key, topic_key.split(":", 1)[1])

    def matches(self, folded: str) -> list[TermMatch]:
        """The longest catalogue term starting at each word start of already folded text.

        Matches may overlap ("urine albumin" and "albumin-to-creatinine ratio"), but a term
        inside a longer one ("hdl" in "non-hdl", "creatinine" in "albumin-to-creatinine
        ratio") is not a match of its own.
        """
        found = []
        reach = -1
        for match in self.pattern.finditer(folded):
            term = match.group(1)
            start = match.start()
            end = start + len(term)
            if end <= reach:
                continue
            reach = end
            found.append(TermMatch(start, end, term, self.owners[term]))
        return found

    def mentions_topic(self, folded: str, topic_key: str) -> bool:
        return any(topic_key in match.topics for match in self.matches(folded))


def catalogue_from_topics(topic_set: Any) -> TermCatalogue:
    """From a `topics.TopicSet` (the repository's `topic_queries.json`)."""
    local = {}
    labels = {}
    for key, topic in topic_set.topics.items():
        if key.startswith("exam:"):
            local[key] = list(topic.query.get("local_match") or ())
            labels[key] = topic.label
    return TermCatalogue.build(local, labels)


@functools.lru_cache(maxsize=4)
def load_catalogue(path: Path = topic_file.TOPIC_FILE) -> TermCatalogue:
    return catalogue_from_topics(topic_file.load_topics(path))
