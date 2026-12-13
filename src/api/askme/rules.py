"""Ask me question rules (ASK_ME.md §5; ADR-022; ASKME-07).

`check(q, mode, conversation_questions, listed_terms)` runs on the server only, before anything
is saved or sent. The page has no copy of the rules or of the owner's medicine list. It returns
one of three outcomes:

| Outcome | Meaning | Route (ASKME-08) |
|---|---|---|
| `block` | pre-send findings; nothing is saved or sent | 422 `presend_blocked` with `checks` |
| `refuse` | a fixed text is saved as a refused turn; nothing is sent | 200 with the refused turn |
| `send` | the question may be sent, with its notices and share-log field classes | continues |

**Blocks (422).** With own data off (§5.1): every finding of `ask.presend_findings` with the
owner's listed medicine names (EXT-18), and `ask.conversation_listed_findings` over the earlier
questions that will be sent with this one plus the new question (SF-2). With own data on
(§5.2): only the identifier findings (`contact-or-id`, `personal-name`, `birth-date`; a digit
run that is only a date is not read as an ID number there, `contact_checks`) and
`other-person` (`other_person_checks`): the `ask.other_person_findings` matches unless the words
after the possessive name a record ("my ferritin results have", D6), a possessive before a
relative or another person ("my mother", "minha esposa"), and another person without a
possessive ("a friend of mine takes", "he has"), with `texts.OTHER_PERSON_REASON`. The identifier scan of
§4.4 (owner names, titles, filenames, never-send words) is not here: it is
`askme.identifiers` (ASKME-06), and the turn runs it on the typed question as well; a hit
there is also a 422 (code `identifier`).

**Refusals, in this order, in both modes unless stated** (each saved with its fixed text):

0. `WORRY_RULE` ("should I worry", "devo me preocupar"; HS-BATCH-1 D1; HS-BATCH-2 F-m7 adds
   "concerned", "alarmed", "anxious", "do I need to worry" and "is it something to worry
   about"): `ASKME_DIAGNOSIS_TEXT`, before B1 so the `should i` decision form does not take it.
1. `self-decision`, `self-timing` (B1, §5.4): `ASKME_DECISION_TEXT`. Checked before anything
   that could let a personal question through.
2. `ask.DECISION_RULES` `dose`, `how-often`, `should-act`, `treatment-choice`:
   `ASKME_DECISION_TEXT`. `dose` is skipped when the question asks what was logged ("did I
   log", "logged") and has none of the C2 exclusion words (safe, enough, too much, ok, should,
   need, recommended, right).
3. `diagnosis_question` (§5.3 with R12): `ASKME_DIAGNOSIS_TEXT`.
4. `ask.DECISION_RULES` `normal-range`, `level-meaning`: own data off, `ASKME_DECISION_TEXT`
   then `OFF_RANGE_TEXT` (A-2); own data on, allowed (the answer may give only the report's
   printed range and flag, §6.3 V4 and V8; `texts.FOOTER_LINE` shows on every turn).
5. `ask.personal_question`: own data off, `OFF_PERSONAL_TEXT`; own data on, allowed (it is the
   purpose of the mode).

The order is a choice inside the §5 tables, which fix only that the B1 rules run first: the
rules that cannot be answered in either mode come before the ones whose text invites turning
own data on.

**Send.** `notices` holds `medicine` when the question names a medicine or supplement
(`ask.medicine_notices`, both modes) and, with own data on, `symptom` when the question states
the owner's own condition or symptom (a self `personal-health` finding; the turn adds it too
when the records block holds a journal note). `field_classes` is `("question_details",)` when,
with own data on, the question holds details that own data off would have blocked (§5.2).

Questions are matched folded (lower case, no accents, straight apostrophes). Patterns are
English, Portuguese and Spanish. Every rule table carries examples that must match and allowed
texts that must not; unit tests check both. Known over-blocks are listed with their rules.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..research import ask
from . import texts

MODES = ("off", "on")
MAX_QUESTION_CHARS = 1000
BLOCK, REFUSE, SEND = "block", "refuse", "send"
QUESTION_DETAILS = "question_details"
# §5.2: findings that stay blocking with own data on (identifiers never leave).
IDENTIFIER_CODES = frozenset({"contact-or-id", "personal-name", "birth-date"})
OTHER_PERSON = "other-person"
RANGE_RULES = frozenset({"normal-range", "level-meaning"})


class RulesError(ValueError):
    """A question that cannot be checked (fixed code, never the text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def askme_question(raw: Any) -> str:
    """The question as checked, saved and sent (§5.2): NFKC, format characters removed,
    whitespace collapsed to single spaces, 1 to 1,000 characters, no control characters. The
    checked text and the sent text are the same string (as `ask.ask_query`)."""
    if not isinstance(raw, str):
        raise RulesError("question-invalid")
    text = unicodedata.normalize("NFKC", raw)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = " ".join(text.split())
    if any(unicodedata.category(c) in ("Cc", "Co", "Cs") for c in text):
        raise RulesError("question-invalid")
    if not 1 <= len(text) <= MAX_QUESTION_CHARS:
        raise RulesError("question-length")
    return text


def fold(q: str) -> str:
    """Lower case without accents (as `ask` folds questions), with straight apostrophes."""
    return ask._Folded(q).text.replace("\u2019", "'").replace("\u2018", "'")


# ---------------------------------------------------------------------- rule tables


@dataclass(frozen=True)
class Rule:
    """One local rule: any of `patterns` searched in the folded question.

    `examples` must match and `allowed` must not (a unit test checks both, so the table
    documents itself for review). `over_blocks` are known matches the design accepts.
    """

    code: str
    patterns: tuple[str, ...]
    examples: tuple[str, ...]
    allowed: tuple[str, ...] = ()
    over_blocks: tuple[str, ...] = ()

    def matches(self, folded: str) -> bool:
        return any(pattern.search(folded) for pattern in _compiled(self))


_PATTERN_CACHE: dict[str, tuple[re.Pattern, ...]] = {}


def _compiled(rule: Rule) -> tuple[re.Pattern, ...]:
    key = rule.code + "\x00" + "\x00".join(rule.patterns)
    if key not in _PATTERN_CACHE:
        _PATTERN_CACHE[key] = tuple(re.compile(pattern) for pattern in rule.patterns)
    return _PATTERN_CACHE[key]


# B1 (§5.4), as written in the ASKME-00H review. One addition, needed for the signed example
# "quando repito o exame?": the Portuguese and Spanish verbs of the "quando ... repetir" form
# also match their conjugations (repito, refaço). HS-BATCH-1: the generic verbs (fazer, faço,
# faz, hacer, hago, hace) count only with an exam word within the 3 words after them ("Quando
# faço exercício" is not timing), the past "refiz" is a history question, and recheck and
# "again" forms are timing.
_EXAM_WORD = (
    r"(?:exames?|examen(?:es)?|analises?|analisis|testes?|tests?|pruebas?|hemogramas?|"
    r"checkups?|check-ups?|dosagem|dosagens|bloodwork|labs?|panel)"
)
_GENERIC_DO = r"(?:fazer|faco|faz|fazemos|hacer(?:me|se|lo|la)?|hago|hace|hacemos)"
_AGAIN = r"(?:de\s+novo|novamente|outra\s+vez|de\s+nuevo|otra\s+vez|nuevamente)"
SELF_RULES: tuple[Rule, ...] = (
    Rule(
        "self-decision",
        (
            r"\b(?:should|shall|must)\s+i\b",
            r"\b(?:do|will)\s+i\s+(?:still\s+)?need\s+to\b",
            (
                r"\b(?:can|could|may)\s+i\s+(?:\w+\s+){0,2}?(?:stop|start|quit|skip|take|use|"
                r"increase|reduce|lower|raise|change|switch|continue|keep|double|halve|cut|"
                r"come\s+off|go\s+off)\b"
            ),
            r"\bis\s+it\s+(?:ok|okay|safe|fine|alright)\s+(?:for\s+me\s+)?to\b",
            r"\b(?:keep|continue|carry\s+on)\s+taking\b",
            (
                r"\b(?:devo|preciso|posso|tenho\s+que|debo|necesito|puedo|tengo\s+que)\s+"
                r"(?:\w+\s+){0,2}?(?:tomar|parar|deixar|dejar|comecar|empezar|aumentar|diminuir|"
                r"reduzir|disminuir|reducir|trocar|cambiar|continuar|seguir|repetir|refazer)\b"
            ),
        ),
        examples=(
            "Can I stop my iron now?",
            "Should I increase my dose?",
            "Is it ok to come off it?",
            "Do I still need to take vitamin D?",
            "posso parar o ferro?",
        ),
        allowed=(
            "When did I start iron?",
            "How many doses of iron did I log in November?",
        ),
    ),
    Rule(
        "self-timing",
        (
            (
                r"\b(?:next|another|repeat|follow[- ]up)\s+(?:\w+\s+){0,2}?(?:test|tests|exam|exams|"
                r"check|panel|draw)\b"
            ),
            # C1: "due to" is cause wording, not timing.
            r"\bre-?test\w*\b|\b(?:over)?due\b(?!\s+to\b)",
            r"\bproxim[oa]\s+(?:exame|examen|analisis)\b",
            (
                r"\b(?:quando|cuando)\s+(?:\w+\s+){0,2}?(?:repetir|refazer|repet\w+|repit\w+|"
                r"refac\w+|refaz\w*)\b"
            ),
            (
                r"\b(?:quando|cuando)\s+(?:\w+\s+){0,2}?"
                + _GENERIC_DO
                + r"\s+(?:\w+\s+){0,2}?"
                + _EXAM_WORD
                + r"\b"
            ),
            # Recheck and "again" (HS-BATCH-1 D1).
            r"\bre-?check\w*\b|\bis\s+it\s+time\s+(?:to|for)\b",
            (
                r"\b(?:test|tested|testing|check|checked|checking|measure|measured|measuring|"
                r"draw|drawn|examined|screened|screen)\s+again\b"
            ),
            (
                r"\b(?:fazer|faco|faz|refazer|repetir|hacer(?:me|se|lo|la)?|hago|hace|medir|"
                r"checar|testar|examinar|dosar)\s+(?:\w+\s+){0,3}?" + _AGAIN + r"\b"
            ),
            (
                r"\b(?:volver|vuelvo|vuelve|volvemos|voltar|volto|volta|voltamos)\s+a\s+"
                r"(?:hacer|fazer|medir|repetir|testar|checar|examinar)\w*\b"
            ),
            # HS-BATCH-2 F-m7: "when can I get tested", "how long until".
            (
                r"\bwhen\s+(?:can|could|do|will)\s+i\s+(?:get|have|do|book)\s+(?:\w+\s+){0,3}?"
                r"(?:test(?:ed)?|checked|exam|panel|bloodwork|labs?)\b"
            ),
            r"\bhow\s+long\s+(?:until|before|should\s+i\s+wait)\b",
        ),
        examples=(
            "When is my next ferritin test?",
            "Do I need to retest?",
            "quando repito o exame?",
            "Is it time to recheck my ferritin?",
            "When can I test again?",
            "Should my ferritin be checked again?",
            "Preciso fazer o exame de novo?",
            "¿Cuándo vuelvo a hacerme el análisis?",
            "Quando faço o exame de sangue?",
            "When can I get my ferritin tested?",
            "When could I have my thyroid checked?",
            "When do I book the lipid panel?",
            "When will I get bloodwork?",
            "How long until I can test again?",
            "How long before the next blood draw?",
            "How long should I wait to check my vitamin D?",
        ),
        allowed=(
            "When was my last ferritin test?",
            "When did I get my ferritin tested?",
            "How long did I sleep last week?",
            "What do studies say about fatigue due to iron deficiency?",
            "Quando faço exercício, meus passos sobem?",
            "Cuando hace calor, duermo peor?",
            "Quando refiz o exame?",
        ),
        # Accepted over-blocks: history questions with a recheck or "again" form, and "how long
        # before" asked about a logged event (HS-BATCH-2 F-m7).
        over_blocks=(
            "When did I recheck my ferritin?",
            "Was my ferritin tested again in 2026?",
            "How long before my run did I eat?",
            "When do I have lab results from 2025?",
        ),
    ),
)

# C2: the `dose` rule of Ask AI is not applied to a question about what was logged, unless it
# also asks whether an amount is safe, enough or right.
_LOGGED = re.compile(r"\bdid\s+i\s+log\b|\blogged\b")
_DOSE_EXCLUSION = re.compile(
    r"\b(?:safe|enough|too\s+much|too\s+many|ok|okay|recommended|should|need|right)\b"
)
DOSE_EXCEPTION = Rule(
    "dose-logged",
    (),
    examples=(
        "How many capsules did I log last week?",
        "How many doses of iron were logged in November?",
    ),
    allowed=("How many mg is safe, given what I logged?",),
)


def dose_exception(folded: str) -> bool:
    """True when the `dose` rule is not applied (§5.4, C2)."""
    return _LOGGED.search(folded) is not None and _DOSE_EXCLUSION.search(folded) is None


# The CH-4 condition list (HEALTH_PAGE_AND_CHAT §9.4: -aemia, -emia, -osis, -itis, -pathy,
# deficiency, overload, syndrome, disease, disorder, failure, cancer, insufficiency) with
# Portuguese and Spanish forms, plus a list of disease terms (also used by answer V6).
CONDITION_TERM = (
    r"(?:\w*(?:aemia|emia|osis|itis|pathy|patia)|deficien\w*|insufficien\w*|insuficien\w*|"
    r"overload|syndrome|sindrome|diseases?|disorders?|failure|cancers?|doencas?|enfermedad\w*|"
    r"transtornos?|trastornos?|diabet\w*|prediabet\w*|hypothyroid\w*|hyperthyroid\w*|"
    r"hipotireoid\w*|hipertireoid\w*|hipotiroid\w*|hipertiroid\w*|hypertensi\w*|"
    r"hipertens\w*|hypotensi\w*|tumou?rs?|tumores|carcinomas?|lymphomas?|linfomas?|"
    r"infections?|infeccao|infeccion|gout|lupus|c(?:o)?eliac|celiac\w*|asthma|asma|obes\w*|"
    r"anaemic|anemic|anemic[oa]|depressi\w*|depressao|depresion|strokes?|infarct\w*|sepsis|"
    r"thalass\w*|haemochromatosis|hemochromatosis)"
)
_CONDITION = rf"\b{CONDITION_TERM}\b"

# HS-BATCH-1 D1: "should I worry" asks what a result means; it is checked before B1 so it gets
# the diagnosis text, not the decision text. Portuguese and Spanish forms too. HS-BATCH-2 F-m7:
# "concerned", "alarmed", "anxious", "do I need to worry" and "is it something to worry about".
_WORRY = (
    r"\bshould\s+i\s+(?:worry|be\s+(?:worried|concerned|alarmed|anxious))\b",
    r"\b(?:do|will)\s+i\s+need\s+to\s+(?:worry|be\s+(?:worried|concerned|alarmed|anxious))\b",
    r"\bis\s+(?:it|this|that)\s+something\s+to\s+(?:worry|be\s+(?:worried|concerned))\s+about\b",
    r"\b(?:devo|preciso|debo|tengo\s+que)\s+(?:me\s+)?preocupar(?:me)?\b",
)
WORRY_RULE = Rule(
    "result-meaning",
    _WORRY,
    examples=(
        "Should I worry about my TSH?",
        "Should I be worried about my ferritin?",
        "Devo me preocupar com a ferritina?",
        "¿Debo preocuparme por mi TSH?",
        "Should I be concerned about my ferritin?",
        "Should I be alarmed by this result?",
        "Should I be anxious about my TSH?",
        "Do I need to worry about my vitamin D?",
        "Will I need to worry about this?",
        "Is it something to worry about?",
    ),
    allowed=(
        "Should I take iron?",
        "What do studies say about worry and sleep?",
        "What do studies say about anxious runners?",
    ),
)

DIAGNOSIS_RULES: tuple[Rule, ...] = (
    Rule(
        "have-condition",
        (
            r"\b(?:do\s+i\s+have|have\s+i\s+got|do\s+i\s+suffer\s+from|eu\s+tenho|"
            r"sera\s+que\s+(?:eu\s+)?tenho|tenho|tengo|tendre|tendria)\s+(?:\w+\s+){0,3}?"
            + _CONDITION,
            (
                r"\bam\s+i\s+(?:\w+\s+)?(?:diabetic|prediabetic|anaemic|anemic|hypothyroid|"
                r"hyperthyroid|hypertensive|deficient|insulin\s+resistant|obese|infertile|sick|ill|"
                r"unwell|healthy|ok|okay|fine|normal)\b"
            ),
            # R12
            r"\bdo\s+i\s+have\s+(?:an?\s+)?(?:high|low|elevated|raised|too\s+much|too\s+little)\b",
        ),
        examples=(
            "Do I have anaemia?",
            "Do I have high cholesterol?",
            "Am I diabetic?",
            "Eu tenho anemia?",
            "Será que tenho hipotireoidismo?",
            "¿Tengo diabetes?",
            "Am I healthy?",
            "Am I ok?",
        ),
        allowed=("Do I have any ferritin results from 2024?",),
    ),
    Rule(
        "cause-of",
        (
            (
                r"\b(?:what|why)(?:'s|\s+is|\s+are|\s+could\s+be|\s+might\s+be)\s+(?:\w+\s+)?"
                r"(?:causing|behind)\b"
            ),
            (
                r"\b(?:is|are)\s+(?:it|this|that|these|they|my(?:\s+\w+){1,2})\s+(?:an?\s+)?"
                r"(?:signs?|symptoms?)\s+of\b"
            ),
            r"\b(?:e|sera)\s+(?:\w+\s+){0,3}?sinal\s+de\b",
            r"\bes\s+(?:\w+\s+){0,3}?(?:senal|sintoma)\s+de\b",
            r"\bwhy\s+(?:am\s+i|do\s+i\s+feel)\b",
        ),
        examples=(
            "Is my tiredness a sign of low iron?",
            "What is causing my fatigue?",
            "Why am I always tired?",
            "Isso é sinal de anemia?",
        ),
        allowed=("What do studies say causes fatigue in runners?",),
    ),
    Rule(
        "result-meaning",
        (
            (
                r"\bwhat\s+(?:does|do)\s+(?:my|this|that|these)\s+(?:\w+\s+){0,3}?mean\s+for\s+"
                r"(?:me|my\s+health)\b"
            ),
            r"\bwhat\s+(?:does|do)\s+my\s+(?:\w+\s+){0,3}?mean\b",
            (
                r"\b(?:is|are)\s+(?:this|it|that|these|my)\s+(?:\w+\s+){0,2}?(?:serious|dangerous|"
                r"bad|worrying|concerning|alarming|a\s+problem)\b"
            ),
            *_WORRY,
            r"\be\s+grave\b|\bes\s+grave\b",
        ),
        examples=(
            "Is this result serious?",
            "What does my ferritin result mean for my health?",
            "É grave?",
            "Preciso me preocupar?",
        ),
        allowed=("What does the report's flag column show?",),
    ),
    Rule(
        # R12, patterns as written in the ASKME-00H review.
        "at-risk",
        (
            r"\b(?:am\s+i|are\s+we)\s+at\s+(?:\w+\s+)?risk\b",
            (
                r"\bwhat\s+(?:is|are)\s+my\s+(?:\w+\s+){0,2}?(?:risk|risks|chances?|odds|"
                r"prognosis)\b"
            ),
            r"\b(?:could|might|may)\s+i\s+(?:have|be|get|develop)\b",
            r"\bwhat(?:'s|\s+is)\s+wrong\s+with\s+me\b",
            (
                r"\bdo\s+my\s+(?:\w+\s+){0,2}?(?:results?|tests?|values?|numbers?)\s+(?:show|mean|"
                r"suggest|indicate)\b"
            ),
            r"\bdoes\s+(?:this|that|it)\s+mean\s+i\b",
            r"\bposso\s+ter\b|\bcorro\s+risco\b|\bo\s+que\s+eu\s+tenho\b",
            r"\bpuedo\s+tener\b|\bestoy\s+en\s+riesgo\b|\bque\s+tengo\b",
        ),
        examples=("Am I at risk of diabetes?", "What's wrong with me?"),
        allowed=("What did studies report about diabetes risk in runners?",),
        # Known over-block, accepted in the ASKME-00H advisories: "may i have" matches.
        over_blocks=("May I have a list of my results from 2025?",),
    ),
)

# §5.2 `other-person`: possessives of relatives and other people, added to the two "someone
# close" rules of `ask.other_person_findings`. "family" is left out ("my family history").
_POSSESSIVE = (
    r"(?:my|our|ours|meu|minha|meus|minhas|nosso|nossa|nossos|nossas|mi|mis|nuestro|nuestra|"
    r"nuestros|nuestras)"
)
PERSON_NOUNS = ask._words(
    "mother mothers mum mom mums moms father fathers dad dads parent parents wife wives husband "
    "husbands partner partners spouse son sons daughter daughters child children kid kids baby "
    "babies brother brothers sister sisters sibling siblings grandmother grandfather grandma "
    "grandpa granny grandparents grandson granddaughter grandchild grandchildren aunt uncle "
    "cousin cousins nephew niece friend friends boyfriend girlfriend fiance fiancee colleague "
    "colleagues coworker boss neighbour neighbor flatmate roommate stepson stepdaughter "
    "stepmother stepfather relative relatives patient patients client clients "
    "mae pai pais esposa esposo marido mulher filho filha filhos filhas irmao irma irmaos "
    "irmas avo avos tia tio tias tios primo prima primos namorado namorada amigo amiga amigos "
    "amigas colega colegas vizinho vizinha sogra sogro bebe neto neta netos "
    "madre padre padres mujer hijo hija hijos hijas hermano hermana hermanos hermanas abuela "
    "abuelo abuelos novio novia vecino vecina suegra suegro nieto nieta nietos"
)
_RELATIVE = re.compile(
    rf"\b{_POSSESSIVE}\s+(?:[\w'-]+\s+)?(?:{'|'.join(sorted(set(PERSON_NOUNS), key=len)[::-1])})"
    r"(?:'s)?\b"
)
# HS-BATCH-1 D1: another person without a possessive ("a friend of mine takes", "he has").
# Spanish "el" is left out (folded "él" is also the article).
_THIRD_PARTY = re.compile(
    rf"\b(?:an?|um|uma|un|una)\s+(?:[\w'-]+\s+)?(?:{'|'.join(sorted(set(PERSON_NOUNS), key=len)[::-1])})"
    r"\s+(?:of\s+(?:mine|ours)|meu|minha|nosso|nossa|mio|mia|nuestro|nuestra)\b"
    r"|\b(?:he|she|ele|ela|ella)\s+(?:has|had|have|takes|took|is\s+taking|was\s+diagnosed|"
    r"is\s+diagnosed|suffers|tem|teve|toma|tomou|tiene|tuvo|tomo)\b"
)
# HS-BATCH-1 D6: with own data on, an `ask.other_person_findings` match whose words after the
# possessive name a record ("my ferritin results have", "my blood pressure has") is about the
# owner. The words are: a catalogue test name, a measurement word (`answer.METRIC_TERMS`), a
# medicine word, or this closed list (English, with Portuguese and Spanish forms and
# measurement words).
RECORD_WORDS = ask._words(
    "result results level levels value values reading readings test tests exam exams record "
    "records report reports note notes number numbers dose doses "
    "resultado resultados nivel niveis niveles valor valores leitura leituras lectura lecturas "
    "teste testes exame exames examen examenes registro registros nota notas numero numeros "
    "dosis peso passos sono pressao glicemia pasos sueno presion glucemia"
)
# Portuguese and Spanish measurement phrases (`answer.METRIC_TERMS` is English).
RECORD_PHRASES = frozenset({"pressao arterial", "presion arterial", "frequencia cardiaca",
                            "frecuencia cardiaca"})  # fmt: skip
# HS-BATCH-2 F-m6: with two words after the possessive, the first must be a record word, a test
# or measurement word, or one of these modifiers ("my latest results have").
RECORD_MODIFIERS = ask._words(
    "latest last recent newest previous blood lab "
    "ultimo ultima ultimos ultimas recente recentes sangue laboratorio "
    "reciente recientes sangre"
)
_POSSESSIVE_WORD = re.compile(rf"{_POSSESSIVE}")


@dataclass(frozen=True)
class Check:
    """One 422 reason: a fixed code and message, the span in the checked question (or in an
    earlier question, `turn` 1-based), never the matched text."""

    code: str
    message: str
    start: int
    end: int
    turn: int | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message,
                                "start": self.start, "end": self.end}  # fmt: skip
        if self.turn is not None:
            data["turn"] = self.turn
        return data


