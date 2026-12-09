# Personal Health Intelligence Platform

The owner workspace imports synthetic insole and wearable captures. It also keeps
revisioned synthetic diaries, training annotations, lab documents, rehab entries and
imaging records, with daily and weekly summaries. Verified synthetic lab observations
and imaging references can be selected for a local FHIR export. Use only synthetic
fixtures. [Candidate scope and recovery](docs/project/SYNTHETIC_WORKSPACE_CANDIDATE.md)

## Run locally on Windows

Use Docker Desktop with Linux containers, Compose and Python. Keep the settings home on an encrypted drive and outside the checkout. From the repository root in PowerShell:

```powershell
$insoleHome = Join-Path $env:LOCALAPPDATA 'PersonalHealthInsole'
$insoleSettings = Join-Path $insoleHome 'compose.env'
python -B scripts/create_local_settings.py --home $insoleHome
docker compose --env-file $insoleSettings -p personal-health build api web
docker compose --env-file $insoleSettings -p personal-health up -d --wait db
docker compose --env-file $insoleSettings -p personal-health run --rm maintenance python -m api.recovery init-ledger
docker compose --env-file $insoleSettings -p personal-health up -d --wait api web
```

Open [http://127.0.0.1:3000](http://127.0.0.1:3000), unlock with the contents of `secrets/owner-token` under the settings home, and import [the golden capture](tests/fixtures/golden-insole.json). Left frame 2 should be marked missing. Keep the session UUID to reopen it later. The token stays in UI memory until lock or reload.

Select **Wearables** to import a synthetic [Apple Health XML](tests/fixtures/wearable-apple.xml),
[ZIP](tests/fixtures/wearable-apple.zip), [FIT](tests/fixtures/wearable-garmin.fit),
[TCX](tests/fixtures/wearable-workout.tcx), [GPX](tests/fixtures/wearable-route.gpx)
or [scoped CSV](tests/fixtures/wearable-samples.csv). The workspace shows the
available observations and their timestamp and unit provenance. Use the UUID to
reopen an import. **Labs** and **Imaging** provide authenticated example imports.

Before upgrading a workspace, take an encrypted backup and retain the current
deletion ledger and head. The current runtime reads compatible earlier backups
and writes v3 archives when workspace record history is present. [Recovery runbook](docs/security/RECOVERY.md)

Stop the stack with `docker compose --env-file $insoleSettings -p personal-health down`. This preserves active data. Reuse the settings file and start with `up -d --wait` on later sessions. Real health data, external connectors and AI remain out of scope for this slice.

## Verify the slice

```powershell
uv sync --locked
uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py
uv run --locked pytest -q
npm --prefix src/web ci
npm --prefix src/web run lint
npm --prefix src/web exec -- playwright install chromium
python -B scripts/verify_slice.py --browser
```

The verifier creates isolated Compose projects and removes their containers after testing. It checks import, replay, export, authorization and restoration across deletion. Docker and a loopback port are required. For operator recovery, see the [backup and restore runbook](docs/security/RECOVERY.md).
