# OCR agreement: scanned-report values saved only when two independent readings agree

**Status** Proposed, 12 December 2026, revision 3. Decision record: [ADR-024](../adr/024-ocr-agreement.md).
- The lead accepted L1–L7 on 12 December 2026 (section 17).
- Revision 2 applies the health-safety sign-off with changes, OCR-AGREE-03 (B2, B3, B5, B6, B7, B9, B10, F-m11). The owner-facing text in sections 4, 5.2, 6 and 8 is now final wording.
- Revision 3 folds in the security review OCR-AGREE-02, whose findings and conditions the lead accepted on 12 December 2026:
  - the RC19 verdict, accept with conditions C1–C5;
  - findings H1, M2–M4 and L1–L4.
  
  The changed sections are 0, 1.3, 3, 4.2, 5, 7 and 9–17.
- Owner decision O1, the paid live vision run on synthetic scans: **done** on 12-13 Dec 2026. The owner approved it in their own words ("you can proceed with the paid IA tests"). The lead ran it with the existing OpenRouter key, copied into a temporary key file that was never printed and was deleted afterwards, under the recorder's $42 cap. Result: gate **PASS**. Standard: 360 scans, 1,020 accepted, 0 wrong values, 0 wrong in any field. Footnotes: 60 scans, 73 accepted, 0 wrong values. The recorded readings scored the same as the truth oracle. Cost: $23.16. The result file (SHA-256 29a0c6c9...3418) and the score are archived in `tests/fixtures/ocr_synthetic/transcriptions/`. Known issue: the first render ran with OCR off in container mode (TASK-047), so it was scored offline with `PHI_RUNTIME=` and `PHI_OCR_ENGINE=tesseract`.
**Base** `1e09e0e` on `local/dashboard-overview` plus the uncommitted CONT-11/CONT-12 tree, read on 12 December 2026.
**Depends on** [ADR-014](../adr/014-hosted-lab-crosscheck.md) (vision cross-check, built: `panel_crosscheck.py`, `openrouter_client.py`), [CONTAINER_PLATFORM](CONTAINER_PLATFORM.md) §8 and §8.1 (the `ocr` service, built in CONT-11), the CONT-12 measurement ([RESULTS.md](../../tests/fixtures/ocr_synthetic/RESULTS.md)), and [LOCAL_STORAGE](LOCAL_STORAGE.md) §2.4 (`0004_crosscheck.sql`).

Conventions:
- DDL is illustrative; the migration file is authoritative.
- The lead fixes the migration number. `0014` is the next free health number on this tree.
- Figures are estimates unless marked measured.
- Prices are OpenRouter list prices read on 12 December 2026, in US dollars per million tokens.
- Every example value is synthetic.

## 0. Summary

The owner chose Tesseract plus the AI check for scanned lab PDFs in the containers. CONT-12 measured Tesseract alone at 155 wrong-value candidates on 360 synthetic scans, against 1 for Windows OCR. The dominant error is a dropped decimal separator (`5,5` → `55`). The gate failed, and the lead set `PHI_OCR_ENGINE=none`.

This design changes **how Tesseract output is used**, not Tesseract itself:

1. **Never offered, never pre-filled.** A Tesseract reading is never shown as a value to approve and never fills a form field.
2. **One of two votes.** It is used only as one of two independent readings in the existing ADR-014 cross-check.
3. **Saved only on full agreement.** A row is saved, labelled machine-checked, only when the AI model's reading of the page image gives the same:
   - test, on the same page;
   - value;
   - unit;
   - printed range;
   - printed flag;
   - collection date.
   
   The rule is strict: only the decimal comma or point is normalised, and only where that cannot change the number. Text is not normalised with NFKC; a footnote marker never becomes a digit (H1). The strict value rule applies to every cross-check, text-layer documents included (M3).
4. **Everything else is typed by hand.** A row where the readings disagree, or only one reading has it, becomes a row to enter by hand.
5. **AI check off means today's manual path.**
6. **The AI's page images never come from the service that runs Tesseract.** A single-use render service, `ocr-render`, draws them: one request per process, then a restart (C1). It is required before agreement mode is used on real data.

What leaves the PC is unchanged from ADR-014: the same page images, the same per-request consent and the same egress record. The Tesseract text never leaves the PC. The only change to the request is one new transcribed field, `flag_as_printed`. It adds about 4 % to the cost of a check. A typical page costs about $0.05 ($0.10 at the highest listed provider price), and the existing per-send bounds stay unchanged.

Agreement mode is switched on only after a gate on the 360-scan synthetic corpus passes: **wrong values accepted ≤ 1**, the Windows baseline. A new footnote variant must also show 0 wrong values accepted. The measurement needs one live run of the vision model on 420 synthetic scans, estimated at $21 ($42 at the highest listed price). It is capped at $40 on a separate key. That spend and the key are the owner's decision (O1).

## 1. Inputs and what the code does today

### 1.1 Constraints

- **Owner decisions:**
  - Everything runs in containers (ADR-021).
  - Scanned lab reports use Tesseract plus the AI check.
  - The ADR-014 consent covers full page images sent to OpenRouter with zero data retention.
- **Health content rules (CLAUDE.md):**
  - Reference ranges and high or low flags come only from the owner's own report.
  - Machine-checked content is labelled and shows its source document and date.
  - Limits are stated plainly.
- **Lead instructions for this task:**
  - All of test, value, unit, range and flag must match after normalisation, and nothing may be inferred.
  - On disagreement, or with one reading, the row goes to manual entry and is never auto-filled.
  - Rollback is `PHI_OCR_ENGINE=none`.

### 1.2 Code as read

| Area | Today | File |
|---|---|---|
| OCR dispatch | `ocr_engine()` reads `PHI_OCR_ENGINE`. **Without it the default is `tesseract` in container mode.** `_inspect_remote` calls `ocr_service.remote_ocr`, which drops `pages_read` and `pages_total`. Findings record `method: "ocr"` and `ocr_engine` | `clinical_exams.py` 2504–2769 |
| Candidate review | Local candidates are offered with their values for the owner to tick and approve (`_review_candidates`, `POST /documents/{id}/review`) | `personal_clinical.py` 386, 1894 |
| Cross-check | `compare()` pairs local rows with the model's rows per page and exam key. It judges only **value** (`values_agree`) and **unit** (`units_agree`). `resolve_date` must agree. `record_crosscheck` saves `agree` items as `machine-checked`. The model is not asked for a flag. Its `reference` is kept only for AI drafts | `panel_crosscheck.py`, `openrouter_client.py`, `localdb/clinical_store.py` 1549 |
| Stored review | `document_review.detail` (jsonb) keeps every extra findings key, so `ocr_engine` and any new key persist **without a migration**. `model_draft.printed_flag` exists and waits for a reading that returns flags (0010) | `0003_clinical.sql`, `0010_printed_flag.sql` |
| Manual entry | `POST /v1/clinical/results` saves an owner result **without a document link** | `personal_clinical.py` 2012 |

### 1.3 Findings that shape the design

**F1. The ADR-014 value rule is too loose for OCR rows.** A probe of `panel_crosscheck.values_agree` on this tree (section 11.1) returns:

| First | Second | Result | Why it matters for OCR |
|---|---|---|---|
| `5,500` | `5500` | **True** | A dropped separator. In a comma-decimal report `5,500` is 5.5 |
| `4.500` | `4,500` | **True** | A swapped mark: in a comma-decimal report these are 4500 and 4.5 |
| `5,5` | `55` | False | Already caught |
| `5,5` | `5.5` | True | Wanted |

Revision 1 judged this safe for text-layer PDFs, because there the saved local string is exactly what was printed. The security review (M3) showed that two readings must still not agree on a different number. The strict value rule therefore now applies to every document (3.1). It is not safe at all when the local string comes from OCR. That applies on the Windows host today as well, where Windows OCR rows can be auto-saved under the same rule.

**F2. The container default is unsafe.** Nothing in the tree sets `PHI_OCR_ENGINE=none`: `containers/platform/` has no OCR setting. In container mode the code default is `tesseract`, so the CONT-12 candidates would be offered pre-filled. OCR-AGREE-01 fixes this first.

**F3. Fewer pages can be read than the document has.**
- The service reads at most `OCR_MAX_PAGES` = 16 pages.
- `OCR_SECONDS` = 24 s per document, and Tesseract measured a 4.9 s/page median under contention, so a scan of more than about 4 pages may also be cut short by time.
- `remote_ocr_reading` returns both counts, but the dashboard discards them.
- Doc drift: CONTAINER_PLATFORM §8.1 says a file over `OCR_MAX_PAGES` is refused. The code reads the first 16 pages and reports the total.

**F4. Ranges are overstated as wrong in the scorer.** `ocr_eval` compares ranges character for character, so `<130` and `< 130` count as wrong (RESULTS.md notes).

