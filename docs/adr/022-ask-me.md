# ADR-022 · Ask me: a saved chat over the research library and the owner's own records

**Status** Accepted: owner approved at G1 on 12 December 2026, as relayed by the Engineering Lead: proceed, with the recommended answers. That approval takes the recommended answers to the remaining decisions in [ASK_ME §15](../architecture/ASK_ME.md#15-decisions-for-the-owner-lead-dispositions-askme-d2). Proposed on 12 December 2026. The owner's answers of 12 December 2026 are recorded below as G1 inputs. The lead's dispositions after the health-safety review (ASKME-D2) and the security review (ASKME-D3) are applied.

Revision: HS re-sign and security re-check applied, 12 Dec 2026 (ASKME-D4; map in ASK_ME §18).

Design detail: [Ask me](../architecture/ASK_ME.md). Base revision `1e09e0e` on `local/dashboard-overview`. It assumes the container platform of ADR-021 ([CONTAINER_PLATFORM](../architecture/CONTAINER_PLATFORM.md)), where `phi_local` is PostgreSQL everywhere.

## Context

On 12 December 2026 the owner asked for a new page: *"create a new page called Ask me so i can have all my conversations there, like a simple chatbot."* The research chat on `/research` stays as it is.

The owner's answers:

- **Model and egress.** OpenRouter, using only providers with zero data retention (the ADR-016 checks). Own data is opt-in for each conversation, and every conversation starts with it off. When it is on, only the data the question needs is sent: retrieve first, then send the smallest relevant excerpts. Identifiers (name, date of birth, address) and document images are never sent.
- **Data.** All four categories may be used:
  - blood results (values, units, report ranges and flags, dates);
  - Apple Health (activity, sleep, heart rate, blood pressure, body measurements, workouts);
  - medicines and supplements, logged doses and journal notes;
  - profile (age, sex, height, goals, training plan) and the text of medical documents.
- **History.** Conversations are saved encrypted in the local database. They are listed on the page and can be renamed, deleted one at a time or deleted all at once. They are included in encrypted backups. For this page only, this replaces the rule that follow-ups are not saved.
- **Cost.** "No limit": no app spending cap for Ask me, and the research caps stay for the other features (later the same day).
- **Key.** One shared OpenRouter key, copied from the existing `.env` into the system's secret store, serves every feature (AM-D1, overriding the recommendation of a separate key).
- **Access.** No login. The dashboard is used on this PC only.
- Commits stay local.

The project still supports research and education only. It does not diagnose, advise treatment or doses, or decide when a test is due. Ranges and flags come only from the owner's reports.

## Decision

1. **Page and storage.** A new page `/askme` with its own router `/v1/askme/*`, implemented in the package `src/api/askme/`. Conversations and turns are kept in `phi_local`:
   - New tables `health.askme_conversation`, `health.askme_turn`, `health.askme_setting` and `health.sharing_state` (migration `0013_askme`; research migration `0008_askme`).
   - Each row is sealed with AES-256-GCM, with associated data and a new key purpose `pg askme v1`.
   - Only IDs, ordinals, timestamps and revisions are stored in plain text.
   - Rows are deleted on request, one conversation or all of them. `phi_app` gets `MAINTAIN` on the two tables, so it can vacuum afterwards.
   - A deletion ledger on the `askme-ledger` volume (`src/api/askme/ledger.py`) is copied into every backup set. On restore it is applied as `phi_migrator` before `phi_app` can connect again. A ledger that is shorter than the manifest says, or missing, fails toward deletion (ADR-010).
   - The ledger MAC key is `derive_key(store-key, "askme ledger v1")`, a `KEY_PURPOSES` label. Each entry MAC covers a domain tag, the previous MAC and the entry. The head MAC sits inside the backup manifest's MAC. In disaster recovery the ledger is verified only after `store-key` is unwrapped. A `store-key` rotation re-MACs the chain, and older sets verify under their own key.
   - Before any reset that deletes conversations is queued, `ALL <time>` is appended to the ledger; if that fails, the reset is refused.
   - Share-log consent and sharing rows carry `model = 'none'`, `provider_policy = 'none'`, no question characters and no items, enforced by CHECK.
   - Turns are never indexed.
2. **Retrieval over own data: hybrid, all on the PC.**
   - Structured, minimised queries through the existing store contracts cover results, Apple Health aggregates, medicines and profile.
   - Semantic search covers journal notes and document text only. Document text comes from the text layer (`pdftotext -layout`) or from Tesseract OCR, both run by the secret-less, internal-only `ocr` service (ADR-021). The dashboard sends the decrypted bytes from memory, writes no temp file and treats the returned text as untrusted: size caps first, then the full redaction pipeline. The index pass yields to interactive imports. OCR'd text is labelled as possibly misread.
   - Text is embedded with the local e5-large model, the same model that research search already loads. Indexing runs in the dashboard, not in a `health-worker` slot, because only the dashboard is on `ocr-net` and holds the model.
   - Report header and footer lines are dropped before indexing and are never embedded or stored: lines repeated on 2 or more pages (fuzzy), page 1 up to the later of the first result line or non-empty line 12, and the last 6 non-empty lines of the last page when no repeated footer is found. These rules are defence in depth; identifier matching, label redaction and the fail-closed re-scan stay mandatory.
   - The vectors and chunk text are sealed in `phi_local` (`health.askme_chunk`, key purpose `pg askme index v1`). They are searched in the dashboard process, and the chunks are deleted with their source by foreign-key cascade.
   - **No owner data goes to Qdrant.** No hosted embedding API is used.
   - The research worker never reads `phi_local`.
3. **One hosted call a turn.**
   - The step is `askme_answer`, using `anthropic/claude-sonnet-5.5` through the ADR-016 provider policy: `zdr`, `data_collection: deny`, `require_parameters`, and a model refused if any of its ZDR endpoints has safety retention.
   - The request also carries `only` (the model's ZDR endpoints without safety retention) and `allow_fallbacks: false`. It carries no fallback models. The dashboard fetches the ZDR and price lists itself.
   - The call sends the question, at most 4 earlier turns of this conversation, up to 8 public abstracts and, when own data is on, an owner-records block. The block is built by software from allowlisted fields within per-category limits. No date is sent.
   - Paper choice is local (hybrid search and reciprocal rank fusion). Ask me has no hosted expand or re-rank step.
4. **Identifiers.**
   - The question, the block and the history pass an identifier scan before sending, and the scan's sources fail closed.
   - Document and journal categories are unavailable until the profile holds a name and a date of birth to remove.
   - Every owner identifier matches regardless of length: under 6 characters as a whole token, 6 or more as a whole folded string. The only exception is a document title that is a catalogue test name (such as "Hemograma") inside the typed question.
   - In document text and journal notes, known identifiers and their recorded variants are replaced with `[removed]`. So are labelled header fields (PT, EN and ES labels) and long number runs. OCR text is also matched with OCR-tolerant rules. Any item that still matches after that is withheld.
   - Owner-listed "never send" words are added to the scan.
   - Names, dates of birth, addresses, document titles, filenames, device names and images are never in the allowlists. Age and sex are sent only when the owner ticks them (off by default).
5. **Consent, preview and receipt.**
   - Turning on own data globally needs the global consent dialog, which includes the per-conversation consent text; the consent version binds both texts. That change, and each per-conversation change, is written to the share log. Ask me and the Health page show "Own data was turned on at <time>" from the newest global switch-on until the owner acknowledges it.
   - By default, every own-data turn shows the exact question, earlier turns and block before sending. The send is bound to a single-use preview ID with a stored hash, which expires after 10 minutes. The request is rebuilt on send.
   - Each saved turn keeps a sealed receipt of what was sent. Software renders the records shown with an answer from that receipt.
   - A share log, insert-only and without content (`health.ai_share_log` and `health.ai_share_completion`), records categories, counts, attempts, providers and consent changes. It survives conversation deletion and resets.
   - **Stop all sharing now** is persisted in `health.sharing_state` and survives restarts. Ask me re-reads it on every owner-data request and treats a failed read as stopped. It can be cleared only by a confirmed **Resume sharing** (fixed dialog text), which is logged.
6. **Question rules.**
   - In both modes, questions that ask the software to decide for the person (whether to start, stop, change or take something) or when to act or test are refused on the PC, so nothing is sent.
   - Own data off: the research chat's full pre-send check applies (EXT-18 and SF-2 included), and personal questions are refused with a pointer to the switch.
   - Own data on:
     - Identifiers, contact details and other people's health details still block the question.
     - The owner's own values, dates, conditions, medicines and doses are allowed by their consent: EXT-18 and SF-2 do not block, and the medicine notice stays.
     - Dose, schedule, test-timing, treatment-choice, risk-of-condition and new diagnosis questions are refused on the PC, so nothing is sent.
     - "Is this normal" questions are answered from the report's printed range and flag only. When no range is printed, a fixed text says so.
7. **Answer.**
   - The answer has two separately validated sections:
     - **"Your records say"** cites `R` refs. Its numbers, dates, ranges and flags must appear in the cited records, and conditions are quoted as recorded. It may not use judgement, cause, diagnosis, calculation or position wording beyond the report's own flag, and each sentence stays within one category group.
     - **"Research says"** cites `P` refs and keeps the Ask AI validators. It uses no second person, no owner values, and no cut-offs for a test that is in the records. A fixed separator line stands between the two sections.
   - Software shows the cited records with their source document and date, and the date the answer was written.
   - The answer carries an AI label. Output is plain text only, with no links, bare domains, phone numbers, images or markdown. The existing content security policy, which loads no images, is not relaxed.
   - The prompt is `askme_v1` (draft 2 in ASK_ME Appendix A). It needs health-safety re-signing before build.
8. **Cost: no app limit** (owner, 12 December 2026: "no limit").
   - `askme_answer` is in its own uncapped spend group. It is not counted against the research caps, which stay for the other features.
   - Every attempt and its cost are recorded in `research.model_request`, without paper IDs for `askme_answer`. The ledger-failure latch still applies.
   - Ask me spend for today and this month is shown on the Ask me page and in the Health page AI usage card.
   - The spend bound is the key-side limit at OpenRouter. The page says so when the key has no limit, and warns without blocking when more than $2 is spent in an hour.
   - A rate bound, not a spend cap, stays: at most one send every 5 seconds and 60 an hour, configurable, stored only in `askme_setting` in `phi_local`. 402 and 429 replies are not retried for Ask me.
   - The per-turn size bounds stay (ASK_ME §9.2). They are quality and safety bounds, not spend caps.
   - Key: Ask me uses an optional `askme` secret if one is set, otherwise the shared key. A secret file that is present but unreadable means refuse, with no other fallback.
9. **Switches.**
   - `askme.enabled` and `askme.owner_data_enabled` in `research-ui.json` on the `config-ui` volume are re-read on every request, and both default to off.
   - The per-conversation own-data flag is stored server-side.
   - The persisted **Stop all sharing now** latch also stops Ask me.
   - A key change shows a banner with the key's label and date.
10. **Access.** There is no login (owner, 12 December 2026). The dashboard is used on this PC only. The `/v1/askme` routes keep the existing loopback bind and the Host and Origin checks. The dashboard runs as one process.

## Amends

| Record | Change |
|---|---|
| [ADR-016](016-research-layer.md) | RD14 resolved for Ask me by the owner (12 Dec 2026). Decision 7's "nothing is stored" does not apply to Ask me, which stores conversations encrypted in `phi_local`, never in `phi_research`. Decision 10 is unchanged: questions and AI text never reach Qdrant. `model_request.item_ids` stays empty for `askme_answer`, enforced by a CHECK. |
| [ADR-018](018-health-page-and-research-chat.md) | Decision 2 ("conversation exists only as page memory") and HB-1 ("block never reaches the answer step") apply to the research chat only. In Ask me the answer step receives the block and may restate it, but not judge it. The rejected alternative "a separate chat page" is adopted for Ask me at the owner's request. Phase B of the research chat (CHATB) is shelved (AM-D6). The `ai_share_*` tables of §9.6 are built here with the feature `askme` and a `consent` step. **§9.7:** the stop latch is now persisted, is read from the database on every Ask me owner-data request, and can be cleared by a confirmed, logged route. |
| [ADR-020](020-health-record-extensions.md) | The statements that medicines and medicine names are never shared with AI (§3.6 Phase B row, §5.3 rule 4) remain for the research chat and nutrition. Ask me may send medicines, doses and journal notes under its own rules (ASK_ME §4). |
| [ADR-021](021-container-platform.md) | Ask me relies on the `askme-ledger` volume and the restore order of CONTAINER_PLATFORM §7.3 and §7.5, the secret-less `ocr` service on `ocr-net` (`/v1/text`, `/v1/ocr`; its own tmpfs, so the dashboard writes no temp file), a background priority in the `api.ocr_service` client, the `config-ui` volume for the switches, the reset path appending to the ledger before a conversation-deleting reset, and the `askme` secret. Indexing runs in the dashboard, so the `askme.reindex` slot on `health-worker` is not used. |
| [ADR-002](002-local-first-privacy.md) | New scoped egress exception: Ask me turns to `openrouter.ai`, carrying owner-record excerpts only with per-conversation consent |
| [ADR-005](005-medical-ai-safety.md) | Hosted inference may receive and restate owner data in Ask me. It may not interpret it: validators and labels apply, and software renders the cited records. |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | New tables and key purposes. `ai_share_log`, `ai_share_completion` and `sharing_state` are added to `RESET_KEPT`, and a new reset scope `askme` is added. Ask me exists on PostgreSQL only; SQLite gets 503. Decision 6 is upheld: no private data in Qdrant. |
| [ADR-010](010-backup-deletion.md) | First implementation of a deletion ledger, for Ask me conversations, carried in every backup set and applied before a restored database is exposed. A reset that deletes conversations also writes it. |
| [ADR-001](001-qdrant.md) | No change. Owner data is not indexed in Qdrant. |
| [Project charter](../project/PROJECT_CHARTER.md) | Once approved, this record is the separate owner approval for this data transfer |

## Alternatives

| Alternative | Why not |
|---|---|
| Owner data in a separate Qdrant collection, as the brief suggested | Forbidden by ADR-015 decision 6 and LOCAL_STORAGE §5.1 ("a separate collection in the same instance is not enough"). The index client rejects non-`public_` names. Qdrant also stores vectors and payloads unencrypted at rest. |
| A second, private Qdrant instance | Allowed, but it adds a service, key, volume and backup for a few thousand vectors. Vectors would be unencrypted at rest (inversion risk), and deletion would have to propagate across two stores. |
| Structured queries only | Journal notes and document text could not be searched by meaning |
| Indexing in the `askme.reindex` slot on `health-worker` | `health-worker` is not on `ocr-net`, and joining it would widen who can reach the parser service. The dashboard already loads the model. Revisit if a timed rebuild of 100 synthetic scans exceeds its budget. |
| PDF tools inside the dashboard | A parser exploit would reach `store-key` and `phi_app`. They run in the secret-less `ocr` service instead (ADR-021). |
| A model choosing tools to fetch records | The model, not software, would decide what leaves the PC. It cannot be previewed, it allows injection-driven over-fetching, and it needs more round trips. |
| Hosted expand and re-rank as in the research chat | Up to 6 sends a question carrying owner context, against 3. Local search is multilingual and benchmarked. |
| Ask me inside the shared questions caps, or with its own app cap | The owner chose no app limit. Sharing the caps would also let Ask me pause the research chat and the summaries. |
| A separate Ask me key (recommended) | The owner chose one shared key. The code still accepts an optional `askme` secret. |
| Login on the dashboard | The owner declined. The dashboard is used on this PC only, behind loopback, Host and Origin checks. |
| Block, never redact, document text that holds identifiers | Every report header holds the name, so document text would be unusable. Header zones are dropped and known identifiers redacted, followed by a fail-closed scan. |
| Store conversations in browser storage | Not covered by the database encryption or backups. Readable by any script on the origin. |

## Consequences

- OpenRouter and one ZDR provider (currently Google Vertex or Amazon Bedrock for Sonnet 5.5) see the question, earlier turns and, when it is on, record excerpts, on every own-data turn, up to 3 attempts each. OpenRouter states that it samples prompts for anonymous categorisation and screens all traffic, ZDR included, for CSAM. This PC cannot verify retention.
- Saved conversations hold the owner's health questions and excerpts. They are encrypted in the database and in backups. After deletion they remain in older backups until retention removes them: 7 daily and 4 weekly backups, and manual and pre-migration backups until the owner removes them.
- The dashboard process loads the e5 model and holds the sealed owner vectors in memory while Ask me is on. It parses no PDF: while indexing it sends decrypted document bytes from memory to the secret-less `ocr` service, yielding to interactive imports. A parser exploit there can read only the PDF it was sent and return wrong text, which is capped, redacted and re-scanned before anything is sent.
- OCR'd text may contain misread characters, including digits. It is labelled as such, and identifiers in it are matched with OCR-tolerant rules.
- Answers are in English in v1, because the validators are English (AM-D5).
- With no app cap and one shared key, Ask me cost is bounded only by the rate bound and the key-side limit at OpenRouter. Reaching that limit also pauses Ask AI, the research chat, the summaries and the lab cross-check. A key without a limit has no spend bound, and the page says so.
- With no login, any local process that can forge the Origin header can call the routes (the residual risk already accepted under ADR-012).

## Rollback

| To undo | Do this |
|---|---|
| Own data in Ask me | `askme.owner_data_enabled: false` (takes effect on the next request), **Stop all sharing now** (persisted), or switch off one conversation |
| Ask me sending | `askme.enabled: false`. Saved conversations stay readable and deletable, and nothing is sent. |
| Provider side | Revoke or limit the key at OpenRouter. With the shared key this also stops every research AI feature. Setting an `askme` secret separates them. |
| Owner index | Delete the rows from `health.askme_chunk` (System page **Rebuild Ask me index**, or disable it). The index is derived. |
| Everything | Remove the nav entry and the router mount. A forward migration may drop the Ask me tables only with the owner's agreement. The share log and the ledger are kept. |

## Acceptance

- With own data off, outbound traffic is identical for two synthetic owners, and no `phi_local` read of records happens.
- With own data on:
  - on every attempt, the user message without abstracts equals the preview, and a reused, expired or other-conversation preview ID is refused;
  - a canary name or variant, date of birth, address, record number, physician, title, filename, device label or never-send word blocks or withholds before sending, in typed and OCR-noised synthetic Portuguese headers;
  - without a recorded name and date of birth, the document and journal categories are unavailable;
  - an unreadable scan source returns 503 with nothing sent.
- Every validator trap in ASK_ME §12 is rejected. Self-decision, self-timing, diagnosis, risk, dose and test-timing questions are refused with nothing sent. "Fatigue due to iron deficiency" is not refused as test timing, and a "safe, given what I logged" dose question is refused.
- Deleting a conversation removes its rows. A restore of an older backup does not bring it back, and a truncated or missing ledger fails toward deletion. After a reset of Ask me, a restore of an older set shows no conversations. Deleting a journal entry or document removes its chunks.
- Stopping sharing survives a restart, and a stop recorded in the database is honoured on the next owner-data request. Resuming needs a confirmed request, and both changes are logged. Turning on own data globally without consent is refused, and the "turned on" notice shows until acknowledged. A consent row with any model, policy, question or item value is refused by the database.
- Document indexing uses a fake OCR service in tests, and no file appears under the dashboard tmp paths during an index pass.
- No owner data, question or answer is in Qdrant, `phi_research` (including paper IDs), logs or browser storage. The page renders model text with `textContent` only, and no remote link or image appears.
- The request body carries `only` and `allow_fallbacks: false`. A tampered prices or ZDR file from the worker is ignored.
- `askme_answer` is never refused by an app cap and is never counted in the research caps. Its cost is recorded per attempt and shown for today and this month. The rate bound returns 429, and 402 and 429 are not retried.
- At 320 and 1280 px, in light and dark themes, these states work: off, no key, key without a limit, key limit reached at OpenRouter, key changed, rate bound, sharing stopped, storage unavailable, own data on and off, the consent dialog, preview, and receipt.
- Security, health-safety and code reviews pass with no open High.
