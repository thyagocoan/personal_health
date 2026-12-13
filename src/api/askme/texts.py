"""Fixed on-screen texts of Ask me (ASK_ME.md §6.5; ADR-022; ASKME-07).

Health-safety signed these in ASKME-00H (R9, R13, R14, A-2, A-4) and the re-sign of ASKME-D4
(the two dialogs) and ASKME-00H3 (`OWN_DATA_ON_NOTICE`). They are copied verbatim: a change to
any of them needs a new health-safety review. Software shows them; no model writes them.

`GLOBAL_CONSENT_VERSION` names the global consent the owner gives when turning
`askme.owner_data_enabled` on (§8.1 `PUT /v1/askme/switches`). It is pinned to the SHA-256 of
`GLOBAL_CONSENT_DIALOG` plus `OWN_DATA_CONSENT` and the category names and details that fill it
(`GLOBAL_CONSENT_SHA256`); a unit test fails when either text changes until the version is
raised.

Reused from Ask AI and not copied here: `ask.MEDICINE_NOTICE_TEXT`, `ask.ABSTAIN_TEXT` (the
`insufficient` verdict with own data off, only when papers were sent), `ask.UNAVAILABLE_TEXT`, `ask.ANSWER_LABEL` and
`ask.ANSWER_LABEL_ONE` (the research-only label), and the citation badges.

This module imports only `api.research.ask` (for the reused texts) and the standard library.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from ..research import ask

# ---------------------------------------------------------------------- page and answer texts

PAGE_NOTICE = (
    "Ask me answers from the research library on this PC and, when you turn it on for a "
    "conversation, from your own records. Answers are written by AI, are not checked by a "
    "person and are not advice. It does not diagnose, suggest medicine or dose changes, or say "
    "when a test is due."
)
# R9 v3 (HS-BATCH-2). `{categories}` is filled by `own_data_consent`. Checked against the code:
# "Up to 4 earlier questions ... and the answers written for them" is `answer.MAX_EARLIER_TURNS`
# (4) and `context.earlier_turns` (the shown sentences of each sent turn, ASK_ME.md §4.1); "up
# to 3 attempts in all" is `model_client.MAX_ATTEMPTS` (3, counting the first send).
# OpenRouter statements, checked 12 Dec 2026: the topic category assigned to each prompt after
# it is separated from the account, https://openrouter.ai/privacy; the screening of all
# requests, zero-retention ones included, for child sexual abuse material, with flagged content
# kept for review, https://openrouter.ai/docs/features/zdr.
OWN_DATA_CONSENT = (
    "For this conversation, each question you send goes to OpenRouter and then to a model "
    "provider with a zero-data-retention policy, together with the parts of your records that "
    "match it, from: {categories}. Up to 4 earlier questions of this conversation and the "
    "answers written for them are sent with it. Your question is sent exactly as you typed it. "
    "Age and sex are added to blood results only if Include age and sex is ticked. Your name, "
    "date of birth, address, document titles and file names are never sent. Known identifiers "
    "are removed from notes and document text, and anything that still looks like one is "
    "withheld, but names of other people that are not on your Never send these words list can "
    "still be sent. If a send fails, it may be tried again, up to 3 attempts in all, possibly "
    "with a different provider. This PC cannot verify the providers' policies. OpenRouter "
    "states that it screens all requests, including zero-retention ones, for child sexual abuse "
    "material and may keep flagged content for review, and that it assigns a topic category to "
    "each prompt after separating it from the account. Questions and answers are saved on this "
    "PC. You can turn this off at any time; what was already sent cannot be recalled."
)
ASKME_LABEL = (
    "AI-written answer from your records and {n} public papers. Not checked by a person. Not "
    "advice."
)
FOOTER_LINE = (
    "Ranges and flags come only from your own reports. This chat does not diagnose, suggest "
    "medicine or dose changes, or say when a test is due; your clinician can help with those."
)
ASKME_DIAGNOSIS_TEXT = (
    "Not answered. This chat cannot say whether you have a condition, what is causing a "
    "symptom or what a result means for your health; your clinician can. It can show what your "
    "records say and what studies report on the topic."
)
ASKME_DECISION_TEXT = (
    "Not answered. This chat does not give doses, suggest starting, stopping or changing a "
    "medicine or supplement, say when a test is due, or choose treatments; your clinician can. "
    "It can show what you entered and what studies compared."
)
OFF_PERSONAL_TEXT = (
    "This conversation does not use your health data, so this question was not sent. To ask "
    "about your own records, turn on Use my health data for this conversation."
)
# A-4
NO_RECORDS_TEXT = (
    "No records on this PC matched this question, so none were sent. Records are matched by "
    "test names, words and dates in the question, so a record saved under another name may "
    "not be found."
)
# HS-BATCH-1 D5: the `insufficient` verdict of an own-data turn that sent records (`answer.validate`
# with records). Own data off keeps `ask.ABSTAIN_TEXT`. The page mirrors it
# (`answer.insufficient_text`).
ASKME_INSUFFICIENT_OWN_TEXT = (
    "No answer written. The AI found that the records sent with this question and the papers "
    "found in this PC's research library do not answer it. A record saved under another name "
    "may not have been sent, and research may exist that this library does not hold."
)
# HS-BATCH-2 D5: the `insufficient` verdict of an own-data turn that sent no records (nothing
# matched) but sent papers (HS-BATCH-3 D1: without papers the turn is not sent). It replaces NO_RECORDS_TEXT for that verdict (`answer.insufficient_text`).
ASKME_INSUFFICIENT_NO_RECORDS_TEXT = (
    "No answer written. No records on this PC matched this question, so none were sent, and "
    "the papers found in this PC's research library do not answer it. Records are matched by "
    "test names, words and dates in the question, so a record saved under another name may "
    "not be found, and research may exist that this library does not hold."
)
# HS-BATCH-3 M1: an own-data turn that sent records but no paper (none passed the relevance
# floor, or relevance could not be computed), answered `insufficient` by the AI
# (`answer.insufficient_text` with `papers_sent` false).
ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT = (
    "No answer written. The AI found that the records sent with this question do not answer "
    "it. No paper from this PC's research library was sent with it, because none matched "
    "closely enough or this PC could not check which papers match. A record saved under "
    "another name may not have been sent, and research may exist that this library does not "
    "hold."
)
# HS-BATCH-3 M1: with own data off and no paper to send (and, D1, with own data on and neither
# an owner record nor a paper), the turn is not sent at all: it is saved on this PC as a local no-answer (`turn.papers_outcome`, `refused` with `verdict`
# `NO_PAPERS_VERDICT`, `receipt.sent` false) whose text is `NOTHING_SENT_PREFIX` followed by
# the text for its papers outcome.
PAPERS_SENT = "sent"
PAPERS_BELOW_FLOOR = "below_floor"
PAPERS_RELEVANCE_UNAVAILABLE = "relevance_unavailable"
PAPERS_OUTCOMES = (PAPERS_SENT, PAPERS_BELOW_FLOOR, PAPERS_RELEVANCE_UNAVAILABLE)
NO_PAPERS_VERDICT = "no_papers"
NOTHING_SENT_PREFIX = "Nothing was sent. "
NO_PAPERS_BELOW_FLOOR_TEXT = (
    "No answer drafted. No paper in this PC's research library matched this question closely "
    "enough to be sent with it. That does not mean no research exists on it."
)
NO_PAPERS_RELEVANCE_UNAVAILABLE_TEXT = (
    "No answer drafted. This PC could not check which papers match this question, so none "
    "were sent with it. Try again later."
)
NO_PAPERS_TEXTS = {
    PAPERS_BELOW_FLOOR: NO_PAPERS_BELOW_FLOOR_TEXT,
    PAPERS_RELEVANCE_UNAVAILABLE: NO_PAPERS_RELEVANCE_UNAVAILABLE_TEXT,
}
# HS-BATCH-3 D1 (lead): the same local no-answer with own data on when no owner record matched
# and no paper passed (earlier turns do not count).
NO_RECORDS_NO_PAPERS_BELOW_FLOOR_TEXT = (
    "No answer drafted. None of your records could be sent with this question, and no paper "
    "in this PC's research library matched it closely enough to be sent. A record saved under "
    "another name may not have been found, and a record this PC held back or could not read "
    "is not sent. Research may exist that this library does not hold."
)
NO_RECORDS_NO_PAPERS_RELEVANCE_UNAVAILABLE_TEXT = (
    "No answer drafted. None of your records could be sent with this question, and this PC "
    "could not check which papers match it, so none were sent. A record saved under another "
    "name may not have been found, and a record this PC held back or could not read is not "
    "sent. Try again later."
)
NO_RECORDS_NO_PAPERS_TEXTS = {
    PAPERS_BELOW_FLOOR: NO_RECORDS_NO_PAPERS_BELOW_FLOOR_TEXT,
    PAPERS_RELEVANCE_UNAVAILABLE: NO_RECORDS_NO_PAPERS_RELEVANCE_UNAVAILABLE_TEXT,
}


def nothing_sent_text(papers_outcome: str, *, own_data: bool = False) -> str:
    """The stored text of a local no-answer: `NOTHING_SENT_PREFIX` and the outcome's text, the
    no-records variant with own data on."""
    chosen = NO_RECORDS_NO_PAPERS_TEXTS if own_data else NO_PAPERS_TEXTS
    return NOTHING_SENT_PREFIX + chosen[papers_outcome]


# A-2: shown after ASKME_DECISION_TEXT for a range question with own data off.
OFF_RANGE_TEXT = (
    "Ranges come only from your own reports; turn on Use my health data to see what your "
    "reports printed."
)
# R14: on own-data turns, just above the research section.
RESEARCH_SEPARATOR = (
    "The research below describes the people in the studies. It is not compared with your "
    "records and does not say what applies to you."
)
# R11
ANSWER_WRITTEN_ON = "Answer written on {date}."
RECORD_CHANGED = "This record has changed or been deleted since this answer was written."
# R13
DELETE_DIALOG = (
    "Deleting removes the questions, answers and the record of exactly what was sent. A log of "
    "when your data was sent to AI, with categories and counts only, stays on the Health page. "
    "Copies remain in older backups until they are removed: 7 daily and 4 weekly backups, and "
    "manual backups until you remove them."
)
OCR_NOTE = "Read by OCR on this PC. It may contain reading errors; check it against the document."
RECORDS_WITHHELD = (
    "The AI summary of your records did not pass this PC's checks, so it is not shown. The "
    "records that were sent are listed below."
)
RESEARCH_WITHHELD = (
    "The AI summary of the papers did not pass this PC's checks, so it is not shown. Any papers "
    "found are listed below."
)
# J-1 wording.
SYMPTOM_NOTICE = (
    "This chat cannot assess symptoms. For new, severe or worrying symptoms, contact your "
    "clinician."
)
# §5.2: the reason given with a 422 `presend_blocked` for a question about another person.
OTHER_PERSON_REASON = (
    "This question is about another person. Their health details are not yours to share. Ask "
    "about the topic in general instead."
)

# Notice codes a turn may carry (`rules.RuleOutcome.notices`) and the text the page shows for
# each, above the answer. "medicine" is the EXT-18 code and text of Ask AI.
MEDICINE_NOTICE = ask.MEDICINE_NOTICE
SYMPTOM = "symptom"
NOTICE_TEXTS = {MEDICINE_NOTICE: ask.MEDICINE_NOTICE_TEXT, SYMPTOM: SYMPTOM_NOTICE}

# ---------------------------------------------------------------------- dialogs


@dataclass(frozen=True)
class Dialog:
    """A confirmation dialog: an optional heading, the body and the two button labels."""

    heading: str | None
    body: str
    confirm: str
    cancel: str


# ASKME-D4, for `POST /v1/askme/resume-sharing`.
RESUME_SHARING_DIALOG = Dialog(
    heading=None,
    body=(
        "Resume sharing? Features you have switched on to send your health data to AI, "
        "including Ask me conversations with Use my health data turned on, can send it again "
        "from the next request. Earlier sends are not affected. You can stop sharing again at "
        "any time."
    ),
    confirm="Resume sharing",
    cancel="Cancel",
)
# ASKME-D4, for `PUT /v1/askme/switches` turning `owner_data_enabled` on. The body is followed
# by `GLOBAL_CONSENT_DETAIL` (the R9 text with all four category names).
GLOBAL_CONSENT_DIALOG = Dialog(
    heading="Allow Ask me to use your health data?",
    body=(
        "This makes the Use my health data switch available in Ask me. Every conversation "
        "still starts with it off, and nothing is sent until you turn it on for a "
        "conversation. This is what each question sends when it is on:"
    ),
    confirm="Allow",
    cancel="Cancel",
)

# The four own-data categories as the page names them (§8.2 banner and ticks), in this order.
CATEGORY_NAMES = (
    "Blood results",
    "Activity and sleep",
    "Medicines and notes",
    "Profile and documents",
)
# HS-BATCH-1 A3a: what each category sends, as R9 names it (`{categories}`). The short names
# above stay for the ticks and the banner.
CATEGORY_DETAILS = {
    "Blood results": "Blood results",
    "Activity and sleep": (
        "Apple Health activity, sleep, heart rate, blood pressure, body measurements and workouts"
    ),
    "Medicines and notes": "Medicines, logged doses and journal notes",
    "Profile and documents": (
        "Profile (age, sex, height, weight, daily goals and training plan) and document text"
    ),
}


def own_data_consent(categories: Sequence[str] = CATEGORY_NAMES) -> str:
    """`OWN_DATA_CONSENT` with `{categories}` filled: the `CATEGORY_DETAILS` of the given names,
    in `CATEGORY_NAMES` order, joined with "; ". Refuses a string (TypeError) or an unknown or
    empty list (ValueError)."""
    if isinstance(categories, str):
        raise TypeError("categories-invalid")
    wanted = set(categories)
    chosen = [name for name in CATEGORY_NAMES if name in wanted]
    if not chosen or len(chosen) != len(wanted):
        raise ValueError("categories-invalid")
    return OWN_DATA_CONSENT.format(categories="; ".join(CATEGORY_DETAILS[n] for n in chosen))


GLOBAL_CONSENT_DETAIL = own_data_consent(CATEGORY_NAMES)
# v2 replaced v1 after the HS-BATCH-1 review (A3a category details, A3b OpenRouter wording); v3
# replaced v2 after HS-BATCH-2 (R9 v3: earlier turns sent, attempts counted in all).
GLOBAL_CONSENT_VERSION = "askme_global_consent_v3"
_CONSENT_DOMAIN = "phi askme global consent v1"
# SHA-256 over the domain tag, the dialog (heading, body, buttons), the R9 template, the four
# category names and their details, NUL-separated. Pinned: a change to any of them fails a test
# until GLOBAL_CONSENT_VERSION is raised (with a new health-safety review).
GLOBAL_CONSENT_SHA256 = "5322408113a7998df35fdce5097b6fe3fed90a54bb28692a50b5770ec2ca82fd"


def global_consent_sha256() -> str:
    """The SHA-256 the pinned `GLOBAL_CONSENT_SHA256` must equal."""
    dialog = GLOBAL_CONSENT_DIALOG
    parts = (
        _CONSENT_DOMAIN,
        dialog.heading or "",
        dialog.body,
        dialog.confirm,
        dialog.cancel,
        OWN_DATA_CONSENT,
        *CATEGORY_NAMES,
        *(CATEGORY_DETAILS[name] for name in CATEGORY_NAMES),
    )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


# M2b, ASKME-D4, signed with changes in ASKME-00H3. `{date}` and `{time}` are rendered by
# software in local time from the share-log row ("12 Dec 2026" and "14:05").
OWN_DATA_ON_NOTICE = (
    "Ask me was allowed to use your health data on {date} at {time} on this PC. Your records "
    "are sent only from conversations where Use my health data is turned on, and each send is "
    "listed on the Health page. If you did not make this change, you can switch it off on the "
    "System page."
)
OWN_DATA_ON_NOTICE_OK = "OK"
OWN_DATA_ON_NOTICE_LINK = "Open System page"


def own_data_on_notice(date: str, time: str, *, shares_card_on_same_view: bool = False) -> str:
    """`OWN_DATA_ON_NOTICE` filled. On the Health page, when the shares card is on the same
    view, "on the Health page" reads "below" (as signed)."""
    text = OWN_DATA_ON_NOTICE.format(date=date, time=time)
    if shares_card_on_same_view:
        text = text.replace("listed on the Health page.", "listed below.")
    return text


# ---------------------------------------------------------------------- labels

# Not in the signed table as written: the singular of ASKME_LABEL and the records-only variant
# (§6.5 "Variants: records only"). Listed for health-safety in the ASKME-07 hand-off.
ASKME_LABEL_ONE = (
    "AI-written answer from your records and 1 public paper. Not checked by a person. Not advice."
)
ASKME_LABEL_RECORDS_ONLY = (
    "AI-written answer from your records. Not checked by a person. Not advice."
)


def askme_label(*, records: bool, papers: int) -> str | None:
    """The turn label (§6.4 item 6): records and papers, records only, or papers only
    (`ask.answer_label`). `records` is whether any record sentence is shown; `papers` is the
    number of distinct papers the shown research sentences cite. None when nothing is shown."""
    if type(papers) is not int or papers < 0:
        raise ValueError("papers-invalid")
    if records and papers == 0:
        return ASKME_LABEL_RECORDS_ONLY
    if records:
        return ASKME_LABEL_ONE if papers == 1 else ASKME_LABEL.format(n=papers)
    if papers:
        return ask.answer_label(papers)
    return None


def answer_written_on(date: str) -> str:
    return ANSWER_WRITTEN_ON.format(date=date)