**F6. Agreed rows already skip the owner's check (C4).** In container mode, ADR-014 agreed rows were already saved without the owner checking them, whatever the OCR engine. RC19's listed control, "the owner confirms every value" (CONTAINER_PLATFORM §8.1, §13 and §17), therefore never held for them. The lead will correct those sections.

**F5. Flags.** Tesseract psm 4 read 0 of 1,536 printed flags. Under the strict rule every row with a printed flag will therefore go to entry by hand until flag reading improves. That keeps the safety but costs recall (section 16, R3).

## 2. Alternatives

| Option | What | For | Against | Verdict |
|---|---|---|---|---|
| **A. Agreement with the AI reading** | Tesseract and the ADR-014 vision reading must agree on every field; otherwise the owner types the value | Reuses the built cross-check, consent and egress record. Independent engines. No new egress. A model misread can only be saved if Tesseract makes the identical misread, and the reverse | Needs the AI check (network, cost). Agreement is only as good as the errors are independent (R1). Rows with flags go to manual entry while Tesseract misses flags | **Recommended** |
| B. Offer Tesseract candidates for review with a warning | As Windows OCR today | Simple | 155 wrong values pre-filled. A plausible ×10 value is easily approved. This is exactly what the gate rejected | Rejected |
| C. Two local Tesseract passes must agree (psm 4 against psm 6, or `por` against `eng`) | Nothing leaves the PC | Free. Measurable offline from the CONT-12 details | Same engine and LSTM model, so the decimal drop is likely correlated in both passes. Not what the owner chose. Fewer rows saved | Rejected as the main design. Could be a later local pre-filter, measured at no cost |
| D. Manual entry only (`none`) | Today's state | Zero risk from OCR | Every scanned value is typed, or approved from AI drafts | Kept as the off state and the rollback |
| E. Send the Tesseract text to the model and ask it to confirm | One reading checks the other | Possibly fewer tokens | Anchoring destroys independence: the model tends to confirm what it is shown. It sends more text off the PC than ADR-014 allows for. Prompt injection gets a second channel | Rejected |

## 3. Agreement rule

### 3.1 When it applies

There are two layers. Revision 3 amends L1 with security finding M3, as the lead accepted.

- **Strict value rule (3.3): every cross-check, text-layer documents included (M3).**
  - Text-layer rows no longer agree on `5,500`/`5500` or `4.500`/`4,500` (F1).
  - The stored rule name for text-layer documents stays `value-unit`: value and unit are compared, with the value under 3.3.
- **Full rule `scan-strict` (value, unit, range, flag):**
  - It applies to every document whose stored review has `method == "ocr"`, whatever the engine (L1).
  - **Optional (M3).** `/v1/text` may return an invisible-text hint: the text layer is drawn invisibly, as a scanner's own OCR layer is. A text-layer document with that hint is also judged `scan-strict`. Without the hint the document stays on `value-unit`. The hint is not needed for the gate.
- **Agreement-only candidates.**
  - These apply only when `ocr_engine == "tesseract"`.
  - Windows OCR rows on the host stay offered for review, as today.
- **The rule follows the stored review, not the environment.**
  - A document read by Tesseract stays protected after `PHI_OCR_ENGINE` changes.
  - Any re-judging inside `_review_candidates` uses the record's stored `agreement_rule`, never a default (L3). One example is a draft compared with a local row of the same exam and page.
- **Container precondition (C1).**
  - In container mode, `PHI_OCR_ENGINE=tesseract` takes effect only when `PHI_OCR_RENDER_URL` names the single-use render service (10.2).
  - Without it the engine falls back to `none`, and the dashboard logs the reason code `ocr-render-missing`.
- **No version bump.**
  - `EXTRACTOR_VERSION` is not raised.
  - Scanned documents stored under `none` have `extraction: "manual"`, so the existing refresh (`_review_is_stale`) reads them again once OCR is on.

### 3.2 Per field

A row is `agree` only when **all** of the following hold. The fields are checked in this order, and the first failure names the outcome. Under `value-unit` only rows 1, 2, 3 and 6 apply.

| # | Field | Rule | Outcome on failure |
|---|---|---|---|
| 1 | Test and page | Both readings name the **same catalogue exam key on the same page**, as `compare()` and `_model_keys` place them today: the same folding, the same urine and blood placement, and no fuzzy or edit-distance match. Each side has **exactly one** row for that key on that page. A name that maps to no catalogue exam is never saved | `local_only`, `model_only`, `unrecognised`, or `value_mismatch` with `duplicate` (existing) |
| 2 | Value | `scan_values_agree(local, model, style)` (3.3), with `style` from 3.3 step 5 | `value_mismatch` |
| 3 | Unit | Existing `units_agree`: case, accents and whitespace folded. `mg/dL` = `mg/dl`; `mIU/L` ≠ `mlU/L`. An empty unit matches only an empty unit. No conversion | `unit_mismatch` |
| 4 | Printed range | `ranges_agree(local, model, unit)` (3.4). Both absent agrees. **One absent is a disagreement** | `range_mismatch` (new) |
| 5 | Printed flag | Cleaned as in 3.3 step 1, all whitespace removed, then **identical, case kept**. Both absent agrees. **One absent is a disagreement.** A model flag over 8 characters is kept as an **unusable marker that never agrees**, even with another unusable marker (security L1) | `flag_mismatch` (new) |
| 6 | Collection date | Existing `resolve_date`: one local date, and every date the model printed reads as it. Otherwise nothing in the document is saved | `date_mismatch` on every item (existing) |

**Nothing is inferred:**
- no flag derived from value and range;
- no range rebuilt from parts;
- no unit conversion or alias table;
- no value carried from a neighbouring row;
- no date taken from another page unless the document prints exactly one;
- no row agreed by "close enough".

### 3.3 Value rule (`scan_values_agree`)

**Step 1, clean (H1).** There is **no general NFKC**: NFKC turns footnote superscripts into digits, so `0,9¹` would become `0,91`. Instead, in order:
1. `clinical_exams._prepare`, as the extractor uses it. Footnote markers become spaces; unit powers (m², mm³) and name subscripts (B₁₂) become plain digits. The length is kept.
2. An explicit full-width map:
   - full-width digits U+FF10–U+FF19 → `0`–`9`;
   - U+FF0C `，` → `,`, U+FF0E `．` → `.`, U+FF1C `＜` → `<`, U+FF1E `＞` → `>`, U+FF0B `＋` → `+`.
   
   Nothing else is mapped.
3. Leading and trailing whitespace is trimmed, and whitespace between the comparator and the number is removed.

Every pattern uses `re.ASCII`, so `\d` is `0`–`9` only. Arabic-Indic, superscript or other Unicode digits are never digits here.

**Step 2, whitespace inside a number.** Whitespace between two characters of the number makes the value unusable, and it never agrees (H1). So `5 5` never matches `55`, and `5 ,5` never matches `5,5`.

**Step 3, comparator and sign.**
- The comparator, mapped as `_COMPARATORS` maps it (`<=` → `≤`), must be identical.
- A leading `+` agrees only when both readings have it (L2).

**Step 4, numbers.** Both remainders match `\+?[0-9](?:[0-9.,]*[0-9])?` (ASCII), and all of these hold:
- **a.** The digit sequences are identical.
- **b.** The separators sit at the same positions.
- **c.** Each separator pair is the same character. **Swap allowance:** the number has exactly one separator, followed by 1, 2, or 4 or more digits; there `,` and `.` may differ, because the mark can only be a decimal mark.
- **d.** Under the agreed style (step 5), each string has **exactly one** reading (`len(value_readings(s, style)) == 1`), and the two readings are equal.

**Step 5, number style from both readings (M2).**
- `clinical_exams.number_style` runs twice, with the document's language:
  - once on the local reading's values and ranges;
  - once on the model's values and ranges for the same document.
- The style is used only when both runs give the same non-null style. Otherwise the style is `None`, and a number that is ambiguous without a style (`1.250`) never agrees.

**Step 6, non-numbers (L2).**
- If the remainder contains any ASCII digit (`2-5`, `1+`, `10^3/µL`), the cleaned strings must be **identical, character for character**, with no folding.
- If it contains no digit (`Negativo`, `Traços`), the `fold_text` wordings, with whitespace collapsed, must be identical and non-empty.

**Step 7.** Anything else disagrees.

**What is saved (L4).**
- **The value.** Normally this is the local candidate's string, as in ADR-014. It is the local string under the swap allowance too (L4, amended 13 Dec 2026 after OCR-AGREE-12 L-B). The number is the same either way, and both stores identify a draft and its saved result by the value string, so saving the model's mark would leave the draft pending and allow a duplicate. `ocr_agreement.saved_value` and the `style` argument of `agreed_candidates` are built and tested but not wired in.
- **The other fields** come from the local candidate. They are equal under this rule.

