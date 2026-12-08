# Personal Health Intelligence Platform

The initial local slice imports a synthetic insole capture, displays pressure frames and missing samples, and exports or deletes a session. Use only the supplied synthetic fixtures. Read the [project charter](docs/project/PROJECT_CHARTER.md) and [status](docs/project/STATUS.md) for the wider scope and approval gates.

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
