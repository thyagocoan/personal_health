# Backlog
States: Proposed, Ready, In Progress, Blocked, Review, Done. Ready requires approved scope, acceptance criteria and resolved prerequisites; Done requires verification evidence. P0–P3 denote highest to lowest priority.

| ID | Requirement | Task | Priority | Role | Dependencies | Acceptance criteria | State | Evidence |
|---|---|---|---|---|---|---|---|---|
| TASK-001 | REQ-01, REQ-25 | Read-only discovery | P0 | Lead, project_manager, solution_architect, security_engineer | None | Inventory, findings and limits recorded | Done | [Status](STATUS.md) |
| TASK-002 | REQ-01, REQ-25 | Reconcile governing specification and working base | P0 | Lead, project_manager, owner | TASK-001 | Match original handoff hash, restore traceability, record owner-confirmed Git location and revision or authorization to start a new local repository | Done | [Status](STATUS.md) |
| TASK-003 | REQ-02 to REQ-04, REQ-06, REQ-07 | Define first synthetic slice | P0 | solution_architect, database_engineer, security_engineer, qa_engineer | TASK-002 | Reviewed fixture and contracts, security and rollback criteria, scope decision ready for G1 | Done | [LLD](../architecture/LLD.md) and owner approval |
| TASK-004 | REQ-06, REQ-25 | Foundation and simulator · CORE-01, FW-01 | P1 | devops_engineer, backend_engineer | G1 | Reproducible local stack, versioned synthetic fixture, staged secret/data review and synthetic CI configuration | Done | [Delivery report](SYNTHETIC_SLICE_DELIVERY.md) |
| TASK-005 | REQ-02, REQ-03 | Ingestion and boundary controls · DATA-01, SEC-01 boundary | P1 | backend_engineer, database_engineer, security_engineer review | TASK-004 | Failed imports stay invisible. Exact replays converge on one record. Auth, egress, input bounds and logs pass synthetic checks. | Done | [Delivery report](SYNTHETIC_SLICE_DELIVERY.md) |
| TASK-006 | REQ-04, REQ-07 | Replay, export and recovery · UI-01, SEC-01 recovery | P1 | frontend_engineer, backend_engineer, database_engineer | TASK-005 | Gaps and provenance visible. Export scoped. Isolated restore recovers the retained fixture and keeps the deleted fixture absent. | Done | [Delivery report](SYNTHETIC_SLICE_DELIVERY.md) |
| TASK-007 | REQ-25 | Verify integrated revision | P1 | qa_engineer, security_engineer, code_reviewer | TASK-006 | Required local checks pass and blocking defects close. Hosted workflow verified separately if a remote is authorized. | Done locally | [Delivery report](SYNTHETIC_SLICE_DELIVERY.md) |

These IDs coordinate the first increment. The [domain work packages](../planning/backlog.md) retain module sequencing and specialist dependencies.
