# ADR-007 · FHIR exchange adapter

**Status** Proposed · 8 December 2026

## Context

Labs and imaging require portable codes, units and report lineage.

## Decision

Keep a typed internal schema. Evaluate R4 4.0.1 against actual target compatibility before binding export. Map Observation, DiagnosticReport, ImagingStudy, DocumentReference and Provenance with versioned LOINC/UCUM maps. Consider Genomics Reporting IG only with a recipient.

## Alternatives

R4B/R5, FHIR-native persistence, or flat export.

## Consequences

Recipient profile and lossless mappings must be confirmed. Native genomic file formats remain supported.

## Rollback

Retain native JSON/CSV and originals while disabling a broken FHIR profile.

## Acceptance

Validate target profile and round-trip values, comparators, refs, units and provenance using synthetic cases.
