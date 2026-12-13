# ADR-015 · PostgreSQL and Qdrant for the local companion's storage

**Status** Accepted by the owner on 11 December 2026 (G1), with the recommended answers to D1–D6, the `psycopg-pool` dependency, and the order: build after the blood-panel import has been validated and the owner's reset and manual re-import. Clinical schema (`0004`) must add the follow-up recurrence fields being built in PANEL-RECUR-BE before it is written.

Design detail: [Local storage LLD](../architecture/LOCAL_STORAGE.md). Base revision `58bef77` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

The local companion keeps the owner's real records in three encrypted SQLite files in the private profile directory ([ADR-012](012-local-personal-records.md)). Every value is inside a per-record AES-GCM blob, so nothing can be queried: each dashboard projection decrypts and scans the whole store, and lab results, documents and readings cannot be joined or placed on one timeline. The owner directed a move to PostgreSQL for relational data, Qdrant for the semantic layer, and a schema managed by migration files. The charter and [ADR-004](004-storage-authority.md) already name PostgreSQL as the authoritative store, and [ADR-001](001-qdrant.md) names Qdrant as a derived index.

Settled inputs: no data migration (the owner re-imports from the iPad and from source documents); the old SQLite profile stays intact as the rollback; dashboard authentication and other hardening are deferred but existing controls must not weaken.

## Decision

1. **Runtime.** One dedicated Compose project, `personal-health-local`, runs PostgreSQL 17 and Qdrant in Docker Desktop, pinned by image digest, on named volumes, published on `127.0.0.1` only. The dashboard and receiver stay host Python processes started at Windows sign-in and connect over loopback. Real and synthetic data never share a database: the companion refuses a database that does not carry its own identity row.
2. **Hybrid protection.** Health values, dates, names, units, document titles and source device names are stored as ordinary typed columns so they can be queried. **These columns are no longer encrypted per record. They are protected by the database password, the loopback binding and whole-disk encryption of the drive that holds Docker's data.** Original artefacts stay application-encrypted with keys derived from the existing `store-key`: uploaded document bytes, and each original Apple Health record (ECG traces, routes, medication, symptom and cycle entries, and the raw form of every sample).
3. **Migrations.** Plain, numbered, forward-only SQL files applied by a small in-repo runner over psycopg: one transaction per file, a `schema_migrations` table with checksums, an advisory lock, a status command and a true dry run. No SQLAlchemy or Alembic. The applications verify the schema at start and never change it.
4. **Same contracts.** PostgreSQL-backed `SyncStore`, `ClinicalStore` and `ProfileStore` keep their public methods, so routes, scripts and UI payloads do not change. Projection rules stay in `health_overview.py`; SQL only narrows the rows they see. The SQLite classes remain selectable until the rollback window closes.
5. **Timeline.** A plain SQL view, `health.timeline_event`, over the typed tables. No duplicated table and no materialised view.
6. **Qdrant.** One instance for public literature only, with versioned collections behind an alias, dense and sparse named vectors, and a fixed payload allowlist. It holds nothing personal. A private index, if ever approved, is a second instance with its own volume, port and key. The corpus and the embedding model are decided later with the owner; the LLD lists the options without choosing.
7. **Operations.** A daily encrypted `pg_dump`, a restore drill into a scratch project, a guarded reset that truncates data but keeps schema and credentials, and an encrypted spool so an upload that arrives before the database is ready is kept and applied later.

## Amends

| Record | Change |
|---|---|
| [ADR-012](012-local-personal-records.md) | The encrypted SQLite profile is replaced as the store of record. "Encrypted database" becomes the hybrid model in decision 2. The passwordless loopback dashboard, the receiver token and TLS are unchanged. |
| [ADR-004](004-storage-authority.md) | Applied to the local companion. Encrypted originals are kept inside PostgreSQL as `bytea` instead of filesystem objects, which removes the database-to-filesystem consistency problem that ADR names. |
| [ADR-002](002-local-first-privacy.md) | PostgreSQL and Qdrant publish loopback ports for the host processes. Queryable values depend on disk encryption. Container egress is limited by configuration only, not by a firewall. |
| [ADR-001](001-qdrant.md) | Gives the public instance its concrete service, collection and alias layout. Private data stays out. |
| [ADR-010](010-backup-deletion.md) | Adds a concrete encrypted backup and restore drill for real data. The deletion ledger is still open (see Consequences). |
| [ADR-014](014-hosted-lab-crosscheck.md) | The record of what left the PC moves from an encrypted row to a typed table the application cannot delete from. |
| [Domain architecture](../planning/architecture.md) | Departs from "keep PostgreSQL and Qdrant unpublished", because the applications run on the host. |

