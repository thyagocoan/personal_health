# ADR-012 · Local Apple Health and clinical records

**Status** Accepted for the local companion by owner request.

## Context

The Windows dashboard needs broader Apple Health imports, including records that do not fit a numeric chart. The owner also wants to keep provider reports, prescriptions, and a blood-test reminder together on the PC.

## Decision

The Wi-Fi HTTPS listener accepts the eight documented HealthyApps JSON categories with a dedicated upload credential. Encrypted originals use an archive separate from dashboard projections. The archive indexes section keys with a keyed digest so chart refreshes do not need to decrypt ECG traces, routes, or other original records. For additive metrics, eligible daily summaries take precedence over compatible individual readings for the same calendar day. The dedicated daily route validates completed periods, records daily provenance separately from original readings, and leaves overlapping or conflicting totals unavailable when their coverage cannot be established. BMI is calculated from the latest valid weight and height.

Overview starts empty. Its stars store widget identifiers in the local browser. Readings continue to come from their original dashboard sections and the protected local store.

Clinical records and reminder settings use an encrypted database in the same protected profile with a distinct derived encryption key. Only the loopback dashboard serves clinical routes. It accepts documents and owner-transcribed lab values. The owner enters the clinician-agreed date and interval. A local calendar export carries a generic private reminder.

## Limits and rollback

Programs and users on the PC can access the passwordless dashboard. The clinical workflow requires local upload and manual review. Automatic ingestion depends on the iPad's permissions, availability, and configured automations. Real health data stays outside the synthetic workspace and hosted CI.

Stop both Windows tasks before backing up or moving the profile. Keep the profile intact to preserve decryption keys. Disable iPad automations and stop the receiver to pause ingestion. Details and recovery steps are in the [iPad setup guide](../architecture/HEALTH_AUTO_EXPORT.md).
