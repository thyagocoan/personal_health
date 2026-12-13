# ADR-016 · Public research layer, daily literature update and AI help

**Status** Accepted by the owner on 11 December 2026 (G1), revision 2, with the recommended answers to RD1–RD13. RD14 (owner health data with research AI) stays open and needs its own design and consent.

Design detail: [Research layer](../architecture/RESEARCH_LAYER.md). Base revision `58bef77` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

The owner asked for:

- Qdrant-backed semantic search over research documents;
- a daily job that finds new studies about the topics they track;
- more repositories, including preprint servers;
- OpenRouter as the model provider, with the owner funding credits.

[ADR-015](015-postgresql-qdrant-local-storage.md) set up a public-literature Qdrant instance and a separate `phi_research` database. It deferred the corpus, the model and the daily update to this record.

The product supports research and education. The layer helps the owner read publications and prepare questions for a clinician. It does not interpret the owner's results, advise treatment or doses, or decide when a test is due.

Every literature query and every model prompt that leaves the PC reveals its subject.

## Decision

1. **Sources now.**
   - PubMed, including Cochrane reviews.
   - Europe PMC for licence and open-access status.
   - ClinicalTrials.gov.
   - medRxiv and bioRxiv whole daily feeds, matched locally.
   - Crossref retraction notices.
   - OpenAlex by DOI, for retraction, licence and journal flags.

   All are keyless and need no email. Later: PMC open-access full text for every new open-access item (never on demand), arXiv for activity and sleep topics, and OpenAlex discovery. Not recommended: Semantic Scholar, Unpaywall, CORE and DOAJ. WHO IRIS is limited to manual curation. Metadata and abstracts are stored for private local use and never exported. Preprints are labelled "Preprint: not peer reviewed" everywhere.
2. **Daily job, not an LLM agent.** A deterministic scheduled Python job. No model chooses queries or acts on fetched text.
3. **Query privacy rule.**
   - Outbound queries are repository constants covering the whole test catalogue plus a fixed activity and goal vocabulary, every day.
   - Preprint feeds are fetched whole, and AI summaries are written for every new paper.
   - The job never reads `phi_local`. Requests carry no email or account key.
   - Tracked tests affect only local ranking in the dashboard.
4. **Index unreviewed items, labelled** "Not curated" ("Added automatically; nobody has checked it for quality or relevance."; renamed from "Not reviewed" on 11 Dec 2026, so it is not read as a peer-review statement). Retracted and withdrawn items leave results.
5. **Embeddings.** `intfloat/multilingual-e5-large`, 1024 dimensions, MIT licence.
   - The corpus is embedded in bulk through OpenRouter on a zero-data-retention endpoint.
   - Questions and daily items are embedded locally with the same model through fastembed. The local model is also the offline fallback.
   - Hosted vectors are used only after a parity gate against the local model.
   - Search never sends the question anywhere.
6. **AI summaries.**
   - `anthropic/claude-haiku-5.5` summarises every new paper and extracts appraisal facts from public text only.
   - Every request sets `zdr`, `data_collection: deny` and `require_parameters`, with no fallback model.
   - A schema, numerical-fidelity checks and blocked-phrase validators apply, and the output gives no doses.
   - Labelled "AI-written summary of a public paper. Not checked by a person." (wording amended 11 Dec 2026 after the RESEARCH-09 health-safety review, so "not reviewed" is not read as a peer-review statement). AI text is never indexed.
7. **Ask AI.**
   - Only on an explicit click, the typed question goes to OpenRouter, after a local check for personal values.
   - Uses: query expansion and re-ranking (Haiku 5.5), and a cited, abstaining draft answer (Sonnet 5.5) over public abstracts.
   - Nothing is stored except counts and cost.
   - Owner health data in prompts is out of scope (RD14).
8. **Cost control.** Model IDs and caps live in config: $2 a day for the research job and $20 a month for all capped model spend. The original $1 a day for Ask AI is superseded: [ADR-018](018-health-page-and-research-chat.md) made one questions cap of $3 per UTC day and $15 per UTC month, shared by Ask AI and the research chat (the nutrition AI features of [ADR-019](019-nutrition-meal-planning.md) are in the same group). These are the code defaults in `research/spend.py` (`Caps`). Ask me ([ADR-022](022-ask-me.md)) is outside every app cap; only the key-side limit at OpenRouter bounds it. Two dedicated OpenRouter keys with key-side limits. Estimated $7–8 a month steady state, plus about $26 once for backfill summaries.
9. **Use.** A local research page, and a topic-only collapsed card in each test's explanation, identical for every value. A fixed "Public research, not advice" notice everywhere.
10. **Separation.** `phi_research` roles have no rights on `phi_local`, and `phi_app` has none on `phi_research`. Marks, questions and AI text never reach Qdrant.

