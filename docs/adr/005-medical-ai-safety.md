# ADR-005 · Medical AI evaluation and safety

**Status** Proposed · 8 December 2026

## Context

MedGemma 2 is a research candidate. Source-linked deterministic outputs are required.

## Decision

Evaluate local E4B first with a non-AI baseline. Disable inference by default. Use typed read-only tools and verify claim citations and numerical values. Keep clinician review separate. Consider 26B only when resources and evidence justify it.

## Alternatives

Non-AI only, prior MedGemma model or hosted inference.

## Consequences

Abstention and human review constrain output. Gated terms, runtime and modality support require verification.

## Rollback

Disable adapter and show verified source material and deterministic results.

## Acceptance

Pass held-out extraction, citation, abstention, authorization and privacy gates before enabling any feature.
