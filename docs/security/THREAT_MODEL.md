# Threat model

**Status** First-slice design. Controls await implementation and independent verification.

The synthetic slice holds fixture originals, protected session metadata, owner credentials, exports, backups and a deletion ledger. Trust boundaries include browser to API, file to parser, service to store and snapshot to restore environment. The [domain risk register](../planning/risk-register.md) covers later health data, hardware, connectors, models and genomic modules. The [LLD](../architecture/LLD.md) describes the session lifecycle.

| ID | Boundary | Threat | Likelihood / impact | Mitigation and acceptance | Owner |
|---|---|---|---|---|---|
| TS-01 | Browser / API | Unauthorized read, export or mutation | Medium / High | Authenticated loopback, server-side object scope and CSRF protection. Negative authorization and cross-origin cases fail. | Backend, security |
| TS-02 | Parser / store | Resource exhaustion, partial visibility or orphaned bytes | Medium / High | Bound byte/record/time use, use private staging and manifest commit gates, and test malformed input and concurrent retries. | Backend, database |
| TS-03 | Runtime / CI | Network or log disclosure and accidental staging | Medium / High | Deny WAN egress, minimize service permissions, keep protected data outside Git and review first staged content. Verify bind/egress behavior and absence of synthetic canaries from logs. | DevOps, security |
| TS-04 | Backups / ledger | Lost data or revival of deleted records | Medium / High | Encrypt copies, protect the authoritative ledger outside rollback and check freshness before cutover. Verify retained checksum, deleted-record absence, concurrent import/delete ordering, and missing/stale-ledger failure. | Database, security |

G2 requires independent verification and disposition of blocking findings. A separate approval for real health data requires verified encryption and recovery, plus owner decisions on retention and acceptable recovery objectives.
