# High-level design

**Status** Approved at G1. Covers the first synthetic insole increment.

The [charter](../project/PROJECT_CHARTER.md), [domain architecture](../planning/architecture.md), [ADRs](../adr/README.md) and [v1.2 handoff](../../PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md) govern the design. The first increment supports one local owner validating capture provenance, sensor gaps and the data lifecycle.

```mermaid
flowchart LR
    F[Synthetic fixture] --> B[Local browser]
    B --> W[Authenticated loopback web entry]
    W --> A[FastAPI]
    A --> P[(PostgreSQL manifests)]
    A --> O[(Encrypted originals)]
    A --> D[(Protected deletion ledger)]
    P --> R[Isolated restore]
    O --> R
    D --> R
```

The Next.js dashboard uses a same-origin API gateway. FastAPI validates and serves session operations. PostgreSQL holds authoritative manifests and derived metadata. An encrypted local volume holds immutable originals during active retention. PostgreSQL and the API have no published ports and use internal networks. A dedicated web bridge serves only the loopback port. Its bootstrap disables default routes, admits reply traffic on the ingress interface and drops privileges before loading the application. A separately protected deletion ledger and head survive restoration of an older application snapshot.

Use the proposed [local privacy](../adr/002-local-first-privacy.md), [storage authority](../adr/004-storage-authority.md) and [backup and deletion](../adr/010-backup-deletion.md) decisions. A fixture-only replay is useful for parallel UI work, while the delivered slice requires durable import and recovery. Hardware streaming, Qdrant, model inference, online connectors and real records remain behind their own gates. The [LLD](LLD.md) defines the initial workloads and verification criteria.
