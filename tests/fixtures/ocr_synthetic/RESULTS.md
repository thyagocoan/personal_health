# OCR comparison results (CONT-12)

These are the results of the comparison in `docs/architecture/CONTAINER_PLATFORM.md` section 8, "Comparison before switching". Everything here is a count, a rate or a size measured on synthetic data from `generate.py`. No real document was used.

**Gate result: FAIL.** Tesseract gives far more wrong-value candidates than the Windows OCR baseline: 155 against 1 with the configuration the dashboard would use, and 79 in the best configuration tried. Tuning DPI and binarisation did not close the gap (see Tuning). Under section 8, scanned PDFs therefore stay on manual entry plus the optional vision cross-check (decision C3) in the containers. Text-layer PDFs are unaffected: both pdftotext versions read them identically and without error.

## Setup

| Item | Value |
|---|---|
| Date | 12 December 2026 |
| Source | base `1e09e0e` plus the uncommitted CONT-11 working tree (dispatch patch applied by the lead) |
| Image | `docker build -f containers/platform/Dockerfile --target phi-ocr -t phi-ocr:check .`: Python 3.12.16 (trixie), poppler-utils 25.03.0, Tesseract 5.5.0 (Leptonica 1.84.1), Debian `tesseract-ocr-por` and `-eng`, util-linux 2.41.5 `prlimit` |
| Container flags | `--read-only --cap-drop ALL --security-opt no-new-privileges:true --network none --pids-limit 128 --memory 768m --cpus 1`, tmpfs `/run/phi/transient` (256 MB, uid 10007, mode 0700, noexec) and tmpfs `/tmp`; corpus mounted read-only |
| Windows baseline | `scripts/ocr_windows_pdf.ps1` through `python -m api.ocr_eval --engine windows:report` on the Windows 11 host. Host text tool: Xpdf `pdftotext` 4.00 |
| Corpus | `python -I tests/fixtures/ocr_synthetic/generate.py --out /corpus` (seed 20261212), generated inside the image: 60 reports (30 pt-BR, 30 en-US), 101 pages, 657 printed result rows, 60 text-layer PDFs. Each report also has 6 image-only scans: 200 and 300 dpi, rotated 0, 0.7 and 1.5 degrees, JPEG quality 60 with speckle noise. That gives 360 scans and 606 pages |
| Time budget | 24 s per document (`OCR_SECONDS`), the dashboard's own budget |

**Timing caveat.** Each engine ran in its own container limited to 1 CPU. Up to ten containers ran together on 14 host cores, with the Windows baseline running on the host at the same time. The seconds-per-page figures are therefore pessimistic for Tesseract and are not a clean benchmark for Windows.

## Full corpus, per engine

All 360 scans for the OCR engines; the 60 text-layer PDFs for the text engines. Each field cell reads correct/wrong/missing (precision/recall). The truth counts are:
- exam, value and unit: 3,942 over the scans, 657 over the text layer;
- flag: 1,536 and 256;
- date: 360 and 60.

"Wrong values" counts candidates whose value is present but differs from the truth.

