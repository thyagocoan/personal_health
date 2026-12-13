# Research layer: public literature, daily update, local search and AI help

**Status** Proposed · 11 December 2026, revision 2 (more repositories; OpenRouter as the model provider). Awaiting owner approval (G1). Decision record: [ADR-016](../adr/016-research-layer.md).
**Base** `58bef77` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December. STORAGE-01 is built (`compose.local-health.yaml`, `infrastructure/local-health/`). `src/api/localdb/` does not exist yet.
**Depends on** [Local storage LLD](LOCAL_STORAGE.md) STORAGE-01 to STORAGE-05. Wiring and UI also wait for STORAGE-10 to STORAGE-12.

Conventions: `<profile>` is the private profile directory. `<research-home>` is a new directory, by default `%LOCALAPPDATA%\PersonalHealthResearch`. DDL is illustrative. Figures are estimates unless marked measured. Prices are OpenRouter list prices read from its public API on 11 December 2026, in US dollars per million tokens.

## 0. Summary

| Owner intent | Design |
|---|---|
| "Qdrant for semantic search and research documents" | Public abstracts, preprints and trial records are chunked, embedded and indexed in the existing public Qdrant instance. The authoritative text lives in `phi_research`. |
| "to help me decide about my health" | The layer helps the owner read research and prepare questions for a clinician. It never interprets the owner's results, ranks papers by the owner's values or advises action. |
| "an agent that will daily search for new documents and scientific studies" | A deterministic daily job, not an LLM agent. It runs fixed public queries and downloads whole preprint feeds, then de-duplicates, records provenance, study type and retractions, indexes, and writes AI summaries. |
| "extend to more clinical and scientific research repositories like arXiv and more" | Six sources now: PubMed (with Cochrane reviews), Europe PMC, ClinicalTrials.gov, medRxiv and bioRxiv, Crossref retraction notices, and OpenAlex. Open-access full text, arXiv and five others come later or are declined (section 1). |
| "I'm happy to use OpenRouter as model provider… I will guarantee credits" | OpenRouter, with zero data retention, embeds the corpus in bulk, summarises every new paper and extracts appraisal facts. On an explicit click it can expand, re-rank and draft an answer to a typed question. Search itself stays local, and a local model of the same family is the fallback. |

Two places where this design is narrower than the request, each explained below:

- **Topics are not derived from the owner's tests for outbound queries** (section 2).
- **The owner's typed question goes to OpenRouter only when the owner presses "Ask AI".** Ordinary search never sends it (section 6).

## 1. Sources and rights

