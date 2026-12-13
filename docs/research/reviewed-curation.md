# Reviewed public evidence curation

**TASK-026 · EVID-01 · Review date 8 December 2026**

The curation export records decisions for five public sources. Two records carry attributed engineering summaries. Three carry bibliographic or rights metadata. The export includes source and licence links, a revision and locator, applicability, limitations and a canonical manifest digest. Keep the citation ID and attribution with any copied summary.

```powershell
uv run --locked python -m src.api.research_curation
```

| Source | Review decision | Applicability and limit |
|---|---|---|
| E-H01 · Tao et al. (2020), DOI 10.1038/s41378-020-0171-1 | Include a paraphrase of the acquisition result. Publisher lists CC BY 4.0. | The reported 24-channel system is an engineering precedent. It uses a different sensor construction and cannot validate the proposed array. [Article and publisher rights](https://www.nature.com/articles/s41378-020-0171-1) |
| E-H02 · Fuchs, Chen and Shiang (2024), DOI 10.3390/s24154918 | Include a paraphrase of the equipment and calibration range. Publisher lists CC BY 4.0. | Reduced layouts were simulated from commercial insole recordings. Useful for designing placement tests and selecting a comparator. [Article](https://www.mdpi.com/1424-8220/24/15/4918) · [Version notes](https://www.mdpi.com/1424-8220/24/15/4918/notes) |
| E-C01-ACR · Chronic Foot Pain, 2025 update published in 2026 | Metadata only. Publisher copyright statement reserves rights. | Include as a source for clinician review of imaging indications. This export does not include recommendations or article text. [Bibliographic and copyright record](https://pubmed.ncbi.nlm.nih.gov/41701128/) |
| E-N01 · Australian Food Composition Database | Metadata only. Reviewed FSANZ distribution, attribution and modification terms. | Applicable to Australian nutrient data after review of the selected release and intended distribution. [FSANZ licence](https://www.foodstandards.gov.au/science-data/monitoringnutrients/afcd/datauserlicenceagreement) |
| E-N02 · USDA FoodData Central | Metadata only. USDA identifies the data as CC0 1.0 and requests attribution. | Review the selected release and data type before using nutrient values. [USDA licensing](https://fdc.nal.usda.gov/api-guide/#licensing) |

For CC BY 4.0 material, retain authorship, source and licence links, and identify changes. Check figure and table credits before reuse. The export contains original project paraphrases and no reproduced figures, tables, protected clinical text or nutrient records. [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

The [source methodology](evidence-register.md) governs review. Check publisher corrections and version status before reusing a finding. Create a new revision and keep the older citation resolvable if the underlying source or summary changes. Use `uv run --locked python -m src.api.research_curation --benchmark` to rebuild an isolated offline index of the two approved paraphrases and compare citations with labeled examples. Metadata-only items stay outside that index. The existing Qdrant and MedGemma fixture benchmarks retain their original corpus.
