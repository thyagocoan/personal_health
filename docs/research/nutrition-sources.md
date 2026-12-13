# Nutrition data sources: licences, pins and reference values (NUT-01)

**Checked** 11 December 2026 by `research-analyst` for NUT-01 ([design §2, §4.1, §12.2](../architecture/NUTRITION_AND_CALENDAR.md), finding L5).
**Machine-readable register** [`src/api/nutrition_sources.json`](../../src/api/nutrition_sources.json), schema-tested by `tests/unit/test_nutrition_sources.py`.
**Scope** Public datasets and public licence pages only. No personal data was used, and no search query described the owner. This note reads published terms; it is not legal advice.

## 1. Result for the NUT-02 gate

| Source | Can it be downloaded, stored locally, transformed and shown in this personal app? | Gate |
|---|---|---|
| AFCD Release 3 (FSANZ) | **Yes**, under both FSANZ instruments that may apply (§2). The extra duties in the stricter one apply only when the data or a derived work is **distributed**, meaning made available to the public. | **Pass for local, personal, non-distributed use** |
| USDA FoodData Central, Foundation Foods and SR Legacy | **Yes.** Public domain (CC0 1.0); citation requested (§3). | **Pass** |

Condition carried into NUT-02 and later tasks: no AFCD file, no AFCD-derived database and no real AFCD rows go into the repository, fixtures, screenshots or any shared location. Fixtures must stay synthetic. If the project ever publishes or shares AFCD-derived data, the licence needs a new review first.

## 2. AFCD Release 3 licence and terms

### 2.1 What FSANZ publishes (read 11 Dec 2026)

There are two live FSANZ instruments, and FSANZ does not say which one governs Release 3.

**A. FSANZ website copyright statement.** https://www.foodstandards.gov.au/legal-policies/copyright, page last updated 29 October 2026. Read from the page HTML.

- Quoted: "Unless expressly noted otherwise, material presented on this website is provided under a Creative Commons Attribution 4.0 Australia (CC BY 4.0) licence, except for: the Food Standards Australia New Zealand logo; and third party material."
- Quoted: "You may copy, distribute, transmit and adapt the material covered by the CC BY 4.0 licence for commercial and non-commercial purposes; but you must attribute the work in the following manner: © Food Standards Australia New Zealand."
- Quoted: "The attribution must not, in any way, suggest that FSANZ endorses you or your use of the work."
- Third-party material is outside CC BY 4.0 and may need the owner's permission.

**B. AFCD Data User Licence Agreement.** https://www.foodstandards.gov.au/science-data/monitoringnutrients/afcd/datauserlicenceagreement, page last updated 25 February 2025. Read from the page HTML. The page is still served, but the Release 3 pages do not link to it.

- Quoted: "Download Australian Food Composition files by reading and accepting the terms and conditions below."
- Quoted: "Food composition publications are licensed by Food Standards Australia New Zealand (FSANZ) under a licence based on a Creative Commons Attribution-ShareAlike 3.0 Australia licence."
- Coverage: it defines "Australian Food Composition Database" generically, as a reference database of nutrient content of Australian foods. That wording covers Release 3, which was published after the page was last updated.
- The grant (clause 3A), paraphrased: a worldwide, royalty-free, non-exclusive licence to reproduce the work, put it in collections, create and reproduce derivative works, and distribute any of these. "Reproduce" explicitly includes storage in digital form.
- "Distribute" is defined as making the work available to the public by any means.
- Duties on distribution (clauses 4A to 4C), paraphrased:
  - distribute only under this licence;
  - include the licence or its link, the Limitation of Data Statement, and a statement that the work is based on Australian data, which may not suit other countries;
  - license derivative works under the same terms;
  - keep notices intact;
  - name FSANZ and the title;
  - mark changes;
  - imply no endorsement.
- Clause 5: the databases contain third-party data, and those owners agreed to its release under this licence. FSANZ gives no warranty against third-party claims.
- Other clauses: an "as is" disclaimer, a liability limit, automatic termination on breach, and ACT law.

**Pages checked with no licence text.** These pages show only the site footer "© Food Standards Australia New Zealand", linked to statement A:

- the AFCD landing page (updated 18 May 2026);
- About AFCD (updated 4 Dec 2026);
- Data files and the Excel download page (both updated 23 Dec 2025);
- the searchable database page.

