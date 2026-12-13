Offline re-score, 13 December 2026 (TASK-047 and OCR-AGREE-12 fixes): the table is identical to the 12 December score. Tree: `c278da8` with the uncommitted TASK-047 and L4 changes (`ocr_eval.py`, `ocr_eval_recorder.py`, `ocr_agreement.py`, `panel_crosscheck.py`). Image: `phi-ocr-eval:ocr-agree-12`, built from that tree with `docker build -f containers/platform/Dockerfile --target phi-ocr -t phi-ocr-eval:ocr-agree-12 .` (`sha256:2ce6e68e2f14e98e9306f869efef9bf00ecc4e22b6f5dd072bb9ee04e42ac86f`). Input: `opus-5.5-2026-12-12.jsonl.gz` decompressed (SHA-256 `29a0c6c91d3dad777a8a3ab1bee25a8394539fa73db18460eaaee8164b363418`); corpus seed 20261212, generator 3. Exit code 0. With the TASK-047 rule, every one of the 420 scans has an OCR reading with candidate rows, so all are measured. This table is the authoritative result; the `totals` and `gate` lines inside the `.jsonl.gz` are not valid (see `README.md`).

```bash
MSYS_NO_PATHCONV=1 docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:size=512m,mode=1777 --tmpfs /run/phi/transient:size=512m,uid=10007,gid=10007,mode=0700 -e PHI_RUNTIME= -e PHI_OCR_ENGINE=tesseract -v <corpus>:/corpus:ro -v <results>:/results:ro phi-ocr-eval:ocr-agree-12 python -m api.ocr_eval --corpus /corpus --engine agree:pipeline+recorded:/results/opus-5.5-2026-12-12.jsonl --engine agree:pipeline+oracle --markdown
```

| Engine | Group | Scans | Accepted | Wrong values | Wrong any field | Recall | By hand | AI only | Gate |
|---|---|---|---|---|---|---|---|---|---|
| agree:pipeline+recorded:/results/opus-5.5-2026-12-12.jsonl | standard | 360 | 1020 | 0 | 0 | 0.2588 | 1511 | 1410 | pass |
| agree:pipeline+recorded:/results/opus-5.5-2026-12-12.jsonl | footnotes | 60 | 73 | 0 | 0 | 0.1111 | 270 | 313 | pass |
| agree:pipeline+oracle | standard | 360 | 1020 | 0 | 0 | 0.2588 | 1511 | 1411 | pass |
| agree:pipeline+oracle | footnotes | 60 | 73 | 0 | 0 | 0.1111 | 270 | 314 | pass |
