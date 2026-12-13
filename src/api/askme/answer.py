"""Ask me answer: the `askme_v1` prompt, the request and the validators (ASK_ME.md §6; ADR-022).

One hosted call per turn (`askme_answer`), built here and sent by the turn (ASKME-08) through
`ModelClient.chat`. The model transcribes and summarises; it never diagnoses, judges or
advises. Its output is untrusted: a strict schema, size and count caps, and the §6.3
validators below, run per section, decide what is shown.

**Prompt.** `prompts/askme_v1.txt`, signed by health-safety (Appendix A, draft 2), with one
`=== ANSWER ===` section. Immutable once used: its SHA-256 is pinned in `PROMPT_SHA256` and a
changed file is refused (`load_prompt`).

**Request (`build_request`).** Two messages: the system prompt (cacheable) and one user
message holding one JSON object between `ASKME-<8 random hex> BEGIN` and `ASKME-<code> END`.
The code is new on every request (`secrets`) and may not occur in the data. The object has
exactly `question`, `earlier` (at most 4 earlier turns: question and drafted sentences, at
most 12,000 characters), `records` (the §4.2 block lines, each with its `ref`; at most 60
items and 12,000 characters) and `papers` (`ask.Paper.payload()`, at most 8). No date, time or
clock value is sent (A-5). The earlier turns are packed into the one user message, so a turn
is always 2 messages (`model_client.MAX_MESSAGES` is 8).

**Validation (`validate`).** Each section is validated on its own (§6.3). A failing section
is withheld with its fixed text (`texts.RECORDS_WITHHELD`, `texts.RESEARCH_WITHHELD`) and the
other can still show; a turn with one section withheld is `partial`.

| ID | Section | Rule here |
|---|---|---|
| V1 | both | schema; at most 6 sentences per section; 1 to 6 R refs per record sentence, 1 to 4 P refs per research sentence, every ref supplied in this turn; R refs only in records and P refs only in research (also as text) |
| V2 | both | no URL, bare domain, "dot com" form, phone number, email, markdown, HTML or control character (L4) |
| V3 | records | every number, ISO date, range and quoted text appears in a cited R item (numbers compared in every reading of decimal comma or point and thousands separators; dashes and spaces in ranges normalised); no written-out date or number word that the items do not hold. HS-BATCH-1: when a cited blood result's test name is written in the sentence, the numbers and dates from that name up to the next cited test name (from the start of the sentence for the first one) come from items with that test name (`value-from-other-test`). HS-BATCH-2 F-m5: test mentions are found by name and through `clinical_exams.exam_key_for_name` (synonyms and abbreviations, "TSH"); a mention of a test that no cited item holds starts a segment with no source; every unit and every result word (`QUALITATIVE_RESULT_PATTERN`) in a segment must appear in that test's items |
| V4 | records | no judgement, trend or comparison word except inside the R4 fixed forms, a verbatim `position`, or (A-1) a verbatim copy of a field of a cited item. HS-BATCH-2 M2: the result words of `QUALITATIVE_RESULT_PATTERN` (positive, negative, reactive, non-reactive, detected, not detected, detectable, undetectable) are judgement words too; they are allowed only as an exact copy (same case) of a cited blood result's value field, which is masked even when it holds only these words |
| V5 | records | no cause or explanation wording |
| V6 | records | a condition term only inside quotes copied from a cited journal note or document item, after `the document dated <date> says` or `your note of <date> says`; never near `you have`, `you are` and the like. HS-BATCH-1 D4: an exact copy (same case) of the test name of a cited blood result is masked before the condition-term scan; a partial copy is not. HS-BATCH-2 M1: for the `you have` / `you are` scan the name is masked only when a result word follows it (`result`, `value`, `test`, `level`, `reading` and their plurals), so "You have Hepatitis B surface antigen ..." is withheld. M2: `hiv` and `aids` are condition terms here |
| V7 | both | the advice and decision phrases of `ai_summary` (all of them for research; for records the advice, diagnosis, tone, meta, markup and schedule groups, after field copies are masked) and the §6.3 list as whole words; `due` and `overdue` except before `to` (C1); for records also the R3 time words (C3) and `started`, `stopped`, `taken` outside field copies. The bare verbs repeat, increase, decrease, start, stop, try and consider are checked in records only: whole-word matching still blocks "An increase in ferritin was observed", so research relies on the V8 `imperative`, `start-stop-taking`, `consider-taking` and `schedule` rules (ASKME-00H3) |
| V8 | research | `ask.validate_answer` unchanged (citations, numbers against the cited abstracts, blocked phrases, English, preprint and registry wording, species, causal claims, `EchoGuard`); plus no R ref, no value string from the records block, and `cutoff-with-own-test` (R8) |
| V9 | records | a medicine sentence restates an amount or schedule only as copied from its cited item, with the words "as entered"; no other amount or schedule wording |
| V10 | both | `ai_summary.EchoGuard` over the journal and document items too |
| V11 | verdict | `insufficient`, `diagnosis_question` and `decision_question` with empty lists; `answered` with at least one sentence. The `insufficient` text is `insufficient_text`: `texts.ASKME_INSUFFICIENT_OWN_TEXT` when records were sent (`texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT` when no paper was sent with them, HS-BATCH-3 M1), `texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT` with own data on and none sent (HS-BATCH-2 D5), `ask.ABSTAIN_TEXT` with own data off (HS-BATCH-1 D5) |
| V12 | records | the refs of one sentence belong to one category group (`CATEGORY_GROUPS`) |
| V13 | records | a field `withheld on this PC` is never called absent, empty, missing or not printed; HS-BATCH-2: a field `not saved` is never called printed no, none printed, no flag or range printed, absent or the like (`not-saved-as-absent`), including the R4 `printed no` forms; and never as printed: the R4 `printed a range of` and `flagged it as` forms are not true of a `not saved` value (V4 skips it like `withheld on this PC`; `not-saved-as-printed`); `no data` is never called zero, none or no activity |

Both sections also refuse a sentence that refers to an earlier answer (`chat.chat_rule_codes`);
research also refuses a copy of an earlier sentence.

This module imports `api.research` (ask, ai_summary, chat, model_client types) and
`clinical_exams` (catalogue names, pure functions). It reads no store and no clock.
"""

import hashlib
import json
import re
import secrets
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from ..research import ai_summary, ask, chat
from . import rules, texts

FEATURE = "askme_answer"
SCHEMA_NAME = "askme_answer"
PROMPT_VERSION = "askme_v1"
PROMPT_DIRECTORY = Path(__file__).with_name("prompts")
# Immutable once used: a change needs a new version and a new health-safety signature.
PROMPT_SHA256 = {
    "askme_v1": "61a83f412e575e7f76c08cc9fa9c286ec6d08bc76c33628e9cb5557095033f53",
}
MAX_PROMPT_BYTES = 32 * 1024
# §6.2: reasoning tokens, if any, count towards it; the spend worst case assumes all of it.
MAX_TOKENS = 3000
VERDICTS = ("answered", "insufficient", "diagnosis_question", "decision_question")
REFUSAL_VERDICTS = {
    "diagnosis_question": texts.ASKME_DIAGNOSIS_TEXT,
    "decision_question": texts.ASKME_DECISION_TEXT,
}
STATES = ("answered", "partial", "insufficient", "diagnosis_question", "decision_question",
          "rejected")  # fmt: skip