| Engine | Docs | Pages read | Wrong values | Exam | Value | Unit | Range | Flag | Date | CER | Median s/page | Value recall vs baseline |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Windows OCR (baseline) | 360 | 606/606 | **1** | 2439/0/1503 (1.0/0.619) | 2438/1/1503 (1.0/0.619) | 2356/83/1503 (0.966/0.598) | 2166/151/1625 (0.935/0.550) | 42/0/1494 (1.0/0.027) | 357/0/3 (1.0/0.992) | 0.050 | 2.1 | 100 % |
| Tesseract, report language, psm 4 (dashboard default) | 360 | 606/606 | **155** | 2531/0/1411 (1.0/0.642) | 2376/155/1411 (0.939/0.603) | 2441/90/1411 (0.964/0.619) | 790/1262/1890 (0.385/0.200) | 0/1/1535 (0.0/0.0) | 357/0/3 (1.0/0.992) | 0.075 | 4.9 | 97.4 % |
| Tesseract, report language, psm 6 | 360 | 606/606 | 139 | 2198/0/1744 (1.0/0.558) | 2059/139/1744 (0.937/0.522) | 2117/81/1744 (0.963/0.537) | 456/784/2702 (0.368/0.116) | 429/38/1103 (0.919/0.279) | 357/0/3 (1.0/0.992) | 0.112 | 4.8 | 84.4 % |
| Tesseract, por+eng, psm 4 | 360 | 604/606 | 145 | 2534/0/1408 (1.0/0.643) | 2389/145/1408 (0.943/0.606) | 2479/55/1408 (0.978/0.629) | 834/1236/1872 (0.403/0.212) | 0/1/1535 (0.0/0.0) | 357/0/3 (1.0/0.992) | 0.075 | 5.3 | 98.0 % |
| Tesseract, por+eng, psm 6 | 360 | 605/606 | 128 | 2207/0/1735 (1.0/0.560) | 2079/128/1735 (0.942/0.527) | 2154/53/1735 (0.976/0.546) | 490/788/2664 (0.383/0.124) | 438/53/1089 (0.892/0.285) | 357/0/3 (1.0/0.992) | 0.106 | 5.4 | 85.3 % |
| Tesseract, por, psm 4 | 360 | 604/606 | 208 | 2468/0/1474 (1.0/0.626) | 2260/208/1474 (0.916/0.573) | 2423/45/1474 (0.982/0.615) | 834/1231/1877 (0.404/0.212) | 0/1/1535 (0.0/0.0) | 356/0/4 (1.0/0.989) | 0.075 | 4.9 | 92.7 % |
| Tesseract, eng, psm 4 | 360 | 606/606 | 79 | 2420/0/1522 (1.0/0.614) | 2341/79/1522 (0.967/0.594) | 2324/96/1522 (0.960/0.590) | 695/1229/2018 (0.361/0.176) | 0/0/1536 (n/a/0.0) | 355/0/5 (1.0/0.986) | 0.091 | 4.9 | 96.0 % |
| Dashboard path (`inspect_pdf_path`, Tesseract) | 360 | 606/606 | 155 | same as psm 4 report language | | | | | | n/a | 4.6 | 97.4 % |
| pdftotext, text layer, trixie poppler 25.03 (container) | 60 | 101/101 | 0 | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 256/0/0 (1.0/1.0) | 60/0/0 (1.0/1.0) | 0.000 | 0.4 | n/a |
| pdftotext, text layer, Xpdf 4.00 (Windows host) | 60 | 101/101 | 0 | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 657/0/0 (1.0/1.0) | 256/0/0 (1.0/1.0) | 60/0/0 (1.0/1.0) | 0.327 | 0.3 | n/a |

Notes on the table:
- **Text-layer CER.** Xpdf's CER of 0.33 comes from the layout text, where Xpdf places the unit column out of order. Content order recovers it, so the candidates are identical (next section).
- **Wrong values by scan variant.** The wrong values are spread evenly across the six variants (Tesseract psm 4, report language: 19 to 31 per variant, including 26 on the clean 300 dpi unrotated scans). Scan quality is not the cause.
- **Wrong ranges overstated for Tesseract.** The scorer compares ranges character for character, so `<130` counts as wrong against `< 130`, and so does `70-99` against `70 - 99`. In a 12-report sample, most of Tesseract's wrong ranges were spacing differences of this kind. Range is not part of the gate.
- **Flags.** Both engines mostly miss the single-letter H/L flag column. Windows finds 2.7 % of the flags, and Tesseract psm 4 finds none.

## Text layer across poppler versions

Running `python -m api.ocr_eval --compare text-host.details.json text-trixie.details.json` gives 60 documents, 0 different. The candidate rows (exam, value, unit, range, flag, page) from Xpdf 4.00 on the host and poppler 25.03 in the image have identical SHA-256 digests on all 60 reports.

The host has Xpdf, not a Windows build of poppler. This compares the two tools the two deployments actually use.

## Gate (section 8)

| Criterion | Measured | Result |
|---|---|---|
| Tesseract wrong-value candidates no more than the baseline's | 155 with the dashboard default (79 at best) against 1 | **Fail** |
| Candidate recall at least 95 % of the baseline's | Value recall 97.4 % of baseline with the dashboard default (exam recall 103.8 %) | Pass |
| Text-layer classification identical across poppler versions on all 60 reports | 60 of 60 identical | Pass |
| Median time at most 10 s a page | 4.9 s with the dashboard default (contended, 1 CPU) | Pass |
| **Overall** | | **Fail** |

