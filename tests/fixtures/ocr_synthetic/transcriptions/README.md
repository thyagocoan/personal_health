# Recorded vision transcriptions (synthetic corpus only)

Each `<model>-<date>.jsonl.gz` is the result file of one paid run of `api.ocr_eval_recorder`
(`python -m api.ocr_eval transcribe`, OCR_AGREEMENT 11.4 item 4) on the synthetic corpus of
`tests/fixtures/ocr_synthetic/generate.py`. It holds the model's rows for synthetic pages only,
so the run can be scored again offline without another paid call. The matching
`<model>-<date>.score.md` is the offline score of that file.

## `opus-5.5-2026-12-12`

**The `totals` and `gate` lines inside `opus-5.5-2026-12-12.jsonl.gz` are not valid.** They
were computed with OCR off (TASK-047). The render that the run is bound to ran in the `phi-ocr`
image, which sets `PHI_RUNTIME=container`. There, `--ocr pipeline` routed to an `ocr` service
that could not be reached, so every scan's OCR reading was "entry by hand" with no candidate
rows. The recorder still counted those scans as measured. As a result:

- every `scan` line's `agreement` counts show 0 rows accepted and 0 rows by hand;
- the last `totals` line reads `"verdict": "pass"`, which is not a measurement.

The recorded transcriptions themselves (the `rows` of each `scan` line, the pages sent, the
model, the prompt version and the cost) are valid. Only the agreement and gate figures in the
file are wrong.

**`opus-5.5-2026-12-12.score.md` is the authoritative result.** It scores the recorded rows
again with Tesseract switched on in the dashboard path, and its first lines give the command
and the tree revision it was made with.

Since TASK-047, `render --ocr pipeline` refuses to run (exit 2, `ocr-engine-off`,
`ocr-engine-unavailable` or `ocr-service-unreachable`) when the OCR side would read nothing,
and the render manifest records the effective engine (`ocr_effective`). The gate counts a scan
as measured only when its OCR reading was made by an engine and has candidate rows
(`ocr_eval.ocr_measured`). A scan read by hand can no longer make a gate pass.

### Re-scoring offline (no network, no paid call)

From the checkout, in Git Bash. `<corpus>` and `<results>` are folders outside the checkout,
and `<tag>` is a throwaway tag. Never use `phi-ocr:<PHI_REV>`, which is the live compose name.

```bash
# 1. The corpus (seed 20261212, generator version 3, 60 reports with the footnote scans),
#    generated inside the image.
docker build -f containers/platform/Dockerfile --target phi-ocr -t phi-ocr-eval:<tag> .
MSYS_NO_PATHCONV=1 docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:size=512m,mode=1777 \
  -v "$(pwd -W)/tests/fixtures/ocr_synthetic":/generator:ro -v <corpus>:/corpus \
  phi-ocr-eval:<tag> python -I /generator/generate.py --out /corpus --footnotes

# 2. The recorded transcriptions, decompressed.
gzip -dc tests/fixtures/ocr_synthetic/transcriptions/opus-5.5-2026-12-12.jsonl.gz \
  > <results>/opus-5.5-2026-12-12.jsonl

# 3. The score. PHI_RUNTIME= and PHI_OCR_ENGINE=tesseract turn the dashboard path's
#    Tesseract on inside the image.
MSYS_NO_PATHCONV=1 docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:size=512m,mode=1777 \
  --tmpfs /run/phi/transient:size=512m,uid=10007,gid=10007,mode=0700 \
  -e PHI_RUNTIME= -e PHI_OCR_ENGINE=tesseract \
  -v <corpus>:/corpus:ro -v <results>:/results:ro phi-ocr-eval:<tag> \
  python -m api.ocr_eval --corpus /corpus \
    --engine agree:pipeline+recorded:/results/opus-5.5-2026-12-12.jsonl \
    --engine agree:pipeline+oracle --markdown
```

The decompressed file has SHA-256
`29a0c6c91d3dad777a8a3ab1bee25a8394539fa73db18460eaaee8164b363418`. The offline scorer is not
bound to the render manifest hash, so it needs no render step. If the run is replayed with
the recorder instead, `transcribe` refuses a new render as `result-file-other-run`.