| Local (Tesseract) | Model | Agreed style | Result | Note |
|---|---|---|---|---|
| `55` | `5,5` | comma | disagree | RESULTS.md class 1, decimal dropped |
| `21` | `2,1` | comma | disagree | class 1 |
| `17` | `1.7` | point | disagree | class 1 |
| `2` | `2,1` | comma | disagree | class 2, truncated |
| `5500` | `5,500` | comma | **disagree** (F1 fixed) | class 1 |
| `4,500` | `4.500` | comma | **disagree**: three digits after a single mark must be the same character | swapped mark |
| `5.5` | `5,5` | comma | agree; the local **`5.5`** is saved, the same number (L4, amended 13 Dec 2026) | normalised mark |
| `< 0,5` | `<0,5` | comma | agree | spacing after the comparator |
| `5 5` | `55` | comma | disagree | whitespace inside a number (H1) |
| `0,91` | `0,9¹` | comma | **disagree**: `_prepare` turns `¹` into a space (H1) | footnote read as a digit |
| `５,５` | `5,5` | comma | agree | full-width map |
| `+2` | `2` | any | disagree | sign on one side only (L2) |
| `2-5` | `2 - 5` | any | disagree | non-number with digits: exact (L2) |
| `1.250` | `1.250` | the readings disagree on style, or neither gives one | **disagree**: two readings | M2 |
| `negativo` | `Negativo` | any | agree | wording |

### 3.4 Range rule (`ranges_agree`)

`range_token(text, unit)` is built as follows:
1. Clean as in 3.3 step 1 (`_prepare`, the full-width map, no NFKC, `re.ASCII`).
2. Apply `fold_text`, then remove whitespace. Whitespace between two characters of one number makes the range unusable, and it never agrees (H1).
3. Strip one enclosing `()` or `[]`.
4. Strip a trailing unit equal to the row's folded unit.

The two tokens are then split into runs of numbers and runs of other characters:
- the other-character runs must be **identical**, so `70a99` ≠ `70-99`; connector words are not normalised;
- number runs pair up and are compared with 3.3 steps 4a to 4c. No single-reading requirement applies, because a range bound is never charted from this rule.

| Local | Model | Result |
|---|---|---|
| `<130` | `< 130` | agree |
| `70 - 99` | `70-99` | agree |
| `35a5,1` | `3,5 a 5,1` | disagree (decimal dropped) |
| `70 a 99` | `70-99` | disagree (connector differs) |
| `(3,5 a 5,1)` | `3,5 a 5,1 g/dL` with unit `g/dL` | agree |
| `3,5 a 5,1¹` | `3,5 a 5,11` | disagree (footnote) |
| absent | `70 a 99` | disagree |

### 3.5 Outcomes

- `panel_crosscheck.OUTCOMES` gains `range_mismatch` and `flag_mismatch`. They occur only under `scan-strict`.
- `value-unit` documents now judge the value with 3.3 (M3). They never produce the new outcomes.
- As today, only `agree` is saved, and only when the date is `agreed`.

## 4. Flow and what the owner sees

### 4.1 Upload of a scanned PDF (container, `PHI_OCR_ENGINE=tesseract`)

1. `_inspect_remote` calls `remote_ocr_reading` instead of `remote_ocr`, and adds `ocr_pages_read` and `ocr_pages_total` to the findings. They are stored in `document_review.detail` and the JSON store's `_review`, so no migration is needed.
2. Findings keep `method: "ocr"` and `ocr_engine: "tesseract"`. The candidates are stored as today, but `_review_candidates` offers them as **by-hand rows**:

   ```json
   {"exam_key": "...", "name": "...", "source_page": 1, "by_hand": true, "approved": false}
   ```

   The row carries no `value`, `unit`, `reference_range` or `printed_flag` unless it is already saved.
3. `POST /documents/{id}/review` answers **409** "This row was read from a scanned page and was not saved by the two-reading check. Enter the value by hand from the report." (F-m11, `BY_HAND_REFUSAL` in `personal_clinical.py`). It does so for any selected `by_hand` index, so a crafted request cannot approve a Tesseract value.

**Counts (as built, OCR-AGREE-12 D1, 13 Dec 2026).**
- By-hand rows are not counted in a document's `pending_count`, so they never appear as values to review or approve.
- A document summary carries the additive field `by_hand_count`, which counts the unapproved by-hand rows. Pages show it as "{n} results to enter by hand from the report".
- `exam_plan.pending_by_exam` skips by-hand rows.

### 4.2 The AI check (owner action on Blood panels; consent per request as today)

`panel_crosscheck.run` is unchanged in shape: category check, configuration, render, egress log, transcription, compare, `record_crosscheck`. The differences:
- In container mode, the pages are rendered by `ocr-render` through `PHI_OCR_RENDER_URL`, never by `ocr` (C1).
- The SHA-256 of each page image is computed and written to the egress log **before** the send (C5).
- `compare(..., rule)` takes the rule from the stored review (3.1) and records `agreement_rule` in the record.
- `agree` items are saved as `machine-checked` with `lab_result.agreement = 'scan-strict'`. Under the swap allowance, the saved value is the reading whose mark matches the agreed style (3.3, L4).
- Every other local row stays a by-hand row.
- `model_only` rows become AI drafts exactly as in ADR-014: offered with the model's reading, approved one by one, never saved automatically (decision L3). They now carry `printed_flag` when the model read one. Until the owner approves the draft, that flag is labelled "Flag as read by AI: {mark}" (B10).
- For by-hand rows, the check details show both readings as **read-only, labelled text**, never as form values (decision L2). The labels and reasons are in section 6 (B5).
- "Stop all sharing" is read before the pages are rendered and again just before the send is logged (security M-1). A stop at either point ends the check with 403 `sharing_stopped`. Nothing is rendered or sent.
- It is read once more after the retry pause, just before a second send. `panel_crosscheck.run` passes `may_continue` to `openrouter_client.transcribe`; a False answer, or a check that raises, stops the retry (fail closed). The send is closed as `sharing-stopped` in the send log, and the route answers 403 `sharing_stopped_during`. The first send may have reached OpenRouter. Nothing is saved (HS-BATCH-3 m2).
- If the stored review names another agreement rule when the result is saved, the save raises `review-changed`. The send is closed as `review-changed` in the send log, not as `save-failed`, and the route answers 409 with `REVIEW_CHANGED_DETAIL` (HS-BATCH-3 m4, m-E). The pages were already sent. Nothing is saved.

### 4.3 States

| State | What the owner sees |
|---|---|
| `PHI_OCR_ENGINE=none` (the rollback, and today) | Today's manual path: "No values were read from this scanned file on this PC…", **Add result** by hand, and the optional AI check producing AI drafts |
| Tesseract on, AI check not set up or not run (**off state**) | The same manual path. A list of tests found on the scan, with page numbers and **no values**, under the off-state text in section 6 (B6). Nothing is saved and nothing is pre-filled |
| Tesseract on, AI check run | Values agreed on every field: saved, labelled machine-checked. All other rows: "Enter by hand", with both readings shown as labelled text in the check details. AI-only rows: AI drafts (ADR-014) |
| AI check failed (provider, render, timeout) | Existing error. Nothing is saved. The by-hand list stays |
| OCR service down | Existing `ocr-unavailable` manual finding |
| Pages cut short | The page notice of section 8 (B7). Rows on later pages can only be AI drafts or typed by hand |

By-hand entry uses the existing **Add result** form, which has no document link (decision L4). A linked typed entry is a follow-up.

## 5. Data model and contracts

### 5.1 Migration `0014_ocr_agreement.sql` (illustrative, forward-only, additive)

```sql
ALTER TABLE health.document_crosscheck
    ADD COLUMN agreement_rule text NOT NULL DEFAULT 'value-unit'
        CONSTRAINT document_crosscheck_agreement_rule_check
        CHECK (agreement_rule IN ('value-unit', 'scan-strict')),
    ADD COLUMN range_mismatch_count integer NOT NULL DEFAULT 0,
    ADD COLUMN flag_mismatch_count  integer NOT NULL DEFAULT 0;
-- extend document_crosscheck_counts_check with the two counts >= 0

ALTER TABLE health.crosscheck_item
    ADD COLUMN local_reference text CHECK (char_length(local_reference) BETWEEN 1 AND 120),
    ADD COLUMN model_reference text CHECK (char_length(model_reference) BETWEEN 1 AND 240),
    ADD COLUMN local_flag      text CHECK (char_length(local_flag) BETWEEN 1 AND 8),
    ADD COLUMN model_flag      text CHECK (char_length(model_flag) BETWEEN 1 AND 8);
-- replace crosscheck_item_outcome_check and crosscheck_item_outcome_shape_check:
--   outcome IN (..., 'range_mismatch', 'flag_mismatch');
--   both readings present for agree, value/unit/range/flag_mismatch

ALTER TABLE health.lab_result
    ADD COLUMN agreement text
        CONSTRAINT lab_result_agreement_check CHECK (agreement = 'scan-strict'),
    ADD CONSTRAINT lab_result_agreement_verification_check
        CHECK (agreement IS NULL OR verification = 'machine-checked');

-- C5: what was sent, for forensics. Insert-only grants on egress_log are unchanged.
ALTER TABLE health.egress_log
    ADD COLUMN page_sha256 text[]
        CONSTRAINT egress_log_page_sha256_check CHECK (
            page_sha256 IS NULL
            OR (cardinality(page_sha256) = page_count AND array_ndims(page_sha256) = 1
                AND array_position(page_sha256, NULL) IS NULL));
-- each element is 64 lower-case hex characters; checked by the store (and by a helper
-- function in the CHECK if the database engineer prefers); NULL for sends before 0014
```

