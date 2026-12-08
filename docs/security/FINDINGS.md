# Security findings

Read-only discovery reviewed the scaffold and proposed health controls. The workspace had no Git revision. Runtime tests, penetrations, external scans and real-data access were outside scope.

| ID | Severity | Confidence and evidence | Impact | Remediation / retest | State |
|---|---|---|---|---|---|
| DISC-SEC-01 | High | Confirmed. The [workflow](../../.github/workflows/framework-validation.yml) checks framework structure only. | No integrated product security evidence. | Add approved stack and security checks in TASK-004. Retest at TASK-007 on integrated revision. | Open |
| DISC-SEC-02 | High | Confirmed. Health access, egress and recovery controls are [proposed](../planning/risk-register.md). | Runtime behavior remains unverified. | Implement boundary and recovery controls in TASK-005 and TASK-006. Verify at G2. | Open |