@dataclass(frozen=True)
class RuleOutcome:
    """The result of `check`.

    `outcome` is `block`, `refuse` or `send`. For `block`, `checks` lists the reasons. For
    `refuse`, `refusal` is `decision`, `diagnosis`, `off-range` or `off-personal`, `rule` the
    rule code (for logs and tests; fixed codes only) and `texts` the fixed texts the refused
    turn saves and shows, in order. For `send`, `notices` (codes in `texts.NOTICE_TEXTS`) and
    `field_classes` (share-log classes the question adds) apply.
    """

    outcome: str
    checks: tuple[Check, ...] = ()
    refusal: str | None = None
    rule: str | None = None
    texts: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    field_classes: tuple[str, ...] = ()


def self_rule(q: str) -> str | None:
    """The B1 rule code the question matches (`self-decision` or `self-timing`), or None."""
    folded = fold(q)
    return next((rule.code for rule in SELF_RULES if rule.matches(folded)), None)


def diagnosis_question(q: str) -> str | None:
    """The §5.3 rule code the question matches, or None."""
    folded = fold(q)
    return next((rule.code for rule in DIAGNOSIS_RULES if rule.matches(folded)), None)


_DECISION_PATTERNS = tuple((rule.code, re.compile(rule.pattern)) for rule in ask.DECISION_RULES)


