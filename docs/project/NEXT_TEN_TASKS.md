# Next ten software tasks

Base release [v0.2.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.2.0). The owner approved implementation and PR publication in this order. Each PR remains open for review. A dependent PR targets its preceding task branch so that its diff stays focused.

| Task | Scope | Acceptance evidence |
|---|---|---|
| TASK-009 | Synthetic TCX | Authenticated fixture import, workout/lap/trackpoint provenance, replay and recovery |
| TASK-010 | Synthetic GPX | Route coordinates, segments and available timestamps/elevation, including undated points |
| TASK-011 | Scoped synthetic CSV | Explicit columns, units, date offsets, validation and reuse of the wearable import lifecycle |
| TASK-012 | Training timeline (W3) | Local-day boundaries, DST, source ordering for overlapping workouts and visible gaps |
| TASK-013 | Manual nutrition diary (N1) | Explicit portions and recipe yield, reproducible totals, catalog provenance and missing values |
| TASK-014 | Food capture and hydration (N2) | Barcode and synthetic photo/voice draft review, explicit confirmation and normalized fluid volumes |
| TASK-015 | Synthetic lab results (LAB-01) | Stable report/observation identifiers, verified observations before trend display, original units and flags |
| TASK-016 | Evidence register (EVID-01) | Versioned source identities, rights records, applicability and a reproducible public benchmark set |
| TASK-017 | Public evidence search (RAG-01) | Reproducible sparse, dense, combined and reranked retrieval comparisons with citation checks |
| TASK-018 | MedGemma 2 E4B evaluation (AI-01) | Terms and access preflight, baseline, model-adapter metrics and explicit abstention/citation checks |

Use supplied synthetic data in development, tests and demos. Real records, live wearable connections, private indexes, cloud deployment and gated model access require their own decisions. A model result is reported only from an observed runtime execution.