The Release 3 "About" PDF (December 2025) has no licence or citation text in its extracted page text. The "Contents" sheets of the six workbooks also have no licence text.

**Older listing, not relied on.** data.gov.au lists AFCD under CC BY 2.5 AU. Per a search snippet, that listing describes Release 1. It was not opened and is treated as out of date.

### 2.2 Reading

- **The two instruments disagree on terms.** CC BY 4.0 versus a CC BY-SA 3.0 AU-based custom licence. The Data User Licence is specific to the AFCD and handles the third-party data (clause 5) that CC BY 4.0 excludes. It is therefore the safer one to follow. The register follows it and also meets the CC BY 4.0 attribution form.
- **Personal use is permitted under either.** Downloading, storing locally, building a transformed SQLite file (kJ to kcal, filtering, allergen tags) and showing values on the owner's own PC are all within the grant. Showing data on one's own PC is not "distribution". So none of the share-alike or notice duties is triggered.
- **Attribution.** The register's text (below) uses the CC BY 4.0 form "© Food Standards Australia New Zealand". It names Release 3 and the Data User Licence, marks the data as converted and selected, and says FSANZ does not endorse the app. It is shown with the licence link and both required notices. That is more than personal use strictly needs, and it costs little.
  - Register text: "Food data: Australian Food Composition Database - Release 3, © Food Standards Australia New Zealand. Used under the FSANZ Data User Licence Agreement; values were converted and selected by this app. FSANZ does not endorse this app."
  - It replaces the shorter wording in design §2.2. The lead decides whether the UI uses it (§7).
- **Still unverified.** FSANZ's own view of which instrument applies to Release 3. The copyright page invites questions through its contact form to the Information Officer.

### 2.3 AFCD facts that matter for NUT-02

Verified in the downloaded files unless stated otherwise.

| Fact | Evidence | Consequence |
|---|---|---|
| 1,588 foods; 58 core nutrients plus up to 210 more | About AFCD page; nutrient profiles sheet has 1,591 rows (title, blank, header, 1,588 foods) and 272 columns | Matches design §2.1 |
| **Values below the limit of reporting are stored as 0** | Nutrient details "Contents" sheet and About PDF p.3: "<LOR" results are "reported as zero" | An AFCD zero can mean "trace, not quantified", not true zero. The health content rule needs missing, zero and out-of-range values to look different. NUT-02 and NUT-09 should label an AFCD 0 as "0 or below the limit of reporting" (§7). |
| A blank value means not analysed, not absent | About PDF p.1 | Matches "missing stays missing" |
| Zeros used as placeholders in non-nutrient fields: specific gravity 0 for all solids; nitrogen factor and fat factor 0 for recipe-derived foods | Food details "Contents" sheet | Do not treat these as measured values |
| Two energy columns: "Energy with dietary fibre, equated (kJ)" and "Energy, without dietary fibre, equated (kJ)" | Nutrient profiles header row | NUT-02 must choose one and record it (§7) |
| Two carbohydrate columns: "Available carbohydrate, without sugar alcohols (g)" and "with sugar alcohols (g)" | Same | Same |
| Other design nutrients present: Protein, Fat total, Total dietary fibre, Total sugars, Sodium (Na) (mg), Total saturated fatty acids equated (g) | Same | |
| Sheets: Nutrient profiles has "All solids & liquids per 100 g" and "Liquids only per 100 mL" | Workbook structure | Use the per-100 g sheet |
| Derivation per food: Analysed 1,046, Recipe 417, Borrowed 78, Imputed 29, plus Label data and Estimated (counts from PDF figure 1, extracted text) | About PDF p.2 | Recipes (417) feed the N-3 (b) "uncertain" rule |
| Serve measures are **not** in the six downloads. They belong to the AUSNUT 2023 food measures. | About PDF p.5 | The `measure` table stays empty for AFCD unless another source is added |
| The PDF lists "Retention factors" as a download; the page offers "Reference List" instead | PDF p.1 vs download page | Cosmetic |
| The download page labels Nutrient details as 1.1 MB; the file is 107,383 bytes | Download | Cosmetic; the size in the register is the real one |

## 3. USDA FoodData Central

**Licence.** https://fdc.nal.usda.gov/, read from the page HTML on 11 Dec 2026.