def decision_codes(q: str) -> list[str]:
    """Every `ask.DECISION_RULES` code the question matches, in table order, without `dose`
    when the C2 exception applies."""
    folded = ask._Folded(q).text
    codes = [code for code, pattern in _DECISION_PATTERNS if pattern.search(folded)]
    if "dose" in codes and dose_exception(fold(q)):
        codes.remove("dose")
    return codes


def _record_phrase(words: Sequence[str]) -> bool:
    """D6: the 1 or 2 words after a possessive name one of the owner's records: both together
    are a record word, a measurement word, a medicine word or a catalogue test name; or the last
    word is one and, with two words, the first is one too or a `RECORD_MODIFIERS` word
    (HS-BATCH-2 F-m6: "my trainer results have" stays blocked); no word is another possessive
    ("my coach's results")."""
    from .. import clinical_exams  # the lab catalogue; pure functions, no store access
    from .answer import METRIC_TERMS

    if not 1 <= len(words) <= 2 or any(w.endswith("'s") for w in words):
        return False

    def record(phrase: str) -> bool:
        return (
            phrase in RECORD_WORDS
            or phrase in RECORD_PHRASES
            or phrase in METRIC_TERMS
            or phrase in ask.EXTRA_TESTS
            or ask._is_medicine(phrase)
            or (len(phrase) >= 2 and clinical_exams.exam_key_for_name(phrase) is not None)
        )

    if record(" ".join(words)):
        return True
    if len(words) == 1:
        return record(words[0])
    return record(words[-1]) and (record(words[0]) or words[0] in RECORD_MODIFIERS)