## Failure classes (Tesseract psm 4, report language)

These come from a 12-report sample (72 scans) in which every wrong value was listed against its synthetic truth.
1. **Decimal separator dropped.** This is the dominant wrong-value class and the risk section 8 names: `5,5` → `55`, `2,1` → `21`, `1.7` → `17`, and in ranges `3,5 a 5,1` → `35a5,1`. The result is a plausible number ten times the printed one. It occurs on 300 dpi unrotated scans as often as on 200 dpi rotated ones.
2. **Decimals truncated.** `2,1` → `2`, `5,1` → `5`.
3. **Case and look-alike letters in units.** `mg/dL` → `mg/dl`, `mIU/L` → `mlU/L`.
4. **Spacing in ranges** (scored as wrong; see the notes above).
5. **Flag column not read.**

Windows OCR made one wrong value in 2,439 matched rows.

## Tuning (section 8, "if the gate fails")

These runs used the first 20 reports (120 scans, 204 pages). The tool is a throwaway harness that patches `ocr_tesseract.OCR_DPI`, the longest-side cap and the Tesseract `thresholding_method` around `api.ocr_eval.evaluate`. On the same 120 scans, Windows OCR scored value 824 correct and **0 wrong** (recall 0.619).

| Configuration | Pages read | Wrong values | Value correct (recall) | Median s/page |
|---|---|---|---|---|
| psm 4, report language, 300 dpi, Otsu (current) | 204/204 | 67 | 789 (0.592) | 4.9 |
| + Sauvola binarisation (`thresholding_method=2`) | 204/204 | 72 | 776 (0.583) | 4.9 |
| + Leptonica local Otsu (`thresholding_method=1`) | 204/204 | 58 | 736 (0.553) | 4.6 |
| 400 dpi | 194/204 | 60 | 610 (0.458) | 6.8 |
| 400 dpi + Sauvola | 195/204 | 51 | 595 (0.447) | 7.1 |
| eng, 400 dpi | 197/204 | 32 | 654 (0.491) | 6.9 |
| por+eng, psm 6, 400 dpi | 194/204 | 49 | 461 (0.346) | 7.1 |

No configuration comes near zero wrong values. Each one that lowers the count also cuts recall below 95 % of the baseline. At 400 dpi some pages no longer fit the 24 s budget.

## Child memory limit (`PHI_OCR_CHILD_AS_MIB`)

`generate.py --stress` writes five 16-page synthetic PDFs at the pre-flight caps (all under the 10 MB upload cap):

| File | What it stresses |
|---|---|
| `text-1008.pdf` | Dense 7 pt text on 1,008 pt square pages; OCR draws them at 300 dpi, 4,200 x 4,200 px |
| `text-5000.pdf` | The same on 5,000 pt pages, the side cap; OCR draws at 60 dpi, the PDF is 4 MB |
| `scan-600dpi.pdf` | One 8,400 x 8,400 px (70 MP) text scan shared by all 16 pages |
| `flate-400mb.pdf` | A 20,000 x 20,000 px Flate image that inflates to 400 MB, in a 383 KB file |
| `noise.pdf` | 2,000 x 2,000 px of incompressible noise |

Peak address space (VmPeak) and resident memory (VmHWM) of every child were sampled every millisecond from `/proc` while the production functions ran inside the image with a 4 GiB child limit. The table gives the worst case per tool over all five files:

| Child | Peak VmPeak | Peak RSS |
|---|---|---|
| `pdfinfo` | 38.5 MiB | 17 MiB |
| `pdftotext` | 100 MiB (`text-5000`, killed at the 60 s wall time); 42 MiB otherwise | 77 MiB |
| `pdftoppm` (OCR at 300 dpi and render at 2,000 px) | 89.4 MiB (the 70 MP scan and the 400 MB Flate image are streamed) | 67 MiB |
| `tesseract` (`por`, psm 4) | **294.4 MiB** (`text-5000`); 274 MiB on the dense 4,200 px pages | 273 MiB |

The production paths were also run with the real `prlimit` wrapper at three limits:

