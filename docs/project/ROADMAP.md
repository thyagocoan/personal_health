# Roadmap
**Status** G1 approved for the synthetic increment. Targets are gate-based.

| Milestone | Outcome | Dependencies | Target | Status |
|---|---|---|---|---|
| M0 | Discovery, recovered specification and confirmed working base | TASK-001, TASK-002 | Before G1 | Complete |
| M1 | First-slice contracts, threat model and rollback approved | M0, TASK-003 | G1 | Owner approved |
| M2 | Local synthetic import, replay, export, deletion and restore | G1, TASK-004 through TASK-006 | After G1 | Complete |
| M3 | Independent verification and release readiness | M2, TASK-007 | G2 then G3 | Released as [v0.1.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.1.0). |
| W1 | Synthetic Apple Health XML/ZIP and FIT import | M3, TASK-008 | Approved W1 increment | Released as [v0.2.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.2.0). |
| W1/W3, N1/N2, LAB-01 | Remaining synthetic import formats, daily timeline, session nutrition and labs | W1, TASK-009 through TASK-015 | G2 then G3 | Merged through PR #13 |
| EVID-01, RAG-01, AI-01 | Public synthetic registry, local retrieval benchmark and evaluator | TASK-016 through TASK-018 | G2 then G3 for tooling | Merged through PR #13 |
| DATA-01 | Encrypted workspace revisions and mixed recovery | TASK-019 | G2 then G3 | Merged through PR #14 |
| Synthetic owner workspace | Durable review workflows, dashboard, and selected clinical exchange | TASK-020 through TASK-033 | G2 then G3 | Candidate review. Live E4B remains gated. |

Later health work retains the [domain roadmap and work packages](../planning/backlog.md). Hardware acquisition and bench validation can run independently after their own approvals. Clinical data, wearable connectors, external egress and research models have separate activation gates.
