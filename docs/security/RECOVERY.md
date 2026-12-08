# Synthetic backup and isolated restore

Use the active settings home on an encrypted drive. Retain the settings, object key, backup key and ledger key securely and separately from portable backup copies. The current canonical ledger and its independently mounted head are required for a restore. Keep both outside data snapshots and app backup tooling. Rolling back the ledger and head together defeats local freshness detection. A separate independently versioned recovery anchor and owner-approved retention policy are required before any real-data use.

## Back up

From the repository root, with the active database running:

```powershell
docker compose --env-file $insoleSettings -p personal-health run --rm maintenance python -m api.recovery backup /backups/insole.enc
```

The command writes an encrypted logical archive under the settings home's `backups`. It preserves source UUIDs and hashes and carries a ledger checkpoint. The synthetic archive supports up to 1,000 captures and imports combined and 64 MiB of originals, with a separate bound on the encoded archive. Use a new filename for each backup.

W1 reads v0.1.0 insole-only backups and writes v2 backups containing both insole and wearable imports. Use the W1 runtime to restore an older backup with the current deletion ledger. The v0.1.0 runtime refuses a directory that has started writing wearable originals and cannot interpret wearable tombstones. Preserve the newer store and the current ledger and head throughout recovery.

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

Verify a retained session UUID and source digest and confirm a known deleted UUID remains absent. If restoration fails, keep the target offline and retain the original active storage. Missing or stale ledger controls require preservation of the target for diagnosis; avoid substituting a backup-era ledger. The runbook does not replace the separate authorization required for real records or release.