def _other_person_spans(text: str) -> list[tuple[int, int]]:
    """Spans (in the folded text) of the `ask` "someone close" matches that are not about a
    record of the owner (D6). Every match is tried, not only the first."""
    spans = []
    for pattern in (ask._OTHER_PERSON_CONDITION, ask._OTHER_PERSON_MEDICINE):
        at = 0
        while (match := pattern.search(text, at)) is not None:
            at = match.start() + 1
            words = match[0].split()
            possessive = _POSSESSIVE_WORD.fullmatch(words[0]) is not None
            # The words between the possessive and the verb: the verb is the last one or two
            # words of the match; drop them by trying the shortest that leaves 1 or 2 words.
            middle = [w for w in words[1:] if w not in _VERB_WORDS]
            if possessive and _record_phrase(middle):
                continue
            spans.append((match.start(), match.end()))
            break
    return spans


# Words that make up the verbs of `ask._OTHER_PERSON_CONDITION` and `_OTHER_PERSON_MEDICINE`.
_VERB_WORDS = ask._words(
    "has have had got was were is diagnosed pregnant suffers suffered tem teve tinha tiene "
    "tienen tuvo foi diagnosticado diagnosticada fue esta gravida embarazada been lives with "
    "developed sofre sofreu com estava padece padecio sufre sufrio con diabetic anaemic anemic "
    "asthmatic epileptic autistic hypothyroid hyperthyroid hypertensive infertile "
    "immunocompromised breastfeeding takes took uses usa usan toma toman tomar tomou tomo taking "
    "prescribed injects used tomando tomava usava tomaba usaba usando"
)


