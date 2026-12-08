# Personal Health Intelligence Platform

**Proposed for owner approval · 8 December 2026**

## Baseline and approval

[AGENTS.md](../../AGENTS.md) governs engineering and the [v1.2 handoff](../../PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md) governs product scope. This planning package records proposed decisions and verification gates. The workspace now includes the engineering scaffold and its structure-only CI. The [live project status](../project/STATUS.md) records the verified handoff recovery, checkout decision and approvals. During initial inspection the host reported Windows 11 Pro, Intel Core Ultra 7 165U, 31.5 GiB RAM, Intel integrated graphics and about 437 GiB free on the workspace drive. Docker, Python and Node commands were discoverable. Runtime compatibility, available memory under load, GPU acceleration and encryption were untested. The owner has a 3D printer per the handoff. Printer profile, shoe dimensions, instrument access, iOS build host and intended production machine remain open.

The owner approval requested now covers the planning baseline and a first synthetic software slice. Hardware ordering requires its own approval after a circuit and delivered BOM review. Real-data import, wearable credentials, private indexing, model downloads subject to terms, and any new data egress require the applicable separate decision. Clinical and physical validation have yet to take place. This package adds documentation only.

| Planning artifact | Contents |
|---|---|
| [Architecture](architecture.md) | Components, authority, contracts and version 1.2 reconciliation |
| [Architecture decisions](../adr/README.md) | ADR-001 through ADR-010 |
| [Requirements traceability](requirements.md) | Governing clauses, acceptance checks and work package IDs |
| [Threat model and risk register](risk-register.md) | Assets, boundaries, controls, severity and exit gates |
| [Engineering and test standards](engineering.md) | Repository layout, documentation, CI, tests and release evidence |
| [Research and source register](../research/evidence-register.md) | Methodology, verification and open evidence |
| [Insole feasibility and procurement](hardware.md) | Acquisition design, experiments and Australian budget evidence |
| [Prioritized backlog](backlog.md) | Dependencies, estimates, role owners and approval gates |

## Recommended opening sequence

1. Freeze the requirements baseline and approve the synthetic slice. Complete the Stage A instrument and landed-cost review before purchase.
2. After approval, deliver local synthetic session ingest, replay and quality reporting through the normal UI/API path. Prove provenance, duplicate handling, missing-frame display, export, deletion and restore. Keep the wearable and nutrition work independent of coupon progress.
3. After separate hardware approval, test a single taxel and a 4×4 coupon. Bring public scientific retrieval and offline wearable and food workflows forward as synthetic tracks. Evaluate MedGemma 2 E4B only after confirming access, permitted use and host fit. Keep the 26B candidate and WGS processing optional.

The first software slice and Stage A proposal are the initial decisions. Hosted deployment, optional integrations, real medical or genetic data and full-size hardware each have later gates in the backlog.
