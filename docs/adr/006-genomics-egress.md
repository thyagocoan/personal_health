# ADR-006 · Genomics vault and egress

**Status** Proposed · 8 December 2026

## Context

Variant information remains identifying after identifiers are removed.

## Decision

Use separately keyed encrypted vault and isolated local annotation. Default-deny external egress, disable optional prediction adapters and omit raw genomes and variants from Qdrant and unapproved prompts. Any future outbound lookup requires explicit scoped approval and terms review.

## Alternatives

Direct provider API, offline snapshots and optional independently approved local model.

## Consequences

Local storage and pinned reference maintenance are required. Outbound terms and access remain untested.

## Rollback

Revoke tokens, disable adapter, purge permitted derivatives and record scope changes.

## Acceptance

Prove vault segregation, denied egress and consent revocation. Require a separate review for any optional adapter.