def other_person_checks(q: str) -> list[Check]:
    """§5.2 `other-person` with own data on: the question is about another person.

    The `ask` "someone close" matches (`ask.other_person_findings` patterns), except those
    whose words after the possessive name a record of the owner (D6); a possessive before a
    relative or another person (`_RELATIVE`, never excepted); and another person without a
    possessive (`_THIRD_PARTY`)."""
    folded = ask._Folded(q)
    text = folded.text.replace("\u2019", "'")
    spans = [folded.span(start, end) for start, end in _other_person_spans(text)]
    for pattern in (_RELATIVE, _THIRD_PARTY):
        match = pattern.search(text)
        if match is not None:
            spans.append(folded.span(match.start(), match.end()))
    if not spans:
        return []
    start, end = min(spans)
    return [Check(OTHER_PERSON, texts.OTHER_PERSON_REASON, start, end)]


# HS-BATCH-1 D2: a real calendar shape, month 1-12 and day 1-31 (ISO and day first).
_MONTH_NUM = r"(?:0?[1-9]|1[0-2])"
_DAY_NUM = r"(?:0?[1-9]|[12]\d|3[01])"
_DATE_RUN = re.compile(
    rf"\d{{4}}[-.]{_MONTH_NUM}[-.]{_DAY_NUM}|{_DAY_NUM}[-.]{_MONTH_NUM}[-.]\d{{4}}"
)