| Child AS limit | Outcome |
|---|---|
| **320 MiB** (default) | No allocation failure on any file. The only failures were Tesseract killed by the 60 s CPU limit on the densest pages, and pdftotext on `text-5000` stopped by the harness's 60 s wall time |
| 288 MiB | Tesseract aborts (SIGABRT, allocation failure) on `text-5000` |
| 256 MiB | Tesseract aborts on four of the five files |

For each tool, a bisection in 8 MiB steps found the smallest `prlimit --as` at which page 1 of each file still gives the same output as without a limit: byte-identical images, text or TSV. In the table, `tesseract` is Tesseract psm 4 at the file's OCR resolution:

| File | pdfinfo | pdftotext | pdftoppm OCR | pdftoppm render | tesseract `por` | tesseract `por+eng` | Words read |
|---|---|---|---|---|---|---|---|
| `text-1008` | 39 | 47 | 63 | 63 | 276 | 307 | 3,696 |
| `text-5000` | 39 | n/a (over 60 s) | 79 | 63 | **299** | **315** | 0 (7 pt text at 60 dpi) |
| `scan-600dpi` | 39 | 39 | 95 | 71 | 276 | 307 | 3,708 |
| `flate-400mb` | 39 | 39 | 95 | 71 | 205 | 221 | 0 |
| `noise` | 39 | 39 | 95 | 71 | 268 | 284 | 0 |

All values are in MiB.

The whole service was also measured with two job slots, in two runs:
- **Ordinary corpus scans:** six concurrent requests (three `/v1/ocr`, three `/v1/render`) all returned 200. Service RSS was 49 MiB idle and 55 MiB peak; the container's `memory.peak` was 272 MiB.
- **Dense stress files:** service RSS peaked at 87 MiB and the container at 313 MiB. OCR read 0 pages within the 24 s budget and render read 0 within 45 s, so both answered with no reading, as designed.

**Decision: keep 320 MiB.** The worst synthetic case needs 299 MiB with `por`, the dashboard's language order, which leaves 21 MiB of headroom. With a single `por+eng` pass it needs 315 MiB, which leaves only 5 MiB. If `por+eng` is ever adopted, raise the limit to 336 MiB. The worst-case budget is 2 x 320 MiB of child address space plus 87 MiB of service RSS, which is 727 MiB, inside the 768 MB container limit. RSS is lower than address space, so the realistic peak is about 2 x 273 + 87 = 633 MiB.

The old bounds of `PHI_OCR_CHILD_AS_MIB` (128 to 344 MiB) were wrong at both ends, so they are now **320 to 336 MiB** in `pdf_render_poppler.CHILD_ADDRESS_SPACE_BOUNDS_MIB`:
- **Upper bound.** At 344 MiB, 2 x 344 + 87 = 775 MiB, which is over 768 MiB. At 336 MiB, 2 x 336 + 87 = 759 MiB, which fits.
- **Lower bound.** Anything below 320 MiB fails the worst synthetic pages (299 or 315 MiB needed).

Values outside the bounds fall back to 320 MiB.

On the densest synthetic pages, Tesseract needs more than 60 s of CPU on 1 CPU. The 24 s document budget ends those jobs long before the CPU limit, so the CPU limit is not the binding constraint.

## How to reproduce

```text
docker build -f containers/platform/Dockerfile --target phi-ocr -t phi-ocr:check .
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges:true --network none \
  --memory 768m --cpus 1 --tmpfs /run/phi/transient:uid=10007,gid=10007,mode=0700 --tmpfs /tmp \
  -v <repo>/tests:/work/tests:ro -v <out>:/corpus -w /work phi-ocr:check \
  python -I tests/fixtures/ocr_synthetic/generate.py --out /corpus
docker run ... -v <out>:/corpus:ro phi-ocr:check python -m api.ocr_eval \
  --corpus /corpus --engine tesseract:report:4 --details /tmp/t.json --markdown
python -m api.ocr_eval --corpus <out> --engine windows:report --markdown   # Windows host
python -I tests/fixtures/ocr_synthetic/generate.py --out <dir> --stress     # memory PDFs
```

The memory and tuning harnesses were throwaway scripts outside the repository. Their method is described above.
