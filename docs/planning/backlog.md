# Prioritized implementation backlog

Estimates are rough person-days of effort, excluding lead times, clinical review, procurement and approvals. Roles identify proposed accountability, not staffing commitments. Risks reference the [register](risk-register.md). Start only after plan approval except remaining source and price verification. Dependencies indicate execution gates. The [traceability matrix](requirements.md) links requirements to tickets.

| Order | Gate | ID | Work and acceptance | Depends on | Proposed owner · effort | Risk |
|---|---|---|---|---|---|---|
| P0 | P0 | P0-01 | Approve baseline and initial slice, record host and unresolved decisions. [Planning package](README.md) ready for review. | — | Owner/Engineering · 1–2 | R01, R02 |
| P0 | P0 | HW-01 | Verify comparative literature, layout/math and AFE candidates. Review timing and load envelope. | — | Hardware · 2–4 | R03 |
| P0 | P0 | HW-02 | Finalize coupon calibration, independent dynamic reference, tolerances and safety test plan. | HW-01 | Hardware · 1–3 | R03, R04 |
| P0 | P0 | HW-03 | Close exact SKUs, datasheets, instrument availability, GST, delivered cost and expiry. Owner reviews proposed Stage A purchase separately. | HW-01, HW-02 | Hardware/Owner · 1–3 | R02 |
| P0 | P0/P6 | EVID-01 | Verify critical source terms and clinical evidence. Version source registry and benchmark cases with rights and applicability. | — | Research · 3–6 | R11, R13 |
| P1 | P2 | CORE-01 | Initialize reviewed local stack, CI, typed API contracts, dependency pins and clean synthetic checkout. | P0-01 approval | Engineering · 2–4 | R07 |
| P1 | P2 | SEC-01 | Enforce local privacy boundaries and demonstrate synthetic export/delete/restore including backup ledger replay and egress denial. | CORE-01 and agreed data contract for boundary controls. DATA-01 for lifecycle verification. | Engineering/Owner · 4–7 | R01, R06, R07 |
| P1 | P2 | DATA-01 | Implement authoritative schema, object manifests, consent and idempotent ingest with recovery checks. | CORE-01 | Engineering · 3–6 | R06, R08 |
| P1 | P1/P2 | FW-01 | Version protocol and simulator. Verify split frames, CRC, replay, out-of-order data, clock drift and gaps. | P0-01 approval | Firmware · 3–5 | R05 |
| P1 | P2 | UI-01 | Open and replay one synthetic session in the UI, show source, fixed-scale heatmaps, gap/quality and deterministic cadence/contact; export summary. | DATA-01, FW-01, SEC-01 | Engineering · 3–6 | R05, R08 |
| P1 | P1 | HW-04 | Bench single cell, 4×4 coupon and then segment with held-out calibration, dynamic reference and timing. Advance only after recorded passes. | HW-03, separate purchase approval | Hardware · 7–15 | R03, R04 |
| P2 | W1 | W1 | Parse synthetic Apple exports and FIT first, then TCX/GPX and scoped CSV. Verify replay, timezones, device tags and available metrics. | DATA-01, SEC-01 | Engineering · 4–8 | R08, R14 |
| P2 | N1 | N1 | Manual food/recipe diary and verified local catalogs with yield/decimal and unknown tests. | DATA-01, EVID-01 | Engineering/Research · 5–9 | R11, R15 |
| P2 | W3 | W3 | Training and daily timeline with overlap, DST and sleep tests, corrections and summary coverage. | W1, UI-01 | Engineering · 5–9 | R14 |
| P2 | P4 | CLIN-01 | Verify directory and file-request checklist for Melbourne. Track clinic source, fees, DICOM and referral limitations. | EVID-01 | Research/Owner · 2–4 | R12 |
| P2 | P4 | CLIN-02 | Synthetic DICOM and report import/view/export with calibration guards and burned-in review. | DATA-01, SEC-01, CLIN-01 | Imaging Engineering · 5–10 | R07, R12 |
| P2 | P4 | LAB-01 | Verify synthetic pathology fields against report, gate trends, preserve flags and amendments, and test conversion compatibility. | DATA-01, SEC-01, EVID-01 | Engineering/Clinical Reviewer · 5–9 | R08, R12 |
| P2 | P4/P9 | DATA-02 | Validate target FHIR profile and round-trip verified observations, DICOM references and provenance. | DATA-01, LAB-01, CLIN-02 | Engineering · 3–6 | R08 |
| P2 | P5 | REHAB-01 | Deliver symptom/adherence diary and clinician-scoped plan approval using synthetic data. | DATA-01, EVID-01 | Engineering/Clinical Reviewer · 4–7 | R12 |
| P2 | P5 | CAD-01 | Track orthotic CAD revision, artifact and experimental protocol. Require fit review before physical testing. | DATA-01, REHAB-01 | Hardware/Clinical Reviewer · 4–7 | R04 |
| P2 | P6 | RAG-01 | Build public Qdrant evaluation. Compare sparse, dense, fused and reranked runs with labeled evidence and citation spans. | CORE-01, EVID-01 | Engineering/Research · 5–9 | R11 |
| P2 | P6 | AI-01 | Verify E4B access and terms, benchmark local runtime/quantization against deterministic extraction and cited non-AI search. Log pass/fail and abstention. | RAG-01, SEC-01, EVID-01 | Engineering/Clinical Reviewer · 5–10 | R10, R12 |
| P2 | P7 | GEN-01 | Build verified provider/consent guide without ordering. | EVID-01 | Research/Owner · 3–6 | R09 |
| P2 | P7 | GEN-02 | Validate synthetic array/VCF processing in isolated vault with no-call, build and allele checks. | DATA-01, SEC-01 | Engineering · 5–9 | R09 |
| P2 | P7 | GEN-03 | Run available approved local reference annotations with evidence revision, conflicts and QC fixtures. | GEN-02, EVID-01 | Engineering/Research · 4–8 | R09 |
| P2 | P3 | HW-05 | Build intermediate-approved one then two full units after separate procurement. Prove electronics/mechanics, complete BLE frames or wired fallback, timing, reference and uncertainty. | HW-04, FW-01, separate hardware/safety reviews | Hardware · 12–25 | R03–R05 |
| P3 | W2 | W2 | Validate native HealthKit per-type consent/revocation on iOS and authorized Garmin Personal API eligibility, retention and fields before connector commitment. | W1, SEC-01, owner authorization | Mobile/Owner · 5–12 | R14 |
| P3 | N2 | N2 | Local barcode/photo/voice drafts, favorites and hydration. Confirm one by one and test bad recognitions. | N1, SEC-01 | Engineering · 5–10 | R15 |
| P3 | N3 | N3 | Meal plans, allergy constraints, budget, supplement log and reviewed evidence limits. | N1, EVID-01 | Engineering/Dietitian Reviewer · 5–10 | R12, R15 |
| P3 | P9/X1 | X1 | Integrate daily/weekly, clinician export and cited insights with source/coverage and safe non-AI fallback. Test restore and deletion across modules. | UI-01, W3, N1, SEC-01, DATA-02; AI-01 for AI | Engineering/Clinical Reviewer · 6–12 | R06, R08, R12 |
| Optional | P6 | RAG-02 | Validate physically isolated private retrieval and deletion before opt-in. | RAG-01, SEC-01, separate approval | Engineering · 3–6 | R01, R06 |
| Optional | P8 | AI-02 | Evaluate 26B on suitable approved hardware under the same test protocol. | AI-01, resource approval | Engineering · 3–7 | R10 |
| Optional | P8 | GEN-04 | Validate WGS file/storage workflow and optional independently approved research model feasibility. Use permitted references, separate egress approval and owner consent before private DNA work. | GEN-01, GEN-03, SEC-01, resource and permission gates | Engineering/Research · 7–15 | R01, R09, R10 |

The first software milestone passes when one synthetic insole session can be imported twice without duplication, replayed with missing frames visible, exported, deleted and restored under the approved policy. Hardware, public research, wearable files and nutrition can proceed in parallel after their prerequisites. P9 closure requires approved scope completion, including W/N features and relevant clinician review, plus cross-module restore/export and traceability review. Optional features require explicit activation decisions.
