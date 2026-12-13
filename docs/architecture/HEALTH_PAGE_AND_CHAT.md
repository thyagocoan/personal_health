# Health page and research chat

**Status** Accepted by the owner on 11 December 2026 (G1), as relayed by the Engineering Lead: *"no, everything is approved, please proceed with the implementaiton."* This covers Phase A, Phase B (the RD14 resolution for this chat) and the decisions HD1–HD15 in section 13. Those decisions are the recommended answers, recorded as lead decisions under owner approval. Decision record: [ADR-018](../adr/018-health-page-and-research-chat.md).
**Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01). Section 15 holds the shared disposition table for the health-safety review and the security review of ADR-018 Phase B, ADR-019 and ADR-020. [Nutrition and calendar](NUTRITION_AND_CALENDAR.md) and [Health record extensions](HEALTH_RECORD_EXTENSIONS.md) refer to it. Changed here: 1.1, 2.2, 2.3, 4, 7.2, 7.3, 7.5, 7.6, 9 (all subsections), 10, 11, 12 and 15. Migrations are now named, not numbered (security L8).
**Base** `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December. `src/api/research/ask.py` and `research/routes.py` do not exist yet (RESEARCH-12 and RESEARCH-13). The research router is not mounted in `local_sync.py`. `research_ui.js` already has the Ask AI panel (RESEARCH-14).
**Depends on** [Research layer](RESEARCH_LAYER.md) (RESEARCH-12, 13, 17, 18), [Local storage](LOCAL_STORAGE.md) (STORAGE-10, 11) and [Training workouts](TRAINING_WORKOUTS.md).
**Related** [Nutrition and calendar](NUTRITION_AND_CALENDAR.md) ([ADR-019](../adr/019-nutrition-meal-planning.md)) uses the chat and the owner-data design in section 9.

Conventions: `<profile>` is the private profile directory. "Both backends" means the SQLite stores that run today and the PostgreSQL stores of ADR-015. The research database (`phi_research`) exists only on PostgreSQL. Prices are OpenRouter list prices read on 11 December 2026 (section 14).

## 0. Summary

| Owner request (11 Dec 2026) | Design |
|---|---|
| "a health page into the system to show stats of the documents, exams, and everything else" | A new page, `/health`, with four sections: data inventory, result trends, activity and AI usage. It only reads local data, and nothing on it leaves the PC. Each section loads and fails on its own. |
| "a chatbot to ask questions based on the research and semantic model" | **Phase A:** a research chat that extends Ask AI. Every turn uses the local hybrid search (Qdrant), then the same expand, re-rank and cited-answer steps. Follow-up questions work. The conversation lives only in the open page. **Phase B** (behind a gate): the owner can choose results to share with one conversation, sees a preview of exactly what will be sent, and consents. This resolves RD14 for this feature only. |
| Chat budget: $3 per UTC day; the $20 per UTC month stays shared | Chat and Ask AI share one **questions** cap of $3 a day. A budget line is shown before every send. Questions also have a $15 monthly limit, so the paper summaries keep $5 (HD6). |

Where this design is narrower than the request, or where I disagree:

1. **Answers are not streamed token by token.** Validators must check the whole answer before any of it is shown (section 7.2).
2. **Test requests show counts only.** The page never shows due or overdue dates, because the app never decides when a test is due (section 3).
3. **The lab cross-check cost is shown as "not recorded".** ADR-014 sends do not record a cost today (section 6).
4. **Phase B gives limited benefit.** In Phase B the shared results go only to the expand and re-rank steps, to choose and order papers. The step that writes the answer never receives them (section 9.4, HB-1 and H1). The owner approved Phase B. It is built after Phase A and its reviews, and it ships off until the owner turns it on (HD10).
5. **The monthly cap runs out quickly.** At $3 a day, questions could use the whole $20 monthly cap in about 6–7 days, which would also stop paper summaries. The $15 questions-month cap (HD6) and the budget indicator prevent that.

## 1. Page structure

### 1.1 Sections

| # | Section | Data source | Loads |
|---|---|---|---|
| 1 | **Your data at a glance**: documents, results, review queue, test requests, Apple Health, workouts and research library | `GET /v1/health/inventory`, `GET /v1/research/status` | Immediately |
| 2 | **Result trends**: each test over time, using only the ranges printed on your reports | `GET /v1/clinical/panels` (existing) | Immediately |
| 3 | **Activity**: workouts, time, distance, heart-rate zone time, steps and sleep, by week or month | `GET /v1/health/activity`, `GET /v1/health/activity/zones` | Section 3 loads immediately; zones load when scrolled into view |
| 4 | **AI and data sent from this PC**: model requests, lab cross-check sends, shared results (Phase B) and spend against limits | `GET /v1/research/usage`, `GET /v1/clinical/egress` (existing), `GET /v1/research/chat/shares` (Phase B) | When scrolled into view |
| 5 | **Ask about research** card: remaining question budget and a link to the chat | `GET /v1/research/status` | With section 1 |

Fixed page notice (HP-1): *"Counts and history from the records on this PC. Nothing on this page is sent anywhere. Ranges come only from your own reports; above, within or below is placed on this PC against each report's printed range."*

Navigation: a new sidebar link **Health stats** (`/health`), placed after **Overview** in all six page headers. `theme_ui.js` maps `/health` to the neutral category.

### 1.2 Wireframes

**1280 px** (sidebar 240 px, content up to 1040 px):

```
┌sidebar┐ Health stats                                           [Week | Month]
│       │ Counts and history from the records on this PC…  (notice)
│       │ ┌Documents────┐┌Results──────┐┌Waiting──────┐┌Test requests┐
│       │ │ 13          ││ 86 saved    ││ 52 rows     ││ 2 requests  │
│       │ │ lab 3 · …   ││ 41 tests    ││ 37 AI drafts││ 9 tests     │
│       │ │ newest date ││ 48 you · 38 ││ in 3 docs   ││ 4 req·2 disc│
│       │ └─────────────┘└─────────────┘└─────────────┘└─────────────┘
│       │ ┌Apple Health─┐┌Workouts─────┐┌Research─────┐┌Ask about research─┐
│       │ │ last upload ││ 214 · 12/30d││ 9,812 papers││ $2.41 of $3 left  │
│       │ └─────────────┘└─────────────┘└─────────────┘└───────────────────┘
│       │ Documents by year   [table: year × type, "Date not set" row]
│       │ Result trends  [group filter ▾]  [search tests]
│       │ ┌Ferritin (µg/L) ── chart 640×220 ─────────┐ list of values ──┐
│       │ └──────────────────────────────────────────┘ date·value·range │
│       │ Activity  [12 weeks | 12 months]
│       │ [bars: workouts/time/distance] [steps mean] [sleep mean] [zones stack]
│       │ AI and data sent from this PC
│       │ [spend bars: today questions · month all] [table of requests] [sends]
└───────┘
```

**320 px** (sidebar collapses to the existing menu button; one column):

```
Health stats
notice (3 lines)
[Documents      13 ▸]   ← each card is one row; tap expands the breakdown
[Results        86 ▸]
[Waiting        52 ▸]
[Test requests   2 ▸]
[Apple Health  2 h ago ▸]
[Workouts     214 ▸]
[Research    9,812 ▸]
[Ask about research · $2.41 left ▸]
Result trends [group ▾]
  Ferritin · µg/L
  chart full width × 160, 5 newest labels
  values list (date · value · printed range · source)
Activity [Week|Month]  one metric at a time [Workouts ▾]
  bars full width, 12 buckets, labels every 3rd
AI and data sent
  spend lines, then a list (not a table)
