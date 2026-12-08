# Proposed architecture

## Runtime and trust boundaries

```mermaid
flowchart LR
    DEVICE[Insole pair] --> GW[Local capture gateway]
    FILES[User-selected files] --> IMPORT[Bounded local import worker]
    GW --> API[FastAPI modular application]
    UI[Next.js dashboard] --> API
    IMPORT --> API
    API --> PG[(Authoritative PostgreSQL)]
    API --> OBJECTS[(Encrypted original files and manifests)]
    API --> VAULT[(Separately keyed genomic vault)]
    PUBLIC[Approved public references] --> LIB[Versioned source registry]
    LIB --> PG
    LIB --> PUBLICIDX[(Public literature Qdrant)]
    API --> PUBLICIDX
    API -. approved private text only .-> PRIVATEIDX[(Isolated private Qdrant)]
    API -. read-only verified context .-> MODEL[Local inference disabled by default]
    API --> EXPORT[Owner-reviewed export]
```

Start with one authenticated local application, one PostgreSQL database and a filesystem object abstraction. Implement the domain modules in-process where feasible. Isolate untrusted parsers, inference and genomic work by process and permissions. Compose profiles can add Qdrant, separate workers and inference when needed. Keep PostgreSQL and Qdrant unpublished, bind the app to loopback by default and require TLS and authentication for approved access beyond the host. Evaluate TimescaleDB for aggregated telemetry after profiling plain PostgreSQL. A Redis queue, S3-compatible object service and dedicated observability stack require demonstrated need.

## Authority and contracts

- PostgreSQL holds subject/consent, source and import manifests, sessions/devices/calibration/metrics, observations and amendments, imaging study/series, rehab plans and events, orthotic revisions and experiments, protected genomic metadata, wearable connections and cursors, workouts/sleep, food catalog versions, recipes, meals and fluids, source precedence, evidence passages, model runs and access events. Originals and checksums stay in local encrypted storage. Large variant and telemetry files remain indexed or chunked objects. Separate genomic storage and keys from other health data.
- Use UUIDs, explicit units and uncertainty, status transitions and foreign keys to sources. Record UTC instants with original offsets and timezones where known. Reports use a configurable display zone initially set to Australia/Melbourne for the project, with explicit aggregation boundaries on travel/DST. Keep observed, reported, inferred and clinician-reviewed values distinct. Corrections supersede records while preserving longitudinal audit history until deletion.
- Ingestion stages bounded bytes in quarantine, checks type/hash and validates units, writes the immutable object, and finalizes authoritative metadata before derivatives become queryable. Scope idempotency to subject, source and import identity. Jobs carry identifiers, check prior completion and publish only complete revisions. Retries and orphan sweeps must preserve referenced objects. Restore rebuilds permitted derivatives from manifests after applying deletion records.
- Publish typed, versioned OpenAPI contracts with bounded streams, stable pagination, typed errors, idempotent import, server-side authorization and consent on every object access. Route families include sessions/frames/metrics, documents/labs/verification/imaging, rehab/orthotic designs, genomics consent/imports/QC/variants, knowledge search and research questions, integrations/imports, workouts/samples/sleep, nutrition/catalog/meals/hydration/supplements/plans, daily dashboard, weekly report, audit and export/delete. Use a compatibility-tested FHIR adapter at exchange boundaries.
- Deterministic services own calculations, conversions and exact identifiers. Labs require field-level human verification before trends or model access. Imaging measurement requires valid modality calibration. Research answers use read-only typed services, filtered retrieval and claim validation. The dashboard supports non-AI use, accessible palettes, raw and calibrated playback, clinician review status and visible source links, quality and missing data. On-demand reports carry caveats and verifiable calculations.

## Scope reconciliation

| Overlap in master handoff | Canonical interpretation |
|---|---|
| Original Velostat and hardware allowances versus §§4.1–4.4 | Capacitive research default, gated by single-cell, coupon, segment and full-size validation. Current price evidence tracked separately from legacy estimates. |
| First §8 and second §7 pathology | One import and verification workflow. Corrections, source anchors, exact decimals, comparator semantics and clinician flags retained. |
| First §9, second §§8–9 and final notes | Local deterministic genomic annotation is core. MedGemma 2 E4B is the first medical AI evaluation candidate. MedGemma 1.5 is historical. AlphaGenome and Atlas are optional separately approved research. Merge provider shortlists as leads subject to due diligence. |
| Both §10 retrieval sections | One authoritative evidence registry, Qdrant public-first rebuildable index, logically categorized and physically isolated for any future private use. |
| Both §11 sections and §16 | File-first wearables, native HealthKit feasibility, approved Garmin access feasibility, training analytics and nutrition all feed the daily timeline. Section 16 takes precedence on scope. |
| Earlier M milestones and later P phases plus W/N/X packages | P0–P9 and W1–W3/N1–N3/X1 are the roadmap. Parallel synthetic tracks can start after approval. Hardware progression remains sequential. |
| Earlier layout and later §13 plus §16 | Prefer apps/web, apps/ios, services/api, isolated worker/inference and shared packages. Add directories only when there is work for them. |
