# ADR-018 · Health page and research chat

**Status** Accepted by the owner on 11 December 2026 (G1), as relayed by the Engineering Lead: *"no, everything is approved, please proceed with the implementaiton."* This covers Phase A, Phase B (RD14 resolved for this chat) and the decisions listed under "Decisions taken". **Amended 11 Dec 2026 after health and security design review** (DESIGN-REV-01). See [Amendment](#amendment-11-december-2026). Every finding's disposition is in [HEALTH_PAGE_AND_CHAT §15](../architecture/HEALTH_PAGE_AND_CHAT.md#15-design-review-dispositions-11-december-2026).

Design detail: [Health page and chat](../architecture/HEALTH_PAGE_AND_CHAT.md). Base revision `c3ab639` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

On 11 December 2026 the owner asked for:

- a Health page showing stats of documents, exams and everything else;
- a chatbot that answers questions from the research layer and its semantic index.

The owner chose:

- four page sections: inventory, result trends, activity, and AI and cost usage;
- chat follow-ups held only in the open page;
- $3 per UTC day for the chat, while the $20 per UTC month for all research AI stays (lead decision D3).

The owner also wants the chat to be able to use their own data, with opt-in. That is RD14 of [ADR-016](016-research-layer.md), which is still open. Nutrition planning, which reuses this chat and the RD14 mechanism, is [ADR-019](019-nutrition-meal-planning.md).

## Decision

1. **Health page** at `/health`:
   - It is read-only and local. Nothing on it leaves the PC.
   - Its four sections load and fail independently.
   - Counts come from the store contracts, so SQLite and PostgreSQL return identical payloads.
   - One contract method is added: `SyncStore.daily_history`.
   - Result trends reuse `/v1/clinical/panels`. Each point is drawn against its own report's printed range.
   - Missing, zero, out-of-range and non-numeric values use different shapes and text, never good or bad colours.
   - Test requests are shown as counts only, never with due dates.
2. **Chat, Phase A.** The chat replaces the Ask AI panel on the Research page and reuses its pipeline:
   - Each turn runs: hosted expansion, then local hybrid search, then hosted re-ranking, then a cited Sonnet 5.5 answer with the Ask AI validators.
   - Answers are not streamed. The whole answer is validated first.
   - There are 8 turns at most.
   - The conversation exists only as page memory. No browser storage, server cache or text log is used.
   - Follow-ups re-send earlier turns, and the server re-reads abstracts by ID.
   - Earlier answers carry an HMAC turn token from a key held only in process memory, so a re-sent history cannot be altered.
   - Questions are re-checked on every turn.
3. **Caps.** Ask AI and the chat share one questions cap of $3 per UTC day. The $20 per UTC month remains the total for all research AI. Questions also have a cap of $15 per UTC month. The page shows a budget line and the worst-case cost of the next question, and disables Send when the remainder is too small.
4. **Records.** `research.model_request` gains the chat features and the columns `includes_owner_data` and `owner_item_count` (research migration `chat`, number assigned at merge). It never records text.
5. **RD14, resolved for this chat only (Phase B, approved by the owner, built after Phase A and its reviews, shipped off until the owner turns it on):**
   - **What may be sent.** Only results the owner selects for one conversation, with these fields:
     - the catalogue test name;
     - the report's own position text;
     - optionally the value and unit, the printed range and the time in whole months;
     - the verification state;
     - optionally a 10-year age band.

     Never names, dates of birth, locations, titles, filenames, dates, device labels or unmapped names.
   - **Preview and consent.** The server builds the block. The owner previews it and consents for that conversation. Each turn must carry the preview hash.
   - **Server checks.** Every turn rebuilds the block and runs the pre-send check and an identifier scan.
   - **How the model may use it.** Only to choose and order papers. The block goes to the expand and re-rank steps only, never to the answer step (amended). The answer's sentences may not mention it. Software, not the model, shows what was shared.
   - **Provider.** ZDR, `data_collection: deny`, no fallbacks, and `only` providers without safety retention.
   - **Local log.** Each share is logged before sending in an insert-only local table (migration `ai_share`, number assigned at merge, plus a SQLite table). The log holds result IDs, field classes, attempts and serving providers, never values or a block hash.
   - **Off switch.** `chat.owner_data_enabled: false`, re-read on every request, plus a one-way "stop all sharing now" latch.

## Amendment (11 December 2026)

The health-safety and security design reviews of Phase B were held early. The lead adopted every finding (DESIGN-REV-01). Detail is in the design sections named.

| Finding | Change |
|---|---|
| HB-1, H1 | The owner block goes only to the expand and re-rank steps. The answer builder has no access to it, and a test asserts its absence from every answer body. The consent names the providers, re-sending and retries (up to 6 sends a question). The completion records attempts and providers (9.2, 9.4–9.6). |
| HB-2, CH-2, CH-3, CH-4 | New validator `cutoff-with-shared-test`; the shared box sits above the answer; owner-data refusal and abstention texts; revised consent and label; condition-naming search terms dropped and the rest labelled (9.2, 9.4) |
| CH-1 | Chat texts are the `ask.py` constants, including the decision refusal. "Not reviewed" becomes "Not checked by a person" (7.2) |
| HP-1–HP-5 | Page notice says the PC places the position; the report's printed flag is shown verbatim (new HEALTH-03B); new chart rows for unreadable ranges and units (1.1, 2.2, 4) |
| M1–M4, L1, L2, L10 | Hash over the exact prompt bytes with a domain-separated header; scan sources fail closed; caps and a character allowlist on printed fields; switches re-read per request and a stop-all latch; share tables kept through resets, `outcome_unknown`, no stored hash; ZDR list rules; canonical tokens (7.5, 9.1–9.7) |
| M5 | `includes_owner_data` allowed for `chat_expand`, `chat_rerank` and `nutrition_*` only, never `chat_answer`; a ledger failure stops further sends (7.6) |
| L8 | Migrations are named (`chat`, `ai_share`), numbered at merge. `0008` is already taken. |

## Amends

| Record | Change |
|---|---|
| [ADR-016](016-research-layer.md) | Decision 7: Ask AI becomes a multi-turn chat. RD12: the Ask AI daily cap of $1 becomes a questions cap of $3, with an optional $15 questions-month cap. RD14: resolved for the research chat only (decision 5). It stays open for every other use. |
| [ADR-002](002-local-first-privacy.md) | Phase B adds a scoped, consented, per-conversation egress of owner-selected result fields to OpenRouter |
| [ADR-005](005-medical-ai-safety.md) | Hosted inference may receive owner result fields in Phase B. The model may not assess them, and software renders them. |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Adds `SyncStore.daily_history`, `SyncStore.source_labels`, the `ClinicalStore` share methods and the additive `pending_model_count` under the same-contract rule. Adds `phi_local` migration `ai_share` and research migration `chat`, both numbered at merge. Adds the share tables to `maintenance.RESET_KEPT`. |
| [ADR-014](014-hosted-lab-crosscheck.md) | Same "log before send, insert-only" pattern for shares. The cross-check is unchanged. Its cost stays unrecorded (Q15). |
| [Project charter](../project/PROJECT_CHARTER.md) | This record is the separate owner approval for the Phase B data transfer |

## Alternatives

| Alternative | Why not |
|---|---|
| Health stats as client-side joins of existing routes only | Weekly and monthly activity would need dozens of status calls, and it would be slow on SQLite |
| A stored daily-totals table | A second copy that can drift. ADR-015 rejected it. A cache keyed by the change token gives the speed. |
| Token streaming of answers | Unvalidated text would be shown first |
| A separate chat page | The search, notices and consent already live on the Research page. A query cannot be carried between pages without storing it. |
| Conversation in `sessionStorage` | The browser may write it to disk, against the owner's "nothing stored" choice |
| Server-side conversation state | It stores questions. Stateless turns with tokens do not. |
| Chat cap separate from the Ask AI $1 (total $4 a day) | Two caps for one feature |
| Phase B with the model free to discuss results | Breaks the rule that only the report's own flags judge a result |
| Phase B on a local model (MedGemma, TASK-032) | Strongest privacy, but no verified runtime or quality yet. Revisit when TASK-032 has results. |

## Consequences

- Without a questions-month cap, $3 a day could use the whole $20 month in about 6–7 days (about 4 in the backfill month) and stop the paper summaries. The $15 questions-month cap keeps $5 for summaries.
- Restarting the dashboard ends open conversations.
- Phase B tells OpenRouter and one or more ZDR providers which tests the owner shared, and optionally their values, each time the owner asks. That is two steps with up to 3 attempts each, so up to 6 sends a question. Phase B's benefit is limited by design: shared data only steers paper choice, and the cut-off rule costs some answers.
- Lab cross-check spend is not on the page until a follow-up records it.
- One new contract method must be kept in parity across both backends.

## Decisions taken (lead decisions under owner approval)

The owner approved everything. The recommended answers are recorded as decisions HD1–HD15 in [HEALTH_PAGE_AND_CHAT §13](../architecture/HEALTH_PAGE_AND_CHAT.md#13-decisions-taken-lead-decisions-under-owner-approval-11-december-2026):

- `/health` labelled **Health stats**;
- activity over 12 weeks by default, or 12 months;
- zone time over 12 weeks with the current zones;
- the chat on the Research page, superseding Ask AI;
- one questions cap of $3 a day, and $15 a month inside the $20;
- 8 turns, with no token streaming;
- the chat on once reviewed;
- Phase B built after Phase A and shipped off, with the fields of §9.1 and relative months;
- the share log holding IDs and field classes;
- `only` providers without safety retention;
- the cross-check cost deferred.

The build-ready task graph is in §12.

## Rollback

| To undo | Do this |
|---|---|
| Health page | Remove the nav link and the router mount. There is no schema change. |
| Chat | `chat.enabled: false`. Ask AI keeps working. Research migration `chat` is kept. |
| Cap | `ask_daily_usd: 1.00` |
| Phase B | `chat.owner_data_enabled: false` (takes effect on the next request), **Stop all sharing now**, or revoke the Ask key. The share log is kept. |

## Acceptance

- Every `/v1/health/*` payload is identical on SQLite and PostgreSQL for the same synthetic data. The budgets in the design are met on PostgreSQL and measured on SQLite.
- At 320 and 1280 px, in light and dark themes:
  - missing, zero, out-of-range, non-numeric and machine-checked values each look different;
  - no due date is shown;
  - each section fails on its own.
- After three chat turns, no browser storage holds anything, and no table or log holds question or answer text. Reload clears the conversation.
- An edited history turn returns 409. A personal follow-up is refused. A cap returns 429 before anything is sent.
- In Phase A, two synthetic owners produce identical outbound traffic, and no `phi_local` connection is opened.
- Phase B:
  - the preview bytes equal the data section of every outbound request, on every attempt;
  - the block is absent from every answer request;
  - canary identifiers block the send, and an unreadable scan source gives 503;
  - sentences about shared data, including cut-off sentences about a shared test, are rejected;
  - the share is logged before sending, with attempts and providers;
  - the off switch returns 403 on the next request after the file changes, with no restart.
- Security, health-safety and code reviews pass with no open High.
