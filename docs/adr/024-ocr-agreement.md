# ADR-024 · Scanned-report values saved only when OCR and the AI reading agree

**Status** Accepted, revision 3: owner approved at G1 on 12 December 2026, as relayed by the Engineering Lead: proceed, with the recommended answers. Proposed on 12 December 2026.
- The lead accepted design decisions L1–L7 on 12 December 2026.
- Health-safety review OCR-AGREE-03 signed the design with changes; revision 2 applies them.
- Security review OCR-AGREE-02 accepted RC19 with conditions C1–C5 and raised findings H1, M2–M4 and L1–L4. The lead accepted them all, and revision 3 applies them.
- Owner decision O1, the paid live vision run on synthetic scans: **done** on 12-13 Dec 2026. The owner approved it in their own words ("you can proceed with the paid IA tests"). The lead ran it with the existing OpenRouter key, copied into a temporary key file that was never printed and was deleted afterwards, under the recorder's $42 cap. Result: gate **PASS**. Standard: 360 scans, 1,020 accepted, 0 wrong values, 0 wrong in any field. Footnotes: 60 scans, 73 accepted, 0 wrong values. The recorded readings scored the same as the truth oracle. Cost: $23.16. The result file (SHA-256 29a0c6c9...3418) and the score are archived in `tests/fixtures/ocr_synthetic/transcriptions/`. Known issue: the first render ran with OCR off in container mode (TASK-047), so it was scored offline with `PHI_RUNTIME=` and `PHI_OCR_ENGINE=tesseract`.

Design detail: [OCR agreement](../architecture/OCR_AGREEMENT.md). Base revision `1e09e0e` on `local/dashboard-overview`, plus the CONT-11/12 tree.

## Context

In the containers, scanned lab PDFs are read by Tesseract, because Windows OCR is not available there. The owner chose Tesseract plus the AI check for them.

CONT-12 measured Tesseract on 360 synthetic scans. It gave 155 wrong-value candidates against 1 for Windows OCR, mostly from a dropped decimal separator (`5,5` → `55`), even on clean scans. The CONTAINER_PLATFORM §8 gate failed, and the lead set `PHI_OCR_ENGINE=none`.

What the code shows:
- The ADR-014 value rule treats `5,500` and `5500` as agreeing, and `4.500` and `4,500` too.
- Without `PHI_OCR_ENGINE` set, the code default in container mode is `tesseract`.
- The cross-check compares only value and unit. The model is not asked for the printed flag.
- In container mode, ADR-014 agreed rows already skip the owner's check (C4).
- The same `ocr` service renders the AI's page images and runs Tesseract, so a compromise of it could shape both readings (RC19).

## Decision

1. **Tesseract never offers a value.**
   - Its rows are shown as tests and pages to enter by hand, with no value, and are never pre-filled.
   - The review route refuses to approve them (409).
2. **One strict value rule for every cross-check (M3), text-layer documents included.** The value is compared as follows:
   - No general NFKC. The extractor's `_prepare` runs first, then an explicit full-width map, and matching is ASCII-only (H1). A footnote marker never becomes a digit.
   - Whitespace inside a number is a disagreement.
   - The comparator and sign must match (L2).
   - The decimal comma and point may differ only where the mark cannot be a thousands mark.
   - The number style is taken from both readings and used only when they agree (M2).
   - A non-number containing digits must match exactly (L2).
   - Under the comma/point allowance, the saved string is the local candidate's string (L4, amended 13 Dec 2026). Both readings give the same number, because a single mark followed by a digit count other than 3 has only one reading. Saving the model's mark would break the draft-to-result identity that both stores key on the value string, and the owner could then approve the same result twice. `ocr_agreement.saved_value` exists but is not wired in (OCR-AGREE-12 L-B).
3. **Full agreement for OCR-read documents** (rule `scan-strict`, optionally also for text layers that are drawn invisibly). A row is saved, labelled machine-checked, only when the ADR-014 vision reading and the local OCR reading match on all of:
   - the same catalogue test on the same page, one row each;
   - the value;
   - the unit (existing folding);
   - the printed range;
   - the printed flag;
   - the collection date.
   
   Nothing is inferred. A one-sided range or flag is a disagreement. An unusable flag never agrees (L1). Re-judging uses the stored rule (L3).
4. **Everything else goes to manual entry.** Disagreements and one-sided local rows are typed by the owner from the report. AI-only rows stay ADR-014 drafts.
5. **One new transcribed field.** The transcription asks for `flag_as_printed`: a printed high or low marker, copied exactly. The prompt tells the model not to work out a flag from the value and the range (wording signed off by health-safety). Outcomes `range_mismatch` and `flag_mismatch` are added.
6. **Single-use render service (C1).** The AI's page images come from a new `ocr-render` service, not from `ocr`. It uses the same image, has its own internal network with the dashboard only, and runs `--limit-max-requests 1` with `restart: unless-stopped`. Its health is a process check. It is reached through `PHI_OCR_RENDER_URL`, and the client polls for readiness for about 10 s. In container mode, Tesseract is used only when `PHI_OCR_RENDER_URL` is set.
7. **`ocr` bounded and tested (C2, C3).**
   - A Compose policy test asserts `--limit-max-requests`, `init: true`, `restart: unless-stopped` and the healthcheck interval.
   - A rehearsal shows that a `setsid` sleeper is gone after the restart, both for `ocr` and for `ocr-render`.