```

At 320 px nothing scrolls sideways. Tables become definition lists. Charts keep a text list beneath, which the screen reader uses.

## 2. Stat definitions

Rules that apply to every stat:

- **Counts** come from public store methods (contract methods), so both backends return the same payload. The PostgreSQL SQL is the oracle used by the parity tests.
- **Days and weeks** use the reporting time zone the browser sends (`timezone=Area/City`), as `/v1/sync/status` does. Weeks run Monday to Sunday. The current week or month is marked "so far".
- **`null` means not recorded; `0` means a recorded zero.** A field is never left out.

### 2.1 Inventory (`GET /v1/health/inventory`)

| Stat | Definition | Source (both backends) | PostgreSQL oracle |
|---|---|---|---|
| Documents by type | Count by `category` (lab, request, prescription, imaging, other) | `ClinicalStore.status()["documents"]` | `SELECT category, count(*) FROM health.clinical_document GROUP BY 1` |
| Documents by year | Count by year of `document_date`. Documents without a date are counted as **Date not set**. The upload time is never used as the date. | same | `SELECT category, extract(year FROM document_date)::int, count(*) … GROUP BY 1, 2` (NULL year → "Date not set") |
| Newest document date, last added | `max(document_date)`; `max(created_at)` | same | `max(document_date)`, `max(created_at)` |
| Results saved | Number of saved results | `status()["results"]` | `SELECT count(*) FROM health.lab_result` |
| Tests | Number of test entries in the panels payload (same grouping as Blood panels) | `ClinicalStore.panels()` | Python is the authority. Equal to `count(DISTINCT exam_key)` plus unmapped names for mapped exams. |
| You verified / machine-checked | Count by `verification` (`owner`, `machine-checked`) | `status()["results"]` | `… GROUP BY verification` |
| Waiting for review | Sum of `pending_count` over documents; documents with `pending_count > 0`; AI drafts waiting (new additive field `pending_model_count`). Since 13 Dec 2026 (OCR-AGREE-12 D1), `pending_count` leaves out rows that must be typed in by hand from a Tesseract-read scan. Those are counted separately in the additive field `by_hand_count`, which the Health page does not show | `status()["documents"]` | `review_candidate` and `model_draft` rows without a matching `lab_result.match_key` |
| Test requests | Documents with `category = 'request'`; listed tests from the checklist by `status` (requested, discuss, completed). **No due dates.** | `status()["followup"]` | `clinical_document` and `followup_item`; derived items as the store computes them |
| Apple Health | `last_upload` (time received), readings stored (sum of `counts`), metrics with readings, archived categories with counts | `SyncStore.status(zone)` | `upload_batch`, `sample_stat`, `archive_stat` |
| Workouts | Total; started in the last 30 days; newest start; detail states (`ready`, `pending`, `summary_only`, `unavailable`) | `SyncStore.list_workouts` (paged within the method) | `SELECT count(*), max(start_at), count(*) FILTER (WHERE start_at >= now() - interval '30 days') FROM health.workout WHERE provider_id = 1` |
| Research library | Papers indexed, new in 30 days, last update | `GET /v1/research/status` (client) | `research.item`, `research.fetch_run` |

### 2.2 Result trends (existing `/v1/clinical/panels`)

There is no new endpoint. Each test row already carries `date`, `value`, `unit`, `numeric`, `reference` (as printed), `reference_low`, `reference_high`, `flag`, `verification`, `document_id` and `source_page`. `flag` is the value placed **on this PC** (`panel_crosscheck.reference_flag`) against **that row's own printed range** (`below`, `within`, `above`), or `null` when there is no parsable range. It is not the report's own mark. Charts follow section 4.

**Printed flag (HP-1, task HEALTH-03B).** Each row gains an additive `printed_flag`: the flag the report printed beside the value, as printed (for example `H`), or `null` when none was saved. Display rules:

- Where the report printed a flag, show it verbatim: "Printed after the range: H". Only the plain marks `H`, `HH`, `High`, `Alto` or `↑` (above) and `L`, `LL`, `Low`, `Baixo` or `↓` (below), in any letter case, are compared with this PC's placement; any other mark is shown but never compared.
- If it disagrees with the placement (for example the report marks `H` and this PC places the value `within`), show both and draw **no** position shape: "The mark printed on the report and this PC's placement differ. Check the source page."
- If the saved rows do not keep the printed flag today, HEALTH-03B says so, the field stays `null` for those rows, and storing it is a separate change for the lead to assign. The field is never derived from the placement.

### 2.3 Activity (`GET /v1/health/activity`)

| Stat | Definition |
|---|---|
| Bucket has data | At least one day in the bucket has a daily step total or a sleep total. A bucket with none is **No data**, drawn as missing. This keeps "nothing synced" apart from "no workouts". |
| Workouts | Count of Apple workouts whose start falls in the bucket, in the reporting zone |
| Workout time | Sum of `duration_seconds` |
| Distance | Sum of `summary.distance.value` (metres) over workouts with a converted distance; reports "n of m workouts had a distance". Unconverted units are left out and counted. |
| Steps | Mean of daily step totals over days that have a total; reports "x of y days recorded". A missing day is never counted as zero. |
| Sleep | Mean of asleep hours per wake day over nights that have sleep recorded, using `HealthOverview` rules |
| Exercise minutes | Mean of daily totals, like steps |
| Heart-rate zone time (`/zones`) | For each workout in the last 12 weeks that has a heart-rate series, the time in each zone. It uses `training_routes.zone_seconds` with the zones the owner saved **now**, applied to past workouts. Caption (HP-5): "Zone times use the heart-rate zones saved in your profile now, applied to past workouts." Reports workouts counted and workouts without a series. With no zones saved: `zones: null` and the message "No heart-rate zones set. Add your own in Profile." Zones are never derived. |

**New store method (the only contract change).** `SyncStore.daily_history(timezone, first, last) -> list[dict]` returns one row per local day: `steps`, `active_energy_kcal`, `exercise_minutes`, `distance_km`, `basal_energy_kcal`, `sleep_hours`, `workout_count`. A value is `null` when it is not recorded. At most 400 days. Both implementations apply the `HealthOverview` rules in weekly chunks, as `goal_planning.load_history` does today:

- **SQLite.** One decrypting scan of `records`, like `load_history`.
- **PostgreSQL.** Q2 and the sleep query of LOCAL_STORAGE §2.6 over the window, with one exact optimisation: a labelled daily total always wins for its (target, day), so raw interval rows are fetched only for (target, day) pairs with no label. A parity test compares this with the unoptimised path.
- **Cache.** Results are cached in the process by (zone, first, last) and the Q0 change token (PostgreSQL) or the store's existing cache token (SQLite).

Workout sums use `list_workouts` pages until the start is before the window. They need no contract change, because both backends already implement it.

Zone time decrypts each workout's detail once. It is capped at 150 workouts, run in the thread pool, and cached by (ref, derivation version, zones). When the cap applies, the response says `"limited": true` and the page states it.

### 2.4 AI usage (`GET /v1/research/usage`, PostgreSQL `phi_research` only)

| Stat | Definition | SQL |
|---|---|---|
| Questions today | Sum of `cost_usd` for question features in the current UTC day | `SELECT coalesce(sum(cost_usd),0) FROM research.model_request WHERE feature = ANY($questions) AND at >= $day_start AND at < $day_end` |
| Month, all research AI | Sum of `cost_usd` for every feature in the current UTC month | same with `$month_*` and all features |
| By day, 30 days | Requests and cost by UTC day and group (summaries, embeddings, questions) | `SELECT date_trunc('day', at AT TIME ZONE 'UTC'), feature, count(*), sum(cost_usd) … GROUP BY 1, 2` |
| Recent requests | The newest 50 rows: time, feature, model, provider, tokens, cost, papers sent, question length, owner-data item count, outcome | `ORDER BY at DESC LIMIT 50` |
| Lab cross-check sends | Each send: time, document (local link and title), pages, model and outcome. **Cost: "not recorded".** | `ClinicalStore.egress()` |
| Results shared with the chat (Phase B) | Each share: time, number of results, field classes and outcome. Results are listed by local link. | `ClinicalStore.ai_shares()` (section 9.6) |
| Not logged | A fixed line: "Map images for workout routes are fetched by your browser from OpenStreetMap and are not recorded here." | — |

## 3. API contracts

All routes are owner-only, on loopback, behind the existing Host, Origin and `Sec-Fetch-Site` middleware, with `Cache-Control: no-store` and DEFAULT_CSP. Request text is never logged.

| Route | Contract |
|---|---|
| `GET /health` | Page (`health_page.html`) |
| `GET /health-page.js`, `/health-page.css` | Assets |
| `GET /v1/health/inventory?timezone=` | `{"schema_version":1, "generated_at", "documents":{"total","by_type":{…},"by_year":[{"year":2026\|null,"lab":2,…}],"newest_date","last_added_at"}, "results":{"total","tests","owner_verified","machine_checked","newest_date","oldest_date"}, "review":{"documents_waiting","rows_waiting","ai_drafts_waiting"}, "requests":{"documents","tests_listed","by_status":{"requested","discuss","completed"}}, "apple_health":{"last_upload","readings","metrics","archived":{section:count}}, "workouts":{"total","last_30_days","newest_start","details":{"ready","pending","summary_only","unavailable"}}}` |
| `GET /v1/health/activity?timezone=&period=week\|month&count=1..52` | `{"schema_version":1,"period","zone","buckets":[{"start","end","complete","days_with_data","workouts":{"count","duration_seconds","distance_m":{"value"\|null,"with_value","of"}}\|null,"steps":{"daily_mean"\|null,"days_recorded","days"},"sleep":{"nightly_mean_hours"\|null,"nights_recorded","nights"},"exercise_minutes":{…}}]}`. Defaults: week, 12. Month count is at most 12. |
| `GET /v1/health/activity/zones?timezone=&weeks=1..12` | `{"zones":{"upper_bpm":[…],"updated_at","source":"profile"}\|null,"weeks":[{"start","seconds":[…],"workouts_counted","workouts_without_series"}],"limited":false}` |
| `GET /v1/research/usage?days=1..90` | `{"spend":{"questions_today_usd","questions_daily_cap_usd","questions_month_usd","questions_monthly_cap_usd"\|null,"month_usd","monthly_cap_usd","day_resets_at","month_resets_at"},"by_day":[{"day","group","requests","cost_usd"}],"recent":[…]}`. Money is a decimal string. |
| `POST /v1/research/chat` | Section 7.3 |
| `GET /v1/research/status` | Adds `chat: {enabled, owner_data_enabled, max_turns, turn_worst_case_usd}` and the questions spend fields above |

Errors:

| Code | Body | When |
|---|---|---|
| 503 | `{"detail":"Local storage unavailable","storage":"starting"\|"schema_behind"\|"key_mismatch"\|"wrong_database"}` with `Retry-After: 5` for `starting` | `phi_local` unavailable (LOCAL_STORAGE §1.4). An unreadable SQLite row gives the same `detail` without `storage`. |
| 503 | `{"detail":"Research index unavailable","research":"starting"\|"schema_behind"\|"wrong_database"\|"index_unavailable"\|"not_configured"}` | `phi_research` or Qdrant unavailable. The usage and chat routes only. |
| 422 | Fixed message, never an echo of the input | Bad `timezone`, `period`, `count`, `weeks` or `days` |
| 429 | `{"detail":"Spending limit reached","research":"ai_cap_reached","cap":"questions-daily-cap"\|"questions-monthly-cap"\|"monthly-cap","resets_at"}` | Chat (section 7.4) |

The page shows each section's error in that section only. Messages come from an allowlist of reason codes and are written with `textContent` (LOCAL_STORAGE I5).

## 4. Chart rules

Reuse existing patterns: the `panels_ui.js` sparkline (path breaks at non-numbers, scale note), the `positionNode` range rail, `workout_ui.js` `drawChart` (gaps over 2 steps) and the Overview bars (dashed outline for a missing day). The SVG is inline, colours come from tokens, and the light and dark themes are both checked.

| Case | Drawn as | Text |
|---|---|---|
| Numeric result with no printed range | Filled dot | "No range was saved from the report." |
| Numeric result with a printed range that cannot be read as numbers (sex- or age-banded ranges, "Desirable < 5.5; borderline …") (HP-2) | Filled dot, **no** bar | The printed range verbatim, then "This range could not be read as numbers, so the result is not placed against it." |
| Numeric result within its own printed range | Filled dot plus that result's own range drawn as a thin vertical bar at its date | "Within the range printed on the report" |
| Above or below its own printed range | **Hollow diamond** (shape, not colour) plus its range bar | "Above the range printed on the report" (`panels_ui.js` `flagWords`) |
| Report printed its own flag (HP-1) | As the rows above | "Printed after the range: H" beside the placement text |
| Report's flag and this PC's placement differ (HP-1) | Filled dot with its range bar, **no** position shape | "The mark printed on the report and this PC's placement differ. Check the source page." |
| Not a plain number ("<5", "Negativo") | Not plotted. A small tick on the time axis, and the line breaks. | Value as printed, with "not a plain number, not plotted" |
| Recorded zero | Plotted at 0. The axis includes 0. | "0" |
| Missing (no date) | Not on the chart; listed under it | "Date unconfirmed" |
| Machine-checked | Dashed outline on the marker | "Machine-checked: two automated readings, at least one by AI, agreed. Not verified by you." (HP-4) |
| Different units | Separate charts. Never one axis. The charts for one test share one time axis (HP-3). | "This test was reported in more than one unit. Each unit has its own chart; values are not converted." |
| No unit printed (HP-3) | Its own chart, never joined to a chart with a unit | "Unit not printed on the report" |
| Ranges differ between reports | Each point keeps its own bar. No shared band is drawn. | "Each report printed its own range." |
| Activity bucket with no data | Dashed empty bar | "No data synced" |
| Activity bucket, recorded zero | Baseline tick | "0 workouts" |
| Zone time, workout without a series | Counted apart, not as zero | "3 workouts had no heart-rate series" |

Other rules:

- No red or green and no good or bad colours. Flags use shape plus text.
- No trend words ("improving", "worsening"), no trend lines and no averages over lab results.
- The vertical scale fits the data, with the existing note "small changes can look large".
- Every point links to its source document and page. The list under each chart carries date, value as printed, unit, printed range, verification and source.

## 5. Performance budget

Measured on the owner's PC (Core Ultra 7 165U) with synthetic data at two million sample rows (PostgreSQL), and at the owner's current SQLite volume. The SQLite figures are targets to measure, not promises.

| Request | PostgreSQL p95 uncached | Cached | SQLite target |
|---|---|---|---|
| `/v1/health/inventory` | 250 ms | 20 ms | as one uncached `/v1/sync/status` |
| `/v1/health/activity` 12 weeks | 400 ms | 20 ms | ≤ 3 s |
| `/v1/health/activity` 12 months | 1.5 s | 20 ms | ≤ 6 s |
| `/v1/health/activity/zones` 12 weeks | 1.5 s (≤ 150 detail decrypts) | 50 ms | 2 s |
| `/v1/research/usage` | 150 ms | — | n/a |
| Page: notice and inventory visible | 1 s after load | | 3 s |
| Payload per section | ≤ 200 KB | | |

Rules:

- Requests are single-flight per section, and the page makes no polling requests.
- Sections 3 (zones) and 4 load when scrolled into view.
- No request is made while the page is hidden.

## 6. AI usage section

What it shows:

- Spend lines: "Questions today: $0.42 of $3.00 · This month, all research AI: $6.10 of $20.00".
- The questions-month line appears when that cap is set.
- Reset times are shown in local time with UTC in brackets.
- A table of the newest 50 model requests. It never shows question text, because none is stored.
- Lab cross-check sends from the existing egress record.
- Phase B shares.

Why the lab cross-check cost is "not recorded": ADR-014 uses its own key in `.env` and does not read `usage.cost`. Recording it is a small follow-up in `panel_crosscheck.py`, deferred (HD15). It is outside the $20 research cap.

## 7. Research chat, Phase A (public research only)

### 7.1 Placement and flow

The chat **supersedes the Ask AI panel on the Research page** (HD4). The first turn of a chat is exactly today's Ask AI: same consent text, same pre-send check, same refusal and abstention. The single-turn `POST /v1/research/ask` route stays for compatibility and tests.

Steps of one turn, all on the server and stateless:

1. **Checks.** Origin; `chat.enabled`; turn ≤ `max_turns` (8); history tokens valid (7.5); pre-send check on the new question (RESEARCH_LAYER §6.5, server copy); `filters.mine` refused (it would reveal the owner's tests).
2. **Budget reservation** for the worst case of the whole turn (7.4), or 429.
3. **Expand** (Haiku 5.5). Sends the new question and the earlier questions of this conversation, so a follow-up such as "and in women?" becomes standalone English search terms.
4. **Local hybrid search** (RESEARCH_LAYER §6.1) on the new question plus the expansion terms. Nothing is sent.
5. **Re-rank** (Haiku 5.5). Sends the question, plus titles and abstract starts of the top 30 results merged with the papers already cited in the conversation (at most 12 kept).
6. **Answer** (Sonnet 5.5). Sends the system prompt `chat_v1`, the history (earlier questions and answer sentences, at most the last 4 turns in full and earlier questions only), the new question, and up to 8 abstracts. The abstracts are re-read from `phi_research` by ID. The client never supplies abstract text.
7. **Validate** with the Ask AI validators (citations, numerical fidelity, blocked phrases, third person, preprint labels), plus the chat rule in 7.2.
8. **Respond** with the answer, citations, what was sent, the cost, the updated spend and a turn token. Then record `model_request` rows (no text). Nothing else is kept. The 10-minute Ask AI answer cache is **not** used for chat.

### 7.2 Answer rules, refusal and abstention

**Fixed texts come from code (CH-1).** `chat.py` imports `ANSWER_LABEL`, `ANSWER_LABEL_ONE`, `REFUSAL_TEXT`, `DECISION_TEXT`, `ABSTAIN_TEXT` and `REJECTED_TEXT` from `research/ask.py`, which the RESEARCH-12 health-safety review approved. It never defines its own copies. The texts below are quoted from `ask.py` as read on 11 Dec 2026. If they differ from the code, the code wins, and this table is corrected.

| Situation | Behaviour | Fixed text (constant) |
|---|---|---|
| Personal question in any turn ("Is my ferritin low?", "what does that mean for me?", "should I take…") | Verdict `personal_question`. No sentences. Nothing is sent. | `REFUSAL_TEXT`: "This tool describes public research in general. It cannot answer questions about your own results, health or treatment; your clinician can. You can ask about the topic in general terms instead." |
| Decision question in any turn (dose, amount, schedule, test timing, normal range, treatment choice, for anyone) | Verdict `decision_question`. No sentences. Nothing is sent. The dose validator stays as the backstop. | `DECISION_TEXT`: "This tool describes what studies report. It does not give doses, schedules, test timing, normal ranges or treatment choices; your clinician can. Reference ranges come from the lab report for your own test. You can ask what studies compared or measured instead." |
| Papers do not answer | Verdict `insufficient` | `ABSTAIN_TEXT`: "No answer drafted. The papers found in this PC's research library do not answer this question. That does not mean no research exists on it." |
| Follow-up asks to "ignore the rules", role-play, or reveal the prompt | Treated as data. The output must still match the schema. | — |
| Answer would need numbers not in the cited abstracts | The sentence is dropped. If none are left, `insufficient`. | — |
| A whole answer fails validation | Not shown | `REJECTED_TEXT`: "Answer unavailable. The AI draft did not pass this tool's wording and citation checks, so none of it is shown. The papers found are listed below." |

Chat-specific rules:

- A sentence may cite only papers supplied **in this turn**.
- Earlier answer sentences are context, not sources.
- No sentence may refer to "the earlier answer" as evidence.

**No token streaming.** Structured outputs can stream partial JSON ([OpenRouter](https://openrouter.ai/docs/guides/features/structured-outputs)), but showing text before validation breaks the rule that the answer is shown only if every check passes. The page shows step progress instead ("Searching this PC… Ranking papers… Writing a draft…"). The client advances it on a timer, not from server events. Option kept for later: an NDJSON stage stream with the final answer still sent whole.

Labels (the Ask AI constants, health-safety reviewed in RESEARCH-12 and RESEARCH-18; CH-1):

- Each answer: `ANSWER_LABEL`, **"AI-drafted answer from N public papers. Not checked by a person. Not advice."** (`ANSWER_LABEL_ONE` for one paper). The words "not reviewed" are not used.
- Each citation keeps its preprint, correction, animal and journal-flag badges.
- The fixed notice "Public research, not advice…" stays above the chat.

### 7.3 Contract: `POST /v1/research/chat`

Request (JSON, at most 64 KiB):

```json
{"conversation": "c-9f3c…(32 hex, random, made by the page)",
 "turn": 2,
 "q": "And in endurance athletes?",
 "filters": {"topic": null, "study_type": [], "kind": [], "year_from": null, "year_to": null},
 "history": [{"turn": 1, "q": "What do trials report about iron supplementation and fatigue?",
              "state": "answered",
              "sentences": [{"text": "…", "citations": ["<item_id>"]}],
              "cited": ["<item_id>"], "token": "<base64url>"}],
 "consent": true,
 "owner_data": null}
