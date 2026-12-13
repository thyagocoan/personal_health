# Project charter
**Status** Owner approved the synthetic slice at G1 on 8 December 2026.

| Item | Value |
|---|---|
| Project name | Personal Health Intelligence Platform |
| Owner | Human project owner. Engineering Lead coordinates delivery and records evidence. |
| Objective / user problem | Inspect personal health and training evidence locally, beginning with reproducible insole research and a source-linked synthetic session. |
| Target users | Single owner on a local workstation. Reviewed exports may later support clinician conversations. |
| Success measures | An accepted synthetic session imports once across duplicate attempts, replays gaps explicitly, exports a scoped summary and passes a restore drill without reviving deleted data. |
| In scope | Insole research, clinical document handling, rehab and orthotics, wearables, nutrition, genomics and scientific evidence. The first build covers only the synthetic session workflow in the LLD. |
| Scope limits | Research and education only. Clinical diagnosis, prescriptions and autonomous treatment are outside scope. Real-data imports, external data transfers and purchases require separate owner approval. |
| Technology / environments | Proposed local Next.js and FastAPI stack, authoritative PostgreSQL and encrypted local object storage. Qdrant and model evaluation are later work packages. |
| Data classification / obligations | Synthetic fixtures for development and CI. Health, identity, genomic and location data require protected storage and separate import/egress approval. |
| Budget / constraints | No spending or infrastructure authorized. Stage A has separate design and delivered-price review. Git checkout and local storage configuration require confirmation. |
| Approval reference | The owner approved the LLD and asked to create a new local repository. G1 applies to the synthetic slice. G2 and G3 are pending. |

## Requirements
The recovered [v1.2 handoff](../../PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md) supplies product requirements. [CLAUDE.md](../../CLAUDE.md) governs execution; the earlier Codex framework is [archived](../archive/codex/README.md). Preserve the existing IDs in the [requirements matrix](../planning/requirements.md), [work packages](../planning/backlog.md) and [ADRs](../adr/README.md). This directory tracks live tasks, approvals and status.