## Amends

| Record | Change |
|---|---|
| [ADR-002](002-local-first-privacy.md) | Scoped egress exception: seven allow-listed hosts carrying constant queries, identifiers, date windows, public text and, on click, the owner's question |
| [ADR-005](005-medical-ai-safety.md) | Hosted inference on public research text, with validators, labels and abstention. Local-first remains for personal data. |
| [ADR-014](014-hosted-lab-crosscheck.md) | Same provider policy, but separate keys and a separate feature. The lab-report scope is unchanged. |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Resolves D7. Adds `study_type` to the payload allowlist. The LOCAL_STORAGE §5.3 review gate becomes a label. §5.4 "hybrid not possible" no longer holds when the same open model runs hosted and locally behind a parity gate. |
| [ADR-001](001-qdrant.md) | Collection `public_literature__me5l1024__v1` behind the alias. Lexical fallback through PostgreSQL. |
| [ADR-009](009-evidence-provenance.md) | Provenance per item and per summary (model, prompt version, basis, cost). Population appraisal limited to tags and labelled machine extraction. |

## Alternatives

| Alternative | Why not |
|---|---|
| LLM agent choosing searches | Leaks context into queries; non-deterministic; injectable by fetched text |
| Queries from the owner's tests | Discloses serology, PSA and similar tests to third parties |
| Review before indexing | 52–820 high-evidence items a year per topic were measured, across 119 topics |
| On-demand summaries or full text | Reveals which papers the owner reads. Uniform processing costs about $1–2 a month. |
| Hosted-only embeddings (`bge-m3`, Qwen3, OpenAI, Gemini) | Every search would send the question; no offline path |
| All-local `multilingual-e5-small` | Kept as the fallback. Smaller model, and the corpus build runs on the CPU. |
| Semantic Scholar, Unpaywall, CORE | Restrictive or terminable licence, a mandatory email, or registration; OpenAlex covers the needed fields |
| Sonnet or Opus for summaries | 20–40 times the cost for a fixed, validated extraction task |

## Consequences

- Seven services see the PC's IP address and a fixed daily pattern. OpenRouter and its zero-retention providers see public paper text daily, and owner questions when Ask AI is used.
- An estimated 45–60 articles and 10–20 preprints a day; about 160 MB a year including summaries.
- New dependencies: fastembed and its packages, and a 2.24 GB local model.
- AI summaries can still be wrong. Labels, validators and the abstract shown beneath them limit that.
- The job runs as the owner's Windows user (residual risk RT3).
- Abstract and preprint rights rest with publishers and authors. The design relies on private use.

## Rollback

| To undo | Do this |
|---|---|
| AI only | Set `ai.enabled: false`, or revoke the two OpenRouter keys. Saved summaries stay readable, or are deleted with `research_daily purge-ai`. |
| The whole layer | Disable the task. Set `enabled: false` in `research-ui.json`. Delete the alias and collections, and drop `phi_research` and its roles. |

`phi_local` is unaffected in both cases.

## Acceptance

- **Requests.** A fake transport shows that every request goes to an allow-listed host with constant or returned parameters. Two synthetic owners produce identical traffic, including to OpenRouter. No canary appears, and no `phi_local` connection is opened.
- **Provider policy.** Every OpenRouter call carries the zero-retention provider block. A model without a ZDR endpoint is refused. Caps stop calls and queue work.
- **AI validation.** Validators reject planted traps: invented numbers, doses, second person, advice phrases, injections and a missing preprint label.
- **Ask AI.** Sends nothing without the click and blocks value-bearing questions. Its answers cite or abstain.
- **Embeddings.** The parity gate passes before hosted vectors are written. The local model loads offline.
- **Index and corrections.** Re-runs are idempotent. A retraction from any of the three signals removes the item from results. Qdrant holds only allow-listed public payloads.
- **Retrieval.** The Portuguese and English benchmark meets the thresholds frozen in RESEARCH-10.
- **Browser.** At 320 and 1280 px the notices, preprint labels and AI labels show, and cards are identical across values.
- **Reviews.** Health-safety and security reviews pass.
