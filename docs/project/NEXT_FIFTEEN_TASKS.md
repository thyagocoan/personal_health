# Approved synthetic workspace increment

The owner approved TASK-019 through TASK-033 after the plan review. Existing
TASK-009 through TASK-018 are integrated through protected main in [PR #13](https://github.com/thyagocoan/personal_health/pull/13).
The new task PRs go through hosted verification and owner review.

| Task | Owner | Dependencies | Acceptance |
|---|---|---|---|
| TASK-019 | Lead | Previous increment | Revisioned encrypted synthetic records, legacy migration, backup, restore and tombstones |
| TASK-020 | Lead | 019 | Persistent dated diary with catalog and recipe attribution |
| TASK-021 | Lead | 019, 020 | Persistent hydration, reviewed drafts and favorites |
| TASK-022 | Backend, Lead | 019 | Synthetic document import and source-linked lab review |
| TASK-023 | Lead | 019, wearable imports | Persistent workout corrections and original provenance |
| TASK-024 | Database, Lead | 019 | Synthetic rehab diary and revision-bound plan review |
| TASK-025 | Lead | 020–024 | Coverage-aware, source-linked daily and weekly dashboard |
| TASK-026 | Architect | Public registry | Curated evidence metadata and reproducible benchmark audit |
| TASK-027 | Architect | 026 | Dated Melbourne records-request guide based on official sources |
| TASK-028 | Backend, Lead | 019, 027 | Bounded synthetic DICOM import, review, and scoped export |
| TASK-029 | Lead | 022, 028 | Selected FHIR profile, structured lineage and round-trip checks |
| TASK-030 | Database, Lead | 020, 026 | Synthetic meal plan constraints, budget and separate supplement review |
| TASK-031 | Lead | 025, 029 | Selected verified clinician handoff and cross-module lifecycle tests |
| TASK-032 | Architect, Lead | 026, checkpoint access | Pinned local E4B run against fallback, with latency and peak memory |
| TASK-033 | Lead, independent reviewers | Integrated candidate | Traceability, release scope, security, QA and rollback evidence |

Use synthetic records and fixtures. Public research is limited to rights-reviewed
metadata and approved reusable text. Live model execution also requires existing
operator-approved checkpoint access and a configured local runtime.