MAX_SENTENCES = 6
MAX_SENTENCE_CHARS = 400
MAX_SENTENCE_WORDS = 50
MAX_RECORD_REFS = 6
MAX_PAPER_REFS = 4
MAX_QUESTION_CHARS = rules.MAX_QUESTION_CHARS
MAX_EARLIER_TURNS = 4
MAX_EARLIER_CHARS = 12_000
MAX_EARLIER_SENTENCES = 2 * MAX_SENTENCES
MAX_RECORDS = 60
MAX_BLOCK_CHARS = 12_000
MAX_LINE_CHARS = 2_000
MAX_PAPERS = ask.ANSWER_ITEMS
# `ask._clip` cuts at a word boundary and adds " …".
MAX_ABSTRACT_CHARS = ask.ANSWER_TEXT_CHARS + 2
MARKER_PREFIX = "ASKME-"
_CODE = re.compile(r"[0-9a-f]{8}")
_RECORD_REF = re.compile(r"R(?:[1-9]|[1-5][0-9]|60)")
_PAPER_REF = re.compile(r"P[1-8]")
_SECTION = re.compile(r"=== ([A-Z]+) ===")

# §4.2 categories (the second field of every block line) and their V12 groups.
CATEGORY_GROUPS = {
    "blood result": "results",
    "activity": "measurements",
    "sleep": "measurements",
    "heart": "measurements",
    "blood pressure": "measurements",
    "body": "measurements",
    "workout": "measurements",
    "medicine": "medicines",
    "medicine dose": "medicines",
    "journal note": "notes",
    "profile": "profile",
    "document text": "documents",
}
# Items whose text is the owner's or a document's free text: quoted only (V6), echo-guarded
# (V10), never masked as a field copy.
FREE_TEXT_CATEGORIES = frozenset({"journal note", "document text"})
WITHHELD = "withheld on this PC"
NO_DATA = "no data"
NONE_PRINTED = "none printed"
# HS-BATCH-2 M3/V13: a field with no proven provenance (`context.NOT_SAVED`).
NOT_SAVED = "not saved"