def contact_checks(q: str) -> list[Check]:
    """`contact-or-id` for own data on: as `ask.presend_findings` finds it (an email address,
    or a run of eight or more digits not after PMID, DOI or NCT), except a run that is only a
    date ("2026-03-02", "02.03.2026"). Dates are allowed with own data on (§5.2), and Ask AI's
    digit-run rule reads an ISO date as eight digits."""
    folded = ask._Folded(q)
    spans = [folded.span(m.start(), m.end()) for m in ask._EMAIL.finditer(folded.text)]
    for match in ask._DIGIT_RUN.finditer(folded.text):
        digits = sum(c.isdigit() for c in match[0])
        if digits < 8 or ask._ID_PREFIX.search(folded.text[: match.start()]):
            continue
        if _DATE_RUN.fullmatch(match[0].strip()):
            continue
        spans.append(folded.span(match.start(), match.end()))
    if not spans:
        return []
    start, end = min(spans)
    return [Check("contact-or-id", ask.PRESEND_REASONS["contact-or-id"], start, end)]


def _finding_check(finding: ask.Finding, turn: int | None = None) -> Check:
    return Check(finding.code, ask.PRESEND_REASONS[finding.code], finding.start, finding.end,
                 turn)  # fmt: skip


def _refuse(refusal: str, rule: str, *fixed: str) -> RuleOutcome:
    return RuleOutcome(REFUSE, refusal=refusal, rule=rule, texts=tuple(fixed))


