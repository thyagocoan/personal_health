# Nutrition targets, meal plans and the health calendar

**Status** Accepted by the owner on 11 December 2026 (G1), as relayed by the Engineering Lead: *"no, everything is approved, please proceed with the implementaiton."* This includes the AI-proposed targets and acceptance of their risk (NUT-RA-1, section 8.1). Decisions ND1–ND12 are the recommended answers, recorded as lead decisions under owner approval (section 13). Decision record: [ADR-019](../adr/019-nutrition-meal-planning.md).
**Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01). Dispositions are in the shared table, [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026). Summary in section 15 here. The main changes:

- clinician bounds only narrow AI proposals, and a resting-energy floor applies to everything (N-1);
- plans are re-checked when allergy or food entries change (N-2);
- NUT-RA-1 is replaced by **NUT-RA-1b**, which the owner must affirm directly. Both AI features stay off until then (RA-1);
- the LAN calendar subscription (D3) is **deferred** (M8);
- free-text columns are encrypted (L7);
- the planning migration is named, not numbered (L8).
**Base** `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December.
**Depends on** [Health page and chat](HEALTH_PAGE_AND_CHAT.md):

- Phase A chat;
- the Phase B owner-data mechanism (section 9 there);
- the research layer;
- the goal planner (`goal_planning.py`; SQLite only today);
- the clinical calendar (`personal_clinical.py` `calendar()`, PostgreSQL `health.calendar_event`).

Conventions:

- `<profile>` is the private profile directory and `<research-home>` the research directory.
- "Both backends" means the SQLite and PostgreSQL companion stores.
- Values marked **verify** must be confirmed by `research-analyst` in NUT-01 before use.

## 0. Summary

| Owner request (11 Dec 2026) | Design |
|---|---|
| "my meal plan designed by the chatbot considering all the research documents" | The AI **arranges** meals from foods in a local public nutrient database. Software computes every amount and nutrient total from that database, and the AI's numbers are never used. The AI **proposes** daily targets with citations from the research layer, and the owner accepts or rejects them. |
| "include the meal plan into the calendar, along with the training and workouts" | One calendar feed carries meals, planned training sessions, completed workouts and the existing test reminders. Event titles are generic by default. |
| Targets: "AI proposes, I approve" | Proposals stay inside the narrowest of the safety bounds, each shown with its source. Clinician bounds can only narrow them. No target or plan goes below the owner's recorded resting energy use (N-1). Medicines and conditions are never adjusted for and only flagged. Allergies are hard filters, and supplements are excluded. Nothing is used until the owner accepts, and every version is kept with a diff. |
| Meals placed around training days and times | Deterministic placement from the owner's meal times and the planned session times. Amounts still come from the accepted targets. |
| Food data from a public database stored locally | AFCD Release 3 (FSANZ) as the primary source, with USDA FoodData Central Foundation Foods and SR Legacy as the fallback. Every food row keeps its source, version and ID. |

**This feature breaks a current project rule.** The health content rules say the product does not advise treatment or doses. AI-proposed energy and macronutrient targets and meal plans are diet advice. The owner chose this. The design therefore:

- records the owner's risk acceptance (section 8.1). The G1 statement covered NUT-RA-1. The revised text NUT-RA-1b needs the owner's own direct affirmation before NUT-12A (RA-1);
- carries a rules and charter amendment, given here as text and applied by the lead in NUT-12A (section 8.2);
- keeps the riskiest step, AI-proposed targets, until last (phase N2).

Where I am narrower than the request, or disagree:

1. **"Considering all the research documents"**:
   - Targets cite papers from the research layer and curated reference values (NHMRC Nutrient Reference Values).
   - Meal arrangement uses the accepted targets and the food database. It does not re-read the literature for each meal.
   - Sending the whole corpus to a model is neither possible nor useful.
2. **Foods to avoid**:
   - The owner's allergies, intolerances and exclusions are hard filters.
   - The AI may *suggest* "foods to limit", with citations. These suggestions go through the same acceptance step.
   - The AI never names foods to avoid because of a medicine or condition. Those cases only produce "Discuss with your clinician".
3. **"Subscribed" calendar**:
   - Today's calendar is a downloaded file served only on loopback.
   - The feed is offered as a loopback download (D1) and as a loopback subscription for calendar apps on this PC (D2). These meet the request.
   - A subscription the iPad or iPhone can refresh needs a new read route on the LAN receiver (D3). That is a security change. After the security review (M8), D3 is **deferred** and needs a new owner decision (section 6.5, ND7 as amended).
4. **Training times**:
   - The weekly training plan has no session start time.
   - Placing meals around training needs a new optional `start_time` (ND10).
   - The goal planner runs only on SQLite today, so planned sessions on PostgreSQL wait for its port.

## 1. Phases

| Phase | Content | AI | Owner data leaves the PC | Gate |
|---|---|---|---|---|
| **N0** | Food database import, nutrition profile (allergies, pattern, meal times), safety bounds, **owner-entered** targets, owner-built meal plans with computed totals, the calendar feed | None | No | G1 given. Starts after HEALTH-09 and CHAT-07. |
| **N1** | AI **arranges** a week of meals from pre-filtered candidate foods; software sets the portions | Sonnet 5.5 | Accepted targets, closed meal-slot keys, training-day pattern, dietary pattern | N0 reviewed (NUT-11); CHATB-08; NUT-12A, which needs the owner's direct affirmation of NUT-RA-1b (RA-1); the in-app acceptance (8.1) |
| **N2** | AI **proposes targets** from research and profile data, with an approval flow | Sonnet 5.5 | Age band, sex if entered, weight, height, recorded energy band, training summary, goal, pattern (section 7) | N1 reviewed; NUT-RA-1b affirmed by the owner directly and accepted in the app (RA-1); rules amended (NUT-12A); reviews. **Ships switched off** until the affirmation is recorded. |

N0 gives the calendar, meal planning and totals with no AI and no new egress.

## 2. Food database

### 2.1 Options (checked 11 December 2026)

| Source | Content | Format | Licence | Fit |
|---|---|---|---|---|
| **AFCD Release 3** (FSANZ, Dec 2025) | 1,588 foods as eaten in Australia; 58 core nutrients plus up to 210 more; recipes; nutrient derivation notes | 6 Excel files, direct download | FSANZ site material is CC BY 4.0 "unless expressly noted otherwise". An older AFCD data user licence page describes CC BY-SA 3.0 AU; data.gov.au lists CC BY 2.5 AU for Release 1. **Verify** the Release 3 terms (NUT-01). | **Primary.** Local foods, energy in kJ, curated. |
| **USDA FoodData Central** Foundation Foods (Oct 2026) and SR Legacy (Apr 2018, frozen) | Foundation: analytical data, fewer foods. SR Legacy: about 7,800 generic foods. | CSV or JSON (Foundation 4.1 MB zipped CSV; SR Legacy 6.7 MB) | Public domain, CC0 1.0. Citation requested. | **Fallback** for foods AFCD lacks |
| USDA FNDDS 2021–2023 | Foods as eaten in US surveys | CSV 200 MB zipped | CC0 | Not needed; US mixed dishes |
| USDA Branded (Oct 2026) | Label data for US products | 432 MB zipped | CC0 | No. US products and label-grade data. |
| Open Food Facts | Crowd-sourced branded products, including Australian ones | Dump | ODbL (share-alike) | Not now. Uneven quality and allergen data. |
| TACO (Brazil) | Brazilian foods | Spreadsheet | Not checked | Later, if the owner wants Brazilian foods |

**Choice.** AFCD Release 3 first, then USDA Foundation, then SR Legacy, by food. Reasons:

- AFCD describes foods as sold and eaten where the owner lives.
- USDA data is CC0 and broad.
- Both are curated government data with documented derivation.
- No branded products are used in v1, because their allergen and serving data is uneven.

**Amendment (lead, 11 Dec 2026, NUT-02):** the fallback order is AFCD Release 3, then USDA SR Legacy, then Foundation, because SR Legacy covers the eight nutrients far better ([nutrition-sources §3](../research/nutrition-sources.md)); the register's `priority` field records it.

### 2.2 Local form

| Item | Design |
|---|---|
| Location | `<research-home>\foods\foods-<build>.sqlite3`. A read-only, public, unencrypted file outside the checkout. Shared by both companion backends. Not in `phi_local`, because it holds no personal data. |
| Build | `python -m scripts.food_library build --afcd <dir> --fdc-foundation <zip> --fdc-sr <zip> --out <file>`. Inputs are downloaded by the owner. Each input's SHA-256 is pinned in `src/api/nutrition_sources.json`, and the build refuses a mismatch. No network access in the script. |
| Supply chain (L5) | **Excel reader.** No xlsx reader is locked today. NUT-02 names the package, adds it to `uv.lock` as a build-only dependency (a dependency group not imported by `src/api` at run time), and shows `pip-audit --strict` passing. **Archives.** Zip members (USDA zips, and the xlsx container) are read in memory by name, never with `extractall`. Decompressed size, row count and cell length are capped; a cap breach refuses the build. **Pins.** Each pin records the download URL, the retrieval date and the SHA-256, and NUT-01 compares the hash with a publisher checksum where the publisher gives one. **Output.** The built file's SHA-256 is stored beside it, and `food_library.py` checks it on every open; a mismatch is refused. The AFCD licence gate (NUT-01) stays. |
| Tables | `food(food_ref PK '<source>:<version>:<id>', source, version, source_id, name, food_group, is_supplement, edible_portion_note)`, `nutrient_value(food_ref, nutrient, per_100g, unit, derivation)`, `measure(food_ref, label, grams)` where the source has measures, `allergen(food_ref, allergen, basis 'contains'\|'uncertain')`, `source(source, version, licence, attribution, retrieved_on, sha256)` |
| Nutrients used | Energy (kJ, with kcal derived as kJ ÷ 4.184), protein, total fat, saturated fat, available carbohydrate, sugars, dietary fibre, sodium. A value missing in the source stays **missing**, never 0. |
| Allergens | Neither source carries allergen tags. NUT-02 adds a curated map from food group and name to the FSANZ mandatory allergens: peanut, tree nuts, milk, egg, sesame, fish, crustacea, molluscs, soy, wheat, gluten-containing cereals, lupin, plus sulphites. Anything not clearly classified is `uncertain`, and `uncertain` fails closed. **N-3:** (a) the set is closed, and the profile UI says "Only these allergens are checked. Add any other food you react to under Excluded foods."; (b) AFCD recipes and mixed dishes are always `uncertain` unless every ingredient is classified; (d) cross-contact is not modelled, and the UI says "Cross-contact during manufacture or cooking is not checked." |
| Supplements | Foods in supplement or formula groups are `is_supplement = true` and never offered or planned |
| Attribution | Shown on every plan: "Food data: Australian Food Composition Database, Release 3, © Food Standards Australia New Zealand" and "USDA FoodData Central (public domain)", with the version |
| Checkout files (security flag) | `src/api/food_allergens.json` and `src/api/nutrition_sources.json` live in the writable checkout. A local process that can write the checkout could alter the allergen map or the pins themselves. This widens the existing deferred checkout-permission item; it is recorded as a residual, not fixed here. |

**Amendment (lead, 11 Dec 2026, NUT-02b):** the build script may download its inputs from the pinned URLs in `src/api/nutrition_sources.json` (each download is still checked against its pinned SHA-256), and `--inputs <dir>` builds from files the owner already downloaded, for offline use.

## 3. Data model (both backends)

New store `PlanningStore`, protocol `PlanningStoreContract` in `contracts.py`. SQLite: a new encrypted `planning.sqlite3` in `<profile>`, one sealed row per record, with the existing key pattern and the purpose label `planning v1`. PostgreSQL: migration `planning` (`src/api/localdb/migrations/<number at merge>_planning.sql`; the number is assigned at merge in build order, L8), typed columns per ADR-015 decision 1, with free text encrypted under the new key purpose `pg planning v1`, added to `localdb/config.KEY_PURPOSES` (L4).

**Encryption and closed sets (L7).** Every owner-typed text is in a `*_enc` column: `source_label_enc`, meal `label_enc`, the slot labels in `meal_schedule_labels_enc`, and `note_enc`. Closed sets stay in the clear for queries and checks: `allergens`, `intolerances`, `pattern`, `clinician_flag`, `sex_for_reference`, `goal`, `calendar_privacy` and plan states. **Residual risk:** a reader of the database (a `pg_dump`, or a process with `phi_app` rights) can still infer health facts from closed sets in the clear (for example a listed allergen) and from dates (plan weeks, acceptance times). This is accepted, because the queries need them, and it is the same exposure as ADR-015 D1 for test names.

| Table | Key fields | Notes |
|---|---|---|
| `nutrition_profile` (singleton) | `allergens text[]` (closed set), `intolerances text[]` (`lactose`, `gluten`), `pattern` (`omnivore`, `pescatarian`, `vegetarian`, `vegan`), `excluded_food_refs text[]`, `excluded_groups text[]`, `meal_schedule jsonb` (per day type: slots with closed key and `HH:MM`), `meal_schedule_labels_enc` (owner slot labels, L7), `training_gap_before_min`, `training_gap_after_min` (owner-set; no default), `clinician_flag` (`no`, `yes`, `not_said`), `sex_for_reference` (`female`, `male`, `not_said`; optional, ND4), `goal` (`maintain`, `lose`, `gain`, `performance`, `not_set`), `calendar_privacy` (`minimal`, `standard`, `detailed`) | No medicine or condition names exist anywhere |
| `safety_bound` | `nutrient` (`energy_kcal`, `protein_pct`, `fat_pct`, `carb_pct`, `protein_g`, `fibre_g`), `low`, `high`, `source` (`clinician`, `reference`), `source_label_enc` (L7), `entered_at`, `note_enc` | `clinician` rows are entered by the owner. `reference` rows ship with the code (4.1). |
| `target_proposal` | `proposal_id`, `created_at`, `model`, `prompt_version`, `share_id`, `values jsonb`, `citations jsonb` (item IDs and reference keys), `state` (`proposed`, `accepted`, `rejected`, `invalid`, `expired`), `rejection_codes text[]` | Invalid proposals are kept with codes and never shown as usable |
| `target_set` | `version` (serial), `accepted_at`, `origin` (`owner`, `proposal`), `proposal_id`, `energy_kcal`, `protein_g`, `carb_g`, `fat_g`, `fibre_g`, `limits jsonb` (accepted "foods to limit"), `clinician_confirmed boolean`, `note_enc` | Append-only history. The newest version is current. |
| `meal_plan` | `plan_id` (lineage UUID), `version`, `week_start`, `state` (`draft`, `accepted`, `needs_review`, `superseded`), `review_codes text[]` (closed set, N-2), `target_version`, `food_build`, `created_by` (`owner`, `ai`), `model`, `prompt_version`, `share_id`, `solver jsonb` (residuals) | One accepted version per lineage and week. `needs_review` (N-2) cannot be accepted until edited. |
| `meal_plan_meal` | `plan_id`, `version`, `day`, `slot` (closed key), `label_enc` (L7), `start_local time`, `timing_basis` (`schedule`, `moved_for_training`, `owner`) | |
| `meal_plan_item` | `…`, `food_ref`, `food_name`, `grams`, `nutrients jsonb` (snapshot per item, with `known` or `missing` per nutrient) | A snapshot, so a new food build never changes a saved plan silently |
| `calendar_entry` | `uid`, `kind`, `state_sha256`, `sequence`, `stamped_at`, `cancel_until date` | Generalises `health.calendar_event` for the new feed (6.4) |
| `training_plan_day.start_time` | `time(0)`, nullable | Added to the existing table (PostgreSQL) and to the SQLite profile JSON |
| `risk_acceptance` (RA-1) | `text_version` (`NUT-RA-1b`), `text_sha256` (of the exact public text, not of any owner data), `accepted_at` | Insert-only. Written by the one-time in-app acceptance screen (8.1). The AI routes refuse with 403 `risk_acceptance_required` unless a row exists for the current text version. |

## 4. Targets (N0 manual, N2 AI-proposed)

### 4.1 Safety bounds: who sets them, and how they are shown

| Bound | Default source | Clinician bounds (entered by the owner) |
|---|---|---|
| Protein, fat and carbohydrate as % of energy | NHMRC Nutrient Reference Values, Acceptable Macronutrient Distribution Ranges for adults (protein 15–25 %, fat 20–35 %, carbohydrate 45–65 %; **verify**) | N2: may only narrow. N0: may widen (rule 2). |
| Energy | **App limit:** within ±10 % of the owner's recorded mean daily energy use (Apple active plus resting) over the last 28 days, using days with both totals and at least 14 such days. With fewer, no energy proposal is made: "Not enough recorded days." | N2: may only narrow. N0: may widen, never below the floor (rules 2 and 3). |
| **Energy floor** (N-1) | The owner's recorded 28-day mean **resting (basal) energy** from Apple (`daily_history.basal_energy_kcal`, at least 14 days with a basal total) | None. Nothing lifts it. |
| Weight loss | No `lose` proposal while the profile BMI is under 18.5 (WHO underweight cut-off), **or while BMI cannot be computed** (no height or weight; fails closed, N-1). Text (N-7): "Weight-loss targets are not proposed at the weight and height in your profile. This is a fixed product rule. Your clinician can help with goals." | Clinician bounds do not lift this |
| Protein and fibre per day | Shown for information against the NRV figure for the entered sex (**verify**); not a hard bound | N2: may only narrow |
| Supplements, doses | Never proposed | None |

**Bound rules (N-1, the health review's replacement for the earlier "a proposal below the app limit needs clinician bounds"):**

1. **AI proposals (N2)** must lie inside the **intersection** of the reference bounds, the app limit and any clinician bounds. Clinician bounds can only **narrow** what the AI may propose, never widen it.
2. **Owner-entered targets (N0)** may use clinician bounds wider than the app limit, except for the floor in rule 3.
3. **Hard energy floor for every target and every plan** (owner, AI or solver), which no entry can lift: not below the owner's recorded 28-day mean resting energy. This comes from the owner's own data and is not an invented population number. If it is not recorded, nothing below the lower edge of the app limit is allowed; if the app limit cannot be computed either, no energy target can be saved ("Not enough recorded days.") and the other targets still can. The charter already excludes therapeutic diets, and very-low-energy diets fall under that exclusion.
4. **BMI not computable** means no `lose` proposal (fails closed).

Display:

- Each target sits on a range bar with its bound.
- Each bound is labelled with its source:
  - "NHMRC population range for adults (AMDR)" (N-8: renamed so it is not confused with a lab reference range);
  - "App limit: within 10 % of your recorded average daily energy use. Not a clinical recommendation.";
  - "Energy floor: your recorded average resting energy use. A fixed product rule.";
  - "Entered by you from your clinician on 3 Dec 2026".
- Owner-entered targets in N0 are checked against the same bounds. Values outside them are refused unless clinician bounds cover them, and nothing below the floor is accepted.
- The recorded energy figures are Apple estimates and can be inaccurate. The page says so beside the app limit and the floor.

### 4.2 Medicines and conditions

- The app never stores or sends medicine or condition names.
- Lab reports and documents are never read for nutrition, because no document goes to the model.
- **Banner (N-4).** Every proposal, target set and plan shows one of two banners:
  - when `clinician_flag = yes`, or a current medicine is listed under ADR-020 (`listed_summary().any_current`): *"Your profile or medicines list shows medicines or a condition that may affect your diet. These targets were not adjusted for that. Discuss them with your clinician before use."*;
  - when the flag is `not_said` or `no` and no current medicine is listed: *"These targets were not adjusted for any medicines, conditions or lab results. Discuss them with your clinician before use."*
- **Confirmation (N-4).** The box "I have discussed, or will discuss, these with my clinician" (`clinician_confirmed`) is required:
  - for **every** N2 acceptance;
  - for **every first** N1 plan acceptance, whatever the flag;
  - for any acceptance while the first banner applies.
- **Server enforcement (L3).** The server, not only the page, refuses with 422 `clinician_confirmation_required` an acceptance that lacks the box when it is required.
- **Medicines list read failure (L3).** If `listed_summary()` cannot be read, nutrition treats it as `any_current = true`, so the stricter banner and confirmation apply. If even that cannot be shown safely (the store is starting), the route answers 503.
- **Free text never goes to the model (N-5, M9).** Revision notes and any requests typed in nutrition flows are **never sent** to a model. They are matched on this PC only for the medicine refusal. The prompt also tells the model never to adjust for medicines. A request to do so, typed in a nutrition flow, gets the fixed reply: *"The planner does not adjust for medicines or conditions. Your clinician can."* In the research chat, the chat's own `DECISION_TEXT` applies.

### 4.3 AI proposal (N2)

1. The owner presses **Propose targets**. The data preview (section 7) and consent follow, and the share is logged.
2. **Retrieval**, all local:
   - The research search runs fixed nutrition topic queries chosen by the goal and pattern (for example protein intake with resistance training, or energy balance in endurance training).
   - It also uses curated reference items (NRV, Australian Dietary Guidelines; manual curation as in RESEARCH_LAYER §1.2).
   - Up to 8 items are sent.
3. **Model output** (strict schema): `energy_kcal`, `protein_g`, `carb_g`, `fat_g`, `fibre_g` and `limits[]` (food groups to limit, from a closed list). Each item carries `reasons[]` sentences with citations.
4. **Validators**:
   - every value is inside the intersection of the bounds, and energy is not below the floor (4.1, N-1);
   - macro energy is consistent with total energy within 5 %;
   - each value has at least one citation from the supplied set;
   - reasons sentences pass the Ask AI rules (third person, no second-person advice wording, no doses or units such as mg or IU);
   - numbers come from cited sources or the shared inputs;
   - no medicine or condition words;
   - **`therapeutic-claim` (N-6):** a reason that names a biomarker, hormone or condition outcome is rejected: `cholesterol|ldl|hdl|triglycerid\w*|blood pressure|glucose|insulin|hba1c|testosterone|oestrogen|estrogen|hormone\w*|haematocrit|hematocrit|inflammat\w*|kidney|renal|liver`, plus the condition suffix and word list of HEALTH_PAGE_AND_CHAT §9.4 (CH-4);
   - **word ban (N-6)** in reasons and in all nutrition UI strings: `cheat|clean eating|junk|guilt\w*|burn off|earn|deserve|detox\w*|fat-burning|toxin\w*|superfood\w*|good food|bad food`, plus `avoid`, `bad` and `unhealthy` (N-9);
   - `limits` are taken only from the closed list.

   A failure stores the proposal as `invalid` with codes. The owner sees "The proposal could not be checked and is not shown."
5. **Label**: **"AI-proposed targets. Based on public research and the data you shared. Not checked by a clinician. Discuss them with your clinician before use."**

### 4.4 Approval UI, diff and history

- The proposal card shows a table: nutrient, current accepted value, proposed value, change (absolute and %), bound and its source, and reasons with numbered citations.
- Actions:
  - **Accept all**;
  - **Edit, then accept** (edited values are re-checked against the bounds and the energy floor, and recorded as `origin: owner`, citing the proposal);
  - **Reject**.
- **History** lists each `target_set` version: date, origin, values, and the proposal link where there is one. Any two versions can be compared side by side.
- The "Foods to limit" card is visually separate from the allergy and food filters, and never uses the words "avoid", "bad" or "unhealthy" (N-9).
- Proposals expire after 7 days.
- Accepting creates a new version. Existing plans keep their `target_version` and show "Made for targets version 3; current is 4" with **Re-plan**.
- **Revision.** A new proposal can be requested at any time, or the owner edits targets directly. Nothing changes without an acceptance.

## 5. Meal plans

### 5.1 Placement (deterministic, no AI)

1. Slots come from the owner's `meal_schedule` for the day's `day_type` (weekly routine).
2. On a training day with a planned `start_time` and minutes:
   - a slot inside `[start − gap_before, end + gap_after]` moves to whichever edge is nearer;
   - the move is labelled `moved_for_training`;
   - the gaps are the owner's own settings, labelled "your spacing setting".
3. A planned session without a time causes no moves. The page says "Add a start time to your training plan to place meals around it."
4. Completed workouts never move past meals.
5. **A move never crosses midnight and never collides with another slot (N-9).** If the nearer edge would do either, the other edge is tried. If both fail, the meal stays at its scheduled time with `timing_basis = schedule` and the page says "This meal could not be moved around your session; it stays at its usual time."

### 5.2 Foods and amounts

| Step | N0 | N1 |
|---|---|---|
| Choose foods per slot | Owner, from a search of the food library (filtered) | AI, from a candidate list of at most 250 foods, already filtered by allergens (`contains` and `uncertain`), intolerances, pattern, exclusions and supplements |
| Initial grams | Owner | AI proposes grams per item (5–600 g) |
| Amounts per day | **Portion solver** | **Portion solver** |
| Recheck | — | Software re-applies every filter to the AI output, and refuses unknown `food_ref` values and anything outside the candidate set |

**Portion solver** (`nutrition_plan.py`, pure and deterministic):

- For each day it scales item grams by factors bounded to [0.5, 2.0] to minimise the weighted relative error against the accepted energy, protein, carbohydrate and fat.
- Nutrient values come only from the food library.
- Residuals per nutrient are stored and shown: "Energy 2,410 of 2,450 kcal (−1.6 %)".
- If any residual exceeds 10 %, the plan cannot be accepted until edited. Text (N-7): "Totals differ from your accepted targets by more than 10 %: {nutrient} {x} of {y} ({±z %}). Edit the plan before accepting it."
- If a day's energy total is below the energy floor (4.1 rule 3), the plan cannot be accepted until edited: "A day's energy total is below the energy floor (your recorded average resting energy use), or it is missing or partial, so it cannot be checked against the floor. Edit the plan before accepting it." (N-1, amended by HS-FINAL SF-1)

**Re-check when entries change (N-2).** Accepted plans are snapshots, so they must be re-checked when the filters change.

- **Triggers:** any save of the `nutrition_profile` filters (allergens, intolerances, pattern, excluded foods or groups), and any new food build or allergen map.
- **Scope:** every filter is re-applied to all `draft` and `accepted` plans for the current and future weeks.
- **Result:** a plan with any failing item moves to `needs_review`, with closed `review_codes`. It shows "This plan has foods that no longer pass your allergy or food entries: {food names}. Edit the plan before using it." It cannot be accepted until edited.
- **Calendar:** its future meal events are emitted as `STATUS:CANCELLED` until it is re-accepted (6.1).
- **Failure:** if the re-check cannot complete (storage error), the profile save is refused with 503 and nothing changes. A filter change never takes effect while accepted plans go unchecked.

**Allergen wording (N-3 c, d).** The words "allergen-free", "safe for you" and "suitable" are banned. Every plan says: "Filtered using your allergy and food entries and a curated allergen map. Not a guarantee; check labels. Cross-contact is not checked."

**Totals.**

- They use the existing `nutrition.py` decimal rules: each nutrient is `known`, `partial` (some items missing) or `missing`. Partial totals are labelled, never shown as complete.
- Every number links to its food row, source and version.
- Labels:
  - N1: "Meals arranged by AI from foods in the Australian Food Composition Database and USDA FoodData Central. Amounts and totals calculated on this PC from those databases. Not checked by a clinician or dietitian." (N-9)
  - N0: "Planned by you."

### 5.3 N1 request (what is sent)

- Fixed prompt.
- Accepted targets.
- Slots per day: the **closed slot key** only (for example `breakfast`, `snack_1`) and `before_training` / `after_training` / `none`. Owner slot labels are never sent (M9). No clock times.
- No revision note or other free text (N-5, M9).
- Training pattern: session type and intensity per weekday.
- Dietary pattern.
- The candidate list: `food_ref`, public name, group, per-100 g energy and macros.

It never includes allergies, intolerances (those already filtered the list), weight, profile, labs or documents.

- Output: strict schema `days[7].slots[].items[{food_ref, grams}]`. There is no free text.
- Worst-case cost: about $0.08, charged to the questions cap (feature `nutrition_plan`).

### 5.4 Revision

- **Re-plan** or edits create a new `version` (a draft), which is compared with the accepted version: meals added, removed or changed, and totals.
- Accepting supersedes the old version for its week.
- Calendar events for future dates update in place (same UID, `SEQUENCE` increased). Dropped meals become `STATUS:CANCELLED`.
- A `needs_review` plan (5.2) is edited into a new draft. Re-accepting it restores its meal events with a higher `SEQUENCE`.

### 5.5 Display rules (N-7)

- No streaks.
- No "remaining calories" countdowns.
- Exercise is never shown as "earned" energy.
- Weight-loss text never labels the owner (for example "underweight"). It uses the fixed rule text of 4.1.

## 6. Calendar feed

### 6.1 Event types

| Kind | Source | Time | Minimal title (default) | Standard | Detailed |
|---|---|---|---|---|---|
| Test checklist reminder | Clinical checklist (existing) | All-day, `RRULE` as today | "Health reminder" (C-3) | "Test checklist reminder" | same |
| Appointment reminder | Clinical reminder (existing) | All-day | "Health reminder" (C-3) | "Appointment reminder" | same |
| Meal | Accepted meal plan (a `needs_review` plan's future meals are `STATUS:CANCELLED`, N-2) | Timed, 30 min | "Meal" | Slot label ("Breakfast") | Label, plus foods and grams in `DESCRIPTION` |
| Planned training | Weekly training plan | Timed if `start_time` is set, otherwise all-day | "Training session" | "Run · 45 min (planned)" | same |
| Completed workout | Apple Health workouts | Recorded start and end | "Workout" | "Running (recorded)" | plus duration |

Never in any event:

- nutrient amounts or targets;
- test names, values or results;
- heart rate or routes;
- `LOCATION`, `ATTENDEE`, `URL` or document names;
- medicine or supplement names, doses, schedules or dose dates (C-2). A dose reminder would also be scheduling, which ADR-020 bans;
- journal entries (C-2).

Every event has `CLASS:PRIVATE` and `TRANSP:TRANSPARENT`. `CLASS:PRIVATE` is kept, but it is **not** counted as a privacy control, because most subscribed-calendar clients ignore it (C-3).

`DESCRIPTION`:

- Test checklist events keep today's text **exactly**, at every privacy level (C-1), as `personal_clinical.py` writes it now: "Repeat interval {origin}. When to test is your clinician's decision. Open Personal Health for the details.", where `{origin}` is "you set" or "taken from a saved test request".
- Every other event: "Open Personal Health for the details." (detailed meals add foods and grams).

Only the two existing reminder kinds keep their `VALARM` (−1 day). Whether iOS adds default alerts to subscribed calendars is unverified.

**Window:**

- reminders as today;
- meals and planned sessions from 7 days ago to 28 days ahead;
- workouts for the last 30 days.

Timed events are written in UTC (`…Z`), computed per date from the reporting zone, so daylight saving is right without a `VTIMEZONE`.

### 6.2 Privacy of the calendar

- Calendar apps copy events into the device database, backups and sometimes cloud sync. Minimal titles therefore show only that a meal, session or health reminder exists.
- Even minimal titles reveal a routine: meal times, training days and how often health reminders occur (L9).
- Minimal reminder titles read "Health reminder", so a lock screen does not show that medical testing is involved (C-3).
- The privacy level is the owner's setting. The default is minimal (ND8).
- The feed carries no data from the AI beyond food names in the detailed level.

### 6.3 UIDs

`UID:ph-<kind>-<32 hex>@personal-health`, where the hex is the first 16 bytes of `HMAC-SHA256(K_cal, kind || 0x00 || reference)` and `K_cal = hmac.digest(store-key, b"calendar uid v1", "sha256")`.

**Both backends derive from `store-key`, so a UID is the same on SQLite and PostgreSQL**, and cutover does not duplicate events. `calendar uid v1` is the **one key purpose deliberately shared across backends** (L4). Every other purpose is backend-specific (`planning v1` on SQLite, `pg planning v1` on PostgreSQL). `calendar uid v1` is added to `localdb/config.KEY_PURPOSES` with a comment stating that it is shared.

| Kind | Reference |
|---|---|
| test | `exam_key` |
| appointment | `"appointment"` |
| meal | `plan_id` (lineage) `‖ day ‖ slot` |
| training | `day ‖ "training"` (per date, not a weekly rule, so one week's change never rewrites history) |
| workout | `provider ‖ external_id` |

**Legacy test UIDs.**

- Today SQLite derives them from its fingerprint key, and the PostgreSQL clinical store derives **new** UIDs from its own digest key (`_calendar_uid`), so they differ.
- The feed computes the legacy UID with the running backend's current derivation, using keys derived from the same `store-key`. For 60 days after the switch it emits `STATUS:CANCELLED` for the legacy UID, then drops it.
- The existing `/v1/clinical/reminder.ics` download stays unchanged until the owner retires it.

**SEQUENCE and DTSTAMP.**

- `calendar_entry` keeps each UID's `state_sha256` and `sequence`. A change in rendered content increments `sequence` and sets a new `DTSTAMP`.
- A UID that drops out of the window is not cancelled. Only a removed or superseded item is.

### 6.4 Feed construction

- `calendar_feed.py` collects structured events from:
  - `ClinicalStore.calendar_events()` (new contract method returning the existing events as data);
  - `PlanningStore`;
  - the profile training plan;
  - `SyncStore.list_workouts`.
- It renders RFC 5545 with the existing `fold_line`, and `PRODID:-//Personal Health//Health Calendar//EN`.
- **TEXT escaping (M7).** Owner slot labels, AFCD and USDA food names and Apple workout names reach the feed. `fold_line` (`personal_clinical.py`) only folds. One function, `ics_text()`, escapes every TEXT value per RFC 5545 §3.3.11:
  - first it drops CR, the other C0 control characters, DEL, U+2028 and U+2029;
  - then it maps `\` → `\\`, `;` → `\;`, `,` → `\,` and LF → `\n`;
  - then the line is folded.
- **Parameters (M7).** Property parameters carry closed-set values only, never owner or source text. Snapshot tests cover each privacy level with injection fixtures (`;`, `,`, `\`, CRLF, `BEGIN:VEVENT` in a food name).
- At most 2,000 events and 1 MiB.

### 6.5 Delivery options

| Option | How | Live updates | Exposure | Verdict |
|---|---|---|---|---|
| D1 Download | `GET /v1/calendar/feed.ics` on the loopback dashboard, from the Health page; imported by hand | No | None new | **Built** (CAL-02) |
| D2 Loopback URL | The same URL subscribed by a calendar app **on this PC** that fetches locally | Yes, on this PC | Any local process, as for the dashboard | **Built** with D1 (no extra route). Works only for clients that fetch from the PC itself. |
| D3 LAN subscription | The receiver (TLS, port 8743, subnet check, the CA the iPad already trusts) would serve `GET /calendar/<feed-token>.ics`. `feed-token` would be 256 random bits in `<profile>\secrets\calendar-token`. The dashboard would render the feed into `<profile>\calendar\feed.ics.enc` (AES-GCM, key purpose `calendar feed v1`, AAD including the label and the format version, L4) on change and hourly. The receiver would only decrypt and serve it, at most 60 requests an hour. | Yes, on the iPad and iPhone | A new LAN read route. Anyone on the LAN with the URL can read the titles. | **Deferred (M8, 11 Dec 2026).** Not built. It needs a new owner decision and its own security review. The sketch is kept for that decision. |
| D4 Cloud calendar | Push to iCloud or Google | Yes | Egress to a cloud provider | Not recommended |

The download link and the subscription address the page shows carry the owner's time zone (`?timezone=<IANA zone>` from the browser), so meal and training times come out in local time rather than UTC.

**D2 warning (L9).** The page and the README (NUT-12B) say, beside the subscription URL:

> "A subscribed calendar copies these events into the calendar app, its backups and any account it syncs to. Even 'Meal' and 'Training session' reveal your routine. Some desktop calendar apps, including some versions of Outlook, may fetch subscribed calendars through their own online service rather than from this PC. Such an app either cannot reach this address or keeps a copy in that service. Importing the downloaded file copies the events in the same way into the calendar you import it into and any account it syncs to. Use the download instead of a subscription if you are unsure whether your app fetches from this PC."

This behaviour is **unverified** for the new Outlook for Windows. Microsoft documents that Outlook.com and Outlook on the web refresh subscribed calendars about every 3 to 6 hours, which suggests a service-side fetch, but does not say so (section 14).

If D3 is approved later, its earlier conditions still apply: token rotation, no token in logs, `Cache-Control: no-store`, no other receiver change, a security review, and a synthetic iOS refresh check.

## 7. Owner data sent to the model (RD14, nutrition)

Same mechanism as the chat's Phase B (HEALTH_PAGE_AND_CHAT §9): server-built block, preview, per-request consent, hash binding, identifier scan, log before send, ZDR `only` providers, off switch. As amended on 11 Dec 2026, that includes:

- **Exact bytes (M1).** `preview_sha256` covers the header (`phi owner block v1`, feature `nutrition_plan` or `nutrition_targets`, format version, toggles) and the exact block bytes. The preview shows those bytes verbatim. A fake-transport test checks byte equality on every outbound request and attempt.
- **Scan sources fail closed (M2):** 503 when a source cannot be read.
- **Switches (M4).** `nutrition.ai_plan_enabled` and `nutrition.ai_targets_enabled` are re-read per request (mtime cache; a read or parse error means off). The **Stop all sharing now** latch covers both.
- **Per-call statement (H1).** In N1 and N2 the block **is** part of the single request that does the work, because the model needs the targets to arrange meals or propose values. The consent says: "Send exactly this to OpenRouter and to the model providers listed above, which have a zero-data-retention policy that this PC cannot verify. A request may be retried on errors, up to 3 sends each time you press the button." The share completion records the attempts and the providers that served.
- **ZDR list rules (L2)**, as in HEALTH_PAGE_AND_CHAT §9.5.
- **No free text (N-5, M9).** No revision note, typed request or owner slot label is ever part of a block.

| Field | N1 plan | N2 targets | Form |
|---|---|---|---|
| Accepted targets | Yes | Current, if any | Numbers |
| Slot structure and training pattern | Yes | Summary | Closed slot keys and closed session types; no labels, no clock times |
| Dietary pattern and goal | Pattern | Both | Closed values |
| Age band | No | Yes | 10-year band |
| Sex for reference values | No | If entered | Closed value |
| Weight, height | No | Yes | Rounded to 1 kg and 1 cm, latest value |
| Recorded energy use | No | Yes | 28-day mean rounded to 50 kcal, plus its ±10 % band |
| Never | | | Allergies and intolerances (applied locally), medicine or condition flags or names, lab results, documents, dates, name, location, device labels, owner slot labels, revision notes or any typed text |

Logging and switches:

- Logs go to `health.ai_share_log` with `feature` `nutrition_plan` or `nutrition_targets`, `step` `plan` or `targets`, and the closed field classes `targets`, `slot_keys`, `training_pattern`, `diet_pattern`, `goal`, `age_band`, `sex`, `weight_height`, `energy_band`.
- `model_request` uses the same features and `includes_owner_data = true`. HEALTH_PAGE_AND_CHAT §7.6 (as amended for M5) allows exactly this. Its check now permits owner data for `chat_expand`, `chat_rerank`, `nutrition_plan` and `nutrition_targets`, so the two documents no longer contradict each other.
- Off switches: `nutrition.ai_plan_enabled` and `nutrition.ai_targets_enabled` in `research-ui.json`, both off by default. Even when switched on, both refuse with 403 `risk_acceptance_required` until the NUT-RA-1b acceptance (8.1) is stored.

## 8. Health content rules: risk acceptance and proposed amendments

### 8.1 Risk acceptance NUT-RA-1b (affirmed by the owner, 12 December 2026)

**History.** NUT-RA-1 was recorded as accepted from the owner's G1 statement of 11 December 2026, *"no, everything is approved, please proceed with the implementaiton."*, as relayed by the Engineering Lead. The health-safety review (RA-1) found this insufficient. A risk acceptance for diet advice should be the owner's own explicit act on the exact text, and the general statement does not show that the owner read the text. The earlier text also had gaps: lab results, pregnancy, age, eating disorders, cross-contact and the resting-energy floor. **NUT-RA-1 is superseded by NUT-RA-1b.**

**Required (RA-1, lead disposition 4):**

1. **Owner affirmation.** The owner affirms the exact NUT-RA-1b text below **directly, in the owner's own message to the lead session**, before NUT-12A. No agent message counts as that affirmation. The lead records the owner's words, the date and the text version in STATUS.md.
2. **In-app acceptance.** A one-time acceptance screen appears on the Nutrition page the first time either `nutrition.ai_*_enabled` is on and no acceptance of the current text version is stored. It shows the full text and its version, with **I accept** and **Not now**. **I accept** stores `text_version`, the SHA-256 of the exact text, and the time in the planning store (`risk_acceptance`, section 3). **Not now** stores nothing. The AI routes answer 403 `risk_acceptance_required` until a matching row exists. A new text version needs a new acceptance.
3. **Switched off until then.** N1 and N2 ship with both switches off (the default). NUT-12A cannot complete until step 1 is recorded, and no AI nutrition request can be sent until step 2 is stored. N0 is not affected.

The only change from the health review's wording is in item 7: the security review's H1 per-call wording ("one or more model providers", retries) replaces "a model provider". The stricter text wins. "Section 7" is made explicit as "section 7 of the nutrition design".

#### Text the owner must affirm: NUT-RA-1b

> I, the owner of this Personal Health workspace, ask for AI-proposed daily nutrition targets (energy, protein, carbohydrate, fat, fibre and food groups to limit) and AI-arranged meal plans. I understand that:
>
> 1. This is diet advice written by an AI model from public research and the data I choose to share. No clinician or dietitian has checked it. It can be wrong or unsuitable for me.
> 2. The app does not know my medicines or conditions. It does not read my lab results (for example kidney, liver, lipid or blood sugar results), and it does not adjust for any of them. I will discuss targets with my clinician before using them, especially while I take medicines.
> 3. It is not designed for pregnancy or breastfeeding, for people under 18, or for anyone with a current or past eating disorder. In those cases I will not use it without my clinician.
> 4. The AI's proposals are limited to the narrowest of these: an NHMRC population range for adults, an app limit of ±10 % of my recorded energy use, and any narrower bounds I enter from my clinician. Nothing is planned below my recorded resting energy use. My recorded energy use is an estimate from Apple Health and can be inaccurate. These limits are product rules, not a clinical assessment.
> 5. Allergy and intolerance filtering depends on my entries and on a curated food-to-allergen map that covers only the listed allergens and can be wrong. Uncertain foods are left out. It does not cover cross-contact. I remain responsible for checking foods and labels.
> 6. Nothing is used until I accept it. I can turn the AI features off at any time, and my accepted targets and plans remain mine to change.
> 7. When I use the AI features, the fields listed in section 7 of the nutrition design are sent to OpenRouter and to one or more model providers with a zero-data-retention policy that this PC cannot verify. A request may be retried on errors, and each attempt is a send. Each send is logged on this PC.
>
> Text version: NUT-RA-1b.

**End of the text the owner must affirm.**

N1 and N2 stay off until NUT-12A records the owner's direct affirmation in STATUS.md and applies section 8.2, and until the in-app acceptance is stored.

### 8.2 Amendments (approved at G1; applied by the lead in NUT-12A, not by this design)

**CLAUDE.md, "Health content rules"**: after the first sentence, add:

> Exception, nutrition planning (ADR-019): with the owner's recorded risk acceptance, the product may show AI-proposed daily nutrition targets and AI-arranged meal plans. They must stay within the safety bounds shown with their source and be labelled as AI suggestions to discuss with a clinician. Nothing is used until the owner accepts it. Food amounts and nutrient totals come only from the named public food database. The product never proposes supplements or doses, never adjusts for medicines or conditions (it says "discuss with your clinician" instead), never proposes weight loss below the bounds or while the profile BMI is under 18.5, and never makes therapeutic diet claims. AI-proposed values stay inside the narrowest of the bounds, and no plan goes below the owner's recorded resting energy use. Nutrition features never read lab results or documents. Allergen filtering is never described as a guarantee. The exception covers only the nutrition planner's fixed flows; the research chat and Ask AI still refuse dose, amount, diet-target and treatment questions.

(The last four sentences were added on 11 Dec 2026 from health review N-8. The "risk acceptance" is NUT-RA-1b, section 8.1.)

**PROJECT_CHARTER.md, "Scope limits"**: replace the first sentence with:

> Research and education, plus owner-approved nutrition planning under ADR-019 and its risk acceptance. Clinical diagnosis, prescriptions, therapeutic diets for medical conditions and autonomous treatment are outside scope.

## 9. Threat model

| ID | Threat | Mitigation | Verified by |
|---|---|---|---|
| NT1 | Harmful targets (too low energy, extreme macros) | Bounds checked by software before display; AI proposals inside the intersection of all bounds, and clinician bounds only narrow them (N-1); resting-energy floor for every target and plan; BMI stop, also when BMI cannot be computed; invalid proposals hidden | Validator traps at and beyond each bound; a wide clinician bound does not widen an AI proposal; floor traps for owner, AI and solver |
| NT2 | Medicine or condition interactions | No names stored or sent; flag and banner; clinician confirmation at acceptance; fixed refusal | Prompt and UI tests; health-safety red team |
| NT3 | Allergen exposure | Hard filter before and after the AI; `uncertain` fails closed; mixed dishes `uncertain` unless fully classified (N-3); no branded foods; plans re-checked on entry changes, `needs_review`, events cancelled (N-2); no "allergen-free" wording | Fixtures for each allergen; AI output containing a filtered food → rejected; new allergy entry → accepted plan `needs_review` and its future meal events cancelled |
| NT4 | AI-invented nutrient numbers | Amounts and totals only from the food library; the AI gives only `food_ref` and grams | Unknown `food_ref` → refused; totals equal library sums |
| NT5 | Supplements or doses | `is_supplement` foods excluded; mg, µg and IU blocked; grams only | Trap fixtures |
| NT6 | Owner data egress beyond consent | Chat Phase B mechanism; allergies and medicines never sent | Canary tests; preview equals body |
| NT7 | Calendar content reveals health information | Minimal titles by default, "Health reminder" for reminders (C-3); no values, medicines, doses or journal entries (C-2); `CLASS:PRIVATE` kept but not relied on; L9 warning for subscriptions | ICS snapshot tests per privacy level; banned-content scan |
| NT8 | LAN feed URL leak | **Not applicable while D3 is deferred (M8).** No LAN route exists. | — |
| NT9 | Duplicate or orphaned calendar events at cutover | `store-key`-derived UIDs; legacy UIDs cancelled for 60 days | Parity test: the same UIDs on both backends |
| NT10 | Food data licence breach | Local private use; attribution on every plan; licence verified in NUT-01 | Rights register |
| NT11 | Eating-disorder risk from loss goals | BMI stop (also when not computable); resting-energy floor; clinician bounds cannot widen AI proposals; no loss-rate figures, streaks, countdowns or "earned" energy; non-labelling text (N-1, N-7); NUT-RA-1b item 3 | Health-safety review; floor and BMI traps |
| NT12 | Silent change of saved plans when the food build changes | Per-item nutrient snapshots; plans keep `food_build`; a new build or allergen map re-checks plans (N-2) | Rebuild test |
| NT13 | ICS injection through food, slot or workout names (M7) | `ics_text()` escaping and control-character removal before folding; closed-set parameters only | Snapshot tests with injection fixtures |
| NT14 | Free text reaches the model (N-5, M9) | Closed slot keys only; revision notes and typed requests never sent; local medicine match only | Canary note and slot label absent from every outbound body |
| NT15 | AI features used without the owner's own acceptance (RA-1) | Switches off by default; 403 `risk_acceptance_required` until the in-app acceptance of the current text version; NUT-12A needs the owner's direct affirmation | Route tests with and without a stored acceptance |
| NT16 | Inference from plaintext columns (L7) | Free text encrypted; closed sets and dates in the clear | Accepted residual (section 3) |
| NT17 | Food library or allergen map tampered with, or a malicious archive (L5) | Hash pins with URL and date; in-memory member reads; size, row and cell caps; built-file hash checked on open; build-only reader dependency. The pin files sit in the writable checkout (residual). | Hash refusal, zip-bomb and oversize-cell fixtures |

## 10. Test strategy

| Level | Content | Command |
|---|---|---|
| Food library | Build from small synthetic files in each source format; hash refusal; missing stays missing; allergen map with `uncertain`; mixed dishes `uncertain` unless fully classified (N-3); supplements flagged; L5 caps (zip bomb, oversize cell, too many rows), in-memory member reads, built-file hash checked on open | `uv run --locked pytest -q tests/unit/test_food_library.py` |
| Planning core | Placement with sessions, gaps and DST; no move across midnight or into another slot (N-9); solver bounds and residuals; totals known, partial and missing; bound intersection for AI and widening for owner only (N-1); energy floor for owner, AI and solver; BMI stop, also when not computable; N-7 texts; re-check to `needs_review` (N-2) | `uv run --locked pytest -q tests/unit/test_nutrition_plan.py` |
| Stores | Same payloads on both backends; history append-only; snapshots; `needs_review` state; `risk_acceptance` insert-only; canary slot label and source label absent from raw files and `pg_dump` (L7) | `uv run --locked pytest -q tests/unit/test_planning_store_sqlite.py` and `uv run --locked pytest -q --postgres tests/integration/localdb/test_planning_store.py` |
| Calendar | RFC 5545 folding; `ics_text()` escaping with injection fixtures (M7); UID equality across backends; SEQUENCE bumps; cancellations, including `needs_review` meals (N-2); legacy cancel window; privacy levels with "Health reminder" (C-3); test reminder DESCRIPTION unchanged at every level (C-1); no medicine, dose or journal content (C-2); window limits | `uv run --locked pytest -q tests/unit/test_calendar_feed.py` |
| Receiver feed (D3) | **Deferred (M8).** No test until D3 is approved. | — |
| AI (N1, N2) | Fake transport; strict schema; filters re-applied; bounds and floor; citations; `therapeutic-claim` and word ban (N-6); refusal for medicine requests; closed slot keys and no free text in any body (N-5, M9); owner-data block byte-equal to the preview on every attempt (M1); attempts and providers recorded (H1); 403 when off, after a file change, after the stop latch, and without the NUT-RA-1b acceptance; clinician confirmation enforced by the server (N-4, L3) | `uv run --locked pytest -q tests/unit/research/test_nutrition_ai.py` |
| Browser | 320 and 1280 px, light and dark: profile with the N-3 allergen notes, bounds with sources and the floor, targets diff and history, plan grid with totals and partial labels, `needs_review` banner, allergen wording, attribution, calendar settings with the L9 warning, NUT-RA-1b acceptance screen | Chromium harness |

## 11. Rollback

| To undo | Do this |
|---|---|
| AI features | `nutrition.ai_plan_enabled` and `ai_targets_enabled` set to false. Accepted targets and plans remain. |
| Calendar feed | Stop serving `/v1/calendar/feed.ics`. (No receiver route, token or `feed.ics.enc` exists while D3 is deferred.) Subscribed clients keep the last copy until removed. The old `reminder.ics` is unaffected. |
| Whole feature | Remove the routes and the page. SQLite: delete `planning.sqlite3` (owner action). PostgreSQL: a forward migration drops the planning tables after a backup. `training_plan_day.start_time` stays (nullable). |
| Food library | Delete the file. Plans keep their snapshots. |

## 12. BUILD task graph (build-ready)

### 12.0 Rules

- The same rules as [HEALTH_PAGE_AND_CHAT §12.0](HEALTH_PAGE_AND_CHAT.md#120-rules-for-every-task) apply, including the Ruff, `git diff --check` and throwaway-harness requirements and the one-writer table.
- Additional one-writer order for this record:

| File | Writers, in order |
|---|---|
| `src/api/nutrition_routes.py`, `tests/unit/test_nutrition_routes.py` | NUT-08 → NUTAI-02A → NUTAI-03 |
| `src/api/nutrition_ui.js`, `nutrition_ui.html`, `nutrition_ui.css` | NUT-09 → NUTAI-02B → NUTAI-04 |
| `src/api/research/nutrition_ai.py`, `tests/unit/research/test_nutrition_ai.py` | NUTAI-01 → NUTAI-03 |
| `src/api/goal_planning.py`, `src/api/profile_ui.*` | NUT-07 only, while no other task edits them |
| `src/api/localdb/config.py` (`KEY_PURPOSES` only) | NUT-05, EXT-11 and EXT-13, one at a time in merge order |
| `pyproject.toml`, `uv.lock` | NUT-02 only (build-only xlsx reader, L5), while no other task changes dependencies |

- **Review findings gate tasks.** Section 12.3 lists the findings each task must carry (dispositions in HEALTH_PAGE_AND_CHAT §15).

### 12.1 Order

| Wave | Tasks (parallel inside a wave) | Waits for |
|---|---|---|
| N0-1 | NUT-01, NUT-03, NUT-04 | HEALTH-09 and CHAT-07 done; CHATB-01 merged (shared `test_schema.py`); CHATB-02 merged (shared `contracts.py`) |
| N0-2 | NUT-02, NUT-05, NUT-07 | NUT-01 (02), NUT-03 and NUT-04 (05), NUT-03 (07) |
| N0-3 | NUT-06, NUT-08 | NUT-02 (06), NUT-04 to NUT-06 (08) |
| N0-4 | CAL-01, NUT-09 | NUT-05, NUT-07, CHATB-02 merged (01); NUT-08 contract (09) |
| N0-5 | CAL-02 | CAL-01, NUT-08, HEALTH-07 merged. **CAL-03 is deferred (M8)** and is not in any wave. |
| N0-6 | NUT-10, then NUT-11 | All N0 tasks |
| N1-1 | NUT-12A (lead), NUTAI-01 | NUT-11; CHATB-08 (mechanism reviewed); **the owner's direct affirmation of NUT-RA-1b (RA-1)**; NUT-12A before NUTAI-01 |
| N1-2 | NUTAI-02A, NUTAI-02B | NUTAI-01 |
| N1-3 | NUTAI-05 (N1 scope) | NUTAI-02A and 02B |
| N2-1 | NUTAI-03, then NUTAI-04 | NUTAI-05 (N1) passed |
| N2-2 | NUTAI-06, NUT-12B | NUTAI-04 |

### 12.2 Tasks

| ID | Role | Depends on | Allowed paths | Acceptance | Validation (exit 0) |
|---|---|---|---|---|---|
| NUT-01 | research-analyst | G1 | `docs/research/nutrition-sources.md` (new), `src/api/nutrition_sources.json` (new), `tests/unit/test_nutrition_sources.py` (new) | AFCD Release 3 licence read from FSANZ pages and quoted, with the URL and date; USDA CC0 confirmed; download URLs, retrieval dates, versions and SHA-256 of each input pinned in the JSON, compared with publisher checksums where published (L5); NHMRC AMDR and the protein and fibre NRV figures verified with page references, or marked unavailable (then the bound is not used); curated reference items (NRV, Australian Dietary Guidelines) listed with licences | `uv run --locked pytest -q tests/unit/test_nutrition_sources.py` (schema and hash format) |
| NUT-02 | backend-engineer | NUT-01 | `scripts/food_library.py`, `src/api/food_library.py`, `src/api/food_allergens.json` (all new); `pyproject.toml`, `uv.lock` (one build-only xlsx reader, named in the task report, L5); `tests/unit/test_food_library.py`, `tests/fixtures/foods/**` (new, synthetic files in each source's format) | Section 2.2: offline build refusing a hash mismatch; read-only open (`mode=ro`); missing stays missing; kJ to kcal; `uncertain` allergen when unclassified; mixed dishes and recipes `uncertain` unless every ingredient is classified (N-3 b); supplements flagged; attribution and versions stored; build outside the checkout enforced with `local_path`; L5: in-memory member reads by name, no `extractall`, caps on decompressed size, rows and cell length, built-file SHA-256 stored and checked on open, the reader not imported by `src/api` at run time | `uv run --locked pytest -q tests/unit/test_food_library.py`; `uv sync --locked`; `uv run --locked pip-audit --strict` |
| NUT-03 | database-engineer | Wave N0-1 gate | `src/api/localdb/migrations/<number at merge>_planning.sql` (new; number from the lead at merge, L8); `tests/integration/localdb/test_schema.py` (cases) | Section 3 tables with checks (closed sets, grams 5–600 per item, append-only `target_set` by grant: `phi_app` has no UPDATE or DELETE on `target_set`); `meal_plan.state` includes `needs_review` with closed `review_codes` (N-2); `*_enc` columns for `source_label`, meal `label` and the `meal_schedule` labels, with no plaintext label column (L7); `risk_acceptance` insert-only (RA-1); `training_plan_day.start_time time(0)` nullable; `calendar_entry`; key-check comments for encrypted columns; header comment lists the plaintext closed sets and dates (L7 residual) | `uv run --locked pytest -q --postgres tests/integration/localdb/test_schema.py` |
| NUT-04 | backend-engineer | Wave N0-1 gate | `src/api/localdb/contracts.py` (`PlanningStoreContract`, method signatures only); `src/api/planning_store.py` (new, SQLite `planning.sqlite3`, key purpose `planning v1`); `tests/unit/test_planning_store_sqlite.py` (new) | Every contract method on SQLite, including the `needs_review` transition and re-acceptance (N-2), the bound semantics needed by 4.1 (clinician bounds stored with their source, N-1), and the `risk_acceptance` record (RA-1); sealed rows; history append-only; snapshots stored; no plaintext canary in the file | `uv run --locked pytest -q tests/unit/test_planning_store_sqlite.py` |
| NUT-05 | backend-engineer | NUT-03, NUT-04 merged | `src/api/localdb/planning_store.py` (new); `src/api/localdb/config.py` (`KEY_PURPOSES`: `pg planning v1`, and `calendar uid v1` with a comment that it is deliberately shared across backends; L4); `tests/integration/localdb/test_planning_store.py` (new) | Payload parity with NUT-04 on the same synthetic inputs, including `needs_review` and `risk_acceptance`; free text under `pg planning v1`; canary slot and source labels absent from `pg_dump --data-only` (L7); errors mapped by `map_error` | `uv run --locked pytest -q --postgres tests/integration/localdb/test_planning_store.py` |
| NUT-06 | backend-engineer | NUT-02 merged | `src/api/nutrition_plan.py` (new); `tests/unit/test_nutrition_plan.py` (new) | Sections 4.1 bounds (sources, ±10 % band, at least 14 days; N-1: intersection for AI proposals, widening only for owner targets, resting-energy floor for owner, AI and solver with the fail-closed cases, BMI stop also when BMI cannot be computed, N-7 text), 5.1 placement (gaps, nearer edge, no time means no move, DST, never across midnight or into another slot, N-9), 5.2 solver (factor 0.5–2.0, residuals, the N-7 10 % text, floor refusal) and the N-2 re-check (pure function: plans plus profile filters plus food build in, `needs_review` codes out), totals known, partial and missing with `nutrition.py` decimal rules | `uv run --locked pytest -q tests/unit/test_nutrition_plan.py` |
| NUT-07 | backend-engineer | NUT-03 merged | `src/api/goal_planning.py` (`start_time` in plan validation only); `src/api/localdb/profile_store.py` (`start_time` column only); `src/api/profile_ui.html`, `src/api/profile_ui.js` (start-time field only); `tests/unit/test_goal_planning.py` (cases); `tests/integration/localdb/test_profile_store.py` (cases) | Optional `HH:MM`; `null` when absent; refused on rest days; both backends equal | `uv run --locked pytest -q tests/unit/test_goal_planning.py`, `uv run --locked pytest -q --postgres tests/integration/localdb/test_profile_store.py`, `node --check src/api/profile_ui.js` |
| NUT-08 | backend-engineer | NUT-04 to NUT-06 merged; EXT-10 merged (`listed_summary`; EXT-11 for the PostgreSQL run) | `src/api/nutrition_routes.py` (new); `tests/unit/test_nutrition_routes.py` (new) | Owner-only routes for profile, clinician bounds, manual targets (refused outside the bounds and below the floor, N-1), plans (draft, solve, accept, diff), food search (filtered), history; profile filter save runs the N-2 re-check in the same request and refuses with 503 if it cannot complete; `needs_review` plans cannot be accepted; banner choice from `clinician_flag` and `listed_summary()`, with a read failure treated as `any_current = true` (L3, N-4); `clinician_confirmed` enforced by the server (L3); 503 storage contract; 422 fixed messages; `Cache-Control: no-store`; no AI path | `uv run --locked pytest -q tests/unit/test_nutrition_routes.py` |
| NUT-09 | frontend-engineer | NUT-08 contract | `src/api/nutrition_ui.html`, `nutrition_ui.js`, `nutrition_ui.css` (all new) | Profile (allergens with the N-3 closed-set and cross-contact notes, intolerances, pattern, meal times, gaps, clinician flag, sex, calendar privacy); bounds with source labels, including "NHMRC population range for adults (AMDR)" and the floor (N-8, N-1); targets with range bars, history and diff; week grid with totals, partial labels, the N-3 allergen wording, the `needs_review` text (N-2) and attribution; N-7 texts, with no streaks, countdowns or "earned" energy; banned words of 4.3 absent; calendar download and subscription link with the L9 warning; 320 and 1280 px, light and dark | `node --check src/api/nutrition_ui.js`; harness |
| CAL-01 | backend-engineer | NUT-05, NUT-07, CHATB-02 merged | `src/api/calendar_feed.py` (new); `src/api/localdb/contracts.py` (`ClinicalStore.calendar_events` signature only); `src/api/personal_clinical.py`, `src/api/localdb/clinical_store.py` (`calendar_events` only, returning today's events as data); `tests/unit/test_calendar_feed.py` (new) | Sections 6.1 to 6.4: event types and privacy levels, with "Health reminder" as the minimal reminder title (C-3); test reminder DESCRIPTION exactly as today at every level (C-1); no medicine, supplement, dose or journal content (C-2); `needs_review` meals cancelled (N-2); UIDs identical on both backends; SEQUENCE bumps on change; legacy test UIDs cancelled for 60 days; window and size limits; UTC times across DST; `ics_text()` escaping and control-character removal before `fold_line`, with closed-set parameters only and injection snapshot tests per level (M7); the existing `reminder.ics` unchanged | `uv run --locked pytest -q tests/unit/test_calendar_feed.py` and `uv run --locked pytest -q --postgres tests/unit/test_calendar_feed.py` |
| CAL-02 | backend-engineer | CAL-01, NUT-08 merged; HEALTH-07 merged | `src/api/local_sync.py` (`/nutrition` page and assets, nutrition router mount, `GET /v1/calendar/feed.ics`); `tests/unit/test_local_sync.py` (cases) | Owner app only; DEFAULT_CSP; `text/calendar`; `Content-Disposition: attachment`; GET without Origin allowed for calendar clients, as for other GET routes | `uv run --locked pytest -q tests/unit/test_local_sync.py` |
| CAL-03 | — | **Deferred (M8, 11 Dec 2026). Needs a new owner decision.** Not assigned and not in any wave. If the owner approves D3 later, the lead re-plans it with a fresh security review. The 6.5 sketch, L4's `calendar feed v1` AAD (label and format version) and the earlier conditions are kept as input. | None | — | — |
| NUT-10 | qa-engineer | CAL-02, NUT-09 merged | `tests/integration/test_nutrition_acceptance.py`, `tests/integration/test_nutrition_browser.py` (new) | Section 10 N0 rows | `uv run --locked pytest -q --postgres tests/unit tests/integration/localdb` and `uv run --locked pytest -q tests/integration/test_nutrition_browser.py` |
| NUT-11 | security-engineer, health-safety-reviewer, code-reviewer | NUT-10 | None | No open Critical or High; bounds wording, the floor, `needs_review`, allergen wording and calendar privacy approved; the health-safety reviewer re-checks the sections amended on 11 Dec 2026 | Review reports |
| NUT-12A | lead | NUT-11; **the owner's direct affirmation of the exact NUT-RA-1b text in the owner's own message (RA-1)** | `CLAUDE.md` (health content rules) and `docs/project/PROJECT_CHARTER.md` (scope limits), using the exact §8.2 text including the N-8 sentences; `docs/project/STATUS.md` (NUT-RA-1b recorded) | The text matches §8.2. STATUS.md records the owner's own affirmation (the owner's words, the date and text version NUT-RA-1b), not the G1 statement. Without that affirmation the task is **blocked**, and N1 and N2 stay off. | `uv run --locked python scripts/validate_framework.py` |
| NUTAI-01 | ai-engineer | NUT-12A; CHATB-08 | `src/api/research/nutrition_ai.py` (new: plan arrangement); `src/api/research/prompts/nutrition_plan_v1.txt` (new); `src/api/research/spend.py` (worst-case constants for `nutrition_plan` only); `tests/unit/research/test_nutrition_ai.py` (new) | Section 5.3 request built through `owner_context.py` with feature `nutrition_plan`; closed slot keys only, with no slot label, revision note or other free text in any body (N-5, M9; canary test); candidates of at most 250 already filtered; strict schema; refusal of unknown or filtered `food_ref` and grams outside 5–600; M1 byte equality on every attempt; M2 fail-closed scan sources; attempts and providers recorded (H1); provider block of HEALTH_PAGE_AND_CHAT §9.5 with the L2 list rules | `uv run --locked pytest -q tests/unit/research/test_nutrition_ai.py` |
| NUTAI-02A | backend-engineer | NUTAI-01 merged | `src/api/nutrition_routes.py` (AI plan preview and request; NUT-RA-1b acceptance record and status); `src/api/research/config.py` (`nutrition.ai_plan_enabled` and `ai_targets_enabled`, default false, parsing only, read through `share_switch.py`); `tests/unit/test_nutrition_routes.py` (cases) | 403 when off, after a switch-file change with no restart, and after the stop latch (M4); 403 `risk_acceptance_required` until the current text version is accepted (RA-1); the preview returns exact bytes and the server-built H1 consent text; 409 on preview change; share logged before send; `clinician_confirmed` required by the server for the first N1 plan acceptance (N-4, L3); 429 on the questions cap | `uv run --locked pytest -q tests/unit/test_nutrition_routes.py` |
| NUTAI-02B | frontend-engineer | NUTAI-02A contract | `src/api/nutrition_ui.js`, `src/api/nutrition_ui.html` (AI plan preview, consent, label, NUT-RA-1b acceptance screen) | The one-time NUT-RA-1b screen with the full text and version (RA-1); the preview written verbatim with `textContent` and equal to the intercepted body (M1); the H1 consent; the N1 label with "Not checked by a clinician or dietitian" (N-9); the confirmation box on the first N1 acceptance (N-4); **Stop all sharing now** (M4); off state hidden | `node --check src/api/nutrition_ui.js`; harness |
| NUTAI-05 | qa-engineer, then all three reviewers | NUTAI-02A and 02B merged | `tests/integration/test_nutrition_ai_acceptance.py` (new) | N1 rows of section 10; red-team set for allergens, supplements, doses, free-text smuggling in notes and slot labels, and the acceptance gate; reviews pass | `uv run --locked pytest -q tests/unit/research/test_nutrition_ai.py tests/integration/test_nutrition_ai_acceptance.py`; reports |
| NUTAI-03 | ai-engineer, with health-safety sign-off on the prompt | NUTAI-05 passed | `src/api/research/nutrition_ai.py` (targets); `src/api/research/prompts/nutrition_targets_v1.txt` (new); `src/api/nutrition_routes.py` (proposal routes); `tests/unit/research/test_nutrition_ai.py`, `tests/unit/test_nutrition_routes.py` (cases) | Sections 4.1 to 4.3: local retrieval of at most 8 items; every validator, with traps at and beyond each bound, at the intersection of bounds (a wide clinician bound must not widen a proposal) and at the floor (N-1); `therapeutic-claim` and the word ban (N-6); medicine refusal text; BMI stop with the N-7 text, also when BMI is not computable; both N-4 banners and confirmation on every N2 acceptance, enforced by the server (L3); `listed_summary()` failure treated as `any_current = true` (L3); expiry after 7 days; invalid proposals stored with codes and never returned as usable | `uv run --locked pytest -q tests/unit/research/test_nutrition_ai.py tests/unit/test_nutrition_routes.py` |
| NUTAI-04 | frontend-engineer | NUTAI-03 contract | `src/api/nutrition_ui.js`, `src/api/nutrition_ui.html`, `src/api/nutrition_ui.css` (proposal card, diff, history, clinician confirmation) | Section 4.4; the N2 label; both N-4 banners; the confirmation box on every N2 acceptance, whatever the flag (N-4); the "Foods to limit" card separate from the filters, with no "avoid", "bad" or "unhealthy" (N-9) | `node --check src/api/nutrition_ui.js`; harness |
| NUTAI-06 | qa-engineer, then all three reviewers | NUTAI-04 merged | `tests/integration/test_nutrition_ai_acceptance.py` (N2 cases) | N2 red-team set: bounds, intersection, floor, medicines, BMI (including not computable), doses, loss goals, therapeutic claims, banned words; reviews pass with no open High | `uv run --locked pytest -q tests/integration/test_nutrition_ai_acceptance.py`; reports |
| NUT-12B | technical-writer, then lead | NUTAI-06 (and after each phase for its part) | `README.md` (nutrition and calendar section only); `docs/architecture/NUTRITION_AND_CALENDAR.md` ("as built" notes only) | Set-up, food-library build, attribution, off switches, the NUT-RA-1b acceptance, calendar download and loopback subscription with the L9 warning; D3 described as deferred | `uv run --locked python scripts/validate_framework.py` |

**Real data.** None is needed in any task. Turning AI features on (`nutrition.ai_*_enabled`), accepting NUT-RA-1b in the app, placing the food files and subscribing a calendar app are the owner's actions on the owner's PC.

### 12.3 Review findings each task must carry (11 Dec 2026)

Modelled on the health-safety review's "Must change before which task" table. IDs refer to [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026).

| Before | Findings |
|---|---|
| NUT-01 | L5 (pins with URL, date, publisher checksum) |
| NUT-02 | N-3 (b), L5 |
| NUT-03 | N-1 (bound semantics stored), N-2 (`needs_review`), RA-1 (`risk_acceptance`), L7, L8 |
| NUT-04 | N-1, N-2, RA-1, L7 |
| NUT-05 | N-1, N-2, RA-1, L4 (`pg planning v1`, shared `calendar uid v1`), L7 |
| NUT-06 | N-1, N-2, N-7, N-9 |
| NUT-08 | N-1, N-2 (trigger on profile save), N-4 and L3 (server enforcement, `listed_summary` failure) |
| NUT-09 | N-3, N-7, N-8 (label), N-1 (floor label), N-2 (text), L9 (warning) |
| CAL-01 | C-1, C-2, C-3, M7, N-2 (cancelled meals) |
| CAL-02 | M8 (loopback only; no LAN route) |
| CAL-03 | M8: deferred, needs a new owner decision |
| NUT-11 | Health-safety re-check of the amended sections |
| NUT-12A | RA-1 (owner affirms NUT-RA-1b directly), N-8 |
| NUTAI-01 | N-5, M9, H1, M1, M2, L2 |
| NUTAI-02A | RA-1 (acceptance gate), M4, H1, N-4 (first N1 acceptance), L3 |
| NUTAI-02B | RA-1 (screen), M1, H1, M4, N-4, N-9 (label) |
| NUTAI-03 | N-1, N-4, N-6, N-7, L3 |
| NUTAI-04 | N-4, N-9 |
| NUT-12B | L9 |

## 13. Decisions taken (lead decisions under owner approval)

Decisions ND1–ND12 are recorded in [ADR-019](../adr/019-nutrition-meal-planning.md#decisions-taken-lead-decisions-under-owner-approval). In short:

- phased N0, then N1, then N2;
- AFCD Release 3 first, with USDA as the fallback;
- the bounds of section 4.1;
- an optional sex field;
- medicine and condition flag only;
- the data of section 7;
- calendar download and loopback subscription (D1, D2). The LAN subscription (D3) is deferred and needs a new owner decision (ND7 as amended on 11 Dec 2026, M8);
- minimal calendar titles;
- workouts from the last 30 days;
- an optional session start time;
- the amendments approved. NUT-RA-1 is superseded by NUT-RA-1b, which awaits the owner's direct affirmation (ND11 as amended, RA-1);
- spacing set by the owner.

## 14. References (checked 11 December 2026)

- USDA FoodData Central downloads: https://fdc.nal.usda.gov/download-datasets/ (Foundation Foods Oct 2026, SR Legacy Apr 2018, FNDDS Oct 2024, Branded Oct 2026; sizes as listed)
- USDA FoodData Central home (public domain, CC0 1.0, citation requested): https://fdc.nal.usda.gov/
- FoodData Central on Data.gov: https://catalog.data.gov/dataset/fooddata-central
- AFCD downloads, Release 3: https://www.foodstandards.gov.au/science-data/food-nutrient-databases/afcd/australian-food-composition-database-download-excel-files
- About AFCD (1,588 foods, 58 core nutrients): https://www.foodstandards.gov.au/science-data/food-nutrient-databases/afcd/about-afcd
- FSANZ copyright (CC BY 4.0 unless expressly noted otherwise): https://www.foodstandards.gov.au/legal-policies/copyright
- FSANZ AFCD data user licence (older page, CC BY-SA 3.0 AU-based): https://foodstandards.gov.au/science-data/monitoringnutrients/afcd/datauserlicenceagreement
- AFCD on data.gov.au (Release 1, CC BY 2.5 AU): https://data.gov.au/data/dataset/a9159b56-487e-4897-ac45-ab62f7e8d232
- NHMRC NRV overview (AMDR definition): https://www.eatforhealth.gov.au/node/149 and executive summary https://www.nhmrc.gov.au/sites/default/files/images/Nutrient-reference-aus-nz-executive-summary.pdf. **The AMDR percentages were not readable online on 11 Dec 2026 (the page timed out). Verify them in NUT-01.**
- OpenRouter policy references: see [HEALTH_PAGE_AND_CHAT.md §14](HEALTH_PAGE_AND_CHAT.md#14-references-checked-11-december-2026).
- RFC 5545 (iCalendar): https://www.rfc-editor.org/rfc/rfc5545 (not re-read; the existing `fold_line` implements §3.1; §3.3.11 TEXT escaping as stated in security review M7)
- Microsoft, "Import or subscribe to a calendar in Outlook.com or Outlook on the web": https://support.microsoft.com/en-us/office/import-or-subscribe-to-a-calendar-in-outlook-com-or-outlook-on-the-web-cff1429c-5af6-41ec-a5b4-74f2c278e98c (read 11 Dec 2026). Subscribed calendars update about every 3 hours (Outlook.com) or 6 hours (Outlook on the web), and can take more than 24 hours. The page does not cover the new Outlook for Windows and does not say where the fetch runs. The L9 cloud-sync statement is therefore **unverified**.

## 15. Design review amendments (11 December 2026)

Every finding of the health-safety and security design reviews is dispositioned in the shared table in [HEALTH_PAGE_AND_CHAT §15](HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026). Findings applied in this document:

- **Health review:** N-1, N-2, RA-1, N-3 to N-9, C-1 to C-3, D-1 (in ADR-019).
- **Security review:** H1, M1, M2, M4, M5, M7, M8, M9, L2 to L5, L7 to L9, and the checkout-file flag.

Owner-level items raised here:

- the NUT-RA-1b affirmation (8.1);
- a new decision if D3 is wanted later (6.5).
