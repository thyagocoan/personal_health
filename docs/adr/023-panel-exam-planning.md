# ADR-023 · Plan next exams on Blood panels, with literature-mentioned intervals

**Status** Accepted, revision 2: owner approved at G1 on 12 December 2026, as relayed by the Engineering Lead: proceed, with the recommended answers. That approval covers the design and ED1–ED5 as recommended. Proposed on 12 December 2026.

Revision 2 applies the lead-accepted health-safety review EXAMS-00H (B2, ER1–ER6, A-6–A-11) and security items M7, L6 and L7. It also aligns the worker contract with ADR-021.

Design detail: [Panel exam planning](../architecture/PANEL_EXAM_PLANNING.md). Base revision `1e09e0e` on `local/dashboard-overview`.

## Context

The owner asked to move "Plan next exams" from the Medical records sidebar to Blood panels. Each test should show its last sample and the next one. A newly imported value should join the panel, with history and variation across all samples.

On the next-date method, the owner first asked for the system to recommend an interval from the research documents. The project rule forbids the system deciding when a test is due. The owner then chose **"Show evidence, I choose"**:

- the panel lists repeat intervals that publications in the library mention, with citations, labelled as found by AI;
- the owner picks one or types an interval, and the next date is the last sample date plus that interval;
- a test request's interval remains a source;
- nothing is pre-filled or picked, and a passed date is described neutrally.

What the code showed:

- The checklist is built from test requests.
- The owner's interval is stored per request item, so a newer request hides it.
- Next dates are derived on read.
- Panels list saved results only. Pending values exist only as per-document review candidates.
- AI summaries block schedule and test-timing wording.
- Research migrations end at `0006_chat`. The lead has fixed the new numbers: research `0007_exam_intervals.sql`, health `0012_exam_plan.sql`.

## Decision

1. **Move.**
   - The checklist, clinician questions and calendar download become a Plan next exams section on Blood panels. Under ED1 the appointment reminder moves too.
   - Medical records keeps a link card and redirects `#followup-title`.
   - No stored row is copied, rewritten or deleted.
2. **Per-test row.**
   - Last sample: value, the report's own range and flag, date and check label.
   - Next date, with its source and the states `upcoming`, `today`, `passed` ("Date passed"), `date_used`, `no_sample` and `none`.
   - A request source always shows the request title, date, page and verbatim phrase, at both widths (ER6). The source line and "When to test is your clinician's decision." are never hidden (A-9).
   - Passed dates are never counted, badged, tiled or reordered (ER5).
   - Details list every saved sample, with the change from the previous and the first comparable sample, absolute and %. % appears only in the details (A-8).
   - Changes are computed only within one folded unit and only for plain numbers. Exclusions are always stated. Differing printed ranges carry a note (ED3).
3. **Owner plan per exam.**
   - A new `health.exam_plan` table (migration `0012_exam_plan.sql`) and a SQLite twin are both built, because SQLite stays the test and default backend under ADR-021. The plan holds one of four modes: an interval you set, an interval chosen from a publication (stored with a snapshot of the quote and citation), a typed date, or "no next date".
   - Precedence: your plan, then your earlier per-request interval (read through, untouched), then the newest request's interval (ED2), then the panel's plan.
   - Your plan counts from the newest saved sample. Request intervals keep today's anchor.
   - The payload carries `set_on`, so a used typed date reads: "You typed the date … on …. A sample dated … was saved after that, so this date is no longer used. …" (ER3).
4. **Imports.**
   - Saved results (owner-approved, machine-checked or typed) join the history at once.
   - Pending values show as a pending line without the number.
   - Nothing marks a test "done": the next date is derived from the newest sample, so a new sample rolls it forward and deleting it rolls it back.
5. **Literature intervals.**
   - Step 10b of the research job, and `research_daily intervals`.
   - A local pre-filter on public text, then `anthropic/claude-haiku-5.5` under the existing zero-retention provider policy. The model returns verbatim quotes, a parser-checked interval, a population category and a statement type.
   - Trial records and animal or in-vitro items are never sent (A-7).
   - Validators reject the whole response on any failure. They include `negation-cue` (B2: no advise-against or insufficient-evidence statement is offered), `ambiguous-association` (ER2: test and interval in one sentence) and `population-span-missing` (ER1).
   - The prompt `interval_v1.txt` is drafted in the design's Appendix A. It needs health-safety sign-off before EXAMS-07.
   - Stored in `phi_research`: `interval_extraction` and `interval_mention`, migration `0007_exam_intervals.sql`, plus the `interval_extract` feature. Offsets locate every displayed span in the stored text (M7).
   - Shown per test, collapsed, topic-only, with no tallies, under a fixed notice that these are mentions and not a recommendation.
   - Order (A-6, M7): peer-reviewed first, then "Not curated", then preprints; then by indexed publication type; never by the AI's statement kind, which is only a secondary "(chosen by AI)" label.
   - The quote, interval and population span shown are read back from the source text, never taken from the model's strings (M7). They are built with text nodes, and links pass `safeUrl` (L7).
   - The About line comes before the interval, and the choose dialog repeats it (ER1).
   - Choosing needs a dialog with empty fields. The server snapshots the mention by ID.
   - A later retraction shows fixed text (ER4).
   - Off by default. A $0.50 daily sub-cap inside the existing caps (ED5).
   - Daily extraction runs as step 10b of `research.daily`. Backfill, re-extraction and dry runs run as kind `research.intervals` on `research-worker`, in group `research.index`. Progress is reported as integers, with `spend_microusd`. SIGINT finishes and records the in-flight request, then exits 2.