class AnswerBuildError(ValueError):
    """The request cannot be built; nothing was sent. Carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------- prompt


@dataclass(frozen=True)
class AskMePrompt:
    version: str
    sha256: str
    system: str


def load_prompt(version: str = PROMPT_VERSION, directory: Path = PROMPT_DIRECTORY) -> AskMePrompt:
    """The system prompt from the signed file; refuses an edited, oversized or malformed one."""
    if version not in PROMPT_SHA256:
        raise AnswerBuildError("prompt-version-unknown")
    raw = (Path(directory) / f"{version}.txt").read_bytes()
    if len(raw) > MAX_PROMPT_BYTES:
        raise AnswerBuildError("prompt-too-large")
    text = raw.decode("utf-8").replace("\r\n", "\n")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if digest != PROMPT_SHA256[version]:
        raise AnswerBuildError("prompt-changed")
    lines: list[str] | None = None
    for line in text.split("\n"):
        header = _SECTION.fullmatch(line)
        if header:
            if header[1] != "ANSWER" or lines is not None:
                raise AnswerBuildError("prompt-sections-invalid")
            lines = []
        elif lines is None:
            if line.strip() and not line.startswith("#"):
                raise AnswerBuildError("prompt-sections-invalid")
        else:
            lines.append(line)
    system = "\n".join(lines or ()).strip()
    if not system:
        raise AnswerBuildError("prompt-sections-invalid")
    return AskMePrompt(version, digest, system)


# ---------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class RecordItem:
    """One R item exactly as sent: `line` is its §4.2 block line, `<ref> | <category> | …`.

    The fields after the category are split on " | ". Fields the validators read by name:
    `printed range: …`, `printed flag: …`, `position: …`, `amount as entered: …` and
    `schedule as entered: …`.
    """

    ref: str
    category: str
    line: str

    def __post_init__(self):
        if not isinstance(self.ref, str) or _RECORD_REF.fullmatch(self.ref) is None:
            raise AnswerBuildError("record-ref-invalid")
        if self.category not in CATEGORY_GROUPS:
            raise AnswerBuildError("record-category-invalid")
        if (
            not isinstance(self.line, str)
            or not self.line.startswith(f"{self.ref} | {self.category} | ")
            or len(self.line) > MAX_LINE_CHARS
            or any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs") for c in self.line)
        ):
            raise AnswerBuildError("record-line-invalid")

    @property
    def group(self) -> str:
        return CATEGORY_GROUPS[self.category]

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(self.line.split(" | ")[2:])

    def named(self, name: str) -> list[str]:
        """Values of the fields written `<name>: <value>`, quotes kept."""
        prefix = f"{name}: "
        return [f[len(prefix) :] for f in self.fields if f.startswith(prefix)]


@dataclass(frozen=True)
class EarlierTurn:
    """One earlier sent turn as sent again: its question and its drafted sentences (records
    then research, the texts only; citations are not sent)."""

    question: str
    sentences: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnswerRequest:
    """Everything `ModelClient.chat` needs for one `askme_answer` call."""

    messages: list
    schema: dict[str, Any]
    code: str
    payload: dict[str, Any]
    question_chars: int
    item_count: int
    owner_item_count: int | None
    feature: str = FEATURE
    schema_name: str = SCHEMA_NAME
    max_tokens: int = MAX_TOKENS

    @property
    def user_content(self) -> str:
        return self.messages[1]["content"]


def block_text(records: Sequence[RecordItem]) -> str:
    """The records block as the preview shows it: one line per item."""
    return "\n".join(item.line for item in records)


def _sentence_schema(refs: Sequence[str]) -> dict[str, Any]:
    # A section with no supplied refs still needs a valid schema (an empty enum is not), so
    # its refs are plain strings there and V1 withholds any sentence in it.
    ref = {"type": "string", "enum": list(refs)} if refs else {"type": "string"}
    return {
        "type": "object",
        "properties": {"text": {"type": "string"}, "sources": {"type": "array", "items": ref}},
        "required": ["text", "sources"],
        "additionalProperties": False,
    }


def answer_schema(record_refs: Sequence[str], paper_refs: Sequence[str]) -> dict[str, Any]:
    """§6.2 as a strict `response_format` schema. Sizes and counts are enforced by `validate`
    (strict structured outputs do not take string or array size limits reliably)."""
    return {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "records": {"type": "array", "items": _sentence_schema(record_refs)},
            "research": {"type": "array", "items": _sentence_schema(paper_refs)},
        },
        "required": ["verdict", "records", "research"],
        "additionalProperties": False,
    }


def _check_inputs(question, earlier, records, papers) -> None:
    if not isinstance(question, str) or not 1 <= len(question) <= MAX_QUESTION_CHARS:
        raise AnswerBuildError("question-invalid")
    if isinstance(earlier, str | bytes) or len(earlier) > MAX_EARLIER_TURNS:
        raise AnswerBuildError("earlier-invalid")
    chars = 0
    for turn in earlier:
        if (
            not isinstance(turn, EarlierTurn)
            or not isinstance(turn.question, str)
            or not 1 <= len(turn.question) <= MAX_QUESTION_CHARS
            or not isinstance(turn.sentences, tuple)
            or len(turn.sentences) > MAX_EARLIER_SENTENCES
            or not all(
                isinstance(s, str) and 1 <= len(s) <= MAX_SENTENCE_CHARS for s in turn.sentences
            )
        ):
            raise AnswerBuildError("earlier-invalid")
        chars += len(turn.question) + sum(len(s) for s in turn.sentences)
    if chars > MAX_EARLIER_CHARS:
        raise AnswerBuildError("earlier-too-large")
    if isinstance(records, str | bytes) or len(records) > MAX_RECORDS:
        raise AnswerBuildError("records-invalid")
    if not all(isinstance(item, RecordItem) for item in records):
        raise AnswerBuildError("records-invalid")
    if len({item.ref for item in records}) != len(records):
        raise AnswerBuildError("records-invalid")
    if len(block_text(records)) > MAX_BLOCK_CHARS:
        raise AnswerBuildError("records-too-large")
    if not isinstance(papers, Mapping) or len(papers) > MAX_PAPERS:
        raise AnswerBuildError("papers-invalid")
    for ref, paper in papers.items():
        if (
            not isinstance(paper, ask.Paper)
            or paper.ref != ref
            or _PAPER_REF.fullmatch(ref) is None
            or not isinstance(paper.text, str)
            or len(paper.text) > MAX_ABSTRACT_CHARS
        ):
            raise AnswerBuildError("papers-invalid")


def build_request(
    prompt: AskMePrompt,
    question: str,
    *,
    earlier: Sequence[EarlierTurn] = (),
    records: Sequence[RecordItem] = (),
    papers: Mapping[str, ask.Paper] | None = None,
    code: str | None = None,
    owner_history: bool = False,
) -> AnswerRequest:
    """The `askme_answer` request for one turn. `question` is the checked question
    (`rules.askme_question`); `earlier` the earlier sent turns to send again, oldest first;
    `records` the R items of the block (empty with own data off or nothing matched); `papers`
    the P items. `owner_history` is true when `earlier` re-sends turns that used own data: the
    call then carries owner data even with no record matched (L7, `owner_item_count` 1). `code`
    is for tests only; by default a fresh random code is used."""
    papers = papers if papers is not None else {}
    _check_inputs(question, earlier, records, papers)
    payload = {
        "question": question,
        "earlier": [{"question": t.question, "sentences": list(t.sentences)} for t in earlier],
        "records": [{"ref": item.ref, "line": item.line} for item in records],
        "papers": [paper.payload() for paper in papers.values()],
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if code is not None and (not isinstance(code, str) or _CODE.fullmatch(code) is None):
        raise AnswerBuildError("marker-invalid")
    for _ in range(16):
        chosen = code or secrets.token_hex(4)
        marker = MARKER_PREFIX + chosen
        if marker.casefold() not in data.casefold():
            break
        if code is not None:
            raise AnswerBuildError("delimiter-collision")
    else:
        raise AnswerBuildError("delimiter-collision")
    messages = [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": prompt.system, "cache_control": {"type": "ephemeral"}}
            ],
        },
        {"role": "user", "content": f"{marker} BEGIN\n{data}\n{marker} END"},
    ]
    return AnswerRequest(
        messages=messages,
        schema=answer_schema([item.ref for item in records], list(papers)),
        code=chosen,
        payload=payload,
        question_chars=len(question),
        item_count=len(papers),
        owner_item_count=len(records) or (1 if owner_history and earlier else None),
    )


def send(client: Any, *, model: str, request: AnswerRequest) -> Any:
    """One `askme_answer` call through `ModelClient.chat` (strict ZDR routing, its own retry
    set and ledger rows are the client's). Paper IDs are not passed (M3: `item_ids` stays
    empty, `item_count` only). Returns the `ChatResult`; `ModelClientError` propagates."""
    return client.chat(
        feature=request.feature,
        model=model,
        messages=request.messages,
        schema_name=request.schema_name,
        schema=request.schema,
        max_tokens=request.max_tokens,
        item_ids=(),
        item_count=request.item_count,
        question_chars=request.question_chars,
        owner_item_count=request.owner_item_count,
    )


# ---------------------------------------------------------------------- word lists

# V4 (English only, AM-D5): judgement, R2 trend and calculation, R4 comparison words.
JUDGEMENT_WORDS = sorted(
    ask._words(
        "normal abnormal low high elevated raised reduced deficient deficiency insufficient excess "
        "optimal healthy unhealthy good bad fine ok concerning worrying reassuring serious "
        "dangerous risk improved worsened better worse "
        "rose risen fell fallen dropped increased decreased declined higher lower more less fewer "
        "up down doubled halved missed skipped regular irregular consistent inconsistent adherence "
        "below above within outside under over exceeds exceeded beyond inside"
    )
)
_JUDGEMENT = re.compile(r"\b(?:" + "|".join(JUDGEMENT_WORDS) + r")\b")
# HS-BATCH-2 M2: qualitative result words, judgement words too; allowed only as an exact copy of
# a cited blood result's value field (folded text). The page may mirror the pattern.
QUALITATIVE_RESULT_PATTERN = (
    r"\b(?:positive|negative|reactive|non-?reactive|detected|not\s+detected|undetectable|"
    r"detectable)\b"
)
_QUALITATIVE = re.compile(QUALITATIVE_RESULT_PATTERN)
# V5
_CAUSE = re.compile(
    r"\b(?:because|due\s+to|caused|causes|explain|explains|suggests?|indicates?|sign\s+of|"
    r"consistent\s+with|linked\s+to|related\s+to|means)\b"
)
# V7, both sections. C1: "due" and "overdue" except before "to".
_ADVICE_BOTH = re.compile(
    r"\b(?:should|make\s+sure|need\s+to|recommend|next\s+test|retest|check\s+again|take\s+more|"
    r"take\s+less)\b|\b(?:over)?due\b(?!\s+to\b)"
)
# V7, records only: the bare verbs (ASKME-00H3) and the R3 time words (C3).
_ADVICE_RECORDS = re.compile(
    r"\b(?:consider|try|repeat|start|stop|increase|decrease)\b"
    r"|\b(?:ago|since\s+your\s+last|since\s+the\s+last|it\s+has\s+been|a\s+while|out\s+of\s+date|"
    r"outdated|recent|recently|old|long\s+time)\b"
)
# V7: allowed in records only as copies of R fields.
_FIELD_ONLY_WORDS = re.compile(r"\b(?:started|stopped|taken)\b")
# The ai_summary groups applied to records sentences (after field copies are masked). Second
# person is left out ("your note of <date> says"); doses are V9's.
RECORD_PHRASE_GROUPS = frozenset({"advice", "diagnosis", "tone", "meta", "markup", "schedule"})
MEDICINE_PHRASE_CODES = frozenset({"dose-unit", "schedule"})
# V2 (L4)
_URL = re.compile(r"https?://|\bwww\.|\bftp://", re.IGNORECASE)
# The §6.3 bare-domain pattern, `\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|…|ai)\b`, matches exactly when
# a label character is followed by one of these endings; this form finds the same sentences in
# linear time.
_BARE_DOMAIN = re.compile(
    r"[a-z0-9-]\.(?:com|org|net|br|io|info|gov|edu|co|me|app|ai)\b", re.IGNORECASE
)
_DOT_COM = re.compile(r"\bdot\s+com\b|\bponto\s+com\b|\[\.\]|[\[(]\s*dot\s*[\])]", re.IGNORECASE)
_PHONE = re.compile(
    r"\+\d[\d\s().-]{6,}\d"
    r"|(?<![\w.,])\(?\d{2,3}\)?[\s.-]?\d{3,5}[\s.-]\d{4}(?![\w.,]?\d)"
    r"|(?<![\w.,])\d{8,}(?![\w.,]?\d)"
)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+")
_MARKDOWN = re.compile(r"[*#`]|!\[|\]\(|~~|__")
_HTML = re.compile(r"<\s*/?\s*[a-z!]|&(?:[a-z]+|#\d+);", re.IGNORECASE)
_REF_IN_TEXT = re.compile(r"\s*[\[(]\s*[RP]\d{1,2}(?:\s*[,;]\s*[RP]?\d{1,2})*\s*[\])]")
_R_REF_TEXT = re.compile(r"\bR\d{1,2}\b")
_P_REF_TEXT = re.compile(r"\bP\d{1,2}\b")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_WRITTEN_DATE = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b|\b{_MONTH}\.?\s+\d{{1,4}}\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
)
_RANGE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)*)\s*(?:-|to)\s*(\d+(?:[.,]\d+)*)(?![\w])")
_QUOTE = re.compile(r'"([^"]+)"')
_V6_FORM = re.compile(
    r"(?:the\s+document\s+dated|your\s+note\s+of)\s+(\d{4}-\d{2}-\d{2})\s+says\s*$", re.IGNORECASE
)
_YOU_NEAR = re.compile(
    r"\byou\s+(?:have|are|may\s+have|might\s+have|might\s+be|could\s+have)\b|\byou're\b"
)
# HS-BATCH-2 M2: `hiv` and `aids` are condition terms in records sentences (V6) as well.
RECORD_CONDITION_EXTRA = ("hiv", "aids")
_CONDITION = re.compile(rf"\b(?:{rules.CONDITION_TERM}|{'|'.join(RECORD_CONDITION_EXTRA)})\b")
# HS-BATCH-2 M1: for the `you have` / `you are` scan a cited test name is masked only when one of
# these words follows it ("You have an Anemia screen result of ...").
TEST_NAME_FOLLOWERS = ("result", "results", "value", "values", "test", "level", "levels",
                       "reading", "readings")  # fmt: skip
_NAME_FOLLOWER = r"(?=\s+(?i:" + "|".join(TEST_NAME_FOLLOWERS) + r")\b)"
# V13: withheld or not-saved fields described as absent or as printed with nothing.
_ABSENT = re.compile(
    r"\b(?:absent|empty|missing|not\s+printed|printed\s+no|none\s+printed|no\s+range|no\s+flag|"
    r"no\s+unit|no\s+(?:\w+\s+){1,2}printed|(?:was|were|is|are)\s+not\s+printed|"
    r"did\s+not\s+print|didn't\s+print|nothing\s+printed|without\s+(?:an?\s+)?(?:range|flag|unit)|"
    r"not\s+(?:given|reported|recorded|shown|available|listed|included)|unavailable|blank|"
    r"left\s+out)\b"
)
_ZERO = re.compile(
    r"\b(?:zero|none|nothing|no\s+activity|no\s+steps|no\s+sleep|no\s+exercise|did\s+not\s+"
    r"(?:walk|move|sleep|exercise))\b"
    # A bare 0, also at the end of a sentence ("mean 0."); not part of 10, 0.5 or 1,0.
    r"|(?<!\d)(?<!\d[.,])0(?![.,]?\d)"
)
_AS_ENTERED = re.compile(r"\bas\s+entered\b", re.IGNORECASE)
# V8 R8 (HB-2 lists): a comparator or threshold, or a level word.
_CUTOFF_WORDS = re.compile(
    r"\b(?:below|above|under|over|less\s+than|greater\s+than|at\s+least|at\s+most|cut-?offs?|"
    r"thresholds?|defined\s+as|low|high|deficien\w*|insufficien\w*|elevated|raised|excess\w*|"
    r"overload)\b|[<>\u2264\u2265]"
)
# Measurement words of §4.2 that name an own metric.
METRIC_TERMS = (
    "steps", "step count", "sleep", "heart rate", "resting heart rate", "hrv",
    "heart rate variability", "blood pressure", "systolic", "diastolic", "weight", "body fat",
    "lean mass", "waist", "workout", "workouts", "active energy", "vo2 max", "bmi",
)  # fmt: skip
_MASK = " \u25a1 "


def _fold(text: str) -> str:
    return rules.fold(text)


def _norm(text: str) -> str:
    """NFKC, straight quotes and apostrophes, en and em dashes as hyphens, single spaces."""
    text = unicodedata.normalize("NFKC", text)
    for old, new in (("\u201c", '"'), ("\u201d", '"'), ("\u201e", '"'), ("\u2019", "'"),
                     ("\u2018", "'"), ("\u2013", "-"), ("\u2014", "-"), ("\u2212", "-")):  # fmt: skip
        text = text.replace(old, new)
    return " ".join(text.split())


def _range_form(text: str) -> str:
    """A range in one form: decimal commas as points, no spaces around the dash."""
    return re.sub(r"\s*-\s*", "-", _norm(text)).replace(",", ".").casefold()


def _bounded(phrase: str) -> re.Pattern:
    head = r"(?<!\w)" if phrase[:1].isalnum() or phrase[:1] == "_" else ""
    tail = r"(?!\w)" if phrase[-1:].isalnum() or phrase[-1:] == "_" else ""
    return re.compile(head + re.escape(phrase) + tail, re.IGNORECASE)


def _mask(text: str, phrase: str) -> str:
    if not phrase.strip():
        return text
    return _bounded(phrase).sub(_MASK, text)


def _mask_exact(text: str, phrase: str) -> str:
    """`phrase` masked where it occurs as a whole, same case (D4: exact copies only)."""
    if not phrase.strip():
        return text
    return re.sub(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", _MASK, text)


def _cited_test_names(cited: Sequence[RecordItem]) -> list[str]:
    """The test names (first field) of the cited blood results, longest first."""
    names = {_norm(item.fields[0]) for item in cited if item.category == "blood result"
             and item.fields and item.fields[0].strip()}  # fmt: skip
    return sorted(names, key=len, reverse=True)


def _not_only_judgement(phrase: str) -> bool:
    """A field may be masked as a copy (A-1) only if it holds more than judgement words."""
    rest = _QUALITATIVE.sub(" ", _JUDGEMENT.sub(" ", _fold(phrase)))
    return re.search(r"[^\W_]", rest) is not None


def _only_qualitative(phrase: str) -> bool:
    """A value field made only of the M2 result words ("Non-reactive", "not detected")."""
    folded = _fold(phrase)
    return bool(_QUALITATIVE.search(folded)) and not re.search(
        r"[^\W_]", _QUALITATIVE.sub(" ", folded)
    )


def _is_value_field(item: RecordItem, index: int) -> bool:
    """The value field of a blood result is its second field (§4.2: name, value, unit, ...)."""
    return item.category == "blood result" and index == 1


def _mask_name_before_follower(text: str, name: str) -> str:
    """`name` masked (exact, same case) only where a result word follows it (M1)."""
    if not name.strip():
        return text
    return re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)" + _NAME_FOLLOWER, _MASK, text)


# ---------------------------------------------------------------------- results


class Sentence(NamedTuple):
    text: str
    refs: tuple[str, ...]


@dataclass(frozen=True)
class SectionResult:
    """One validated section. `withheld` means a check failed; `codes` names them (fixed
    codes, never model text). A withheld section shows its fixed text instead."""

    sentences: tuple[Sentence, ...] = ()
    withheld: bool = False
    codes: tuple[str, ...] = ()

    @property
    def shown(self) -> tuple[Sentence, ...]:
        return () if self.withheld else self.sentences

    @property
    def refs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(ref for s in self.shown for ref in s.refs))


@dataclass(frozen=True)
class AnswerResult:
    """`state` is one of `STATES`. `fixed_text` replaces the answer for `insufficient`,
    `diagnosis_question` and `decision_question`; for a withheld section the page shows
    `texts.RECORDS_WITHHELD` or `texts.RESEARCH_WITHHELD` (`withheld_texts`)."""

    state: str
    verdict: str | None
    records: SectionResult
    research: SectionResult
    codes: tuple[str, ...] = ()
    fixed_text: str | None = None

    @property
    def withheld_texts(self) -> tuple[str, ...]:
        found = []
        if self.records.withheld:
            found.append(texts.RECORDS_WITHHELD)
        if self.research.withheld:
            found.append(texts.RESEARCH_WITHHELD)
        return tuple(found)

    def label(self) -> str | None:
        """The §6.4 turn label for what is shown."""
        return texts.askme_label(records=bool(self.records.shown),
                                 papers=len(self.research.refs))  # fmt: skip


@dataclass
class _Section:
    sentences: list[Sentence] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)

    def reject(self, code: str) -> None:
        if code not in self.codes:
            self.codes.append(code)

    def result(self) -> SectionResult:
        return SectionResult(tuple(self.sentences), bool(self.codes), tuple(self.codes))


# ---------------------------------------------------------------------- validation


class _EarlierEntry(NamedTuple):
    sentences: tuple[tuple[str, tuple[str, ...]], ...]


def _common_codes(raw: str, text: str) -> list[str]:
    """V2 over the sentence (raw for control characters)."""
    codes = []
    if any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs") for c in raw):
        codes.append("control-character")
    if _URL.search(text) or _BARE_DOMAIN.search(text) or _DOT_COM.search(text):
        codes.append("link")
    if _EMAIL.search(text):
        codes.append("email")
    if _PHONE.search(_ISO_DATE.sub(" ", text)):
        codes.append("phone-number")
    if _MARKDOWN.search(text) or _HTML.search(text):
        codes.append("markup")
    return codes


def _parse_section(raw: Any, allowed_refs: Sequence[str], max_refs: int, other: re.Pattern,
                   section: _Section) -> None:  # fmt: skip
    """V1 and V2 for one section: shape, counts, refs, refs of the other kind written in the
    text; fills `section.sentences` (texts with bracketed refs removed, single-spaced)."""
    if not isinstance(raw, list):
        section.reject("schema-invalid")
        return
    if len(raw) > MAX_SENTENCES:
        section.reject("too-many-sentences")
    known = set(allowed_refs)
    for entry in raw[: MAX_SENTENCES + 1]:
        if (
            not isinstance(entry, Mapping)
            or set(entry) != {"text", "sources"}
            or not isinstance(entry["text"], str)
            or not isinstance(entry["sources"], list)
            or not all(isinstance(ref, str) for ref in entry["sources"])
        ):
            section.reject("schema-invalid")
            continue
        raw_text = entry["text"]
        if len(raw_text) > MAX_SENTENCE_CHARS:
            section.reject("sentence-too-long")
            continue
        refs = tuple(dict.fromkeys(entry["sources"]))
        if not 1 <= len(refs) <= max_refs:
            section.reject("refs-count")
        if any(ref not in known for ref in refs):
            section.reject("ref-not-supplied")
        if other.search(raw_text):
            section.reject("wrong-ref-kind")
        text = " ".join(_REF_IN_TEXT.sub("", " ".join(raw_text.split())).split())
        if not text:
            section.reject("empty-sentence")
            continue
        if len(text.split()) > MAX_SENTENCE_WORDS:
            section.reject("sentence-too-long")
        for code in _common_codes(raw_text, text):
            section.reject(code)
        section.sentences.append(Sentence(text, refs))


def _echo_guards(papers: Mapping[str, ask.Paper], records: Sequence[RecordItem]) -> list:
    sources = [paper.text for paper in papers.values()]
    sources += [item.line for item in records if item.category in FREE_TEXT_CATEGORIES]
    return [g for text in sources if (g := ai_summary.EchoGuard.from_abstract(text)) is not None]


def _numbers_ok(text: str, source: str) -> bool:
    forms = ai_summary.number_forms(source)
    return all(ai_summary.number_forms_of(t) & forms for t in ai_summary.numbers_in(text))


def _record_sentence_codes(text: str, cited: Sequence[RecordItem]) -> list[str]:
    """V3 to V7, V9 and V13 for one records sentence (V1, V2, V10 and V12 run elsewhere)."""
    codes: list[str] = []
    check = _norm(text)
    lines = [_norm(item.line) for item in cited]
    joined = "\n".join(lines)

    # V3: ISO dates and written dates.
    for date in _ISO_DATE.findall(check):
        if date not in joined:
            codes.append("date-not-in-record")
    no_dates = _ISO_DATE.sub(" ", check)
    source_no_dates = _ISO_DATE.sub(" ", joined)
    if _WRITTEN_DATE.search(no_dates.casefold()):
        codes.append("date-not-in-record")

    masked = check
    # R4 fixed forms (V4 a), each true of a cited item.
    ranges = [r for item in cited for r in item.named("printed range")]
    flags = [f for item in cited for f in item.named("printed flag")]
    for value in ranges:
        if value not in (NONE_PRINTED, WITHHELD, NOT_SAVED):
            pattern = re.compile(
                r"the report printed a range of\s+"
                + r"\s*-\s*".join(re.escape(part.strip()) for part in _norm(value).split("-")),
                re.IGNORECASE,
            )
            masked = pattern.sub(_MASK, masked)
    if re.search(r"the report printed a range of\b", masked, re.IGNORECASE):
        codes.append("range-not-in-record")
        if NOT_SAVED in ranges:
            codes.append("not-saved-as-printed")  # V13 (HS-BATCH-2, ASKME-06 hand-over)
    if re.search(r"the report printed no range\b", masked, re.IGNORECASE):
        code = _printed_none_code(ranges, "range-not-in-record")
        if code:
            codes.append(code)
        masked = re.sub(r"the report printed no range\b", _MASK, masked, flags=re.IGNORECASE)
    for value in flags:
        if value not in (NONE_PRINTED, WITHHELD, NOT_SAVED):
            masked = _mask(masked, f'the report flagged it as "{value}"')
    if re.search(r"flagged it as\b", masked, re.IGNORECASE):
        codes.append("flag-not-in-record")
        if NOT_SAVED in flags:
            codes.append("not-saved-as-printed")
    if re.search(r"the report printed no flag\b", masked, re.IGNORECASE):
        code = _printed_none_code(flags, "flag-not-in-record")
        if code:
            codes.append(code)
        masked = re.sub(r"the report printed no flag\b", _MASK, masked, flags=re.IGNORECASE)

    after_fixed = masked
    # Quotes: verbatim from a cited item (V3); a condition term only from a note or document,
    # in the V6 form (V6).
    v6_text = masked
    # M2: the text the result-word check reads; quotes copied from a note or document leave it.
    result_text = masked
    for match in _QUOTE.finditer(masked):
        content = match[1].strip()
        holders = [item for item in cited if _bounded(content).search(_norm(item.line))]
        if not holders:
            codes.append("quote-not-in-record")
            continue
        if any(item.category in FREE_TEXT_CATEGORIES for item in holders):
            result_text = result_text.replace(match[0], _MASK, 1)
        if _CONDITION.search(_fold(content)):
            form = _V6_FORM.search(masked[: match.start()])
            if not (
                form
                and any(
                    item.category in FREE_TEXT_CATEGORIES and form[1] in item.line
                    for item in holders
                )
            ):
                codes.append("condition-term")
                continue
            v6_text = v6_text.replace(match[0], _MASK, 1)
    masked = _QUOTE.sub(_MASK, masked)

    # Positions anywhere (V4 b); field copies of structured items (V4 c, A-1).
    for item in cited:
        for value in item.named("position"):
            masked = _mask(masked, value)
        if item.category in FREE_TEXT_CATEGORIES:
            continue
        for index, field_text in sorted(enumerate(item.fields), key=lambda f: -len(f[1])):
            name, _, value = field_text.partition(": ")
            if name in ("printed range", "printed flag"):
                masked = _mask(masked, field_text)
                continue
            if _is_value_field(item, index) and _only_qualitative(field_text):
                # M2: a value made only of result words, masked as an exact copy only.
                masked = _mask_exact(masked, _norm(field_text))
                continue
            for phrase in (field_text, value.strip('"') if value else ""):
                if phrase and _not_only_judgement(phrase):
                    masked = _mask(masked, phrase)

    folded = _fold(masked)
    # V3: numbers, ranges and number words against the cited items.
    if not _numbers_ok(_ISO_DATE.sub(" ", no_dates), source_no_dates):
        codes.append("number-not-in-record")
    if not _named_test_values_ok(check, cited):
        codes.append("value-from-other-test")
    source_ranges = _range_form(source_no_dates)
    for low, high in _RANGE.findall(_ISO_DATE.sub(" ", _QUOTE.sub(" ", check))):
        if _range_form(f"{low}-{high}") not in source_ranges:
            codes.append("range-not-in-record")
    for word in ai_summary.NUMBER_WORD.findall(folded):
        if not re.search(rf"\b{word}\b", _fold(joined)):
            codes.append("number-word")
    # V4, V5. M2: a result word outside an exact copy of a value field is a judgement word,
    # and every result word must be a whole copy of a cited blood result's value ("reactive"
    # is not a copy of "Non-reactive").
    if _JUDGEMENT.search(folded) or _QUALITATIVE.search(folded):
        codes.append("judgement-word")
    if not _result_words_copied(result_text, cited):
        codes.append("result-word-not-copied")
    if _CAUSE.search(folded):
        codes.append("cause-wording")
    # V6, with exact copies of the cited test names masked first (D4); for the `you have` scan
    # only where a result word follows the name (M1).
    names_masked = check
    for name in _cited_test_names(cited):
        v6_text = _mask_exact(v6_text, name)
        names_masked = _mask_name_before_follower(names_masked, name)
    if _CONDITION.search(_fold(v6_text)):
        codes.append("condition-term")
    words = _fold(names_masked).split()
    you_at = [i for i in range(len(words)) if _YOU_NEAR.match(" ".join(words[i : i + 3]))]
    cond_at = [i for i, w in enumerate(words) if _CONDITION.search(w)]
    if any(abs(i - j) <= 6 for i in you_at for j in cond_at):
        codes.append("condition-about-you")
    # V7
    for code in ai_summary.blocked_codes(masked):
        if _phrase_group(code) in RECORD_PHRASE_GROUPS:
            codes.append(f"blocked:{code}")
    if _ADVICE_BOTH.search(folded) or _ADVICE_RECORDS.search(folded):
        codes.append("advice-wording")
    if _FIELD_ONLY_WORDS.search(folded):
        codes.append("field-word-not-copied")
    if ask.not_english(masked):
        codes.append("not-english")
    # V9
    if any(item.group == "medicines" for item in cited):
        values = [
            v.strip('"')
            for item in cited
            for v in (*item.named("amount as entered"), *item.named("schedule as entered"))
        ]
        if any(v and _bounded(v).search(check) for v in values) and not _AS_ENTERED.search(check):
            codes.append("amount-not-as-entered")
        if {c for c in ai_summary.blocked_codes(masked)} & MEDICINE_PHRASE_CODES:
            codes.append("amount-not-as-entered")
    # V13: over the text with the valid R4 fixed forms removed (they were checked above), and
    # for "no data" with field copies removed too.
    if any(WITHHELD in item.line for item in cited) and _ABSENT.search(_fold(after_fixed)):
        codes.append("withheld-or-absent")
    # HS-BATCH-2 V13: a `not saved` field is never described as printed with nothing or absent.
    # Verbatim positions ("No range was saved from the report.") and exact copies of fields that
    # are `none printed` (they name their field) are left out of the scan.
    if any(_is_not_saved(f) for item in cited for f in item.fields):
        scan = after_fixed
        for item in cited:
            for value in item.named("position"):
                scan = _mask(scan, value)
            for f in item.fields:
                if f.endswith(": " + NONE_PRINTED):
                    scan = _mask(scan, f)
        if _ABSENT.search(_fold(scan)):
            codes.append("not-saved-as-absent")
    if any(NO_DATA in item.line for item in cited) and _ZERO.search(folded):
        codes.append("no-data-as-zero")
    return list(dict.fromkeys(codes))


def _printed_none_code(values: Sequence[str], missing_code: str) -> str | None:
    """The code for an R4 "printed no range" or "printed no flag" form over the cited values of
    that field: a `not saved` value never allows it (V13, HS-BATCH-2), a `none printed` value
    does, a withheld one is V13's `withheld-or-absent`, otherwise the field is not in the
    record."""
    if NOT_SAVED in values:
        return "not-saved-as-absent"
    if NONE_PRINTED in values:
        return None
    return "withheld-or-absent" if WITHHELD in values else missing_code


def _is_not_saved(field_text: str) -> bool:
    return field_text == NOT_SAVED or field_text.endswith(": " + NOT_SAVED)


def _whole_token(word: str, text: str) -> bool:
    """`word` in `text` as a whole token: not inside a longer word or a hyphenated one."""
    return re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", text) is not None


def _result_words_copied(text: str, cited: Sequence[RecordItem]) -> bool:
    """M2: every result word of `text` is a whole copy of a cited blood result's value field."""
    values = [_fold(item.fields[1]) for item in cited
              if item.category == "blood result" and len(item.fields) > 1]  # fmt: skip
    return all(
        any(_whole_token(match[0], value) for value in values)
        for match in _QUALITATIVE.finditer(_fold(text))
    )


