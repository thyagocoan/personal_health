# ADR-002 · Local-first privacy

**Status** Proposed · 8 December 2026

## Context

Health, movement and location data are sensitive even in a single-user deployment.

## Decision

Use loopback, authenticated access, encrypted host/volumes/key storage, bounded file intake and egress denial. Explicit scope and TLS for any permitted LAN integration.

## Alternatives

Cloud-first deployment or an authenticated private LAN from the outset.

## Consequences

Owner manages machine, keys and backups. Remote sync remains a separate decision.

## Rollback

Disable LAN listeners and revoke connector credentials.

## Acceptance

Verify bind addresses, denied egress, authentication, encrypted volumes and payload-free logs.
