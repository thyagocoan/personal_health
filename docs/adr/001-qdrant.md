# ADR-001 · Qdrant as a derived retrieval index

**Status** Proposed · 8 December 2026

## Context

Master selects dedicated hybrid retrieval.

## Decision

Use local Qdrant for public literature. Any private service needs distinct network, credentials and policy. Filter before fusion and reranking. Pin embedding dimensions and revisions, and switch aliases after validation.

## Alternatives

PostgreSQL FTS or pgvector, hosted vector database.

## Consequences

Additional service and reindex cost. Search can run with a lexical baseline.

## Rollback

Revert to previous alias or the authorized lexical path.

## Acceptance

Show dense/sparse RRF, benchmark relevance and latency, and prove public/private denial and deletion.