6. **Calendar.**
   - Only owner-chosen or clinician-written next dates become reminders. Chosen publication intervals use the existing "you set" text.
   - Typed dates become single events with a new fixed text.
   - Under ED4 the section links the health calendar file. `reminder.ics` stays served.
7. **API.**
   - `GET`, `PUT` and `DELETE /v1/clinical/exam-plan[/{exam_key}]`.
   - `GET /v1/research/topics/{topic_key}/intervals`.
   - New pure modules `exam_plan.py` and `exam_variation.py`.
   - A mention lookup and an item-status lookup injected by `local_sync`, so clinical code never opens `phi_research`.
   - Owner-app access logs stay off, because paths carry topic and exam keys (L6).

## Amends

| Record | Change |
|---|---|
| [ADR-016](016-research-layer.md) | Scoped exception to decision 6: AI may extract test-timing statements, only as verbatim quotes with a parser-checked interval, displayed without model prose. Adds a job step, two tables, a feature and a sub-cap. Ask AI and chat refusals are unchanged. |
| [ADR-005](005-medical-ai-safety.md) | Hosted extraction of public text into a quote-only schema; labels and validators as ADR-016 |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | New health table, three store contract methods and an additive `calendar_events()` key under the same-contract rule; `exam_plan` joins the clinical reset scope |
| [ADR-012](012-local-personal-records.md) | New sealed `exam_plan` table in the clinical SQLite file |
| [ADR-019](019-nutrition-meal-planning.md) | §6.1 C-1 gains one fixed text for a typed date; test reminders may be single events without `RRULE` |
| [ADR-018](018-health-page-and-research-chat.md) | None in substance. Exam plans are not added to what Phase B may share. |
| [ADR-021](021-container-platform.md) | Adds kind `research.intervals` to the §4.9 slot and the `research.index` group; one line in `job_modules.py` |

## Alternatives

| Alternative | Why not |
|---|---|
| The system recommends an interval from the literature | Forbidden by the health content rules; the owner chose "Show evidence, I choose" |
| Show a tally or consensus of mentioned intervals | A tally is a recommendation by another name |
| Model-written summaries of interval guidance | Model prose about test timing is what ADR-016 blocks; verbatim quotes can be checked |
| Extract only for the owner's tests | Tells the provider which tests the owner has (RT1) |
| Copy existing per-request intervals into the new table | Not needed; read-through is lossless and keeps rollback a code revert |
| Store "done" when a new sample arrives | Derived state already rolls forward and back correctly |
| Convert units to compare across labs | Conversions need per-analyte factors and invite silent errors; the owner asked for no silent comparison |
| Show pending values with their numbers | Puts unchecked numbers beside the history; today's panels do not |

## Consequences

- Planning lives on one page. Medical records shows a link.
- The owner's plan survives newer requests. A newer differing request is shown, not applied.
- Many tests will have no literature mentions, or only mentions about people with a condition, because national preventive guidelines are mostly not PubMed abstracts.
- About $4 once and $0.13 a month. Estimated, because the pre-filter pass rate is unmeasured.
- Two more research tables and one health table must stay in backup, reset and parity tests.
- `exam_plan` is plaintext under D1 and shows which tests the owner plans.

## Rollback

| To undo | Do this |
|---|---|
| UI | Revert the panels and records UI. The sidebar returns with every request item, status, legacy interval and question intact. |
| Plans | Older code ignores `exam_plan`; calendar entries that depended on it are cancelled by the feed. A later forward migration drops the table, only with owner agreement. |
| AI | `ai.intervals.enabled: false`, or revoke the job key. Optionally `research_daily purge-intervals`. Chosen snapshots remain. |

## Acceptance

- **Data.** Existing `followup_item`, `calendar_event`, `reminder` and SQLite `followup` rows are byte-identical before and after. Payloads match on SQLite and PostgreSQL.
- **Next dates.** Each precedence rule, anchor, state and the `date_used` rule have tests, including month ends and time-zone boundaries. A new saved sample rolls the next date forward; deleting it rolls it back.
- **Variation.** It never compares across units or non-numbers. Exclusions and differing ranges are stated, and decimals follow the printed values.
- **Pending.** Pending values show without numbers and do not move dates.
- **Extraction.** Every trap is rejected with its code, including the B2 negation traps in English, Portuguese and Spanish, the ER1 traps and the ER2 traps. Patterns are linear-time on pathological input, and sentences are capped (L7). Two synthetic owners produce identical OpenRouter traffic, and the job opens no `phi_local` connection. Caps and the sub-cap stop calls.
- **Intervals list.**
  - The route takes no value and is identical across owners. Retracted, hidden, trial-registry and animal items are absent.
  - An injected preprint ranks below a PubMed practice guideline. Displayed spans are located in the source text.
  - A log canary for topic and exam keys stays absent (L6).
  - No tally appears. No control is pre-filled.
  - Quotes are rendered with text nodes only.
- **Passed dates.** No count, badge, tile or state-based order appears anywhere (ER5).
- **Calendar.** There is no test name, quote or citation at any privacy level. Typed dates are single events. UIDs are stable across mode changes.
- **Browser and reviews.** 320 and 1280 px pass, light and dark, with the banned-word scan. Security, health-safety and code reviews pass with no open High.
