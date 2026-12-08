# Low-level design

**Status** TASK-003 draft for G1. Applies only to the synthetic insole increment.

[HLD](HLD.md) · [Requirements REQ-02, REQ-03, REQ-04, REQ-06 and REQ-07](../planning/requirements.md) · [Threat model](../security/THREAT_MODEL.md)

## API contracts

| Operation | Proposed behavior |
|---|---|
| `POST /v1/imports/insole-sessions` | Authenticated upload. Return 201 and session ID on first accepted insertion. Identical bytes under the same owner-scoped capture ID return 200 and the same ID while the capture is live. Same capture ID with different bytes returns 409. A valid re-upload for a tombstoned capture ID returns 409 with `capture_deleted` regardless of digest. Return 413 for excess size and 422 for validation errors. |
| `GET /v1/sessions/{id}` | Return source hash, schema/calibration versions, recording bounds, coverage, gap counts and deterministic metrics. |
| `GET /v1/sessions/{id}/frames?side=left&from=0&limit=100` | Return a bounded range of expected ordinals in order. Mark missing ordinals explicitly and omit their sensor values. |
| `GET /v1/sessions/{id}/export` | Re-authorize access and stream scoped, versioned JSON with provenance, metric units, coverage and calculation limits. Use a generic download name and disable response caching. |
| `DELETE /v1/sessions/{id}` | Hide the session once a durable deletion marker is written. Return 202 during local purge and 204 when a known owned tombstone has completed. Retries converge. Prior exported copies remain outside app control. |

Unauthenticated requests return 401. Reads for missing or out-of-scope sessions return 404. Cookie-backed mutations require same-origin CSRF protection. Errors use stable codes and omit payload, local paths and credentials. Internal credentials remain server-side. A delete blocks new reads and exports immediately after tombstone creation. An already-authorized export can complete.

## Fixture and expected outcomes

Synthetic fixture v1 is bounded JSON with generator/schema version, synthetic marker, capture ID, UTC start, per-side grid, clock and recorded sequence range, declared units and calibration state. Frames have side, ordinal, integer elapsed milliseconds and row-major values. Proposed caps are 8 MiB, 10,000 received frames, a 16×16 grid and 500 replay ordinals per request. Bound declared sequence ranges as well as received frames. Reject duplicate per-side ordinals, nonmonotonic offsets, incompatible dimensions or calibration, invalid units, and non-finite or negative values.

The golden fixture uses a 2×2 grid in row-major order and ordinals 0–4 at offsets 0, 10, 20, 30 and 40 ms. Calibration is synthetic identity in kPa. Use a fixed 0–60 kPa color scale. A cell counts as in contact when its pressure is **at least 20 kPa**. Counts are per observed frame.

| Side / ordinal | Pressure array (kPa) | Expected maximum (kPa) | Expected contact count |
|---|---|---:|---:|
| Left / 0 | [0, 0, 0, 0] | 0 | 0 |
| Left / 1 | [0, 19, 20, 40] | 40 | 2 |
| Left / 2 | Missing | Unavailable | Unavailable |
| Left / 3 | [21, 45, 0, 20] | 45 | 3 |
| Left / 4 | [0, 0, 0, 0] | 0 | 0 |
| Right / 0 | [0, 0, 0, 0] | 0 | 0 |
| Right / 1 | [0, 20, 0, 0] | 20 | 1 |
| Right / 2 | [20, 21, 30, 55] | 55 | 4 |
| Right / 3 | [0, 10, 30, 40] | 40 | 2 |
| Right / 4 | [0, 0, 0, 0] | 0 | 0 |

Expected coverage is 4/5 on the left and 5/5 on the right across five declared ordinals per side. The missing left sample occupies [20, 30) ms. Metrics requiring continuity across that gap are unavailable. Cadence is unavailable for this short fixture.

Use a second retained fixture for recovery verification. Include upload replay, concurrent duplicates, changed bytes under the same ID, and interruption before finalization. A failed import exposes no frames or summary.

## Storage, recovery and rollback

Scope capture uniqueness to owner plus capture ID. Record immutable source digest and bytes, schema/generator revision, units, calibration, capture bounds and object reference. Serialize writers per capture. Write through a private temporary file, verify its digest and atomically finalize it on the same volume before committing the manifest. A crash may leave an orphan private object. Cleanup requires checking live manifests and active writers under the same coordination. Only committed and authorized records may replay or export.

Use the same per-capture lock for final import commit, tombstone creation and purge. Under the lock, check the authoritative tombstone immediately before making a manifest visible. If deletion wins, finalization rejects the capture and stages remaining bytes for cleanup. If finalization wins, deletion hides it before acknowledging the tombstone and removes all app-controlled copies during purge. Verify both orderings, a re-upload after purge and a re-upload after restore.

Keep the authoritative ledger outside snapshot rollback and retain identifiers for at least as long as a backup could reintroduce a deleted record. Encrypt data, database storage, backup and ledger. Separate recovery keys from backup bundles. Restore into isolation and verify checksums. Replay through the authoritative ledger's recorded high-water mark, then pause writes on the serving instance and confirm no later sequence remains unapplied before opening the restored instance. Remove superseded objects and derivatives and verify both a retained and deleted session before exposure. A missing ledger, unverified freshness, or an unapplied newer entry blocks exposure. Test a stale ledger and a deletion committed after the restore starts but before cutover.

Keep data, keys and exports outside the checkout. Allow only necessary local service traffic and deny WAN egress. Log request IDs, timing and outcomes without source payloads. Exact runtime versions, dependency pins and recovery commands follow review on the confirmed Git base. For rollback, stop the affected service and quarantine failed state. Recover the previous compatible app and snapshot after applying the current ledger. Keep older readers through any incompatible format migration.

## Evidence for G2

Follow [TASK-004 through TASK-007](../project/BACKLOG.md). On the integrated revision prove clean setup, fixture replay, stable provenance, exact ingestion outcomes, authorization, origin checks, WAN egress denial, bounded invalid input and absence of synthetic markers in logs. Confirm export scope and restore behavior by recovering the retained fixture's checksum while the deleted fixture stays absent from queries, files and rebuilt derivatives. Independent reviewers record exact commands, outcomes and residual risks.
