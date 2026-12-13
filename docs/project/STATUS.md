# Status and session continuity
**Last updated** 13 December 2026 (container platform, Ask me, exam planning and OCR agreement build at the end; paid OCR gate OCR-AGREE-10 passed; CONT-17 migration rehearsal and cutover runbook done; local commit and live cutover pending). The public release is [v0.2.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.2.0). Protected main at `a6b0403` includes product work through TASK-020, the Linear workflow and the MedGemma Windows runbook. The remaining candidate is tracked in the [Personal Health Linear project](https://linear.app/thyagocoan/project/personal-health-9a0b30582979).

## Active assignments
| Task | Agent | Worktree / allowed paths | State | Blocker |
|---|---|---|---|---|
| TASK-004–TASK-006 | Lead, backend, frontend and database specialists | Local feature branch. Specialists owned disjoint source paths. | Done | None in the synthetic scope |
| TASK-007 | Engineering Lead and independent reviewers | Released v0.1.0 at `4414c4d` | Local and hosted verification passed | None in the released scope |
| TASK-008 | Engineering Lead and independent reviewers | W1 Apple Health and FIT | Released | None in the released scope |
| TASK-009 through TASK-018 | Lead, specialists and reviewers | Synthetic import, timeline, nutrition, lab review and evidence tooling | Merged in PR #13 | Live MedGemma moved to TASK-032 |
| TASK-019 | Lead and reviewers | Encrypted revisions and mixed recovery | Merged in PR #14 | None in synthetic scope |
| TASK-020 | Lead and specialists | Durable synthetic diary | Merged to main in PR #15 | None in the approved synthetic scope |
| TASK-021 through TASK-033 | Lead and specialists | Synthetic candidate stack | Intermediate PRs merged, integration pending | [HEA-2](https://linear.app/thyagocoan/issue/HEA-2/integrate-the-synthetic-workspace-stack-into-main-task-021-033) |
| TASK-032 live benchmark | Owner and Lead | MedGemma LiteRT-LM on Windows | Runbook merged in PR #30 | Gated artifact, runtime and measured results. [HEA-3](https://linear.app/thyagocoan/issue/HEA-3/run-the-live-medgemma-benchmark-task-032) shows Done after the runbook merge. |
| TASK-033 release | Owner and Lead | Synthetic workspace release | Backlog | HEA-2, required checks on main, release approval. [HEA-4](https://linear.app/thyagocoan/issue/HEA-4/approve-and-publish-the-synthetic-workspace-release-task-033) |
| QA-FINAL-1 | qa-engineer | Integrated working tree on `local/dashboard-overview` (base `a9ee1b8`) | Done (11 Dec): ready on SQLite; 1 Low overflow and 1 Low wording defect, both fixed by the lead | None |
| CR-FINAL-1 | code-reviewer | Same tree, read-only | Done (11 Dec): blocker B1 (start-up import crash) and lows L1, L2, L4 fixed in CR-FIX-1 | None |
| OCR-AGREE-10 | Lead, with owner under O1 | Paid live run on the synthetic scan corpus; writes `tests/fixtures/ocr_synthetic/` only | Done (12-13 Dec): gate PASS, $23.16 of the $42 cap; score archived in `tests/fixtures/ocr_synthetic/transcriptions/` | None. OCR-AGREE-11 is unblocked; follow-up TASK-047 |
| CONT-17 | Lead | Migration rehearsal at 2 M synthetic samples; `tests/integration/platform/test_migration_rehearsal.py`, `tests/fixtures/legacy_profile/` | Done (13 Dec): final run exit 0, downtime 981 s (lead report) | None |

## Completed and verified
- TASK-001 read-only discovery completed with project_manager, solution_architect and security_engineer. Their role instructions were applied to named collaboration threads. Static framework validation checked ten TOML files. Native loading and product checks remain unverified.
- Owner authorized reconciliation and detailed design. Recovered the [v1.2 master handoff](../../PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md) from Downloads and matched the original SHA-256 `243074D1AF90A2D73DA3BFF53F3CC8B1F0364DDEF4CBD64CF296B0FA9EB9CFF3` on source and destination. The copy operation refused overwrites.
- Two independent design reviews identified unspecified fixture oracles and deletion/restore coordination. The [LLD](../architecture/LLD.md) now specifies golden pressure and contact results, per-capture ordering and ledger freshness acceptance. Runtime behavior remains to be tested during G2.
- The owner approved the LLD and requested a new repository. The initial planning baseline was `72bceb2`. The sibling checkout remains outside this work.
- Local Docker and Chromium verification passed, including rollback, export, deletion and isolated backup recovery. [Delivery report](SYNTHETIC_SLICE_DELIVERY.md)
- [PR #1](https://github.com/thyagocoan/personal_health/pull/1) merged into protected `main`. Hosted checks passed and v0.1.0 was released.
- W1 Apple Health XML/ZIP and FIT imports passed local unit, browser and mixed-backup checks. [W1 delivery report](WEARABLE_IMPORTS_DELIVERY.md)
- W1 and the standing PR handoff rules were published as v0.2.0 after protected-branch checks passed. [PR #2](https://github.com/thyagocoan/personal_health/pull/2)
- The public synthetic evidence registry and live loopback Qdrant benchmark ran. The MedGemma evaluation baseline passed eight synthetic cases. [Retrieval methodology](../architecture/PUBLIC_EVIDENCE.md) · [Evaluation methodology](../architecture/MEDGEMMA_EVALUATION.md)

## Pending decisions / gates
The owner approved implementation and PR publication for [TASK-019 through TASK-033](NEXT_FIFTEEN_TASKS.md). The prior stack reached protected main after passing checks on its consolidation revision. [PR #13](https://github.com/thyagocoan/personal_health/pull/13)

The 11 December local build has G2 open and six pending owner actions. Both are listed in the section "Health page, chat, record extensions, nutrition and calendar build".

The 12 December build (container platform, Ask me, exam planning, OCR agreement) is uncommitted. The paid OCR gate and the migration rehearsal are done (13 December). The local commit and the live cutover remain; the cutover needs the owner told first and G3 from runbook step 2. Details are in the last section.

## Next session
Review the candidate comparison for HEA-2 and obtain owner approval for the integration PR. GitHub reported zero open PRs on 10 December. A separate release decision follows integration and required checks. [Candidate handoff](SYNTHETIC_WORKSPACE_CANDIDATE.md)

The local follow-up uses `local/dashboard-overview` from candidate `58bef77`. Personal Health opens directly on Windows loopback. The owner requested all categories available through Apple Health Auto Export and a panel for lab reports, prescriptions and blood-test reminders. The local receiver archives all eight documented JSON categories and the dashboard adds daily summaries, weight history, height and BMI. Windows sign-in tasks run the dashboard and TLS receiver. The [daily iPad setup](../architecture/HEALTH_AUTO_EXPORT.md) covers category selection and reminders. The first expanded iPad export remains unverified.

The owner authorized review of a local PDF folder. The importer archived the originals in the encrypted companion profile and produced draft observations and a source-linked exam checklist. Results remain unapproved. Profile onboarding, manual uploads, document corrections, and source-linked result review are available on the Windows dashboard. Timing and indications for new exams remain clinician decisions.

The local UI redesign covers Overview, Clinical Records, and Profile. The dashboard pairs a rotatable 3D reference figure with available and missing regional readings. A Canvas fallback retains navigation and measurement context. Records include a local document search. The redesigned companion is running on the Windows dashboard task.

Overview now shows seven local reporting days above daily activity and sleep. The chart follows the selected date, switches between six metrics, and displays a gap when a total is unavailable. The follow-up also applies colour-coded metric cards and shared navigation styling. The local dashboard API and Chromium checks passed, including metric changes and 320 px navigation.

### Local verification

| Command | Exit | Evidence |
|---|---|---|
| `uv run --locked pytest -q` | 0 | 256 passed, including the seven-day window across DST, Apple JSON, bilingual PDF review and OCR fallback, encrypted profile and clinical records, explicit review approval and the exam checklist |
| `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py` and `uv run --locked ruff check --select S src/api` | 0 | Source and security lint |
| `npm --prefix src/web run lint` and `npm --prefix src/web run build` | 0 | Web lint and production build |
| `uv run --locked python -B scripts/verify_slice.py --browser` | 0 | Existing synthetic workflows, Chromium, and encrypted mixed restore |
| `uv run --locked python scripts/validate_framework.py`, `uv run --locked pip-audit --strict`, and `npm --prefix src/web audit --audit-level=high` | 0 | Ten role definitions, no reported dependency vulnerabilities |

Independent Chromium checks covered profile onboarding, document type and date correction, and the clinical checklist at mobile and desktop widths. Synthetic checks verified explicit source review and approval, date validation, and recurring calendar export. Static review findings on collection dates and request source verification were addressed. These are local working-tree results. Hosted verification and release remain part of the existing Linear gates.

For the UI redesign, synthetic Chromium checks on the running local dashboard verified the shared stylesheet, WebGL rotation, keyboard region selection, recorded and missing readings, Canvas fallback, search with accent folding, source links under an active filter, and responsive navigation. No private records were used as browser fixtures. The localhost assets are also covered by the TLS ingestion boundary tests.

### Native companion and portable backend

On 11 December the owner selected a native iPhone and iPad app, a portable container backend, and on-device Apple Intelligence. The first local build includes the Swift Playgrounds package and an isolated FastAPI/Docker stack. The app exposes summary, activity, heart, sleep, and body readings over the versioned API. The current Windows service was not restarted or migrated. Device compilation and real-device HTTPS and model verification are pending, so release and PR gates remain open. [Architecture and setup](../architecture/NATIVE_HEALTH.md) · [Delivery evidence](NATIVE_HEALTH_DELIVERY.md)

### Web overview and navigation

The owner paused native app development and chose the new mockups for the local web app. Overview opens with six key readings, the seven-day chart defaulting to sleep, and a preview of saved lab results. The shared sidebar links to cardiovascular readings, blood panels, training, sleep, body composition, medical records, data sources, and profile. The lab preview links to source reports and uses neutral range markers only where the saved units and bounds support them. Nutrition, a unified timeline, and AI insights remain proposals.

Integrated working-tree evidence against `58bef77` includes `uv run --locked pytest -q` (262 passed), Python and security lint (exit 0), `npm --prefix src/web run lint` and `npm --prefix src/web run build` (exit 0), `node --check src/api/sync_ui.js` and `git diff --check` (exit 0). Independent synthetic Edge checks intercepted health APIs at 320, 768, and desktop widths. They covered navigation, the body explorer, selected dates, missing data, reported ranges, and lab source links. Additional synthetic checks verified date restoration after a failed refresh, the Sleep link, source labels, and lab revalidation. The loopback dashboard serves the updated assets without a service restart. No hosted release was requested.

### Daily total reconciliation and favorites

The owner approved correction of mixed summary and detail imports. The receiver accepts completed daily summaries at its dedicated `/daily` path. Encrypted source records retain their existing identities. The daily label backfill is exact-match and idempotent. Daily snapshots take priority over shorter readings, and ambiguous cumulative totals remain unavailable. The live dashboard and receiver were reloaded locally. A successful daily upload from the iPad is still pending configuration of the separate automation. [Setup and reconciliation](../architecture/HEALTH_AUTO_EXPORT.md)

Overview starts empty. Its category pages keep the original widgets and allow the owner to star favorites. The browser saves widget IDs and shows **Latest readings** above **Last 7 days** for favorites with recorded numeric history. The owner status endpoint provides only the required seven-day projections. It now covers historical weights as well as recent body measurements.

Integrated working-tree verification against `58bef77` includes `uv run --locked pytest -q` (285 passed), Ruff and security lint (exit 0), and `node --check src/api/sync_ui.js` and `git diff --check` (exit 0). Independent synthetic Edge checks at desktop and 320 px covered empty, populated, and removed favorites, persistence, navigation, dates, chart gaps and keyboard focus. Local verification confirmed corrected totals, preserved archive counts and upload metadata, and rejection of unauthenticated or malformed daily uploads. The work stayed on the local development branch.

### Move from Codex to Claude Code

On 11 December the owner moved coordination to Claude Code. The Codex configuration, ten role definitions, `AGENTS.md` and the engineering guide are [archived](../archive/codex/README.md). [CLAUDE.md](../../CLAUDE.md) now carries the governance, and the ten roles live in `.claude/agents/` with hyphenated names. The security and code review roles have no edit tools. `uv run --locked python scripts/validate_framework.py` (exit 0) checks the new definitions on the working tree at `58bef77`. Loading the roles in a live Claude Code session is unverified until the next session start. The change is uncommitted on `local/dashboard-overview`.

### Goal rings on Overview

On 11 December the owner approved daily goal rings. The encrypted profile stores up to three daily goals, and the owner status endpoint returns them as `goals`. Profile has a **Daily goals** section that shows the owner's recent daily averages for reference. Overview shows concentric progress rings, a legend and a seven-day strip. The card opens on the last completed day. A missing total renders as a dashed ring, and progress past the goal draws a darker second lap. A weight goal is deferred.

Working-tree verification against `58bef77`: `uv run --locked pytest -q` (289 passed), Ruff and security lint (exit 0), `node --check` on `sync_ui.js` and `profile_ui.js` (exit 0). A Chromium check against a throwaway synthetic profile on a spare loopback port covered the rings at 1280 px and 320 px, day selection with keyboard focus kept, missing and over-goal days, the profile averages and the three-goal limit, with no script errors or horizontal overflow. The running Windows dashboard task was not restarted, so it serves the new pages with the earlier Python until the owner approves a restart. The work is uncommitted on `local/dashboard-overview`.

The agent roster grew to 13 roles on 11 December. `ai-engineer`, `research-analyst` and the read-only `health-safety-reviewer` were added. Every role now carries project-specific instructions and cannot spawn further agents. CLAUDE.md holds the shared specialist rules and the health content rules. `uv run --locked python scripts/validate_framework.py` (exit 0) checks the roster, read-only reviewers and the no-spawn setting.

### Storage design approved

On 11 December the owner approved [ADR-015](../adr/015-postgresql-qdrant-local-storage.md) at G1. It moves relational data to PostgreSQL and the research layer to Qdrant, with the recommended answers to D1–D6 and the `psycopg-pool` dependency. The full build follows the blood-panel import validation and the owner's reset and manual re-import. Foundation tasks STORAGE-01 (Compose stack) and STORAGE-02 (test harness) and a design security review have started. The owner confirmed the D1 and ADR-014 preconditions.

### Blood panels live validation (11 December)

With owner consent, the owner's documents were saved to the encrypted clinical store, and the lab reports were sent through the OpenRouter cross-check (ADR-014). The first pass classified too few files as lab reports and had no collection dates, so nothing was imported automatically. The owner authorised an agent to read the documents' full text to tune the local reader (EXTRACTOR_VERSION 4; tests use synthetic text only; a scan found no owner data in code or tests). The tuning also found that the earlier layout reading paired some names with the wrong values. No results had been saved, so no stored value was affected.

After `--refresh`, re-categorising 8 documents to the reader's new kinds (dates unchanged) and `--crosscheck --force`, the lab reports were checked, agreeing values were imported as machine-checked, and the rest wait for owner review as drafts. Live dashboard restarted on the integrated tree, where `uv run --locked pytest -q` passed with 1397 tests and both Ruff commands exited 0.

Also delivered and uncommitted on `local/dashboard-overview`:
- goal planning from the weekly routine and training plan, with health-safety fixes;
- iMedical booking lines;
- recurrence from doctor requests;
- AI-only values as review drafts;
- STORAGE-01 to 04 and STORAGE-13.

STORAGE-05 is in progress. ADR-016 (research layer, revision 2) is awaiting G1.

### Health page, chat, record extensions, nutrition and calendar build (11 December)

**Local verification passed on 11 December (evidence table below). Committed locally only; nothing pushed.** On 11 December the owner approved the roadmap and all designs. The design task tables record G1 as done. The lead and specialists then built the tasks below on `local/dashboard-overview`. The new work is uncommitted on top of `a9ee1b8`, the earlier pieces of the day are in local commits `1c20dca` to `a9ee1b8`, and nothing was pushed. On 11 December `git branch -r --contains 2a23470` listed no remote branch. QA-FINAL-1 (real-app walkthrough and full suites) and CR-FINAL-1 (code review) are running. The final required checks have not run on the integrated tree, so G2 is open.

The task IDs come from the build tables in [HEALTH_PAGE_AND_CHAT §12](../architecture/HEALTH_PAGE_AND_CHAT.md#12-build-task-graph-build-ready), [HEALTH_RECORD_EXTENSIONS §18](../architecture/HEALTH_RECORD_EXTENSIONS.md#18-build-task-graph), [NUTRITION_AND_CALENDAR §12.2](../architecture/NUTRITION_AND_CALENDAR.md#122-tasks) and [RESEARCH_LAYER §10](../architecture/RESEARCH_LAYER.md#10-build-task-graph). The sub-task and fix IDs are the lead's.

**Built, pending verification.** The lead's notes record each task below as handed back with its accepted decisions:
- **Health page:** HEALTH-01 to HEALTH-08. HEALTH-03C stores the report's printed flag through localdb migration `0010_printed_flag`. `EXTRACTOR_VERSION` stays 6, so the owner's PDFs are not re-extracted.
- **Chat, Phase A:** CHAT-01 (research migration `0006_chat`) and CHAT-02 to CHAT-05.
  - Ask AI and chat ship switched off in `research-ui.json`.
  - Retention uses research migration `0005_retention`.
- **Record extensions:**
  - Built: EXT-01 to EXT-16, EXT-18, EXT-19 with 19b, EXT-20 and EXT-21. The schema is localdb migration `0009_health_record_extensions`.
  - EXT-22 is built inside `sync_ui.js`, not in a separate `plan_comparison_ui.js`.
  - EXT-23 mounts the new routers on SQLite and PostgreSQL.
  - EXT-24 adds the navigation links. The records-header link "Medicines and supplements" (§3.4) is still pending in the notes.
  - EXT-25 and EXT-25b add the inventory counts for medicines, journal and vitals.
  - EXT-26 is partly built: only the Health plan line. The vitals card and the medicine lane under the trend charts are deferred.
  - EXT-27 covers the reset scopes; the SQLite reset scopes came in SEC-FIX-1 L-4.
  - EXT-17 was not built in this session. The notes say EXT-05 did not need it.
- **Nutrition and calendar, N0:**
  - NUT-01 to NUT-09. NUT-02 was revised through NUT-02b, 02c and 02d; the allergen map is now version `2026-12-11.4`.
  - NUT-03 adds localdb migration `0011_planning`; DB1 built the PostgreSQL planning store.
  - CAL-01 and CAL-02. CAL-03 is deferred and needs a new owner decision.
  - The AI parts N1 and N2 are not built; they are blocked on NUT-RA-1b.
- **Research:** RESEARCH-11b, RESEARCH-13 and RESEARCH-14b. RESEARCH-18a was the health review; RESEARCH-18b made its server-side fixes.
- **Fixes and docs:**
  - Review fixes: HS-FIX-1 (23 fixes), SEC-FIX-1 (M-1, L-2, L-3, L-4), NUT-11-FIX-B and NUT-11-FIX-F (B1 calendar time zone).
  - Integration items (a) and (c).
  - DOC-01 README.

**Reviews completed.** HS-COMBINED-1 covered chat, the Health page, research, medicines, timeline and vitals. It found no blockers and all findings were dispositioned. NUT-02c-HR found no blockers. The NUT-11 health review raised one blocker, B1, which FIX-F fixed. SEC-FINAL-1 found no Critical or High issues. M-1 was fixed in SEC-FIX-1, and L-1 and L-5 were accepted as residuals ([RISKS](RISKS.md) R-012 and R-013).

**Not yet recorded as done in the lead's notes:**
- the short health-safety re-check after FIX-B and FIX-F, which also covers the HS-FIX-1, EXT-22, research-page and README strings;
- the CHAT-07 red-team set;
- the HEALTH-09 scale measurement;
- CHAT-06's update of `test_research_browser_live.py`;
- integration items (b), (f) and (g);
- CHAT-08 and EXT-30, the as-built notes.

**chat_v1 prompt sign-off.** The health-safety re-check CHAT-03b signed `src/api/research/prompts/chat_v1.txt` on 11 December. The recorded SHA-256 is `827cde1f36a3cd726473ca6ddeeaf7aae27e3f31cad4382d08a40246f9528d93`. The PM recomputed it with Python `hashlib` on the working-tree file: it matches. The file has 10,933 bytes and LF line endings, and `.gitattributes` keeps it LF.

| Command | Exit | Evidence |
|---|---|---|
| `uv run --locked python -c "…hashlib.sha256(open('src/api/research/prompts/chat_v1.txt','rb').read()).hexdigest()…"` | 0 | `827cde1f…528d93`, equal to the signed hash |
| `uv run --locked python scripts/validate_framework.py` | 0 | Run by the PM after these record edits |
| `uv run --locked ruff format --check src tests scripts` | 1 | 69 files would be reformatted, 199 already formatted. Format is not a required check ([backlog](BACKLOG.md) TASK-040) |

The task agents and the lead reported these runs during the build, on a tree that kept changing. The notes give no exit codes or revisions, so none of these runs counts as G2 evidence:

| Run | Reported result |
|---|---|
| Full suite after NUT-02c | 4679 passed, 15 skipped |
| localdb `--postgres` after DB1 and after DB2 | 1276 passed |
| Full suite after HS-FIX-1 | 4964 passed, 17 skipped; four browser files 53 passed |
| Full suite after CAL-01 | 5033 passed |
| Full suite after EXT-21/25/26 | 5041 passed; browser 64 passed |
| Full suite after EXT-25b, SEC-FIX-1 and NUT-11-FIX-B | 5114 passed (20 skipped after EXT-25b) |
| `test_local_sync` after CAL-02 | SQLite 25 passed and 6 skipped; `--postgres` 31 passed |
| Browser after NUT-11-FIX-F | nutrition 20 passed; chat and Health 29 passed |

**Final checks on the integrated tree (11 December, base `a9ee1b8` plus the working tree that was then committed locally).** Run by the lead after CR-FIX-1, QA-FINAL-1 and the HS-FINAL wording fixes:

| Command | Exit | Evidence |
|---|---|---|
| `uv sync --locked` | 0 | |
| `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py` | 0 | All checks passed |
| `uv run --locked ruff check --select S src/api` | 0 | All checks passed |
| `uv run --locked pytest -q` | 0 | 5129 passed, 20 skipped; includes the new `test_launch_imports.py` (real launch path) |
| `uv run --locked pytest -q --postgres tests/unit tests/integration/localdb` | 0 | 6429 passed, 7 skipped |
| `uv run --locked pytest -q tests/integration` (CR-FIX-1) | 0 | 293 passed, 1510 skipped |
| `uv run --locked pytest -q --postgres tests/integration/research` (CR-FIX-1) | 0 | 306 passed, 57 skipped |
| `PHI_TEST_BROWSER=1 … --postgres --qdrant tests/integration/research` (QA-FINAL-1) | 1, then 0 | 362 passed, 1 ranking-benchmark flake (37 < 38) that passed on 3 reruns |
| `PHI_TEST_BROWSER=1` browser files plus `test_readiness_walkthrough.py` (QA-FINAL-1, then lead reruns after fixes) | 0 | QA: 151 passed, 2 failed (overflow defect, since fixed; vitals flake). Lead after fixes: health page, medicine lane, extensions, plan comparison, nutrition and walkthrough all passed |
| `uv run --locked pip-audit --strict` | 0 | No known vulnerabilities |
| `npm --prefix src/web run lint` / `run build` / `audit --audit-level=high` | 0 / 0 / 0 | 0 vulnerabilities |
| `uv run --locked python -B scripts/verify_slice.py --browser` | 0 | |
| `uv run --locked python scripts/validate_framework.py` | 0 | |

Known flakes: `test_vitals_browser.py` 320 px loading state and the research ranking benchmark under load; both passed on rerun. Not run: PostgreSQL storage mode in the browser, a DST crossing in the calendar feed, real calendar clients, real OpenRouter calls (by design). QA-FINAL-1 decisions recorded for the owner: nutrition needs `research_home` (and so the research set-up), and plan acceptance needs 14 of the last 28 days of resting and active energy.

**Pending owner actions.** Each needs the owner's own decision or message. Agent messages cannot stand in for it.
1. **NUT-RA-1b affirmation: done 12 Dec 2026.** The owner answered "1 yes, approved" in their own message. Recorded in ADR-019 with the text's SHA-256. NUT-12A and NUTAI-01 to 06 are unblocked. N1 and N2 still need the one-time in-app acceptance.
2. **History rewrite: done 12 Dec 2026.** The owner approved it ("2 yes, you can rewrite"). The local branch was rewritten from `1c20dca` onward to remove example text that was not synthetic; the old objects were pruned. `git log --all -S` finds none of the terms. The rewritten hashes replace those named in this file (for example `a9ee1b8` is now `def1d68`, `31eddbe` is now `36c9aba`). Nothing was ever pushed.
3. **First food-library build** on the owner's PC. It has never run. The AFCD header aliases and group names are checked for the first time here.
4. **Setting `research_home`.** The food library is found only through `research_home` in `research-ui.json`. There is no cloud-sync check yet (R-014).
5. **Switching on Ask AI and chat.** Both ship off. The research routes answer `schema_behind` until `migrate apply --schema research` has run.
6. **PostgreSQL switch.** This needs localdb migrations `0009` to `0011` and the STORAGE-14 data copy items ([backlog](BACKLOG.md)).

Other owner gates from the designs remain:
- EXT-31: migration, vitals backfill and workout report on the owner's PC;
- RESEARCH-20: first live run, which needs the owner's Qdrant key;
- G3 approval to restart the sign-in tasks.

The sign-in tasks run from this checkout, so any restart serves the working tree. Restart only on a committed, fully checked tree, after a backup (R-021).

**Next.** The owner's pending actions above. The HS-FINAL health-safety re-check found no blockers and its wording fixes are in. Restarting the sign-in tasks to load this code needs the owner's approval and a backup first (R-021).

### Container platform, Ask me, exam planning and OCR agreement build (12 December, updated 13 December)

**Local checks passed on 12 and 13 December on the uncommitted tree. The paid OCR gate passed and the migration rehearsal is done. Nothing is committed, pushed, merged, released or deployed.** On 12 December the owner approved four designs at G1, relayed by the lead with the recommended answers: [ADR-021](../adr/021-container-platform.md), [ADR-022](../adr/022-ask-me.md), [ADR-023](../adr/023-panel-exam-planning.md) and [ADR-024](../adr/024-ocr-agreement.md). The lead and specialists built them on `local/dashboard-overview` on top of `1e09e0e`. When the PM checked on 13 December, `git status --short` listed 75 modified tracked files and 78 untracked entries (257 untracked files; 69, 74 and 249 on 12 December). The branch is local-only.

**What the tree holds.** The task IDs come from the build tables in [CONTAINER_PLATFORM §16](../architecture/CONTAINER_PLATFORM.md#16-build-task-graph), [ASK_ME §14](../architecture/ASK_ME.md#14-build-task-graph), [PANEL_EXAM_PLANNING](../architecture/PANEL_EXAM_PLANNING.md) and [OCR_AGREEMENT](../architecture/OCR_AGREEMENT.md).
- **Container platform and web control (CONT-\*).**
  - One Compose project, `personal-health-local`, defined in `compose.platform.yaml`, with migrate, test and mobile overlays. Its three images (`phi-core`, `phi-web`, `phi-ocr`) come from `containers/platform/Dockerfile`.
  - Only two ports are published: the dashboard on `127.0.0.1:3110` and the receiver relay on the LAN address at `:8743`.
  - Containers that parse untrusted input have no route out. The only way to the internet is the `egress-proxy`.
  - The web controls jobs and services through the `phi_ops` control database. No container mounts the Docker socket.
  - `src/api/platform/` holds the workers, scheduler, `init`, secrets registry, backup, restore drill and recovery-key jobs, the legacy import and verification for the live move, the egress proxy and the TCP relay.
  - A new `/system` page (`system_ui.*`).
  - Tesseract and poppler run in the secret-less `ocr` service. CONT-12 failed the §8 OCR gate (155 wrong-value candidates against 1 for Windows OCR). The container default is therefore `PHI_OCR_ENGINE=none` (OCR-AGREE-01).
  - `.github/workflows/platform.yml` exists but has never run on GitHub.
- **Ask me (ASKME-\*).**
  - A new `/askme` page and `/v1/askme/*` routes (`src/api/askme/`).
  - Conversations are sealed in `phi_local`: localdb `0013_askme`, research `0008_askme`.
  - Own data is off when each conversation starts. When it is on, retrieval stays on the PC, using sealed local vectors with no owner data in Qdrant. Identifiers are redacted, and the scan fails closed.
  - Preview, receipt, share log, and a deletion ledger that backups carry.
  - No app spending cap (owner decision) and one shared OpenRouter key (AM-D1). Ask me needs PostgreSQL; on SQLite it answers 503 `askme_requires_postgresql`.
- **Exam planning on Blood panels (EXAMS-\*).**
  - Per-test rows show the last sample, history and variation across all samples, and a next date. The next date is the last sample plus an interval the owner picks or types.
  - The pick list shows repeat intervals mentioned in library publications. It cites them, labels them as found by AI, and pre-fills nothing.
  - New pieces: localdb `0012_exam_plan`, research `0007_exam_intervals`, prompt `interval_v1.txt`, the `research.intervals` job kind, and plan dates in the calendar feed.
  - Removing the card from Medical records (EXAMS-12) waits for cutover.
- **OCR agreement (OCR-AGREE-\*).**
  - A scanned-report value is saved only when the Tesseract reading and the AI transcription agree (`ocr_agreement.py`, localdb `0014_ocr_agreement`). Blood panels and Records show the labels.
  - The evaluation harness and recorder are `ocr_eval.py` and `ocr_eval_recorder.py`.
  - **OCR-AGREE-10, the paid gate run: done 12-13 December, gate PASS** (owner decision O1). Standard group: 360 scans, 1,020 values accepted, 0 wrong values, 0 wrong in any field. Footnotes group: 60 scans, 73 accepted, 0 wrong values. The recorded AI readings scored the same as the truth oracle. Cost $23.16 of the $42 cap. The result file and score are archived in `tests/fixtures/ocr_synthetic/transcriptions/`, and [ADR-024](../adr/024-ocr-agreement.md) records O1 as done. The PM read the archived score table, which matches these figures.
  - Known issue from the run: the first render ran with OCR off in container mode and reported it as measured, so the run was scored offline. TASK-047 makes the recorder refuse that case.
  - Agreement mode is still off in containers (`PHI_OCR_ENGINE` defaults to `none` in `compose.platform.yaml`). OCR-AGREE-11 is built (13 Dec): `PHI_OCR_ENGINE=tesseract` in `platform.env`, then recreate the dashboard, is the switch (see the cutover runbook). The default stays `none`. OCR-AGREE-12 is in progress: QA passed every item (one Medium, D1, being fixed), and the security re-review found no Critical or High issue and gave a conditional go.

**Verification on the integrated tree (12 December, base `1e09e0e` plus the uncommitted working tree).** Run by the lead. The lead reports exit 0 for every command:

| Command | Exit | Evidence |
|---|---|---|
| `uv sync --locked` | 0 | |
| `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py` | 0 | |
| `uv run --locked ruff check --select S src/api` | 0 | |
| `uv run --locked pytest -q` | 0 | 8183 passed, 114 skipped, 11 xfailed |
| `uv run --locked python scripts/validate_framework.py` | 0 | Also rerun by the PM after these record edits (exit 0) |
| `uv run --locked pip-audit --strict` | 0 | No known vulnerabilities |
| `npm --prefix src/web run lint` / `run build` / `audit --audit-level=high` | 0 / 0 / 0 | 0 vulnerabilities |
| `uv run --locked python -B scripts/verify_slice.py --browser` | 0 | |
| Targeted page, Ask me and platform suites after the last edits | 0 | 1730 passed |

**Added on 13 December.** Reported by the lead:

| Command | Exit | Evidence |
|---|---|---|
| `PHI_TEST_BROWSER=1 uv run --locked pytest -q tests/integration` | 0 | 587 passed. Includes the new `test_askme_browser.py` (ASKME-12) and `platform/test_system_browser.py` (CONT-16) |
| `uv run --locked pytest -q` (full suite, earlier on 13 December) | Not given to the PM | 8,200 passed. A rerun on the final tree was in progress when this was written |
| CONT-17: `tests/integration/platform/test_migration_rehearsal.py` with `PHI_TEST_COMPOSE=1`, 2 M synthetic samples from `tests/fixtures/legacy_profile/generate.py` | 0 (final run) | PostgreSQL at its default `max_locks_per_transaction=64` and the 2 GB `mem_limit`. Downtime 981 s (16.3 min): apply 430 s, verify 278 s. Peak memory: health-worker 0.91 of 2 GB, postgres 1.51 of 2 GB. Measurements recorded in [CONTAINER_CUTOVER](../runbooks/CONTAINER_CUTOVER.md#measured-in-rehearsal) |

**Defects the rehearsal found, both fixed:**
- **Apply lock exhaustion.** Above about 1 M samples the apply failed with `53200` (out of shared memory), because each batch created and dropped temporary tables inside one transaction. Fix: `_copy` in `src/api/localdb/sync_store.py` reuses the temporary tables. `compose.platform.yaml` also sets `max_locks_per_transaction=256` as margin; the final run proved the fix without it.
- **Slow verify.** Verify took 6,133 s. Fix: a single scan per 100-day chunk (`SyncStore.status_days` in `src/api/sync_store.py`), giving 278 s.
- Both fixes were code-reviewed: no Critical or High. Finding M1 (memory) is fixed by the chunking.

**Other 13 December additions.**
- The cutover runbook [`docs/runbooks/CONTAINER_CUTOVER.md`](../runbooks/CONTAINER_CUTOVER.md): about 21 minutes of downtime expected (16 measured plus 5 for the recovery key); plan for 45.
- User guide sections (then in `README.md`, now `docs/USER_GUIDE.md`) "Run everything in containers" (CONT-19), "Ask me" (ASKME-14) and "Plan next exams" under Blood panels (EXAMS-15).
- The commands in `docs/security/RECOVERY.md` were corrected.
- The Health page gained an "Ask me sends" card, with paging, over `GET /v1/askme/shares`.

These runs were reported by the task agents. Their exact commands and exit codes are not in this record:

| Run | Reported result |
|---|---|
| Platform PostgreSQL integration suites | 434 passed |
| Ask me PostgreSQL integration suites | 40 to 45 passed across runs |
| Clinical store PostgreSQL suite | 90 passed |
| CONT-16 H2 container rehearsal (manual) | Passed. The RC1 residual is accepted (owner decision C1, no login); see R-023 |

**Reviews.**
- The security review found no Critical or High issues.
- The code reviews' findings are all fixed except two. The TASK-042 job kinds are deferred. L5 is carried as a risk; it has no reachable path today.
- Health-safety signed off HS-BATCH-3 and rechecks 1 to 5. The H1.1 wording "Category unavailable" is deferred as a Minor.
- 13 December: health-safety signed off HS-BATCH-4 and its recheck (lead report). The two rehearsal fixes were code-reviewed with no Critical or High.

**Pending, in order.**
1. **OCR-AGREE-10: done 12-13 December**, gate PASS (see above). ADR-024 now records O1 as done.
2. **The local commit** on `local/dashboard-overview`, after the full-suite rerun passes. It is not pushed (local branch).
3. **The live cutover**, following [`docs/runbooks/CONTAINER_CUTOVER.md`](../runbooks/CONTAINER_CUTOVER.md). The lead tells the owner the downtime figure (about 21 minutes, plan 45) before step 1, and the owner confirms. Steps 2 onward change the PC and need the owner's G3. It includes:
   - ASKME-11, CONT-10b and EXAMS-12 at cutover;
   - the OpenRouter key copy into the secret store. Under L7 the owner runs the copy or pastes the key on `/system`; no agent reads or relays the value;
   - the live end-to-end check (runbook step 15).

   The cutover imports SQLite into PostgreSQL, which covers pending owner action 6 above. The Windows sign-in tasks are disabled at runbook step 8, not deleted, until the owner closes the rollback window (C4).
4. **CONT-20**, which retires `health.cmd` and `scripts/health_system.ps1` after the cutover.
5. **Agreement mode with real data.** OCR-AGREE-11 is built and OCR-AGREE-12 is closing. Turn it on only after:
   - D1 is fixed;
   - TASK-047 (recorder fail-closed) and the L4 saved-mark fix are done, with the gate re-scored at the release revision;
   - the owner agrees and supervises a check of one document they choose.
6. **TASK-046**, the Blood panel AI results guide: PLAN, then DESIGN and G1 ([backlog](BACKLOG.md)).

CONT-23 and CONT-24 (update check) are deferred to TASK-042.

**Known limits.**
- TASK-042 job kinds are deferred: receiver token rotation, certificate renewal, update check, Qdrant snapshot and food-library build. The `/system` Receiver and Updates actions wait for them.
- The conflict-floor display after migration.
- The RC1 relay residual (R-023).
- With own data off, Ask me checks identifiers by pattern only (AM12, R-024).
- `PAPER_FLOOR` 0.81 is not benchmarked (TASK-043).
- The System page is unavailable in host mode.
- A sharing stop that could not be saved holds only until the dashboard restarts (R-024).
- `ruff format` drift (TASK-040).

**Gaps the PM found on 12 December, rechecked on 13 December.** The PM confirmed each file is now present, or the gap is tracked.
- **CONT-17 migration rehearsal: resolved.** `tests/integration/platform/test_migration_rehearsal.py` and `tests/fixtures/legacy_profile/generate.py` are in the tree, and the 2 M-sample run and its downtime are recorded above and in the runbook (R-025).
- **Cutover runbook and README: resolved.** `docs/runbooks/CONTAINER_CUTOVER.md` exists, and the user guide (now `docs/USER_GUIDE.md`) has the container, Ask me and exam-planning sections (CONT-19, ASKME-14, EXAMS-15). CONT-21 is no longer blocked by CONT-19.
- **Test files: resolved or tracked.** `test_system_browser.py` (CONT-16) and `test_askme_browser.py` (ASKME-12) are in the tree. `test_compose_rehearsal.py` is still absent and is tracked as TASK-044.
- **Update check: tracked.** `test_update_flow.py` (CONT-24) and `src/api/platform/update_check.py` (CONT-23) are still absent and are deferred to TASK-042.

**Not run, or not verified by the PM.** On 13 December the PM ran only `validate_framework.py`. It checked that the named files exist, and that the archived OCR score table, ADR-024, the runbook's measurements, `compose.platform.yaml` and the user guide headings (then in `README.md`) match the lead's figures. Every test result above is the lead's or an agent's report; the PM did not rerun the migration rehearsal, the browser suites or the full suite. Not run: hosted CI, the full-suite rerun on the final tree (in progress), any step of the live cutover, and any request to the owner's live services.

### OCR-AGREE-12 C3 re-rehearsal (M-B), 13 December 2026

- **Build.** Built from HEAD `c278da8` plus in-progress edits that `ocr_service` does not import. Image `/app/SOURCE_TREE_SHA256` `348612c0…88f2`.
- **Stack.** Throwaway project `phi-agree12-c3`, prefix 10.250.31, fake `PHI_REV`, test data class, `PHI_OCR_MAX_REQUESTS=3` for this run only. `up -d --build --wait` exit 0, with 11 services healthy.
- **`ocr` with N = 3.** The single health probe counts toward N.
  - Two cycles, each with a `setsid sleep 86400` sleeper running as UID 10007 and a tmpfs marker.
  - RestartCount went 0 → 1 → 2. The restart came after the Nth request.
  - The sleeper and the marker were gone after each restart.
- **`ocr-render` with a single request.**
  - Two cycles. RestartCount went 0 → 1 → 2, about 2 s after each render. Both renders were `ok` (about 300 ms).
  - The sleeper and the marker were gone each time.
- **Other services.** No other container restarted.
- **Cleanup.** `down -v --remove-orphans` exit 0. The images were removed and nothing was left behind.
- **Result.** C3 passes for both services.
- **L-A.** `PHI_OCR_MAX_REQUESTS` is bounded to 1–50 by the effective-config policy test (`test_effective_ocr_request_limit_is_bounded`). Neither Compose nor uvicorn checks it when the service starts; follow-up TASK-048.

### OCR-AGREE-12 closed, 13 December 2026

- **QA acceptance:** every §4.3 state, the by-hand 409, the labels, the strict rules, the 403 paths, review-changed and rollback pass, at 320 and 1280 px. Tests: `tests/unit/test_ocr_agree12_acceptance.py` and `tests/integration/test_ocr_agree12_browser.py`.
- **D1 fixed.** By-hand rows are left out of `pending_count` and counted in `by_hand_count`.
  - "Enter by hand" links a typed result to its report row. The link is checked inside the store write transaction.
  - A later AI check does not save a second result. The readings are shown when they differ.
  - Wording is neutral ("saved by you").
  - Code review: two rounds, no finding above Low left open.
  - Health-safety: signed off. The final rewrites are the reviewer's own text.
- **Security re-review:** no Critical or High findings. The conditions it set are met:
  - C3 re-rehearsed (above);
  - TASK-047 fail-closed recorder built;
  - the gate re-scored on the final code, identical: standard 1,020 accepted with 0 wrong; footnotes 73 accepted with 0 wrong;
  - L4 amended to save the local string;
  - L-A bounded by a policy test (TASK-048 is the start-up check).
- **Accepted limits.** Owner approvals made before a Tesseract re-read count as "saved by you" for their exam and page. So do old AI-draft approvals that carry no `printed_name`. Neither produces a wrong value or a duplicate.
- **Agreement mode stays off** (`PHI_OCR_ENGINE=none`). Turning it on needs the owner's agreement and a supervised check of one document the owner chooses.
- **Final checks on this tree (lead, 13 Dec):** every command below exited 0.
  - `uv sync --locked`
  - ruff, and ruff S
  - `validate_framework`
  - `pip-audit --strict`
  - npm lint, build and audit (0 vulnerabilities)
  - `PHI_TEST_BROWSER=1 pytest tests/integration`: 589 passed
  - `verify_slice --browser`
  - `pytest -q`: the first run had 1 failure that did not repeat (known timing or socket flake, test not identified); the rerun passed with 8,316 passed and exited 0.

## Live cutover to the container platform: done, 13 December 2026

The lead ran it with the owner, following `docs/runbooks/CONTAINER_CUTOVER.md`. Every exit code is recorded in the session log; key figures below.

- **Before the window.**
  - `scripts.local_storage init` created the missing `backup-key`. It writes settings only.
  - `platform.env` was written: per the runbook template, OCR engine `none`.
  - Images were built and the `pre-container-cutover` tag created.
  - **Firewall.** The owner chose a scoped LAN-only rule for the receiver and mobile ports. The legacy rule is kept for rollback.
- **First attempt.**
  - Step 8 at 08:14.
  - The recovery key was confirmed by the owner.
  - `migration.legacy_backup` exit 0.
  - The dry run exited 3 with `clinical:records_refused`: 55 rows, 1 document and its 54 results.
  - The lead rolled back at 08:30. The owner then chose to keep the new system down until fixed, so the old tasks were disabled again.
- **Fixes, each tested and committed.**
  - `72646b1`: reason-coded refusals. The cause was `refused_document_drafts_invalid`, not a duplicate.
  - `9cbe3b9`: invalid legacy AI drafts are dropped or converted; the document is not refused. Code review found no High issue.
  - `d5fab56`: old unrecognised drafts are converted by adding their unmapped marker. Review finding L1.
- **Second attempt** at revision `d5fab56`:
  - fresh legacy backup, exit 0;
  - dry run exit 0: 0 refused, 0 drafts dropped, 3 converted;
  - apply exit 0: every store imported with 0 refused;
  - `migration.verify` exit 0, with 0 differences in every store;
  - the lab key was stored and verified without being printed;
  - `backup.manual` exit 0 and `backup.restore_drill` exit 0;
  - live up at 09:43, scratch volume removed.
  - All 25 legacy files match the backup manifest SHA-256.
- **After cutover** (`7d3bd6b`):
  - ASKME-11 and CONT-10b added the Ask me and System menu links;
  - EXAMS-12 moved planning to Blood panels;
  - CONT-20 turned `health.cmd` into a notice, with `-Legacy` kept for rollback;
  - the redeploy came up with every service healthy.
  - Checks: pytest 8,421 passed; browser integration 596 passed.
- **Pending owner checks (step 15).**
  - An iPad Run Now upload, sent twice. The second send should store 0 records.
  - Re-send the dates from the downtime.
  - Spot-check the dashboard.
  - Try research.
  - Check the phone app on 8745 after the firewall change.
- **Still open.**
  - The rollback window stays open until the owner closes it (C4). At closing: unregister the old tasks and remove the legacy python firewall rule.
  - No Storage or Backup task existed on this PC, so rolling back to them is not applicable.
  - Agreement mode stays off until the owner agrees.
  - Backlog: TASK-041 to TASK-048 and TASK-046.

## 13 December 2026, later: release, follow-ups and owner closures

- **Published.** PR #31 (platform, Ask me, exam planning, OCR agreement, cutover, System tabs, research limits, pipeline view, public README, MIT licence) and PR #32 (Research Library list with authors, sponsors and per-stage status, research migration 0009) are merged into `main`. Every hosted check passed. An independent privacy review of each push set found nothing private; design screenshots and intermediate history were not published.
- **Deployed on the owner's PC** at revision `061ac19`, with research migration 0009 applied by `init`.
- **Owner closures (C4).** The rollback window is closed: the old Windows tasks are unregistered and the legacy python firewall rule for 8743 is removed. The scoped Docker rule for 8743 and 8745 remains. The legacy profile and its encrypted archive are kept until the owner chooses to delete them.
- **Agreement-mode OCR switched on** (`PHI_OCR_ENGINE=tesseract`, dashboard recreated on the running revision). The owner checks the first scanned report by hand.
- **OpenRouter.** One owner key fills the lab, research job and Ask slots, each verified. The price and model-parity checks passed, so hosted vectors run for public paper text.
- **Open next:** TASK-049 (P1, lab check zero-retention enforced in code), Ask me papers in "used in answers", the licence re-ask loop, TASK-041, TASK-046, TASK-042 to 045, 048, 050, and TASK-040.
