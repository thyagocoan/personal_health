# Research core fixtures (RESEARCH-05)

All records here are synthetic. Identifiers are outside the live ranges in use
(PMIDs 99000001 and up, `PMC99000001`, `NCT99000001` and up) or use the Crossref test DOI
prefix `10.5555`. Titles and abstracts are invented and start with "Synthetic fixture".

The structure follows responses captured from the public APIs on 11 December 2026 with the
public term "ferritin" and the client's own headers (`User-Agent: python-http.client`, no email,
no key). The captured bodies were not stored; only their shapes were copied.

| File | Modelled on |
|---|---|
| `pubmed/esearch.json`, `esearch_error.json` | `eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?retmode=json`, `application/json; charset=UTF-8` |
| `pubmed/efetch.xml` | `efetch.fcgi?retmode=xml&rettype=abstract`, `text/xml; charset=UTF-8`, including NCBI's external DOCTYPE line |
| `pubmed/efetch_entity_expansion.xml`, `efetch_external_entity.xml` | Hostile documents for RT4; not from any service |
| `europepmc/search_core.json` | `www.ebi.ac.uk/europepmc/webservices/rest/search?resultType=core&format=json` (API 6.9) |
| `ctgov/studies_page1.json`, `studies_page2.json` | `clinicaltrials.gov/api/v2/studies?format=json&fields=…` with `nextPageToken` paging |

Observed during capture and covered by tests: Europe PMC and ClinicalTrials.gov both send
`Set-Cookie`, which the client drops; Europe PMC answered one request with an HTML 500 page and
another with an HTML 503, which the client treats as retryable and never parses as JSON; the
`lite` Europe PMC result type has no `license` field.