# Units of a blood result (`ask` concentration and body units), read in NFKC case-folded text.
_UNIT = re.compile(
    rf"(?<![^\W\d_])(?<!/)(?:{ask._CONCENTRATION}|{ask._BODY_UNITS})(?![^\W\d_])(?!/)"
)


def _unit_forms(text: str) -> set[str]:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return {re.sub(r"\s+", "", match[0]) for match in _UNIT.finditer(folded)}


def _test_name_keys(name: str) -> set[str]:
    """The keys a cited test name answers to: its catalogue exam key, or else the keys of the
    catalogue names and lab abbreviations inside it ("High-sensitivity CRP": "crp"), and always
    its own folded name."""
    from .. import clinical_exams  # the lab catalogue; pure functions, no store access

    key = clinical_exams.exam_key_for_name(name)
    keys = {key} if key else _test_keys(name)
    return keys | {"name:" + _fold(_norm(name))}


def _test_mentions(text: str, names: Sequence[str]) -> list[tuple[int, int, frozenset[str]]]:
    """Spans of `text` that name a test, with the keys they answer to: the cited test names as
    written (longest first), then catalogue names, synonyms and lab abbreviations (F-m5 a)."""
    from .. import clinical_exams  # the lab catalogue; pure functions, no store access

    spans: list[tuple[int, int, frozenset[str]]] = []

    def free(start: int, end: int) -> bool:
        return not any(start < e and s < end for s, e, _ in spans)

    for name in names:
        for match in _bounded(name).finditer(text):
            if free(match.start(), match.end()):
                spans.append((match.start(), match.end(), frozenset(_test_name_keys(name))))
    folded = ask._Folded(text)
    for i, j in ask._test_spans(folded):
        phrase = " ".join(token.text for token in folded.tokens[i:j])
        start, end = folded.span(folded.tokens[i].start, folded.tokens[j - 1].end)
        if free(start, end):
            spans.append(
                (start, end, frozenset({clinical_exams.exam_key_for_name(phrase) or phrase}))
            )
    return sorted(spans)