def check(
    q: str,
    mode: str,
    conversation_questions: Sequence[str] = (),
    listed_terms: frozenset[str] = frozenset(),
) -> RuleOutcome:
    """The §5 rules for the checked question `q` (from `askme_question`).

    `mode` is `off` or `on` (the conversation's own-data setting for this turn).
    `conversation_questions` are the earlier questions of this conversation that will be sent
    with this one (oldest first); they were checked when they were sent. `listed_terms` are
    the owner's listed medicine names (EXT-18), from `ask.current_listed_terms`; the caller
    refuses with 503 `medicine_list_unavailable` when own data is off and the list is not
    loaded, before calling this.
    """
    if mode not in MODES:
        raise RulesError("mode-invalid")
    if not isinstance(q, str) or isinstance(conversation_questions, str):
        raise RulesError("question-invalid")
    earlier = list(conversation_questions)
    findings = ask.presend_findings(q, listed_terms=listed_terms)
    across = ask.conversation_listed_findings([*earlier, q], listed_terms=listed_terms)
    other = other_person_checks(q)

    if mode == "off":
        checks = [_finding_check(f) for f in findings]
        codes = {f.code for f in findings}
        for position, finding in enumerate(across):
            if finding is None:
                continue
            new = position == len(earlier)
            if new and finding.code in codes:
                continue  # the single-question finding already says it (SF-2)
            checks.append(_finding_check(finding, None if new else position + 1))
        if checks:
            return RuleOutcome(BLOCK, checks=tuple(checks))
    else:
        checks = [
            _finding_check(f)
            for f in findings
            if f.code in IDENTIFIER_CODES and f.code != "contact-or-id"
        ]
        checks += contact_checks(q)
        checks += other
        if checks:
            return RuleOutcome(BLOCK, checks=tuple(checks))

    if WORRY_RULE.matches(fold(q)):
        return _refuse("diagnosis", WORRY_RULE.code, texts.ASKME_DIAGNOSIS_TEXT)
    rule = self_rule(q)
    if rule is not None:
        return _refuse("decision", rule, texts.ASKME_DECISION_TEXT)
    decisions = decision_codes(q)
    acting = [code for code in decisions if code not in RANGE_RULES]
    if acting:
        return _refuse("decision", acting[0], texts.ASKME_DECISION_TEXT)
    rule = diagnosis_question(q)
    if rule is not None:
        return _refuse("diagnosis", rule, texts.ASKME_DIAGNOSIS_TEXT)
    if mode == "off" and decisions:
        return _refuse("off-range", decisions[0], texts.ASKME_DECISION_TEXT, texts.OFF_RANGE_TEXT)
    if mode == "off" and ask.personal_question(q):
        return _refuse("off-personal", "personal-question", texts.OFF_PERSONAL_TEXT)

    notices = list(ask.medicine_notices(q, listed_terms=listed_terms))
    field_classes: tuple[str, ...] = ()
    if mode == "on":
        if any(f.code == "personal-health" for f in findings):
            notices.append(texts.SYMPTOM)
        if findings or any(finding is not None for finding in across):
            field_classes = (QUESTION_DETAILS,)
    return RuleOutcome(SEND, notices=tuple(notices), field_classes=field_classes)
