# ADR-011 Structured synthetic record lifecycle

**Status** Implemented for synthetic records. G2 and merge evidence are tracked on the PR.

PostgreSQL stores a bounded encrypted snapshot with its revision count and integrity
manifest. Each logical UUID sits in a typed resource family and maps to a separate
deletion-ledger UUID. Feature routes validate and normalize their own data. The
shared repository requires an expected revision for updates and permits an exact
retry of the immediately preceding write. It retains up to 20 revisions and
512 KiB of canonical JSON per record.

The same authenticated canonical deletion ledger covers workspace records, wearables
and insoles. Delete publishes the tombstone before purging. Backups with workspace
records use envelope version 3. The current reader also accepts existing versions
1 and 2. The first record write updates the encrypted storage compatibility
marker so an older runtime refuses the mixed store before serving or backing it up.
Roll back by restoring a compatible pre-upgrade backup into an isolated target
after verifying the ledger and compatibility. Older runtimes must never open the
active mixed store.

The `synthetic` flag declares the approved fixture scope. It is not clinical consent
or a rights assertion. Real-record access, retention, and processing remain gated.
