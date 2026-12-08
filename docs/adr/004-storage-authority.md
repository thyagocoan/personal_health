# ADR-004 · Authority, objects and derivatives

**Status** Proposed · 8 December 2026

## Context

Large originals and structured facts have different requirements.

## Decision

Use PostgreSQL for authoritative metadata and observations and encrypted local immutable objects for originals within retention. Build derived indexes, daily summaries and metrics by versioned jobs.

## Alternatives

All-in-one database or a separate object service from day one.

## Consequences

Consistency spans database and filesystem. Imports need staged commits and orphan recovery.

## Rollback

Disable bad derivative revision and rebuild from valid manifests. Move object storage through checksum-verified migration.

## Acceptance

Replay an interrupted import, verify original hashes and rebuild permitted derivatives after restore.
