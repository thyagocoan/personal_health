# W1 wearable imports delivery

**Scope** TASK-008, REQ-18 · **Implementation** `ddd1f3b` on `feat/synthetic-wearable-imports` · **Base** `4414c4d`

## Acceptance evidence

| Criterion | Local result |
|---|---|
| Synthetic files | Apple Health XML, Apple Health ZIP and FIT imported through the owner API. Unmarked Apple exports, unexpected ZIP members and damaged FIT CRCs were rejected. |
| Normalized observations | Samples retained original units and provenance and exposed normalized values and UTC timestamps. Apple source offsets survived conversion. FIT offsets were preserved only where available, and missing observations stayed absent. |
| Import and recovery | Each file replayed to its original import ID. PostgreSQL and encrypted objects retained provenance. A mixed v2 backup restored the retained ZIP and FIT imports and kept the deleted wearable import absent. A unit fixture verified that the W1 backup reader still loads the v1 insole archive format. |
| Browser | Chromium authenticated, imported Apple XML and FIT, displayed the observations, reopened a previous import and switched back to insole replay. The existing insole replay and export continued to pass. |

## Verification commands

- `uv run --locked pytest -q -p no:cacheprovider` passed all 44 tests.
- `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py`, `uv run --locked ruff check --select S src/api`, `npm --prefix src/web run lint` and `node --check src/web/browser-smoke.mjs` passed.
- `uv run --locked pip-audit --strict` reported no known advisories.
- `python -B scripts/verify_slice.py --browser` passed with Docker, PostgreSQL and Chromium.

Independent QA repeated unit and static checks. Security and code reviews drove the ZIP sidecar rejection, malformed-offset regression, concurrent-delete response and FIT end-offset display. The [design](../architecture/WEARABLE_IMPORTS.md) and [recovery runbook](../security/RECOVERY.md) describe the approved formats and compatibility limits.

**G1** Owner approved synthetic Apple Health and FIT imports. **G2** Local acceptance passed. **G3** Owner authorized public publication as v0.2.0 after hosted checks pass. The [GitHub Actions runs](https://github.com/thyagocoan/personal_health/actions) and [releases](https://github.com/thyagocoan/personal_health/releases) record the hosted outcome. Real records, live connectors, overlap reconciliation and additional formats are outside this increment.