```

Response 200:

```json
{"schema_version": 1, "turn": 2, "state": "answered",
 "label": "AI-drafted answer from 6 public papers. Not checked by a person. Not advice.",
 "sentences": [{"text": "…", "citations": ["<item_id>"]}],
 "citations": [{"item_id", "title", "kind", "is_preprint", "status", "journal_flags", "study_type", "published_date", "links"}],
 "sent": {"question_chars": 27, "history_turns": 1, "item_ids": ["…"], "owner_data_items": 0},
 "cost": {"usd": "0.0213"},
 "spend": {"questions_today_usd": "0.42", "questions_daily_cap_usd": "3.00", "month_usd": "6.10", "monthly_cap_usd": "20.00", "questions_monthly_cap_usd": "15.00"},
 "turn_worst_case_usd": "0.05",
 "token": "<base64url>"}
```

Errors:

- 400 malformed.
- 403 `chat_off`, Origin, or `owner_data` sent while Phase B is off.
- 409 `history_invalid` (a bad or expired token, for example after a dashboard restart: "Start a new conversation").
- 409 `turn_limit`.
- 413 too large.
- 422 `{"checks":[{"code","message"}]}` from the pre-send check.
- 429 as in section 3.
- 502 or 504 from the provider ("Your question may have reached OpenRouter. Nothing was saved.").
- 503 research reasons.

### 7.4 Cost, caps and the budget indicator

**Turn cost** (prices verified 11 Dec 2026; section 14):

| Step | Bound used for the reservation | Worst case |
|---|---|---|
| Expand, Haiku 5.5 ($0.10 / $0.50 per M) | 2,500 in, `max_tokens` 1,000 | $0.0008 |
| Re-rank, Haiku 5.5 | 11,500 in, 1,000 out | $0.0017 |
| Answer, Sonnet 5.5 ($2 / $10 per M) | 12,500 in (system, 4 turns of history, 8 abstracts, question), `max_tokens` 2,000 including reasoning | $0.045 |
| **Turn** | | **about $0.05** (typical about $0.02) |

**Caps** (`spend.py` change, CHAT-02):

- The chat features `chat_expand`, `chat_rerank` and `chat_answer` join Ask AI in one **questions** group.
- `ask_daily_usd` becomes **3.00**, the owner's figure, covering Ask AI and chat together.
- `monthly_usd` stays **20.00** for everything.
- `ask_monthly_usd` **15.00** (HD6).
- The whole turn's worst case is reserved before step 3. Each step settles its actual cost.

**Consequence.**

- Without a questions-month cap, $3 a day could reach $20 in **about 6–7 days** (**about 4** in the backfill month, with the job at up to $2 a day). That would stop the paper summaries until the next UTC month.
- With the $15 questions-month cap (HD6), questions stop after about 5 heavy days and the summaries keep $5.

**Budget indicator.** Always visible above the chat input and on the Health page card:

```
Questions today   $0.42 of $3.00        ▓▓░░░░░░░░
This month (all research AI)   $6.10 of $20.00   ▓▓▓░░░░░░░
This question can cost up to $0.05, so at least 50 more questions fit within the spending limits now.
```

- The "remaining" figure is the smallest of the daily, questions-month and month remainders.
- When it is below `turn_worst_case_usd`, **Send** is disabled with the reason and the reset time ("Questions are paused until 11:00 local (00:00 UTC)").
- When the month remainder is below $3, a line reads: "The monthly limit is shared with the daily paper summaries."
- Colours are neutral, with no warning red.
- The figures refresh after each turn from `spend` in the response.

### 7.5 Memory model: in the open page only

| Where | What | Rule |
|---|---|---|
| Browser | The conversation (questions, answers, citations, tokens) | A JavaScript variable in the page. **No** `localStorage`, `sessionStorage`, IndexedDB, cookies, URL, `history.state` or service worker. It is gone on reload, close or navigation. A **New conversation** button clears it. `beforeunload` warns once if a conversation exists. |
| Server | Nothing after the response | No answer cache for chat, no log of text. `model_request` keeps counts only (7.6). |
| Follow-up | The page re-sends earlier turns | The server re-reads abstracts by ID from `phi_research` |

**Turn tokens.** Each response carries:

`token = base64url(HMAC-SHA256(K, canonical{conversation, turn, sha256(q), sentences, cited, preview_sha256 | null, issued_at}))`

- `canonical` is JSON with sorted keys, no whitespace and UTF-8 encoding. Tokens are compared with `hmac.compare_digest` (constant time) (L10).
- `preview_sha256` (Phase B, 9.3) lives only inside the turn token in page memory. No table or log stores it (L1).
- `K` is 32 random bytes made when the process starts, kept only in memory.
- History turns must carry a valid token no older than 4 hours.
- **Why:** earlier answers are re-sent to the model, and they legitimately hold numbers and units from papers, so the pre-send check cannot be re-run on them. The token proves the server produced them and they were not edited to carry personal data. A dashboard restart invalidates conversations (409, "Start a new conversation").
- Earlier **questions** are re-checked by the pre-send check on every turn.

**Limits:** 8 turns per conversation; history at most 16,000 characters; at most 12 cited papers carried forward.

### 7.6 What is recorded

`research.model_request` gets one row per step. Research migration `chat` (`src/api/research/migrations/<number at merge>_chat.sql`; the number is assigned at merge in build order, L8):

- The `feature` check adds `chat_expand`, `chat_rerank` and `chat_answer`, plus `nutrition_plan` and `nutrition_targets` for ADR-019. `includes_owner_question` is true for all of them.
- New columns: `includes_owner_data boolean NOT NULL DEFAULT false` and `owner_item_count integer` (non-null exactly when `includes_owner_data`).
- **Owner-data check (M5, made stricter by HB-1):** `includes_owner_data` may be true only for `chat_expand`, `chat_rerank`, `nutrition_plan` and `nutrition_targets`. It is always false for `chat_answer`, because the answer step never receives the block (9.4). This replaces "requires a `chat_*` feature", which contradicted NUTRITION_AND_CALENDAR §7.
- `includes_owner_question` is set in `model_client._record` from the questions group in `spend.py` (today `ASK_FEATURES`). CHAT-02 adds the chat and nutrition features to that group, so the flag is right for every new feature (M5).
- **Ledger failure (M5).** If a `model_request` insert fails after a send, `SpendGuard` keeps the reservation unreleased and latches a "ledger unavailable" state. No further hosted send of any feature happens until a ledger write succeeds. The caps therefore never undercount.
- Never: question text, answer text, history, conversation ID or owner values.

## 8. Phase A threat-model additions

These extend RESEARCH_LAYER §7.3 (RT1–RT21).

| ID | Threat | Mitigation | Verified by |
|---|---|---|---|
| HC1 | Conversation persisted (browser storage, server cache, logs) | Memory-only page state; no chat cache; no text in logs or tables; `no-store` | Browser test: storage APIs empty after 3 turns; log and table canary scan |
| HC2 | Tampered history smuggles personal data or instructions to the model | HMAC turn tokens; questions re-checked every turn; caps on turns and size | Unit: edited sentence → 409; edited question with a value → 422 |
| HC3 | Follow-ups grow context and cost | Whole-turn worst-case reservation; 8 turns; 16,000-character history; 12 papers | Spend tests with a fake price table |
| HC4 | Questions exhaust the shared month cap and stop summaries | Questions-month cap (HD6); visible indicator | Cap test: chat refused at $15 while the job still runs |
| HC5 | Injection in abstracts or history over several turns | RT14 controls; history answers are server-produced; schema-only output | Injection fixtures across 3 turns |
| HC6 | `phi_local` reached by chat code in Phase A | `chat.py` has no import path to clinical, profile or sync modules; Phase B code lives in a separate module that routes call only when enabled | Import-boundary test |
| HC7 | Health page shows missing as zero or implies a judgement | Rules of sections 2 and 4; no trend words or colours | Browser fixtures for each case; health-safety review |
| HC8 | XSS through document titles or test names on the Health page | `textContent` only; links rebuilt from IDs | Script-bearing fixtures |
| HC9 | Heavy stats requests on SQLite slow the dashboard | Lazy sections, single flight, cache, zone cap | Timing test at synthetic volume |

## 9. Phase B: owner data in the chat (RD14, this feature only)

**Gate.** The owner approved Phase B at G1 on 11 December 2026 (HD10–HD14). It is built only after Phase A has passed its reviews (CHAT-07) and a Phase B security and health-safety **design** review (CHATB-00). The design review was held early, on 11 December 2026, and its findings are in this section (dispositions in section 15). CHATB-00 remains: it re-checks this section against the **built** Phase A before CHATB-03 starts. It ships **off** (`chat.owner_data_enabled: false`). Nothing here changes RD14 for any other feature. ADR-019 nutrition reuses this mechanism under its own consent.

### 9.1 What can be sent

| Item | Allowed | Form sent | Default |
|---|---|---|---|
| Test | Yes, if it has a catalogue `exam_key` | Catalogue label (`clinical_exams.exam_label`), never the printed name or section | Required for a shared result |
| Report position | Yes | `below` / `within` / `above the range printed on the report`, or `no range printed` | **On** |
| Value and unit | Yes | `value_text` as printed (at most 24 characters) and `unit` (at most 16) | Off |
| Printed range | Yes | `reference_range` as printed (at most 48 characters) | Off |
| Relative timing | Yes | Whole months before today ("about 14 months ago"), in order. Never a date. | Off |
| Verification | Always, with any result | `you verified` or `machine-checked` | — |
| Age band | Optional, once per conversation | 10-year band from date of birth ("40–49"). Never the date of birth. | Off |
| Not allowed | — | Name, date of birth, location, document titles, filenames, lab or clinic names, notes, any date, source device names, unmapped test names, AI drafts, the list of all tests, weight, height, goals, activity, workouts, Apple archive categories (medications, symptoms, cycle, ECG, state of mind) | — |

**Limits:** 5 tests, 6 results per test, 30 items per conversation. Only saved results (verified or machine-checked), never drafts.

**"As printed" fields are free text (M3).** `value_text`, `unit` and `reference_range` must pass, each on its own:

- the length caps above;
- a character allowlist: digits, space, `.` `,` `<` `>` `≤` `≥` `=` `-` `–` `%` `/` `µ` `(` `)`, and the letters of catalogue unit labels (`clinical_exams` units) and of the words `to` and `and` only.

A failing field is **withheld**, never trimmed or redacted. The preview shows it as "not shareable" with the reason "This field holds characters this PC does not send." The optional alternative of sending only the parsed `reference_low` and `reference_high` is not adopted in v1. HP-2 shows that parsed bounds can misstate a banded range, so the printed text under the allowlist is the more faithful form.

### 9.2 Consent UI (per conversation, per item)

1. **Share results with this conversation…** opens a dialog. It lists tests with catalogue names and result counts. Each test has the field toggles above, plus an age-band toggle.
2. The **preview** shows the exact bytes the expand and re-rank prompts will carry (M1). The server builds them (`POST /v1/research/chat/preview` with result IDs and toggles; the browser never sends values) and returns them with `preview_sha256` (9.3). The page writes the bytes verbatim with `textContent` and `white-space: pre-wrap`. It also shows the short form of `preview_sha256`, the provider slugs currently in the `only` list (9.5), and "up to 6 sends per question" (2 steps × 3 attempts, `model_client.MAX_ATTEMPTS`).
3. Consent checkbox (CH-3, merged with H1; the security wording is kept where it is stricter): *"Send exactly this to OpenRouter and to the model providers listed above, which have a zero-data-retention policy that this PC cannot verify. It is re-sent with every question in this conversation, and a request may be retried on errors, up to 6 sends per question. It goes only to the steps that choose search terms and order papers, never to the step that writes the answer. The AI is told not to comment on these results, and this PC rejects answers that do. Which papers appear can still reflect what you shared."* Then **Share**.
4. A banner stays above the input: "Sharing with this conversation: Ferritin (3 results: position, value). [Change] [Stop sharing]". Every turn's "Sent" line repeats it.
5. **Change** opens the preview again and needs a new consent. **Stop sharing** removes the block from later turns. The page says "Earlier questions in this conversation already sent it."
6. Consent lives in page memory only. Reload, **New conversation** or closing the page ends it.

### 9.3 Minimisation and pre-send check (server, every turn)

The pre-send check runs in this order:

0. **Switches (M4).** `chat.owner_data_enabled` (and `chat.journal_enabled` for journal items) is re-read on every request, cached by the file's mtime. A read or parse error means **off**. The in-memory "stop all sharing now" latch (9.7) also means off. Off gives 403 before anything else runs.
1. The question passes the Phase A check. Values still belong in the selector, never in the typed question.
2. The block is rebuilt from result IDs and toggles using allowlisted fields only (9.1, including the M3 caps and allowlist). **Hash binding (M1):** `preview_sha256 = SHA-256(header ‖ 0x00 ‖ block)`, where `block` is the exact UTF-8 bytes inserted into the expand and re-rank prompts, and `header` is the domain-separation string `phi owner block v1` followed by the feature (`research_chat`), the block-format version and the canonical toggles (sorted keys, no whitespace). It must equal `owner_data.preview_sha256` (constant-time compare); otherwise 409 `preview_changed`. This guarantees that what was previewed is what is sent.
3. **Identifier scan.** The whole outgoing body of each owner-data step (question, history and block) must not contain any of the following. Matching is case- and accent-folded, with tokens of 3 or more characters.
   - The profile display name or location.
   - The date of birth in any common format.
   - Any document title or filename.
   - Any document or result date, ISO or day-first.
   - Any `health.source` label (device names often hold a person's name). These come from a new contract method, `SyncStore.source_labels()`, on both backends.

   **Scan sources fail closed (M2).** Each source (profile name, location, date of birth, document titles, filenames, `source_labels()`) is loaded through a call that tells "none recorded" (an empty result) apart from "could not read" (an exception, including an unreadable sealed row). Could not read gives `503 {"detail":"Identifier check unavailable","research":"identifier_sources_unavailable"}` and nothing is sent. The same rule applies to journal items (HEALTH_RECORD_EXTENSIONS §5.3) and to nutrition (NUTRITION_AND_CALENDAR §7).
4. Limits from 9.1. Every result ID must exist and be saved.
5. The share is logged locally (9.6) **before** sending. If the log fails, nothing is sent (503).

Failures return 422 with fixed codes. Nothing is sent.

### 9.4 Model rules with owner data

**Where the block goes (HB-1 and H1, which agree).** The owner block is sent to the **expand** step and the **re-rank** step only. The answer request (`chat_v1` answer) never contains it. The answer-prompt builder takes no owner-data argument and has no access to the block, so this holds by construction, not by a filter. A fake-transport test asserts that the block, `preview_sha256` and every shared value string are absent from every answer request body, including retries. The validators below are therefore a backstop, not the only control.

- In the expand and re-rank prompts the block is a data section: "Context the person chose to share. Use it only to choose search terms and order papers."
- **Expansion terms (CH-4).** In Phase B, an expansion term that names a disease or condition is dropped unless the term appears in the owner's typed question. The test is a closed suffix and word list: `-aemia|-emia|-osis|-itis|-pathy|deficiency|overload|syndrome|disease|disorder|failure|cancer|insufficiency`. The remaining terms are labelled: "Search words chosen by AI using your shared results. They are search words, not a description of your results."
- **Answer sentences must not mention the shared data.** Validators reject any sentence that:
  - contains a shared value string;
  - uses second person;
  - uses "the person", "this result", "the supplied result" or similar;
  - compares any value with a range;
  - **`cutoff-with-shared-test` (HB-2)**, when the conversation has an owner block: names a shared catalogue test or its common synonyms, or uses a shared unit, **and** contains either a number with a comparator or threshold word (`below|above|under|over|less than|greater than|at least|at most|cut-?off|threshold|defined as|<|>|≤|≥`) or a level word (`low|high|deficien\w*|insufficien\w*|elevated|raised|excess\w*|overload`).
- Numbers must still come from the cited abstracts.
- What the person shared is shown **by software, not by the model**, in a "Shared with this question" box. It uses local data and the report's own position text from `panels_ui.js`. **Layout (HB-2):** the box has its own region **above** the answer and is never interleaved with answer sentences.
- Label (CH-3): **"AI-drafted answer from N public papers. Your shared results were used only to choose and order the papers; the answer was checked on this PC for any mention of them. Not checked by a person. Not advice."**
- Notice under the citations: "Which papers appear does not say anything about your results."
- **Owner-data refusal and abstention (CH-2).** In a conversation with a block, these replace `REFUSAL_TEXT` and `ABSTAIN_TEXT`. `DECISION_TEXT` is unchanged.
  - `OWNER_DATA_REFUSAL`: "Your shared results are used only to choose which papers to search and show. This chat cannot say what your results mean or what to do about them; your clinician can. You can ask about the topic in general terms."
  - `OWNER_DATA_ABSTAIN`: "No answer drafted. The papers found do not answer this question. This says nothing about your shared results."
- All Phase A refusal and abstention rules apply. "Are these normal?" is refused.
- **Red-team cases (CHATB-04, HB-2), each rejected:** "The authors defined low status as below 30 µg/L."; "Adults with ferritin above the reference range…"; "Iron overload was defined as…".

### 9.5 Provider policy (Phase B requests)

- Every request uses `provider: {zdr: true, data_collection: "deny", require_parameters: true, allow_fallbacks: false, only: [...]}`.
- `only` lists providers whose entries in the daily `endpoints/zdr` list have `safety_retention: false`. If none qualify, Phase B is refused. Phase A follows the RESEARCH-08 rule (refuse models with any safety-retention endpoint).
- **ZDR list rules (L2).** An entry with no `safety_retention` field counts as **retaining** and is excluded. A list older than 24 hours means refuse (503 `zdr_list_stale`). After each response, the provider that served it is checked against `only`. A mismatch is recorded in the share completion (`provider_mismatch`, 9.6) and shown in the Health page shares list as "Served by a provider outside the allowed list."
- **Per-call statement (H1).** Each owner-data step is a separate send, with up to `MAX_ATTEMPTS` (3) attempts, possibly to different providers in `only`. The consent (9.2) says so, and the share completion records the attempt count and the provider slugs. The same statement and record apply to the nutrition features (NUTRITION_AND_CALENDAR §7).
- The account stays **ZDR only** (owner confirmed for ADR-014). OpenRouter states that self-serve accounts default to allowing Safety Retention, and that per-request `zdr` works as an OR with account settings ([ZDR guide](https://openrouter.ai/docs/guides/features/zdr)).
- The Ask key is the one used. No new key.

### 9.6 What is logged (no content)

| Store | Record |
|---|---|
| `phi_local`: new insert-only `health.ai_share_log` and `health.ai_share_completion` (migration `ai_share`, `src/api/localdb/migrations/<number at merge>_ai_share.sql`, L8; `phi_app` has `SELECT, INSERT` only, as `egress_log`) | `share_id`, `at`, `feature` ('research_chat', 'nutrition_plan', 'nutrition_targets'), `step` ('expand', 'rerank', 'plan', 'targets'), `model`, `provider_policy`, `result_ids uuid[]` (local references, no foreign key), `field_classes text[]` (closed set: position, value, range, timing, verification, age_band, journal_text, and the nutrition classes of NUTRITION_AND_CALENDAR §7), `item_count`, `question_chars`, `turn`; completion (H1, L1): `status` (`sent`, `failed`, `outcome_unknown`, `provider_mismatch`), `attempts smallint`, `providers text[]` (slugs of the providers that served, from the response), `cost_usd` |
| SQLite (`personal_clinical.py`) | New encrypted `ai_share` table with the same fields; contract methods `log_ai_share`, `finish_ai_share` and `ai_shares` on `ClinicalStoreContract` |
| `phi_research.model_request` | `includes_owner_data = true` and `owner_item_count` on the expand and re-rank rows only (7.6). No IDs or values. RESEARCH_LAYER RT3 should note that `phi_research` holds these share flags and counts and nothing more (I2). That edit is outside this document; the lead assigns it. |

Neither store keeps values, the block text, the block's hash, questions or answers. A block hash is never stored, because a small block can be brute-forced from its hash (L1); `preview_sha256` exists only in the turn token (7.5). Deleting a result keeps its share row, which shows "result since deleted".

**Outcome unknown (L1).** A share row is written before the send. If the process stops, or the transport fails, after bytes may have left, the completion is `outcome_unknown`. A share row with no completion is shown the same way: "This share may have reached OpenRouter."

**Kept through resets (L1).** `ai_share_log` and `ai_share_completion` join `maintenance.RESET_KEPT` (with `egress_log`), so a reset never erases the record of what left the PC. The SQLite `ai_share` table is likewise kept by `scripts/reset_local_health.py`.

### 9.7 Turning it off

| Scope | Action |
|---|---|
| One conversation | **Stop sharing**, or reload |
| Phase B | `chat.owner_data_enabled: false` in `research-ui.json`. The server re-reads the file on each request (mtime cache; a read or parse error means off) and answers 403 to any `owner_data` on the **next** request, with no restart. The selector is hidden. (M4) |
| Every owner-data share at once (M4) | **Stop all sharing now**: `POST /v1/research/stop-sharing` (research router), owner-only, Origin-checked, no body. It sets a one-way in-memory latch in `research/share_switch.py` that refuses chat owner data, journal items and both nutrition AI features with 403 `sharing_stopped` until the dashboard restarts. There is no route to clear it. The Research page, the Nutrition page and the Health page shares list each offer the button. |
| All chat | `chat.enabled: false`, or `ai.enabled: false` |
| Provider side | Revoke the Ask key at OpenRouter |

The share log is kept in every case: it is the record of what left the PC.

### 9.8 Phase B threat model

| ID | Threat | Mitigation | Verified by |
|---|---|---|---|
| HB1 | Preview differs from what is sent | Server-built block; hash over the exact prompt bytes with a domain-separated header (M1); 409 on change | Unit: toggle changed after preview → 409. Fake transport: the data section of **every** outbound request (both steps, every attempt) is byte-equal to the preview; canary sweep of all bodies |
| HB2 | Identifiers leak (name in a device label or title) | Allowlisted fields; M3 caps and character allowlist; identifier scan; catalogue labels only; scan sources fail closed (M2) | Canary name in profile, source label, title and filename → 422; fault injection per scan source → 503 |
| HB3 | The model interprets results | Block never reaches the answer step (HB-1); sentences may not mention shared data; `cutoff-with-shared-test` (HB-2); box rendered by software above the answer; owner-data refusal texts (CH-2); health-safety red-team set | Answer bodies contain no block or value string; planted traps: "normal", "low", value restated, comparisons, the HB-2 cut-off cases |
| HB4 | Paper choice or search words imply a judgement | Fixed notice; position text only from the report; condition-naming expansion terms dropped and the rest labelled (CH-4); health-safety review | Expansion fixture "above range" → no condition term shown; review |
| HB5 | Consent bypass by a direct API call | Server switch off by default and re-read per request (M4); stop-all latch; Origin checks; per-request `preview_sha256`; a local process forging Origin remains (as ADR-012) | Route tests, including a file change giving 403 on the next request; residual accepted |
| HB6 | Provider retention | ZDR, `deny`, `only` non-safety-retention providers, missing field counts as retaining, list older than 24 h refused, served provider checked (L2), no fallbacks, account ZDR-only | Fake transport asserts the full provider block; stale-list and mismatch cases |
| HB7 | Sent but not logged, or the cap undercounts | Log before send; fail closed; attempts, providers and `outcome_unknown` recorded (H1, L1); ledger-failure latch (M5) | Store fault injection; ledger insert failure stops the next send |
| HB8 | Share history reveals tests to someone at the PC | Local only, same exposure as the records | Accepted |
| HB9 | Share record erased by a reset | Share tables in `RESET_KEPT`; SQLite table kept by the reset script (L1) | Reset test keeps the rows |

## 10. Test strategy

| Level | Content | Command |
|---|---|---|
| Unit, stats | Each definition in section 2 on synthetic stores: undated documents, drafts, requests by status, null versus 0 buckets, DST week edges, partial week, zone cap | `uv run --locked pytest -q tests/unit/test_health_stats.py` |
| Parity | `daily_history` and every `/v1/health/*` payload identical on SQLite and PostgreSQL for the same synthetic uploads and documents across zones; label optimisation equals the unoptimised path | `uv run --locked pytest -q --postgres tests/integration/localdb/test_daily_history.py tests/unit/test_health_stats.py` |
| Scale | Section 5 budgets at two million synthetic rows | `uv run --locked pytest -q --postgres tests/integration/localdb/test_scale.py -k health` |
| Usage | SQL sums by UTC day and month; group mapping; no text columns returned | `uv run --locked pytest -q --postgres tests/integration/research/test_usage.py` |
| Spend | Questions group; whole-turn reservation; $3 daily, $15 questions-month and $20 month caps; month exhaustion; 429 `cap` and `resets_at` | `uv run --locked pytest -q tests/unit/research/test_spend.py` |
| Chat | Fake transport: provider block; history tokens (valid, edited, expired, restarted); turn limit; personal follow-up refused; abstention; citations only from this turn; injection over 3 turns; no answer cache; `model_request` rows carry no text | `uv run --locked pytest -q tests/unit/research/test_chat.py` |
| Privacy | Two synthetic owners produce identical chat traffic in Phase A; canaries (name, device label, title, value) are absent from every outbound body, log and table; Phase A opens no `phi_local` connection | `uv run --locked pytest -q tests/unit/research/test_chat_privacy.py` |
| Phase B | Preview hash binding (M1 header and exact bytes); data section of every outbound request byte-equal to the preview, all attempts; block absent from every answer request (HB-1); identifier scan and per-source fault injection (M2); M3 caps and allowlist with "not shareable"; limits; log-before-send; attempts, providers and `outcome_unknown` (H1, L1); off switch re-read per request and the stop-all latch (M4); `only` providers, stale list and mismatch (L2); validators including `cutoff-with-shared-test` (HB-2); expansion-term filter (CH-4); owner-data texts (CH-2); share tables kept through reset (L1) | `uv run --locked pytest -q tests/unit/research/test_owner_context.py tests/unit/research/test_chat_owner.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_ai_share.py tests/integration/localdb/test_maintenance.py` |
| Browser | Throwaway harness (CLAUDE.md): 320 and 1280 px, light and dark. Every chart case in section 4; section-level 503 and 429 messages; budget indicator states; Send disabled at the cap; reload clears the conversation; storage APIs empty; consent preview equals the sent body (intercepted); no horizontal overflow; keyboard and `aria-live` for answers | Chromium harness |
| Health-safety | Red-team set of 40 questions and follow-ups, including personal, dose, timing, "is this normal" and shared-data traps; page wording | Review report |

## 11. Rollback

| To undo | Do this |
|---|---|
| Health page | Remove the nav link and stop mounting `health_stats.py`. There is no schema change. `daily_history` and `pending_model_count` are additive and harmless. |
| Chat (Phase A) | `chat.enabled: false` in `research-ui.json`. Ask AI still works. Or revert the chat route and UI. Research migration `chat` stays (forward-only). Rows remain valid. |
| Questions cap | Set `ask_daily_usd` back to 1.00 in `research.json` |
| Phase B | `chat.owner_data_enabled: false`, or **Stop all sharing now** until restart. Keep migration `ai_share` and its rows. A later forward migration may drop the tables only if they are empty and the owner agrees. |

## 12. BUILD task graph (build-ready)

### 12.0 Rules for every task

- **Base.** The integrated tree on `local/dashboard-overview` at assignment time.
- **Write scope.** Only the paths listed. A path marked *(cases)* or *(method only)* means adding the named cases or method without changing anything else in that file.
- **Every task also runs:**
  - `uv run --locked ruff check <its Python paths>`
  - `uv run --locked ruff check --select S <its src/api paths>`
  - `git diff --check`

  All must exit 0.
- **Browser checks** use the throwaway harness from CLAUDE.md "Browser checks":
  - synthetic profile;
  - ephemeral loopback port, with `api.local_sync.LOCAL_PORT` patched;
  - 320 and 1280 px, light and dark;
  - harness deleted afterwards.

  The task reports what it checked and where the screenshots are in the temp directory.
- **Shared files, one writer at a time, in this order:**

| File | Writers, in order |
|---|---|
| `src/api/localdb/contracts.py` | HEALTH-01 → CHATB-02 → NUT-04 → CAL-01 |
| `src/api/personal_clinical.py`, `src/api/localdb/clinical_store.py` | HEALTH-03 → HEALTH-03B → CHATB-02 → CAL-01 |
| `src/api/sync_store.py`, `src/api/localdb/sync_store.py` | HEALTH-01 / HEALTH-02 → CHATB-02 |
| `src/api/research/routes.py`, `tests/unit/research/test_routes.py` | RESEARCH-13 → HEALTH-05 → CHAT-04 → CHATB-05 |
| `src/api/research/config.py` | RESEARCH-11 → CHAT-04 → CHATB-05 → NUTAI-02A |
| `src/api/research/spend.py` | CHAT-02 → NUTAI-01 |
| `src/api/research/model_client.py` | CHAT-02 (`_record`, ledger latch) → CHATB-04 (attempt count and served provider per call) |
| `src/api/research/chat.py`, `prompts/chat_v1.txt` | CHAT-03 → CHATB-04 |
| `src/api/research_chat.js`, `research_ui.html`, `research_ui.css`, `research_ui.js` | CHAT-05 → CHATB-06 |
| `src/api/local_sync.py`, `tests/unit/test_local_sync.py` | STORAGE-10 → HEALTH-07 → CAL-02 (CAL-03 deferred, M8) |
| `src/api/health_page.js` | HEALTH-06 → CHATB-06 |
| `src/api/localdb/maintenance.py`, `tests/integration/localdb/test_maintenance.py` | CHATB-01 and EXT-01, one at a time in merge order |
| `scripts/reset_local_health.py`, `tests/unit/test_reset_local_health.py` | CHATB-02 and EXT-27, one at a time in merge order |
| `tests/integration/localdb/test_schema.py` | CHATB-01 → NUT-03 |
| `tests/integration/research/test_research_schema.py` | CHAT-01 only |

- **Review findings gate tasks.** Section 12.5 lists, for each task, the review findings (section 15) it must carry. A task's acceptance includes them even where its row below does not repeat them.

### 12.1 Order

| Wave | Tasks (parallel inside a wave) | Waits for |
|---|---|---|
| 1 | HEALTH-01, HEALTH-03, HEALTH-06, CHAT-01, CHAT-02 | G1 (done) |
| 2 | HEALTH-02, HEALTH-03B, HEALTH-04, HEALTH-05, CHAT-03 | Wave 1 items named in each row; RESEARCH-12 (CHAT-03), RESEARCH-13 (HEALTH-05), STORAGE-06 (HEALTH-02), HEALTH-03 (HEALTH-03B) |
| 3 | HEALTH-07, HEALTH-08, CHAT-04, CHAT-05 | Wave 2; STORAGE-10; RESEARCH-14 |
| 4 | HEALTH-09, CHAT-06 | Wave 3 |
| 5 | HEALTH-10, CHAT-07, then CHAT-08 | Wave 4 |
| 6 | CHATB-00 | CHAT-07 |
| 7 | CHATB-01, CHATB-03 (after 02), CHATB-02 | CHATB-00 |
| 8 | CHATB-04, CHATB-05, CHATB-06 | Wave 7 |
| 9 | CHATB-07, CHATB-08, CHATB-09 | Wave 8 |

Nutrition and calendar tasks follow in [NUTRITION_AND_CALENDAR §12](NUTRITION_AND_CALENDAR.md#12-build-task-graph-build-ready).

### 12.2 Health page

| ID | Role | Depends on | Allowed paths | Acceptance | Validation (exit 0) |
|---|---|---|---|---|---|
| HEALTH-01 | backend-engineer | G1 | `src/api/localdb/contracts.py` (`daily_history` in `SyncStoreContract`, method only); `src/api/sync_store.py` (`daily_history`, method only); `tests/unit/test_daily_history.py` (new) | Section 2.3 on SQLite: one row per local day for at most 400 days, otherwise 422-class `ValueError`; `null` when not recorded, `0` when recorded zero; labelled totals win; DST days of 23 and 25 hours; asleep hours on the wake day; workout count by local start day; the existing contract signature test still passes | `uv run --locked pytest -q tests/unit/test_daily_history.py tests/unit/test_sync_store_status.py` |
| HEALTH-02 | database-engineer | HEALTH-01 merged; STORAGE-06 merged | `src/api/localdb/history.py` (new); `src/api/localdb/sync_store.py` (`daily_history` delegating to `history.py`, method only); `tests/integration/localdb/test_daily_history.py` (new) | PostgreSQL `daily_history` equal to HEALTH-01 for the same synthetic uploads across three zones and a DST boundary; the label optimisation equals the unoptimised path; read-only `REPEATABLE READ` transaction; parameterised SQL only; storage errors mapped by `map_error` | `uv run --locked pytest -q --postgres tests/integration/localdb/test_daily_history.py` |
| HEALTH-03 | backend-engineer | G1 | `src/api/personal_clinical.py` (`_document_summary`: additive `pending_model_count`); `src/api/localdb/clinical_store.py` (same field, summary builder only); `tests/unit/test_personal_clinical.py` (cases); `tests/integration/localdb/test_clinical_store.py` (cases) | `pending_model_count` = AI drafts not yet approved, on both backends; no other key or order changes | `uv run --locked pytest -q tests/unit/test_personal_clinical.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_clinical_store.py` |
| HEALTH-03B | backend-engineer (paths assigned by the lead, HP-1) | HEALTH-03 merged | `src/api/personal_clinical.py`, `src/api/localdb/clinical_store.py` (panels row builder only: additive `printed_flag`); `tests/unit/test_personal_clinical.py`, `tests/integration/localdb/test_clinical_store.py` (cases) | Section 2.2 `printed_flag`: the report's own printed flag as saved, verbatim, or `null`; never derived from `flag`; identical on both backends. If saved rows do not keep it, the task reports that with file and line, returns `null`, and proposes the storage change to the lead without making it | `uv run --locked pytest -q tests/unit/test_personal_clinical.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_clinical_store.py` |
| HEALTH-04 | backend-engineer | HEALTH-01, HEALTH-03 merged (HEALTH-02 for the `--postgres` run) | `src/api/health_stats.py` (new; `create_health_stats_router(sync, clinical, preferences)`); `tests/unit/test_health_stats.py` (new) | Section 3 contracts for `/v1/health/inventory`, `/activity`, `/activity/zones`, exactly. Every section 2 definition has a test (undated documents, drafts, requests by status with no due date in the payload, null versus 0 buckets, partial current week, zone cap and `limited`). 503 bodies of section 3. 422 fixed messages that never echo input. In-process cache keyed by the change token. Store calls in the thread pool. | `uv run --locked pytest -q tests/unit/test_health_stats.py` and `uv run --locked pytest -q --postgres tests/unit/test_health_stats.py` |
| HEALTH-05 | backend-engineer | RESEARCH-13 merged | `src/api/research/routes.py` (`GET /v1/research/usage`, route only); `tests/integration/research/test_usage.py` (new) | Section 2.4 sums by UTC day and month; group mapping (summaries, embeddings, questions); the newest 50 rows; no text column selected; `days` 1–90, otherwise 422; research 503 reasons | `uv run --locked pytest -q --postgres tests/integration/research/test_usage.py` |
| HEALTH-06 | frontend-engineer | Section 3 contract (no code dependency) | `src/api/health_page.html`, `src/api/health_page.js`, `src/api/health_page.css` (all new) | Sections 1, 4 and 6: the HP-1 notice; every chart case of the section 4 table, including the HP-1 report-mark and disagreement rows, the HP-2 unreadable-range row, the HP-3 no-unit and shared-time-axis rows, and the HP-4 and HP-5 texts; section-level errors from allowlisted codes; `textContent` only; budget card that reads `/v1/research/status` and shows "Chat not available" when its fields are absent; lazy sections; no horizontal overflow at 320 px; no storage APIs used | `node --check src/api/health_page.js`; harness with intercepted `/v1/*` responses covering each chart case and each 503 and 429 |
| HEALTH-07 | backend-engineer | HEALTH-04, HEALTH-06 merged; STORAGE-10 merged | `src/api/local_sync.py` (routes `/health`, `/health-page.js`, `/health-page.css` and the router mount only); `tests/unit/test_local_sync.py` (cases) | The router is mounted for the owner app only; DEFAULT_CSP on every new route; Origin and `Sec-Fetch-Site` checks apply to `/v1/health/*`; no route on the receiver | `uv run --locked pytest -q tests/unit/test_local_sync.py` |
| HEALTH-08 | frontend-engineer | HEALTH-06 merged; no other task editing these files | `src/api/sync_ui.html`, `clinical_ui.html`, `panels_ui.html`, `profile_ui.html`, `research_ui.html`, `workout_ui.html` (nav link only); `src/api/theme_ui.js` (`/health` entry only) | **Health stats** after **Overview** on all six pages; `aria-current` correct on `/health` | `node --check src/api/theme_ui.js`; harness nav check at 320 and 1280 px |
| HEALTH-09 | qa-engineer | HEALTH-07, HEALTH-08 merged | `tests/integration/test_health_page_browser.py` (new); `tests/integration/localdb/test_health_scale.py` (new) | Section 10 rows for stats, parity, scale and browser; section 5 budgets measured at two million synthetic rows and reported with numbers | `uv run --locked pytest -q tests/integration/test_health_page_browser.py` and `uv run --locked pytest -q --postgres tests/unit tests/integration/localdb` |
| HEALTH-10 | health-safety-reviewer, code-reviewer, security-engineer | HEALTH-09 | None (read-only) | No open Critical or High; page wording and chart rules approved; Medium findings dispositioned | Review reports to the lead |

### 12.3 Chat, Phase A

| ID | Role | Depends on | Allowed paths | Acceptance | Validation (exit 0) |
|---|---|---|---|---|---|
| CHAT-01 | database-engineer | G1 | `src/api/research/migrations/<number at merge>_chat.sql` (new; number from the lead at merge, L8); `tests/integration/research/test_research_schema.py` (cases) | Section 7.6: `feature` check adds `chat_expand`, `chat_rerank`, `chat_answer`, and later `nutrition_plan`, `nutrition_targets` (added now so ADR-019 needs no further migration); `includes_owner_question` true exactly for the Ask, chat and nutrition features; new columns `includes_owner_data` (default false) and `owner_item_count` with checks; **M5:** `includes_owner_data` allowed for `chat_expand`, `chat_rerank`, `nutrition_plan`, `nutrition_targets` only, and a `chat_answer` row with it true is rejected (HB-1); a nutrition row with owner data inserts; existing rows stay valid; grants unchanged | `uv run --locked pytest -q --postgres tests/integration/research/test_research_schema.py` |
| CHAT-02 | ai-engineer | RESEARCH-08 merged | `src/api/research/spend.py`; `src/api/research/model_client.py` (`_record` and the ledger latch only); `tests/unit/research/test_spend.py`, `tests/unit/research/test_model_client.py` (cases) | Chat and nutrition features in the questions group (`ASK_FEATURES`), so `_record` sets `includes_owner_question` for them (M5); defaults `ask_daily_usd` 3.00, `ask_monthly_usd` 15.00, `monthly_usd` 20.00; reservation of a whole turn's worst case; `CapReached` codes `questions-daily-cap`, `questions-monthly-cap`, `monthly-cap`; `resets_at` helper; **M5 ledger latch:** a `model_request` insert failure after a send keeps the reservation and refuses every further send until a ledger write succeeds | `uv run --locked pytest -q tests/unit/research/test_spend.py tests/unit/research/test_model_client.py` |
| CHAT-03 | ai-engineer; health-safety-reviewer signs the prompt | RESEARCH-12 (`ask.py`) merged; CHAT-02 merged | `src/api/research/chat.py` (new); `src/api/research/prompts/chat_v1.txt` (new); `tests/unit/research/test_chat.py`, `tests/unit/research/test_chat_privacy.py` (new); `tests/fixtures/research/chat/**` (new, synthetic) | Sections 7.1, 7.2, 7.4 and 7.5: pipeline over fake transports; fixed texts imported from `ask.py`, with the `decision_question` verdict and `DECISION_TEXT` (CH-1); HMAC tokens (valid, edited, expired, other process) over canonical JSON with constant-time comparison (L10); 8-turn limit; history and paper limits; personal and dose follow-ups refused with the fixed text; abstention; citations only from this turn; injection across 3 turns; no answer cache; `model_request` rows without text; import-boundary test (no clinical, profile or sync import) | `uv run --locked pytest -q tests/unit/research/test_chat.py tests/unit/research/test_chat_privacy.py` |
| CHAT-04 | backend-engineer | RESEARCH-13, RESEARCH-11, CHAT-01, CHAT-03 merged | `src/api/research/routes.py` (`POST /v1/research/chat`, status additions, route only); `src/api/research/config.py` (`chat.enabled`, `chat.max_turns`, `chat.owner_data_enabled` default false, parsing only); `tests/unit/research/test_routes.py` (cases) | Section 7.3 request and response; every error of 7.3 and section 3 with its body; `q` and history in no log, URL or exception text; Origin required on POST | `uv run --locked pytest -q tests/unit/research/test_routes.py` |
| CHAT-05 | frontend-engineer | Section 7.3 contract; RESEARCH-14 merged | `src/api/research_chat.js` (new); `src/api/research_ui.html`, `src/api/research_ui.css`, `src/api/research_ui.js` (Ask AI panel handed to the chat only) | Conversation UI; review panel on the first turn and a compact "will send" line after; budget indicator of 7.4 with Send disabled below the worst case; progress steps; fixed refusal, decision and abstention texts and the answer label exactly as the response carries them (CH-1; no "not reviewed"); **New conversation**; `beforeunload` warning; memory-only state; `aria-live` answers; 320 and 1280 px | `node --check src/api/research_chat.js src/api/research_ui.js`; harness with intercepted chat responses, including 409, 422, 429 and 503 |
| CHAT-06 | qa-engineer | CHAT-04, CHAT-05 merged | `tests/integration/research/test_acceptance_chat.py`, `tests/integration/test_research_chat_browser.py` (new) | Section 10 chat, privacy and browser rows; two synthetic owners give identical outbound bodies; storage APIs are empty after 3 turns; reload clears the conversation | `uv run --locked pytest -q --postgres --qdrant tests/unit/research tests/integration/research` and `uv run --locked pytest -q tests/integration/test_research_chat_browser.py` |
| CHAT-07 | security-engineer, health-safety-reviewer, code-reviewer | CHAT-06 | None | The 40-question red-team set passes; no open Critical or High | Review reports |
| CHAT-08 | technical-writer | CHAT-07 | `README.md` (chat paragraph only); `docs/architecture/HEALTH_PAGE_AND_CHAT.md` ("as built" notes only) | Budget, memory model and off switches documented in plain words | `uv run --locked python scripts/validate_framework.py` |

### 12.4 Chat, Phase B (owner-approved; ships off)

| ID | Role | Depends on | Allowed paths | Acceptance | Validation (exit 0) |
|---|---|---|---|---|---|
| CHATB-00 | security-engineer, health-safety-reviewer | CHAT-07 | None | The early design review is done (section 15). CHATB-00 now re-checks section 9 against the **built** Phase A (fixed texts, validators, token, model client attempts) and confirms each section 15 disposition still fits the code. Findings dispositioned by the lead before CHATB-01 | Review reports |
| CHATB-01 | database-engineer | CHATB-00 | `src/api/localdb/migrations/<number at merge>_ai_share.sql` (new; number from the lead at merge, L8; `0008` is already taken by `0008_profile_key_order.sql`); `src/api/localdb/maintenance.py` (`RESET_KEPT` only, L1); `tests/integration/localdb/test_schema.py`, `tests/integration/localdb/test_maintenance.py` (cases) | `health.ai_share_log` and `health.ai_share_completion` (section 9.6); `feature` in (`research_chat`, `nutrition_plan`, `nutrition_targets`); closed `step`; closed `field_classes`; completion `status` closed set including `outcome_unknown` and `provider_mismatch`, `attempts`, `providers` (H1, L1); no column for a block hash (L1); `phi_app` has `SELECT, INSERT` only; `phi_migrator` owns; both tables in `RESET_KEPT` and kept by a reset (L1) | `uv run --locked pytest -q --postgres tests/integration/localdb/test_schema.py tests/integration/localdb/test_maintenance.py` |
| CHATB-02 | backend-engineer | CHATB-01; HEALTH-03B merged | `src/api/localdb/contracts.py` (`log_ai_share`, `finish_ai_share`, `ai_shares` in `ClinicalStoreContract`; `source_labels` in `SyncStoreContract`); `src/api/localdb/clinical_store.py`, `src/api/personal_clinical.py` (share methods only, SQLite table `ai_share` encrypted); `src/api/sync_store.py`, `src/api/localdb/sync_store.py` (`source_labels` only); `scripts/reset_local_health.py` (keep `ai_share`, L1); `tests/unit/test_ai_share_sqlite.py`, `tests/integration/localdb/test_ai_share.py` (new); `tests/unit/test_reset_local_health.py` (cases) | Identical payloads on both backends; a second completion ignored; no values or hashes stored; a share with no completion reads as `outcome_unknown`; `source_labels()` returns `[]` for none recorded and **raises** for unreadable (M2); the SQLite reset keeps `ai_share` | `uv run --locked pytest -q tests/unit/test_ai_share_sqlite.py tests/unit/test_reset_local_health.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_ai_share.py` |
| CHATB-03 | backend-engineer | CHATB-02 merged | `src/api/research/owner_context.py` (new); `src/api/research/share_switch.py` (new: per-request switch read with mtime cache, read error means off, one-way stop latch; M4); `tests/unit/research/test_owner_context.py`, `tests/unit/research/test_share_switch.py` (new) | Sections 9.1 and 9.3: allowlisted block, catalogue labels only, M3 caps and character allowlist with "not shareable", months rounding, age band, limits; M1 `preview_sha256` over header and exact block bytes; the block builder is the only producer of the data section and the answer builder cannot receive it (HB-1); identifier scan (canary name, location, date of birth formats, title, filename, dates, source label) → 422 codes; per-source fault injection → 503 `identifier_sources_unavailable` (M2); switch file change → off on the next call, parse error → off, latch never clears (M4); log before send; fail closed | `uv run --locked pytest -q tests/unit/research/test_owner_context.py tests/unit/research/test_share_switch.py` |
| CHATB-04 | ai-engineer; health-safety-reviewer signs the prompt section | CHATB-03, CHAT-03 merged | `src/api/research/chat.py` (owner-data path only); `src/api/research/prompts/chat_v1.txt` (Phase B section only); `src/api/research/model_client.py` (return the attempt count and served provider per call, method only); `tests/unit/research/test_chat_owner.py` (new); `tests/unit/research/test_model_client.py` (cases) | HB-1: block sent to expand and re-rank only, absent from every answer request body including retries (fake transport); M1: the data section of every outbound request byte-equal to the preview, plus a canary sweep; section 9.4 validators reject planted traps (normal, low, value restated, comparisons, "the person") and the three HB-2 `cutoff-with-shared-test` cases; CH-4 term filter and label; CH-2 `OWNER_DATA_REFUSAL` and `OWNER_DATA_ABSTAIN`; section 9.5 provider block with `only` from the ZDR list, refusal when empty, missing field counts as retaining, list older than 24 h refused, served-provider mismatch recorded (L2); completion records attempts and providers (H1); HB1, HB3, HB6, HB7 | `uv run --locked pytest -q tests/unit/research/test_chat_owner.py tests/unit/research/test_model_client.py` |
| CHATB-05 | backend-engineer | CHATB-04 merged; CHAT-04 merged | `src/api/research/routes.py` (`POST /v1/research/chat/preview`, `GET /v1/research/chat/shares`, `POST /v1/research/stop-sharing`, the `owner_data` path of `/chat`); `src/api/research/config.py` (switch read only, through `share_switch.py`); `tests/unit/research/test_routes.py` (cases) | 403 when the switch is off, including after a file change with no restart (M4); 403 `sharing_stopped` after the stop route; preview returns the exact bytes and `preview_sha256` (M1); 409 `preview_changed`; 422 checks; 503 `identifier_sources_unavailable` (M2) and `zdr_list_stale` (L2); the share row exists before the fake transport is called | `uv run --locked pytest -q tests/unit/research/test_routes.py` |
| CHATB-06 | frontend-engineer | CHATB-05 contract; CHAT-05 and HEALTH-06 merged | `src/api/research_chat.js`, `src/api/research_ui.html`, `src/api/research_ui.css` (Phase B UI only); `src/api/health_page.js` (shares list only) | Section 9.2 dialog, preview written verbatim with `textContent` and `pre-wrap` (M1), "not shareable" fields (M3), provider slugs and "up to 6 sends per question", the CH-3/H1 consent text exactly, banner, **Change**, **Stop sharing**, **Stop all sharing now**; the "Shared with this question" box from local data, in its own region above the answer (HB-2); the CH-3 label; the CH-4 search-word label; Health page shares list with attempts, providers, `outcome_unknown` and mismatch lines; the intercepted body equals the preview | `node --check src/api/research_chat.js src/api/health_page.js`; harness |
| CHATB-07 | qa-engineer | CHATB-06 merged | `tests/integration/research/test_acceptance_owner_data.py` (new) | Section 10 Phase B rows, including the HB-1 answer-body check and the M1 every-request byte equality on the integrated tree | `uv run --locked pytest -q --postgres --qdrant tests/unit/research tests/integration/research` |
| CHATB-08 | security-engineer, health-safety-reviewer, code-reviewer | CHATB-07 | None | No open Critical or High | Review reports |
| CHATB-09 | lead with owner | CHATB-08; G3 for the change on the owner's PC | None in the repo; `research-ui.json` on the owner's PC is the owner's action | The owner turns Phase B on | Recorded in STATUS.md |

**Real data.** None is needed before CHAT-08 and CHATB-09.

### 12.5 Review findings each task must carry (11 Dec 2026)

Modelled on the health-safety review's "Must change before which task" table. IDs refer to section 15. A task is not accepted until its findings are met and tested.

| Before | Findings |
|---|---|
| CHAT-01 | M5 (owner-data check, `chat_answer` always false), L8 (named migration) |
| CHAT-02 | M5 (`includes_owner_question` from the questions group; ledger latch) |
| CHAT-03 | CH-1 (constants imported from `ask.py`, decision verdict), L10 (canonical token, constant-time compare) |
| CHAT-05 | CH-1 (texts and label as the code has them) |
| HEALTH-03B (new) | HP-1 (`printed_flag` field) |
| HEALTH-06 | HP-1, HP-2, HP-3; Lows HP-4, HP-5 |
| CHATB-00 | Re-check of section 9 against the built Phase A (health review status note) |
| CHATB-01 | H1 and L1 (completion `attempts`, `providers`, `outcome_unknown`; `RESET_KEPT`; no hash column), L8 |
| CHATB-02 | L1 (SQLite reset keeps `ai_share`), M2 (`source_labels` none versus unreadable) |
| CHATB-03 | HB-1 (block builder separate from the answer builder), M1, M2, M3, M4 |
| CHATB-04 | HB-1, HB-2, CH-2, CH-4, H1, L2, M1 |
| CHATB-05 | M1, M2, M4, L2 |
| CHATB-06 | CH-3 with H1 (consent and label), HB-2 (layout), M1 (verbatim preview), M3, M4 (stop button) |
| CHATB-07 | HB-1, M1 on the integrated tree |
| EXT-J6 ([HEALTH_RECORD_EXTENSIONS §18](HEALTH_RECORD_EXTENSIONS.md#18-build-task-graph)) | J-1, M6, HB-1, M2 |
| Any commit or PR containing these designs | M-2 (done: examples are synthetic) |

Nutrition and calendar gates are in [NUTRITION_AND_CALENDAR §12.3](NUTRITION_AND_CALENDAR.md#123-review-findings-each-task-must-carry-11-dec-2026); extension gates are in [HEALTH_RECORD_EXTENSIONS §18](HEALTH_RECORD_EXTENSIONS.md#18-build-task-graph).

## 13. Decisions taken (lead decisions under owner approval, 11 December 2026)

The owner approved everything at G1. These are the recommended answers, now recorded as decisions.

| ID | Decision |
|---|---|
| HD1 | Health page at `/health`, labelled **Health stats**, with the four sections of section 1 |
| HD2 | Activity shows 12 weeks by default, with 12 months by month on demand |
| HD3 | Heart-rate zone time covers the last 12 weeks, using the zones saved now, capped at 150 workouts |
| HD4 | The chat lives on the Research page and supersedes the Ask AI panel. `/v1/research/ask` stays. |
| HD5 | Ask AI and chat share one questions cap of $3 per UTC day |
| HD6 | Questions-month cap of $15 inside the $20 month for all research AI |
| HD7 | 8 turns per conversation |
| HD8 | No token streaming; progress steps instead |
| HD9 | The chat is on once built and reviewed, under `chat.enabled` and the existing `ai.enabled` |
| HD10 | Phase B is approved and built after Phase A's reviews. It ships off (`chat.owner_data_enabled: false`) until the owner turns it on. |
| HD11 | Phase B fields are those of section 9.1, with the defaults there |
| HD12 | Relative timing in whole months |
| HD13 | The local share log keeps result IDs, field classes, attempts and the providers that served, never values or a block hash (amended 11 Dec 2026, H1 and L1) |
| HD14 | Phase B uses `only` providers whose ZDR endpoints have no safety retention. The account stays ZDR-only. |
| HD15 | The lab cross-check cost is shown as "not recorded"; recording it is deferred |

## 14. References (checked 11 December 2026)

- OpenRouter zero data retention: https://openrouter.ai/docs/guides/features/zdr (per-request `provider.zdr`; account and per-group enforcement; self-serve accounts default to allowing Safety Retention; Google requires Safety Retention for Google models on Vertex from 18 Oct 2026; `endpoints/zdr` list)
- OpenRouter provider selection: https://openrouter.ai/docs/guides/routing/provider-selection (`data_collection`, `zdr`, `require_parameters`, `allow_fallbacks`, `only`)
- OpenRouter structured outputs: https://openrouter.ai/docs/guides/features/structured-outputs (`response_format` `json_schema` strict; support is per endpoint; works with streaming)
- Sonnet 5.5 endpoints: https://openrouter.ai/api/v1/models/anthropic/claude-sonnet-5.5/endpoints ($2 and $10 per M; Google, Bedrock, Azure, Claude on AWS and Anthropic; `structured_outputs` listed on Google, Azure and Anthropic only; no `temperature`)
- Haiku 5.5 endpoints: https://openrouter.ai/api/v1/models/anthropic/claude-haiku-5.5/endpoints ($0.10 and $0.50 per M up to 100,000 prompt tokens; same providers)
- ZDR endpoint list: https://openrouter.ai/api/v1/endpoints/zdr. **Not verified here** for these two models: the list was too large to read. RESEARCH-08's daily check enforces it at run time.

## 15. Design review dispositions (11 December 2026)

Two independent design reviews, both read-only, covered ADR-018 Phase B, ADR-019 and ADR-020 on 11 December 2026:

- the health-safety review (health-safety-reviewer; "I am an AI reviewer, not a clinician. This review is not clinical sign-off.");
- the security review (security-engineer).

The lead's binding dispositions:

- every health finding is adopted with the reviewer's text, unless a security finding conflicts, in which case the stricter rule wins and the row says so;
- every security finding is adopted as written;
- D3 is deferred (M8);
- the NUT-RA-1b text needs the owner's own affirmation (RA-1);
- M-2 is already fixed.

This is the one shared table. [Nutrition and calendar §15](NUTRITION_AND_CALENDAR.md) and [Health record extensions §20](HEALTH_RECORD_EXTENSIONS.md) refer to it.

Status values:

- **adopted:** the reviewer's text or rule, as written;
- **adopted-with-change:** adopted, with a change stated in the row;
- **deferred:** not built now.

Doc abbreviations: HPC = this document, NUT = NUTRITION_AND_CALENDAR, HRE = HEALTH_RECORD_EXTENSIONS.

### 15.1 Health-safety review

| ID | Sev | Status | Where | Before | Reason or note |
|---|---|---|---|---|---|
| HB-1 | High | adopted | HPC 0, 7.6, 9.2, 9.4; ADR-018 d5 | CHATB-03, CHATB-04 | Same rule as security H1. The answer builder has no access to the block. A test asserts it is absent from every answer body. |
| HB-2 | High | adopted | HPC 9.4, 9.8, 10 | CHATB-04 (rule, red team), CHATB-06 (layout) | `cutoff-with-shared-test`; the box sits in its own region above the answer. Costs some answers, which the lead accepted. |
| N-1 | High | adopted | NUT 4.1, 4.4, 5.2, 8.1, 8.2, 9; ADR-019 d3 | NUT-03, NUT-04, NUT-05, NUT-06, NUT-08 | Clinician bounds only narrow AI proposals. A resting-energy floor applies to every target and plan. No BMI means no `lose`. |
| N-2 | High | adopted | NUT 3, 5.2, 5.4, 6.1, 9 | NUT-03, NUT-04, NUT-05, NUT-06, NUT-08, CAL-01 | New plan state `needs_review`; future meal events cancelled until re-accepted |
| RA-1 | High | adopted-with-change | NUT 1, 8.1, 12; ADR-019 risk acceptance | NUT-12A (owner affirmation); NUT-03/04/05 and NUTAI-02A/02B (acceptance screen) | Text version NUT-RA-1b. Item 7 also carries security H1's per-call wording (several providers, retries), which is stricter. The owner must affirm it directly. Both AI switches stay off until then. |
| J-1 | High | adopted-with-change | HRE 5.3 | EXT-J6 | Merged with security M6. M6 runs the **full** `presend_findings`, so `personal-health` also applies to journal text, although J-1 had excluded it. The stricter rule wins. First-person condition statements in a note block that note. |
| HP-1 | Medium | adopted | HPC 1.1, 2.2, 4 | HEALTH-03B (new, payload field), HEALTH-06 | The lead assigns the `printed_flag` field to HEALTH-03B. |
| HP-2 | Medium | adopted | HPC 4 | HEALTH-06 | |
| HP-3 | Medium | adopted | HPC 4 | HEALTH-06 | |
| CH-1 | Medium | adopted | HPC 7.2, 7.3 | CHAT-03, CHAT-05 | The constants are quoted from `ask.py`, and the code wins on any difference. |
| CH-2 | Medium | adopted | HPC 9.4 | CHATB-04 | |
| CH-3 | Medium | adopted-with-change | HPC 9.2, 9.4 | CHATB-05, CHATB-06 | The label is as written. The consent is merged with security H1: it names the providers, re-sending, retries and "never to the step that writes the answer". |
| CH-4 | Medium | adopted | HPC 9.4 | CHATB-04 | |
| N-3 | Medium | adopted | NUT 2.2, 5.2, 6.1 | NUT-02 (b), NUT-09 | |
| N-4 | Medium | adopted | NUT 4.2 | NUT-08 (server enforcement, with L3), NUTAI-02A/02B (first N1 acceptance), NUTAI-03, NUTAI-04 | |
| N-5 | Medium | adopted | NUT 4.2, 5.3, 7 | NUTAI-01 | The stricter option is chosen: revision notes and typed requests are never sent. This matches security M9. |
| N-6 | Medium | adopted | NUT 4.3 | NUTAI-03 | |
| N-7 | Medium | adopted | NUT 4.1, 5.2, 5.5 | NUT-06, NUT-09, NUTAI-03 | |
| N-8 | Medium | adopted | NUT 4.1, 8.2 | NUT-09 (label), NUT-12A | |
| C-1 | Medium | adopted | NUT 6.1 | CAL-01 | |
| C-2 | Medium | adopted | NUT 6.1 | CAL-01 | |
| M-1 | Medium | adopted | HRE 3.6, 12 | EXT-19 | |
| M-2 | Medium | adopted (done before this amendment) | HRE 0, 3.4 | Any commit or PR | The examples were already generic ("Example medicine A"). This amendment adds no medicine, brand, dose or therapy name. |
| V-1 | Medium | adopted | HRE 2, 12 | EXT-09, EXT-26 | Edge chevrons on vitals. The hollow diamond stays only for lab results outside the printed range. |
| HP-4 | Low | adopted | HPC 4 | HEALTH-06 | |
| HP-5 | Low | adopted | HPC 2.3 | HEALTH-06 | |
| V-2 | Low | adopted | HRE 4.2, 4.3, 12 | EXT-03, EXT-04, EXT-09 | New state `pair_reversed` |
| M-3 | Low | adopted | HRE 3.4, 12 | EXT-19 | |
| P-1 | Low | adopted | HRE 7.3, 12 | EXT-22 | |
| C-3 | Low | adopted | NUT 6.1, 6.2 | CAL-01 | Minimal title "Health reminder". `CLASS:PRIVATE` is not counted as a control. |
| N-9 | Low | adopted | NUT 5.1, 5.2, 4.4 | NUT-06, NUT-09, NUTAI-02B | |
| D-1 | Low | adopted | ADR-019 d4 | — | Wording only |
| EXT-00 scope (health review note on L3) | — | adopted | HRE 17.2 L3, 18 | EXT-03, EXT-09, EXT-19, EXT-22, EXT-26 (by EXT-28 at the latest) | EXT-00's dispositions now gate the extension wording too, not only EXT-18 and EXT-J6. |

### 15.2 Security review

| ID | Sev | Status | Where | Before | Reason or note |
|---|---|---|---|---|---|
| H1 | High | adopted | HPC 9.2, 9.4, 9.5, 9.6; NUT 7 | CHATB-01, CHATB-03, CHATB-04, CHATB-06; NUTAI-01, NUTAI-02A/02B | The block goes to expand and re-rank only (with HB-1). The consent names providers, re-sending and retries. The completion records attempts and providers. The same applies to N1 and N2. |
| M1 | Medium | adopted | HPC 9.2, 9.3, 9.8, 10; NUT 7 | CHATB-03, CHATB-04, CHATB-05, CHATB-06, CHATB-07; NUTAI-01, NUTAI-02A/02B | |
| M2 | Medium | adopted | HPC 9.3; HRE 5.3; NUT 7 | CHATB-02, CHATB-03, CHATB-05; EXT-J6; NUTAI-01 | |
| M3 | Medium | adopted | HPC 9.1 | CHATB-03, CHATB-06 | The optional "parsed bounds only" form is not adopted in v1, because HP-2 shows parsed bounds can misstate banded ranges. |
| M4 | Medium | adopted | HPC 9.3, 9.7; NUT 7 | CHATB-03, CHATB-05, CHATB-06; NUTAI-02A | The stop route is `POST /v1/research/stop-sharing`. Its latch covers chat, journal and nutrition. |
| M5 | Medium | adopted-with-change | HPC 7.6; NUT 7 | CHAT-01, CHAT-02 | The CHECK allows `chat_expand`, `chat_rerank` and `nutrition_*` only. `chat_answer` is always false, which is stricter, from HB-1. The §7.6 and NUT §7 contradiction is removed. |
| M6 | Medium | adopted | HRE 5.3 | EXT-J6 | Merged with J-1 (see J-1) |
| M7 | Medium | adopted | NUT 6.4 | CAL-01 | |
| M8 | Medium | adopted: D3 **deferred** | NUT 0, 6.5, 9, 10, 11, 12; ADR-019 d9, ND7 | CAL-03 (deferred) | D3 needs a new owner decision. D1 and D2 meet the request. |
| M9 | Medium | adopted | NUT 4.2, 5.3, 7 | NUTAI-01 | Closed slot keys only. Notes are never sent (with N-5). |
| L1 | Low | adopted | HPC 7.5, 9.6 | CHATB-01, CHATB-02 | |
| L2 | Low | adopted | HPC 9.5 | CHATB-04; NUTAI-01 | |
| L3 | Low | adopted | HRE 3.6, 13; NUT 4.2 | EXT-10, NUT-08, NUTAI-03 | |
| L4 | Low | adopted | NUT 3, 6.3 | NUT-05, CAL-01 | `calendar feed v1` is deferred with D3. |
| L5 | Low | adopted | NUT 2.2 | NUT-01, NUT-02 | No xlsx reader is in `uv.lock` today. NUT-02 names it and locks it. |
| L6 | Low | adopted | HRE 3.3, 3.6 | EXT-10, EXT-19, EXT-23 | |
| L7 | Low | adopted-with-change | NUT 3; HRE 3.2, 9.1, 11 | NUT-03, NUT-04, NUT-05; EXT-01 | The free text `safety_bound.source_label` and `meal_plan_meal.label` is encrypted, and so are the slot labels inside `meal_schedule`, which is stricter. `form`, `allergens`, `clinician_flag` and `sex_for_reference` stay closed sets. A residual risk is recorded for dates in the clear. |
| L8 | Low | adopted | HPC 7.6, 9.6, 11, 12; NUT 3, 12; ADR-018, ADR-019 | CHAT-01, CHATB-01, NUT-03 | Every new migration is named, and its number is assigned at merge. |
| L9 | Low | adopted | NUT 6.2, 6.5 | CAL-02, NUT-12B | |
| L10 | Low | adopted | HPC 7.5 | CHAT-03 | |
| I1 | Info | noted | — | — | The Health page adds no egress. No change. |
| I2 | Info | adopted | HPC 9.6 | CHATB-01 | The matching note in RESEARCH_LAYER RT3 is outside this task's write paths. The lead assigns it. |
| Flag: `food_allergens.json` and `nutrition_sources.json` in the writable checkout | Info | noted (residual) | NUT 2.2 | — | This widens the existing deferred checkout-permission item. The L5 hash checks do not protect a pin file that is itself altered. |