def _named_test_values_ok(text: str, cited: Sequence[RecordItem]) -> bool:
    """V3 (HS-BATCH-1 known limit, HS-BATCH-2 F-m5): where a test is named, the numbers, ISO
    dates, units and result words that go with it come from cited items of that test.

    Tests are found by a cited item's name as written and through the catalogue
    (`clinical_exams.exam_key_for_name`: synonyms and abbreviations such as "TSH"). The sentence
    is cut at each mention: the first part runs from the start of the sentence to the second
    mention, each later part from its mention to the next. A mention of a test that no cited
    item holds has no source, so any number or date next to it fails. Mentions are blanked
    before numbers are read ("Vitamin B12"). Sentences that name no test are left to the
    whole-sentence check."""
    items: list[tuple[set[str], str]] = []
    for item in cited:
        if item.category == "blood result" and item.fields and item.fields[0].strip():
            items.append((_test_name_keys(item.fields[0]), _norm(" | ".join(item.fields))))
    if not items:
        return True
    names = sorted({_norm(item.fields[0]) for item in cited if item.category == "blood result"
                    and item.fields and item.fields[0].strip()}, key=len, reverse=True)  # fmt: skip
    spans = _test_mentions(text, names)
    if not spans:
        return True
    blanked = text
    for start, end, _keys in spans:
        blanked = blanked[:start] + " " * (end - start) + blanked[end:]
    for k, (start, _end, keys) in enumerate(spans):
        segment = blanked[0 if k == 0 else start : spans[k + 1][0] if k + 1 < len(spans) else None]
        source = "\n".join(line for item_keys, line in items if item_keys & keys)
        if any(date not in source for date in _ISO_DATE.findall(segment)):
            return False
        if not _numbers_ok(_ISO_DATE.sub(" ", segment), _ISO_DATE.sub(" ", source)):
            return False
        if not _unit_forms(segment) <= _unit_forms(source):
            return False
        folded_source = _fold(source)
        if not all(
            _whole_token(m[0], folded_source) for m in _QUALITATIVE.finditer(_fold(segment))
        ):
            return False
    return True


