# Threat model and risk register

## Scope and security acceptance

The single-user workstation holds health records, genomic data, location routes, meals, experiment history, access tokens, audit records and encryption keys. Trusted roles are the owner and narrowly scoped service identities. A clinician receives only a reviewed export unless a later workflow is approved. Files, wearable devices, provider data and retrieved text cross trust boundaries. An attacker, compromised dependency, lost device or owner error could create disclosure, corruption, misleading outputs or loss of access.

| Boundary | Threat | Required controls and evidence |
|---|---|---|
| Device to gateway | Impersonation, replay, stale or corrupt data | Device enrollment, authenticated pairing where used, identity and sequence checks, capture quality flags and revocation tests. CRC serves integrity/error detection. |
| Files to parsers | Malicious archives, image/metadata and PDF/VCF parsing, resource exhaustion | Quarantine, type/signature checks, path traversal defenses, decompression/size/time limits, isolated least-privilege parser, malformed synthetic fixtures. |
| Browser and API to persistence | Unauthorized objects, leaked URLs, CSRF, repeated imports | Authentication, bounded streams, server-side consent and object authorization, CSRF protection for cookie-backed mutations, scoped credentials and negative contract tests. |
| Model and retrieval to data | Prompt injection, cross-index search, external inference, excessive tool access | Untrusted retrieved text, separate services/credentials for private indexing, read-only allowlisted tools, payload-free logs and network deny-by-default. Test with synthetic sensitive markers. |
| Local store, backups and exports | Loss, key theft, genetic reidentification, restore resurrection | Encrypted volumes, dedicated vault and independent recovery keys, export previews and scope consent, isolated restore and ledger replay. Inspect DICOM pixels and metadata. |
| Integrations and catalog refresh | Token disclosure, revocation gaps, linked routes or meals | Separate allowed network clients from private services, minimal tokens stored encrypted, revocation, rate limits, bounded scopes and tests for skipped personal data. |
| Build and updates | Poisoned package/model, secret committed, hosted CI leakage | Lockfiles, signed releases, hashes, SBOM/scans, protected branch when available, synthetic fixtures, review and logs without record payloads. |

Before any real import, demonstrate access control, exact data flow, egress denial, encrypted backup, tested recovery and user-readable export/deletion behavior. Define acceptable recovery point/time and retention with the owner before committing to them. For incident response, isolate affected services, revoke credentials, preserve protected minimal audit records, quantify exposure and rehearse clean restore. Scope or commercial expansion triggers specialist review of Australian and Victorian obligations and TGA status.

## Register

Likelihood and impact are provisional Low, Medium or High. Critical denotes High/High. High denotes any other rating with High impact or High likelihood. Medium covers Medium/Medium. All entries are open at planning baseline.

| ID | Risk | Likelihood / impact | Priority | Proposed control owner | Mitigation and closure gate |
|---|---|---|---|---|---|
| R01 | Health, genetic or location disclosure through logs, remote services or mis-scoped export | Medium / High | High | Engineering, Owner | SEC-01 verifies service scope, egress, encryption and export. Separate real-data and egress gates. |
| R02 | Stage A price, exact SKUs, test instruments or circuit suitability unconfirmed | High / Medium | High | Hardware, Owner | HW-03 closes supplier and reference instrument evidence before order. |
| R03 | Capacitive settling, drift, saturation, dielectric/flex fatigue or cross-talk defeats throughput or accuracy | High / High | Critical | Hardware | HW-04 collects independent reference and held-out data before scaling. HW-05 repeats full gates. |
| R04 | Fit, heating, moisture, battery or enclosure harms the wearer or changes gait | Medium / High | High | Hardware, Clinical Reviewer | Fixture first, protected compatible power, sweat/flex and fit checks, conservative stop rules, safety review before person trials. |
| R05 | BLE loss/drift or storage underrun biases derived metrics | High / Medium | High | Firmware | Sequence/gap visibility, wired buffered capture, sustained bilateral test and sync check. |
| R06 | Data loss or reappearance from backups/indexes | Medium / High | High | Engineering, Owner | SEC-01 recovery drill, deletion ledger, retention and reconciliation. |
| R07 | Untrusted input or supply chain compromises workstation | Medium / High | High | Engineering | Sandbox and bounded parsers, restricted containers, synthetic invalid files and dependency verification. |
| R08 | Wrong units, amended data or duplicate events lead to incorrect trends | High / High | Critical | Engineering | Explicit units and source, deterministic golden cases, verification and idempotent imports. |
| R09 | Unverified genomic provider, ambiguous variants, private reidentification or misleading interpretation | Medium / High | High | Research, Owner | Due diligence and assay QC, vault segmentation, suppress uncertain findings, independent review before clinical reliance. |
| R10 | Model access, version, memory or modality unavailable | High / Medium | High | Engineering | Official card, access approval and resource benchmark with non-AI fallback. |
| R11 | Retracted, misapplied or unlicensed evidence enters RAG or catalog | Medium / High | High | Research | Revision, rights and retraction audit with source-linked appraisal and retrieval evaluation. |
| R12 | Medical, rehab or nutrition output causes unsafe action, or a clinic price/eligibility is assumed | Medium / High | High | Clinical Reviewer, Engineering | Human review, clinically relevant limits, licensed evidence, approval gates and actual written estimates when relevant. |
| R13 | Original X post cannot be independently tied to a model | High / Low | High | Research, Owner | Use official model sources. Obtain screenshot or exact link before attributing a claim to the post. |
| R14 | Garmin/HealthKit fields, access and syncing differ by device, permissions or account | High / Medium | High | Mobile, Owner | Offline coverage first, explicit support matrix and permission/revocation checks. |
| R15 | Wrong food match, inferred portion or allergy conflict misleads the user | Medium / High | High | Engineering, Dietitian Reviewer | Require confirmation, preserve unknowns, fail safely on allergy uncertainty and review dietary rules. |
