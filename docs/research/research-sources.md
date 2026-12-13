# Research source rights register

**RESEARCH-02 · Checked 11 December 2026 by the `research-analyst` agent.** Covers every source in [Research layer](../architecture/RESEARCH_LAYER.md) section 1 ([ADR-016](../adr/016-research-layer.md)). Base revision `58bef77` plus the uncommitted working tree on `local/dashboard-overview`.

This register records what each source's own pages say about use of its data and API. It is not legal advice. It supports the design's position that metadata and abstracts are stored for **private, local use** and never published, exported or redistributed. Review it every quarter (risk RT21) and whenever a source changes its API or terms.

## How the terms were checked

- **Fetch tool.** Pages were read with WebFetch first.
- **Browser rendering.** Pages that load their text with JavaScript were opened once in headless Chromium (Playwright from `src/web/node_modules`), using its default user agent, from a throwaway script in the system temp directory.
- **Bot checks.** Where a site answered with a security check (Cloudflare "Performing security verification", or NCBI "Checking your browser"), the attempt stopped there. No user-agent spoofing or other workaround was tried. Those pages are marked **not verified**.
- **API probes.** Live API calls used only public topic vocabulary or date windows, a generic `phi-research` user agent, `tool=phi-research` for PubMed, and no email, key or cookie.
- **Quotations.** Short phrases are quoted with their URL. Everything else is paraphrased.

Status key:

- **Verified**: the live official page was read on 11 December 2026.
- **Partly verified**: some obligations were read on an official page, and others come from an archive, a staff forum post or a secondary source.
- **Not verified**: the official page could not be read; any statement comes from other sources and is labelled.

## Sources included now

| Source | Host | Terms status | Attribution to show | Rights class for items |
|---|---|---|---|---|
| PubMed E-utilities (NLM) | `eutils.ncbi.nlm.nih.gov` | NLM terms **verified**. E-utilities usage guidelines **not verified** (NCBI browser check). Rate limits verified on an NLM support article. | "Courtesy of the U.S. National Library of Medicine" | `abstract_only` unless Europe PMC or OpenAlex reports an open licence (then `open_cc` or `public_domain`) |
| Europe PMC REST (EMBL-EBI) | `www.ebi.ac.uk` | EMBL-EBI terms **verified**. Europe PMC's own copyright page **not verified** (Cloudflare check, also 403 to WebFetch). Staff forum statements read. | "Europe PMC" with a link to the record | Licence field only; does not change the class of the abstract |
| ClinicalTrials.gov API v2 | `clinicaltrials.gov` | **Verified** (live terms page rendered in a browser; last updated 31 January 2023) | "Source: ClinicalTrials.gov" and the date the data were processed by ClinicalTrials.gov | `registry` |
| medRxiv and bioRxiv API | `api.biorxiv.org` | API page **verified: it states no terms, rate limit or licence for the API**. medRxiv About and FAQ pages verified. bioRxiv TDM page **not verified** (Cloudflare check); its text is known from an official news post and a search snippet. | "medRxiv" or "bioRxiv", the preprint DOI, version and the item's licence | `preprint_licence` |
| Crossref REST | `api.crossref.org` | **Verified** (REST API overview, access and authentication, Retraction Watch pages) | "Crossref" for notices; Retraction Watch named where its record is the source | Notice metadata only |
| OpenAlex | `api.openalex.org` | **Verified** (rate limits and authentication page) | "OpenAlex" | Flags and licence only |

### PubMed E-utilities

