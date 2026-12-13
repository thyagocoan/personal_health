# ADR-019 · Nutrition targets, meal plans and the health calendar

**Status** Accepted by the owner on 11 December 2026 (G1), as relayed by the Engineering Lead: *"no, everything is approved, please proceed with the implementaiton."* According to the lead, this approval covers the AI-proposed nutrition targets and accepts their risk. **Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01). See [Amendment](#amendment-11-december-2026). NUT-RA-1 is superseded by **NUT-RA-1b**, which awaits the owner's own direct affirmation. N1 and N2 stay switched off until then. The LAN calendar subscription (D3) is deferred. Dispositions are in [HEALTH_PAGE_AND_CHAT §15](../architecture/HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026).

Design detail: [Nutrition and calendar](../architecture/NUTRITION_AND_CALENDAR.md). Builds on [ADR-018](018-health-page-and-research-chat.md). Base revision `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

On 11 December 2026 the owner asked for:

- meal plans designed by the chatbot from the research documents;
- meals, planned training, workouts and test reminders in the same calendar.

The owner chose:

- **Targets:** "AI proposes, I approve" (energy, protein, carbohydrate, fat, foods to avoid).
- **Meal placement:** meals placed around training days and times.
- **Food data:** from a public nutrient database stored locally.

AI-proposed targets and meal plans are diet advice. The project's health content rules and charter exclude that today, so they must be amended with the owner's written risk acceptance.

## Decision

1. **Three phases.**
   - **N0, no AI:** food library, nutrition profile, safety bounds, owner-entered targets, owner-built plans and the calendar feed.
   - **N1:** the AI arranges meals.
   - **N2:** the AI proposes targets.

   Each phase is gated by the reviews of the previous one. N1 and N2 also need the CLAUDE.md and charter amendments (NUTRITION_AND_CALENDAR §8.2), applied by the lead (NUT-12A). The risk acceptance is recorded below.
2. **Food data.**
   - AFCD Release 3 (FSANZ) is primary. USDA FoodData Central Foundation and SR Legacy (CC0) are the fallback. No branded foods.
   - The data is built offline from hash-pinned downloads into a read-only local file.
   - Every number in a plan comes from this library and keeps its source and version. The AI supplies only food IDs and grams.
3. **Safety bounds**, checked by software before anything is shown:
   - Macronutrient ranges from NHMRC (the "NHMRC population range for adults (AMDR)", to verify).
   - An app energy limit of ±10 % of the recorded 28-day average energy use.
   - Clinician bounds that the owner enters. For AI proposals they can only **narrow** the bounds: a proposal must lie inside the intersection of all bounds. Owner-entered targets may use wider clinician bounds (amended, N-1).
   - A hard energy floor for every target and plan: the owner's recorded 28-day mean resting energy. Nothing lifts it (amended, N-1).
   - No weight-loss proposals while BMI is under 18.5 or cannot be computed.
   - Each bound is shown with its source.
4. **Medicines and conditions.**
   - Never stored in nutrition tables or sent (wording amended after ADR-020, D-1).
   - A yes or no flag, or a current listed medicine, selects the stronger of two "discuss with your clinician" banners. Clinician confirmation is required on every N2 acceptance and on the first N1 plan acceptance, enforced by the server (amended, N-4).
   - The AI never adjusts for them.
5. **Allergies, intolerances, pattern and exclusions** are hard filters applied before and after the AI. Uncertain allergen status fails closed. Supplements are never offered, and no dose units appear. When these entries or the food data change, draft and accepted plans for current and future weeks are re-checked. A failing plan becomes `needs_review`, and its future meal events are cancelled (amended, N-2).
6. **Approval.**
   - Proposals are labelled "AI-proposed targets … Not checked by a clinician. Discuss them with your clinician before use."
   - Proposals are accepted, edited or rejected through a diff view.
   - Target sets and plan versions are append-only history. Nothing is used until accepted.
7. **Placement and amounts.**
   - Meals are placed deterministically from the owner's meal times and spacing settings, around planned session times. This adds an optional `start_time` to the weekly training plan.
   - A deterministic portion solver sets the amounts against the accepted targets and shows the residuals.
8. **Owner data to the model.**
   - Uses the ADR-018 Phase B mechanism: preview, consent, hash binding, identifier scan, log before send, ZDR providers only.
   - N1 sends targets, closed slot keys, training pattern and dietary pattern. No slot labels, revision notes or other free text are ever sent (amended, N-5 and M9).
   - N2 sends, in addition, the age band, sex if entered, rounded weight and height, the recorded energy band and the goal.
   - Allergies, medicines, labs and documents are never sent.
9. **Calendar.**
   - One RFC 5545 feed for test and appointment reminders, meals, planned sessions and completed workouts.
   - Minimal generic titles by default ("Health reminder" for reminders), with no values, targets, medicines, doses or journal entries. All text is escaped per RFC 5545 (amended: C-2, C-3, M7).
   - UIDs are derived from `store-key`, so they are the same on both backends. Legacy test-reminder UIDs are cancelled for 60 days.
   - Delivery: a loopback download (D1) and a loopback subscription for calendar apps on this PC (D2), with a warning that subscribed calendars copy and may cloud-sync the events. The LAN subscription through the receiver (D3) is **deferred** after security review M8 and needs a new owner decision (amended).
10. **Stores.** A new `PlanningStore` contract with SQLite (`planning.sqlite3`, encrypted rows) and PostgreSQL (migration `planning`, number assigned at merge) implementations, plus `ClinicalStore.calendar_events()`. Free-text columns are encrypted. Closed sets and dates stay in the clear as a recorded residual (amended, L7 and L8).

## Amendment (11 December 2026)

The health-safety and security design reviews were dispositioned by the lead (DESIGN-REV-01). Detail is in NUTRITION_AND_CALENDAR, in the sections named.

| Finding | Change |
|---|---|
| N-1 | Clinician bounds only narrow AI proposals; a resting-energy floor for every target and plan; no `lose` proposal when BMI cannot be computed (4.1) |
| N-2 | Plans re-checked on filter or food-data changes; new state `needs_review`; future meal events cancelled (5.2, 6.1) |
| RA-1 | NUT-RA-1b replaces NUT-RA-1. The owner affirms it directly before NUT-12A, and accepts it once in the app. N1 and N2 ship off until both happen (8.1). |
| N-3 to N-9, C-1 to C-3, D-1 | Allergen coverage and wording; banners and confirmation for every N2 acceptance; free text never sent; `therapeutic-claim` validator and word ban; non-labelling texts and no streaks or countdowns; the §8.2 scope fence; calendar description and exclusions; "Health reminder" (2.2, 4.1–4.4, 5.1–5.5, 6.1, 8.2) |
| H1, M1, M2, M4, M5, M9, L2, L3 | Per-call consent statement and records; exact-byte preview; fail-closed scan sources; switches re-read per request and a stop-all latch; owner-data ledger check aligned with ADR-018; closed slot keys only; ZDR list rules; server-enforced confirmation (7, 4.2) |
| M7 | `ics_text()` escaping per RFC 5545 §3.3.11 (6.4) |
| M8 | D3 deferred. CAL-03 is out of the build graph (6.5, 12). |
| L4, L5, L7, L8, L9 | `pg planning v1`; `calendar uid v1` shared by design; food-library supply-chain rules; free text encrypted; named migration; D2 privacy warning (2.2, 3, 6.2, 6.3, 6.5) |

## Amends

| Record | Change |
|---|---|
| CLAUDE.md health content rules and [charter](../project/PROJECT_CHARTER.md) scope | Exception for owner-approved nutrition planning. The text is in NUTRITION_AND_CALENDAR §8.2, amended on 11 Dec 2026 with the N-8 scope fence. It is applied by the lead in NUT-12A before NUTAI-01, only after the owner's direct affirmation of NUT-RA-1b. |
| [ADR-016](016-research-layer.md) | RD14 resolved for the nutrition features only (decision 8). New model features `nutrition_plan` and `nutrition_targets` share the questions cap of ADR-018. |
| [ADR-002](002-local-first-privacy.md) | Consented egress of the fields in decision 8. (The D3 LAN read route is deferred and amends nothing now.) |
| [ADR-005](005-medical-ai-safety.md) | Hosted AI may propose diet targets within software-enforced bounds, labelled, and only with owner acceptance |
| [ADR-012](012-local-personal-records.md) | None while D3 is deferred. The receiver is unchanged. |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Adds migration `planning` (numbered at merge), the `PlanningStore` contract, `calendar_events`, and key purposes `planning v1` (SQLite), `pg planning v1` (PostgreSQL) and `calendar uid v1` (deliberately shared across backends). `calendar feed v1` is deferred with D3. |
| [ADR-018](018-health-page-and-research-chat.md) | Reuses the Phase B mechanism and share log for nutrition |

## Alternatives

| Alternative | Why not |
|---|---|
| Keep the current rule: no AI targets, owner-entered only | Safest, and it is phase N0. The owner asked for AI proposals. |
| AI writes plans with its own nutrient numbers | The numbers could not be traced. The owner required named-source numbers. |
| USDA only | CC0 and broad, but US foods and preparations |
| Open Food Facts | Uneven quality and allergen data; ODbL share-alike |
| Fixed population energy formulas (for example Mifflin-St Jeor) as the bound | The app would be computing a clinical estimate. The recorded-use band plus clinician bounds is more transparent. |
| Detailed calendar titles by default | Calendar data spreads to device backups and sync |
| Push the calendar to iCloud or Google | Egress to a cloud provider |
| Weekly RRULE events for training | One change would rewrite past weeks |

## Consequences

- The project deliberately accepts diet-advice risk, limited by bounds, the energy floor, labels and acceptance. It is accepted only once the owner has affirmed NUT-RA-1b directly; the G1 statement alone is not enough (RA-1).
- Allergen safety depends on a curated map that can be wrong and does not cover cross-contact. Uncertain foods and unclassified mixed dishes are excluded, which narrows choice.
- Without D3 the iPad and iPhone cannot subscribe. The owner imports the downloaded file there, or subscribes from a calendar app on the PC. Subscribed calendars copy event titles into the app, its backups and any synced account.
- Closed sets (allergens, clinician flag, sex) and dates stay in the clear in PostgreSQL. That is a recorded residual.
- Planned sessions on PostgreSQL wait for the goal planner's PostgreSQL support.
- AFCD Release 3 licence terms need confirmation before the download is used.

## Rollback

| To undo | Do this |
|---|---|
| AI | `nutrition.ai_plan_enabled` and `nutrition.ai_targets_enabled` set to false. Accepted targets and plans stay. |
| Calendar | Remove the feed route. (No receiver route or token exists while D3 is deferred.) The existing `reminder.ics` is unaffected. |
| Feature | Remove the routes. Delete `planning.sqlite3` (owner action), or apply a forward migration that drops the planning tables after a backup. |

## Acceptance

- Every plan number equals the food-library sum and names its source and version. An AI output with an unknown or filtered food is refused.
- Proposals outside the intersection of the bounds or below the energy floor, without citations, with dose units, with therapeutic claims, or adjusting for medicines are stored as invalid and not shown. A wide clinician bound never widens an AI proposal.
- Every N2 acceptance and the first N1 plan acceptance require the clinician confirmation, enforced by the server.
- A new allergy entry moves an accepted plan with that food to `needs_review` and cancels its future meal events.
- Calendar UIDs are identical on SQLite and PostgreSQL. Changes bump SEQUENCE. Minimal titles carry no health values. Injection fixtures render as escaped text.
- The owner-data block equals the preview, byte for byte, on every attempt. Allergies, medicines, labs, slot labels and notes never appear in an outbound body.
- Security, health-safety and code reviews pass with no open High. The owner's direct affirmation of NUT-RA-1b is recorded, and the in-app acceptance is stored, before N1 or N2 can send anything.

## Risk acceptance NUT-RA-1b (affirmed by the owner, 12 December 2026)

NUT-RA-1 (11 December 2026) was recorded as accepted from the owner's general G1 statement, as relayed by the lead. The health-safety review (RA-1) found that a risk acceptance for diet advice must be the owner's own explicit act on the exact text, and that the text had gaps. **NUT-RA-1 is superseded.** The lead decided (disposition 4):

- the owner affirms the text below **directly, in the owner's own message to the lead session**, before NUT-12A. No agent message counts;
- a one-time in-app acceptance stores the text version, its SHA-256 and the time;
- N1 and N2 ship switched off, and cannot send anything until both have happened.

The only change from the health review's wording is item 7, which carries security H1's per-call statement. The same text is in [NUTRITION_AND_CALENDAR §8.1](../architecture/NUTRITION_AND_CALENDAR.md#81-risk-acceptance-nut-ra-1b-affirmed-by-the-owner-12-december-2026). The two copies must stay identical.

### Text the owner must affirm: NUT-RA-1b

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

**Affirmation record.** On 12 December 2026 the lead asked the owner, in the lead session: "Do you confirm the NUT-RA-1b text in `docs/adr/019-nutrition-meal-planning.md`?" The owner answered in their own message: *"1 yes, approved."* The affirmed text is the quoted block above, from "I, the owner" to "Text version: NUT-RA-1b.", SHA-256 `137354132a5648321d5526889ecaab70117260e68dfb870e786fcd4646ce066d` (UTF-8, LF). NUT-12A is unblocked. N1 and N2 still need the one-time in-app acceptance before they can send anything.

## Decisions taken (lead decisions under owner approval)

| ID | Decision |
|---|---|
| ND1 | Phases N0 (no AI), then N1 (AI arranges meals), then N2 (AI proposes targets), each after the previous phase's reviews |
| ND2 | AFCD Release 3 primary; USDA Foundation and SR Legacy fallback; no branded foods. Download only after NUT-01 confirms the AFCD Release 3 licence. |
| ND3 | Bounds: NHMRC macronutrient ranges (verified in NUT-01); energy within ±10 % of the recorded 28-day average; no weight-loss proposals under BMI 18.5. **Amended 11 Dec 2026 (N-1):** clinician bounds only narrow AI proposals, and may widen owner-entered targets; a resting-energy floor applies to everything; no `lose` proposal without a computable BMI. |
| ND4 | Optional "sex for reference values" profile field |
| ND5 | Medicines and conditions: a yes or no flag only, a banner, and clinician confirmation at acceptance. **Amended (N-4):** two banners; confirmation on every N2 acceptance and the first N1 acceptance, whatever the flag; enforced by the server. |
| ND6 | Data sent for proposals as in decision 8. Never allergies, medicines, labs or documents. |
| ND7 | Calendar delivery: download (D1) and loopback subscription (D2). **Amended 11 Dec 2026 (M8):** the LAN subscription through the receiver (D3) is deferred. CAL-03 leaves the build graph. D3 needs a new owner decision. |
| ND8 | Calendar titles are minimal by default |
| ND9 | Completed workouts from the last 30 days appear in the calendar |
| ND10 | Optional start time for planned training sessions |
| ND11 | The CLAUDE.md and charter amendment text of NUTRITION_AND_CALENDAR §8.2 (with the N-8 additions) is approved and applied by the lead (NUT-12A) before NUTAI-01. **Amended 11 Dec 2026 (RA-1):** NUT-RA-1 is superseded by NUT-RA-1b. NUT-12A is blocked until the owner affirms NUT-RA-1b directly. **Affirmed 12 Dec 2026** (see the affirmation record). |
| ND12 | Spacing between meals and training is set by the owner. The app offers no default. |
