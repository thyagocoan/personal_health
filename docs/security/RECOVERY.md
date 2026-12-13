# Synthetic backup and isolated restore

Use the active settings home on an encrypted drive. Retain the settings, object key, backup key and ledger key securely and separately from portable backup copies. The current canonical ledger and its independently mounted head are required for a restore. Keep both outside data snapshots and app backup tooling. Rolling back the ledger and head together defeats local freshness detection. A separate independently versioned recovery anchor and owner-approved retention policy are required before any real-data use.

## Back up

From the repository root, with the active database running:

```powershell
docker compose --env-file $insoleSettings -p personal-health run --rm maintenance python -m api.recovery backup /backups/insole.enc
```

The command writes an encrypted logical archive under the settings home's `backups`. It preserves source UUIDs and hashes and carries a ledger checkpoint. The synthetic archive supports up to 1,000 captures and imports combined and 64 MiB of originals, with a separate bound on the encoded archive. Use a new filename for each backup.

The current runtime reads v1 insole-only and v2 mixed insole/wearable backups. It
writes v3 when the archive contains encrypted workspace revision history. Use the
current runtime and canonical ledger for a mixed restore. An older runtime refuses
an active store with the new record marker and cannot interpret record tombstones.
Preserve the newer store and the current ledger and head throughout recovery.

## Restore

Stop the active application before cutover. A distinct Compose project and empty data directory provide the verification environment. Do not boot its API or dashboard until restore succeeds.

```powershell
docker compose --env-file $insoleSettings -p personal-health down
python -B scripts/create_local_settings.py --home $insoleHome --restore-target --port 3001
$insoleRestore = Join-Path $insoleHome 'restore.env'
docker compose --env-file $insoleRestore -p personal-health-restore up -d --wait db
docker compose --env-file $insoleRestore -p personal-health-restore run --rm maintenance python -m api.recovery restore /backups/insole.enc --isolated
# Only after a successful restore:
docker compose --env-file $insoleRestore -p personal-health-restore up -d --wait api web
```

Verify a retained session UUID, source digest, and retained workspace revision.
Confirm each deleted UUID stays absent and its former revision cannot be exported.
If restoration fails, keep the target offline and retain the original active
storage. A missing or stale ledger requires investigation with the current ledger
and head. Real records and release require separate authorization.

## Recovery key reset (container platform)

The `/system` page has no login. A program running on this computer could therefore reveal and confirm the first recovery key before you do. After that, `/system` refuses a new key unless you type the current one, which you would not have. The reset below is how you take the key back. It works only from a terminal with `docker compose exec`, never from the web.

### Before either command

Run these commands in PowerShell from the checkout root. Every command must name the platform's compose file and settings file. A bare `docker compose exec health-worker ...` reads the checkout's default `compose.yaml`, which is the synthetic workspace and has no `health-worker`, so it fails with "no such service". Set the two variables first, as for the start command in [CONTAINER_PLATFORM §10.1](../architecture/CONTAINER_PLATFORM.md#101-the-one-unavoidable-command). Compose refuses to read `compose.platform.yaml` without them:

```powershell
$env:PHI_REV = git rev-parse --short=12 HEAD
$env:PHI_CHECKOUT = (Get-Location).Path
```

`exec` runs inside the health worker that is already running. It does not build, recreate or restart anything, so `PHI_REV` only has to be set. If the checkout has moved on since the last update, set it to the revision `/system` shows instead. Docker Desktop must be running and the health worker must be up.

### Check the current key

```powershell
docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml exec health-worker python -m api.platform.cli recovery status
```

It prints whether a key is active, whether an issuance is pending, when the active key was issued and the first 8 characters of its fingerprint. It never prints the key.

### Reset the key

```powershell
docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml exec health-worker python -m api.platform.cli recovery reset --confirm "reset recovery key"
```

Without that exact phrase the command refuses and changes nothing. With it, the health worker runs the `recovery.revoke` job. The job:

- cancels any request to show or confirm a recovery key that the health worker has not started yet. On `/system` those requests end as refused with `recovery_reset`;
- deletes the active and the pending recovery public keys;
- deletes any recovery key still waiting to be shown on `/system`;
- notes the reset, so that confirming the next key also takes a backup set;
- writes a `recovery_key_reset` line in the job log.

If the job cannot reach the operations database, it stops with `ops_unavailable` before it changes anything. Run it again once the database is back.

It does not change your data, your other secrets or any backup file. Once the health worker reports no active key, `/system` sets the recovery key step back to "to do".

### What happens to existing backups

Each backup set's key envelope is sealed to the recovery key that was active when the set was taken. The reset cannot re-seal those sets.

- **Older sets still open, but only with the old recovery key.** If the old key was not yours, you cannot restore their sealed content (documents, Apple originals, Ask me turns, journal entries). Their database dumps still open with `backup-key` as before. The restore drill reports them as sealed to a different key.
- **Sets taken after the reset and before you confirm a new key have no key envelope.** They cannot restore sealed content after a Docker reset.
- **Confirming the new key takes a backup set at once**, sealed to the new key, as replacing a key does. Retention removes older sets after 4 weeks.

Whoever holds the old key and can read the backup folder can still open the key envelope of an older set. The reset does not change that. Deleting those sets is your decision. Nothing deletes them automatically before retention does.

### Owner steps

1. Set the two variables, then run `recovery reset` as shown above. It prints `"state": "succeeded"` and exits with 0.
2. Wait about a minute, then reload `/system`. The recovery key step offers a new key.
3. Press **Show recovery key**, write the key down and retype it to confirm, as at first set-up.
4. Check that your confirmation succeeded. If it failed, or `/system` showed an active key before you confirmed, someone else may have taken the new key. Start again at step 1.
5. Run `recovery status` and check that the issue time matches when you pressed **Show recovery key**.
6. On `/system`, check that a new backup set appeared within a few minutes of your confirmation. If it did not (for example, the backup folder was full), press **Back up now**.
