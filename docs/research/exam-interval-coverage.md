# Exam interval coverage: what the research library can and cannot show

**Task** EXAMS-01 · 12 December 2026 · base `1e09e0e` plus the untracked design [PANEL_EXAM_PLANNING](../architecture/PANEL_EXAM_PLANNING.md) (sections 5, 13 and 14).
**Purpose** The Blood panels evidence list shows repeat intervals that publications in this PC's research library *mention*. This note records which kinds of guidance the library can hold and which it cannot, so that the empty state ("No interval statements were found…") is read correctly. It also documents the synthetic golden fixtures in `tests/fixtures/research/intervals/golden/`.

Counts marked *measured* are live PubMed E-utilities results from 12 December 2026. They count PubMed records, not the library's own rows; the research job was not run for this note. Every fixture text is invented.

## 1. What the library indexes

From [RESEARCH_LAYER §1](../architecture/RESEARCH_LAYER.md#1-sources-and-rights) and the code at `1e09e0e` (`src/api/research/sources/`, `job.py`, `topic_queries.json` version `2026-12-11.1`).

| Source | Holds text the extractor can read? | What reaches the library | Limits that matter for intervals |
|---|---|---|---|
| PubMed (E-utilities) | Yes: title and abstract | `(<topic query>) AND (systematic review[pt] OR meta-analysis[pt] OR randomized controlled trial[pt] OR guideline[pt] OR practice guideline[pt]) AND humans[mh] AND (eng[la] OR por[la] OR spa[la])`, by entry date (`edat`) with a 2-day overlap (`OVERLAP_DAYS`) | Journal **article** records only. `PubmedBookArticle` records (NCBI Bookshelf, which carries NICE and some WHO guidance) are rejected as `unsupported-record` in `pubmed.parse`. Narrative reviews, observational studies and position statements typed only as "Review" are outside the scope filter. |
| medRxiv and bioRxiv | Yes: title and abstract | The whole daily feed, tagged locally by `local_match` terms | Preprints, not peer reviewed. Rarely guidance. |
| ClinicalTrials.gov | Yes: registry summary fields | Registrations matching the topic query | Describe a study's own visit schedule, which the extractor must report as `only_study_schedule` (fixture `en-18`). |
| Europe PMC, Crossref, OpenAlex | No | Licence, open-access, retraction, correction and journal flags for items already held | Enrichment only; not a source of new text. |
| PMC open-access full text | Not yet (phase 2) | — | Guidelines often state intervals in body text and tables, not in the abstract. |

## 2. What the library does not index

| Kind of source | Example | Why it is absent | How checked |
|---|---|---|---|
| National primary-care preventive guides published as books or websites | RACGP *Guidelines for preventive activities in general practice* (the "Red Book"), 10th edition, June 2024; covers screening and early detection for people without symptoms | Not a journal article; no PubMed abstract. | Search snippets only; the RACGP media release returned 403 to WebFetch. |
| NICE guidelines | Published on nice.org.uk, mirrored on NCBI Bookshelf | Bookshelf copies are PubMed *book* records: PMID 28350428 (spondyloarthritis guideline) is a `PubmedBookArticle` with types Review and Practice Guideline, no `humans[mh]` and an abstract. The scope query excludes it (no `humans[mh]`) and the parser would reject it anyway. *Measured:* 1,103 PubMed Books records carry a guideline publication type. Journal summaries of NICE guidance can be indexed (PMID 32312715, BMJ, typed Practice Guideline). | E-utilities `efetch` and `esearch` (measured); NICE and Bookshelf roles from search snippets. |
| WHO guidelines | WHO IRIS repository | Most are IRIS documents, not journal articles. *Measured:* 77 PubMed records have WHO as corporate author and a guideline type. | E-utilities (measured); IRIS scope from search snippets. |
| Brazilian national protocols | Ministério da Saúde PCDTs (Conitec; published in the Diário Oficial da União); Sociedade Brasileira de Diabetes *Diretriz* online edition (DOI prefix 10.29327) | Government and society websites, not PubMed articles. A Brazilian Diabetes Society joint position statement (PMID 41761348) is typed Journal Article and Review, so it is outside the scope filter. | E-utilities for the PMID (measured); PCDT and SBD publication routes from search snippets. |
| Journal guidelines typed only as reviews | ADA *Standards of Care in Diabetes–2026*, section 6 (PMID 41358894) | Typed Journal Article and Review, not Practice Guideline, so outside the scope filter. Earlier editions (PMIDs 39651981, 38078586) look the same in search output. | E-utilities `esummary` (measured). |
| Guidelines indexed without an abstract | KDIGO 2024 CKD guideline, full text record (PMID 38490803) | In scope, but no abstract, so nothing to extract until full text is added. Its executive summary (PMID 38519239) has an abstract. | E-utilities (measured). |
| Laboratory test directories | Pathology provider and college test manuals, Lab Tests Online, MedlinePlus test pages | Not research sources in this design (MedlinePlus is listed as "later"). | RESEARCH_LAYER §1.2. |
| Other languages | Guidance in French, German, Italian and others | Language filter is English, Portuguese and Spanish. | `topic_queries.json` scope. |

**What is indexed when typed correctly.** USPSTF recommendation statements published in *JAMA* are typed Practice Guideline with abstracts and `humans[mh]` (PMIDs 35076659 and 33904861, measured). The Spanish PAPPS lifestyle update in *Atención Primaria* (PMID 39613361, Spanish, Practice Guideline) and the KDIGO 2024 executive summary (PMID 38519239) are in scope too. So some national and society guidance does reach the library, but only when a journal publishes it as an article with a guideline type and an abstract.

**Volume, for context (measured, all years, `humans[mh]`).** Guideline or practice-guideline records: 40,626 in total; English 33,826, Spanish 1,595, Portuguese 428; 24,138 have an abstract. In the 12 months to 30 November 2026: 1,356 records, 1,188 of them in the three languages. In the same 12 months, 102,530 human "Review" records were neither systematic reviews, meta-analyses nor guidelines, and so are out of scope.

There is no central guideline clearinghouse to fall back on: the US National Guideline Clearinghouse went offline on 16 July 2018 when AHRQ funding ended.

## 3. A measured gap in the daily PubMed window (for the lead)

The scope filter needs `humans[mh]`, which PubMed adds when a record is indexed with MeSH, often weeks after its entry date. The daily query selects by entry date with a 2-day overlap. *Measured* share of records carrying `humans[mh]`, by entry week:

| Entry week (2026) | All records | With `humans[mh]` | Share |
|---|---:|---:|---:|
| 1–7 Feb | 33,246 | 14,377 | 43% |
| 1–7 Jun | 32,617 | 14,002 | 43% |
| 1–7 Aug | 27,248 | 10,323 | 38% |
| 1–7 Oct | 27,564 | 8,428 | 31% |
| 20–26 Nov | 40,942 | 9,714 | 24% |
| 5–11 Dec | 31,510 | 5,790 | 18% |

Of 5,531 in-scope records (the scope filter above, any topic) whose MeSH date (`[mhda]`) fell in August 2026, 1,960 had an August entry date, 2,411 entered between 1 May and 29 July, and 1,114 before May. So most in-scope records meet the scope filter more than two days after entry, when the daily window has already passed them. If nothing else re-queries them (I found only the first-run backfill), the library will miss many recent guidelines, reviews and trials, and the evidence list will be emptier than PubMed. This affects the whole research layer, not only intervals. Options for the lead: a second daily query by MeSH date, a rolling re-query of the last 90 to 180 days, or a periodic backfill. **Not verified:** that no other code path re-queries these records, and NLM's exact rule for when `[mhda]` is set (NLM describes it as the date a record was indexed with MeSH).

## 4. Limits of the extraction step itself

- **Abstracts only.** Many guidelines state intervals in body text or tables. Until phase 2 full text, such guidance is invisible even when the record is held.
- **Topic-term rule.** The `topic-term-missing` validator requires a `local_match` term in the quote. Those lists were written for tagging preprints, and they miss common forms. Probed on 12 December 2026 with the repository's folding:

| Topic | Form in the quote | Matches a `local_match` term? |
|---|---|---|
| `exam:a1c` | "A1C" (the ADA spelling); Spanish "hemoglobina glicosilada" / "glucosilada" | No (only "HbA1c" and the Portuguese "hemoglobina glicada" match) |
| `exam:egfr` | "eGFR"; Spanish "filtrado glomerular estimado" | No |
| `exam:creatinine` | "creatinine" on its own | No (only "serum creatinine", "plasma creatinine", "creatinina") |
| `exam:inr` | "INR"; "razón normalizada internacional" | No |
| `exam:psa` | "PSA" | No |
| `exam:platelets` | Spanish "recuento de plaquetas" | No (Portuguese "contagem de plaquetas" matches) |
| `exam:glucose` | Spanish "glucemia en ayunas" | No (Portuguese "glicemia de jejum" matches) |
| `exam:crp` | "PCR"; Spanish "proteína C reactiva" | No (Portuguese "proteína C reativa" matches) |

   A real statement such as "eGFR every 6 months" would be rejected as a whole response. Fixture `es-01` passes only because its quote also says "HbA1c". Options: a separate per-topic quote-term list for this validator, or wider `local_match` lists (which also changes preprint tagging). Decision for the lead and `ai-engineer` (EXAMS-07).
- **Parser forms.** The listed forms do not include, for example, "quarterly", "trimestral", "each trimester" or "biannual" / "bianual" (ambiguous: twice a year or every two years). Unparsed forms are rejected (`interval-unparsed`), so they produce no mention.
- **Registry records.** ClinicalTrials.gov items describe their own schedules. Sending them costs money and can only yield `only_study_schedule`. Whether the pre-filter should skip `kind = trial` is a decision for the lead.
- **Pre-filter pass rate** is unmeasured (EXAMS-16).

## 5. What an empty list can mean

An empty list for a test can mean any of these, and the page cannot tell which:

1. No held publication states an interval for that test in its title or abstract.
2. The guidance exists only as a website, book, government protocol or laboratory directory (section 2).
3. A journal published it without a guideline type, without an abstract, in another language, or it entered PubMed before MeSH indexing and was missed (section 3).
4. The interval is in the full text only.
5. The extractor missed it, the response was rejected (term rule, unparsed form), or extraction is paused or off.

The design's fixed empty-state wording ("That does not mean no guidance exists.") fits these facts. Any longer explanation on the page is for `health-safety-reviewer` to approve.

## 6. Golden fixtures

34 files, `tests/fixtures/research/intervals/golden/*.json`, fixture format `exam-interval-extraction-golden` version 1. Each holds:

- `item`: the extractor's input (§5.3): `title`, `journal`, `year`, `indexed_study_types`, `is_preprint`, `abstract` as `[{section, text}]`, and `exam_topics` as `[{topic_key, label, terms}]`, copied from `topic_queries.json` version `2026-12-11.1`. Also `kind`, `language` (PubMed code) and a test DOI under `10.5555`.
- `expected`: the §5.3 output, `{"mentions": [...], "none_reason": ...}`, with every field the design defines.
- `expected_locations`: for each mention in order, `part` (`abstract`), `part_ordinal` (0-based section index) and `quote_offset` (character offset in that section).
- `id`, `language`, `case` (positive or negative), `tags`, `description`, `synthetic: true`.

| Language | Positive files (mentions) | Negative files | Total |
|---|---:|---:|---:|
| English | 10 (15) | 8 | 18 |
| Portuguese | 5 (6) | 3 | 8 |
| Spanish | 5 (6) | 3 | 8 |
| **All** | **20 (27)** | **14** | **34** |

| Kind | Files |
|---|---|
| Guideline or consensus statement | en-01, en-02, en-05, en-06, en-08, pt-01, pt-03, pt-05, es-01, es-03, es-05 |
| Review finding | en-03, en-09, en-10, pt-02, es-02 |
| Authors' conclusion | en-04, en-07 (preprint), pt-04, es-04 |
| Negative: study schedule only (`only_study_schedule`) | en-11 ("3-month follow-up"), en-12 (trial arms compare intervals), en-18 (registry record), pt-06, es-07 |
| Negative: dosing interval (`no_interval_statement`) | en-13, pt-07 |
| Negative: interval for an unlisted test (`not_about_listed_tests`) | en-14, es-06 |
| Negative: vague wording only (`no_interval_statement`) | en-15, pt-08, es-08 |
| Negative: observed practice, once-only (`no_interval_statement`) | en-16, en-17 |

Forms covered: "every 3 to 6 months", "twice a year", "every 5 years" (the 5-year limit), "every 12 months" (kept in months), "every 1 to 2 years", "every 2 years", "annually", "at least annually", "every 4 weeks", "every 2 to 3 days", "3–6-monthly" (en dash), "every 3 months"; "a cada 3 a 6 meses", "semestral", "a cada 5 anos", "anual", "a cada 12 meses", "a cada 6 meses"; "cada 3 meses", "cada 6 meses", "anual", "semestral", "cada 6 a 12 meses", "cada 2 años". Populations covered: all seven categories.

Edge cases inside positive files: two mentions sharing one quote for two topics, each test followed by its own copy of the interval so that no other test lies between a test and its interval (en-07, en-08; ER2); a quoted sentence kept free of B2 negation cues, with the negated remark in the next sentence outside the quote (en-03); two intervals in one quote (en-09); a listed topic with no interval in the text (en-01 glucose, en-06 free T4, en-08 creatinine, en-10 iron studies, pt-01 glucose); trial measurement times beside an authors' conclusion (en-04); a population span outside the quote (es-01).

**Conventions the fixtures assume** (EXAMS-07 may change them through a reviewed fixture update):

- `statement_kind`: `guideline_or_consensus` for a guideline's or panel's own statement; `review_finding` for what a review reports that its sources say or do; `authors_conclusion` for the authors' own suggestion from their study.
- `population`, when several apply: `pregnancy`, then `people_on_a_treatment`, then `people_with_a_condition`, then the age groups, then `general_adults`. An adult age band without a condition is `general_adults`; "70 years and older" or "idosos" is `older_adults`. `not_stated` has a null span.
- `none_reason`, when several apply: `only_study_schedule` if a listed test appears only in a study's own schedule; otherwise `not_about_listed_tests` if intervals exist only for other tests; otherwise `no_interval_statement` (dosing intervals, vague wording, observed testing frequency, once-only advice).
- Units stay as printed: "every 12 months" is 12 months, "semestral" and "twice a year" are 6 months, "annually" and "anual" are 1 year.
- Mentions are listed in text order. A test should compare them as a set and check `expected_locations` by matching quote and interval.

Every quote, interval and span was checked by the generator: quote verbatim in exactly one section and 20–600 characters; interval a substring of the quote and read to the stated bounds; bounds within `INTERVAL_LIMITS`; a folded `local_match` term of the mention's topic in the quote; span verbatim and at most 200 characters; at most 5 mentions per topic and 12 per file; no duplicate (topic, quote, interval); `none_reason` null exactly when mentions exist; text NFC, single-spaced and free of format characters. The generator itself is not in the repository.

Fixture correction EXAMS-01b (12 December 2026): en-03, en-07 and en-08 broke rules signed after they were written (B2 `negation-cue`; ER2 `ambiguous-association`). The rules were kept and the synthetic text was changed. en-03 ends its quoted sentence before "the remaining 4 guidelines gave no interval", which is now a separate sentence. en-07 reads "serum potassium 3–6-monthly and serum creatinine 3–6-monthly", and en-08 reads "estimated glomerular filtration rate should be assessed at least annually and urine albumin-to-creatinine ratio at least annually". Offsets, intervals, populations and mention counts did not change. All three now pass the §5.4 validators in `research/interval_extract.py`.

## 7. Search log (12 December 2026)

| # | Database | Query or request | Result |
|---|---|---|---|
| 1 | PubMed `esummary` | PMIDs 39613361, 35076659, 33904861 | PAPPS 2024 (spa) and two USPSTF statements, all typed Practice Guideline, with abstracts |
| 2 | PubMed `esearch` counts | `(guideline[pt] OR practice guideline[pt]) AND humans[mh]`, by language, abstract and 12-month entry window | Section 2 figures |
| 3 | PubMed `esearch` count | `review[pt] AND humans[mh] AND 2025/12/01:2026/11/30[edat] NOT (systematic review[pt] OR meta-analysis[pt] OR guideline[pt] OR practice guideline[pt])` | 102,530 |
| 4 | PubMed `esearch` | `"National Institute for Health and Care Excellence"[cn]` (44; 34 with abstract), `"World Health Organization"[cn] AND (guideline[pt] OR practice guideline[pt])` (77), `pubmed books[sb]` (40,078) and with guideline types (1,103) | Section 2 |
| 5 | PubMed `efetch` | PMID 28350428 | `PubmedBookArticle`, Review and Practice Guideline, English, abstract present; `28350428[uid] AND humans[mh]` = 0 |
| 6 | PubMed `esearch` / `esummary` | ADA Standards of Care section 6 (2024–2026), KDIGO 2024 CKD guideline, Brazilian Diabetes Society statements, "Diretriz Brasileira de Dislipidemias" (0 hits) | Section 2 |
| 7 | PubMed `esearch` counts | Weekly `[edat]` windows with and without `humans[mh]`; scope filter by `[mhda]` August and November 2026 split by `[edat]` | Section 3. November: 5,553 by MeSH date, 2,940 entered before 30 October (possibly inflated by year-end MeSH maintenance, so August is the figure used) |
| 8 | Web search | MeSH Practice Guideline scope note; NGC closure; NICE and Bookshelf; RACGP Red Book 10th edition; USPSTF and JAMA; PAPPS in *Atención Primaria*; SBD Diretriz; Conitec PCDT; WHO IRIS; MeSH date | Snippets; see sources |

Phrase searches that returned unusable results and are not relied on: `"guidelines for preventive activities in general practice"` (2,134 hits: PubMed mapped the words, not the phrase), `"protocolo clinico e diretrizes terapeuticas"` (2 hits, not inspected), `consensus development conference[pt]` (0, syntax not accepted).

## 8. Sources

Verified by opening:

- NLM MeSH, Practice Guideline [Publication Type], D017065: scope note, annotation, introduced 1996. https://meshb.nlm.nih.gov/record/ui?ui=D017065
- PubMed E-utilities records and counts listed in section 7 (metadata only; NLM credit "Courtesy of the U.S. National Library of Medicine"). https://eutils.ncbi.nlm.nih.gov/entrez/eutils/

From search snippets only (not opened; treat as leads):

- RACGP Red Book 10th edition, June 2024: https://www.racgp.org.au/gp-news/media-releases/2024-media-releases/june-2024/new-racgp-red-book-gives-gps-actionable-advice (403 to WebFetch) and https://www1.racgp.org.au/newsgp/racgp/flagship-preventive-health-guidelines-get-first-up
- AHRQ National Guideline Clearinghouse closure on 16 July 2018: https://www.aafp.org/news/government-medicine/20180627guidelineclearinghouse.html
- NICE guidance on nice.org.uk and NCBI Bookshelf: https://www.nice.org.uk/process/pmg20/resources and https://ncbi.nlm.nih.gov/books/NBK11822/
- USPSTF and JAMA publication partnership (2021 agreement): https://uspreventiveservicestaskforce.org/uspstf/sites/default/files/file/supporting_documents/uspstf-jama-promotion-agreement-2021.pdf
- PAPPS updates in *Atención Primaria*: https://pubmed.ncbi.nlm.nih.gov/39613361/ (identity confirmed through E-utilities)
- Sociedade Brasileira de Diabetes online guideline: https://diretriz.diabetes.org.br/2023/
- Conitec PCDT process and publication in the Diário Oficial da União: https://www.gov.br/conitec/pt-br/midias/legislacao/portaria27de2015_fluxotrabalho_elaboracaoeatualizacaopcdt.pdf and https://legis.senado.leg.br/sdleg-getter/documento?dm=9384297
- WHO IRIS scope: https://iris.who.int
- MeSH date `[mhda]`: https://www.nlm.nih.gov/oet/ed/navigator/mesh/index.html

## 9. Unknowns

- How many guideline records the library actually holds per exam topic (the job was not run here; needs `phi_research`, EXAMS-16).
- Whether any code path re-queries records that gain `humans[mh]` after the daily window (section 3).
- The pre-filter pass rate and the share of real abstracts with interval statements (EXAMS-16 dry run, and the live evaluation in section 13 of the design).
- Whether the RACGP, NICE, WHO and Brazilian sources above publish any of their content as PubMed articles with a guideline type beyond the examples checked.
