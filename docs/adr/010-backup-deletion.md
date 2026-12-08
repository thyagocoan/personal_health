# ADR-010 · Tested backup and deletion

**Status** Proposed · 8 December 2026

## Context

Restoring old snapshots can resurrect deleted sensitive data.

## Decision

Encrypt separate backups and keep keys separate. Maintain a minimal protected deletion ledger across restores. Propagate deletion to files, indexes, exports under local control, caches and derivatives. Agree retention and recovery objectives before real imports.

## Alternatives

Host snapshots alone, independent backup without deletion replay, or per-object cryptographic erasure.

## Consequences

Older backup copies persist until applicable expiry unless individually removable. Externally exported copies need separately reviewed handling.

## Rollback

Quarantine restore and return to prior healthy snapshot if integrity checks fail. Deletion remains irreversible after retention/erasure.

## Acceptance

Restore isolated with correct keys and checksums, apply ledger before exposure and prove deleted data cannot be queried or rebuilt.
