# Research extra-source fixtures (RESEARCH-06)

All records here are synthetic. DOIs use the Crossref test prefix `10.5555`; OpenAlex IDs start
`W99`/`S99`. Titles and abstracts are invented and start with "Synthetic fixture" (or are a
one-line synthetic stand-in). No captured abstract, title, author or institution is stored.

The structure follows responses read from the public APIs on 11 December 2026 with date
windows or public DOIs only, the client's own `User-Agent: python-http.client`, no email, no
key and no cookie. Only the shapes were copied.

| File | Modelled on |
|---|---|
| `biorxiv/details_medrxiv_page1.json`, `details_medrxiv_page2.json` | `api.biorxiv.org/details/medrxiv/{from}/{to}/{cursor}`, `application/json`. `messages[0]` has `status`, `category`, `interval`, `cursor` and `count` as integers, `count_new_papers` and `total` as strings. Records have `version` as a string and `published` "NA" or a DOI. |
| `biorxiv/no_posts.json` | The same endpoint with a cursor past the end: `{"status": "no posts found"}` and an empty collection |
| `biorxiv/pubs_medrxiv.json` | `api.biorxiv.org/pubs/medrxiv/{from}/{to}/{cursor}`: `preprint_doi` (the API page says `biorxiv_doi`), `published_doi`, `preprint_platform` |
| `crossref/notices_page.json` | `api.crossref.org/works?filter=update-type:…,from-created-date:…,until-created-date:…&rows=…&select=DOI,type,created,update-to&cursor=*`, `message-type` `work-list`, with `next-cursor` |
| `crossref/works_updated_by.json` | `api.crossref.org/works?filter=doi:…,doi:…&select=DOI,updated-by`; `updated-by` entries with `source` `publisher` or `retraction-watch` and a `record-id` |
| `openalex/works.json` | `api.openalex.org/works?filter=doi:…\|…&per_page=…&select=id,doi,is_retracted,open_access,primary_location,best_oa_location`; `primary_location.source` with `is_in_doaj`, `is_suspected_hijacked`, `listed_in` |
| `ctgov/version.json` | `clinicaltrials.gov/api/v2/version` (`apiVersion`, `dataTimestamp`) |

Observed during capture and covered by tests or code comments:

- bioRxiv: the `/json` suffix returns the same bytes as no suffix; a withdrawn version has
  `type` "withdrawn"; medRxiv and bioRxiv DOIs posted in December 2026 use the prefix
  `10.64898`, older ones `10.1101`.
- Crossref: the public pool reply carries `x-rate-limit-limit: 1`, `x-rate-limit-interval: 1s`,
  `x-concurrency-limit: 1` and `x-api-pool: public-array`; `rows` above 1,000 is a 400.
- OpenAlex: keyless replies carry `X-RateLimit-Limit-USD: 0.1`, `X-RateLimit-Remaining-USD`,
  `X-RateLimit-Cost-USD: 0.0001` and `X-RateLimit-Reset`, and the body's `meta.notice` names
  the shared per-IP budget. The fully percent-encoded `doi:a%7Cb` filter works.
- ClinicalTrials.gov: the `studies` reply has no `dataTimestamp`; only `/api/v2/version` does.