- Quoted: "USDA FoodData Central data are in the public domain and they are not copyrighted. They are published under CC0 1.0 Universal (CC0 1.0)."
- Quoted: "No permission is needed for their use, but we request that users list FoodData Central as the source of the data".
- Suggested citation (quoted): "U.S. Department of Agriculture, Agricultural Research Service, Beltsville Human Nutrition Research Center. FoodData Central. [Internet]. [cited (enter date)]. Available from https://fdc.nal.usda.gov/."

**Downloads.** https://fdc.nal.usda.gov/download-datasets/. The page gives relative paths under `/fdc-datasets/`, with no checksums and no last-updated date. Foundation Foods latest is 10/2026. Quoted: "SR Legacy is the final release of the Standard Reference data type. These data will not be updated."

**Foundation or SR Legacy as the fallback.** Counted in the CSV zips, reading members in memory:

| Nutrient (FDC id) | Foundation Foods Oct 2026 (424 foods in `foundation_food.csv`) | SR Legacy Apr 2018 (7,793 foods) |
|---|---|---|
| Energy kcal (1008) / kJ (1062) | 95 / 95 | 7,793 / 7,793 |
| Energy, Atwater general factors (2047) | 374 | 0 |
| Energy, Atwater specific factors (2048) | 289 | 0 |
| Protein (1003) | 407 | 7,793 |
| Total fat (1004) | 393 | 7,793 |
| Carbohydrate by difference (1005) | 374 | 7,793 |
| Total dietary fibre (1079) | 234 | 7,231 |
| Total sugars (1063 in Foundation; 2000 in SR Legacy) | 161 | 6,007 |
| Sodium (1093) | 378 | 7,709 |
| Total saturated fatty acids (1258) | 174 | 7,450 |

What this shows, neutrally:

- **Coverage.** Foundation is recent analytical data for a few hundred foods, with patchy coverage of the design's eight nutrients. SR Legacy covers almost 7,800 foods with near-complete coverage, but it has been frozen since 2018.
- **Energy.** A Foundation-first order would leave many plan items partial. If NUT-02 reads only nutrient 1008 or 1062, 329 of 424 Foundation foods have **no energy**. Most carry energy only as 2047 or 2048.
- **`food.csv`.** It holds 498 rows with data type `foundation_food`, but `foundation_food.csv` lists 424. NUT-02 should key on `foundation_food.csv`.
- **Carbohydrate.** USDA "Carbohydrate, by difference" includes dietary fibre, but AFCD "available carbohydrate" does not. Mixing them without conversion would overstate carbohydrate for USDA foods (§7).
- **Format.** The register pins the CSV zips. They are read with the standard library, which avoids a new dependency (L5). The SR Legacy JSON is 210 MB uncompressed. The JSON zips were downloaded and hashed but are **not** pinned:
  - Foundation JSON `FoodData_Central_foundation_food_json_2026-10-29.zip`: 696,866 bytes, SHA-256 `dd414cc9f1a132626bad354ef6655972c78b44aff14f16114dc899708663c579`;
  - SR Legacy JSON `FoodData_Central_sr_legacy_food_json_2018-04.zip`: 13,456,312 bytes, SHA-256 `0fe8ae486a2c8eb42cb96413f058deb51863a46c8fb8eeb4b1fb45006dd338ef`.
- **Size label.** The download page labels SR Legacy CSV as 6.7M; the file is 6,074,592 bytes.

## 4. Pinned files (L5)

All files were downloaded on 11 Dec 2026 over HTTPS into a new, empty temp folder and treated as untrusted. No file was executed. Workbooks and zips were opened only by member name, in memory, with the standard library (`python -I`). The folder was deleted afterwards. **No publisher publishes checksums for any of these files**, so each SHA-256 below is our own and cannot be compared with a publisher value. "Uncompressed" is the sum of zip member sizes, useful for NUT-02's caps.

AFCD base URL: `https://www.foodstandards.gov.au/sites/default/files/2025-12/` (spaces encoded as `%20`).

