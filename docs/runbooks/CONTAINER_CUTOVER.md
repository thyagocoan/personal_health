# Container cutover runbook

This runbook moves the Personal Health system on the owner's Windows PC from the two Windows sign-in tasks to the Docker container platform, and imports the SQLite data into PostgreSQL. It is the step-by-step form of [CONTAINER_PLATFORM §9.4 and §9.5](../architecture/CONTAINER_PLATFORM.md#94-runbook). It is done once, by the lead with the owner.

**Approval.** The lead tells the owner before step 1. Steps 2 onward change the PC and need the owner's G3 approval. No agent reads the legacy profile, the checkout `.env` or a key value at any point.

**Downtime.** About **21 minutes; plan for 45**, from step 8 (stop the old services) to step 14 (start the new ones). The CONT-17 rehearsal measured 16 minutes for 2 million synthetic Apple samples on this PC. Add about 5 minutes for the owner to write down and retype the recovery key. The import in step 11 takes the longest (7 minutes), and the time grows with the size of the Apple history: see [Measured in rehearsal](#measured-in-rehearsal). While the system is down, the iPad's uploads fail to connect. Exports are idempotent, so the owner re-sends those dates afterwards.

**Rollback** is possible at any time until the owner closes the rollback window. See [Rollback](#rollback).

## How to read the commands

- Run every command in **PowerShell, from the checkout root** (`C:\GitHub\personal_health`), in **one window** that stays open for the whole cutover. The variables set in step 4 live only in that window.
- `<LAN IP>` is the PC's LAN address the iPad uploads to. `<profile network>` is the `network` value of the legacy `profile.json`, for example `192.168.1.0/24`.
- Each step lists what you should see. If you see something else, stop and go to [If a step fails](#if-a-step-fails).
- Never run `docker compose ... down -v` on this project. It deletes the databases.
- Steps 5 and 8 use the `health` command as it was before CONT-20 (run on 13 December 2026). CONT-20 retired it: on a later revision `.\health` only prints a notice, `-Legacy` keeps `status`, `start` and `stop` for the two app tasks, and nothing stops the old storage any more. The rollback below uses `-Legacy`.

## Before the window (no downtime)

### 1. Preconditions (lead)

Check that each of these is recorded in `docs/project/STATUS.md`:

- CONT-01 to CONT-18 done, and gate G2 passed.
- The CONT-16 rehearsal and its H2 gate passed.
- The CONT-17 migration rehearsal passed at 2 million synthetic samples, with its measured downtime.
- The OCR decision is taken.
- **Both fixes for the CONT-17 import defect are committed** (see [Measured in rehearsal](#measured-in-rehearsal)). Without them, `migration.sqlite_import --mode apply` fails for the Apple store with `apple:storage-error:53200` once the history is larger than about one million samples (an estimate; the exact threshold was not measured). The dry run does not show this. The two fixes are:
  1. **The import code.** The Apple replay reuses its temporary tables or commits in chunks, so one transaction no longer piles up locks. Verification reads each store once instead of 400 times. This is the actual fix.
  2. **The PostgreSQL setting.** `compose.platform.yaml` starts PostgreSQL with `max_locks_per_transaction=256`, up from the default of 64. This only adds margin.
- **The CONT-17 rehearsal at 2 million samples passed with the code fix and PostgreSQL's default of 64**, so the code fix works without the margin (final run 13 December 2026, see [Measured in rehearsal](#measured-in-rehearsal)). The figure at the top of this runbook is from that run. If the import code changes again before the cutover, run the rehearsal again.

Tell the owner the downtime figure above and agree a time when no iPad upload is expected.

### 2. Docker Desktop and the PC (owner)

1. Confirm that BitLocker or Device Encryption is on for the system drive and the backup drive.
2. In Docker Desktop **Settings**:
   - **General**: "Start Docker Desktop when you sign in" is on.
   - **General**: "Expose daemon on tcp://localhost:2375 without TLS" is off.
   - **General**: "Send usage statistics" is off.
   - **Resources**: WSL integration only for distributions that need it; memory at least 8 GB.
3. Choose the backup folder. It must be on this PC, outside the checkout and outside OneDrive, Dropbox, Google Drive, iCloud or Box.

### 3. Firewall rule (owner, as administrator)

Open PowerShell **as administrator** and run, with your own values:

```powershell
New-NetFirewallRule -DisplayName "Personal Health receiver (Docker)" -Direction Inbound -Action Allow `
  -Protocol TCP -LocalPort 8743 -LocalAddress <LAN IP> -RemoteAddress <profile network> `
  -Program "C:\Program Files\Docker\Docker\resources\com.docker.backend.exe" -Profile Private
```

Then the lead checks that no broader rule admits port 8743:

```powershell
Get-NetFirewallRule -Enabled True -Direction Inbound -Action Allow |
  Where-Object { ($_ | Get-NetFirewallPortFilter).LocalPort -in @('8743', 'Any') } |
  Select-Object DisplayName, Profile
```

You should see the new rule (Private) and the old python rule. Any other rule that allows 8743 or every port on the Public or Domain profile must be reviewed with the owner before going on. Keep the old python rule: rollback needs it.

### 4. Settings file and session variables (lead)

1. Create `%LOCALAPPDATA%\PersonalHealth\platform.env` from `containers\platform\platform.env.example`:
   - `PHI_RECEIVER_IP` = the `bind` address in the legacy `profile.json` (read for this step only, with the owner's approval);
   - `PHI_TZ` = the owner's IANA zone;
   - `PHI_DATA_CLASS=real`;
   - `PHI_BACKUP_ROOT` = the folder from step 2, with forward slashes;
   - `PHI_NET_PREFIX` = a /24 that is free on this PC (the default `10.229.31` was free on 12 December 2026; check with the command in the template).

   The file holds no secret.

2. Set the session variables. `$dc` is the full Compose invocation with the migration overlay; `$dcLive` is the one without it.

```powershell
$env:PHI_REV = git rev-parse --short=12 HEAD
$env:APT_REFRESH = "$env:PHI_REV-$(Get-Date -Format yyyyMMdd)"
$env:PHI_CHECKOUT = (Get-Location).Path
$env:PHI_LEGACY_PROFILE = "$env:LOCALAPPDATA\PersonalHealthSync" -replace '\\', '/'
$env:PHI_LEGACY_RESEARCH_HOME = "$env:LOCALAPPDATA\PersonalHealthResearch" -replace '\\', '/'
$platformEnv = "$env:LOCALAPPDATA\PersonalHealth\platform.env"
$dc = @('--env-file', $platformEnv, '-f', 'compose.platform.yaml', '-f', 'compose.platform.migrate.yaml')
$dcLive = @('--env-file', $platformEnv, '-f', 'compose.platform.yaml')
```

`git status` must show a clean tree: updates are applied from committed code only.

### 5. Checks that read no values (owner runs them)

```powershell
Test-Path "$env:LOCALAPPDATA\PersonalHealthSync\storage\secrets\backup-key"
Test-Path "$env:LOCALAPPDATA\PersonalHealthResearch" -PathType Container
.\health status
```

- The first line must print `True`. The platform's `init` imports `backup-key` from the legacy profile and refuses with `legacy_missing` without it. If it prints `False`, the local storage settings were never created. Run `uv run --locked python -m scripts.local_storage init` once (it writes settings and credentials only and starts nothing), then check again.
- The second line must print `True`, because the overlay mounts that folder and Compose does not create it. If it prints `False`, run `New-Item -ItemType Directory "$env:LOCALAPPDATA\PersonalHealthResearch"`. An empty folder is fine.
- Keep the `.\health status` output. It shows which of the four tasks exist and are enabled, and rollback restores exactly those.

### 6. Build the images (lead)

Building takes several minutes, so it is done **before** the downtime starts. It changes nothing that is running.

```powershell
docker compose @dc build
```

You should see each image built and the command exits with 0. `docker image ls phi-*` then lists `phi-core`, `phi-web` and `phi-ocr` tagged with `$env:PHI_REV`.

### 7. Tag the last host-mode revision (lead)

```powershell
git tag pre-container-cutover
```

The tag is local. Rollback runs the host code from it.

## The window (downtime)

### 8. Stop and disable the old services (lead). Downtime starts

```powershell
.\health stop -Only dashboard,receiver,storage
'Personal Health Dashboard', 'Personal Health Receiver', 'Personal Health Storage', 'Personal Health Backup' |
  ForEach-Object { Get-ScheduledTask -TaskPath '\' -TaskName $_ -ErrorAction SilentlyContinue } |
  Disable-ScheduledTask
Get-ScheduledTask -TaskPath '\' -TaskName 'Personal Health *' | Select-Object TaskName, State
Get-NetTCPConnection -State Listen -LocalPort 3110, 8743 -ErrorAction SilentlyContinue
```

- `.\health stop` stops the dashboard, the receiver and, if it is set up, the old storage containers. It leaves the mobile backend alone. Nothing is deleted.
- The tasks are **disabled, not deleted**: rollback re-enables them.
- Expected: every listed task shows `Disabled`, and the last command prints nothing (ports 3110 and 8743 are free). Do not send a request to either port to check.

Note the time. Downtime has started.

### 9. Start the platform with the migration overlay (lead)

```powershell
docker compose @dc up -d --wait postgres qdrant pg-drill init health-worker dashboard
docker compose @dc ps -a --format "table {{.Service}}\t{{.State}}\t{{.ExitCode}}\t{{.Ports}}"
```

- The receiver and the relay are **not** started (the overlay puts them in a profile).
- `init` imports the legacy secrets read-only, backs up any existing databases, then applies the migrations.
- Expected: the command exits with 0; `init` and `init-secrets` show `exited` with exit code 0; the only published port is `127.0.0.1:3110->3110/tcp` on the dashboard.

Start-up order and what happens when a dependency is not ready: `init-secrets` runs first with no network; `postgres`, `qdrant` and `pg-drill` start after it; `init` waits for PostgreSQL and Qdrant to be healthy and gives up with exit 4 after 5 minutes; `health-worker` starts only after `init` succeeded and reports healthy only after it seeded the service secrets; the dashboard waits for `health-worker`. If `init` fails, nothing after it starts: read its reason with `docker compose @dc logs init`.

### 10. Recovery key (owner, on the System page)

Open <http://127.0.0.1:3110/system>, press **Show recovery key**, write the key down on paper, and retype it to confirm. This must be done now: without a confirmed recovery key, the backup and the restore drill of step 13 end as `partial` (`envelope_absent`).

### 11. Back up and import (lead)

Each command waits for its job and prints one JSON line of codes and counts. The `migration.*` jobs can only be started this way, never from the web.

```powershell
docker compose @dc exec health-worker python -m api.platform.cli run migration.legacy_backup
docker compose @dc exec health-worker python -m api.platform.cli run migration.sqlite_import --mode dry_run
docker compose @dc exec health-worker python -m api.platform.cli run migration.sqlite_import --mode apply
```

1. **Backup first.** `migration.legacy_backup` writes an encrypted archive of the legacy profile, `legacy-profile-<UTC time>.tar.enc`, with its manifest into the backup folder, then reads it back to check it. Expected: `"state": "succeeded"`, exit code 0. Stop here if it is not: nothing has been imported yet.
2. **Dry run.** Copies the SQLite files into a private scratch volume, checks them against the backup's manifest, and counts what would be imported. Nothing is written. Expected: `succeeded`, exit 0. A refusal names its reason: `target_not_empty`, `decrypt_failures`, `schema_behind`, `wrong_class`, `legacy_spool_not_empty`, `store_key_differs` or `legacy_changed`.
3. **Apply.** One transaction per store (Apple, clinical, profile, medicines, journal, planning). Expected: `succeeded`, exit 0. Exit 2 means some stores failed; their transactions were rolled back. Run the same command again: stores already done are skipped.

The legacy profile is mounted read-only and is never changed.

### 12. Verify and copy the lab key (lead, then owner)

```powershell
docker compose @dc exec health-worker python -m api.platform.cli run migration.verify
```

Expected: `succeeded`, exit 0. The job compares every store's counts, the dashboard's answers over both stores, document bytes and Apple originals, by digest. Exit 3 means a difference; the per-store counts in `docker compose @dc exec health-worker python -m api.platform.cli status --kind migration.verify` and the `/system` page say which store. Stop and roll back if it is not 0.

In rehearsal this took under 5 minutes for 2 million samples. The job's time limit is 240 minutes, far above that.

**OpenRouter key copy (owner, only if the owner chooses it).** The lab cross-check key is in the checkout `.env` today. The owner runs this one line. It reads the `OPENROUTER_API_KEY` line from `.env` and pipes only the value into the dashboard container through standard input; the value is not printed, not put on a command line and not written to any other file. No agent runs, reads or sees it.

```powershell
((Get-Content .env | Where-Object { $_ -match '^\s*OPENROUTER_API_KEY\s*=' } | Select-Object -First 1) -replace '^\s*OPENROUTER_API_KEY\s*=', '').Trim().Trim('"', "'") | docker compose @dc exec -T dashboard python -m api.platform.cli secret set openrouter-lab-key
```

It prints two words, one per line, and nothing else:

| Output | Meaning | Exit code |
|---|---|---|
| `stored`, `verified` | Saved, and OpenRouter accepted the key | 0 |
| `stored`, then `unauthorised`, `no_credit` or `unreachable` | Saved, but the check failed. Check the key on openrouter.ai, or paste it again later on `/system` | 2 |
| `empty`, `invalid_format`, `too_long` or `multiple_lines` | Nothing was saved. The `.env` line is missing or not one `sk-or-v1-...` key | 3 |

The secret's name is `openrouter-lab-key` (the CLI also accepts `openrouter-lab`). The research job key (`openrouter-job`) and the Ask key (`openrouter-ask`) are entered on `/system` under **OpenRouter keys**, as the design recommends separate keys with a credit limit set at OpenRouter. Skipping this step is fine: the owner can paste the lab key on `/system` later.

### 13. First backup and restore drill (lead)

```powershell
docker compose @dc exec health-worker python -m api.platform.cli run backup.manual
docker compose @dc exec health-worker python -m api.platform.cli run backup.restore_drill
```

Expected: both `succeeded`, exit 0. The drill restores the new set into a separate test server and checks it.

### 14. Start everything without the overlay (lead). Downtime ends

```powershell
docker compose @dcLive up -d --wait
docker volume rm personal-health-local_migration-scratch
docker compose @dcLive ps --format "table {{.Service}}\t{{.State}}\t{{.Ports}}"
Remove-Item Env:PHI_LEGACY_PROFILE, Env:PHI_LEGACY_RESEARCH_HOME
```

- No `--build`: the images from step 6 are used.
- This removes the legacy mounts and the scratch volume from the services, and starts the receiver and the relay.
- Expected: `up` exits with 0; `docker volume rm` prints the volume name; only two published ports, `127.0.0.1:3110` on the dashboard and `<LAN IP>:8743` on `receiver-relay`. `/system` shows every service as running, the same revision everywhere, and no "migration scratch not empty" warning.

Note the time. Downtime has ended.

### 15. Live end-to-end check (owner, then lead)

1. **iPad.** In Health Auto Export, tap **Run Now** on one automation. On `/system`, the receiver shows a new upload. Tap **Run Now** again: the repeated upload stores 0 new records.
2. **Dashboard.** Spot-check a few days, results, documents, medicines and journal entries against memory or the source documents.
3. **Legacy profile unchanged (lead, with the owner's approval).** Compare every file's SHA-256 with the manifest of step 11. The lead computes the hashes with `Get-FileHash -Algorithm SHA256` on `%LOCALAPPDATA%\PersonalHealthSync` and compares them with the manifest; no file content is read or shown.
4. **Sign out and back in.** Two minutes after signing in, `/system` shows every service running. Send one upload in the first minute: it is either stored, or held in the spool and stored once the database is up.

### 16. Record (lead)

Record steps 8 to 15 in `docs/project/STATUS.md` with each command's exit code, the step 8 and step 14 times, and the owner's confirmations. Then run CONT-20 (it retires `health.cmd`).

## If a step fails

| Step | What to do |
|---|---|
| 5 | Fix as described there, before the window |
| 6 | Nothing is running yet. Fix the build and repeat |
| 9 | `docker compose @dc logs init` gives the reason code (for example `legacy_missing`, `legacy_conflict`, `cert_ip_mismatch`, `backup_root_refused`). Fix it and run step 9 again, or roll back |
| 11, apply exit 2 | Run the apply again. Done stores are skipped |
| 11 or 12, any other failure | Roll back. The legacy profile was never written to |
| 13 | Check the recovery key step on `/system` (step 10), then run step 13 again |
| 14 | `docker compose @dcLive ps -a` and `logs <service>`; the receiver needs `<LAN IP>` to exist on the PC |

## Rollback

Possible at any time until the owner closes the rollback window. It brings back the Windows tasks with the untouched SQLite data.

1. On `/system`, press **Pause uploads** and check that the spool depth is 0. Then stop the containers (they and their volumes are kept for diagnosis):

   ```powershell
   docker compose @dcLive stop
   ```

   During the window, before step 14, use `docker compose @dc stop` instead.
2. If the branch has moved since step 7, check out the tag first, with the owner's approval: `git checkout pre-container-cutover`.
3. Re-enable and start the tasks that were enabled before step 8 (see the step 5 output). Normally that is the dashboard and the receiver:

   ```powershell
   'Personal Health Dashboard', 'Personal Health Receiver' |
     ForEach-Object { Enable-ScheduledTask -TaskPath '\' -TaskName $_ }
   .\health -Legacy start -Only dashboard,receiver
   .\health -Legacy status
   ```

   CONT-20 retired `health` and kept these two commands behind `-Legacy`. Which form to use depends on the checkout. `.\health` with no arguments tells them apart: on a CONT-20 revision it prints "The Personal Health system now runs in containers".

   | Checkout | Start | Status |
   |---|---|---|
   | The `pre-container-cutover` tag (step 2) | `.\health start -Only dashboard,receiver` | `.\health status` |
   | A revision with CONT-20 | `.\health -Legacy start -Only dashboard,receiver` | `.\health -Legacy status` |

   Expected: both tasks `Ready` or `Running`, and `status` shows the dashboard and the receiver `running`, listening on 127.0.0.1:3110 and `<LAN IP>`:8743. On a CONT-20 revision, `port in use` (and a failed start saying "stop them first") means something else still holds the port, normally the containers: go back to step 1.

   Re-enable `Personal Health Storage` and `Personal Health Backup` only if they were enabled before step 8, only after the containers are stopped, and only with the lead. They use the same Compose project name as the platform. On a CONT-20 revision the Storage task's `scripts.local_storage start` refuses (exit 1, nothing changed) while the platform's containers or volumes exist in the project. At the tag it does not refuse: it would recreate `postgres` and `qdrant` with the old settings, then fail its own check on the stopped platform containers.
4. Check that the dashboard shows the pre-cutover data, and that the legacy hashes are unchanged (step 15.3).
5. Records received or edited after step 14 are not in SQLite. The owner re-sends those iPad dates and re-adds any new documents (risk RC6).
6. The old python firewall rule is still in place. Remove the Docker rule if wanted: `Remove-NetFirewallRule -DisplayName "Personal Health receiver (Docker)"` (administrator).

**Closing the window** (owner, after decision C4): unregister the four tasks with `.\scripts\register_local_health.ps1 -Uninstall`, and remove the legacy python firewall rule for 8743 as administrator with `Remove-NetFirewallRule -DisplayName <legacy rule name>`. Deleting the legacy profile and the legacy archive is the owner's own decision.

## After the cutover: scanned-PDF agreement mode

The cutover leaves it off (`PHI_OCR_ENGINE=none`): scanned PDFs are entered by hand. To turn on Tesseract with the two-reading AI check ([CONTAINER_PLATFORM §8](../architecture/CONTAINER_PLATFORM.md#8-scanned-pdf-ocr-and-page-rendering-in-the-container), OCR_AGREEMENT), once OCR-AGREE-12 has passed G2 and the owner agrees, set `PHI_OCR_ENGINE=tesseract` in `%LOCALAPPDATA%\PersonalHealth\platform.env` and, in a window with `PHI_REV`, `PHI_CHECKOUT` and `$dcLive` set as in step 4 for the **running** revision, run `docker compose @dcLive up -d --no-deps --wait dashboard`. Expected: only `dashboard` is recreated and reports `Healthy`, exit 0; `docker compose @dcLive exec dashboard printenv PHI_OCR_ENGINE` prints `tesseract`. A restart from `/system` is not enough, because it keeps the container's old settings. To turn it off, set `none` and run the same command; documents already read by Tesseract keep their rows by hand.

## Measured in rehearsal

CONT-17, final run on 13 December 2026, on this PC (32 GB of RAM; Docker Desktop 29.1 with 16 GB and 14 CPUs), with `tests/integration/platform/test_migration_rehearsal.py`.

- **Code.** The images were built from the working tree with every import and verification fix, including the chunked verification (100 days per scan).
- **PostgreSQL.** It ran with its default `max_locks_per_transaction=64` (`PHI_REHEARSAL_PG_SETTING`, confirmed with `SHOW` on the rehearsal server), so the run proves the code fix without the 256 margin. Its memory limit was the new 2 GB.
- **Data.** Synthetic data only, in a throwaway Compose project with its own ports and volumes, removed afterwards.

**Profile.** The legacy stores filled through their own write paths, plus 2 000 000 Apple samples covering 11 December 2024 to 12 December 2026. They were sent as 100 Health Auto Export uploads and stored as 2 000 000 records and 2 000 000 archived originals. Profile size 1.54 GB.

| Runbook step | Seconds | Minutes |
|---|---:|---:|
| 6. Build (before downtime; base layers cached) | 9 | 0.2 |
| 9. Start with the overlay | 18 | 0.3 |
| 10. Recovery key (automated; allow 5 minutes for the owner) | 8 | 0.1 |
| 11.1 Legacy backup | 49 | 0.8 |
| 11.2 Dry run | 80 | 1.3 |
| 11.3 Apply | 430 | 7.2 |
| 12. Verify | 278 | 4.6 |
| 13. Backup and restore drill | 101 | 1.7 |
| 14. Start without the overlay | 16 | 0.3 |
| **Downtime, steps 9 to 14** | **981** | **16.3** |

The measured total was 1 102 seconds. It also included three checks a real cutover does not run, which the table leaves out:

- an apply cancelled after 20 seconds and then resumed;
- a second dry run that had to refuse a non-empty target;
- a key-copy check with a synthetic key.

The whole test, including building the 2 million-sample profile (334 s), took 25 minutes.

**Results.**

- Every job ended `succeeded` with exit 0, and verification found every unit equal.
- The cancelled apply ended `cancelled` and rolled back; the next apply completed.
- The second dry run refused with `target_not_empty` for all six stores (exit 3).
- The synthetic key copy printed `stored` and `unreachable` (exit 2, with the egress proxy stopped on purpose). The key appeared in no log.
- After step 14, one upload through the relay stored 1 record, and the same upload again stored 0.
- All 20 legacy files kept their SHA-256.
- After `stop`, the host-mode store read the legacy profile exactly as before.

**Peak memory.** Docker's figures, sampled every 5 seconds, so a shorter peak can be missed:

| Service | Peak | Limit | Share |
|---|---:|---:|---:|
| Health worker, covering verification, which holds 100 days of the window at a time | 0.91 GB | 2 GB | 42 % |
| PostgreSQL | 1.51 GB | 2 GB | 70 % |

PostgreSQL used more than in the earlier runs (1.32 GB under the old 1.5 GB limit). Its figure may include some of the server's file cache, which grows to fill a higher limit. Both peaks grow with the Apple history. A history much larger than 2 million samples needs a memory check before the cutover.

**How it scales.** Apply takes about 0.22 seconds and verification about 0.14 seconds per thousand Apple samples. The legacy backup and the dry run grow with the profile's size on disk (1.54 GB here).

**Defect found and fixed.** The first 2 million run, with the code as it was then, failed at the apply with `apple:storage-error:53200` (out of shared memory) after 337 seconds. The Apple replay kept every batch in one transaction, and each batch created and dropped temporary tables, whose locks were held until the transaction ended. The verification also re-read the whole Apple store for each of 400 days, which took 1 hour 42 minutes at 2 million samples (a run with `max_locks_per_transaction=1024`, downtime 1 hour 58 minutes). The code now reuses the temporary tables and verifies in one pass. `compose.platform.yaml` also sets `max_locks_per_transaction=256` as margin; that setting was not rehearsed separately, because it only adds headroom. For headroom, the PostgreSQL memory limit in `compose.platform.yaml` also went from 1.5 GB to 2 GB. The restore-drill server keeps its own 1 GB.

## Differences from §9.4

This runbook follows CONTAINER_PLATFORM §9.4 and §9.5 with these changes, found while rehearsing against the code:

| §9.4 / §9.5 says | This runbook does | Why |
|---|---|---|
| Step 6 runs `up -d --build` inside the downtime | Builds in step 6 here, before the downtime, and starts without `--build` | The build changes nothing that runs, so it need not count as downtime |
| Compose lines are abbreviated (`docker compose exec ...`, `docker compose -f compose.platform.yaml stop`) | Every line names `--env-file`, the compose files and sets `PHI_REV` and `PHI_CHECKOUT` (`$dc`, `$dcLive`) | A bare `docker compose` from the checkout reads the synthetic `compose.yaml`, which has no `health-worker`, and Compose refuses `compose.platform.yaml` without the two variables |
| No recovery-key step before step 11 | Step 10: the owner confirms the recovery key on `/system` first | Without it, `backup.manual` and `backup.restore_drill` end `partial` with `envelope_absent`, so step 11's "both succeeded" cannot be met |
| Nothing checks the legacy `storage\secrets\backup-key` | Step 5 checks it is present | `init` treats it as a required legacy secret and refuses with `legacy_missing` |
| Nothing checks `%LOCALAPPDATA%\PersonalHealthResearch` | Step 5 checks it exists | The overlay bind-mounts it with `create_host_path: false`, so a missing folder stops `up` |
| Step 4 stops and disables the tasks | Uses `.\health stop -Only dashboard,receiver,storage`, then disables | The task's launcher can leave its python process behind; the health command stops it. Mobile is left alone |
| Step 10 key copy names `openrouter-lab-key` | Same name, with the exact one-line filter of the `OPENROUTER_API_KEY` line | The CLI accepts `openrouter-lab-key` or `openrouter-lab`; `.env` names the key `OPENROUTER_API_KEY` |
| §9.5 rollback starts the tasks with `Start-ScheduledTask` | `.\health -Legacy start -Only dashboard,receiver` (`.\health start ...` at the tag), and Storage and Backup only if they were enabled before | The health command waits for the ports and says when the containers still hold them; the Storage task uses the same Compose project name as the platform |
| §9.4 downtime estimate 30–90 minutes | The measured figure above (about 21 minutes, plan for 45) | See [Measured in rehearsal](#measured-in-rehearsal) |