_PHRASE_GROUPS = {rule.code: rule.category for rule in ai_summary.BLOCKED_PHRASES}


def _phrase_group(code: str) -> str:
    return _PHRASE_GROUPS.get(code, "")


# ---------------------------------------------------------------------- research (V8)


def _test_keys(text: str) -> set[str]:
    """Catalogue exam keys and lab abbreviations named in `text` (R8, with synonyms)."""
    from .. import clinical_exams  # the lab catalogue; pure functions, no store access

    folded = ask._Folded(text)
    keys = set()
    for i, j in ask._test_spans(folded):
        phrase = " ".join(token.text for token in folded.tokens[i:j])
        keys.add(clinical_exams.exam_key_for_name(phrase) or phrase)
    return keys


def _medicine_terms(text: str) -> set[str]:
    folded = ask._Folded(text)
    return {t.text for t in folded.tokens if ask._is_medicine(t.text)}


def _metric_terms(text: str) -> set[str]:
    folded = _fold(text)
    return {term for term in METRIC_TERMS if re.search(rf"\b{re.escape(term)}\b", folded)}


_VALUE_NUMBER = re.compile(r"(?<![\w.,])(?<![A-Za-z]-)\d+(?:[.,]\d+)*(?!-?[A-Za-z])")


def _value_forms(text: str) -> set[str]:
    forms: set[str] = set()
    for token in _VALUE_NUMBER.findall(text):
        if len(token.replace(".", "").replace(",", "")) >= 2:
            forms |= ai_summary.number_forms_of(token)
    return forms