- Existing rows read as `value-unit`, with zero counts and no agreement marker. Nothing is backfilled.
- The store mirrors every CHECK and answers 422 before writing (LOCAL_STORAGE §9.1 M2).
- The JSON (SQLite-era) store in `personal_clinical.py` keeps the same keys in its dicts, including `page_sha256` in its egress records.

### 5.2 Transcription contract (`openrouter_client`)

- **Prompt.** `USER_PROMPT` gains this line. It asks for transcription only. The text below is the current line in `openrouter_client.py`; it adds "or abnormal" and `*` to the wording this section first recorded as signed off in OCR-AGREE-03 (B9):

  ```text
  - flag_as_printed: a high, low or abnormal marker printed beside that result or in its flag column (for example H, L, A, *, ↑ or ↓), copied exactly; null when no such marker is printed. Do not work out a flag from the value and the range.
  ```

- **Schema.** `RESPONSE_SCHEMA` lists `flag_as_printed` (`["string", "null"]`, required, as strict mode needs).
- **Parsing.** `parse_rows` returns `flag`. A value over 8 characters is kept as an unusable marker that never agrees and is never saved; it does not reject the transcription.
- **Cost.** `Transcription` gains `cost` from the response's `usage.cost` when present, else `None`. OpenRouter returns this field on every response with no request parameter ([usage accounting](https://openrouter.ai/docs/use-cases/usage-accounting)). The evaluation recorder uses it. Recording it per send in the egress log stays deferred (HD15).

### 5.3 API (owner routes under `/v1/clinical`, unchanged paths)

| Route | Change |
|---|---|
| `GET documents/{id}/review` | Adds `agreement_rule`, `ocr_pages_read`, `ocr_pages_total`. Candidates of a Tesseract document are by-hand rows (4.1) |
| `POST documents/{id}/review` | 409 for a `by_hand` index |
| `POST documents/{id}/crosscheck` | Same request and consent. Answers 409 with `REVIEW_CHANGED_DETAIL` when the stored review changed while the check ran. Answers 403 `sharing_stopped` when "Stop all sharing" holds before the send, and 403 `sharing_stopped_during` when it is turned on after the first send and before the retry (4.2, section 6). The record adds `agreement_rule`, items with `local.reference`, `local.flag`, `model.reference`, `model.flag`, and the two new outcome counts |
| `GET panels` | Each result adds `agreement` (`"scan-strict"` or `null`) |
| `GET crosscheck/config` | Unchanged |
| `GET egress` | Each send adds `page_sha256`, or `null` before 0014 (C5) |

### 5.4 Module layout

- `src/api/ocr_agreement.py` (new, pure, no I/O): `clean`, `agreed_style`, `scan_values_agree`, `saved_value`, `range_token`, `ranges_agree`, `flags_agree`, `judge_strict`. It is shared by `panel_crosscheck` and `ocr_eval`, so the scorer and the product use one rule. It imports `clinical_exams._prepare`, `fold_text` and `number_style` and nothing that does I/O.
- `src/api/ocr_service.py`: the client gains `PHI_OCR_RENDER_URL` for `remote_render`, with a readiness poll of about 10 s, and the service gains `PHI_OCR_ROLE` (`ocr` or `render`) (C1).
- `panel_crosscheck.compare` and `judge` take `rule`. `_judge` delegates to `ocr_agreement.judge_strict` under `scan-strict`.

## 6. Labelling (health content rules)

The text below is final. Health-safety signed it in OCR-AGREE-03 with changes, and quoted text is used verbatim. `{…}` marks a value filled in at display time.

| Place | Text |
|---|---|
| Badge on a saved result | "Machine-checked: two readings agreed" (unchanged) |
| Result details, `agreement = scan-strict` (B2) | "Machine-checked, not checked by you. Two readings of page {n} gave the same test, value, unit, printed range and printed flag, or both found none: one by OCR on this PC and one by an AI model from the page image. Both can make the same mistake, so check it against the report. Source: {document title}, page {n}, collected {date}." |
| Range line, `scan-strict` (B3) | With a range: "Range on the report, the same in both readings: {range}". Both absent: "Neither reading found a range printed for this result." For `scan-strict` results this replaces "No range was saved from the report." Other machine-checked rows keep "read on this PC and not compared" |
| Flag line, `scan-strict` (F-m11) | "Flag printed on the report: {mark}", instead of "Printed after the range:" |
| Flag on an AI draft (B10) | "Flag as read by AI: {mark}", until the owner approves the draft |
| Check intro, `scan-strict` | "For a scanned report, a value is saved only when both readings give the same test, value, unit, printed range and flag, and the same collection date. Everything else is listed for you to enter by hand from the report." |
| By-hand row (B5) | "{Test} · page {n} · enter by hand from the report." Then exactly one reason, from the outcome (next table). No value is pre-filled |
| Readings shown under a by-hand row (B5) | "Read on this PC by OCR, not checked: …" and "Read by the AI model, not checked: …", then "Neither reading was saved. Type the value as printed on the report." |
| Approving a by-hand row (409, F-m11) | "This row was read from a scanned page and was not saved by the two-reading check. Enter the value by hand from the report." |
| Check refused because the stored review changed while it ran (409, `REVIEW_CHANGED_DETAIL`) | "This report was read again while the check ran, so nothing was saved. The pages had already been sent to OpenRouter; the send is listed under Sent off this PC. Run the check again." The Blood panels page shows a detail that starts "This report was read again" as sent. Any other 409 from the check reads "A check of this report is already running. Wait for it to finish, then reload the page." |
| Check refused while "Stop all sharing" holds (403, detail `sharing_stopped`) | "Sharing is stopped on this PC, so nothing was sent. The check can run once sharing is resumed on the Ask me page or the System page." Nothing is rendered or sent |
| Retry stopped because "Stop all sharing" was turned on during the check (403, detail `sharing_stopped_during`) | "Sharing was stopped during the check. The pages may have reached OpenRouter once; no further attempt was made and no values were saved." |
| Check summary, "Machine-checked means" sentence | `scan-strict`: "Machine-checked means two separate readings of the page gave the same test, value, unit, printed range and printed flag, and the same collection date." Other records: "Machine-checked means two separate readings of the page gave the same value and unit, and the same collection date." Either is followed by "Both can misread the same line, so check the original if a value matters to you." |
| Results note on Blood panels and Medical records | "Machine-checked means two separate readings of the page gave the same value and unit, and the same collection date. Both can misread the same line, so check the original if a value matters to you." |
| Off state: Tesseract document, no check run (B6) | "This scanned report was read on this PC. Readings of scanned pages can be wrong, so no values are offered here; they are used only to compare with an AI reading. You can run the AI check on Blood panels (it asks before sending the pages off this PC), then type any values it does not save. Run the check before typing values, so a result is not saved twice." |
| Duplicate notice (F-m11) | "Two results for {test} on {date}: one entered by you, one machine-checked. Check them against the report." |
| Page notice (B7) | The texts in section 8 |
| Send status `sharing-stopped` | Blood panels, Sent off this PC: "Stopped: sharing was stopped during the check". Health page shares list: "The pages may have been sent once; sharing was stopped during the check, so no further attempt was made and nothing was saved" |
| Send status `review-changed` | Blood panels, Sent off this PC: "Saved nothing: the report was read again during the check". Health page shares list: "Sent; the report was read again during the check, so nothing was saved" |
| Check summary figures | "Saved as machine-checked", "To enter by hand", "Read by AI only, waiting for your review", "Pages sent {n} of {total}" (existing figures, renamed for `scan-strict`) |

**By-hand reasons, one per outcome (B5):**

| Outcome | Reason shown |
|---|---|
| `value_mismatch`, `unit_mismatch`, `range_mismatch`, `flag_mismatch`, or `date_mismatch` (the date was not agreed) | "The two readings did not agree on the {field}." `{field}` is one of "value", "unit", "printed range", "printed flag" or "collection date" |
| `duplicate` | "One reading found this test more than once on this page." |
| `local_only` | "Only the reading on this PC found this row." |
| `unrecognised` | "The test name did not match a known test." |

The duplicate notice (F-m11) appears on the result view. It is shown when a test has, on the same date, one result entered by the owner and one saved as machine-checked (R5).

