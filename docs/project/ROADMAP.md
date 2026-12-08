# Roadmap
**Status** G1 approved for the synthetic increment. Targets are gate-based.

| Milestone | Outcome | Dependencies | Target | Status |
|---|---|---|---|---|
| M0 | Discovery, recovered specification and confirmed working base | TASK-001, TASK-002 | Before G1 | Complete |
| M1 | First-slice contracts, threat model and rollback approved | M0, TASK-003 | G1 | Owner approved |
| M2 | Local synthetic import, replay, export, deletion and restore | G1, TASK-004 through TASK-006 | After G1 | Complete |
| M3 | Independent verification and release readiness | M2, TASK-007 | G2 then G3 | Released as [v0.1.0](https://github.com/thyagocoan/personal_health/releases/tag/v0.1.0). |
| W1 | Synthetic Apple Health XML/ZIP and FIT import | M3, TASK-008 | Approved W1 increment | Local verification complete. [Delivery report](WEARABLE_IMPORTS_DELIVERY.md) |

Later health work retains the [domain roadmap and work packages](../planning/backlog.md). Hardware acquisition and bench validation can run independently after their own approvals. Clinical data, wearable connectors, external egress and research models have separate activation gates.
