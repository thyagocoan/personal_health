# Health record extensions: medicines, more Apple Health metrics, journal, planned and recorded training, workout report

**Status** Feature scope approved by the owner on 11 December 2026 (G1): "everything is approved, please proceed with the implementation". The owner asked for the safer recommended defaults. OD1–OD8 (section 17) are therefore settled as **lead decisions under owner approval**, exactly as recommended. Decision record: [ADR-020](../adr/020-health-record-extensions.md).
**Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01; this is the EXT-00 review). Dispositions are in the shared table, [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026). Summary in section 20. Changed here: 2, 3.2–3.4, 3.6, 4.1–4.3, 5.3, 7.3, 9.1, 11, 12, 13, 17.2 and 18.
**Base** `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December 2026.
**Depends on** [Local storage](LOCAL_STORAGE.md) (ADR-015), [Training workouts](TRAINING_WORKOUTS.md) (ADR-017), [Research layer](RESEARCH_LAYER.md) (ADR-016) and [Health page and chat](HEALTH_PAGE_AND_CHAT.md) (ADR-018, accepted at G1 on 11 December 2026; this document does not edit it).
**Related** [Nutrition and calendar](NUTRITION_AND_CALENDAR.md) ([ADR-019](../adr/019-nutrition-meal-planning.md), accepted at G1 on 11 December 2026). Section 3.6 defines the medicines interface it consumes.
**Migrations** are named, never numbered, in design documents. The number is assigned at merge, in build order (lead decision L1).

Conventions: "both backends" means the SQLite stores that run today and the PostgreSQL stores of ADR-015. `<profile>` is the private profile directory. "Owner-only" means the existing `owner_request.owner_only` dependency plus the `local_sync.create_app` Host, Origin and `Sec-Fetch-Site` middleware. IDs in the API are 32 lowercase hex characters. Dates are ISO `YYYY-MM-DD`.

## 0. Summary

| # | Owner request | Design |
|---|---|---|
| 1 | Medicines and supplements log, entered by the owner; on the timeline beside results; feeds the clinician summary, nutrition and chat safety, and the research pre-send check | New `/medicines` page and `MedicineStore` on both backends. Name, kind, form, amount and schedule **as typed**, start and stop dates, notes, and an optional dose-date log (OD3). Free text is application-encrypted (OD2). Nothing is parsed, checked, suggested or projected. A **medicine lane** under result charts and entries on the new Timeline. A server-side pre-send rule blocks a listed medicine next to a number. A fixed "discuss with your clinician" notice is added by software to chat and nutrition when a medicine is involved. |
| 2 | Resting heart rate, HRV (SDNN), VO2 max, body mass, body fat %, blood pressure, sleep stages, respiratory rate | Most are **already stored** and shown as latest value and seven-day trend. Missing: blood pressure (never projected), per-night sleep stage hours, named unit rules, distinct out-of-range display, and history beyond seven days. Adds a unit rule table, two parser additions, a `metric_history` contract method, a vitals backfill from the encrypted archive and new cards. |
| 3 | Notes and symptoms journal | `JournalStore` on both backends: a date in the clear, text, optional time and tags application-encrypted. Written and read on the new **Timeline** page. No AI path exists; Phase B selection of entries is gated on ADR-018 Phase B (OD8). |
| 4 | Planned versus done training | `GET /v1/training/plan-comparison`: per week, planned sessions from the training plan beside recorded Apple workouts, by session type, as counts and minutes. Plan revisions are recorded from now on (OD4). No judgement words, no percentages. |
| 5 | Summary-only workout report | `--report` on `scripts/backfill_workout_details.py`, on both backends: counts of `summary_only` originals by reason (no saved workout, conflicting resend, Version 1, unusable original, no archive). Counts only. |

Where this design is narrower than the request, or where I disagree:

1. **There is no clinician summary in the companion.** The TASK-031 handoff (`api.py:670-698`, `clinical_handoff.py`, `fhir_export.export_clinician_handoff`) belongs to the **synthetic Docker workspace**: it exports `synthetic-fhir-handoff.json` from `WorkspaceRecords` and is not mounted in `local_sync.py`. The owner's real records cannot reach it. Decided: a local printable medicines list on the companion, with FHIR left for a separate decision (OD1, section 3.6).
2. **Apple gives no reference ranges for these metrics.** "Out of range" here means outside a fixed, documented **plotting range** (section 4.2). It is a data-quality state and never a clinical flag.
3. **Vendor documentation does not name most of these identifiers or units.** The HealthyApps metrics page documents `blood_pressure` (`mmHg`, `systolic`, `diastolic`), `sleep_analysis` (hours; aggregated and segment forms) and `heart_rate`, but not `resting_heart_rate`, HRV, VO2 max, body fat or respiratory rate. The rules in 4.2 therefore list accepted spellings. Anything else is shown as received and counted under **Data sources › Units**, never converted by guess. Whether body fat arrives as 18.4 or 0.184 with `%` is unverified (OD6).
4. **No automatic pairing of medicines with tests.** Choosing that a given medicine belongs beside a given test is an interpretation. The lane shows every medicine whose dates overlap the chart, and the owner hides rows in page memory (OD5).
5. **Dose dates are only ever entered.** "Dose dates beside a related test" needs a dose log (OD3). The app never computes a next dose, a due date, adherence or a gap.
6. **Migration numbering.** The runner requires contiguous numbered files (`migrate.py:46`, LOCAL_STORAGE 3.1), and several designs add migrations at once. This design uses **one** migration, `health_record_extensions`. Its number is assigned at merge in build order (section 9.1, lead decision L1).

## 1. What exists today

### 1.1 Apple Health metrics

The receiver uses `apple_full_export.parse_full_export` (`apple_daily_totals.py:21, 138`). The older `apple_auto_export_payload.parse_export` is not used for storage.

| Metric | Parsed (`apple_full_export.py`) | Stored | Shown |
|---|---|---|---|
| Resting heart rate | Generic metric with `qty` (`_metric`, `:112-125`); unit stored as sent | SQLite `records`; PG `health_sample` | Latest and 7-day trend (`sync_store._TREND_METRICS`), Cardiovascular card, body explorer |
| HRV (SDNN) | Generic; names `heart_rate_variability`, `…_sdnn`, `hrv`, `hrv_sdnn` matched by the UI (`sync_ui.js:30`) | same | Latest and 7-day trend (last reading of the day) |
| VO2 max | Generic | same | Latest and 7-day trend |
| Respiratory rate | Generic | same | Latest and 7-day trend (daily mean, `_MEAN_TREND_METRICS`) |
| Body mass | Generic; `health_overview.WEIGHT` names, converted by `WEIGHT_UNITS` (kg, g, lb) | same | Weight card, 30-entry history, BMI |
| Body fat % | Generic | same | Latest only (body explorer "Body fat"); not in any trend |
| Blood pressure | **Not projected.** Samples carry `systolic` and `diastolic`, not `qty`, so `_metric` returns `None` | Encrypted original only (`apple_archive`); counted `unprojected` | Not shown |
| Sleep stages | Segments (`value` = Awake, Asleep, In Bed, Core, REM, Deep, Unspecified) become `kind: sleep` rows with `stage`. Aggregated summaries give only `sleep_total` from `totalSleep` (`_sleep`, `:128-153`) | Segments: `records` / `sleep_segment`. Summary stage hours (`core`, `deep`, `rem`, `awake`, `asleep`, `inBed`): **encrypted original only** | Asleep hours per wake day only. No per-stage breakdown. |

Units are never validated for these metrics: the value is shown with the unit label as received. Zero and implausible values are shown like any other.

### 1.2 Training plan

`goal_planning.validate_training_plan` stores one session per weekday (`type` in `SESSION_TYPES`, `minutes` 1–600, optional `intensity`). `workout_type(name)` maps Apple workout names to those types. The plan has **no history**: SQLite keeps it inside the encrypted profile JSON and PostgreSQL in `training_plan_day`, without a save time. Comparing past weeks against "the plan" therefore needs either the current plan or new revision records (OD4).

### 1.3 Workout backfill

`SyncStore.backfill_workout_details` (`sync_store.py:1221-1380`) and its PostgreSQL twin (`localdb/sync_store.py:1008-1090`) already return `summary_only` for five distinct conditions inside `_backfill_one`, but merge them into one count:

| Code path | Reason |
|---|---|
| `found is None` | archived row gone between listing and reading |
| `_workout(original)` raises | Version 1, or a Version 2 object missing `id`, `duration` or `end` |
| `_saved_fingerprint(...) is None` | no saved workout with that key |
| `_saved_fingerprint(...) != fingerprint`, or changed during `--apply` | conflicting resend |
| `_derived_row(...) is None` | `derive` produced nothing |

### 1.4 Research pre-send check

`research/ask.py:389-464` `presend_findings(q)` is pure and has a mirrored client copy (`research_ui.js:1248`). It catches "I take metformin" (`pronoun-medicine`) and a catalogue test next to a number (`test-with-number`, which already covers "ferritin 250"). It does **not** catch a brand or non-catalogue medicine next to a number ("Brandname 500", "creatine 5 g"), because `_VALUE_WITH_UNIT` only matches concentration units with a slash and body units.

ADR-018 HC6 requires that Phase A chat code "has no import path to clinical, profile or sync modules" and opens no `phi_local` connection during a turn. Section 3.6 keeps that.

## 2. Cross-cutting rules

| Topic | Rule |
|---|---|
| Storage pattern | New SQLite tables live in **new files** or behind **new key labels**, created by `CREATE TABLE IF NOT EXISTS` in the new class. New PostgreSQL code lives in new `localdb/*.py` files (LOCAL_STORAGE 4.1). Existing contract methods do not change; additions are listed in 9.3. |
| Encryption | Free text written by the owner (medicine name OD2, amount, schedule, notes, dose notes, journal text, tags) is application-encrypted on **both** backends with AES-256-GCM under a new purpose label derived from `store-key`. Dates, closed-set fields and revision counters stay in the clear so the timeline and windows can be queried. This is stricter than ADR-015 D1 for these fields, which D1 allows. |
| Owner-only | Every route depends on `owner_only`. Writes need the dashboard Origin (`http://127.0.0.1:3110`). `Cache-Control: no-store`. DEFAULT_CSP everywhere (ADR-017 M1: the middleware assigns it; no new page gets TILE_CSP). |
| Errors | Fixed messages, never an echo of input (422). `404` unknown ID. `409 {"detail":"Changed elsewhere","code":"revision_conflict"}`. `503 "Local storage unavailable"` (with `storage` reason on PostgreSQL). Unreadable sealed rows raise an `InvalidTag` subclass, as `UnreadableTrainingPreference` does, and fail closed. |
| Logs | No request body, name, text, tag, value or date is logged. Counts and exception class names only. |
| Missing, zero, out of range | `null` is "not recorded" and is never drawn as 0. A recorded 0 is drawn at 0 with a baseline tick and the text "Recorded as 0". **Out of the plotting range (V-1)** is an **edge chevron** (▲ at the top edge, ▼ at the bottom edge), never a hollow diamond, with "Outside the plotted range ({low}–{high} {unit}). Shown as received. This is a chart limit, not a judgement." The hollow diamond keeps its one meaning from ADR-018 section 4: a lab result outside its report's printed range. A blood-pressure pair whose systolic is not above its diastolic is `pair_reversed` (V-2): not drawn, listed as "Systolic not above diastolic as received. Shown as received, not drawn." An unrecognised unit is not plotted and is listed as "Unit not recognised: shown as received". Shape and text distinguish them, never good or bad colours (ADR-018 section 4). |
| Rendering | `textContent` only. Links are rebuilt from IDs. |
| Theme and size | `health_ui.css` tokens only (`--surface*`, `--text*`, `--border*`, `--space-*`, `--radius-*`, `--focus`). Light and dark through `theme_ui.js`. Checked at 320 px and 1280 px with no horizontal scroll. Apple Health style: grouped rounded cards, a large value, a small caption with date and source. |

## 3. Feature 1: medicines and supplements

### 3.1 Scope

Recorded fields, all entered by the owner:

| Field | Type | Rules |
|---|---|---|
| `kind` | `medicine` \| `supplement` | required |
| `name` | text 1–120 | required; as typed; never matched to a catalogue |
| `form` | `tablet`, `capsule`, `liquid`, `injection`, `topical`, `patch`, `inhaler`, `drops`, `powder`, `other` | required |
| `amount_text` | text 0–200 | as written on the prescription; **never parsed** |
| `schedule_text` | text 0–200 | as written; **never parsed** |
| `start_date` | date or null | null shows "Start date not set"; 1900-01-01 to today + 366 days |
| `stop_date` | date or null | null means no stop date entered; must be ≥ `start_date` |
| `notes` | text 0–2,000 | |
| Doses (OD3) | per entry: `taken_on` date, optional `time` (HH:MM), optional `amount_text` 0–200, optional `note` 0–500 | `taken_on` ≤ today + 1 day; at most 5,000 per medicine |

Non-goals, stated on the page: no drug catalogue, interaction check, dose check, reminder, refill date, next-dose date, adherence figure, or import from Apple Health Medications. The Apple `medications` archive section stays as it is.

### 3.2 Data model

**SQLite** (new file `medicines.sqlite3`, class `MedicineStore` in `src/api/medicines.py`):

```sql
CREATE TABLE IF NOT EXISTS medicine (
  id   TEXT PRIMARY KEY CHECK (length(id) = 32),
  data BLOB NOT NULL      -- nonce(12) || AES-GCM(JSON entry incl. revision, dates, timestamps) || tag; AAD = 'medicine v1' || id
);
CREATE TABLE IF NOT EXISTS medicine_dose (
  id          TEXT PRIMARY KEY CHECK (length(id) = 32),
  medicine_id TEXT NOT NULL REFERENCES medicine(id) ON DELETE CASCADE,
  data        BLOB NOT NULL  -- AAD = 'medicine dose v1' || medicine_id || id
);
```

Key: `hmac.digest(root_key, b"personal medicine v1", "sha256")`. `PRAGMA foreign_keys = ON` per connection. Writes use `BEGIN IMMEDIATE` and compare `revision` inside the transaction. Volumes are tens of entries and a few thousand doses, so reads decrypt all rows.

**PostgreSQL** (in the migration of 9.1; class in `src/api/localdb/medicine_store.py`):

```sql
CREATE TABLE health.medicine (
  medicine_id uuid PRIMARY KEY,
  revision    integer NOT NULL CHECK (revision >= 1),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  start_date  date CHECK (start_date >= DATE '1900-01-01'),
  stop_date   date,
  kind        text NOT NULL CHECK (kind IN ('medicine','supplement')),
  form        text NOT NULL CHECK (form IN ('tablet','capsule','liquid','injection','topical',
                                            'patch','inhaler','drops','powder','other')),
  entry_enc   bytea NOT NULL CHECK (octet_length(entry_enc) BETWEEN 29 AND 12316),
  CHECK (stop_date IS NULL OR start_date IS NULL OR stop_date >= start_date)
);
CREATE TABLE health.medicine_dose (
  dose_id     uuid PRIMARY KEY,
  medicine_id uuid NOT NULL REFERENCES health.medicine ON DELETE CASCADE,
  taken_on    date NOT NULL CHECK (taken_on >= DATE '1900-01-01'),
  created_at  timestamptz NOT NULL DEFAULT now(),
  dose_enc    bytea CHECK (octet_length(dose_enc) BETWEEN 29 AND 2828)
);
CREATE INDEX medicine_dose_time ON health.medicine_dose (medicine_id, taken_on DESC);
```

`entry_enc` holds `{name, amount_text, schedule_text, notes}`, key purpose `pg medicine v1`, AAD = `medicine_id || 'entry' || revision (4 bytes, big-endian)`, so an old ciphertext cannot be replayed under a new revision. `dose_enc` holds `{time, amount_text, note}` (null when all are empty), AAD = `dose_id || 'dose'`. The name stays inside `entry_enc` (OD2, decided: encrypted).

**Plaintext that allows inference (L7, residual risk).** `kind` and `form` are closed sets, and `start_date`, `stop_date` and `medicine_dose.taken_on` are dates in the clear, because the lane, timeline and windows query them. Someone who can read the database (a `pg_dump`, a backup, or a process with `phi_app` rights) can infer, for example, that an injected medicine is taken on a regular cadence, without seeing its name. This is **accepted as a residual risk**. The dates are needed for queries, the name, amount, schedule and notes stay encrypted, and the database is reachable only by local roles. Encrypting the dates would move the lane and timeline windows into Python over every row. That is possible later if the owner wants it. Recorded as EX19.

### 3.3 API (`src/api/medicines.py` router, prefix `/v1/medicines`)

| Route | Contract |
|---|---|
| `GET /medicines`, `/medicines.js`, `/medicines.css` | Page and assets |
| `GET /v1/medicines?include=all\|current\|current_and_stopped_12m` | `{"schema_version":1,"today","medicines":[{"id","revision","kind","name","form","amount_text","schedule_text","start_date","stop_date","notes","dated":"current"\|"stopped"\|"starts_later"\|"no_dates","dose_count","last_dose_on","updated_at"}]}`. `include` defaults to `all`; the print view uses the other two values. `dated` is a date comparison with the server's local date, stated as text on the page ("No stop date entered"). Sorted: current, starts later, stopped, no dates; then name. |
| `POST /v1/medicines` | Body: all fields except `id`, `revision`. 201 with the entry. Body ≤ 8 KiB. |
| `PUT /v1/medicines/{id}` | Full replacement plus `revision`. 200, 404, 409. |
| `DELETE /v1/medicines/{id}?revision=n` | 204. Deletes doses too. |
| `GET /v1/medicines/{id}/doses?before=&limit=1..200` | Newest first: `{"doses":[{"id","taken_on","time","amount_text","note"}],"next_before"}` |
| `POST /v1/medicines/{id}/doses`, `PUT …/doses/{dose_id}`, `DELETE …/doses/{dose_id}` | Same rules. Body ≤ 4 KiB. A new dose's `amount_text` starts empty. **Copy listed amount** is an explicit button that copies the entry's own text; nothing is prefilled. |
| `GET /v1/medicines/lane?first=&last=` | For charts and the Timeline: `{"medicines":[{"id","name","kind","form","start_date","stop_date","doses":[{"taken_on"}]}]}`. Window ≤ 3,660 days. Only entries overlapping the window; doses inside it, at most 2,000 in total (then `"limited": true`). No amount, schedule or notes. |
| `GET /medicines/print` | Printable list (OD1), section 3.6. **Static asset (L6):** a fixed HTML file (`medicines_print.html`) and its script, served owner-only with DEFAULT_CSP. The script reads `GET /v1/medicines?include=…` and writes with `textContent` only. The handler serves no data and never renders entries on the server, because the middleware's Origin gate covers `/v1/` only. |

Validation: text is NFC, trimmed, printable, with no control characters. Unknown fields give 422. Dates use `owner_request.calendar_date`.

### 3.4 User interface

`/medicines` is a new page with the shared header and sidebar. Its link sits after **Medical records**, and Medical records gets a "Medicines and supplements" link in its header (task EXT-24).

1280 px:

```
┌sidebar┐ Medicines and supplements                       [+ Add]  [Print list]
│       │ Notice: "Entered by you. This app does not check, suggest or change
│       │  amounts or schedules, and does not check interactions. Discuss any
│       │  change with your clinician."
│       │ Current (by the dates you entered) ─────────────────────────────────────
│       │ ┌ Example medicine A · Tablet · Medicine ──────────────────────────────┐
│       │ │ Amount (as entered)  1 tablet         Schedule (as entered) once …    │
│       │ │ Started 1 Jan 2026 · No stop date entered                            │
│       │ │ Doses you logged: 2 · Last 1 Feb 2026  [Log a dose] [Doses ▸] [Edit]│
│       │ └──────────────────────────────────────────────────────────────────────┘
│       │ Starts later · Stopped · No dates   (same cards, collapsed groups)
└───────┘
```

320 px: one column. Each card shows name, form and the dates line, and expands on tap. Actions are full-width buttons. The notice wraps to four lines.

The editor is a dialog (`<dialog>`) with labelled fields. Kind and form use segmented controls (Apple style) and fall back to `<select>` below 360 px. Amount and schedule are plain text fields with the hint "Copy from your prescription". Delete needs confirmation that names the entry and the number of doses that go with it.

### 3.5 Timeline and the medicine lane

- **Timeline page** (section 6) shows `medicine_start`, `medicine_stop` and `medicine_dose` events titled by name and form. Amount text appears only in the expanded event.
- **Medicine lane** (`src/api/medicine_lane.js`, a shared component) sits under a result chart on the expanded test in Blood panels (`panels_ui.js`) and under each Health page trend chart (ADR-018 section 2.2). It shares the chart's time axis. Each medicine overlapping the window gets one row: a thin neutral bar from start to stop (open-ended to the chart edge, with "No stop date entered"), and a tick per logged dose. There is at most 6 rows and then "+n more". The rows are collapsed by default to one line, "Medicines in this period: 2 [Show]" (OD5). **Hide** on a row lasts for page memory only.
- Fixed caption under the lane: "Dates you entered. Shown for reference only; the chart does not link a medicine to this result."
- Missing dates: an entry without `start_date` is listed under the lane as "Start date not set" and is not drawn.

### 3.6 What medicines feed

| Consumer | Contract | Rule |
|---|---|---|
| **Clinician summary** (OD1, decided) | `GET /medicines/print` (static, L6), data from `GET /v1/medicines?include=current\|current_and_stopped_12m` | A print page with print CSS: kind, name, form, amount and schedule as entered, start and stop dates, "Doses you logged (may be incomplete)" (renamed from "dose count", M-1) and last dose date. Header (M-1): "Medicines and supplements as entered on this PC on {date}. Copied as typed; not checked by this app; may differ from current prescriptions. Doses logged are only those the owner entered and may be incomplete. Not a prescription or medication reconciliation." No name, date of birth or notes unless the owner ticks **Include notes**. Nothing leaves the PC; the browser's print dialog is the only output. FHIR `MedicationStatement` in the synthetic handoff is deferred until a real-data FHIR export is approved (ADR-007). |
| **Research pre-send check** | `presend_findings(q, *, listed_terms=frozenset())` in `research/ask.py`. New code `listed-medicine-with-number`: a listed name (folded with `index.fold`; tokens ≥ 3 characters; multi-word names up to 4 tokens) within 3 words before or 4 words after a standalone number (the existing `standalone_number`: not a year, ordinal or glued name), or followed by a dose word (`mg mcg µg ug g ml iu ui units unidades tablets comprimidos capsules gotas drops %`). Reason text in section 12. | **Server only.** The client mirror does not receive the list, and the 422 findings come from the server. The terms come from an in-memory snapshot owned by `medicines.py` (`MedicineTerms`), loaded at start-up and replaced after every write. Research code receives a zero-argument callable, so `api.research` imports nothing from local stores and opens no `phi_local` connection during a turn (ADR-018 HC6 holds). If the snapshot is not loaded (storage unavailable), Ask AI and chat answer `503 {"research":"medicine_list_unavailable"}` and send nothing. They fail closed. **L3:** if replacing the snapshot fails after a committed write, the snapshot is marked **unloaded**, not left stale, so questions get the same 503 until a reload succeeds. **As built (SEC-FIX-1, 11 Dec 2026):** in chat the rule spans the whole conversation: once any question (earlier or new) names a listed medicine, every question holding an amount (standalone number, glued dose or dose word, with no word window) is blocked. When the name is in another question, the code is `listed-medicine-across-questions` (HS-FINAL SF-2), whose reason says so and suggests starting a new conversation; when it is in the same question, the code stays `listed-medicine-with-number`. Ask keeps the single-question window. An unloaded snapshot retries itself on use at most every 30 s and still fails closed. |
| **Chat and Ask AI notice** | Response gains `"notices":["medicine"]` when the question names a listed medicine or any `MEDICINE_WORDS` / `_MEDICINE_SUFFIX` term | The page shows a software-rendered line above the answer: "This question mentions a medicine or supplement. Any change to it is for you and your clinician to decide." The model is not told about the list. |
| **Phase B (ADR-018 section 9)** | None | The medicines log joins the **Not allowed** list of ADR-018 9.1 (amendment, ADR-020). |
| **Nutrition ([ADR-019](../adr/019-nutrition-meal-planning.md), NUTRITION_AND_CALENDAR 4.2)** | `MedicineStore.listed_summary() -> {"current": int, "any_current": bool}` | ADR-019 4.2 already shows a "Discuss them with your clinician" notice and requires `clinician_confirmed` when the owner sets `clinician_flag = yes`, and it keeps no medicine names in nutrition tables. **Addition:** when `any_current` is true, nutrition treats the flag as `yes` for that notice and that confirmation, whatever the stored flag. Nutrition code reads only this count and boolean, never names, amounts or schedules, and never checks interactions. This adds to ADR-019 4.2 and is listed in ADR-020 Amends. **Assigned (11 Dec 2026):** NUT-08 reads it for N0 and NUTAI-03 for N2. **L3:** a failed `listed_summary()` read counts as `any_current = true` (the stricter banner and confirmation), or 503 when nothing can be shown safely. The server, not only the page, enforces `clinician_confirmed`. |

### 3.7 Health wording

See section 12. The words "dose", "amount" and "schedule" appear only as labels of owner-entered text, always with "as entered".

## 4. Feature 2: more Apple Health metrics

### 4.1 Gaps addressed

| Gap | Change |
|---|---|
| Blood pressure never projected | Parser emits `blood_pressure_systolic` and `blood_pressure_diastolic` metric records (4.3) |
| Summary sleep stages not projected | Parser emits `sleep_stage_{core,deep,rem,awake,asleep,in_bed}` metric records beside `sleep_total` |
| Per-night stages from segments | Pure projection over stored segments (4.4) |
| Units shown as received, unvalidated | Named rule table (4.2) applied in the projection; raw values stay stored as received |
| Zero and implausible values look normal | Display states `ok`, `zero`, `outside_plotted_range`, `pair_reversed` (blood pressure only, V-2), `unit_not_recognised` |
| Only 7 days of trend; body fat has none | `metric_history` contract method and `GET /v1/health/metrics/history` (up to 365 days) |
| History not projected for samples already archived | Vitals backfill from the encrypted archive (4.5) |

Stored rows never change. The rules apply when reading, so a corrected rule changes the display without a migration.

### 4.2 Named unit rules and plotting ranges (`src/api/apple_metric_rules.py`)

Each family maps received names to one canonical unit. A spelling alias has factor 1. A conversion is a named rule with an exact factor. Matching is `strip()` plus `casefold()`, except `Cal` (as `health_overview._CALORIE_SPELLINGS`).

| Family | Received names | Canonical | Aliases (factor 1) | Named conversions | Plotting range | Daily value |
|---|---|---|---|---|---|---|
| `resting_heart_rate` | `resting_heart_rate` | count/min | `count/min`, `bpm`, `beats/min` | — | 20–250 | last reading of the day (as today) |
| `hrv_sdnn` | `heart_rate_variability`, `heart_rate_variability_sdnn`, `hrv`, `hrv_sdnn` | ms | `ms` | `s_to_ms` ×1000 | 1–500 | last reading (as today's trend) |
| `vo2_max` | `vo2_max` | mL/(kg·min) | `ml/(kg·min)`, `ml/(kg*min)`, `ml/kg/min`, `ml/min·kg`, `ml/(min·kg)`, `ml/kg·min` | — | 5–100 | last reading |
| `respiratory_rate` | `respiratory_rate` | count/min | `count/min`, `breaths/min` | — | 3–80 | daily mean (as today) |
| `body_mass` | `health_overview.WEIGHT` | kg | `kg` | `g_to_kg` ×0.001, `lb_to_kg` ×0.45359237 (`lbs` alias) | 2–500 | last reading |
| `body_fat` | `body_fat_percentage`, `body_fat` | % | `%` | none (OD6) | 1–75 | last reading |
| `blood_pressure` | derived `blood_pressure_systolic` / `_diastolic` | mmHg | `mmhg`, `mm[hg]` | `kpa_to_mmhg` ×7.50061683 | systolic 40–300, diastolic 20–200, systolic > diastolic | every reading (no daily aggregate) |
| `sleep_stage` | derived `sleep_stage_*` and segments | hr | `hr`, `h`, `hours` | `min_to_hr` ÷60, `s_to_hr` ÷3600 | 0–24 per stage | per wake day (4.4) |

Rules:

- A unit outside the table returns `state: "unit_not_recognised"`, with `value` and `unit` as received and no canonical value. It is never converted, never plotted and never averaged.
- `zero`: the canonical value equals 0. `outside_plotted_range`: outside the range above. Both keep the value. `ok` otherwise.
- `pair_reversed` (V-2): a blood-pressure reading whose systolic is not above its diastolic. Both values are kept and listed as received, and neither is drawn. It takes precedence over `outside_plotted_range` for that reading, because the out-of-range text would misdescribe it.
- Daily means average only `ok` readings in one canonical unit. The point carries `readings` (count) and `excluded` (count by state).
- **Body fat:** HealthKit's percent unit represents 25 % as 0.25 (not verified from Apple's rendered page here). If Health Auto Export sends that fraction with the label `%`, every reading falls below the plotting range and the Units diagnostics show it. Fixing it means adding a named rule (`fraction_to_percent` for `%` values ≤ 1), justified by the evidence from OD6. The app never applies it silently. **Until such a named rule exists, those readings stay visibly out of range** (edge chevron, per V-1, and "Outside the plotted range"); they are never hidden, rescaled or dropped (OD6, decided).
- `PLOTTING_RANGES` and `RULES_VERSION` are constants. Changing them needs a code change and a test, and is recorded in this document.

### 4.3 Parser additions (`apple_full_export.py`)

In `_metric_records`:

1. `name == "blood_pressure"`. Both `systolic` and `diastolic` must be numbers (`_number`), `units` a label, and the interval valid. The parser emits two metric records with the same interval, unit and source: `{"kind":"metric","name":"blood_pressure_systolic","unit":units,"value":s,…}` and `…_diastolic`. If either is missing, nothing is projected and the original is still archived (`unprojected` +1), as for `heart_rate` with an incomplete Min/Avg/Max. Ordering is not checked here; a reversed pair is stored as received and shown with the read-time state `pair_reversed` (4.2, V-2).
2. `name == "sleep_analysis"` with `totalSleep`. `_sleep` keeps emitting `sleep_total`. For each of `core`, `deep`, `rem`, `awake`, `asleep` and `inBed` that is a number between 0 and 24, it also emits `{"kind":"metric","name":"sleep_stage_<stage>","unit":units,"value":v,**interval,**source}`, where `inBed` becomes `in_bed`. `asleep` is HealthyApps' uncategorised asleep time; it is stored as `sleep_stage_asleep` and shown as "Asleep, stage not recorded" (`asleep_unspecified` in 4.4). Units follow the summary's `units`.

`projection_counts` needs no change: a projected run followed by its original still counts as projected. A BP sample therefore reports 2 projected, and a sleep summary 1–7. The per-upload JSON-node and sample bounds are unchanged; each sample yields at most 8 records.

Identity: the new records go through the existing dedupe (SQLite record digest; PG `dedupe_key`). A re-sent upload or a backfill therefore stores each derived record once (LOCAL_STORAGE 4.4).

`validate_daily_totals` ignores these names (`KIND_FOR_NAME` does not contain them), so the `/daily` route is unaffected.

### 4.4 Projection and the `metric_history` contract

New contract method on `SyncStoreContract` (both backends):

```python
def metric_history(self, family: str, timezone: ZoneInfo, first: date, last: date) -> dict: ...
```

At most 366 days. `ValueError` for an unknown family or window. Rows are narrowed by the backend and then passed to one pure module, `src/api/apple_metric_history.py`. **Projection rules live only there** (ADR-015 decision 4).

- **SQLite:** one decrypting scan of `records` (as `goal_planning.load_history`), filtered by name, cached per (family, zone, first, last) and `_store_version`.
- **PostgreSQL:** `health_sample` through `health_sample_series` (`provider_id = 1 AND metric_id = ANY($ids) AND start_at` in the window ± 1 day), and `sleep_segment` through `sleep_segment_time` for sleep. Cached by the projection change token. No migration is needed.

Payload:

```json
{"schema_version": 1, "family": "blood_pressure", "zone": "Australia/Melbourne",
 "first": "2026-09-12", "last": "2026-12-11", "rules_version": 1,
 "canonical_unit": "mmHg", "plotting_range": {"systolic": [40, 300], "diastolic": [20, 200]},
 "days": [{"day": "2026-12-10", "point": null}],
 "readings": [{"at": "2026-12-10T07:58:00+11:00", "systolic": {"value": 128, "state": "ok"},
               "diastolic": {"value": 82, "state": "ok"}, "unit": "mmHg", "converted_by": null,
               "source": "…"}],
 "latest": {"…": "the newest reading, same shape"},
 "excluded": {"unit_not_recognised": 0, "outside_plotted_range": 1, "pair_reversed": 0, "zero": 0},
 "unrecognised_units": []}
```

- Non-BP families: `days[].point` is `null` (no reading) or `{"value","state","readings","excluded":{…},"aggregate":"last"|"mean","converted_by"}`. `readings` is omitted for these families.
- **Sleep stages** (`family: "sleep_stage"`): `days[].point` = `{"basis":"segments"|"summary","hours":{"awake","rem","core","deep","asleep_unspecified"},"in_bed_hours","asleep_hours"}`, each `null` when not recorded. Basis uses the `HealthOverview` precedence. If one source has segments for the night, the stages come from them: one session from `_sleep_sessions` over asleep stages, the window from the first asleep start to the wake time, each stage as the union of its segments clipped to that window, and `in_bed` as the union of in-bed segments overlapping it. Otherwise the stages come from the newest `sleep_stage_*` summary for that wake day. `asleep_hours` equals the existing Sleep figure for the day; a test proves it.
- `source` is a label as received (already shown today). `unrecognised_units` lists received unit labels (not values), at most 10.

**Units diagnostics:** `SyncStore.metric_units() -> {"families":[{"family","received_names":{name:count},"units":{label:{"count","rule":"alias"|"<rule name>"|null}},"states":{…}}],"names_outside_families":{name:count}}`. These are names, unit labels and counts only. Both backends implement it.

### 4.5 Vitals backfill (`scripts/backfill_apple_vitals.py`)

Originals received before 4.3 hold blood pressure and summary stages only in the archive. The tool follows the workout backfill pattern (TRAINING_WORKOUTS 2.3 L5):

- `--home` and `--storage {sqlite,postgres}`. The default is a dry run (read-only, counts only); `--apply` writes.
- It refuses, with exit 2, while anything listens on 3110, 8743 or 8745 (the same `_running` guard).
- For each archived `metrics` original, one at a time: decrypt it, skip unless the descriptor name is `blood_pressure` or `sleep_analysis`, rebuild with the same `_metric_records` code, and insert the derived records through the store's normal dedupe path with `upload_batch.route = 'backfill'` (PostgreSQL) or the SQLite save path without a `last_upload` change. Writes go in batches of 500 originals per short transaction.
- Store method: `backfill_derived_metrics(*, apply: bool) -> dict` on both backends.
- Output: `scanned`, `matched`, `derived_records`, `already_present`, `unusable`, `failed (by class)`. No names, dates, values or sources.
- A second `--apply` derives nothing new (`already_present` only).
- Scale: every metric sample is archived, so a store with two million originals takes minutes. Progress prints every 100,000 originals as counts. OD7 asks whether to run it or re-send from the iPad.

### 4.6 API (`src/api/health_metrics_routes.py`)

| Route | Contract |
|---|---|
| `GET /v1/health/metrics/history?family=&timezone=&days=7\|30\|90\|365` | 4.4. 422 for a bad family, zone or days value. |
| `GET /v1/health/metrics/units` | Diagnostics of 4.4 |

Errors follow ADR-018 section 3: 503 storage, 422 fixed.

### 4.7 User interface (Overview page views in `sync_ui.html`, new module `vitals_ui.js`)

| View | Change |
|---|---|
| Cardiovascular | New **Blood pressure** card: "128/82 mmHg", time and source, number of readings in 30 days. The existing resting heart rate, HRV, VO2 max and respiratory rate cards gain **History** (a disclosure). It holds a chart with 30/90/365 day segments, a 640×200 SVG at 1280 px and a full-width ×160 at 320 px, plus a value list below. BP draws two point series (systolic and diastolic) joined per reading by a thin vertical line. No band, category or "normal" shading. |
| Sleep | New **Sleep stages** card for the selected night: one horizontal stacked bar (awake, REM, core, deep, unspecified) with an hours legend, and a line "From your Apple Watch's sleep segments" or "From the daily sleep summary". The 30-night history is a column chart with stacked stages. A night without stages reads "Stages not recorded for this night". |
| Body composition | **Body fat** card with History. The weight history uses `metric_history("body_mass")` for 90 and 365 days. |
| Body explorer | Chest region adds "Blood pressure". |
| Data sources | New **Units** panel: per family, the names and unit labels received, their counts, and readings not plotted by state. Text: "Readings with an unrecognised unit are kept and shown as received, but not drawn." |
| Favourites | New widget IDs `blood-pressure`, `body-fat`, `sleep-stages`. They are stored in the browser like the existing IDs. |

Chart states use section 2 shapes. Stage colours come from neutral token tints: they tell stages apart and carry no meaning of good or bad, and each segment also carries a text label in the legend and list. Each chart has a text list under it, which the screen reader uses.

No reference ranges or categories. The existing Australian population references for sleep and steps are unchanged and are not extended to these metrics.

## 5. Feature 3: notes and symptoms journal

### 5.1 Data model

Fields: `entry_date` (required, ≤ today + 1 day), optional `time` (HH:MM), `text` (1–4,000 characters), `tags` (0–8, each 1–32 characters of letters, digits, spaces and hyphens, case-folded for matching, shown as first typed).

**SQLite** (new file `journal.sqlite3`, `JournalStore` in `src/api/journal.py`): `journal_entry(id TEXT PRIMARY KEY, data BLOB NOT NULL)`. The sealed JSON holds every field plus `revision`, `created_at` and `updated_at`. Key `b"personal journal v1"`, AAD = `'journal v1' || id`.

**PostgreSQL:**

```sql
CREATE TABLE health.journal_entry (
  entry_id   uuid PRIMARY KEY,
  entry_date date NOT NULL CHECK (entry_date >= DATE '1900-01-01'),
  revision   integer NOT NULL CHECK (revision >= 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  entry_enc  bytea NOT NULL CHECK (octet_length(entry_enc) BETWEEN 29 AND 17436)
);
CREATE INDEX journal_entry_date ON health.journal_entry (entry_date DESC, entry_id);
```

`entry_enc` holds `{time, text, tags}`, key purpose `pg journal v1`, AAD = `entry_id || 'journal' || revision`. Only the date is in the clear. Tag filters run in Python after decrypting the window. At expected volumes (a few entries a day) a year is under 2,000 rows.

### 5.2 API (`src/api/journal.py`, prefix `/v1/journal`)

| Route | Contract |
|---|---|
| `GET /v1/journal?first=&last=&tag=&before=&limit=1..100` | `{"entries":[{"id","revision","entry_date","time","text","tags","updated_at"}],"next_before"}`, newest first. Window ≤ 3,660 days. |
| `POST /v1/journal` | 201. Body ≤ 20 KiB. |
| `PUT /v1/journal/{id}` | Full replacement with `revision`; 409 on conflict |
| `DELETE /v1/journal/{id}?revision=n` | 204 |
| `GET /v1/journal/tags` | `{"tags":[{"tag","count"}]}`, the owner's own tags, for autocomplete |

### 5.3 AI boundary

- No code under `api.research`, `openrouter_client`, `panel_crosscheck` or the research daily job may import `journal`. An import-boundary test enforces this, and a canary journal text is absent from every outbound body in the research and chat test suites.
- Phase B selection (OD8, decided; gated on ADR-018's own Phase B gate, which is Phase A reviews, the CHATB-00 design review and CHATB-03 built; it ships off): owner-selected entries only, per conversation, after the server-built preview and its hash. Sent form: `"Note, about N months ago [tags]: text"`, with the date turned into whole months and the time dropped. Limits: 5 entries and 2,000 characters in total. The share log records entry IDs and the field class `journal_text`, never text. `chat.owner_data_enabled` gates it with a separate `chat.journal_enabled: false`. Both switches are re-read per request, and the stop-all latch covers them (ADR-018 9.7, M4).
- **Checks on each selected entry (J-1 and M6, amended 11 Dec 2026).** The entry text and tags are checked on the server. Any finding **blocks** the entry, with the reason shown. Text is never redacted.
  1. The ADR-018 9.3 identifier scan (name, date of birth, location, titles, filenames, dates and source labels). Its sources fail closed with 503 when unreadable (M2).
  2. The rule that rejects any digit run of 4 or more and any date pattern from `ask._DATE`.
  3. The **full** server `presend_findings`, including `test-with-number`, value-with-unit, `pronoun-medicine`, `personal-health` and `listed-medicine-with-number`. J-1 proposed leaving out `personal-health`, because symptoms are the purpose. Security M6 requires the full check, and the stricter rule wins. A note written as a first-person condition statement ("I have…", "diagnosed with…") is therefore blocked, and the owner can reword it or pick another note.
  4. A new rule, `listed-medicine-name`: any listed medicine name or any `MEDICINE_WORDS` / `_MEDICINE_SUFFIX` term blocks the entry, number or not. Reason: "This note names a medicine or supplement. Medicines are never shared with AI. Remove the name or choose another note."
  5. Email, URL and phone-number patterns block the entry (M6).
- **Fixed notice** in the preview whenever a journal entry is selected (J-1): "This chat cannot assess symptoms. It only uses your note to choose papers. For new, severe or worrying symptoms, contact your clinician."
- **Consent addition (M6):** "Notes can mention other people. Check that the note names no one before sharing it."
- **Where it goes (HB-1):** journal text goes only to the expand and re-rank steps, never to the answer step.
- **Test (M6):** a synthetic canary listed medicine in a selected note gives 422, and its text is absent from every outbound body.

## 6. Timeline page (shared by features 1 and 3)

`/timeline` is a new page. Its link sits after **Medical records** and before **Medicines**. It is a day-grouped list, newest first, covering:

| Kind | Source (contract methods, both backends) | Title | Detail on expand |
|---|---|---|---|
| `lab_report` | `ClinicalStore.results()` grouped by `document_id` and result date | Document title | Test count; link to Blood panels and the source page |
| `document` | `ClinicalStore.status()["documents"]` | Title and category | Link to Medical records |
| `workout` | `SyncStore.list_workouts` pages (Apple) | Workout name, duration | Link to the detail page |
| `medicine_start`, `medicine_stop`, `medicine_dose` | `MedicineStore.lane` | Name · form · "Started", "Stop date", "Dose logged" | Amount as entered (dose or entry) |
| `journal` | `JournalStore.list` | First 80 characters of the text, tags | Full text, Edit, Delete |

`GET /v1/timeline?timezone=&first=&last=&kinds=a,b&before=` (window ≤ 366 days, ≤ 200 events per page, `next_before`). Composition lives in `src/api/record_timeline.py`, which reads the contracts. The payload is therefore identical on both backends. The PostgreSQL view `health.timeline_event` gains the new kinds in the migration (9.1) for SQL inspection and as the parity oracle: medicine branches carry dates and `form` with the title `'Medicine'`, and journal branches carry date only with the title `'Journal entry'`, never text.

UI:

- **Add a note** composer at the top: date (defaults to today), optional time, text area, tag field with autocomplete from `/v1/journal/tags`.
- Filter chips: All · Results · Documents · Workouts · Medicines · Journal. A date range selector covers 30 days, 90 days, 1 year or custom.
- At 320 px the chips scroll inside their own row, and the composer collapses behind **Add a note**.
- A day with nothing has no row; it never shows "0 events".
- Journal text is visible on the page. A **Hide note text** toggle (page memory) is offered for screen sharing.

## 7. Feature 4: planned and recorded training

### 7.1 Plan revisions (OD4, decided)

Each time the training plan is saved or cleared, the store appends a revision **in the same transaction**:

- SQLite: inside `ProfileStore.update`, table `training_plan_revision(seq INTEGER PRIMARY KEY, data BLOB)` in `profile.sqlite3`. The sealed JSON is `{saved_at, plan|null}`, key `b"training plan revision v1"`. Revisions are deleted with the profile row, as PostgreSQL's cascade does.
- PostgreSQL: `health.training_plan_revision(revision_id bigint identity, saved_at timestamptz, cleared boolean, seeded boolean, profile_slot … ON DELETE CASCADE)` and `health.training_plan_revision_day(revision_id … ON DELETE CASCADE, weekday, session_type, minutes, intensity, PRIMARY KEY (revision_id, weekday))` with the `training_plan_day` checks. `phi_app` gets `SELECT, INSERT`; deletion only through the profile cascade, proved by the schema test.
- **Seeding:** on first read with no revision and a saved plan, the store inserts one `seeded` revision dated now.
- Contract: `ProfileStoreContract.plan_revisions() -> list[{"saved_at","plan","seeded"}]`, oldest first.

### 7.2 Comparison (`src/api/plan_comparison.py`)

`GET /v1/training/plan-comparison?timezone=&weeks=1..26` (default 8). Weeks run Monday to Sunday in the reporting zone, newest first; the current week is marked `"complete": false` ("so far").

```json
{"schema_version": 1, "zone": "Australia/Melbourne",
 "weeks": [{"start": "2026-12-07", "end": "2026-12-13", "complete": false,
   "plan": {"basis": "in_force" | "earliest_saved" | null, "saved_at": "…",
            "sessions": {"run": {"count": 3, "minutes": 150}}, "rest_days": 2},
   "recorded": {"state": "recorded" | "none_recorded" | "no_data",
                "by_type": {"run": {"count": 2, "minutes": 95}, "walk": {"count": 1, "minutes": 30}},
                "total": {"count": 3, "minutes": 125}},
   "days": [{"date": "2026-12-07", "planned": {"type": "run", "minutes": 50} | null,
             "recorded": [{"type": "run", "minutes": 42, "ref": "…"}]}]}]}
```

- Plan: the revision in force at the week's Monday 00:00 local (`in_force`). If the week starts before the first revision, the earliest revision is used (`earliest_saved`, labelled). With no revision at all, `plan` is `null`: "No weekly training plan saved."
- Recorded: Apple workouts from `list_workouts`, by local start date, typed by `goal_planning.workout_type`. Minutes = `duration_seconds / 60`, rounded to the minute only for display. Strava is not counted.
- `no_data` versus `none_recorded`: `no_data` when the week has no daily step or sleep total on any day. The rule uses `SyncStore.daily_history` from ADR-018 (accepted; HEALTH-01 SQLite, HEALTH-02 PostgreSQL), the same "bucket has data" rule as the Health page Activity section, so both pages agree. EXT-14 depends on HEALTH-01 and its PostgreSQL run on HEALTH-02. There is no fallback rule; a second definition would let the two pages disagree. A `no_data` week reads "No data synced for this week".
- There is no matching, score, percentage or difference figure. Planned and recorded are listed side by side.

### 7.3 User interface

The Training view (`sync_ui.html`, new module `plan_comparison_ui.js`) gets a card, **Planned and recorded, by week**, below "Imported daily activity":

```
Week of 7 Dec (so far)            Planned                Recorded
  Runs                            3 · 150 min            2 · 95 min
  Strength sessions               1 · 45 min             —
  Not in the plan                                        1 walk · 30 min
  Rest days planned               2
[Days ▾]  Mon  Planned run 50 min     Recorded run 42 min
```

- At 320 px each week is a stacked card: a "Planned" block, then a "Recorded" block.
- `—` means none recorded in a week with data. "No data synced for this week" replaces the Recorded block when the state is `no_data`.
- The caption reads "Compared with the plan saved on 12 Dec 2026; your plan may have been different then" when the basis is `earliest_saved`.
- The Profile training plan section links here.
- **No visual scoring (P-1):** no ticks, crosses, progress bars, ratios, streaks or per-day colours. Planned and recorded are plain text side by side.

## 8. Feature 5: summary-only workout report

`scripts/backfill_workout_details.py --report` is read-only (a dry run), may be combined with `--apply`, and adds this block:

```
summary_only by reason:
  no saved workout: N
  conflicting resend: N
  Version 1: N
  unusable original: N
  no archive: N
saved workouts with no archived original: N
```

The workout backfill's existing `_running` guard, exit codes and counts-only output apply.

**Classification** (`src/api/workout_originals.py`, pure, used by both backends):

| Reason | Rule |
|---|---|
| `no_archive` | The archived row disappeared between listing and reading |
| `version_1` | `_workout(original)` fails **and** the original has neither `id` nor `duration` **and** carries at least one Version 1 marker: `activeEnergy` is an object with `qty`, a `route` point has `lat`/`lon`, or a `heartRateData` entry has `qty`. These are the HealthyApps workouts page differences. |
| `unusable_original` | `_workout` fails and the rule above does not hold, or `derive` returns `None` for a matching original |
| `no_saved_workout` | It parses, but no saved workout has its key |
| `conflicting_resend` | A saved workout has the key with another fingerprint, including a change during `--apply` |

The return dict gains `"summary_only_reasons": {…}` (the five keys, always present) and `"saved_without_original": n`, with the invariant `summary_only == sum(summary_only_reasons)`. "Saved without original" counts saved Apple workouts whose key no archived original produced (SQLite: keys seen during the scan against workout records; PostgreSQL: `health.workout` rows with `archive_id IS NULL` and no matching original). `failed` stays separate, by exception class.

PostgreSQL support in the script: `--storage {sqlite,postgres}`, defaulting to the dashboard task's registered storage. Today the script opens only SQLite.

## 9. Storage changes

### 9.1 PostgreSQL migration `health_record_extensions` (one file)

- `health.medicine`, `health.medicine_dose` (3.2)
- `health.journal_entry` (5.1)
- `health.training_plan_revision`, `health.training_plan_revision_day` (7.1)
- `CREATE OR REPLACE VIEW health.timeline_event` adding the `medicine_start`, `medicine_stop`, `medicine_dose` and `journal` branches with the same columns, names, order and types. PostgreSQL requires that. The view keeps its `REVOKE INSERT, UPDATE, DELETE`.
- Grants: `phi_app` full DML on medicine, dose and journal; `SELECT, INSERT` on the revision tables.
- Header comment lists the queryable plaintext (dates, kind, form, revision counters, plan rows) and the encrypted columns, and names the L7 residual: dose dates with `form` allow inference of a regimen's cadence (3.2, EX19).
- Numbering: assigned at merge, in build order (lead decision L1). Other migrations may take earlier numbers first, for example STORAGE-10b's goal-planning migration. The file is `src/api/localdb/migrations/<number>_health_record_extensions.sql`. It is forward-only, and no merged migration is amended.
- If another migration replaces `health.timeline_event` before this one merges, this file must start from that latest definition. A view replacement restates the whole query, so the database-engineer rebases it at merge.

No migration is needed for feature 2 (new metric names land in `health.metric` on insert) or feature 5.

### 9.2 SQLite

New files `medicines.sqlite3` and `journal.sqlite3` (mode 0600, WAL as `SyncStore` does). A new table `training_plan_revision` in `profile.sqlite3`. `records.sqlite3` gets no schema change: the new records are ordinary metric rows.

### 9.3 Contract additions (`localdb/contracts.py`)

| Protocol | Addition |
|---|---|
| `SyncStoreContract` | `metric_history(family, timezone, first, last)`, `metric_units()`, `backfill_derived_metrics(*, apply)`. The signature of `backfill_workout_details` is unchanged; its return dict gains keys. |
| `ProfileStoreContract` | `plan_revisions()` |
| new `MedicineStoreContract` | `list(today)`, `get(id)`, `create(fields)`, `replace(id, fields, revision)`, `delete(id, revision)`, `doses(id, before, limit)`, `add_dose`, `replace_dose`, `delete_dose`, `lane(first, last)`, `terms()`, `listed_summary(today)` |
| new `JournalStoreContract` | `list(first, last, tag, before, limit)`, `create`, `replace`, `delete`, `tags()` |

`STORE_CONTRACTS` gains `"medicine"` and `"journal"`. `open_storage` builds both kinds, and the SQLite classes stay selectable (ADR-015 decision 4).

### 9.4 Reset, backup and deletion

- `maintenance.RESET_SCOPES`: new scopes `"medicines"` (medicine, medicine_dose) and `"journal"` (journal_entry). The revision tables join `"profile"`. `RESET_LABELS` gain "Medicines and supplements you entered" and "Journal notes".
- SQLite reset (`scripts/reset_local_health.py`) covers the two new files with the same confirmation flow.
- `pg_dump` covers the new tables automatically. The SQLite cold copy and profile backup must include the two new files (task EXT-27).
- Deletion is a hard delete. As with ADR-015, an older backup restores deleted entries; the deletion ledger of ADR-010 is still unbuilt.

## 10. Health page tie-in (ADR-018, accepted; cross-reference only)

ADR-018 was accepted at G1 on 11 December 2026. These rows are additive to [HEALTH_PAGE_AND_CHAT.md](HEALTH_PAGE_AND_CHAT.md), which is not edited here, and they run in its task order (L2).

| ADR-018 part | Addition | Task |
|---|---|---|
| 2.1 inventory | `"medicines":{"listed","current","doses_logged"}`, `"journal":{"entries","newest_date"}`, `"vitals":{"blood_pressure_readings","nights_with_stages","units_not_recognised"}`. Counts and one date only. | EXT-25 (after HEALTH-04) |
| 2.2 result trends | The medicine lane (3.5) under every trend chart, collapsed | EXT-26 (after HEALTH-06) |
| 2.3 activity | Optional row per week: "Planned 4 · 195 min / Recorded 3 · 125 min" from 7.2 | EXT-26 |
| 2.4 AI usage | Phase B shares list journal entries by local link only (OD8) | EXT-J6 (gated) |
| 9.1 Phase B allowlist | Medicines log **not allowed**; journal entries per OD8 | ADR-020 amendment |
| HC6 import boundary | `api.research` may receive a `Callable[[], frozenset]` for listed medicine terms; it still imports no local store | EXT-18 test |

Dependencies on ADR-018 tasks:

- 7.2 needs `daily_history` (HEALTH-01 and HEALTH-02).
- `contracts.py` waits for HEALTH-01, `local_sync.py` for HEALTH-07 and the navigation links for HEALTH-08.
- The rows above wait for HEALTH-04 and HEALTH-06.
- The journal row also waits for ADR-018's Phase B gate.

Features 1, 2, 3 and 5 do not depend on ADR-018 code otherwise.

## 11. Threat model

These extend LOCAL_STORAGE I1–I*, ADR-017 and ADR-018 HC1–HC9 and HB1–HB8.

| ID | Threat | Mitigation | Verified by |
|---|---|---|---|
| EX1 | Medicine names reach an AI provider | No Phase B allowance; research code receives an opaque terms callable only; canary medicine name absent from every outbound body | Import-boundary test; fake-transport canary test across Ask AI and chat |
| EX2 | Pre-send misses a listed medicine with a dose, or the list was not loaded | `listed-medicine-with-number` rule; fail closed with 503 when the snapshot is absent; snapshot replaced in the same request after a write, and marked unloaded if the replacement fails (L3) | Unit cases (brand, multi-word, accents, PT/ES dose words, numbers before and after); route test with an unloaded snapshot; fault injection on snapshot replacement |
| EX3 | The app appears to advise doses or timing | No parsing of amount or schedule; no next-dose, due or adherence fields in any payload; fixed notices | Schema assertion that no route returns those keys; banned-word scan of templates and payload strings; health-safety review |
| EX4 | Journal text reaches AI or logs | No import path; Phase B separately gated and off; full pre-send check plus `listed-medicine-name`, email, URL and phone rules on selected entries, blocking without redaction (J-1, M6); expand and re-rank only (HB-1); no logging of bodies | Import-boundary test; log-capture canary; outbound canary; canary listed medicine in a note → 422 |
| EX5 | Journal or medicine text readable at rest | AES-GCM sealing on both backends; only dates, kind and form in the clear | Canary text absent from raw `.sqlite3` bytes and from `pg_dump --data-only` |
| EX6 | Replay of an older sealed row under a new revision | Revision in the AAD (PostgreSQL); the whole record sealed under its ID (SQLite) | Unit test that swaps ciphertexts and expects the unreadable error |
| EX7 | Lost update from two tabs | `revision` compare-and-set; 409 | Concurrency test |
| EX8 | CSRF or a foreign page writes entries | `owner_only`; Origin must equal the dashboard origin; JSON content type | Route tests with missing or foreign Origin and a form content type |
| EX9 | XSS through names, notes, tags or unit labels | `textContent` only; IDs re-validated before building links | Script-bearing fixtures in the browser harness |
| EX10 | A unit misconverted, or a guessed scale | Rule table only; unknown units are not plotted; raw values kept | Rule tests per alias and conversion; unknown-unit fixture |
| EX11 | Parser change duplicates or alters records | Same dedupe path; backfill idempotent; originals untouched | Replay and backfill-twice tests on both backends; parity test |
| EX12 | Out-of-plot values read as clinical flags | Edge chevrons with "a chart limit, not a judgement", distinct from the lab hollow diamond (V-1); `pair_reversed` state (V-2); shapes, not colours; no ranges or categories | Health-safety review; browser fixtures that check no hollow diamond on any vitals chart |
| EX13 | Plan comparison read as judgement | No percentages or difference figures; no ticks, crosses, bars, ratios, streaks or per-day colours (P-1); banned words | Banned-word test on payload text and templates; review |
| EX14 | Report or backfill prints values or runs against live services | Counts-only output; `_running` guard; read-only by default | Canary names, dates and values absent from stdout and stderr; guard test |
| EX15 | Timeline exposes journal text on a shared screen | Local only (as records); **Hide note text** toggle | Accepted residual |
| EX16 | Large windows slow the dashboard on SQLite | Window caps (366 days for history and timeline); caches keyed on store version; single flight in the UI | Timing test at synthetic volume |
| EX17 | Restore brings back deleted entries | As ADR-015 Consequences; no ledger | Accepted residual, documented |
| EX18 | Print view leaks name or notes, or is taken for an authoritative list | Name never printed; notes opt-in per print; static page that reads `/v1/` with `textContent` (L6); M-1 header and "Doses you logged (may be incomplete)" | Browser test of the print view content; route test that `/medicines/print` returns the same bytes whatever the data |
| EX19 | Dose dates and `form` in the clear allow inference of a regimen (L7) | Name, amount, schedule and notes encrypted; local roles only | **Accepted residual** (3.2) |
| EX20 | Journal Phase B leaks a medicine, a value or another person's details (J-1, M6) | 5.3 checks; separate switch; stop latch | Canary tests in EXT-J6 |

## 12. Health wording rules

Fixed texts (for health-safety review; changes need review):

| Where | Text |
|---|---|
| Medicines notice (M-3) | "Entered by you. This app does not check, suggest or change amounts or schedules, and does not check interactions. Discuss any change with your clinician." |
| Medicines heading (M-3) | "Current (by the dates you entered)" |
| Field labels | "Amount (as entered)", "Schedule (as entered)", "Doses you logged (may be incomplete)" (M-1), "No stop date entered", "Start date not set" |
| Print header (M-1) | "Medicines and supplements as entered on this PC on {date}. Copied as typed; not checked by this app; may differ from current prescriptions. Doses logged are only those the owner entered and may be incomplete. Not a prescription or medication reconciliation." |
| Lane caption | "Dates you entered. Shown for reference only; the chart does not link a medicine to this result." |
| Pre-send reason | "This names a medicine on your list next to a number, which can look like your dose. Remove the number or ask about the medicine in general terms." |
| Chat and Ask AI notice | "This question mentions a medicine or supplement. Any change to it is for you and your clinician to decide." |
| Nutrition | ADR-019 4.2's own fixed notice and confirmation box, triggered by a current listed medicine as in 3.6. No new nutrition text. |
| Out of plotting range (V-1) | Edge chevron (▲ or ▼) with "Outside the plotted range ({low}–{high} {unit}). Shown as received. This is a chart limit, not a judgement." |
| Reversed blood-pressure pair (V-2) | "Systolic not above diastolic as received. Shown as received, not drawn." |
| Journal entry in a research share (J-1) | "This chat cannot assess symptoms. It only uses your note to choose papers. For new, severe or worrying symptoms, contact your clinician." Blocked-note reason: "This note names a medicine or supplement. Medicines are never shared with AI. Remove the name or choose another note." |
| Unknown unit | "Unit not recognised: shown as received, not drawn." |
| Zero | "Recorded as 0" |
| Sleep basis | "From your watch's sleep segments" / "From the daily sleep summary" |
| Plan | "Planned", "Recorded", "Not in the plan", "No data synced for this week", "Compared with the plan saved on {date}; your plan may have been different then." |
| Journal | "Your notes stay on this PC. They are never sent to an AI service unless you choose to share one in a research conversation." (The second sentence is shown only when OD8 is built and on.) |

Banned in these features' UI strings and payload text, as whole words or phrases (tested): normal, abnormal, healthy, unhealthy, elevated, hypertension, hypotension, "stage 1", "stage 2", optimal, good, bad, poor, excellent, improve, improving, worsening, risk, safe, unsafe, dangerous, recommended, should, missed, overdue, due, "next dose", adherence, compliance, "on track", behind, ahead, achieved, failed, "goal met", "well done", interaction, "too high", "too low", "days since", "last injection was", interval (M-3). "Sleep stages" is an allowed noun phrase. The fixed notice's own phrase "does not check interactions" is the one allowed use of "interactions", as a plural noun inside that notice.

Never show: reference ranges, blood-pressure categories, VO2 max fitness classes, body-fat classes, adherence, dose arithmetic, inferred dose dates, and, in the plan comparison, ticks, crosses, progress bars, ratios, streaks or per-day colours (P-1).

## 13. Failure modes and operability

| Failure | Behaviour |
|---|---|
| PostgreSQL starting or schema behind | 503 with `storage` reason. Each card or section shows its own error, and the others still render. |
| A sealed medicine or journal row does not open | That list returns 503 "Local storage unavailable" and nothing partial. The status line names the store ("Medicines could not be read on this PC"). `scripts/local_storage.py status` (existing command) gains a count of unreadable rows per new table, never content (EXT-27). |
| Terms snapshot not loaded, or its replacement failed after a write (L3) | Ask AI and chat refuse with 503 `medicine_list_unavailable`. The Research page shows "Your medicines list could not be read, so questions are paused." |
| `listed_summary()` unreadable in nutrition (L3) | Treated as `any_current = true` (stricter banner and confirmation), or 503 |
| Backfill interrupted | Rerun resumes; dedupe makes it idempotent |
| Unknown unit flood (setting changed on the iPad) | Readings are not drawn. The Units panel shows counts. The owner turns HealthyApps **Localize Units** off (HEALTH_AUTO_EXPORT setup). |
| Plan cleared | Revision with `cleared = true`; later weeks show "No weekly training plan saved" |

Operations: no new scheduled task or service. The vitals backfill and the workout `--report` are run by the owner (OD7). `docs/architecture/HEALTH_AUTO_EXPORT.md` gains a paragraph on the new metrics and the backfill (EXT-30).

## 14. Migration, rollout and rollback

**Rollout order**:

1. Feature 5 (independent).
2. Unit rules and parser (feature 2), behind no switch: the new records are additive.
3. Stores and migration (features 1, 3, 4).
4. Routes and wiring.
5. UI.
6. Owner runs: migration `apply` (with its automatic backup), the vitals backfill dry run and then `--apply`, and the workout `--report`.

The running Windows tasks are restarted only with owner approval.

| To undo | Do this |
|---|---|
| Feature 5 | Revert the script and backfill changes. No data change. |
| Parser additions | Revert `apple_full_export.py`. Derived BP and stage rows stay. They are ordinary metric rows, inert to older code (the 7-day trend ignores their names), and are removed by the existing Apple reset scope if wanted. |
| Unit rules and history | Revert the routes and UI. No data change. |
| Medicines, journal, plan revisions | Remove the routes and nav links. SQLite: the new files are ignored by older code; delete them only with owner consent. PostgreSQL: a later forward migration drops the tables only when the owner agrees; the same file replaces the view back to the definition it had before `health_record_extensions`. |
| Pre-send rule | Revert the `listed_terms` argument; the existing rules are unchanged. |
| Whole change on PostgreSQL | `pre-postgres-cutover` style tag plus the migration's automatic backup |

## 15. Test strategy

Every task runs both Ruff commands from CLAUDE.md on its paths and `node --check` on changed scripts. Synthetic fixtures only.

| Level | Content | Command |
|---|---|---|
| Rules | Every alias and named conversion; unknown unit; zero; range edges; `Cal` versus `cal`; BP order; body fat `%` ≤ 1 lands out of range | `uv run --locked pytest -q tests/unit/test_apple_metric_rules.py` |
| Parser | Synthetic HAE v2 fixtures: BP complete, BP missing diastolic, kPa, sleep summary with all stages, summary without stages, segments; `projection_counts`; replay stores nothing new | `uv run --locked pytest -q tests/unit/test_apple_full_export.py` |
| History | Daily last versus mean; DST days; 366-day cap; segment versus summary precedence; `asleep_hours` equals the Sleep figure; excluded counts | `uv run --locked pytest -q tests/unit/test_apple_metric_history.py` |
| Parity | `metric_history`, `metric_units`, medicines, journal, plan revisions, the plan comparison and timeline payloads identical on SQLite and PostgreSQL for the same synthetic input | `uv run --locked pytest -q --postgres tests/integration/localdb/test_extensions_parity.py` |
| Stores | CRUD, revision 409, cascade, unreadable row fails closed, AAD swap, canary text absent from raw files and the dump | `uv run --locked pytest -q tests/unit/test_medicines.py tests/unit/test_journal.py` and `--postgres tests/integration/localdb/test_medicine_store.py tests/integration/localdb/test_journal_store.py` |
| Schema | Checks, grants (revision tables insert-only, cascade works), view columns unchanged, reset scopes closed under foreign keys | `uv run --locked pytest -q --postgres tests/integration/localdb/test_schema.py tests/integration/localdb/test_maintenance.py` |
| Pre-send | Listed names with numbers before and after, dose words, years and ordinals not flagged, brand names, accents, multi-word, not-listed names unaffected, 503 when unloaded, notices | `uv run --locked pytest -q tests/unit/research/test_presend_medicines.py` |
| Privacy | Import boundary (research ⟂ journal and medicines stores); canary journal text and medicine name absent from outbound bodies, logs and tables | `uv run --locked pytest -q tests/unit/research/test_extension_privacy.py` |
| Plan | Revisions in force at week start; `earliest_saved`; cleared plan; DST week edges; type mapping; `no_data` versus `none_recorded` (both rules); banned words | `uv run --locked pytest -q tests/unit/test_plan_comparison.py` |
| Report | Each of the five reasons from a crafted synthetic archive; the invariant; counts-only stdout (canaries); guard refusal | `uv run --locked pytest -q tests/unit/test_backfill_report.py` and `--postgres tests/integration/localdb/test_backfill_report.py` |
| Routes | Owner-only, Origin, content type, size limits, 422 fixed text, CSP equals DEFAULT_CSP on every new route and page | `uv run --locked pytest -q tests/unit/test_local_sync.py` |
| Browser | Throwaway harness (CLAUDE.md) at 320 and 1280 px, light and dark: medicines CRUD and print view; lane collapsed and expanded; timeline filters and composer; BP and stage cards; every state of section 2; Units panel; plan card states; no horizontal overflow; keyboard; script-bearing fixtures | `uv run --locked pytest -q tests/integration/test_extensions_browser.py` |
| Health-safety | Section 12 strings, chart states and notices | Review report |

## 16. Alternatives considered

| Alternative | Why not |
|---|---|
| Medicines inside `ClinicalStore` and `personal_clinical.py` | A 71 KB file under concurrent edit, and clinical reset semantics. A separate store keeps paths disjoint. |
| Medicines parsed into amount and unit fields | Invites checks and arithmetic the owner excluded |
| Import Apple Health Medications | Not what the owner asked; Apple's schedule is not the prescription text |
| One `blood_pressure` record with two values in `minimum`/`maximum` | Misuses the heart-rate range columns and breaks their order check |
| A new PostgreSQL table for BP | Not needed; two metric names reuse every existing path |
| Daily stage totals as a stored table | A second copy (ADR-015 rejected that); a pure projection is enough |
| Journal on its own page | The owner asked for it on the timeline; one page avoids a second list of the same entries |
| Plan comparison against the current plan only | Silently rewrites history when the plan changes |
| Combining medicine and journal tables in one SQLite file | Different reset scopes and key purposes; two files keep both clear |
| Client-side listed-medicine check | Would place the list in page script and in any cached response |

## 17. Decisions

### 17.1 Design decisions: lead decisions under owner approval (11 December 2026)

The owner approved the whole scope and asked for the safer recommended defaults. The lead adopted every recommendation below exactly as written. None of them is open.

| ID | Question | Decision | Applies to |
|---|---|---|---|
| OD1 | The companion has no clinician summary (TASK-031 is synthetic-only). What does "feeds the clinician summary" mean? | A local **print view** of the medicines list. FHIR export of real data is a separate decision later. | EXT-19 print part |
| OD2 | Store medicine names encrypted, or as plaintext columns as ADR-015 D1 allows for test names? | **Encrypted**, with amount, schedule and notes. No query needs the name, and it is among the most sensitive fields. | EXT-01, 10, 11 |
| OD3 | Keep a dose-date log so dose dates appear beside results? | **Yes**: the owner enters each dose; nothing is ever inferred | EXT-01, 10, 11 |
| OD4 | Basis for planned and recorded history | Record plan revisions from now on. Earlier weeks are compared with the earliest saved plan, **labelled**. | EXT-01, 14, 15 |
| OD5 | Timeline and lane placement | A new **`/timeline`** page that also holds the journal. A medicine lane under expanded result charts, **collapsed by default**, showing every overlapping medicine, with hide in page memory and no automatic pairing | EXT-20, 21 |
| OD6 | How the iPad sends HRV and body fat (names, units, whether body fat is 0–1) | After the build, the **owner** reads Data sources › Units (names, unit labels, counts). An agent sees them only with the owner's authorisation. Until a named rule exists, out-of-range values stay visibly out of range (4.2). | Relying on the new cards |
| OD7 | Filling blood-pressure and sleep-stage history | A count-only **vitals backfill** from the archive (dry run, then `--apply`), not manual re-sends from the iPad | EXT-31 |
| OD8 | Which journal fields Phase B may send when the owner selects an entry | Text and tags, dates as whole months, identifier scan, a separate off switch. Built only after ADR-018's Phase B gate. | EXT-J6 |

### 17.2 Lead

| ID | Decision |
|---|---|
| L1 | PostgreSQL migration numbers are assigned at merge, in build order. Design documents name migrations (`health_record_extensions`) and never number them. Another migration, such as STORAGE-10b's goal-planning one, may take an earlier number. |
| L2 | Ordering against ADR-018 tasks in shared files: `contracts.py` after HEALTH-01; `local_sync.py` after HEALTH-07; navigation links after HEALTH-08; `health_stats.py` and `health_page.js` after HEALTH-04 and HEALTH-06. Accepted. |
| L3 | EXT-00 (security plus health-safety review, read-only) runs in parallel and blocks only EXT-18 and EXT-J6. Accepted. **Amended 11 Dec 2026:** EXT-00 was held on 11 Dec 2026 (dispositions in HEALTH_PAGE_AND_CHAT §15). On the health reviewer's recommendation, its dispositions also gate the wording in EXT-03, EXT-09, EXT-19, EXT-22 and EXT-26, by EXT-28 at the latest. |
| L4 | ADR index: ADR-018 and ADR-019 are listed; the lead adds ADR-020. |

## 18. Build task graph

Rules: write paths are exclusive while a task runs. "After X" means X is merged into the integration tree. Every Python task also runs `uv run --locked ruff check <its paths>` and `uv run --locked ruff check --select S src/api`. Every JS task runs `node --check` on its files. PostgreSQL tests need `--postgres` (Docker or `PHI_TEST_DATABASE_URL`). No task touches the owner's live services, `<profile>` or `.env`.

| ID | Role | Depends on | Write paths (exclusive) | Acceptance | Validation |
|---|---|---|---|---|---|
| EXT-00 | security-engineer, health-safety-reviewer | — | None (read-only) | **Done 11 Dec 2026; dispositioned in HEALTH_PAGE_AND_CHAT §15.** Blocks EXT-18 and EXT-J6, and gates the wording in EXT-03, EXT-09, EXT-19, EXT-22 and EXT-26 (L3 as amended). A health-safety re-check of the amended sections runs in EXT-29. | Review reports |
| EXT-01 | database-engineer | G1 (OD2–OD4 decided); number from the lead at merge (L1); rebase the view on the latest `timeline_event` definition | `src/api/localdb/migrations/<number at merge>_health_record_extensions.sql`, `src/api/localdb/maintenance.py` (`RESET_SCOPES`, `RESET_LABELS` only), `tests/integration/localdb/test_schema.py` (new cases), `tests/integration/localdb/test_maintenance.py` (new cases) | 9.1 tables, checks, grants and view; view columns unchanged; reset scopes closed; dry run then apply on an empty DB; status clean | `uv run --locked pytest -q --postgres tests/integration/localdb/test_schema.py tests/integration/localdb/test_maintenance.py tests/integration/localdb/test_migrate.py` |
| EXT-02 | backend-engineer | after HEALTH-01 touches `contracts.py`, or none in flight | `src/api/localdb/contracts.py`, `tests/unit/test_extension_contracts.py` | 9.3 protocols; `STORE_CONTRACTS` entries | `uv run --locked pytest -q tests/unit/test_extension_contracts.py` |
| EXT-03 | backend-engineer | — | `src/api/apple_metric_rules.py`, `tests/unit/test_apple_metric_rules.py` | 4.2 table exact; states, including `pair_reversed` with precedence over `outside_plotted_range` (V-2); `RULES_VERSION` | `uv run --locked pytest -q tests/unit/test_apple_metric_rules.py` |
| EXT-04 | backend-engineer | 03 | `src/api/apple_full_export.py`, `tests/unit/test_apple_full_export.py` (cases), `tests/fixtures/apple/hae_v2_vitals.json` | 4.3; counts; replay idempotent; `/daily` unaffected; a reversed pair stored as received (V-2) | `uv run --locked pytest -q tests/unit/test_apple_full_export.py tests/unit/test_apple_daily_totals.py tests/unit/test_upload_spool.py` |
| EXT-17 | backend-engineer | — (sync store files free) | `src/api/workout_originals.py` (new), `src/api/sync_store.py` (backfill methods only), `src/api/localdb/sync_store.py` (backfill methods only), `scripts/backfill_workout_details.py`, `tests/unit/test_backfill_report.py`, `tests/integration/localdb/test_backfill_report.py` | Section 8; five reasons; invariant; `--storage`; counts-only output; guard | `uv run --locked pytest -q tests/unit/test_backfill_report.py tests/unit/test_workout_store.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_backfill_report.py` |
| EXT-05 | backend-engineer | 02, 03, 04, 17; HEALTH-01 not in flight | `src/api/apple_metric_history.py` (new), `src/api/sync_store.py` (`metric_history`, `metric_units`, `backfill_derived_metrics` only), `tests/unit/test_apple_metric_history.py`, `tests/unit/test_vitals_backfill.py` | 4.4 on SQLite; stage rules; cache; backfill idempotent | `uv run --locked pytest -q tests/unit/test_apple_metric_history.py tests/unit/test_vitals_backfill.py tests/unit/test_sync_store_status.py` |
| EXT-06 | database-engineer | 02, 05, 17 | `src/api/localdb/metric_history.py` (new), `src/api/localdb/sync_store.py` (delegating methods and `backfill_derived_metrics` only), `tests/integration/localdb/test_metric_history.py` | Parity with 05 for every family across zones; backfill route `backfill`; idempotent | `uv run --locked pytest -q --postgres tests/integration/localdb/test_metric_history.py tests/integration/localdb/test_sync_store.py` |
| EXT-07 | backend-engineer | 05, 06 | `scripts/backfill_apple_vitals.py`, `tests/unit/test_backfill_apple_vitals.py` | 4.5; dry run default; guard; counts-only output; both storages | `uv run --locked pytest -q tests/unit/test_backfill_apple_vitals.py` |
| EXT-08 | backend-engineer | 05 | `src/api/health_metrics_routes.py`, `tests/unit/test_health_metrics_routes.py` | 4.6; 422 and 503 bodies; owner-only | `uv run --locked pytest -q tests/unit/test_health_metrics_routes.py` |
| EXT-10 | backend-engineer | 02; OD2, OD3 | `src/api/medicines.py` (store, `MedicineTerms`, router, print page handler), `tests/unit/test_medicines.py` | 3.1–3.3 on SQLite; revision 409; cascade; AAD; canary absent from file bytes; no amount parsing; `include` filter on `GET /v1/medicines`; the print handler serves a static file only (L6); snapshot marked unloaded when its replacement fails after a committed write (L3) | `uv run --locked pytest -q tests/unit/test_medicines.py` |
| EXT-11 | database-engineer | 01, 02, 10 | `src/api/localdb/medicine_store.py`, `src/api/localdb/config.py` (`KEY_PURPOSES`: `pg medicine v1` only; one writer at a time with NUT-05 and EXT-13), `tests/integration/localdb/test_medicine_store.py` | Payload parity with 10; canary absent from `pg_dump` | `uv run --locked pytest -q --postgres tests/integration/localdb/test_medicine_store.py` |
| EXT-12 | backend-engineer | 02 | `src/api/journal.py`, `tests/unit/test_journal.py` | 5.1–5.2 on SQLite; tags; canary absent from file bytes | `uv run --locked pytest -q tests/unit/test_journal.py` |
| EXT-13 | database-engineer | 01, 02, 12 | `src/api/localdb/journal_store.py`, `src/api/localdb/config.py` (`KEY_PURPOSES`: `pg journal v1` only; one writer at a time with NUT-05 and EXT-11), `tests/integration/localdb/test_journal_store.py` | Parity with 12; only `entry_date` in the clear | `uv run --locked pytest -q --postgres tests/integration/localdb/test_journal_store.py` |
| EXT-14 | backend-engineer | 02; HEALTH-01 merged (HEALTH-02 for the PostgreSQL run); STORAGE-10b not in flight in `personal_profile.py` | `src/api/personal_profile.py` (revision table, `plan_revisions`, append inside `update`), `src/api/plan_comparison.py` (new, pure and router), `tests/unit/test_plan_comparison.py`, `tests/unit/test_personal_profile.py` (cases) | 7.1–7.2; seeding; cleared plan; DST; banned words | `uv run --locked pytest -q tests/unit/test_plan_comparison.py tests/unit/test_personal_profile.py tests/unit/test_goal_planning.py` |
| EXT-15 | database-engineer | 01, 14 | `src/api/localdb/profile_store.py` (revisions only), `tests/integration/localdb/test_profile_store.py` (cases) | Parity with 14; same-transaction append; cascade on profile delete | `uv run --locked pytest -q --postgres tests/integration/localdb/test_profile_store.py` |
| EXT-16 | backend-engineer | 10, 12 (11, 13 for the PostgreSQL run) | `src/api/record_timeline.py`, `tests/unit/test_record_timeline.py` | Section 6; window and page caps; identical payload on both backends | `uv run --locked pytest -q tests/unit/test_record_timeline.py`; `--postgres` run of the parity cases |
| EXT-18 | backend-engineer | 00; 10; RESEARCH-12 merged; nobody else in `ask.py` (CHAT-03 coordinated) | `src/api/research/ask.py` (`listed_terms`, new code and reason, `notices`), `src/api/research/presend_terms.py` (new, folding only), `tests/unit/research/test_presend_medicines.py`, `tests/unit/research/test_extension_privacy.py` | 3.6 rows 2–3; fail closed; import boundary; canaries | `uv run --locked pytest -q tests/unit/research/test_presend_medicines.py tests/unit/research/test_extension_privacy.py tests/unit/research` |
| EXT-19 | frontend-engineer | 3.3 contract; OD1 | `src/api/medicines_ui.html`, `src/api/medicines_ui.js`, `src/api/medicines_ui.css`, `src/api/medicines_print.html` | 3.4, print view; M-1 print header and "Doses you logged (may be incomplete)"; M-3 notice, "Current (by the dates you entered)" heading and the added banned phrases; print view as a static page reading `/v1/medicines` with `textContent` (L6); section 2 states; 320 and 1280, light and dark | `node --check src/api/medicines_ui.js`; Chromium harness with intercepted APIs |
| EXT-20 | frontend-engineer | Section 5–6 contracts; OD5 | `src/api/timeline_ui.html`, `src/api/timeline_ui.js`, `src/api/timeline_ui.css` | Section 6 UI and composer; Hide note text; 320 and 1280 | `node --check src/api/timeline_ui.js`; Chromium harness |
| EXT-21 | frontend-engineer | 3.3 lane contract; OD5; nobody else in `panels_ui.*` | `src/api/medicine_lane.js` (new), `src/api/panels_ui.js`, `src/api/panels_ui.html` | 3.5 lane; collapsed default; caption; no pairing | `node --check src/api/medicine_lane.js src/api/panels_ui.js`; `uv run --locked pytest -q tests/unit/test_panels_page.py`; Chromium harness |
| EXT-09 | frontend-engineer | 4.6 contract; nobody else in `sync_ui.*` | `src/api/vitals_ui.js` (new), `src/api/sync_ui.html`, `src/api/sync_ui.js` (hooks and favourites only), `src/api/health_ui.css` (one appended block) | 4.7; every state, with edge chevrons for `outside_plotted_range` and no hollow diamond on any vitals chart (V-1), and `pair_reversed` listed, not drawn (V-2); 320 and 1280, light and dark | `node --check src/api/vitals_ui.js src/api/sync_ui.js`; `uv run --locked pytest -q tests/unit/test_favorite_metric_trend.py tests/unit/test_theme_ui.py`; Chromium harness |
| EXT-22 | frontend-engineer | 09; 7.2 contract | `src/api/plan_comparison_ui.js` (new), `src/api/sync_ui.html` (container and script tag), `src/api/health_ui.css` (one appended block), `src/api/profile_ui.html` (link only) | 7.3; states; no judgement words; no ticks, crosses, progress bars, ratios, streaks or per-day colours (P-1) | `node --check src/api/plan_comparison_ui.js`; Chromium harness |
| EXT-23 | backend-engineer | 08, 10, 12, 14, 16, 18; HEALTH-07 merged; STORAGE-10 backend selection | `src/api/local_sync.py` (router mounts, pages, assets, terms provider into research router, backend construction for the new stores), `tests/unit/test_local_sync.py` (cases) | Owner-only and Origin on every new route; CSP equals DEFAULT_CSP on all; `/medicines/print` mounted as a static owner-only asset (L6); both `--storage` values | `uv run --locked pytest -q tests/unit/test_local_sync.py` |
| EXT-24 | frontend-engineer | 09, 19, 20, 21, 22; HEALTH-08 merged | Nav links in `sync_ui.html`, `clinical_ui.html`, `panels_ui.html`, `profile_ui.html`, `research_ui.html`, `workout_ui.html`, `health_page.html`, `medicines_ui.html`, `timeline_ui.html`; `src/api/theme_ui.js` | Timeline and Medicines links; current-page state; 320 px menu | `node --check src/api/theme_ui.js`; `uv run --locked pytest -q tests/unit/test_theme_ui.py`; Chromium nav check |
| EXT-25 | backend-engineer | HEALTH-04; 05, 10–13 | `src/api/health_stats.py` (inventory additions), `tests/unit/test_health_stats.py` (cases) | Section 10 inventory fields; counts only; parity | `uv run --locked pytest -q tests/unit/test_health_stats.py`; `--postgres` run |
| EXT-26 | frontend-engineer | HEALTH-06; 21, 25 | `src/api/health_page.js`, `src/api/health_page.html` | Section 10 cards, lane and plan rows; any vitals shown use edge chevrons, never the lab hollow diamond (V-1) | `node --check src/api/health_page.js`; Chromium harness |
| EXT-27 | devops-engineer | 10, 12 (11, 13 for the `status` counts) | `scripts/reset_local_health.py`, `tests/unit/test_reset_local_health.py` (cases), `scripts/local_storage.py` (`status` unreadable-row counts for the new tables; SQLite backup file list, if it has one) | New SQLite files covered by reset and backup; `status` shows counts only; refusal rules unchanged | `uv run --locked pytest -q tests/unit/test_reset_local_health.py tests/unit/test_health_scripts.py` |
| EXT-28 | qa-engineer | all of 01–27 except gated ones | `tests/integration/test_extensions_browser.py`, `tests/integration/localdb/test_extensions_parity.py` | Section 15 browser and parity rows on the integrated tree | `uv run --locked pytest -q`, `uv run --locked pytest -q --postgres tests/integration/localdb`, the browser harness, `uv run --locked python scripts/validate_framework.py` |
| EXT-29 | security-engineer, health-safety-reviewer, code-reviewer | 28 | None | No open High; wording approved | Review reports |
| EXT-30 | technical-writer | 29 | `README.md` (short user paragraphs), `docs/architecture/HEALTH_AUTO_EXPORT.md` (metrics, backfill, report), `docs/architecture/HEALTH_RECORD_EXTENSIONS.md` (as built, migrations referred to by name only) | Accurate to the build; no unexecuted claims | `uv run --locked python scripts/validate_framework.py` |
| EXT-31 | lead with owner | 07, 17, 23; owner authorisation for each run; G3 for restarting the tasks | Owner's PC only (owner action) | Migration applied with backup; vitals backfill dry run then apply (OD7); workout `--report` read; Units checked (OD6) | Counts recorded in STATUS.md |
| EXT-J6 | backend-engineer, then frontend-engineer | CHATB-03 to 06 built under ADR-018's Phase B gate (CHATB-00 review); EXT-00; EXT-18 merged (`listed_terms`) | `src/api/research/owner_context.py` (journal items), `src/api/research/ask.py` (`listed-medicine-name` rule only, coordinated with EXT-18's owner), `src/api/research_chat.js` (selector), `tests/unit/research/test_owner_context.py`, `tests/unit/research/test_presend_medicines.py` (cases) | 5.3 as amended: full server `presend_findings` including `personal-health` (M6 over J-1), `listed-medicine-name`, the email, URL and phone rules, block with reasons and never redact (J-1, M6); identifier scan with sources failing closed (M2); J-1 preview notice and M6 consent line; journal text only in expand and re-rank, absent from answer bodies (HB-1); preview hash; separate off switch re-read per request and covered by the stop latch (M4); share log field class; canary listed medicine in a note → 422 | `uv run --locked pytest -q tests/unit/research/test_owner_context.py tests/unit/research/test_presend_medicines.py`; Chromium harness |

**Review findings each task must carry (11 Dec 2026).** Modelled on the health-safety review's "Must change before which task" table. IDs refer to [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026).

| Before | Findings |
|---|---|
| EXT-01 | L7 (header comment names the residual), L8 (named migration, already the rule here as L1) |
| EXT-03 | V-2 |
| EXT-04 | V-2 (stored as received) |
| EXT-09 | V-1, V-2 |
| EXT-10 | L3 (snapshot unloaded on failed replacement), L6 (static print handler, `include` filter) |
| EXT-11, EXT-13 | L4 pattern (key purpose in `KEY_PURPOSES`), L7 |
| EXT-18 | EXT-00 done; no blocking finding |
| EXT-19 | M-1, M-3, L6 |
| EXT-22 | P-1 |
| EXT-23 | L6 |
| EXT-26 | V-1 |
| EXT-J6 | J-1, M6, M2, M4, HB-1 |
| NUT-08 and NUTAI-03 (other doc) | L3 (`listed_summary` failure, server-enforced confirmation) |
| Any commit or PR | M-2 (done: synthetic examples only) |

**Parallel start:** EXT-00 (done), 01, 02, 03, 17, 19 and 20 (contract-first, intercepted APIs). Then 04, 10 and 12. After those: 05 → 06 → 07 → 08, 11, 13, 14 → 15, and 16. The UI tasks follow their contracts. 23 integrates, 24–26 tie in, 27 runs any time after 10 and 12, then 28 → 29 → 30 → 31.

## 19. References (checked 11 December 2026)

- HealthyApps, health metrics format: https://help.healthyapps.dev/en/health-auto-export/export-format/health-metrics (generic `qty`/`date`/`source`; `blood_pressure` `mmHg` with `systolic`/`diastolic`; `sleep_analysis` aggregated `totalSleep`, `asleep`, `core`, `deep`, `rem`, `awake`, `inBed`, `sleepStart`, `sleepEnd`, `inBedStart`, `inBedEnd` in hours, and segments with `value` Awake/Asleep/In Bed/Core/REM/Deep/Unspecified; `heart_rate` Min/Avg/Max `count/min`; HRV SDNN may carry beat-to-beat readings. Resting heart rate, HRV identifier, VO2 max, body mass, body fat and respiratory rate units are **not documented** there.)
- HealthyApps, export format overview: https://help.healthyapps.dev/en/health-auto-export/export-format/ (timestamps `yyyy-MM-dd HH:mm:ss Z`; Version 1 and 2 apply to workouts)
- HealthyApps, workouts format: https://help.healthyapps.dev/en/health-auto-export/export-format/workouts/ (Version 2 adds `id`, `duration`; Version 1 `activeEnergy` object, `route` `lat`/`lon`, `heartRateData` `qty`/`bpm`)
- Health Auto Export wiki, supported data: https://github.com/Lybron/health-auto-export/wiki/Supported-Data (lists Resting Heart Rate, Heart Rate Variability, VO2 Max, Body Mass, Body Fat Percentage, Blood Pressure (Systolic/Diastolic), Sleep Analysis; no identifiers or units)
- PostgreSQL 17, CREATE VIEW: https://www.postgresql.org/docs/17/sql-createview.html ("The new query must generate the same columns … but it may add additional columns to the end of the list.")
- Apple HealthKit `bodyFatPercentage` and `HKUnit.percent()`: https://developer.apple.com/documentation/healthkit/hkquantitytypeidentifier/bodyfatpercentage and https://developer.apple.com/documentation/healthkit/hkunit/percent() (**not verified**: the pages did not render for this check; the 0–1 representation is stated as unverified in 4.2)

## 20. Design review amendments (11 December 2026)

The EXT-00 health-safety and security reviews are dispositioned in the shared table in [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026). Findings applied in this document:

- **Health review:** J-1, M-1, M-2 (already done; the examples are generic and synthetic), V-1, V-2, M-3, P-1, and the EXT-00 scope note (L3).
- **Security review:** M2, M4, M6, L3, L6, L7, L8 (already this document's rule L1).

Residual risks recorded here:

- dose dates and `form` in the clear (L7, EX19);
- J-1's `personal-health` exclusion was overridden by M6, so first-person condition notes cannot be shared (5.3).