- **Read on 11 December 2026.**
  - NLM data terms ([terms and conditions](https://www.nlm.nih.gov/databases/download/terms_and_conditions.html), last reviewed 21 May 2019): no fee is owed to NLM; credit NLM with the exact phrase "Courtesy of the U.S. National Library of Medicine"; do not "indicate or imply that NLM has endorsed" a product; anyone who republishes must keep the data current or state that it may not reflect the latest NLM data; NLM gives no warranty and no copyright advice.
  - [NLM web policies](https://www.nlm.nih.gov/web_policies.html) (last reviewed 2 December 2024): US government works are not under US copyright; non-government material on NLM sites may be, and needs the holder's permission to reproduce. The page does not say who holds copyright in PubMed abstracts.
  - [NLM support article KA-05317](https://support.nlm.nih.gov/kbArticle/?pn=KA-05317): 3 requests a second without a key, 10 with one. The article does not mention `tool` or `email`.
  - Live API: `esearch` with `datetype=edat` and a date window returned counts and a query translation, and MeSH terms mapped as expected.
- **Not verified this session.** The E-utilities usage guidelines on the NCBI Bookshelf (NBK25497) and the NCBI website and data usage policies returned an NCBI browser check. The design's statement that `tool` and `email` are requested "for distributed software" comes from the architect's earlier reading and was not re-read here.
- **Abstract rights.** Publishers or authors may hold copyright in abstracts. Storage for private local reading and indexing, with no redistribution, is the design's basis; this register cannot confirm it as a legal position.

### Europe PMC REST

- **Read on 11 December 2026.**
  - [EMBL-EBI terms of use](https://www.ebi.ac.uk/about/terms-of-use/) (last revised 14 October 2026). EMBL-EBI "imposes no additional restriction on the use of the contributed data", but the original data "may be subject to rights claimed by third parties" and users must not infringe them. Attribution is expected. Access must be only "through the service interfaces provided". Use that stops EMBL-EBI serving others "will result in the user being blocked". Resource-specific terms take precedence, so Europe PMC's own page governs where it differs. EMBL-EBI may use personal information from security logs, such as request records, to stop disruptive behaviour.
  - Europe PMC developer forum, staff reply of 12 December 2024 ([thread](https://groups.google.com/a/ebi.ac.uk/g/epmc-webservices/c/cZLnV1JhCj8)): the APIs "can be used in a commercial web service"; content is provided by publishers or authors and is "protected by copyright laws"; the API is free; "The API limit is applied per IP address". The reply points to `europepmc.org/copyright`.
  - Forum reply of 28 February 2026 ([thread](https://groups.google.com/a/ebi.ac.uk/g/epmc-webservices/c/sdxUbcGLTGg)), apparently from Europe PMC staff: the bulk Open Access subset is CC BY or CC0, "copyright compliance remains the responsibility of the user", and users should check each article's licence before reusing substantial parts.
- **Not verified.** `https://europepmc.org/Copyright` returned 403 to WebFetch and a Cloudflare security check to headless Chromium. The design's 10 requests a second per IP comes from a forum post and was not re-read.
- **Use in this design.** Only the `license`, `isOpenAccess`, `pubTypeList` and `source` fields are stored. Full text is phase 2 and limited to open-licence items.

### ClinicalTrials.gov API v2

- **Read on 11 December 2026** by rendering the live [terms and conditions](https://clinicaltrials.gov/about-site/terms-conditions) in headless Chromium. WebFetch saw only the glossary because the page loads its text with JavaScript. The page says it was last updated on 31 January 2023.
  - Downloading data means accepting the terms, whatever the format or method.
  - Data are free to all requesters. No warranty, and no liability for any use.
  - "In any publication or distribution of these data, you should" credit ClinicalTrials.gov as the source, keep the data current, "Clearly display the date the data were processed by ClinicalTrials.gov", and state any modifications with a complete description.
  - Do not claim proprietary rights or present the data as anything other than a US government database. Do not use email addresses taken from the database for marketing.
  - The data carry an international copyright outside the United States, and some data may be subject to third-party copyright.
  - The terms apply "as long as the user retains any of the data".
- [API page](https://clinicaltrials.gov/data-api/api) (rendered): data are refreshed Monday to Friday, usually by 09:00 US Eastern. The page asks clients to check `dataTimestamp` at `/api/v2/version` to confirm a refresh has finished. `/api/v2/version` returned API version 2.0.5 and `dataTimestamp` 2026-12-10T10:00:05. Neither the API page nor the OpenAPI document (`/api/oas/v2`) states a rate limit.
- **Consequence for the build.** The archived terms the design used match the live page. Although the layer does not publish, the item view should show "Source: ClinicalTrials.gov" with the processing date (`dataTimestamp` of the fetch), and a trial record should never be edited in place.

### medRxiv and bioRxiv (`api.biorxiv.org`)

- **Read on 11 December 2026.**
  - [API page](https://api.biorxiv.org/): lists the `details`, `pubs`, `pub`, `publisher`, `funder`, `sum` and `usage` endpoints. It states **no terms of use, rate limit, attribution rule or API licence**. The `license` field in each record describes that preprint's licence. A live page of `details/medrxiv/2026-12-01/2026-12-10/0` returned 30 records and `total` 608.
  - [About medRxiv](https://www.medrxiv.org/content/about-medrxiv): preprints "have not been certified by peer review" and "should not be relied on to guide clinical practice or health-related behavior". The server provides "free and unrestricted access to all articles", which "should apply not only to human readers but also to machine analysis of the content".
  - [medRxiv FAQ](https://www.medrxiv.org/about/FAQ): authors keep copyright and choose a licence (CC BY, CC BY-NC-ND, CC BY-ND, CC BY-NC, CC0 or no reuse without the corresponding author's permission). "The licensing terms selected by the author determine the parameters for reuse."
  - Official news post of 18 April 2020 ([bioRxiv TDM announcement](https://connect.biorxiv.org/news/2020/04/18/tdm)): metadata are made available "via a number of dedicated RSS feeds and APIs"; bulk full text for text and data mining is offered through an Amazon S3 resource.
- **Not verified.** `https://www.biorxiv.org/tdm` returned 403 to WebFetch and a Cloudflare security check to headless Chromium. A search snippet attributes to it the statement that bulk TDM is something authors "explicitly consent to during submission" and is consistent with US fair use; this is unconfirmed. No bioRxiv-specific FAQ was read.
- **Use in this design.** Whole daily feeds are fetched, matched locally, and only tagged records are kept with their licence string. Pacing at 1 request a second is the design's own choice, since no published limit exists. "Preprint: not peer reviewed" matches the server's own statement.

### Crossref REST

- **Read on 11 December 2026.**
  - [REST API overview](https://www.crossref.org/documentation/retrieve-metadata/rest-api/): "almost none of the metadata is subject to copyright, and you may use it for any purpose"; some abstracts may be under publisher or author copyright.
  - [Access and authentication](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/) (updated 16 October 2025): the public pool needs no identification and allows 1 filter or query request a second with concurrency 1 (DOI lookups 5 a second). The polite pool needs an email in `mailto` or the user agent. Crossref "strongly recommend[s]" a `mailto` but does not require one. 429 means over the rate, 403 means blocked. Crossref asks clients to cache and to back off when responses slow.
  - [Retraction Watch in Crossref](https://crossref.org/documentation/retrieve-metadata/retraction-watch/) (updated 19 January 2025): retracted content is linked through `update-to` and `updated-by`, and Retraction Watch-sourced updates carry a `source` field. The page gives no separate reuse terms for the Retraction Watch data beyond the site's CC BY 4.0 notice.
- **Use in this design.** Notice DOIs and target DOIs only, through the public pool with no email (RD9). No abstracts are taken from Crossref.

### OpenAlex

- **Read on 11 December 2026** ([rate limits and authentication](https://help.openalex.org/how-to-use-the-api/rate-limits-and-authentication)).
  - Data are CC0.
  - Keyless: 10 requests a second per IP, and 1 a second for heavy boolean or semantic searches. A free key gives 10 times the keyless daily budget, which implies about $0.10 a day keyless. The figure is inferred, not stated.
  - The example costs are $0.0001 for a list request and $0.001 for a search.
  - A free key needs a verified email.
  - **New finding:** the page says a free key is needed "for cursor paging past the first page". The design's DOI batches of 50 fit in one page, but any keyless backfill that relies on cursor paging would fail.
- **Use in this design.** Retraction flag, open-access licence and journal flags by DOI only, keyless (RD9).

## Sources for later, or not recommended

Brief check only; most findings are carried from the design and were not re-read unless stated.

| Source | Status here | Main terms |
|---|---|---|
| PMC Open Access subset (phase 2) | Not re-read (NCBI and PMC pages return browser checks) | Licence per article. Design reports OAI-PMH limits and off-peak rules. |
| arXiv | **Verified** ([API terms](https://info.arxiv.org/help/api/tou.html)) | No more than 1 request every 3 seconds, one connection. Metadata CC0. E-prints stay under copyright: retrieval and storage for personal or research use is allowed, serving them from one's own server is not. No implied endorsement. |
| MedlinePlus | **Verified** ([using content](https://medlineplus.gov/about/using/usingcontent/)) | Health topic and medical test pages are public domain, credited as "Source: MedlinePlus, National Library of Medicine". A.D.A.M. encyclopedia, drug and supplement monographs are copyrighted. |
| OpenAlex discovery, Semantic Scholar, Unpaywall, CORE, DOAJ, WHO IRIS, SciELO, LILACS | Not re-read | As in the design, section 1.2 |

## Topic set and measured volume

[`src/api/research/topic_queries.json`](../../src/api/research/topic_queries.json), version `2026-12-11.1`, holds **156 topics**:

- **144 exam topics**, one for every key in `clinical_exams.EXAM_GROUPS` as read on 11 December 2026, across 15 groups. This includes the 37 keys added that day (globulin, adjusted calcium, the hepatitis B core and e markers, IGF-1, growth hormone, DHT, reverse T3, free PSA and its ratio, homocysteine, NT-proBNP, omega-3 index, C-peptide, the cholesterol/HDL ratio, tTG-IgA, DGP-IgG, and 19 urine dipstick and microscopy items).
- **7 activity topics** and **5 goal topics**, the fixed vocabulary in design section 2.1.

**How the vocabulary was built.**

- **Writing the queries.** Each PubMed query combines MeSH headings with title or abstract phrases. Where a heading is broad, it is narrowed with a subheading (for example `/blood`), `[majr]` or `:noexp`. Labels and groups come from the catalogue.
- **ClinicalTrials.gov queries** use plain Essie phrases in `query.term`.
- **`local_match` terms** are lowercase ASCII phrases in English, plus accent-folded Portuguese names taken from the catalogue's public aliases.
- **Terms avoided.** Abbreviations that collide with other fields are left out, for example "eGFR" (also the epidermal growth factor receptor), "AST", "ALT" and "EMA". So are single words such as "running" or "iron".
- **Live check.** Every MeSH term resolved to a MeSH heading with a non-zero count. No query produced a PubMed error or warning after one phrase ("minutes of exercise") was dropped.

**Measured on 11 December 2026.** Public queries only: keyless, a generic user agent, no email. PubMed counts use entry date (`edat`) for 11 December 2025 to 10 December 2026. The high-evidence count adds the design's scope filter and English, Portuguese or Spanish. ClinicalTrials.gov counts are studies first posted in the same window.

| Group | Topics | PubMed, all types | PubMed, high-evidence | ClinicalTrials.gov, new |
|---|---:|---:|---:|---:|
| Blood count | 16 | 27,472 | 1,131 | 4,985 |
| Glucose and diabetes | 5 | 23,035 | 2,623 | 3,823 |
| Lipids | 12 | 37,821 | 2,996 | 5,446 |
| Kidney function | 7 | 26,676 | 1,191 | 2,678 |
| Electrolytes and minerals | 11 | 5,095 | 272 | 705 |
| Liver function | 11 | 23,045 | 772 | 1,920 |
| Iron studies and vitamins | 11 | 21,367 | 1,156 | 1,656 |
| Thyroid | 5 | 4,380 | 149 | 311 |
| Hormones | 17 | 22,918 | 1,204 | 2,184 |
| Inflammation and tissue markers | 6 | 20,396 | 856 | 1,912 |
| Heart and circulation markers | 2 | 3,294 | 209 | 448 |
| Coagulation | 6 | 7,419 | 259 | 803 |
| Urine studies | 23 | 11,276 | 523 | 1,467 |
| Microbiology and serology | 10 | 9,349 | 369 | 445 |
| Coeliac serology | 2 | 229 | 4 | 8 |
| Activity | 7 | 13,866 | 2,153 | 2,094 |
| Goal | 5 | 5,515 | 504 | 1,568 |
| **All 156 topics (sum)** | 156 | 263,153 | 16,371 | 33,110 |

- **PubMed high-evidence, de-duplicated.** The 156 topics return **8,932 distinct PMIDs a year**, about 24 a day. The sum before de-duplication is 16,371 (about 45 a day), which matches the design's estimate of about 17,000.
  - Median 48.5 a topic. Highest: glucose 1,190, HbA1c 861 and strength training 860.
  - Seven topics had none in the year, though every topic has all-type records: free PSA, the free/total PSA ratio, reverse T3, and urine bilirubin, urobilinogen, crystals and casts.
- **ClinicalTrials.gov.** 33,110 topic hits a year before de-duplication, about 91 a day. The median is 114 a topic. Broad metabolic topics dominate: glucose 1,585, HbA1c 1,354, total cholesterol 1,335 and CRP 1,256. Urine yeast had none.
  - Essie expands synonyms. "total protein" alone matched 3,967 studies and "jogging" matched 1,213, so those topics were narrowed to the counts shown. Trials were not de-duplicated across topics.
- **Preprints**, whole feed for 1 to 10 December 2026, matched locally on `local_match` with word boundaries, latest version per DOI:
  - medRxiv: 608 records and 580 DOIs, of which **66 matched** a topic (about 7 a day).
  - bioRxiv: 2,520 records and 2,417 DOIs, of which **84 matched** (about 8 a day).
  - Together about 15 a day, inside the design's estimate of 10–20.
  - The most frequent matches were glucose, HbA1c, eGFR and kidney function in medRxiv, and estradiol, glucose, cortisol and progesterone in bioRxiv. bioRxiv matches include animal and cell studies, which the "Animal study" tag cannot catch for preprints because they carry no MeSH.
- **Not measured:** ClinicalTrials.gov de-duplication across topics, Europe PMC, Crossref and OpenAlex volumes (those depend on returned identifiers, not topics), and match precision. Nobody read the matched records to check that they are on topic.

## Check log

| Date | URL | Method | Result |
|---|---|---|---|
| 2026-12-11 | https://clinicaltrials.gov/about-site/terms-conditions | WebFetch | 200; JavaScript shell only (glossary) |
| 2026-12-11 | same | Headless Chromium | 200; full terms text read |
| 2026-12-11 | https://clinicaltrials.gov/data-api/about-api, https://clinicaltrials.gov/data-api/api | Headless Chromium | 200; no rate limit or API-specific terms |
| 2026-12-11 | https://clinicaltrials.gov/api/oas/v2, https://clinicaltrials.gov/api/v2/version | API GET | 200; OpenAPI 2.0.5 with no terms; `dataTimestamp` 2026-12-10T10:00:05 |
| 2026-12-11 | https://europepmc.org/Copyright | WebFetch | 403 |
| 2026-12-11 | same | Headless Chromium | 403, Cloudflare security check; stopped |
| 2026-12-11 | https://www.ebi.ac.uk/about/terms-of-use/ | WebFetch | Read |
| 2026-12-11 | https://www.ebi.ac.uk/europepmc/webservices/rest/ | WebFetch | 404 (the base path has no page) |
| 2026-12-11 | Europe PMC developer forum threads cZLnV1JhCj8, sdxUbcGLTGg | WebFetch | Read |
| 2026-12-11 | https://api.biorxiv.org/ | WebFetch | Read; no terms stated |
| 2026-12-11 | https://www.biorxiv.org/tdm | WebFetch, then headless Chromium | 403, then Cloudflare security check; stopped |
| 2026-12-11 | https://connect.biorxiv.org/news/2020/04/18/tdm | WebFetch | Read |
| 2026-12-11 | https://www.medrxiv.org/content/about-medrxiv | Headless Chromium and WebFetch | Read |
| 2026-12-11 | https://www.medrxiv.org/about/FAQ | WebFetch | Read |
| 2026-12-11 | https://www.nlm.nih.gov/databases/download/terms_and_conditions.html, https://www.nlm.nih.gov/web_policies.html | WebFetch | Read |
| 2026-12-11 | https://support.nlm.nih.gov/kbArticle/?pn=KA-05317 | WebFetch | Read |
| 2026-12-11 | https://www.ncbi.nlm.nih.gov/books/NBK25497/ | Headless Chromium | NCBI "Checking your browser"; stopped |
| 2026-12-11 | Crossref REST overview, access and authentication, Retraction Watch pages | WebFetch | Read |
| 2026-12-11 | https://help.openalex.org/how-to-use-the-api/rate-limits-and-authentication | WebFetch | Read |
| 2026-12-11 | https://info.arxiv.org/help/api/tou.html, https://medlineplus.gov/about/using/usingcontent/ | WebFetch | Read |
| 2026-12-11 | Web searches: ClinicalTrials.gov terms; Europe PMC terms and copyright; bioRxiv and medRxiv API terms | WebSearch (standard) | Leads only; archived ClinicalTrials.gov terms (2009, 2013) agree with the live page |

## Open items

1. Europe PMC copyright page and bioRxiv TDM page: read them in an ordinary browser session by the owner or lead, then update this register. Until then, rely on the EMBL-EBI terms, staff forum replies and medRxiv FAQ as recorded.
2. NCBI E-utilities usage guidelines: same. The design's no-email choice (RD9) departs from NCBI's request for `email` from distributed software; the job is not distributed software, but this should be stated in the RESEARCH-05 code comment.
3. ClinicalTrials.gov: show the processing date (`dataTimestamp`) with trial items (RESEARCH-05 stores it; RESEARCH-14 shows it).
4. OpenAlex keyless cursor paging: RESEARCH-06 should avoid cursor paging without a key, or record the limit as a backfill constraint.