- Missing, zero and out-of-range values keep their existing distinct presentation.
- Flags shown are only the report's printed flag (`printed_flag`) and this PC's placement against the printed range, as today.

## 7. Consent, egress and spend

**What leaves the PC: unchanged from ADR-014.**
- The same page images go out: at most `RENDER_MAX_PAGES` = 16 pages, 2,000 px on the long side, 12 MB in total.
- The same per-request `consent: true`, the same egress record (document, time, model, pages), the same provider policy and the same single host.
- The prompt gains one instruction and one schema field, which contain no owner data.
- No Tesseract text, value or candidate is sent. A canary test enforces this (11.3).
- The SHA-256 of each page image sent is recorded in the local egress log (C5). It is not sent.
- Agreement mode adds no request. One owner action still means one send, retried at most once. The retry is not sent once "Stop all sharing" is on (4.2).

**Caps.** The lab cross-check has no dollar cap (HD15: its cost is "not recorded"). Its bounds are per send:
- 16 pages;
- `MAX_OUTPUT_TOKENS` = 16,000;
- at most 2 attempts;
- one owner action per document;
- the key-side credit limit the owner may set at OpenRouter (CONTAINER_PLATFORM §4.10).

This design does not change any of them.

**Cost per page.** The estimate uses these inputs:
- Prices for `anthropic/claude-opus-5.5` are $4 input and $20 output for most listed providers. Some providers list $4.40/$22, and one tier lists $8/$40 ([model page](https://openrouter.ai/anthropic/claude-opus-5.5)). The figures below use $4/$20, with the $8/$40 upper bound in brackets.
- Claude 4.7 and later models use the high-resolution tier: up to 2,576 px on the long edge and 4,784 visual tokens, at ⌈w/28⌉ × ⌈h/28⌉ tokens ([vision docs](https://platform.claude.com/docs/en/build-with-claude/vision)).

| Item | Tokens | Cost |
|---|---|---|
| A4 page at 2,000 px (1,413 × 2,000) | 51 × 72 = 3,672 | $0.015 ($0.029) |
| US Letter page at 2,000 px (1,545 × 2,000) | 56 × 72 = 4,032 | $0.016 ($0.032) |
| Prompt, schema and page labels, per request (estimate) | about 1,000 | $0.004 ($0.008) |
| Output, about 96 tokens a row including the new flag field (estimate) | 15 rows: 1,440 | $0.029 ($0.058) |
| **Typical page of 15 results** | | **about $0.05 ($0.10)** |
| Of which the new `flag_as_printed` field (about 6 tokens a row) | 90 | about $0.002 (4 %) |
| **Worst case per send (existing bounds)**: 16 Letter pages + 16,000 output tokens, per attempt; at most 2 attempts | 65,500 in, 16,000 out | $0.58 per attempt, **$1.16 per send** ($2.33) |

## 8. Pages read

- **Data.** `ocr_pages_read` and `ocr_pages_total` come from `remote_ocr_reading` (F3). The Windows script reports no total, so on the host the notice appears only when the text layer's page count is known.
- **Notice (B7).** The review and document views show one of these whenever `read < total`, whether the page cap or the time budget stopped the reading:
  - default: "Only the first {read} of {total} pages were read on this PC, so this PC has no readings of its own for {rest}. Enter those values by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review."
  - `read = 1`: "Only page 1 of {total} was read on this PC, so this PC has no readings of its own for {rest}. Enter those values by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review."
  - `read = 0`: "No pages of this file were read on this PC, so no values read on this PC are listed here. Enter them by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review." (In the other two, `rest` is "page {total}" when one page is left, otherwise "pages {read+1} to {total}". All three as shipped and signed by health-safety in HS-BATCH-3 rechecks 3 and 4, 12 Dec 2026.)
- **Check summary.** The existing "Values on the pages that were not sent were not checked." stays.
- **Doc fix.** CONTAINER_PLATFORM §8.1 "Page cap" is corrected to match the code: first `OCR_MAX_PAGES` pages read, total reported (OCR-AGREE-11).

## 9. Failure modes

| Failure | Behaviour |
|---|---|
| AI check not configured, render failure, provider failure, timeout, invalid JSON, `finish_reason: length` | Existing `CrossCheckFailure`. The send is closed as failed, nothing is saved, and by-hand rows remain |
| `ocr-render` restarting or down | The client polls for readiness for about 10 s (10.2), then fails with `render-failed`. **Nothing is sent** and nothing is saved |
| `PHI_OCR_RENDER_URL` missing in container mode | Tesseract is not used; the engine falls back to `none`, with reason code `ocr-render-missing` (3.1) |
| Both readings make the same misread | Saved as machine-checked. Bounded by the corpus gate (11.4). Labelled, removable, with the source page linked (R1) |
| Model omits flags | Every flagged row goes by hand (safe direction). Recall is reported by the gate run |
| Model reads a flag that Tesseract misses (F5) | `flag_mismatch`, typed by hand |
| Footnote marker read as a digit by one reading | Disagreement: `_prepare` turns the marker into a space, and whitespace inside a number never agrees (H1) |
| The two readings imply different number styles, and the value is ambiguous (`1.250`) | Not saved, typed by hand (M2) |
| Prompt injection printed on a page | The model's output must still match what Tesseract read on the page to be saved |
| Compromised `ocr` service (RC19) | It can shape the Tesseract text, but not the page images the AI reads, which come from the single-use `ocr-render` (C1). Section 10 |
| The owner typed a value by hand, then runs the check | The agreed row is saved as well, giving two results for one test and date (R5). The off-state text (B6) tells the owner to run the check first, and the duplicate notice (F-m11) flags both results |
| "Stop all sharing" on before the send | 403 `sharing_stopped`. Nothing is rendered or sent, and no send is logged |
| "Stop all sharing" turned on after the first send | No retry. The send is closed as `sharing-stopped`, 403 `sharing_stopped_during`, and nothing is saved. The first send may have reached OpenRouter |
| Stored review read again under another rule while the check ran | The send is closed as `review-changed`, 409 `REVIEW_CHANGED_DETAIL`, and nothing is saved. The pages were sent |
| Re-run of the check | Replaces the record. Saved results stay (existing) |
| `PHI_OCR_ENGINE` changed after upload | The rule follows the stored review, so Tesseract rows stay by-hand |
| Rows on pages Tesseract did not read | `model_only` drafts (ADR-014) or typed by hand |

## 10. Security and privacy

The security review OCR-AGREE-02 (12 December 2026) has these parts, all accepted by the lead:
- the RC19 verdict, **accept with conditions C1–C5**;
- findings H1, M2–M4 and L1–L4.

H1, M2, M3, L1, L2, L3 and L4 are built into section 3 and 4.2. M4 is in 11.4.

### 10.1 Egress

- Unchanged in content (section 7). The canary test proves that no local OCR text reaches the request body.
- The SHA-256 of each page image sent is recorded locally (C5). The hashes are not sent.

### 10.2 RC19 verdict: accept with conditions C1–C5

**The problem.** A parser exploit inside `ocr` could tamper with concurrent or later requests until the process restarts (CONTAINER_PLATFORM §17). Before this design, the same service rendered the AI's page images and produced the Tesseract text, so a compromise could make both readings agree on a false value.

**C1. Single-use render service.** Required before agreement mode is switched on for real data.
- New Compose service `ocr-render`:
  - the same `phi-ocr` image and the same hardening as `ocr`;
  - its own tmpfs;
  - its own internal network, `ocr-render-net`, shared only with the dashboard;
  - no secrets and no volumes.
- It runs `uvicorn --factory api.ocr_service:create_app --limit-max-requests 1` with `init: true` and `restart: unless-stopped`. **Every render runs in a fresh process and a fresh container.** Its tmpfs is recreated on restart, so an exploit in one PDF cannot affect any later render.
- **Healthcheck.** A process check (the uvicorn process is present), not an HTTP check, because an HTTP request would use up the single allowed request.
- **Routing.** Only `render_pdf_pages` goes to it, through `PHI_OCR_RENDER_URL` (`http://ocr-render:8080`). Text and OCR stay on `PHI_OCR_URL`.
  - The service should refuse every path but `/v1/render` when `PHI_OCR_ROLE=render`.
  - `ocr` should refuse `/v1/render` when `PHI_OCR_ROLE=ocr`.
  - This is defence in depth against a misrouted call.
- **Client readiness.** The dashboard client polls for readiness for about 10 s (connect retries every 0.5 s) before each render, because the container is restarting after the previous request. When that fails, the result is `render-failed` and nothing is sent.
- **Cost.** About 256 MB of memory; `pdftoppm` peaked at 89 MiB in CONT-12.
- **Restart policy.** Docker documents that a restart policy only takes effect after a container has started successfully, which it defines as running for at least 10 seconds ([Docker restart policies](https://docs.docker.com/engine/containers/start-containers-automatically/)). The C3 rehearsal must therefore measure restart latency for back-to-back renders. If restarts are delayed or not taken, CONT-14 may keep the container alive until 10 s after start before it exits, and serve no request in that time; the delay serves no request, so it adds no exposure.

**C2. Policy test for `ocr`.** A Compose policy test (CONT-14) asserts, on the effective configuration (`docker compose config`):
- `ocr`'s command includes `--limit-max-requests <N>`;
- `init: true`;
- `restart: unless-stopped`;
- the healthcheck interval;
- the same for `ocr-render`, with `--limit-max-requests 1` and the process healthcheck.

**Documented bound.** A compromise of `ocr` can affect at most the next N − 1 requests (N is the value CONT-14/16 fixes; 50 was recommended). It cannot outlive the container: with `init: true`, when uvicorn exits the container stops, every process in it ends, and Docker starts a fresh one with a new tmpfs. The bound is a count of requests, not a time. An idle compromised process receives nothing to tamper with. A hung process is detected within the healthcheck interval × retries.

**C3. Rehearsal check (CONT-16).**
- **`ocr`:**
  1. Inside the container, as UID 10007, start a sleeper with `setsid` (for example `setsid sleep 86400`).
  2. Send N requests.
  3. Check that the restart count (`docker inspect -f '{{.RestartCount}}'`) rises and the sleeper is gone.
- **`ocr-render`:** the same, after a single request.
- **Evidence** goes in STATUS.md before agreement mode is switched on.

**C4. ADR-014 already bypasses the owner check.**
- This was true before this design: in container mode, ADR-014 agreed rows were already saved without the owner checking them, whatever the OCR engine.
- RC19's listed control, "the owner confirms every value", therefore never held for agreed rows.
- The lead will correct CONTAINER_PLATFORM §8.1, §13 and §17 to say so.

**C5. Forensics.**
- Every value saved under the rule stays listable and labelled by `agreement = 'scan-strict'`.
- The egress log records the SHA-256 of each page image sent (`egress_log.page_sha256`, 5.1).
- After an incident, the lead can tell which images left the PC and match them to a re-render of the stored PDF.

### 10.3 Other

- **Untrusted output.** Model rows and Tesseract text stay untrusted input. Existing caps, NUL stripping and field limits apply.
- **Logging.** Counts and outcome codes only, as today. No values are logged.

## 11. Test strategy

### 11.1 Probe done in this design (read-only)

`python -I -c` on `panel_crosscheck.values_agree` and `units_agree` from `src/`, exit 0. The results are in F1. Also `units_agree("mIU/L", "mlU/L")` is False, and `units_agree("µg/dL", "ug/dL")` is True.

### 11.2 Unit tests (no network, synthetic)

**`ocr_agreement`.** Every row of the tables in 3.3 and 3.4, plus:
- comparators and signs (L2);
- worded values;
- non-numbers with digits (L2);
- a flag of one character against none;
- an unusable flag against an unusable flag (L1);
- the full-width map;
- superscript footnotes, through `_prepare` (H1);
- Arabic-Indic and superscript digits never matching `\d` (`re.ASCII`);
- whitespace inside numbers and ranges (H1);
- style taken from both readings, including a disagreement (M2);
- the saved mark under the swap allowance (L4).

**`compare` with `rule`.**
- The outcome order (value, unit, range, flag).
- Duplicates are never `agree`.
- `value-unit` documents never produce the new outcomes, and their values are judged by 3.3 (M3).
- Existing tests that expected the loose rule (`5,500` = `5500`) change to expect disagreement. Every other existing test passes unchanged.

**Review.**
- By-hand rows carry no value fields.
- Approving one returns 409.
- Saved rows still show their values.
- The rule comes from the stored review, not the environment.
- Re-judging in `_review_candidates` uses the stored `agreement_rule` (L3).

**`openrouter_client`.**
- The schema lists `flag_as_printed`.
- Null, valid and over-long flags are parsed.
- `cost` is read from `usage.cost`, and is `None` when absent.

**`ocr_dispatch` and `ocr_service` client.**
- The container default is `none` (OCR-AGREE-01).
- `tesseract` without `PHI_OCR_RENDER_URL` falls back to `none` (C1).
- Render calls go only to `PHI_OCR_RENDER_URL`, with the readiness poll.
- The role restriction refuses misrouted paths.
- `_inspect_remote` stores `ocr_pages_read` and `ocr_pages_total`.

### 11.3 Store and route tests

- **Both stores.** `record_crosscheck` under `scan-strict` saves only `agree`, with `agreement = 'scan-strict'`, and stores the new counts and item columns.
- **Egress.** The egress record holds one `page_sha256` per page sent, computed before the send (C5).
- **Schema.** Tests on 0014's CHECKs, including an `agreement` with `verification = 'owner'` refused, and `page_sha256` with the wrong length refused.
- **Canary.** A synthetic Tesseract-only token, for example the value `987,6` on a test the fake model does not return, is absent from every outbound request body.
- **Consent.** The existing consent and category gates pass unchanged.

### 11.4 Corpus gate (the acceptance for switching on)

`ocr_eval` and the generator gain the following.

1. **Range scoring.** `range` is scored with `ocr_agreement.range_token` (F4). A `range_exact` column keeps the old character-exact count, so CONT-12 stays comparable.
2. **Footnote variant (H1).** `generate.py --footnotes` writes a seventh scan variant: the same 60 reports, with superscript footnote markers after some values and ranges (`0,9¹`), at 300 dpi and rotation 0. That makes 60 scans and 101 pages. Its truth is the value without the marker. It is generated before the gate run.
3. **Agreement engine.** `agree:<ocr-spec>+<reader>`. The OCR side is `pipeline` (the dashboard path, `inspect_pdf_path`) or any Tesseract spec. Readers:
   - `oracle`: the generator's truth as a transcription. **Expected: 0 wrong values accepted.**
   - `echo`: Tesseract's own candidates as the transcription. **Expected: wrong values accepted equal Tesseract's own** (155 on the 360 scans). This shows that independence carries the weight.
   - `recorded:<file>`: a recorded vision transcription per scan (item 4).
   
   For each engine it reports:
   - rows accepted;
   - **wrong values accepted**;
   - wrong accepted in any compared field;
   - accepted recall against the truth;
   - by-hand rows and AI-only rows;
   - date agreement.
   
   **Flags (security L1).** An accepted row with no flag, where the truth prints one, counts as wrong in the flag field.
4. **Recorder (M4).** It has two steps.
   - **`render`**, inside `phi-ocr` with `--network none`.
     - It draws every scan with `pdf_render_poppler` at the production caps.
     - It writes a **render manifest**: the corpus seed, the generator version, and the SHA-256 of every page image.
   - **`transcribe`**, on the host.
     - It **refuses to send without a render manifest**, and refuses any image whose hash is not in the manifest. Only the synthetic corpus can leave the PC this way.
     - It reads the key **only from a key file** named by `--key-file`. It never reads `.env` and never prints or logs the key.
     - It prefers a **separate OpenRouter key, capped at $40 at OpenRouter**, over the lab key.
     - It sends one production request per scan, with the production prompt, model and provider policy, through `openrouter_client.transcribe`.
     - It writes a **count-only send log**: scan ID, pages, requests, status and cost. No content.
     - It counts a missing `usage.cost` as that request's worst case.
     - It stops when recorded spend plus the next request's worst case would pass `--budget-usd`.
     - It runs in stages (`--reports`, `--variants`) and prints counts and spend only.
   
   **Output.** `tests/fixtures/ocr_synthetic/transcriptions/<model>-<date>.json.gz`:
   - synthetic only;
   - holds the model, the renderer version, the manifest hash, and the per-scan rows and cost;
   - **no response headers, generation IDs or request IDs**.

**Gate (`agree:pipeline+recorded:<file>`):**
- On the 360 scans:
  - **wrong values accepted ≤ 1**, the Windows baseline on the same corpus (required, lead's rule);
  - **wrong accepted in any compared field ≤ 1** (L5, accepted). An accepted wrong unit, range or flag is saved just as silently.
- On the 60 footnote scans: **0 wrong values accepted** (H1).

Accepted recall, by-hand rows, AI-only rows and the measured cost per page are reported for the owner. They are not part of the gate.

If the budget stops the run before the gate is complete, the gate is **not measured**, which is not a pass.

**Staging and estimate.**
- **Stage 1:** reports 1–20 (120 scans, about 204 pages, estimated $6–12). If more than 1 wrong value is accepted, stop: the gate has failed.
- **Stage 2:** the footnote variant (60 scans, 101 pages, estimated $3–6). Any wrong value accepted stops the run.
- **Stage 3:** the remaining 240 scans.
- **Estimate for all 707 pages:**
  - input about 3.0 M tokens, $12 ($24);
  - output about 0.44 M tokens, $9 ($18);
  - **total about $21 ($42)**.
- **Budget.** The hard budget is $40, the key's cap. At the highest listed price the last stage may not fit. The run then stops, and the lead decides whether to finish it with the owner's agreement.

### 11.5 Browser and review

A throwaway harness per CLAUDE.md, at 320 and 1280 px, checks:
- by-hand rows without values;
- the 409 message;
- labels, with each section 6 text compared verbatim;
- the three page notices;
- the off state;
- the `scan-strict` range and flag lines, with a range and without one;
- the duplicate notice;
- the AI-draft flag label.

Then health-safety review of the shipped copy, independent QA and code review.

### 11.6 Rehearsal (C2 and C3)

- **C2.** The Compose policy test passes on the effective configuration of the rehearsal stack.
- **C3.** The sleeper check passes for `ocr` (after N requests) and for `ocr-render` (after 1 request).
- **Restart latency.** The latency of `ocr-render` is measured for two renders 1 s apart and for ten in a row. Each must be served within the client's 10 s readiness poll, or CONT-14 applies the minimum-lifetime option in 10.2.

## 12. Operability

- **Switch.** `PHI_OCR_ENGINE` in the dashboard environment.
  - The container default becomes `none` (L7).
  - Agreement mode is on only when all three hold: the engine is `tesseract`, `PHI_OCR_RENDER_URL` is set (C1), and the AI check is set up.
- **`ocr-render`.**
  - It restarts after every render by design.
  - `/system` must show it as healthy while it restarts, and must not count those restarts as failures (CONT-14).
  - A failed restart shows as the existing "not reporting" state.
- **`/system`.** No new section. The existing OCR health and spend rows apply.
- **Finding agreed results.** `agreement = 'scan-strict'` on `lab_result` lists every value saved this way, by document. `egress_log.page_sha256` lists what was sent (C5).

## 13. Migration

- `0014_ocr_agreement.sql` is forward-only and additive. It changes no existing row and is applied by `migrate` on the next update.
- The JSON store needs no migration.
- From this code on, every cross-check uses the strict value rule (M3). Text-layer documents may therefore save slightly fewer rows automatically. Their saved results do not change.
- The owner's Windows host gets the full `scan-strict` rule for its OCR documents when it next runs this code (L1).

## 14. Rollback

| To undo | Do this |
|---|---|
| Agreement mode | Set `PHI_OCR_ENGINE=none` and recreate the dashboard so it reads the changed `platform.env` (`docker compose ... up -d --no-deps --wait dashboard`, see the cutover runbook; a restart from `/system` keeps the old environment and does not apply it). No new Tesseract candidates are made. Stored Tesseract rows stay by-hand, because the rule follows the stored review. Removing `PHI_OCR_RENDER_URL` has the same effect in container mode |
| `ocr-render` | Stop and remove the service. Without `PHI_OCR_RENDER_URL`, Tesseract falls back to `none`, and in container mode the cross-check cannot render (`render-failed`, nothing sent). To keep the AI check on text-layer and `none` documents without `ocr-render`, the lead may route render back to `ocr` by configuration; agreement mode then stays off |
| Values saved by agreement | List them by `agreement = 'scan-strict'`. Each stays removable from the result view, with its source page linked |
| The flag field in the prompt | Remove the line and the schema field. `model_draft.printed_flag` returns to NULL for new drafts |
| The code | Before running older code, delete the `document_crosscheck` rows with `agreement_rule = 'scan-strict'` (the owner re-runs the check later), because older code does not know the new outcomes. The 0014 columns may stay; older code ignores `page_sha256`. Dropping the columns is a later forward migration, with the owner's agreement |

## 15. BUILD task graph

Write paths are disjoint within each parallel wave. All tasks use synthetic data only and make no live-service calls. Base: the integrated tree after CONT-11/12.

| ID | Role | Depends on | Writes | Acceptance | Validation |
|---|---|---|---|---|---|
| OCR-AGREE-01 | backend-engineer | none | `src/api/clinical_exams.py` (`ocr_engine` only), `tests/unit/test_ocr_dispatch.py` | Container-mode default is `none`; `PHI_OCR_ENGINE=tesseract` still selects Tesseract; Windows default unchanged | `uv run --locked pytest -q tests/unit/test_ocr_dispatch.py`; `uv run --locked ruff check src/api/clinical_exams.py tests/unit/test_ocr_dispatch.py` |
| OCR-AGREE-02 | security-engineer | none | read-only | **Done 12 December 2026.** RC19 accepted with C1–C5; findings H1, M2–M4 and L1–L4; all accepted by the lead and applied in revision 3 | Report |
| OCR-AGREE-03 | health-safety-reviewer | none | read-only | **Done 12 December 2026**, signed with changes, applied in revision 2 | Report |
| OCR-AGREE-04 | ai-engineer | none | `src/api/ocr_agreement.py` (new), `tests/unit/test_ocr_agreement.py` (new) | Every table row in 3.3 and 3.4 is a test. **H1** (`_prepare`, full-width map, no NFKC, `re.ASCII`, whitespace inside numbers), **M2** (style from both readings), **M3** (one value rule for every document), **L1** (unusable flag), **L2** (signs, non-numbers with digits). Pure module, no I/O | `uv run --locked pytest -q tests/unit/test_ocr_agreement.py`; `uv run --locked ruff check src/api/ocr_agreement.py tests/unit/test_ocr_agreement.py` |
| OCR-AGREE-05 | ai-engineer | 03 | `src/api/openrouter_client.py`, `tests/unit/test_openrouter_client.py` | 5.2: field, schema, over-long marker, `cost`; existing tests pass | `uv run --locked pytest -q tests/unit/test_openrouter_client.py` |
| OCR-AGREE-06 | database-engineer | 04 (outcome names) | `src/api/localdb/migrations/0014_ocr_agreement.sql` (new), `src/api/localdb/clinical_store.py`, `tests/integration/localdb/test_clinical_store.py`, `tests/integration/localdb/test_schema.py` | 5.1, including `egress_log.page_sha256` (C5). The store mirrors the CHECKs. `record_crosscheck` writes the rule, counts, item columns and `agreement`. `log_egress` writes the hashes. The migration replays on an empty database and on a 0013 one | `uv run --locked pytest -q tests/integration/localdb/test_clinical_store.py tests/integration/localdb/test_schema.py tests/integration/localdb/test_migrate_schema_option.py` (needs the STORAGE-02 PostgreSQL harness) |
| OCR-AGREE-07 | backend-engineer | 01, 04, 05, 06 | `src/api/panel_crosscheck.py`, `src/api/personal_clinical.py`, `src/api/clinical_exams.py` (`_inspect_remote`, `ocr_engine` precondition, `_renderer` and `_can_render` only), `src/api/ocr_service.py` (render client, `PHI_OCR_RENDER_URL`, readiness poll, `PHI_OCR_ROLE`), `tests/unit/test_panel_crosscheck.py`, `tests/unit/test_clinical_crosscheck.py`, `tests/unit/test_personal_clinical.py`, `tests/unit/test_clinical_ai_drafts.py`, `tests/unit/test_ocr_dispatch.py`, `tests/unit/test_ocr_service.py` | 3.1, 3.5, 4.1, 4.2, 5.3. **L3** (stored rule on re-judging), **L4** (saved mark), **C1 client routing**, **C5** hashes computed before `log_egress`, in both stores' callers. By-hand redaction and 409; JSON-store parity; page counts stored; canary test (11.3) | `uv run --locked pytest -q tests/unit/test_panel_crosscheck.py tests/unit/test_clinical_crosscheck.py tests/unit/test_crosscheck_urine.py tests/unit/test_personal_clinical.py tests/unit/test_clinical_ai_drafts.py tests/unit/test_ocr_dispatch.py tests/unit/test_ocr_service.py` |
| OCR-AGREE-08 | frontend-engineer | 03, 07 | `src/api/panels_ui.js`, `src/api/panels_ui.html`, `src/api/clinical_ui.js`, `src/api/clinical_ui.html`, `tests/unit/test_panels_page.py` | Section 6 copy as signed off; by-hand rows with no value inputs pre-filled; page notices; 320 and 1280 px | `uv run --locked pytest -q tests/unit/test_panels_page.py`; throwaway browser harness (CLAUDE.md); `uv run --locked python -B scripts/verify_slice.py --browser` |
| OCR-AGREE-09 | ai-engineer | 04, 05 | `src/api/ocr_eval.py`, `tests/unit/test_ocr_eval.py` (new), `tests/fixtures/ocr_synthetic/generate.py` (footnote variant) | 11.4 items 1–4, with **M4** in full (manifest refusal, key file only, count-only send log, worst case for a missing cost, budget stop, no headers or IDs in the output) and the **L1** flag scoring. `oracle` gives 0 and `echo` equals the Tesseract count on a small generated corpus. Recorder refusals and the budget stop are tested with a fake transport | `uv run --locked pytest -q tests/unit/test_ocr_eval.py`; in `phi-ocr:check`: `python -I tests/fixtures/ocr_synthetic/generate.py --out /corpus --footnotes` and `python -m api.ocr_eval --corpus /corpus --engine agree:pipeline+oracle --engine agree:pipeline+echo --markdown` |
| OCR-AGREE-10 | lead, with owner under O1; ai-engineer replays | 07, 09, O1 | `tests/fixtures/ocr_synthetic/transcriptions/*.json.gz`, `tests/fixtures/ocr_synthetic/RESULTS.md` (new section) | Stages 1–3 within the $40 key cap. Gate of 11.4 passes on the 360 scans and on the footnote set. Cost per page measured. Send log holds counts only | `python -m api.ocr_eval render --corpus /corpus --out /pages` (`--network none`); `uv run --locked python -m api.ocr_eval transcribe --pages <dir> --manifest <dir>/manifest.json --key-file <path> --out <file> --budget-usd 40 --reports 20` (owner-authorised); `python -m api.ocr_eval --corpus /corpus --engine agree:pipeline+recorded:<file> --markdown` |
| OCR-AGREE-11 (with CONT-14) | devops-engineer | 10 (gate passed), 02, G2 | `compose.platform.yaml` (`ocr-render`, `ocr-render-net`, the `ocr` command), `containers/platform/platform.env.example`, `tests/unit/platform/test_compose_policy.py` (new or CONT-14's existing policy test), CONTAINER_PLATFORM §8, §8.1, §13 and §17 (lead-assigned edit, C4), runbook line | **C1** service as in 10.2. **C2** policy test. **C3** rehearsal evidence in STATUS.md. `PHI_OCR_ENGINE=tesseract` and `PHI_OCR_RENDER_URL` documented as the switch. §8.1 page-cap text fixed (F3). `/system` treats `ocr-render` restarts as healthy | `uv run --locked pytest -q tests/unit/platform/test_compose_policy.py`; `docker compose -f compose.platform.yaml config`; the C3 rehearsal commands; `uv run --locked python scripts/validate_framework.py` |
| OCR-AGREE-12 | qa-engineer, then code-reviewer and security-engineer (re-review) | 07, 08, 09, 11 | qa: assigned test paths only; reviewers read-only | Independent acceptance of the 4.3 states, 409, labels and rollback. Security re-review confirms C1–C5, H1, M2–M4 and L1–L4 as built. No Critical or High open | All required local checks in CLAUDE.md on the integrated revision |

- **Waves.**
  1. {01, 04}; 02 and 03 are done.
  2. {05, 06}; 06 needs only the outcome names from 04.
  3. {07}.
  4. {08, 09} in parallel.
  5. 10.
  6. 11 with CONT-14.
  7. 12.
  
  Agreement mode is switched on for real data only after 11 (C1–C3) and 12 pass G2.
- **Shared files.**
  - `clinical_exams.py` is written by 01 and then 07, in sequence. 07 touches only the functions listed.
  - `ocr_service.py` is written only by 07.
  - `compose.platform.yaml` is written only through CONT-14.

## 16. Risks

| ID | Risk | Mitigation |
|---|---|---|
| R1 | Correlated misreads: a faint decimal comma in a poor scan is dropped by both readings | Gate on 360 scans, including JPEG q60 and rotation, plus the footnote set. Results are labelled and removable. The `echo` reader shows the dependence explicitly |
| R2 | RC19: a compromised `ocr` service shapes a reading | C1: the AI's images come from a single-use `ocr-render`, so one compromise cannot shape both readings. C2 and C3 bound `ocr` and test the bound. C5 gives forensics |
| R3 | Low recall: flags (F5), range wording and spacing differences send many rows to entry by hand | Reported by the gate, not hidden. Improving Tesseract flag reading is a follow-up, measured with the same tool. Safe direction |
| R4 | The synthetic corpus is not the owner's real layouts | The first real use is a supervised check of one owner-chosen document (ADR-014 live-check rule). Agreed rows stay listable |
| R5 | Duplicate results when the owner types a value and later runs the check | The off-state text (B6) says to run the check first, and the duplicate notice (F-m11) shows both results. Linked typed entry (the L4 follow-up) removes the cause |
| R6 | Price or model change alters the cost | Costs are estimates. Measured cost is recorded in RESULTS.md. Key-side credit limit |
| R7 | Dense long reports overflow `MAX_OUTPUT_TOKENS` and the check fails | Existing behaviour, now about 4 % more output per row. Reported as a provider error, with nothing saved |
| R8 | Ask me indexes scanned-PDF text, including Tesseract errors (ASK_ME C12) | Out of scope; flagged to the lead. Ask me labels it machine-read |
| R9 | The live measurement uses an OpenRouter key | O1: a separate key capped at $40 at OpenRouter, read only from a key file by the recorder, never from `.env`. The render manifest stops anything but the synthetic corpus from being sent (M4) |
| R10 | `ocr-render` restart latency makes the check slow or fail | Readiness poll of about 10 s; measured in C3; CONT-14 minimum-lifetime option; a failure sends nothing |
| R11 | The stricter value rule (M3) saves fewer text-layer rows automatically | Only rows whose two readings differ in a mark on a three-digit group, or in spacing inside a number, are affected. These are then typed or approved by the owner. Safe direction |

## 17. Decisions

**For the lead.** The owner's standing approval covers designs.
- **The lead accepted every recommendation, L1–L7, on 12 December 2026.**
- **Revision 3.** The lead accepted all findings and conditions of the security review OCR-AGREE-02. This amends L1 (with M3) and settles L6 (C1–C5).

| ID | Decision | Options | Decision and status |
|---|---|---|---|
| L1 | Scope of the strict rule | (a) every OCR-read document, Windows and Tesseract; (b) Tesseract only | **(a)**, accepted. **Amended by M3:** the strict value rule (3.3) applies to every document, text-layer included. The full `scan-strict` rule (range and flag too) applies to OCR-read documents, and optionally to text-layer documents with an invisible-text hint |
| L2 | Show the two readings for by-hand rows | (a) read-only, labelled, in the check details; (b) hide numbers | **(a)**, accepted |
| L3 | AI-only rows on scanned documents | (a) ADR-014 AI drafts, unchanged; (b) by hand too | **(a)**, accepted |
| L4 | By-hand entry path | (a) existing **Add result** form, unlinked; (b) new typed entry linked to the document and page | **(a)** now, (b) as a follow-up; accepted |
| L5 | Gate | (a) wrong values ≤ 1; (b) also any compared field ≤ 1 | **(b)**, accepted. Revision 3 adds 0 wrong values on the footnote set |
| L6 | RC19 under agreement | (a) accept with `--limit-max-requests` and labels; (b) separate render service | **Settled by OCR-AGREE-02: accept with C1–C5.** C1 is option (b), a single-use `ocr-render`, required before real data. C2 and C3 cover (a) for `ocr` |
| L7 | Container default engine | (a) `none`, enabled explicitly; (b) `tesseract` | **(a)**, accepted |

Health-safety review OCR-AGREE-03 signed the design with changes B2, B3, B5, B6, B7, B9, B10 and F-m11, applied in revision 2.

**For the owner** (status: **pending**):

| ID | Decision | Recommendation |
|---|---|---|
| O1 | Authorise one live run of the vision model on the **synthetic** corpus.<br>• **Cost:** 420 scans (360 plus the footnote set), estimated $21 ($42 at the highest listed price).<br>• **Key:** prefer a **separate OpenRouter key with a $40 limit set at OpenRouter**, over the lab key.<br>• **How the key is read:** the recorder reads it **from a key file** named by `--key-file`, never from `.env`. It never prints or logs it.<br>• **What can be sent:** the recorder sends only images listed in the render manifest of the synthetic corpus.<br>• **Who runs it:** either the owner runs the `transcribe` command, or the owner authorises the lead to run it with the key read only by the program.<br>• The charter authorises no spending | **Authorise**, with a separate key capped at $40. Without it agreement mode cannot pass its gate, and the containers stay on `none`. **Pending** as of 12 December 2026. OCR-AGREE-10 cannot start until the owner decides |

## 18. References (checked 12 December 2026)

- OpenRouter model page and prices, `anthropic/claude-opus-5.5`: https://openrouter.ai/anthropic/claude-opus-5.5
- OpenRouter usage accounting (`usage.cost` on every response): https://openrouter.ai/docs/use-cases/usage-accounting
- OpenRouter zero data retention: https://openrouter.ai/docs/guides/features/zdr
- Claude vision, resolution tiers and visual-token formula: https://platform.claude.com/docs/en/build-with-claude/vision
- Docker restart policies (policy takes effect after a successful start of at least 10 seconds; `unless-stopped`): https://docs.docker.com/engine/containers/start-containers-automatically/
- CONT-12 measurement: `tests/fixtures/ocr_synthetic/RESULTS.md`
