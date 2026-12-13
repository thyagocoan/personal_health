# ADR-020 · Medicines log, more Apple Health metrics, journal, planned and recorded training, workout report

**Status** Accepted by the owner on 11 December 2026 (G1) for the five features below: "everything is approved, please proceed with the implementation". The owner asked for the safer recommended defaults. Design questions OD1–OD8 are **lead decisions under owner approval** (11 December 2026), each adopted exactly as recommended. None is open. OD6 and OD7 are owner actions after the build. **Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01; the EXT-00 review). See [Amendment](#amendment-11-december-2026). Dispositions are in [HEALTH_PAGE_AND_CHAT §15](../architecture/HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026).

Design detail: [Health record extensions](../architecture/HEALTH_RECORD_EXTENSIONS.md). Base revision `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

The owner asked for:

1. a medicines and supplements log, entered from prescriptions, shown beside results and feeding the clinician summary, nutrition and chat safety, and the research pre-send check;
2. resting heart rate, HRV (SDNN), VO2 max, body mass, body fat, blood pressure, sleep stages and respiratory rate from Health Auto Export;
3. a dated notes and symptoms journal, encrypted, on the timeline, sent to AI only by Phase B selection;
4. planned versus done training, as counts and durations;
5. a count-only report of workouts kept as summary only, by reason.

What the code showed (read on 11 December 2026):

- Most of the metrics are already stored and shown for seven days. Blood pressure is never projected. Summary sleep stages live only in the encrypted archive. Units are shown as received.
- The TASK-031 clinician handoff belongs to the synthetic Docker workspace and cannot reach the companion's records.
- The training plan has no history.
- The workout backfill already separates five `summary_only` causes in code but reports one count.
- The pre-send check does not catch a non-catalogue medicine next to a number.

## Decision

1. **Medicines.**
   - `MedicineStore` on both backends: new `medicines.sqlite3`, and PostgreSQL `health.medicine` and `health.medicine_dose`.
   - Fields: kind, name, form, amount and schedule **as typed**, start and stop dates, notes, and an optional dose-date log that the owner enters (OD3).
   - Names, amounts, schedules and notes are application-encrypted (OD2). Dates, kind and form stay in the clear.
   - Nothing is parsed, checked, suggested, inferred or scheduled.
2. **Where medicines appear.**
   - A new `/medicines` page.
   - A collapsed **medicine lane** under result charts, with no automatic pairing of medicine and test (OD5).
   - Entries on a new **`/timeline`** page (OD5).
   - A local print view stands in for the clinician summary (OD1).
3. **Medicine safety hooks.**
   - A server-only pre-send rule, `listed-medicine-with-number` (in chat, `listed-medicine-across-questions` when the name is in another question). Its terms come from an in-memory snapshot passed to research code as an opaque callable. Without the snapshot, questions fail closed.
   - A software-rendered "discuss with your clinician" notice in chat and Ask AI. In nutrition, a current listed medicine triggers ADR-019's own clinician notice and confirmation, and nutrition reads only a count and a boolean.
   - Medicines are never shareable in Phase B.
4. **Apple metrics.**
   - The parser emits `blood_pressure_systolic` and `blood_pressure_diastolic`, and `sleep_stage_*` records from summaries.
   - A named unit rule table with plotting ranges is applied when reading. Display states are `ok`, `zero`, `outside_plotted_range` and `unit_not_recognised`. No reference ranges or categories.
   - New contract methods `metric_history` (≤ 366 days), `metric_units` and `backfill_derived_metrics`, with one pure projection module.
   - A count-only vitals backfill from the archive (OD7).
   - The owner checks the received units after the build. Until a named rule exists, values outside the plotting range stay visibly out of range (OD6).
   - No PostgreSQL migration is needed for this feature.
5. **Journal.**
   - `JournalStore` on both backends: new `journal.sqlite3`, and `health.journal_entry` with only the date in the clear.
   - Written and read on the Timeline page.
   - No AI import path. Phase B selection only under OD8, behind its own off switch.
6. **Planned and recorded.**
   - Plan revisions are recorded from now on, appended in the same transaction as each plan save. An earlier week is compared with the earliest saved plan, with a label (OD4).
   - "No data synced" uses ADR-018's `daily_history`.
   - `GET /v1/training/plan-comparison` lists planned and recorded counts and minutes by session type and week. No percentages, differences or judgement words.
7. **Workout report.** `--report` on the workout backfill, on both backends. It gives five reason counts whose sum equals `summary_only`, plus saved workouts with no archived original.
8. **Schema.** One forward-only PostgreSQL migration, `health_record_extensions`. Its number is assigned at merge in build order (lead decision L1); design documents name it and never number it. It adds the tables, the revision tables, the new `timeline_event` branches with unchanged columns, grants and reset scopes.

## Amendment (11 December 2026)

The lead adopted every finding of the EXT-00 health-safety and security reviews (DESIGN-REV-01). Detail is in HEALTH_RECORD_EXTENSIONS, in the sections named.

| Finding | Change |
|---|---|
| J-1, M6, M2, M4 | Journal entries in Phase B pass the **full** server pre-send check (M6's stricter rule overrides J-1's exclusion of `personal-health`). They also pass a new `listed-medicine-name` rule and email, URL and phone rules, all blocking with reasons. A fixed symptoms notice applies. Journal text goes to the expand and re-rank steps only. Scan sources fail closed. Switches are re-read per request, with a stop latch (5.3). |
| M-1, M-3, L6 | Print header states the list is as typed and not a reconciliation; "Doses logged by owner (may be incomplete)"; revised medicines notice and "Current (by the dates you entered)"; more banned phrases; the print view is a static page reading `/v1/` (3.3, 3.4, 3.6, 12) |
| V-1, V-2, P-1 | Out-of-plot vitals use edge chevrons, so the hollow diamond keeps its single lab meaning; new state `pair_reversed`; no ticks, bars, streaks or colours in the plan comparison (2, 4.2, 4.3, 7.3, 12) |
| L3 | A failed snapshot replacement marks the snapshot unloaded; a failed `listed_summary()` read counts as a current medicine; the server enforces confirmation (3.6, 13) |
| L7 | Dose dates and `form` stay in the clear. That is a recorded residual (EX19). |
| M-2 | Already fixed: examples are synthetic ("Example medicine A"). |
| L3 (lead decision) | EXT-00 also gates wording in EXT-03, EXT-09, EXT-19, EXT-22 and EXT-26 |

## Amends

| Record | Change |
|---|---|
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Adds a migration and key purposes `pg medicine v1`, `pg journal v1`. Adds contract methods and two new store contracts under the same-contract rule. Owner free text is encrypted, which is stricter than D1 for these fields. |
| [ADR-017](017-workout-details-and-online-map-tiles.md) | The backfill reports reasons and accepts `--storage`. Derivation is unchanged. |
| [ADR-018](018-health-page-and-research-chat.md) | Adds to 9.1 "Not allowed": the medicines log. Journal entries become selectable in Phase B under OD8, behind ADR-018's Phase B gate and a separate switch, with the 5.3 checks as amended on 11 Dec 2026. HC6 allows an opaque terms callable. The inventory gains medicines, journal and vitals counts. |
| [ADR-019](019-nutrition-meal-planning.md) | Additive to 4.2: a current listed medicine triggers the existing clinician notice and the `clinician_confirmed` requirement, as `clinician_flag = yes` does. Nutrition still stores no medicine names and reads only `listed_summary()` (NUT-08 and NUTAI-03). An unreadable summary counts as a current medicine (L3). |
| [ADR-016](016-research-layer.md) | The pre-send check gains one rule and a fail-closed dependency on the local medicines snapshot. Nothing more is sent. |
| [ADR-005](005-medical-ai-safety.md) | Software, not a model, adds the medicine notice |
| [ADR-012](012-local-personal-records.md) | Two new encrypted SQLite files in the profile directory |

## Alternatives

| Alternative | Why not |
|---|---|
| Medicines inside `ClinicalStore` | A large file under concurrent edit and the clinical reset scope; a separate store keeps paths disjoint |
| Parse amounts into numbers and units | Invites the checks the owner excluded |
| Medicine names as plaintext columns (D1) | No query needs them; they are among the most sensitive fields (OD2) |
| One `blood_pressure` record using `minimum` and `maximum` | Misuses the heart-rate range columns and their order check |
| A stored daily-stages table | A second copy that can drift (ADR-015) |
| A client-side listed-medicine check | Puts the list into page script |
| Compare every week with today's plan | Silently rewrites history when the plan changes |
| FHIR `MedicationStatement` in the synthetic handoff now | It reaches only synthetic records; real-data FHIR is a separate decision (ADR-007) |

## Consequences

- Two more encrypted SQLite files, two new PostgreSQL contracts and five new contract methods must stay in parity.
- Upload responses report more `projected` and fewer `unprojected` records for blood pressure and sleep summaries.
- Body fat may arrive as a fraction labelled `%`. If so, every reading shows as outside the plotted range until a named rule is added from the evidence of OD6.
- Research questions pause when the medicines list cannot be read, or when its snapshot could not be refreshed after a write.
- Dose dates and `form` stay readable to anyone with database access, so a regimen's cadence can be inferred without the name. That is an accepted residual (L7).
- Journal notes written as first-person condition statements cannot be shared in Phase B (M6 over J-1).
- Deleted entries come back from an older backup; ADR-010's ledger is still unbuilt.
- The migration's number depends on merge order. If another migration replaces `timeline_event` first, this one is rebased on that definition at merge.
- The plan comparison depends on ADR-018's HEALTH-01 and HEALTH-02.

## Rollback

| To undo | Do this |
|---|---|
| Report | Revert the script and backfill changes |
| Parser and metric views | Revert. Derived rows stay as inert metric rows; the Apple reset scope removes them if wanted. |
| Medicines, journal, plan revisions | Remove routes and links. SQLite files are ignored by older code. A later forward migration drops the PostgreSQL tables and restores the view's earlier definition, only with owner agreement. |
| Pre-send rule | Revert the `listed_terms` argument |

## Acceptance

- Medicine and journal payloads, `metric_history`, `metric_units`, plan revisions, the plan comparison and the timeline are identical on SQLite and PostgreSQL for the same synthetic input.
- Canary medicine names and journal text are absent from raw SQLite bytes, `pg_dump` data, logs and every outbound request body. The import-boundary test passes.
- The pre-send check blocks a listed medicine next to a number or dose word and fails closed when the list is unread. Unlisted names behave as before.
- No route returns a parsed amount, next dose, due date or adherence figure. A banned-word scan of templates and payload text passes.
- Each unit alias and named conversion is tested; an unknown unit is never drawn. Missing, zero, out-of-range (edge chevron), reversed-pair and unrecognised readings render differently at 320 and 1280 px in light and dark. No vitals chart uses the lab hollow diamond.
- The print view carries the M-1 header and is a static page. A journal note naming a listed medicine, or carrying an email, URL or phone number, is blocked from Phase B with 422.
- The vitals backfill and the workout `--report` print counts only, refuse while services listen, and are idempotent. The reasons sum to `summary_only`.
- CSP equals DEFAULT_CSP on every new route. Owner-only and Origin checks hold.
- Security, health-safety and code reviews pass with no open High.