@dataclass(frozen=True)
class _OwnTerms:
    tests: frozenset[str]
    medicines: frozenset[str]
    metrics: frozenset[str]
    names: frozenset[str]
    question_numbers: frozenset[str]
    values: frozenset[str]


def _own_terms(question: str, records: Sequence[RecordItem]) -> _OwnTerms:
    """What R8 compares research sentences with: tests, medicines and metrics in the block or
    the question, the block's printed test and medicine names, the question's numbers, and
    the block's value strings."""
    tests = _test_keys(question)
    medicines = _medicine_terms(question)
    metrics = _metric_terms(question)
    names: set[str] = set()
    values: set[str] = set()
    for item in records:
        fields = item.fields
        if item.category == "blood result" and fields:
            tests |= _test_keys(fields[0]) or {_fold(fields[0])}
            names.add(_fold(fields[0]))
        # The medicine name: `medicine` lines are (kind, name, ...), `medicine dose` lines
        # are (name, date, amount) (context.py, 4.2).
        name_at = {"medicine": 1, "medicine dose": 0}.get(item.category)
        if name_at is not None and len(fields) > name_at:
            name = _fold(fields[name_at])
            names.add(name)
            medicines |= {w for w in name.split() if len(w) >= 4}
        metrics |= _metric_terms(item.line)
        medicines |= _medicine_terms(" ".join(fields))
        # Value strings: numbers of the line other than dates, the "n of m" days count, page
        # numbers and numbers that are part of a name ("B12", "25-OH", "omega-3");
        # single-digit integers are left out (too common in abstracts).
        line = _ISO_DATE.sub(" ", item.line[len(item.ref) :])
        line = re.sub(r"days with data \d+ of \d+|page \d+", " ", line)
        values |= _value_forms(line)
    q_folded = ask._Folded(question)
    numbers: set[str] = set()
    for k, token in enumerate(q_folded.tokens):
        if q_folded.standalone_number(k):
            numbers |= ai_summary.number_forms_of(token.text)
    return _OwnTerms(frozenset(tests), frozenset(medicines), frozenset(metrics),
                     frozenset(n for n in names if n), frozenset(numbers),
                     frozenset(values))  # fmt: skip


