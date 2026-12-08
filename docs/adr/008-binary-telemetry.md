# ADR-008 · Chunked binary telemetry

**Status** Proposed · 8 December 2026

## Context

A nominal bilateral 256×100 Hz capture produces 102,400 bytes/s before overhead.

## Decision

Use versioned compressed array chunks, selecting Zarr-compatible layout versus Parquet through replay profiling. Keep session and chunk manifests in PostgreSQL, preserve gaps, clocks and calibration links.

## Alternatives

Per-taxel SQL rows, flat CSV or uncompressed binary.

## Consequences

Playback and selective reads need a manifest/index. Format remains conditional.

## Rollback

Keep old readers and original chunks through validated format migration.

## Acceptance

Round-trip raw bytes and timestamps, expose dropped/corrupt frames, and meet measured sustained capture and playback budgets.