| File | Bytes | Uncompressed (members) | SHA-256 | Build input |
|---|---|---|---|---|
| AFCD Release 3 - Food Details.xlsx | 1,137,444 | 2,737,145 (32) | `69aa096c45cb0699db60a9c544442312e9ff09af587b99c42dc78bc26f689629` | yes |
| AFCD Release 3 - Nutrient profiles.xlsx | 2,107,021 | 13,145,032 (36) | `14cb3e73dbf58987b440e6299624c0fefd7a4e61591fc1f753995d9534e0efc9` | yes |
| AFCD Release 3 - Recipes.xlsx | 109,100 | 465,753 (33) | `81925cd790b4d914e9016fe71e273e4b5823cbcea7d6aafc277ebbc160e762ef` | yes |
| AFCD Release 3 - Nutrient details.xlsx | 107,383 | 386,598 (53) | `7c455129a90e65d29840ecd188fa223cca8bdf0729b21efebc286884d69fafaa` | yes |
| AFCD Release 3 - Food group information.xlsx | 904,432 | 1,315,284 (34) | `e2d0507394ce5c2abe1f186d36058affa6d532c0d50ea18cf98908e368e17e90` | yes |
| AFCD Release 3 - Reference List.xlsx | 69,194 | 151,964 (32) | `970bd41a4a85f172ca152c61561027c7970c70ed179e757a7b3c541e02497160` | no |
| About the Australian Food Composition Database - Release 3.pdf | 208,275 | — | `4bab2ee27256e0f4976038c912697a35e55edd0387759c05d551baf621e1a78a` | no |
| FoodData_Central_foundation_food_csv_2026-10-29.zip (`https://fdc.nal.usda.gov/fdc-datasets/`) | 4,209,875 | 36,546,410 (26) | `c3158a5d1b758f56ef20ec76d93603d2bf872e739d51f5f3079e3ef46181351a` | yes |
| FoodData_Central_sr_legacy_food_csv_2018-04.zip (same host) | 6,074,592 | 39,791,883 (19) | `b80817294b8850530aaedf2e515c02593b1824f763a0ff356e5c2081643e6fd0` | yes |

More notes for NUT-02:

- **Largest members.** The largest single member is SR Legacy `food_nutrient.csv` (36,366,059 bytes). Its largest worksheet is the AFCD nutrient profiles sheet, inside a 13.1 MB workbook.
- **Workbook metadata.** The AFCD workbooks carry the document classification "[SEC=OFFICIAL]" and author names in `docProps/core.xml`. This is publisher metadata, so do not copy it into the build output.
- **Hashes.** The hashes were checked against the files a second time before deletion. Each matched.

## 5. NHMRC Nutrient Reference Values and the design's figures (§4.1)

**Not verified against the primary source.** On 11 Dec 2026:

- www.eatforhealth.gov.au returned HTTP 403 (protein page, node/149), timed out (macronutrient balance, dietary fibre), or failed in headless Chromium with an HTTP/2 protocol error (one try);
- www.nhmrc.gov.au accepted connections but sent no bytes within 90 s (executive summary PDF, full NRV PDF, publication page);
- health.govt.nz returned 403;
- WebFetch refuses web.archive.org. Bypassing that was not attempted.

| Item | Design figure | What was found | Status in register |
|---|---|---|---|
| AMDR, adults: protein, fat, carbohydrate as % of energy | 15–25 %, 20–35 %, 45–65 % | Australian Bureau of Statistics, *Usual nutrient intakes, 2023*, released 17 Mar 2026: https://www.abs.gov.au/statistics/health/food-and-nutrition/usual-nutrient-intakes/latest-release. It lists the AMDRs as carbohydrate 45–65 %, fat 20–35 % and protein 15–25 %, citing the NHMRC Eat For Health macronutrient-balance page. An ABS 2012–13 page also gives carbohydrate 45–65 %, citing NHMRC 2006. Read via WebFetch; the tool summarised the page, and no verbatim quote was captured. | `secondary_only`, **`usable_as_bound: false`**. **No mismatch with the design** in the secondary source. |
| Protein NRV by sex (information only) | Not stated in the design | Primary source unreachable. ABS 2023 lists weighted EARs by ABS age group (for example 52 g/day for males and 37 g/day for females aged 18–64). These are not the NRV age bands and not the RDI, so they are not recorded. | `unavailable`, not usable |
| Dietary fibre NRV by sex (information only) | Not stated | Primary source unreachable; no official secondary figure found | `unavailable`, not usable |
| Australian Dietary Guidelines (2013) | Cited as a curated reference | Site unreachable. The edition and any revision now under way were not confirmed. | `unavailable`, citation only |
| Licences of the NRV and ADG material | — | Copyright pages unreachable | `not_verified` for all four |

