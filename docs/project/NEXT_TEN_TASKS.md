# Next ten software tasks

Base release [v0.2.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.2.0). The owner approved implementation and PR publication in this order. Each PR remains open for review. A dependent PR targets its preceding task branch so that its diff stays focused.

| Task | Scope and requirement | Implementation | Depends on | Acceptance evidence |
|---|---|---|---|---|
| TASK-009 | Synthetic TCX, REQ-18 | Backend, Lead | TASK-008 | Authenticated fixture import, workout/lap/trackpoint provenance, replay and recovery |
| TASK-010 | Synthetic GPX, REQ-18 | Backend, Lead | TASK-009 | Route coordinates, segments and available timestamps/elevation, including undated points |
| TASK-011 | Scoped synthetic CSV, REQ-18 | Backend, Lead | TASK-010 | Explicit columns, units, date offsets, validation and reuse of the wearable import lifecycle |
| TASK-012 | Training timeline (W3), REQ-20 | Frontend, Lead | TASK-009 through TASK-011 | Local-day boundaries, DST, source ordering for overlaps, bounded reads and visible gaps |
| TASK-013 | Manual nutrition diary (N1), REQ-21 | Database, Frontend, Lead | Synthetic catalog and local owner workspace | Portions and recipe yield, reproducible totals, catalog provenance and missing values |
| TASK-014 | Food capture and hydration (N2), REQ-22 | Database, Frontend, Lead | TASK-013 | Barcode and synthetic photo/voice draft review, explicit confirmation and normalized fluid volumes |
| TASK-015 | Synthetic lab review (LAB-01) | Frontend, Lead | Local owner workspace | Stable identities, verified trends, amendments, original units and flags |
| TASK-016 | Evidence register (EVID-01), REQ-15 | Solution Architect, Lead | Synthetic research scope | Versioned sources, rights, applicability and a reproducible public benchmark set |
| TASK-017 | Public evidence search (RAG-01), REQ-15 | Solution Architect, Lead | TASK-016 | Sparse, dense, fusion and reranking comparisons with citation checks and a live Qdrant run |
| TASK-018 | MedGemma 2 E4B evaluator (AI-01), REQ-16 | Solution Architect, Lead | TASK-016, TASK-017 | Terms and access preflight, baseline, model adapter and abstention/citation checks. Live inference requires checkpoint access and a local runtime. |

G1 authorized the synthetic implementation and PR publication. QA, security, and
code review independently reviewed the stack for G2, with follow-up findings fixed and
covered by regression tests. G3 remains the owner's decision after hosted checks.

Use supplied synthetic data in development, tests and demos. Real records, live wearable connections, private indexes, cloud deployment and gated model access require their own decisions. A model result is reported only from an observed runtime execution.