[ADR-013](013-native-health-companion.md) is not changed: the paused mobile container keeps its own encrypted SQLite store until the owner decides otherwise.

## Alternatives

| Alternative | Why not |
|---|---|
| Keep SQLite and add plaintext index columns | Still three files with no joins across them, no migration tooling, and the same loss of per-record secrecy for anything indexed. |
| PostgreSQL with every column encrypted by the application | Keeps secrecy but removes the reason for the move; no SQL filtering, aggregation or timeline. |
| `pgcrypto` or transparent column encryption in the database | The key would live in the database session, so a stolen credential reads everything anyway. |
| pgvector instead of Qdrant | One fewer service, but ADR-001 chose dedicated hybrid retrieval and physical separation of public literature from personal data. |
| PostgreSQL installed as a Windows service | Starts before sign-in, but adds an installer, a second upgrade path and an unpinned binary. Compose matches the rest of the repository. |
| Applications in containers as well | The direction of ADR-013, but a larger change to the running Windows tasks than the owner asked for. |
| SQLAlchemy and Alembic | A new dependency and an ORM the code does not otherwise use. Schema changes here are small and reviewed as SQL. |
| A timeline table filled by triggers or jobs | A second copy that can drift. Event volumes outside raw samples are small enough for a view. |
| Per-year partitions for samples from the start | Not needed at about two million rows; the LLD states the threshold and the migration path. |

## Consequences

- Anyone who can read the Docker data disk, or who obtains the database password from the profile directory, can read health values in clear. Whole-disk encryption on that drive becomes a requirement, not a recommendation.
- Docker Desktop must be running for the dashboard to show data. It starts after sign-in, so there is a start-up gap that the design covers with retries, a status message and the upload spool.
- A Docker Desktop factory reset or data purge destroys the volumes. Backups outside Docker are the only recovery.
- The owner re-imports everything. History from the iPad needs manual exports in small windows.
- One new Python dependency is proposed, `psycopg-pool`, for connection pooling. The migration runner needs none.
- Two code paths for storage exist until the rollback window closes.
- Restoring an older dump brings back records deleted after it was taken. ADR-010's deletion ledger is not built by this change.
- Disk use roughly doubles relative to today's readable content, because every sample is kept both as a typed row and as its encrypted original; backups are about the same size as the database.

## Rollback

Stop the two tasks, register them again with `-Storage sqlite`, and start them. They then read the untouched SQLite files in the profile directory, of which a cold copy is also taken before cutover. Stop the Compose project without removing its volumes. Records received after cutover are not in SQLite; the owner re-sends that date range from the iPad and re-imports those documents. After the SQLite code is removed, rollback is the `pre-postgres-cutover` tag plus the profile copy.

## Acceptance

- Bind addresses verified: PostgreSQL and Qdrant listen on `127.0.0.1` only; the dashboard and receiver bindings and checks are unchanged.
- Migrations apply to an empty database, report a clean status, detect a changed file, and leave the schema unchanged when a file fails.
- The same synthetic uploads and documents produce identical `status`, `review`, `panels` and profile payloads from the SQLite and PostgreSQL stores, across reporting zones and days.
- Replaying an upload stores nothing new; a changed workout is reported as a conflict; a later daily total replaces an earlier one.
- With the database stopped, an upload is accepted, kept encrypted on disk and stored after the database returns.
- A status request at two million synthetic sample rows meets the budget in the LLD.
- An encrypted backup restores into a scratch project and passes verification; neither the dump nor the logs contain plaintext health values outside the encrypted file.
- Qdrant contains no collection outside the public prefix and no payload key outside the allowlist.
- After cutover the SQLite files have the hashes recorded before it.
