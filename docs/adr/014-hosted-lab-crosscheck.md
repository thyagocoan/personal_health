# ADR-014 · Hosted cross-check for lab report import

**Status** Accepted by the owner on 11 December 2026 for laboratory reports only. Built and tested with a simulated provider; not yet verified against the live service.

## Context

Local text extraction and OCR misread some lab reports, and every value waits for manual approval. The owner wants a faster import for blood panels with an independent second reading.

## Decision

On an explicit owner action, the dashboard sends the page images of one saved laboratory report to a vision model through OpenRouter and compares the model's transcription with the local reading. The owner chose to send full pages as printed, which include name and date of birth. Every request sets `provider.data_collection: "deny"`, `provider.zdr: true` and `provider.require_parameters: true`, sends no fallback model, and fails with nothing imported when no endpoint qualifies. The API key and an optional model override are read from the git-ignored `.env` at the checkout root (`OPENROUTER_API_KEY`, `OPENROUTER_MODEL`). The default model is `anthropic/claude-opus-5.5`. OpenRouter still keeps Safety Retention endpoints eligible unless the account's privacy settings are set to zero data retention only, so the owner should set that at OpenRouter.

A value is saved automatically, labelled machine-checked, only when both readings agree on test, value, unit and page and the collection date is consistent. Any disagreement or one-sided finding stays pending for the owner's review against the page. The model transcribes only. It does not interpret results, and explanatory text on the results page is fixed local content.

Each send requires consent in the request, and the encrypted store keeps a record of what left the PC: document, time, model and pages.

This is a scoped exception to the egress denial in [ADR-002](002-local-first-privacy.md) and to the local-only inference position in [ADR-005](005-medical-ai-safety.md). It also relaxes the manual-review rule in [ADR-012](012-local-personal-records.md) for agreed values. Apple Health data, the profile, prescriptions, requests and other document types stay local.

## Alternatives

Masked page images, text-only checks with identifiers stripped, a local vision model, and manual approval of every value with the cross-check as a hint.

## Consequences

Identifiable health data reaches a third party under its provider terms, which this project cannot verify beyond the request settings. Two readings can agree on the same wrong value. Machine-checked results remain removable, and the source page stays linked for review. Use depends on network access and has a per-document cost.

## Rollback

Clear `OPENROUTER_API_KEY` in `.env` to disable the feature and revoke the key at OpenRouter. Saved results keep their verification label, so machine-checked values can be found, reviewed or removed.

## Acceptance

Tests use an injected transport with no network. They cover every comparison outcome, the consent and category gates, provider failures, the single allowed host, the no-retention request settings and the absence of the key from responses and logs. A live check with the owner's key and an owner-chosen document is required before relying on the feature.
