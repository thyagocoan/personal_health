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
