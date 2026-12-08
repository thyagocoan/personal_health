# Documentation, engineering and test standards

## Documentation conventions

Write UTF-8 Markdown, version diagrams in Mermaid and reference the master handoff by heading and anchor or line number when headings repeat. Each artifact identifies status, accountable role, governing requirements, review date and supporting evidence. Keep stable requirement, backlog, risk, evidence and ADR IDs. Update trace links with the same PR as a scope, gate or contract change. Preserve source documents and prior revisions. Publish only permitted references, original writing and synthetic examples in the project repository. Keep protected calibration/session files and clinical review records local.

| Document | Required sections |
|---|---|
| ADR | ID, status, context, decision, alternatives, consequences, rollback, acceptance |
| High-level design | Scope, system boundaries, component and data flows, threat references, constraints and open decisions |
| Low-level design / API | Contract, schemas and units, versioning, validation, failure and concurrency behavior, migration/rollback and tests |
| Test / calibration report | Requirement, protocol, environment and revisions, sample/fixture IDs, thresholds, measurements, uncertainty, failures, conclusion and reviewer |
| Research evidence summary | Search question and reproducible query, eligibility, extraction, appraisal, claim links, limits and rights |
| Clinical review note | Consent scope, source/revision, reviewer role, review date/context, findings and follow-up. Keep this protected. |
| Runbook | Trigger, prerequisites, safe steps, verification, recovery/rollback and escalation |
| Risk entry | Threat or failure, impact, likelihood, control owner, mitigation, evidence and decision date |

## Delivery

After approval, establish small reviewed commits/PRs, protected main with required checks when hosting exists, and documented local commands. Private/synthetic provenance gate precedes any push. Candidate layout uses apps/web and apps/ios, services/api, services/worker and services/inference, packages/domain, analytics, device_protocol, wearables, nutrition and relevant domain packages, firmware, hardware, docs and tests. Add Compose, optional GPU profile, placeholder-only .env.example and ignore patterns for recordings, PHI, genomes, DICOM, secrets, keys, caches, models, backups and exports with the code that needs them. Keep data directories outside the checkout by default.

Use typed Python with Ruff, formatter, mypy and pytest, and TypeScript with ESLint, Prettier, Vitest and Playwright. Use ESP-IDF test fixtures and version the firmware and on-wire protocol independently. Lock dependencies and pin images, reference datasets and model revisions with checksums. Review licenses, scan secrets, dependencies and images, generate SBOMs and sign release artifacts. GitHub Actions use synthetic data only. Keep structured operational logs payload-free. Version schema and API contracts, test upgrade from prior fixtures, and use backward-compatible migrations or a proven restore/rollback before irreversible changes.

## Acceptance strategy

| Layer | Planned evidence |
|---|---|
| Units and analytics | Golden and property tests for deterministic conversion, comparators, race/replay, timezones, DST, unknowns, denominators and repeatable aggregation. |
| Ingestion | Format, malformed archive and parser fuzz cases, bounded resource use, idempotent and interrupted imports, versioned mapping and schema contracts. |
| Domain workflows | DICOM calibration and redaction fixtures, source-linked pathology verification, genomics coordinate/allele handling, nutrition recipe yields and portion conversions, wearable overlap and midnight sleep. |
| Security | Service authorization, consent revocation, namespace isolation, egress denial, protected route/sample exclusion, safe parsing, payload-free logs, export/delete and restored-copy checks. |
| Device | Simulator first, packet and clock fault tests, then hardware-in-loop/reference results with distinct labels and accepted uncertainty. |
| AI and retrieval | Held-out ranked retrieval and factuality cases, failure to abstain, contradictions, malformed tool calls, injection, privacy, memory and latency. Treat severe ungrounded clinical output, unauthorized access and private leakage as release blockers. |
| Release | End-to-end synthetic import, replay, inspection, export, deletion and restore. Capture test IDs, execution environment, results and residual risks alongside approval. |
