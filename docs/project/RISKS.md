# Risk register
| ID | Risk / evidence | Likelihood | Impact | Severity | Mitigation | Owner | State / decision |
|---|---|---|---|---|---|---|---|
| R-001 | Concurrent edits may conflict in a shared workspace | Medium | High | High | Assign disjoint paths or worktrees; integrate sequentially | Lead | Open |
| R-002 | Role prompts do not enforce permission boundaries | Medium | High | High | Separate permission-scoped sessions and external controls | Lead | Open |
| R-003 | Hosted stack-specific checks might diverge from local verification | Medium | High | High | Require hosted checks before merge and release. | DevOps | Controlled for v0.1.0 by [successful hosted verification](https://github.com/thyagocoan/personal_health/actions/runs/48022979761). |
| R-004 | Missing original handoff broke requirements references | Low | High | High | Restore only a verified byte-for-byte copy and check links | Lead | Resolved. Restored file matches recorded SHA-256. |
| R-005 | Workspace initially lacked Git metadata and a sibling checkout existed | High | High | High | Confirm target and base revision before assigning write scopes | Lead and owner | Resolved. Owner selected a new local repository, baseline `72bceb2`. |
| R-006 | Generic project records may diverge from domain requirements | Medium | Medium | Medium | Project records own live status and approvals. Link existing requirement/work/risk IDs and keep one writer on shared records. | Lead and PM | Open |
| R-007 | Private files or secrets could be staged when establishing the base | Medium | High | High | Keep records and keys outside checkout, add scoped ignore protections when authorized, verify staged paths and content before first commit | DevOps and security | Open |
| R-008 | Accumulated wearable manifests can make one timeline request exceed memory limits | Medium | High | High | Bound both manifest count and aggregate serialized bytes before decoding; test over-budget rejection | Lead and security | Mitigated in TASK-012 pending owner review |
| R-009 | Synthetic retrieval or fallback results may be used as evidence of local MedGemma capability | Medium | Medium | Medium | Record live search, baseline and model outcomes separately. Record runtime, revision, latency and peak memory for a live model run. | Research and owner | Live model evaluation pending |
| R-010 | Older runtimes and backups cannot interpret the mixed workspace lifecycle | Medium | High | High | Mark upgraded stores, retain v1 and v2 decoding, and require the current ledger and runtime for mixed restore | Lead and security | Controlled in synthetic recovery tests |
| R-011 | Clinical exchange can select stale or conflicting lab revisions | Medium | High | High | Resolve exact revisions and amendment inventory under one lock, reject conflicting sources, verify selection and recovery | Lead and QA | Controlled in synthetic tests. Recipient profile validation remains open. |

The [domain risk register](../planning/risk-register.md) remains authoritative for health and hardware risks. TASK-005 and TASK-006 verify the controls for R01, R06 and R07. Hardware risks remain gated separately.
