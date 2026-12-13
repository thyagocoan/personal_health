# Synthetic workspace release candidate

The candidate builds on protected main and the encrypted record foundation in
[PR #14](https://github.com/thyagocoan/personal_health/pull/14). The remaining
PRs are stacked so each diff can be reviewed against its immediate dependency.
The [task plan](NEXT_FIFTEEN_TASKS.md) records scope, owners and acceptance.

## Traceability

| Requirement | Candidate evidence |
|---|---|
| REQ-03, REQ-04 | Record revisions and tombstones, encrypted mixed backups, stale-ledger refusal, and selected exchange after restore |
| REQ-08, REQ-09 | Bounded DICOM and static synthetic pathology PDF, reported metadata, and review-bound source anchors |
| REQ-10 | Rehabilitation diary, consent fixture, and plan-bound simulated review |
| REQ-15 | Rights-reviewed evidence metadata and a rebuilt two-source citation benchmark |
| REQ-16 | Local E4B access and runtime preflight with an executed deterministic baseline. Live inference is blocked pending access and runtime. |
| REQ-17 | FHIR R4 subset round-trip, exact saved-revision selection, required provenance, and no original binaries in the export |
| REQ-20 through REQ-24 | Persisted training annotations, nutrition and supplement records, bounded dashboard coverage, and scoped clinician handoff |

## Verification and rollback

Use the candidate head's required GitHub checks and the local test evidence on
its PR. `uv run --locked pytest -q -p no:cacheprovider` runs unit checks.
`uv run --locked python -B scripts/verify_slice.py --browser` starts isolated
Compose projects and exercises the owner workflows, scoped export and encrypted
restore across deletions. The verifier uses synthetic fixtures and temporary keys.
It does not certify performance, native deployment, clinical applicability or
recipient FHIR interoperability.

Before upgrading an existing local setup, retain a compatible pre-upgrade backup
and the canonical ledger and head. For a recovery drill, restore only into an
empty isolated target using the current runtime. Verify retained sources, active
revisions, and excluded tombstones before cutover. Preserve the original store
until the target passes. [Recovery runbook](../security/RECOVERY.md)

G3 requires owner approval for this candidate. The model evaluation and any use
of real records need their own authorization and evidence. [Model readiness](../architecture/MEDGEMMA_RUN_READINESS.md)