8. **Forensics (C5).** Saved values stay listable by `lab_result.agreement = 'scan-strict'`. The egress log records the SHA-256 of each page image sent.
9. **Migration `0014`.** It records the rule, both readings' range and flag, the agreement marker and the page hashes.
10. **Pages read.** The dashboard keeps the OCR page counts and shows the page notices of the design's section 8.
11. **Switch.**
    - The container default becomes `none`.
    - Agreement mode is on only with `PHI_OCR_ENGINE=tesseract`, `PHI_OCR_RENDER_URL` and the AI check set up.
    - It is switched on for real data only after C1–C3 are in place and the synthetic gate passes. The gate is:
      - on 360 scans, ≤ 1 wrong value accepted and ≤ 1 wrong in any compared field;
      - on a new footnote variant, 0 wrong values accepted.

What leaves the PC is unchanged from ADR-014: the same page images, consent, egress record and provider policy. No OCR text is sent; the page hashes stay local. Estimated cost is about $0.05 a page ($0.10 at the highest listed price), and the existing per-send bounds stay unchanged.

## Amends

| Record | Change |
|---|---|
| [ADR-014](014-hosted-lab-crosscheck.md) | One stricter value rule for every cross-check. Range and flag are also compared for OCR-read documents. Adds the `flag_as_printed` field and page hashes in the egress record. What leaves the PC and the consent are unchanged |
| [ADR-021](021-container-platform.md) | Tesseract output is used only as an agreement vote. Container default `none`. The §8 gate is redefined on accepted values. New service `ocr-render` and network `ocr-render-net` (about 256 MB). `ocr` gets a tested `--limit-max-requests`. CONTAINER_PLATFORM §8.1, §13 and §17 are corrected for C4 |
| [ADR-012](012-local-personal-records.md) | No new relaxation beyond ADR-014's: agreed values only, under a stricter rule |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Additive migration `0014_ocr_agreement.sql` |

## Alternatives

- Offer Tesseract candidates for review with a warning. Rejected: 155 plausible wrong values would be pre-filled.
- Two local Tesseract passes must agree. Rejected as the main design, because the errors are correlated. It could later be a local pre-filter.
- Send the Tesseract text to the model to confirm. Rejected: anchoring, and more egress.
- Render in `ocr` with only `--limit-max-requests` and labels. Rejected by the security review: one compromise could still shape both readings.
- Manual entry only. Kept as the off state and the rollback.

## Consequences

- Agreed values are saved without the owner checking them. Their safety rests on the two readings failing independently, which the gate measures on synthetic scans only.
- `ocr-render` restarts after every render, and Docker's restart behaviour has to be measured (C3). A slow restart makes the check fail without sending anything.
- While Tesseract misses printed flags, every flagged row is typed by hand. That is safe, but recall is lower. The stricter value rule also sends a few text-layer rows to the owner.
- The gate needs one live run on 420 synthetic scans: about $21, $42 at the upper price. It runs on a separate key capped at $40 at OpenRouter, read from a key file and never from `.env`, and only images in the render manifest can be sent (M4, O1).

## Rollback

- Set `PHI_OCR_ENGINE=none`, or remove `PHI_OCR_RENDER_URL` in container mode. Stored Tesseract rows stay by-hand, because the rule follows the stored review.
- Values saved under the rule are listed by `agreement = 'scan-strict'` and remain removable.
- Before running older code, delete the `scan-strict` cross-check records.

## Acceptance

- Unit tests cover every rule example in the design, with no network, including H1, M2, L1, L2 and L4.
- A canary test shows no OCR text in any outbound body.
- Review routes refuse by-hand rows, and re-judging uses the stored rule.
- Both stores save only `agree` rows under `scan-strict`, and record page hashes before each send.
- Render calls go only to `ocr-render`.
- The C2 policy test passes, and the C3 rehearsal evidence is in STATUS.md.
- `ocr_eval` scores the `oracle` reader at 0 wrong accepted and the `echo` reader at Tesseract's own count.
- The recorder refuses images outside the render manifest.
- The recorded vision run passes the gate on the 360 scans and on the footnote set.
- The owner-facing text matches the signed-off wording in the design's section 6 and section 8, verbatim.
- The security re-review (OCR-AGREE-12) confirms C1–C5 as built.
- A live check on one owner-chosen document before relying on it (ADR-014 rule).