Checked online on 11 December 2026. The [references](#12-references-checked-11-december-2026) list the URLs.

**"Keep current"** gives the daily request estimate and the main maintenance cost.

### 1.1 Included now

| Source | What it adds | API and limits (verified) | Terms and licence (verified) | May store | Keep current |
|---|---|---|---|---|---|
| **PubMed E-utilities** | Peer-reviewed articles with MeSH terms, publication types and correction links. Cochrane reviews are included: 354 *Cochrane Database Syst Rev* records entered in the last year (measured). | `eutils.ncbi.nlm.nih.gov`. 3 requests/s without a key, 10 with one. `tool` and `email` asked "for distributed software". `esearch` with `datetype=edat` works (live). | NLM does not claim copyright in abstracts; publishers or authors may. Credit "Courtesy of the U.S. National Library of Medicine". Do not imply endorsement. | Metadata and abstracts, local and private | About 300 requests a day. Topic queries need review if PubMed syntax changes. |
| **Europe PMC REST** | Licence and open-access flag per PMID; later, open-access full text and other preprint servers | `www.ebi.ac.uk/europepmc/webservices/rest`, API 6.9 (live). Fields include `license`, `isOpenAccess`, `pubTypeList` and `source` (`PPR` for preprints). Staff forum: 10/s per IP. | EMBL-EBI: no restriction beyond the data owner's; respect third-party rights; attribution expected. The official Europe PMC terms page returned 403. | Licence and flags | Fewer than 5 batched requests a day |
| **ClinicalTrials.gov API v2** | Registered trials and their status | `clinicaltrials.gov/api/v2`, version 2.0.5. `query.term`, `filter.advanced` with `AREA[...]RANGE[...]`, `filter.ids`, `pageSize` up to 1,000. Rate limit not published (secondary sources: about 50/min). | Archived terms: credit the source, keep data current, show the processing date. The live page could not be read. | Trial summary fields | About 120 requests a day |
| **medRxiv and bioRxiv** (`api.biorxiv.org`) | Health and biology preprints, often months before publication | `details/{server}/{from}/{to}/{cursor}`, 30 records a page, with fields `license`, `abstract`, `version`, `published` (live). **The API has no keyword search, so the job downloads the whole daily feed and matches topics locally.** This sends no topic at all. Measured 1–10 Dec 2026: medRxiv 608 records, bioRxiv 2,504. No rate limit or terms are stated on the API page. | Licence per preprint. Sample of 30 medRxiv records: `cc_by` 9, `cc_no` 9, `cc_by_nc_nd` 6, `cc_by_nd` 3, `cc_by_nc` 2, `cc0_ng` 1. | Metadata and abstract | About 12 requests a day at 1/s. Moderate parser upkeep. |
| **Crossref REST** | A second retraction and correction signal, which includes the Retraction Watch data | `api.crossref.org/works?filter=update-type:retraction,from-created-date:…,until-created-date:…` returned 87 notices for one week (live). Public pool: 1 query/s, concurrency 1. The polite pool needs an email. | "Almost none of the metadata is subject to copyright"; some abstracts may be. Only notice metadata is used. | Notice DOIs and target DOIs | 1–3 requests a day, topic-free |
| **OpenAlex** | Retraction flag, open-access licence and location, journal flags (`is_in_doaj`, `is_suspected_hijacked`, `listed_in`) by DOI | `api.openalex.org`. Data is CC0. Without a key, a $0.10 daily budget is shared per IP. A filter request costs $0.0001; a search costs $0.001 (live headers). A free key gives $1 a day but needs an email. 10 requests/s without a key. | CC0, "no non-commercial carve-out" | All fields used | About 3 requests a day (50 DOIs each). A 60,000-item backfill needs about 1,200 requests ($0.12), so it spans 2 days without a key. |

### 1.2 Later, or not recommended

| Source | What it would add | Finding | Recommendation |
|---|---|---|---|
| **PMC Open Access subset (full text)** | Methods, sample sizes and limitations for better AI summaries | Automated retrieval only through Cloud, OAI-PMH, E-utilities or BioC. OAI-PMH: base `pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/`, set `pmc-open`, 3 requests/s, no concurrency, and outside 05:00–21:00 US Eastern on weekdays for more than 100 requests. Licence varies per article. | **Phase 2.** Fetch full text for every new open-access item in scope, never on demand, because on-demand fetching would reveal what the owner reads. About 20 a day. |
| Europe PMC preprints from other servers | Research Square, SSRN and others | A live count found 281 "ferritin" preprints in a year, mostly Research Square | Later, after medRxiv volumes are seen |
| **arXiv** | Methods papers: wearables, sleep signals, models | Metadata is CC0. One request every 3 s, one connection. Most e-prints may be used for personal research but not redistributed. Low yield: "sleep duration" appears in 57 arXiv abstracts in total, against 2,995 PubMed records in one year (measured). | Later, for the activity and goal topics only |
| OpenAlex discovery (Portuguese and Latin American literature) | Works outside PubMed; 58 Portuguese works mentioning "ferritina" in a year (measured), with mixed quality | 119 topic searches cost about $0.12 a day, above the keyless budget, so a free key and therefore an email are needed | Later, under the RD9 email rule |
| Semantic Scholar | Citation graph and TLDRs | Licence agreement can be terminated at AI2's discretion, bars redistribution, requires attribution; data under CC BY-NC or ODC-BY; 1 request/s with a key | Not recommended; OpenAlex covers the useful parts |
| Unpaywall | Open-access locations | Email parameter mandatory; 100,000 calls a day (search snippet of the official page) | Not needed; OpenAlex carries the same open-access fields without an email |
| CORE | Repository full texts | Registration, an API key and an eligibility check; terms page returned 403 | Not now |
| DOAJ | Open-access journal articles | 2 requests/s; metadata licence not stated on the API page | Not needed; OpenAlex `is_in_doaj` covers journal checks |
| WHO IRIS | WHO guidelines and reports | WHO publications are CC BY-NC-SA 3.0 IGO (attribution, non-commercial, share-alike, no endorsement). The IRIS site returned 403 and its API is unverified. | Manual curation of chosen WHO guidelines only |
| MedlinePlus | Public-domain test reference pages | 85 requests/min; health topic and medical test text is public domain | Later, monthly, if wanted |
| SciELO, LILACS | Portuguese-language journals | Not evaluated | Later; possibly through OpenAlex |

**Rights classes** per item: `public_domain`, `open_cc` (any Creative Commons licence), `abstract_only` (no open licence), `preprint_licence` (the server's licence string), `registry`. Every class stores metadata and abstract for local, private use. Nothing is exported or published. The class governs phase-2 full text and what may be sent to OpenRouter (section 6.4).

**Preprints.** Every preprint shows **"Preprint: not peer reviewed"**: in search results, item views, topic cards, AI summaries and AI answers that cite it. Its `published` field, or the `pubs` endpoint, links it to the journal version. When a journal version exists it is shown first, and the preprint becomes "Earlier preprint version".

## 2. Topics and the query privacy rule

### 2.1 Topic set

| Origin | Keys | Count | Source of truth |
|---|---|---|---|
| Lab catalogue | `exam:<key>` for every key in `clinical_exams.EXAM_GROUPS`. Panel keys map to their group. | 107 keys in 13 groups (counted 11 Dec) | Repository |
| Activity vocabulary | `activity:<type>`: run, walk, cycle, swim, strength, hiit, yoga | 7 | Repository |
| Goal vocabulary | `goal:<metric>`: steps, exercise minutes, active energy, sleep duration, distance | 5 | Repository |
| Custom | Owner-added MeSH descriptors | 0 in this build | Deferred (RD2) |

`src/api/research/topic_queries.json` holds, for each topic, a PubMed query, a ClinicalTrials.gov query and a `local_match` list. The list is a set of title and abstract terms used to tag preprint-feed records locally.

```json
{"version": "2026-12-11.1",
 "scope": {"pubmed_filter": "(systematic review[pt] OR meta-analysis[pt] OR randomized controlled trial[pt] OR guideline[pt] OR practice guideline[pt]) AND humans[mh]",
           "languages": ["eng", "por", "spa"],
           "preprint_servers": ["medrxiv", "biorxiv"]},
 "topics": {"exam:ferritin": {"label": "Ferritin", "group": "iron",
                              "pubmed": "ferritins[mh] OR ferritin[tiab]",
                              "ctgov": {"query.term": "ferritin"},
                              "local_match": ["ferritin", "ferritina"]}}}
```

### 2.2 Rule

1. **Queries are constants.** Every outbound query is built from `topic_queries.json`, the fixed scope, a date window and fixed parameters. Enrichment requests carry only identifiers that the services themselves returned. No request is built from owner data.
2. **Uniform coverage.** All enabled topics are queried every day whether or not the owner has results for them. Preprint feeds are downloaded whole, so they reveal no topic. The owner may disable whole catalogue groups.
3. **No identifiers.** `tool=phi-research`, a generic User-Agent, no email, no NCBI key, no OpenAlex key and no cookies (RD9).
4. **No owner data in the job.** The job cannot reach `phi_local` (section 7). Tracked tests matter only inside the dashboard, for local ranking and the "My tests" filter.
5. **Uniform AI.** The job summarises every new in-scope item, so the model provider learns nothing about which papers the owner reads.
6. **Questions stay local** unless the owner presses "Ask AI" (RD11).

**Why not derive queries from tracked tests.** The catalogue includes HIV, hepatitis and syphilis serology, PSA and hormone tests. A daily query set equal to "the tests this person has had", tied to an IP address, would disclose exactly that. Changes to the set would disclose new tests. Uniform coverage costs about 450 requests a day and about 100 MB a year.

### 2.3 Measured volume

Live PubMed counts by entry date for the 365 days to 10 December 2026:

| Topic query | All types | High-evidence scope |
|---|---:|---:|
| `ferritins[mh] OR ferritin[tiab]` | 2,639 | 118 |
| `vitamin d[mh] OR "vitamin d"[tiab]` | 5,024 | 376 |
| `glycated hemoglobin[mh] OR hba1c[tiab]` | 6,874 | 820 |
| `thyrotropin[mh] OR tsh[tiab]` | 1,602 | 52 |
| `sleep duration[mh] OR "sleep duration"[tiab]` | 2,995 | 202 |
| `running[mh] OR running[tiab]` | 3,823 | 222 |

Extrapolated across 119 topics, there are about 17,000 high-evidence articles a year (about 45 a day before de-duplication). Locally matched preprints add an estimated 10–20 a day.

## 3. Daily job

### 3.1 Schedule and run

| Item | Design |
|---|---|
| Task | `Personal Health Research`, daily 14:30 local. `StartWhenAvailable`, `RunOnlyIfNetworkAvailable`, 90-minute limit, `MultipleInstances IgnoreNew`. Registered by `scripts/register_research_task.ps1`. |
| Command | `uv run --locked python -m scripts.research_daily run --home <research-home>` |
| Off-peak | 14:30 in Melbourne is 22:30 or 00:30 US Eastern, outside the PMC OAI-PMH peak window (weekdays 05:00–21:00 Eastern). |
| Preconditions | Waits up to 10 minutes for PostgreSQL and Qdrant, then exits 4. An advisory lock prevents concurrent runs. |
| Exit codes | 0 done. 2 partial: a source, topic or AI step failed and its cursor or queue did not move. 3 configuration, schema, model hash or separation check failed. 4 storage or network unavailable. |

### 3.2 Steps

1. **Preflight.** Load `research.json`, refusing paths under the checkout, `<profile>` or a cloud-sync folder. Verify model file hashes and `migrate verify`. Run the Qdrant separation check. Refresh the OpenRouter price table and ZDR list from the public `models` and `endpoints/zdr` APIs. Refuse configured models that have no ZDR endpoint.
2. **Plan.** Windows run from the cursor minus 2 days to today. The first run backfills (RD4).
3. **PubMed.** For each topic: `esearch`, then `efetch` in batches of 200. Parse identifiers, revision, title, abstract sections, journal, dates, language, publication types, MeSH, `CommentsCorrections` and NCT numbers.
4. **medRxiv and bioRxiv.** Page through `details/{server}/{window}` for the whole window. Tag records whose title or abstract matches a topic's `local_match` terms, and keep only tagged records. Link to the journal version through `published`.
5. **ClinicalTrials.gov.** Per topic, new registrations by `StudyFirstPostDate`. Status changes of known trials through batched `filter.ids`.
6. **Corrections, topic-free.**
   - PubMed: publication types retracted publication, retraction of publication, published erratum and expression of concern, modified in the window.
   - Crossref: `update-type:retraction` created in the window.
   - Intersect both with the corpus locally.
7. **Enrichment by identifier.** Europe PMC licence and open-access flag for new PMIDs. OpenAlex `is_retracted`, open-access licence and journal flags for new DOIs, in batches of 50.
8. **Normalise and de-duplicate.** Canonical key order: `pmid:`, `doi:`, `nct:`, `ppr:<server>:<doi>`. A preprint and its journal version are linked, not merged. Hash of the stored fields; an unchanged hash changes nothing.
9. **Chunk, embed and index** changed items (section 5). Delete the points of retracted, withdrawn and hidden items.
10. **AI summaries** for new or changed in-scope items, within the spend cap (section 6.4). Items left over stay queued for the next run.
11. **Validate and record.** Point and chunk parity, allowlist sample, `fetch_run`, `index_run`, `model_request`. A cursor moves only for a fully successful source and topic pair.

Amended 11 Dec 2026 (RESEARCH-11b, lead decisions):

- Step 6, PubMed: corrections come from notices *entered* in the window (their `CommentsCorrections` name the corrected record), not from records *modified* in the window (`mdat`). Accepted.
- Step 7: enrichment looks at new items only. Accepted for now as risk RR-ENRICH: a later OpenAlex-only retraction of an older paper is caught only through Crossref or PubMed notices.
- Step 10: a summary is valid for the item version it was written from; a new prompt or model re-summarises only through `research_daily resummarise`. Accepted.

### 3.3 Rate and size budget

| Host | Pace used | Requests a day (est.) | Backfill, 5 years (est.) |
|---|---|---:|---:|
| PubMed | ≤ 2/s | about 300 | about 1,100 |
| Europe PMC | ≤ 2/s | under 5 | about 600 |
| ClinicalTrials.gov | 1 every 2 s | about 120 | about 500 |
| api.biorxiv.org | ≤ 1/s | about 12 | Preprint backfill limited to 12 months: about 1,300 |
| Crossref | ≤ 1/s, one connection | 1–3 | about 260 (weekly windows) |
| OpenAlex | ≤ 5/s, keyless | about 3 | about 1,200 over 2 days |
| OpenRouter | ≤ 4 concurrent | 65–100 (summaries) | about 60,000 summaries, throttled by the daily cap; embedding batches of 64 |

`429` and `5xx` responses honour `Retry-After` and back off, with at most 3 retries. Response cap 16 MiB. Run cap 5,000 requests and 512 MiB, excluding OpenRouter, whose cap is money (section 6.6).

### 3.4 Appraisal metadata

| Field | Source | Shown as |
|---|---|---|
| `study_type[]` | PubMed publication types. `preprint` for preprint servers. `trial_registration` for trials. | "Indexed by PubMed as: systematic review" |
| `population_tag` | MeSH check tags | "Animal study" badge |
| `is_preprint`, `preprint_server`, `published_version` | bioRxiv API | **"Preprint: not peer reviewed"** |
| `status` | PubMed, Crossref, OpenAlex `is_retracted` | Retracted and withdrawn items are hidden from search, results, cards and answers; the Library list shows them, labelled, as a record of what was downloaded; "Corrected" and "Expression of concern" are shown as badges |
| `journal_flags[]` | OpenAlex `is_in_doaj`, `is_suspected_hijacked` | "Journal flagged as possibly hijacked (OpenAlex)" |
| `licence`, `rights_class` | Europe PMC, OpenAlex, bioRxiv | Item footer |
| AI-extracted: population, sample size, design, follow-up, main finding, stated limitations | OpenRouter (section 6.4) | Labelled "Machine-extracted from the abstract, not reviewed" |

Indexed facts are shown separately from AI-extracted facts. No quality grades. Citation counts are not shown or used for ranking.

### 3.5 Retention

| Data | Kept |
|---|---|
| Item metadata and status | Indefinitely |
| Text, chunks, points, AI summaries | While active, corrected or concern. Removed on retracted, withdrawn or owner-hidden. |
| `outbound_request`, `model_request` | 90 days and 2 years respectively. `model_request` never holds prompt or question text. |
| `fetch_run`, `index_run` | 2 years |
| Previous Qdrant collection | 14 days |

About 100 MB a year in PostgreSQL and Qdrant, plus about 60 MB a year of summaries.

### 3.6 Failure modes

| Failure | Behaviour |
|---|---|
| No network | Exit 4. Nothing moves. |
| One source down or rate-limited | Others continue; exit 2; its cursors stay. |
| Malformed, oversized, redirected or unexpected-host response | Rejected with an error code; topic fails |
| OpenRouter down, no ZDR endpoint, 402 (no credits) or cap reached | Embedding falls back to the local model (identical vectors, section 5.2). Summaries stay queued. Search and the job continue. The dashboard shows "AI summaries paused: <reason>". |
| AI output fails validation | Stored as `rejected` with codes. Shown as "Summary unavailable. The abstract is shown below." Retried once with the next prompt revision only. |
| Local and hosted embedding parity fails | Hosted embedding is disabled for that model; exit 3 on the next `reindex` that asks for it |
| PostgreSQL or Qdrant down mid-run | Per-batch transactions; idempotent upserts replayed from `chunk.indexed_build IS NULL` |
| Three consecutive non-zero exits | Dashboard status card warning |

## 4. Data model: database `phi_research`, schema `research`

Tables added or changed in revision 2 are marked **new**:

```sql
CREATE TABLE research.store_identity (singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  instance_id uuid NOT NULL, data_class text NOT NULL CHECK (data_class IN ('research','test')));

CREATE TABLE research.source (source_id text PRIMARY KEY,   -- pubmed, europepmc, ctgov, biorxiv, crossref, openalex, openrouter
  host text NOT NULL, terms_url text NOT NULL, attribution text NOT NULL,
  rights_reviewed_on date NOT NULL, enabled boolean NOT NULL DEFAULT true);

CREATE TABLE research.topic (topic_key text PRIMARY KEY CHECK (topic_key ~ '^(exam|activity|goal|custom):[a-z0-9_]{1,64}$'),
  label text NOT NULL, group_key text, origin text NOT NULL CHECK (origin IN ('catalogue','vocabulary','custom')),
  enabled boolean NOT NULL DEFAULT true, query_version text NOT NULL);

CREATE TABLE research.fetch_cursor (source_id text REFERENCES research.source, topic_key text,  -- '*' for feeds
  covered_until date NOT NULL, PRIMARY KEY (source_id, topic_key));

CREATE TABLE research.item (item_id uuid PRIMARY KEY, canonical_key text UNIQUE NOT NULL,
  pmid bigint UNIQUE, pmcid text, doi text, nct_id text UNIQUE,
  kind text NOT NULL CHECK (kind IN ('article','preprint','trial')),                       -- new: preprint
  preprint_server text, preprint_version int, published_version_key text,                 -- new
  title text NOT NULL, journal text, language text, published_date date, entry_date date,
  study_type text[] NOT NULL DEFAULT '{}', population_tag text NOT NULL DEFAULT 'unknown',
  journal_flags text[] NOT NULL DEFAULT '{}',                                             -- new
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','corrected','concern','retracted','withdrawn')),
  status_sources text[] NOT NULL DEFAULT '{}',                                            -- new: pubmed, crossref, openalex
  licence text, rights_class text NOT NULL, is_open_access boolean,
  trial_status text, trial_phase text, record_revision text NOT NULL, content_sha256 bytea NOT NULL,
  first_seen_at timestamptz NOT NULL, last_seen_at timestamptz NOT NULL);
CREATE INDEX ON research.item (published_date DESC);
CREATE INDEX ON research.item USING gin (study_type);

CREATE TABLE research.item_topic (item_id uuid REFERENCES research.item ON DELETE CASCADE,
  topic_key text REFERENCES research.topic, first_run_id bigint NOT NULL, PRIMARY KEY (item_id, topic_key));

CREATE TABLE research.item_link (from_item uuid REFERENCES research.item, to_key text NOT NULL,
  relation text NOT NULL CHECK (relation IN ('retraction_in','erratum_in','concern_in','trial_of','publication_of',
                                             'preprint_of','published_as')),
  PRIMARY KEY (from_item, to_key, relation));

CREATE TABLE research.item_text (item_id uuid REFERENCES research.item ON DELETE CASCADE, ordinal int,
  part text NOT NULL CHECK (part IN ('abstract','trial_summary','full_text')), section_label text,
  body text NOT NULL CHECK (length(body) <= 20000), PRIMARY KEY (item_id, ordinal));

CREATE TABLE research.owner_mark (item_id uuid PRIMARY KEY REFERENCES research.item,
  mark text NOT NULL CHECK (mark IN ('saved','hidden')), marked_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE research.fetch_run (run_id bigserial PRIMARY KEY, started_at timestamptz NOT NULL, finished_at timestamptz,
  outcome text CHECK (outcome IN ('done','partial','failed')), counts jsonb NOT NULL DEFAULT '{}', error_codes text[]);
CREATE TABLE research.index_run (...);   -- as LOCAL_STORAGE §5.3 step 8

CREATE TABLE research.outbound_request (request_id bigserial PRIMARY KEY, run_id bigint, at timestamptz NOT NULL,
  host text NOT NULL, path text NOT NULL, topic_key text, window_from date, window_to date,
  http_status int, bytes_in int);   -- non-model hosts; model calls go to model_request

CREATE TABLE research.chunk (chunk_id uuid PRIMARY KEY, item_id uuid REFERENCES research.item ON DELETE CASCADE,
  ordinal int NOT NULL, locator text NOT NULL, body text NOT NULL, language text, token_count int NOT NULL,
  body_sha256 bytea NOT NULL, chunking_version text NOT NULL, indexed_build text,
  body_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED,
  UNIQUE (item_id, ordinal, chunking_version));

CREATE TABLE research.ai_summary (                                                         -- new
  item_id uuid REFERENCES research.item ON DELETE CASCADE, content_sha256 bytea NOT NULL,
  model text NOT NULL, prompt_version text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  state text NOT NULL CHECK (state IN ('passed','rejected')), rejection_codes text[] NOT NULL DEFAULT '{}',
  plain_summary text CHECK (length(plain_summary) <= 1200), design text, population text,
  sample_size int CHECK (sample_size > 0), sample_size_as_printed text, follow_up text,
  main_finding text CHECK (length(main_finding) <= 600), limitations jsonb, limitations_stated boolean,
  basis text NOT NULL CHECK (basis IN ('abstract','full_text')), cost_usd numeric(10,6) NOT NULL,
  PRIMARY KEY (item_id, content_sha256, model, prompt_version));

CREATE TABLE research.model_request (                                                      -- new
  request_id bigserial PRIMARY KEY, at timestamptz NOT NULL, feature text NOT NULL
    CHECK (feature IN ('summary','embed_bulk','expand','rerank','answer','price_refresh')),
  model text NOT NULL, provider text, prompt_tokens int, completion_tokens int, cached_tokens int,
  cost_usd numeric(10,6) NOT NULL DEFAULT 0, item_count int NOT NULL DEFAULT 0,
  includes_owner_question boolean NOT NULL, question_chars int, http_status int, outcome text NOT NULL);
CREATE INDEX ON research.model_request (at);
```

`model_request` records what went to the provider: feature, model, counts and cost. It never records the question text or the prompt.

| Role | Rights (changes from revision 1 in bold) |
|---|---|
| `phi_research_migrator` | Owns the database and schema |
| `phi_research_job` | `SELECT, INSERT, UPDATE` on `source`, `topic`, `fetch_cursor`, `item`, `item_topic`, `item_link`, `item_text`, `chunk`, `fetch_run`, `index_run`. `DELETE` on `item_text` and `chunk`. `INSERT, DELETE` on `outbound_request`. `SELECT` on `owner_mark`. **`INSERT, UPDATE, DELETE` on `ai_summary`; `INSERT, SELECT` on `model_request`.** |
| `phi_research_ui` | `SELECT` on everything; write `owner_mark`; **`INSERT` on `model_request`** for Ask AI |
| All three | No `CONNECT` on `phi_local`. `phi_app` has no `CONNECT` on `phi_research`. |

Migrations live in `src/api/research/migrations/` and run through the STORAGE-03 runner with a new `--schema research` option (RESEARCH-03).

## 5. Ingest: chunking, embedding and Qdrant

### 5.1 Chunking, version `c1`

- **Articles and preprints.** Title plus abstract as one chunk when it fits in 480 model tokens. Otherwise split by structured-abstract section, or by sentences at 400 tokens with a 60-token overlap.
- **Trials.** One registry chunk of at most 480 tokens.
- **Full text (phase 2).** JATS sections grouped to 400 tokens, excluding references, tables and figures.
- Token counts use the model's own tokenizer. AI summaries are **never** chunked or indexed, so model text cannot shape retrieval.

### 5.2 Embedding: options with OpenRouter available

OpenRouter now has an embeddings API (`POST /api/v1/embeddings`) and 42 embedding models. Every model below has a ZDR endpoint in OpenRouter's public `endpoints/zdr` list (11 December 2026).

| Option | Corpus | Questions | Cost: backfill (~28 M tokens) / daily | Offline fallback | PT and EN | Verdict |
|---|---|---|---|---|---|---|
| A. `multilingual-e5-small`, all local (revision 1) | Local CPU, est. 25–45 min | Local | $0 / $0 | Same model | Multilingual, smallest | Fallback if the owner prefers no hosted embedding |
| **B. `intfloat/multilingual-e5-large`, hosted bulk plus local queries (recommended)** | OpenRouter (DeepInfra, fp32, ZDR) for backfill and rebuilds; local for daily increments | **Local** ONNX through fastembed, a built-in model (1024 dimensions, MIT, 2.24 GB) | about $0.28 / under $0.001 | Same model and same vectors locally, after a parity gate | Multilingual, larger member of the same family | **Recommended** |
| C. `baai/bge-m3` hosted ($0.01/M; Parasail and DeepInfra, ZDR) | Hosted | Hosted (not among fastembed's built-in models) | $0.28 / small | None without a second local runtime | Strong multilingual | Not now: questions would leave the PC on every search |
| D. `qwen/qwen3-embedding-8b` hosted ($0.01/M, ZDR) | Hosted | Hosted (an 8B model is impractical on this CPU) | $0.28 / small | None | Multilingual | Same objection |
| E. `openai/text-embedding-3-large` ($0.13/M), `google/gemini-embedding-2` ($0.20/M), Cohere multilingual v3 ($0.10/M) | Hosted | Hosted | $2.8–5.6 / small | None | Multilingual | Same objection, and more expensive |

**Why B.**

- Questions are embedded on the PC, so typing in the search box sends nothing.
- The corpus build moves from an estimated 3–5 CPU hours (local e5-large) to minutes for about $0.28.
- The local copy of the same model is the offline fallback, and it embeds the roughly 100 daily chunks itself.
- Re-indexing with the same model reuses stored vectors.

**The precondition is parity.**

- Before any hosted vector is written, `research_model.py parity` embeds 200 synthetic and public passages both ways, with the same `passage: ` prefix and L2 normalisation.
- It requires a median cosine similarity of at least 0.995 and a minimum of 0.98, and identical top-10 neighbours for 30 test questions.
- If it fails, the backfill runs locally overnight (option B without the hosted part).
- DeepInfra serves the model as `intfloat/multilingual-e5-large-20251117` at fp32. The local fastembed build must be checked against it.

**Unverified for B.**

- Whether DeepInfra adds prefixes or pooling of its own. The parity gate detects this.
- The model card's prefix rule.
- Local query latency on the Core Ultra 7 165U, estimated at 100–300 ms.

**Configuration.**

- Local model pinned by revision and SHA-256, loaded with `local_files_only=True`, `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1`.
- Sparse vectors: fastembed `Bm25` with a per-chunk language (Portuguese and Spanish supported), plus English expansion terms from `clinical_exams.exam_key_for_name`.

### 5.3 Qdrant collections

| Item | Value |
|---|---|
| Physical collection | `public_literature__me5l1024__v1` |
| Alias | `public_literature` |
| Vectors | `dense` 1024 cosine; `sparse` with the IDF modifier |
| Payload | As LOCAL_STORAGE §5.2, with `citation_id = item_id`, `source_id = canonical_key`, `source_type` ∈ `article`, `preprint`, `trial`, and one new key `study_type` |
| Never in Qdrant | Owner marks, tracked tests, questions, AI summaries |

Qdrant first moves from v1.20.2 to v1.20.3 (RESEARCH-01). v1.20.3 stops writing point payloads and vectors to logs and fixes crashes on deeply nested prefetches and filters.

## 6. Search, use and AI features

### 6.1 Local search (default, no egress)

1. `POST /v1/research/search` with JSON `{q, filters}`. `q` is 1–300 characters, never logged or stored, and never in a URL.
2. Fold the text, detect the language and add catalogue expansion terms.
3. Dense: local e5-large with the `query: ` prefix. Sparse: BM25.
4. Qdrant `points/query/groups`, read-only key. Both prefetches use the same filter: `visibility=public`, active statuses, plus the chosen topic, study type, kind and year. RRF with `k=60`, set explicitly. `group_by=citation_id`.
5. Hydrate from `phi_research`, then drop hidden items. Fallbacks: sparse-only search, then PostgreSQL full-text search, each labelled.

### 6.2 API (owner app, loopback, Host and Origin checks)

| Route | Contract |
|---|---|
| `GET /research` | Page |
| `POST /v1/research/search` | `{"notice", "mode", "index", "results": [{"item_id", "kind", "title", "journal", "published_date", "study_type", "is_preprint", "population_tag", "status", "journal_flags", "review", "topics", "snippet", "links", "summary": {"state", "plain_summary", "label"}\|null}]}` |
| `GET /v1/research/topics` | Topics with labels, groups, `enabled`, `new_30d` and `mine` (computed locally from `phi_local`) |
| `GET /v1/research/topics/{topic_key}/recent?limit=3` | Newest active high-evidence items for the topic, by entry date. Takes no value, flag or result ID. |
| `GET /v1/research/items/{item_id}` | Metadata, abstract, attribution, licence, links, status history, `summary` with the AI-extracted fields and label, and the model and date |
| `PUT /v1/research/items/{item_id}/mark` | Save or hide |
| `POST /v1/research/ask` | Body `{q, filters, steps: ["expand", "rerank", "answer"], consent: true}`. Requires `consent: true` and RD11 enabled; otherwise 403. Returns the answer, its citations, what was sent (`question_chars` and item IDs) and the cost. Section 6.5. |
| `GET /v1/research/status` | Last run, counts, index, model, outbound requests per host over 30 days, **AI spend today and this month against the caps, and the summary queue length** |
| Errors | `503 {"detail": "Research index unavailable", "research": …}`; `429 {"research": "ai_cap_reached"}` for Ask AI over the cap |

### 6.3 Page and beside-results card

**Page.** New files `research_ui.html`, `research_ui.js` and `research_ui.css`.

- Search box with filters: topic, My tests, study type, kind, years.
- Status line, e.g. "Updated 11 Dec 2026 14:31 · 23 new".
- Result rows with Save and Hide.
- Item view: abstract, source links opening outside the dashboard, attribution ("Courtesy of the U.S. National Library of Medicine", Europe PMC, ClinicalTrials.gov, medRxiv or bioRxiv, OpenAlex), retrieval date and licence.

**Beside lab results.** The test explanation drawer gets a collapsed **"Recent publications indexed for this test"**:

- up to 3 items from `/topics/exam:<key>/recent`;
- a link to `/research?topic=exam:<key>`;
- identical for every result;
- dependent only on the topic key, never on a value, range, flag or trend;
- no counts on the results table.

The additions below apply to both views.

- Each result and card item shows its badges: "Preprint: not peer reviewed", "Not curated" (hint: "Added automatically; nobody has checked it for quality or relevance."), "Trial registry record, not a journal paper.", "Animal study", "Corrected", "Journal expression of concern" (hint: "The journal has published a notice raising doubts about this paper.") and "Journal flagged…". "Not reviewed" became "Not curated" on 11 Dec 2026 (RESEARCH-12 health-safety review; RESEARCH-14).
- An AI summary appears in the item view and, collapsed, in results, under its own heading:

  > **AI-written summary of a public paper. Not checked by a person.** Written by <model> on <date> from the <abstract | full text> only. It may be wrong or leave things out. Read the abstract below and talk to your clinician about any question it raises.

- AI-extracted facts appear in a separate table, "AI-extracted from the <abstract | full text>. Not checked by a person; may be wrong." Next to it are the indexed facts, "Indexed by PubMed as …". When the AI's design differs from the index, the AI design shows as "unclear" with the line "The AI's reading of the study design differs from the PubMed index. Check the abstract." (stored as `design_disagrees_with_index`). "Corrected" and "Journal flagged…" badges sit next to the summary heading as well as on the result row. Labels amended 11 Dec 2026 (RESEARCH-09 health-safety review M5, H1, L6).
- An **Ask AI** panel sits under the search box (section 6.5).

**Fixed notice** (unchanged; subject to health-safety review): *Public research, not advice. These publications were found by an automatic daily search of public databases for this topic. They were not chosen for your results and have not been checked for quality or for relevance to you. Talk to your clinician about any question they raise.*

### 6.4 AI summaries and appraisal extraction (job, public text only)

| Aspect | Design |
|---|---|
| Scope | Every new or changed article and preprint in scope, eagerly and uniformly, so the provider learns nothing about what the owner reads. Trials are not summarised; their registry summary is already short. |
| Input | Fixed system prompt, then the title, journal, year, indexed study type and abstract (phase 2: open-licence full text). No topic, owner value, question or other owner context. |
| Rights | Abstracts of every class may be sent. Full text only for `public_domain` and `open_cc` items. |
| Model | `anthropic/claude-haiku-5.5`: $0.10 input, $0.50 output, $0.01 cache read; structured outputs supported; ZDR endpoints on Google and Amazon Bedrock. Set in config. |
| Request | `chat/completions` with `response_format` JSON schema (strict); `provider: {data_collection: "deny", zdr: true, require_parameters: true}` (the `openrouter_client.PROVIDER_POLICY` constants); no fallback model; `max_tokens` 4000 (reasoning tokens count toward it; measured 297–1398 completion tokens at the default effort); `reasoning: {effort: "low"}`, sent only when the price table lists `reasoning` for the model, otherwise the item is deferred; no temperature parameter (the Claude 5.5 ZDR endpoints do not support it; determinism comes from the strict schema and validators); the system prompt marked for caching. The spend reservation assumes the full `max_tokens`. A truncated or invalid-JSON reply is stored as rejected with the cost recorded in the ledger. Amended 11 Dec 2026 (RESEARCH-08/09). |
| Output schema | `plain_summary` (≤ 120 words, third person, "The authors report…"); `design` (enum); `population` (≤ 40 words); `sample_size` (integer or null) and `sample_size_as_printed`; `follow_up`; `main_finding` (≤ 60 words); `limitations[]` (≤ 3) and `limitations_stated` (true only when the authors state them); `intervention_described` (type only, no amounts) |
| Validators (local, before saving) | 1. JSON schema. 2. Every number in the output must appear in the source text (numerical fidelity). `sample_size_as_printed` must appear verbatim. 3. No second person, and none of the blocked phrases ("you should", "recommend", "advise", "consider taking", "safe to", "dose", "mg", "IU", "per day", "treatment for you"). 4. The design must agree with PubMed's indexed type where one exists; otherwise show PubMed's type and flag. 5. Preprint items carry the preprint label in the stored record. 6. Length limits. Any failure stores `rejected` with codes, shows "Summary unavailable", and allows one retry. |
| Doses | AI text describes what kind of intervention was studied, never amounts or schedules. The abstract shown beneath it carries the authors' own figures. **Health-safety review must confirm this reading of the health content rules.** |
| Injection | Source text is passed as data inside a delimited block. No tools. Output must match the schema. Validators run on every field. AI text is never indexed and never triggers an action. |
| Caching | Keyed by item hash, model and prompt version. A new prompt version re-summarises only on `research_daily resummarise`, within the cap. |

### 6.5 Owner questions (Ask AI, explicit and per question)

| Step | What goes to OpenRouter | Model | Purpose |
|---|---|---|---|
| Expand | The typed question and a fixed prompt | Haiku 5.5 | English and MeSH-like search terms, merged into a **local** search |
| Re-rank | The question, plus titles and abstracts of the top 30 local results | Haiku 5.5 | Order by relevance to the question only. Never by the owner's data. |
| Answer | The question, plus up to 8 public abstracts (with their preprint and status labels) | `anthropic/claude-sonnet-5.5`: $2 input, $10 output, ZDR endpoints on Google and Bedrock | A short, cited draft |

**Before sending.**

- The panel states: *"Your question and up to 30 public abstracts will be sent to OpenRouter and then to a model provider with a zero-data-retention policy, which this PC cannot verify. Do not include your own results, conditions, symptoms, medicines, age, dates or names, or anyone else's. The check on this PC catches common patterns only. The answer is drafted by AI, is not checked by a person and is not advice. This PC keeps only the time, models, cost, question length and the list of papers sent."*
- The question is normalised once (NFKC, format characters such as zero-width spaces removed); the checked text is the text sent.
- A local pre-send check looks for a number next to a lab or body unit, a date, an exact age, catalogue test names next to numbers (digits or spelled), statements of a condition, symptom, diagnosis or pregnancy, and personal pronouns (including we, our) next to medicines or intake verbs. If it finds any, it blocks the send until the owner edits the question. It never silently rewrites it.
- Questions about the owner's own results, health or treatment are refused locally, before anything is sent, with fixed text: *"This tool describes public research in general. It cannot answer questions about your own results, health or treatment; your clinician can. You can ask about the topic in general terms instead."*
- Questions asking for a clinical decision for anyone (a dose, a schedule or test timing, a normal range or what level is low or high, a treatment choice) are refused locally with fixed text: *"This tool describes what studies report. It does not give doses, schedules, test timing, normal ranges or treatment choices; your clinician can. Reference ranges come from the lab report for your own test. You can ask what studies compared or measured instead."*
- At most one topic filter is accepted, so a topic list cannot mirror the owner's tests.
- The request carries `consent: true`, given by the click.

**Answer rules, enforced by schema and validators.**

- Every sentence cites one or more supplied items. A sentence without a supplied citation rejects the whole draft; nothing is dropped silently.
- The answer abstains when the papers do not support an answer: *"No answer drafted. The papers found in this PC's research library do not answer this question. That does not mean no research exists on it."* The model may also return the personal or decision verdict, which shows the matching fixed text above.
- The blocked phrases and the number, sign, causal and species checks of 6.4 apply to each sentence and its cited papers. The answer must be in English.
- A sentence citing only preprints must say so; a sentence citing only registry records must say the study is registered or planned.
- Any failed check rejects the whole draft and shows *"Answer unavailable. The AI draft did not pass this tool's wording and citation checks, so none of it is shown. The papers found are listed below."*
- Preprints, corrected items and the other badges stay on the citations. The "Not curated" badge is shown to the owner but not sent to the model.
- Label: **"AI-drafted answer from N public papers. Not checked by a person. Not advice."** (one paper: "AI-drafted answer from 1 public paper. Not checked by a person. Not advice."), with the line *"Drafted by <model> from the abstracts only. It may be wrong or leave things out. Read the cited papers and talk to your clinician about any question they raise."*
- Prompt `ask_v2` (hash-pinned). Texts amended 11 Dec 2026 (RESEARCH-12 health-safety review, RESEARCH-12b).

**What is kept.** No question text and no answer are stored. `model_request` records the feature, model, token counts, cost, `question_chars` and the item IDs sent. Answers are cached in process memory for 10 minutes only.

**Not designed in: owner health data.** Sending lab values, the profile, goals' values, documents or the list of the owner's tests to a model needs its own explicit, per-feature consent and design. It is open decision RD14.

### 6.6 Cost controls and estimate

| Control | Design |
|---|---|
| Keys | Two new OpenRouter keys created by the owner, separate from the lab cross-check key in `.env`. The job key lives in `<research-home>\secrets\openrouter-job-key`; the Ask AI key in `<profile>\storage\secrets\openrouter-ask-key`. Each has an OpenRouter-side credit limit with a monthly reset, as a backstop. Keys are never logged or returned. |
| Local caps | `research.json` holds `ai.daily_usd` (default 2.00), `ai.monthly_usd` (default 20.00) and `ai.ask_daily_usd` (default 1.00). Before each call the worst case (`max_tokens` × price plus input × price) is checked against the sum of `model_request.cost_usd` for the UTC day and month. The response's `usage.cost` is recorded. Over the cap, the call is skipped and queued (job) or answered 429 (Ask AI). The $20 UTC-month cap covers all model spend, job and Ask AI together (lead decision, 11 Dec 2026). The job keeps $2 per UTC day and Ask AI $1 per UTC day. An optional Ask-AI-only monthly cap may be set. |
| Model IDs | `ai.models: {summary, expand, rerank, answer, embed_bulk}`. Each ID is checked daily against the public models and `endpoints/zdr` lists; a model without a ZDR endpoint is refused. |
| Balance | `GET /api/v1/key` reports `limit_remaining`, `usage_daily` and `usage_monthly` for the status card. |
| Caching | Summaries by content hash; embeddings reused across rebuilds of the same model; cached system prompts |

**Estimate** at 11 December 2026 list prices, before any OpenRouter fee on credit purchases (not verified):

| Item | Assumption | Per month |
|---|---|---:|
| Daily summaries | 65–100 items/day × (2,100 input + 450 output tokens) ≈ $0.00044 each | $0.90–1.35 |
| Phase-2 full-text summaries | 20 items/day × (8,000 input + 500 output) ≈ $0.00105 each | $0.63 |
| Daily embeddings | Local | $0 |
| Ask AI | 10 questions/day: expand ≈ $0.0001, re-rank ≈ $0.0012, answer (Sonnet 5.5) ≈ $0.017 | about $5.50 |
| **Steady state** | | **about $7–8** (about $2 if Haiku 5.5 also drafts answers) |
| One-off: backfill embeddings | 28 M tokens × $0.01/M | $0.28 |
| One-off: backfill summaries | 60,000 × $0.00044 | about $26, spread over about 13 days by the $2 daily cap |

## 7. Threat model and egress

### 7.1 What leaves the PC

| Flow | Content | When |
|---|---|---|
| PubMed, Europe PMC, ClinicalTrials.gov | Constant topic queries, scope, date windows, identifiers those services returned | Daily |
| api.biorxiv.org, Crossref | Date windows only | Daily |
| OpenAlex | DOIs returned by other sources | Daily |
| OpenRouter, job key | Public titles and abstracts (later, open-licence full text) with fixed prompts. Public chunk text for bulk embedding. | Daily, and at backfill and rebuild |
| OpenRouter, Ask AI key | The owner's typed question, plus public abstracts | Only on an explicit Ask AI click (RD11) |
| OpenRouter public APIs | Model, price and ZDR lists (GET, no key) | Daily |
| Hugging Face | Pinned model files | Once, by the owner |
| Browser | The owner's click on a source link | On click |

### 7.2 What never leaves

- Lab values, flags, ranges, test dates and which tests the owner has.
- Documents, Apple Health data, profile, goals' values and training plan.
- Saved and hidden marks. Search-box text.
- Email or account identifiers (RD9).
- Any owner data in a model prompt, unless a future RD14 consent says otherwise.

### 7.3 Threats

| ID | Threat | Mitigation | Verified by |
|---|---|---|---|
| RT1 | Queries reveal the owner's tests or conditions | Uniform constant queries; whole-feed preprints; uniform AI summaries; no custom topics yet | Identical request sequences for two synthetic owners |
| RT2 | Identifiers in requests | No email, account key or cookies; generic User-Agent; no `Referer` | Header and parameter inspection |
| RT3 | Job reaches health data | Separate database and roles; config refuses `<profile>` paths; import-boundary test. `research.model_request` holds Phase B share flags and counts only (`includes_owner_data`, `owner_item_count`; migration `0006_chat`), never owner values, result IDs or a hash of what was shared (HEALTH_PAGE_AND_CHAT §9.6, I2). **Residual:** the same Windows user can read `<profile>` (RD10). | Import test; privilege tests |
| RT4 | Malicious or oversized responses | Host allowlist, TLS verification, no redirects, byte caps, DTD and entity refusal, strict field validation | Parser fuzz fixtures |
| RT5 | Stored XSS through titles, abstracts or AI text | `textContent` only; links rebuilt from IDs; page CSP | Browser test with script-bearing fixtures |
| RT6 | Owner data in Qdrant | Payload allowlist; marks, questions and AI text never indexed; separation check | Payload scan |
| RT7 | Misleading evidence: retracted, preprint, animal, hijacked journals | Three retraction signals; status filter before fusion; preprint label everywhere; journal-version preference; OpenAlex journal flags; high-evidence default; fixed notice | Fixtures for each label and signal |
| RT8 | Supply chain: fastembed, onnxruntime, model files | Lock hashes, `pip-audit`, pinned model hashes, offline loading | Socket-blocked load; hash mismatch |
| RT9 | Search text leaks through logs, URLs or history | POST body only; never logged or stored | Canary absent from logs, tables and Qdrant |
| RT10 | Rate limiting or blocking | Pacing below published limits, backoff, caps, partial outcome | 429 and `Retry-After` fixtures |
| RT11 | Rights breach | Local private use; rights class per item; no export; full text only for open licences | Rights register review |
| RT12 | Alarming presentation beside results | Topic-only, collapsed card; fixed notice; wording rules | Health-safety review; identical-card test |
| RT13 | Known Qdrant defects in v1.20.2 | Upgrade to v1.20.3 | `research_daily verify` |
| RT14 | Prompt injection in paper text | Data block, no tools, schema-only output, field validators, AI text never indexed or acted on | Injection fixtures: an abstract containing instructions yields a passed or rejected summary, never altered behaviour |
| RT15 | Owner question reveals health information to OpenRouter and the provider | Search is local by default; Ask AI is explicit and per question; pre-send check; nothing stored | UI test: no request to OpenRouter without the click; pre-send cases |
| RT16 | Provider retains or trains on prompts | Account ZDR-only (owner confirmed for ADR-014); every request sets `zdr`, `data_collection: deny` and `require_parameters`; no fallback models; daily ZDR-list check. The OpenRouter account setting for logging prompts should stay off (setting name not verified). | Fake-transport test asserts the provider block on every call, chat and embeddings |
| RT17 | Runaway cost or key misuse | Local daily and monthly caps, key-side limits, separate keys, no key in logs | Cap tests with a fake price table; log canary for the key |
| RT18 | AI misstates a finding or invents numbers | Numerical fidelity, verbatim sample size, design cross-check, label, abstract shown beneath, abstention | Golden synthetic set with planted traps |
| RT19 | AI text reads as advice or dosing | Blocked phrases, no amounts, third person, refusal for personal questions, health-safety review of prompts and outputs | Red-team set reviewed by health-safety-reviewer |
| RT20 | Hosted and local vectors differ | Parity gate before any hosted vector is written | `research_model.py parity` |
| RT21 | Third-party terms unverified (Europe PMC, ClinicalTrials.gov live page, bioRxiv API) | Rights register reviewed by `research-analyst` before BUILD and every quarter | RESEARCH-02 evidence |

## 8. Operations

| Topic | Design |
|---|---|
| Locations | `<research-home>`: `research.json`, `secrets\` (job and migrator passwords, Qdrant write key, `openrouter-job-key`), `models\`, `logs\`. `<profile>\storage\`: `research-ui.json`, `secrets\research-ui-password`, `secrets\openrouter-ask-key`. |
| Set-up (owner) | `research_storage.py init` → `migrate apply --schema research --initialize-class research` → `research_model.py fetch` → `research_model.py parity` → place the two OpenRouter keys and set the key-side limits → `research_daily run --backfill-years 5` → `register_research_task.ps1` |
| Status and verify | `research_daily status`: runs, cursor ages, counts, index build, outbound requests per host. `verify`: Qdrant separation and allowlist, point parity, model hashes, Qdrant version. Both now add AI spend against caps, the queue, rejection counts by code, the ZDR check and `limit_remaining` |
| Disable AI only | `ai.enabled: false` in `research.json` (job) and `research-ui.json` (Ask AI); or revoke the keys at OpenRouter. Search and summaries already saved keep working; new summaries stop. |
| Disable all | Disable the task; `enabled: false` in `research-ui.json` |
| Backup | `phi_research` in the daily encrypted dump. Summaries are expensive to rebuild (about $26), so they are backed up, not regenerated. |
| Migration and rollback | New database and collections only. ADR-016 Rollback. |

## 9. Test strategy

| Level | Content | Runs |
|---|---|---|
| Unit, offline | Topic file; request builders and parsers for all six sources on synthetic fixtures; local preprint matching; de-duplication including preprint and journal-version links; caps and retries; DTD refusal; chunker; embedding adapter | `pytest -q` |
| Model client, offline | Fake transport: the provider block on every chat and embedding call; no fallback model; ZDR-list refusal; cost cap arithmetic and queueing; 402 and 429 handling; key never in logs or bodies | `pytest -q` |
| AI validators | Golden synthetic abstracts with planted traps: invented numbers, a sample size not in the text, a dose in the output, second-person advice, "recommend", an embedded injection, a disagreeing design, a missing preprint label. Each must be rejected or corrected as specified. | `pytest -q` |
| AI quality (live, opt-in) | About 40 public open-licence abstracts summarised by the configured model. Scored by `ai-engineer` for field accuracy, and reviewed by `health-safety-reviewer` for wording. Thresholds frozen after baseline. | `python -m src.api.research.ai_eval --live` (owner-funded; public text only) |
| Egress and privacy | Two synthetic owners with different results produce identical outbound requests, including to OpenRouter. No canary appears anywhere. The job opens no `phi_local` connection. Ask AI sends nothing without `consent`, and the pre-send check blocks value-bearing questions. | `pytest -q`, `--postgres` |
| Integration | Migrations and roles; job end to end into PostgreSQL and scratch Qdrant with fake transports; retraction from each signal; alias rebuild; payload allowlist; fallbacks | `pytest -q --postgres --qdrant tests/integration/research` |
| Parity | Hosted against local e5-large on 200 passages (live, owner-funded, about $0.001) | `python -m scripts.research_model parity` |
| Retrieval | Bilingual synthetic benchmark: Recall@5, nDCG@10 and MRR for local e5-large, with and without Ask AI expansion and re-ranking | `python -m src.api.research.benchmark` |
| Browser | 320 and 1280 px: notices, preprint labels, AI labels, Ask AI consent text and pre-send block, identical cards for different values | Playwright harness |

## 10. BUILD task graph

Write paths are exclusive. Tests run with `uv run --locked`, plus both Ruff commands from CLAUDE.md on the task's paths.

| ID | Role | Depends on | Write paths | Acceptance | Validation |
|---|---|---|---|---|---|
| RESEARCH-01 | devops-engineer | STORAGE-01; RD8 | `compose.local-health.yaml` (Qdrant digest) | v1.20.3-unprivileged digest verified; bindings, telemetry and CORS unchanged | Throwaway profile `up -d --wait`; `python -m src.api.evidence_retrieval --qdrant-url …`; `down -v` |
| RESEARCH-02 | research-analyst | RD2, RD4 | `src/api/research/topic_queries.json`, `docs/research/research-sources.md`, `tests/unit/research/test_topic_queries.py` | All 119 topics with PubMed, ClinicalTrials.gov and `local_match` entries; volumes measured; rights register for every source in section 1, including the live ClinicalTrials.gov and Europe PMC terms and bioRxiv API terms checked in a browser | `pytest -q tests/unit/research/test_topic_queries.py` |
| RESEARCH-03 | backend-engineer | STORAGE-03 merged | `src/api/localdb/migrate.py`, `tests/integration/localdb/test_migrate_schema_option.py` | `--schema` and the `research` class; `health` behaviour unchanged | `pytest -q --postgres tests/integration/localdb/test_migrate.py tests/integration/localdb/test_migrate_schema_option.py` |
| RESEARCH-04 | database-engineer | STORAGE-02, STORAGE-05, RESEARCH-03 | `src/api/research/migrations/*.sql`, `scripts/research_storage.py`, `tests/integration/research/conftest.py`, `tests/integration/research/test_research_schema.py` | Section 4 including `ai_summary` and `model_request`; privileges both directions; no password on argv | `pytest -q --postgres tests/integration/research/test_research_schema.py` |
| RESEARCH-05 | backend-engineer | Contract §2.1 | `src/api/research/__init__.py`, `egress.py`, `normalise.py`, `sources/pubmed.py`, `sources/europepmc.py`, `sources/ctgov.py`, `tests/unit/research/test_egress.py`, `test_sources_core.py`, `test_normalise.py`, `tests/fixtures/research/core/**` | Section 3.2 steps 3, 5, 7 (Europe PMC) and 8; pacing and caps; RT2, RT4, RT10 | `pytest -q tests/unit/research/test_egress.py tests/unit/research/test_sources_core.py tests/unit/research/test_normalise.py` |
| RESEARCH-06 | backend-engineer | RESEARCH-05 (`egress.py` interface) | `src/api/research/sources/biorxiv.py`, `sources/crossref.py`, `sources/openalex.py`, `tests/unit/research/test_sources_extra.py`, `tests/fixtures/research/extra/**` | Whole-feed paging and local matching; preprint and journal-version links; Crossref and OpenAlex corrections; OpenAlex budget tracking | `pytest -q tests/unit/research/test_sources_extra.py` |
| RESEARCH-07 | ai-engineer | STORAGE-04 done; RD5 | `src/api/research/chunking.py`, `embedding.py`, `scripts/research_model.py` (`fetch`), `pyproject.toml`, `uv.lock`, `tests/unit/research/test_chunking.py`, `test_embedding.py` | Local e5-large pinned and offline; prefix rule confirmed from the model card; hash refusal | `pytest -q tests/unit/research/test_chunking.py tests/unit/research/test_embedding.py`; `pip-audit --strict` |
| RESEARCH-08 | ai-engineer | RESEARCH-04, RESEARCH-07; RD12, RD13 | `src/api/research/model_client.py`, `spend.py`, `scripts/research_model.py` (`parity`, `prices` subcommands; sequenced after 07), `tests/unit/research/test_model_client.py`, `test_spend.py` | Chat and embeddings over one allow-listed host with the provider block; ZDR and price refresh; caps; key handling; parity command | `pytest -q tests/unit/research/test_model_client.py tests/unit/research/test_spend.py`; `python -m scripts.research_model parity --dry-run` |
| RESEARCH-09 | ai-engineer, with health-safety-reviewer sign-off | RESEARCH-08 | `src/api/research/ai_summary.py`, `prompts/summary_v1.txt`, `src/api/research/ai_eval.py`, `tests/unit/research/test_ai_summary.py`, `tests/fixtures/research/ai/**` | Section 6.4 schema, validators and traps; prompt and blocked-phrase list approved by health-safety-reviewer before RESEARCH-11 | `pytest -q tests/unit/research/test_ai_summary.py`; live `ai_eval --live` only with owner approval |
| RESEARCH-10 | ai-engineer | RESEARCH-01, RESEARCH-04, RESEARCH-07, RESEARCH-08 | `src/api/research/index.py`, `search.py`, `benchmark.py`, `tests/fixtures/research_benchmark/**`, `tests/integration/research/test_index.py`, `test_search.py` | Sections 5.3 and 6.1; hosted bulk path behind the parity gate; fallbacks; benchmark thresholds frozen | `pytest -q --postgres --qdrant tests/integration/research/test_index.py tests/integration/research/test_search.py`; `python -m src.api.research.benchmark` |
| RESEARCH-11 | backend-engineer | RESEARCH-05, RESEARCH-06, RESEARCH-09, RESEARCH-10 | `src/api/research/config.py`, `topics.py`, `store.py`, `job.py`, `scripts/research_daily.py`, `tests/integration/research/test_job.py`, `tests/unit/research/test_job_boundaries.py` | Section 3 in full, including the AI queue and caps; RT3 import boundary | `pytest -q --postgres --qdrant tests/integration/research/test_job.py`; `pytest -q tests/unit/research/test_job_boundaries.py` |
| RESEARCH-12 | backend-engineer | RESEARCH-08, RESEARCH-10; RD11 | `src/api/research/ask.py`, `prompts/ask_v1.txt`, `tests/unit/research/test_ask.py` | Section 6.5: consent gate, pre-send check, citations and abstention, refusal text, nothing stored | `pytest -q tests/unit/research/test_ask.py` |
| RESEARCH-13 | backend-engineer | RESEARCH-10, RESEARCH-12; STORAGE-10 finished in `local_sync.py` | `src/api/research/routes.py`, `src/api/local_sync.py` (router mount only), `tests/unit/research/test_routes.py` | Section 6.2; Origin on POST and PUT; `q` in no log or URL; 429 on cap | `pytest -q tests/unit/research/test_routes.py tests/unit/test_local_sync.py` |
| RESEARCH-14 | frontend-engineer | §6.2 contract | `src/api/research_ui.html`, `research_ui.js`, `research_ui.css` | Section 6.3 and the Ask AI panel; `textContent` only; 320 and 1280 px | `node --check src/api/research_ui.js`; Chromium harness |
| RESEARCH-15 | frontend-engineer | RESEARCH-13; PANEL-RECUR and STORAGE-11 finished; wording agreed | Explanation drawer in `src/api/panels_ui.js` (and `clinical_ui.js` if the drawer lives there) | Topic-only card with labels; identical for different values | `node --check`; Chromium harness with two synthetic owners |
| RESEARCH-16 | devops-engineer | RESEARCH-11; STORAGE-12 and STORAGE-13 done | `scripts/register_research_task.ps1`, `src/api/localdb/maintenance.py` (`phi_research` in backup and drill), `.github/workflows/research.yml` | Task `-WhatIf`; backup includes summaries; CI with no internet beyond packages | `.\scripts\register_research_task.ps1 -WhatIf`; `pytest -q --postgres tests/integration/localdb/test_maintenance.py`; workflow on the PR |
| RESEARCH-17 | qa-engineer | RESEARCH-11 to RESEARCH-15 | `tests/integration/research/test_acceptance_privacy.py`, `test_acceptance_e2e.py`, `test_acceptance_ai.py` | Section 9 egress, privacy, AI and card cases; ADR-016 acceptance | `pytest -q --postgres --qdrant tests/unit/research tests/integration/research`; browser harness |
| RESEARCH-18 | security-engineer, health-safety-reviewer, code-reviewer | RESEARCH-17 | None (read-only) | No unresolved Critical or High; AI wording and outputs approved; Medium findings dispositioned | Review reports |
| RESEARCH-19 | technical-writer, then lead | RESEARCH-18 | `README.md` (research section), `docs/architecture/RESEARCH_LAYER.md` (as built), `docs/adr/README.md`, `docs/project/STATUS.md`, `CLAUDE.md` (required checks) | Set-up, keys, caps, disable and rollback documented | `python scripts/validate_framework.py` |
| RESEARCH-20 | lead with owner | RESEARCH-19; G3 approval for changes to this PC, the keys, the first live egress and the backfill spend | None in the repo | Section 8 set-up; parity passes; backfill completes within caps; `verify` exit 0; a week of normal runs and spend | Commands and spend recorded in STATUS.md |

**Parallel start after G1:** RESEARCH-01, 02, 05 and 14.

**Sequencing.**

- RESEARCH-06 follows 05.
- RESEARCH-08 and 09 follow 07.
- `scripts/research_model.py` is written by 07, then 08.
- `local_sync.py`, `panels_ui.js`, `pyproject.toml`, `uv.lock` and `maintenance.py` wait for their storage or panel owners.

**Real data.** None is needed before RESEARCH-20.

## 11. Decisions for the owner

| ID | Decision | Recommendation |
|---|---|---|
| RD1 | Scoped egress exception to ADR-002 for `eutils.ncbi.nlm.nih.gov`, `www.ebi.ac.uk`, `clinicaltrials.gov`, `api.biorxiv.org`, `api.crossref.org`, `api.openalex.org` and `openrouter.ai`, plus a one-time model download from Hugging Face | Approve, with the rule in section 2.2 |
| RD2 | Uniform catalogue topics instead of only your tests; custom topics deferred | Approve |
| RD3 | Index new items without review, labelled "Not reviewed" (departs from LOCAL_STORAGE §5.3) | Approve |
| RD4 | Scope: high-evidence study types, humans, English, Portuguese and Spanish, new trial registrations, and medRxiv and bioRxiv preprints labelled "Preprint: not peer reviewed"; 5-year backfill (12 months for preprints) | Approve |
| RD5 | Embeddings: `multilingual-e5-large`, with the corpus embedded through OpenRouter and questions and daily items embedded locally, behind a parity gate. The fallback is all-local e5-small. | Approve option B |
| RD6 | Store abstracts locally, never exported. Phase 2: open-access full text fetched for every new open-access item, never on demand. | Approve |
| RD7 | AI summaries and appraisal extraction of every new paper with `anthropic/claude-haiku-5.5`, labelled; backfill summaries within the caps (about $26 once) | Approve |
| RD8 | Upgrade Qdrant to v1.20.3 before research data | Approve |
| RD9 | Email and account rule: no personal email or account key on any request. If a needed source requires one (OpenAlex discovery later), create a dedicated, non-identifying address used only for this project. Unpaywall is not used. | Approve |
| RD10 | Separate Windows account or container for the job | Not now; revisit with full text |
| RD11 | Ask AI: send the typed question and public abstracts to OpenRouter only on an explicit click, after a local check for personal values. Search remains local. | Approve |
| RD12 | Spend: two new OpenRouter keys with key-side monthly limits; local caps of $2 a day, $20 a month and $1 a day for Ask AI | Approve these defaults; raise the monthly cap to $40 in the backfill month if you want it finished faster |
| RD13 | Models: Haiku 5.5 for summaries, expansion and re-ranking; Sonnet 5.5 for drafted answers; IDs in config | Approve. Use Haiku for answers too if cost matters more than quality. |
| RD14 | **Open, not designed:** any use of your own health data (results, test list, profile, goals, documents) with research AI | Not now. Each such use needs its own feature design, threat model and per-feature consent. |

**Health-safety reviewer item (not an owner decision).** Confirm that AI text may describe the kind of intervention studied but never amounts or schedules (section 6.4).

Retention, schedule, chunking, prompts and API shape are engineering defaults.

## 12. References (checked 11 December 2026)

Revision 1 sources:

- NCBI policies: https://www.ncbi.nlm.nih.gov/home/about/policies/
- NLM API keys: https://support.nlm.nih.gov/kbArticle/?pn=KA-05317
- NLM data terms: https://www.nlm.nih.gov/databases/download/terms_and_conditions.html
- NLM web policies: https://www.nlm.nih.gov/web_policies.html
- PubMed EInfo: https://eutils.ncbi.nlm.nih.gov/entrez/eutils/einfo.fcgi?db=pubmed&retmode=json
- PMC copyright: https://pmc.ncbi.nlm.nih.gov/about/copyright/
- Europe PMC search (live): https://www.ebi.ac.uk/europepmc/webservices/rest/search
- Europe PMC rate-limit forum post: https://groups.google.com/a/ebi.ac.uk/g/epmc-webservices/c/x3PLL09mels
- EMBL-EBI terms: https://www.ebi.ac.uk/about/terms-of-use/
- ClinicalTrials.gov version: https://clinicaltrials.gov/api/v2/version
- ClinicalTrials.gov OpenAPI: https://clinicaltrials.gov/api/oas/v2
- ClinicalTrials.gov archived terms: https://classic.clinicaltrials.gov/ct2/about-site/terms-conditions
- MedlinePlus reuse: https://medlineplus.gov/about/using/usingcontent/
- MedlinePlus web service: https://medlineplus.gov/about/developers/webservices/
- FastEmbed models: https://qdrant.github.io/fastembed/examples/Supported_Models/
- FastEmbed README: https://github.com/qdrant/fastembed
- FastEmbed BM25 source: https://github.com/qdrant/fastembed/blob/main/fastembed/sparse/bm25.py
- fastembed on PyPI: https://pypi.org/project/fastembed/
- multilingual-e5-small: https://huggingface.co/intfloat/multilingual-e5-small
- Qdrant releases: https://github.com/qdrant/qdrant/releases
- Qdrant hybrid queries: https://qdrant.tech/documentation/concepts/hybrid-queries/
- Qdrant query groups: https://api.qdrant.tech/api-reference/search/query-points-groups

Added in revision 2:

- arXiv API terms of use: https://info.arxiv.org/help/api/tou.html
- arXiv API, live counts: https://export.arxiv.org/api/query
- bioRxiv and medRxiv API: https://api.biorxiv.org/
- OpenAlex rate limits and authentication: https://help.openalex.org/how-to-use-the-api/rate-limits-and-authentication
- OpenAlex pricing: https://help.openalex.org/hc/en-us/articles/24397762024087-Pricing
- OpenAlex live headers and fields: https://api.openalex.org/works
- Semantic Scholar API: https://www.semanticscholar.org/product/api
- Semantic Scholar licence: https://www.semanticscholar.org/product/api/license
- Crossref REST API: https://www.crossref.org/documentation/retrieve-metadata/rest-api/
- Crossref access and authentication: https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/
- Crossref Retraction Watch: https://crossref.org/documentation/retrieve-metadata/retraction-watch/
- Unpaywall API (search snippet only; page did not render): https://unpaywall.org/products/api
- CORE API (403; registration statement via search): https://core.ac.uk/services/api
- DOAJ API: https://doaj.org/api/docs
- PMC Open Access subset: https://pmc.ncbi.nlm.nih.gov/tools/openftlist/
- PMC OAI-PMH: https://pmc.ncbi.nlm.nih.gov/tools/oai/
- WHO copyright: https://www.who.int/about/policies/publishing/copyright
- OpenRouter embeddings API: https://openrouter.ai/docs/api/reference/embeddings
- OpenRouter embedding models: https://openrouter.ai/api/v1/embeddings/models
- OpenRouter models and prices: https://openrouter.ai/api/v1/models
- OpenRouter ZDR endpoints: https://openrouter.ai/api/v1/endpoints/zdr
- OpenRouter model endpoints: https://openrouter.ai/api/v1/models/intfloat/multilingual-e5-large/endpoints
- OpenRouter ZDR guide: https://openrouter.ai/docs/guides/features/zdr
- OpenRouter usage accounting: https://openrouter.ai/docs/guides/guides/usage-accounting
- OpenRouter limits and key credit limits: https://openrouter.ai/docs/api/reference/limits