**Consequence under the NUT-01 acceptance rule.** "Verified with page references, or marked unavailable (then the bound is not used)." As the register stands, NUT-06 may not use the AMDR as a reference bound, and the protein and fibre information lines have no figure. The test `test_only_primary_verified_values_can_be_bounds` enforces this. To change it, someone must open the NHMRC or Eat For Health pages from a network or browser that can reach them. They then record the quote, the page reference and the date, and set `verification: "primary"`, `primary_checked: true`, `page_reference` and `usable_as_bound: true` (§7).

## 6. Search and access log (11 Dec 2026)

| # | Query or URL | Tool or filter | Result |
|---|---|---|---|
| 1 | FSANZ AFCD Excel download page | WebFetch | 7 files and URLs; no licence text; updated 23 Dec 2025 |
| 2 | FSANZ copyright page | WebFetch, then curl HTML | CC BY 4.0 statement; updated 29 Oct 2026 |
| 3 | FSANZ AFCD Data User Licence page | WebFetch, then curl HTML | Full text read; updated 25 Feb 2025 |
| 4 | About AFCD, AFCD landing, Data files, search page, disclaimer | WebFetch | No licence text; footer only |
| 5 | "Australian Food Composition Database Release 3 licence Creative Commons FSANZ data user licence" | WebSearch, standard | 10 results: FSANZ DUL, data.gov.au, researchdata.edu.au, Release 3 PDF. No Release 3-specific licence found. |
| 6 | FDC download page and home page | WebFetch, then curl HTML | File paths; CC0 statement and citation |
| 7 | AFCD (7 files) and FDC (4 zips) | curl into a new temp folder | All HTTP 200; hashed |
| 8 | Eat For Health NRV pages (macronutrient balance, protein, dietary fibre, node/149) | WebFetch; one headless Chromium try | 403, time-outs, HTTP/2 error |
| 9 | NHMRC executive summary PDF, full NRV PDF, publication page | curl (90 s limit), WebFetch | No response or 403 |
| 10 | "Nutrient Reference Values Australia New Zealand acceptable macronutrient distribution range protein 15-25% fat 20-35% carbohydrate 45-65% NHMRC" | WebSearch, standard | 9 results; no primary page opened |
| 11 | `"Acceptable Macronutrient Distribution Range" "15 to 25" protein "20 to 35" fat "45 to 65" carbohydrate Australia` | WebSearch, standard | 10 results, including ABS pages; PMC and other sites not used |
| 12 | "abs.gov.au usual nutrient intakes Acceptable Macronutrient Distribution Range …" | WebSearch, `allowed_domains: abs.gov.au` | 10 results; ABS 2023 page opened |
| 13 | Health NZ NRV publication page | WebFetch | 403 |

**Opened in full versus snippet only.**

- **Opened in full:** FSANZ copyright page; Data User Licence; FDC home licensing section; the Contents sheets and header row of the AFCD workbooks; the extracted text of the About PDF.
- **Tool summary, no verbatim text captured:** the FSANZ landing, About, Data files and search pages; the FDC download page; both ABS pages.
- **Snippet only, not relied on:** the data.gov.au CC BY 2.5 listing.

## 7. Open points for the lead (questions, not decisions taken here)

1. **AMDR bound.** Accept ABS 2023 as enough to use the AMDR, or keep it unusable until someone reaches the NHMRC or Eat For Health source? The register currently says unusable.
2. **AFCD licence confirmation.** Ask FSANZ which instrument governs Release 3? This is optional for local use.
3. **Attribution wording.** Update design §2.2 and NUT-09 to the register's attribution, with the licence link and the two notices?
4. **AFCD zeros.** Show an AFCD 0 as "0 or below the limit of reporting"? This touches the health content rule on zero versus missing.
5. **Energy and carbohydrate basis** (NUT-02):
   - which AFCD energy column to use;
   - which available-carbohydrate column to use;
   - how to make USDA carbohydrate comparable (by difference includes fibre);
   - which USDA energy id to use when 1008 is absent (2047 or 2048).
6. **Fallback order.** Keep Foundation, then SR Legacy, given the coverage in §3? Or use Foundation only when all eight nutrients are present?

## 8. Limits

- No publisher checksums exist, so a file replaced at the same URL would be caught only by our own pin. That is the purpose of the pin.
- Licence reading is the analyst's reading of public text, not legal advice.
- The NHMRC figures are not verified (§5).
- The checkout-file risk in design §2.2 still applies: a local process able to write the checkout could alter these pins.