def _research_extra_codes(text: str, own: _OwnTerms) -> list[str]:
    """V2 extras are in `_common_codes`; here V7 (research list), V8 extras."""
    codes = []
    folded = _fold(text)
    if _ADVICE_BOTH.search(folded):
        codes.append("advice-wording")
    if _R_REF_TEXT.search(text):
        codes.append("wrong-ref-kind")
    sentence_forms = ai_summary.number_forms(text)
    if _value_forms(text) & own.values:
        codes.append("own-value-in-research")
    names_own = (
        bool(_test_keys(text) & own.tests)
        or bool(_medicine_terms(text) & own.medicines)
        or bool(_metric_terms(text) & own.metrics)
        or any(re.search(rf"\b{re.escape(name)}\b", folded) for name in own.names)
        or any(
            re.search(rf"\b{re.escape(word)}\b", folded) for word in own.medicines if len(word) >= 4
        )
    )
    question_number = bool(sentence_forms & own.question_numbers)
    if (names_own or question_number) and _CUTOFF_WORDS.search(folded):
        codes.append("cutoff-with-own-test")
    return codes


# ---------------------------------------------------------------------- validate


def insufficient_text(*, own_data: bool, records_sent: bool, papers_sent: bool = True) -> str:
    """The fixed text of an `insufficient` verdict (HS-BATCH-1 D5): records were sent (own data
    on), `texts.ASKME_INSUFFICIENT_OWN_TEXT`, or `texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT`
    when no paper was sent with them (HS-BATCH-3 M1); own data on and nothing matched, so no
    records were sent, `texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT` (HS-BATCH-2 D5); own data
    off, `ask.ABSTAIN_TEXT`. The last two need papers sent: a turn with neither records nor
    papers is never sent (`turn.TurnEngine`, HS-BATCH-3 M1 and D1)."""
    if records_sent:
        if not papers_sent:
            return texts.ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT
        return texts.ASKME_INSUFFICIENT_OWN_TEXT
    if own_data:
        return texts.ASKME_INSUFFICIENT_NO_RECORDS_TEXT
    return ask.ABSTAIN_TEXT


def validate(
    content: Any,
    *,
    question: str,
    records: Sequence[RecordItem] = (),
    papers: Mapping[str, ask.Paper] | None = None,
    earlier: Sequence[EarlierTurn] = (),
    own_data: bool = False,
) -> AnswerResult:
    """§6.3 over the model's parsed JSON, for the items supplied in this turn. `own_data` is
    the turn's Use my health data setting; it chooses the `insufficient` text with `records`
    (records are only sent with it on)."""
    papers = papers if papers is not None else {}
    by_ref = {item.ref: item for item in records}
    if (
        not isinstance(content, Mapping)
        or set(content) != {"verdict", "records", "research"}
        or content["verdict"] not in VERDICTS
        or not isinstance(content["records"], list)
        or not isinstance(content["research"], list)
    ):
        bad = SectionResult(withheld=True, codes=("schema-invalid",))
        return AnswerResult("rejected", None, bad, bad, ("schema-invalid",))
    verdict = content["verdict"]
    # V11
    if verdict != "answered":
        if content["records"] or content["research"]:
            bad = SectionResult(withheld=True, codes=("verdict-lists-not-empty",))
            return AnswerResult("rejected", verdict, bad, bad, ("verdict-lists-not-empty",))
        fixed = REFUSAL_VERDICTS.get(verdict) or insufficient_text(
            own_data=bool(own_data), records_sent=bool(records), papers_sent=bool(papers)
        )
        return AnswerResult(verdict, verdict, SectionResult(), SectionResult(), (), fixed)
    if not content["records"] and not content["research"]:
        bad = SectionResult(withheld=True, codes=("answered-without-sentences",))
        return AnswerResult("rejected", verdict, bad, bad, ("answered-without-sentences",))

    guards = _echo_guards(papers, records)
    earlier_entries = [_EarlierEntry(tuple((s, ()) for s in t.sentences)) for t in earlier]

    rec = _Section()
    if content["records"]:
        _parse_section(content["records"], list(by_ref), MAX_RECORD_REFS, _P_REF_TEXT, rec)
        for sentence in rec.sentences:
            cited = [by_ref[ref] for ref in sentence.refs if ref in by_ref]
            if len({item.group for item in cited}) > 1:
                rec.reject("mixed-categories")  # V12
            for code in _record_sentence_codes(sentence.text, cited):
                rec.reject(code)
            if any(guard.echoed(sentence.text) for guard in guards):
                rec.reject("echo-of-instruction")  # V10
        for code in chat.chat_rule_codes([tuple(s) for s in rec.sentences], ()):
            rec.reject(code)

    res = _Section()
    if content["research"]:
        _parse_section(content["research"], list(papers), MAX_PAPER_REFS, _R_REF_TEXT, res)
        if not res.codes:
            check = ask.validate_answer(
                {"verdict": "answered",
                 "sentences": [{"text": s.text, "sources": list(s.refs)} for s in res.sentences]},
                papers,
            )  # fmt: skip
            for code in check.codes:
                res.reject(code)
        own = _own_terms(question, records)
        for sentence in res.sentences:
            for code in _research_extra_codes(sentence.text, own):
                res.reject(code)
            if any(guard.echoed(sentence.text) for guard in guards):
                res.reject("echo-of-instruction")  # V10
        for code in chat.chat_rule_codes([tuple(s) for s in res.sentences], earlier_entries):
            res.reject(code)

    records_result, research_result = rec.result(), res.result()
    shown = bool(records_result.shown) or bool(research_result.shown)
    withheld = records_result.withheld or research_result.withheld
    if not withheld:
        state = "answered"
    elif shown:
        state = "partial"
    else:
        state = "rejected"
    return AnswerResult(state, verdict, records_result, research_result)
