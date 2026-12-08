# Risk register
| ID | Risk / evidence | Likelihood | Impact | Severity | Mitigation | Owner | State / decision |
|---|---|---|---|---|---|---|---|
| R-001 | Concurrent edits may conflict in a shared workspace | Medium | High | High | Assign disjoint paths or worktrees; integrate sequentially | Lead | Open |
| R-002 | Role prompts do not enforce permission boundaries | Medium | High | High | Separate permission-scoped sessions and external controls | Lead | Open |
| R-003 | Stack-specific checks not configured in generic scaffold | High | High | High | Configure and verify CI before release | DevOps | Open |
| R-004 | Missing original handoff broke requirements references | Low | High | High | Restore only a verified byte-for-byte copy and check links | Lead | Resolved. Restored file matches recorded SHA-256. |
| R-005 | Current workspace has no Git base. Sibling checkout could be a separate project. | High | High | High | Confirm target and base revision or approved fresh local repository before assigning write scopes | Lead and owner | Open. Blocks G1 implementation handoff. |
| R-006 | Generic project records may diverge from domain requirements | Medium | Medium | Medium | Project records own live status and approvals. Link existing requirement/work/risk IDs and keep one writer on shared records. | Lead and PM | Open |
| R-007 | Private files or secrets could be staged when establishing the base | Medium | High | High | Keep records and keys outside checkout, add scoped ignore protections when authorized, verify staged paths and content before first commit | DevOps and security | Open |

The [domain risk register](../planning/risk-register.md) remains authoritative for health and hardware risks. TASK-005 and TASK-006 verify the controls for R01, R06 and R07. Hardware risks remain gated separately.
