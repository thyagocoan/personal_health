# Local storage: PostgreSQL and Qdrant for the companion

**Status** Proposed · 11 December 2026 — awaiting owner approval (G1). Decision record: [ADR-015](../adr/015-postgresql-qdrant-local-storage.md).
**Base** `58bef77` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December.
**Scope** The local companion that holds real data: `sync_store.py`, `personal_clinical.py`, `personal_profile.py`, their routes and scripts. The synthetic workspace (`storage.py`, `schema.sql`, `compose.yaml`) and the mobile container (`mobile_health.py`) are not changed.

Conventions: `<profile>` is the private profile directory, by default `%LOCALAPPDATA%\PersonalHealthSync`. Sizes and timings are estimates until STORAGE-09 measures them. DDL here is illustrative; the migration files are authoritative once written.

Parts that follow code still being edited on 11 December are marked **(in flight)**: the cross-check and egress methods in `personal_clinical.py`, `panel_crosscheck.py`, `exam_reference.py` and `scripts/reset_local_health.py`.

## 1. Runtime topology

### 1.1 Components

| Component | Runs as | Bind | Port | Storage | Notes |
|---|---|---|---|---|---|
| `postgres` | Docker, project `personal-health-local`, file `compose.local-health.yaml` | `127.0.0.1` | 5442 → 5432 | volume `personal-health-local-pgdata` | `postgres:17-alpine@sha256:742f40ea…2193`, the digest already pinned in `compose.yaml`. `restart: unless-stopped`. |
| `qdrant` | same project | `127.0.0.1` | 6343 → 6333 (HTTP). gRPC 6334 not published. | volumes `personal-health-local-qdrant`, `…-qdrant-snapshots` | `qdrant/qdrant:v1.20.2@sha256:f6076510…5277`, the digest recorded in [PUBLIC_EVIDENCE.md](PUBLIC_EVIDENCE.md). No `depends_on` in either direction. |
| Dashboard | host Python, sign-in task `Personal Health Dashboard` | `127.0.0.1` | 3110 | — | Unchanged binding, Host and Origin checks. |
| Receiver | host Python, sign-in task `Personal Health Receiver` | LAN address in `profile.json` | 8743, TLS | `<profile>\spool\` | Unchanged token, TLS and subnet check. |
| Storage task | new sign-in task `Personal Health Storage` | — | — | — | Waits for the Docker engine, then `docker compose … up -d --wait`. |
| Backup task | new daily task `Personal Health Backup` | — | — | backup root | Section 6. |

Both digests come from files in this repository and were not re-checked against the registries; STORAGE-01 verifies them before first use. Ports below 49152 avoid the Windows dynamic range that Hyper-V reserves; STORAGE-01 checks `netsh interface ipv4 show excludedportrange protocol=tcp`.

PostgreSQL settings passed on the command line: `shared_buffers=256MB`, `max_connections=30`, `max_wal_size=512MB`, `log_statement=none`, `log_min_duration_statement=-1`, `log_parameter_max_length=0`, `log_parameter_max_length_on_error=0`. The cluster is initialised with `--data-checksums --auth-host=scram-sha-256`. Qdrant runs with `QDRANT__TELEMETRY_DISABLED=true` and an API key. Both services set `dns: [127.0.0.1]`, as `compose.yaml` does, and use the `local` log driver capped at 10 MB.

Named volumes live inside Docker Desktop's WSL2 disk on the Windows system drive. That drive's encryption is what protects the typed columns at rest.

### 1.2 Database roles

| Role | Used by | Rights |
|---|---|---|
| `postgres` | container init, `pg_dump` over the container's local socket | Superuser. Its password is never used from the host. |
| `phi_migrator` | migration runner, reset | Owns database `phi_local` and schema `health`. DDL. |
| `phi_app` | dashboard, receiver, scripts | `SELECT, INSERT, UPDATE, DELETE` on data tables. On `egress_log`: `SELECT, INSERT` and `UPDATE` of the completion columns only. No DDL, no `TRUNCATE`. |

Roles are created once by `infrastructure/local-health/init-roles.sh` when the volume is first initialised, following the pattern of `infrastructure/init-database.sh`. `CONNECT` is revoked from `PUBLIC`.

### 1.3 Configuration

Nothing is added to the checkout `.env`. Everything lives in the profile directory, which the code already refuses to place inside the checkout.

| Item | Location | Read by |
|---|---|---|
| `PHI_LOCAL_PG_PORT`, `PHI_LOCAL_QDRANT_PORT`, `PHI_LOCAL_SECRET_ROOT`, `PHI_LOCAL_BACKUP_ROOT` | `<profile>\storage\compose.env` | Compose through `--env-file` |
| `postgres-admin-password`, `migrator-password`, `app-password` | `<profile>\storage\secrets\` | Compose secrets; host processes read the two role passwords |
| `qdrant-api-key`, `qdrant-read-key` | `<profile>\storage\secrets\` | Compose; later the indexing job and the query path |
| `backup-key` (32 random bytes) | `<profile>\storage\secrets\` | backup and restore only |
| Host, port, database name, Qdrant URL | `<profile>\storage\storage.json` | host processes |
| `store-key`, `upload-token`, certificates, `profile.json` | `<profile>\` | unchanged |
| `PHI_TEST_DATABASE_URL` | process environment in tests and CI only | test harness |

`python -m scripts.local_storage init` creates `storage\` once, refuses to overwrite it and prints no secret. The three `*.sqlite3` files and their side files are never opened by the PostgreSQL code path.

Keys are derived from `store-key` with the existing `hmac.digest(root, purpose, "sha256")` pattern and new purpose labels, so no key is shared with the SQLite stores: `pg archive encryption v1`, `pg archive identity v1`, `pg clinical content v1`, `pg clinical identity v1`, `upload spool v1`, `pg key check v1`.

### 1.4 Start-up at Windows sign-in

Docker Desktop must have **Start Docker Desktop when you sign in** enabled. The engine is typically ready 30–90 seconds after the two application tasks start.

1. Dashboard and receiver start immediately. Constructing a store opens no connection; the pool opens in the background.
2. The storage task polls `docker info` every 5 seconds for up to 10 minutes, then runs `docker compose --env-file <profile>\storage\compose.env -p personal-health-local -f compose.local-health.yaml up -d --wait`. This also restarts containers that were stopped by hand.
3. On its first successful connection each application runs the start-up verification in 1.5 and the receiver drains its spool.

| Situation | Dashboard | Receiver |
|---|---|---|
| Database not reachable | Pages and scripts load. `/v1/…` data routes return `503 {"detail": "Local storage unavailable", "storage": "starting"}` with `Retry-After: 5`. The UI shows "The database is starting. Docker Desktop may still be loading." and retries with back-off. | Authenticates, parses and validates the upload exactly as today, then writes it to the spool and returns `202` with the usual counts, `"stored": 0` and `"queued": true`. |
| Schema behind or drifted | `503`, `"storage": "schema_behind"`. Message names the migrate command. | Spools. |
| `store-key` does not match the database | `503`, `"storage": "key_mismatch"`. | `503`. Nothing is spooled. |
| Identity row missing or `data_class <> 'real'` | `503`, `"storage": "wrong_database"`. | `503`. |
| Spool full (64 files or 256 MiB) | — | `503` with `Retry-After`. |

The `storage` field is additive; the existing `detail` text is unchanged. Only `starting` and a full spool send `Retry-After`: the other reasons need the owner to act, so a client is not told when to retry (`LocalStorageUnavailable.headers()` follows this).

**Spool.** One file per upload in `<profile>\spool\`, named by UTC receipt time and a random suffix, written with `fsync` and an atomic rename. Content is AES-256-GCM over `{route, received_at, body}` with the spool key. While the spool is non-empty every new upload is appended to it, so arrival order is preserved. A drain thread replays files oldest first through the normal `save` path, re-validating daily totals against the recorded receipt time, and deletes each file after its transaction commits. Replays are idempotent (section 4.4). The batch row records `received_at` from the spool and `spooled = true`.

### 1.5 Health checks

| Check | How |
|---|---|
| `postgres` container | `pg_isready -h 127.0.0.1 -U phi_app -d phi_local` |
| `qdrant` container | TCP connect to 6333 from inside the container; from the host `GET /readyz` |
| Application start-up | Schema version equals the newest migration file and checksums match; `health.local_store_identity.data_class = 'real'`; `key_check` decrypts with the profile key |
| Owner command | `python -m scripts.local_storage status` prints connection, schema version, key check, row counts per table, spool depth, newest backup and its age. No values. |

## 2. Relational schema

Database `phi_local`, schema `health`. Times are `timestamptz`. Because several rules depend on the offset a record was written with (a daily total belongs to the date in its own offset), each stored instant carries its original offset in minutes. Returning `start_at` at that offset reproduces the ISO string the stores return today.

### 2.1 Foundation — `0001_foundation.sql`

```sql
CREATE TABLE health.local_store_identity (
    singleton   boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL CHECK (data_class IN ('real', 'test')),
    key_check   bytea NOT NULL,              -- AES-GCM marker, AAD = instance_id
    created_at  timestamptz NOT NULL DEFAULT now()
);
```

The row is written by `scripts.local_storage init`, not by a migration, so the same migrations serve the real database and test databases. The synthetic workspace database has no such table and is refused.

### 2.2 Apple Health — `0002_apple_health.sql`

```sql
CREATE TABLE health.provider (provider_id smallint PRIMARY KEY, name text NOT NULL UNIQUE);  -- 1 apple, 2 strava
CREATE TABLE health.metric   (metric_id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                              name text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9_]{0,99}$'));
CREATE TABLE health.unit     (unit_id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                              label text NOT NULL UNIQUE CHECK (char_length(label) BETWEEN 1 AND 200));
CREATE TABLE health.source   (source_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                              label text NOT NULL UNIQUE CHECK (char_length(label) BETWEEN 1 AND 200));

CREATE TABLE health.upload_batch (
    batch_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider_id  smallint NOT NULL REFERENCES health.provider,
    route        text NOT NULL CHECK (route IN ('detail', 'daily', 'backfill')),
    received_at  timestamptz NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT now(),
    received     integer NOT NULL CHECK (received >= 0),
    stored       integer NOT NULL CHECK (stored >= 0),
    projected    integer NOT NULL CHECK (projected >= 0),
    unprojected  integer NOT NULL CHECK (unprojected >= 0),
    conflicts    integer NOT NULL DEFAULT 0,
    samples_new  integer NOT NULL DEFAULT 0,
    sleep_new    integer NOT NULL DEFAULT 0,
    workouts_new integer NOT NULL DEFAULT 0,
    archive_new  integer NOT NULL DEFAULT 0,
    labels_new   integer NOT NULL DEFAULT 0,
    spooled      boolean NOT NULL DEFAULT false
);

CREATE TABLE health.health_sample (
    sample_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,   -- arrival order
    start_at         timestamptz NOT NULL,
    end_at           timestamptz,
    value            double precision NOT NULL CHECK (value BETWEEN -1e12 AND 1e12),
    minimum          double precision,
    maximum          double precision,
    batch_id         bigint NOT NULL REFERENCES health.upload_batch,
    source_id        integer REFERENCES health.source,                  -- NULL when the sample names none
    provider_id      smallint NOT NULL REFERENCES health.provider,
    metric_id        smallint NOT NULL REFERENCES health.metric,
    unit_id          smallint NOT NULL REFERENCES health.unit,
    start_offset_min smallint NOT NULL CHECK (start_offset_min BETWEEN -1439 AND 1439),
    end_offset_min   smallint,
    dedupe_key       bytea NOT NULL CHECK (octet_length(dedupe_key) = 32),
    CHECK (end_at IS NULL OR end_at >= start_at),
    CHECK ((end_at IS NULL) = (end_offset_min IS NULL)),
    CHECK ((minimum IS NULL) = (maximum IS NULL))
);
CREATE UNIQUE INDEX health_sample_dedupe ON health.health_sample (dedupe_key);
CREATE INDEX health_sample_series ON health.health_sample (provider_id, metric_id, start_at DESC, sample_id);

CREATE TABLE health.sleep_segment (
    segment_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    start_at         timestamptz NOT NULL,
    end_at           timestamptz NOT NULL,
    batch_id         bigint NOT NULL REFERENCES health.upload_batch,
    source_id        integer REFERENCES health.source,
    provider_id      smallint NOT NULL REFERENCES health.provider,
    stage            text NOT NULL CHECK (stage IN ('awake','asleep','in_bed','core','rem','deep','unspecified')),
    start_offset_min smallint NOT NULL,
    end_offset_min   smallint NOT NULL,
    dedupe_key       bytea NOT NULL UNIQUE CHECK (octet_length(dedupe_key) = 32),
    CHECK (end_at > start_at)
);
CREATE INDEX sleep_segment_time ON health.sleep_segment (provider_id, end_at);

CREATE TABLE health.apple_archive_record (
    archive_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    section     text NOT NULL CHECK (section IN ('metrics','workouts','stateOfMind','medications',
                    'symptoms','cycleTracking','ecg','heartRateNotifications')),
    start_at    timestamptz,                                   -- when the record carries one
    batch_id    bigint NOT NULL REFERENCES health.upload_batch,
    content_key bytea NOT NULL UNIQUE CHECK (octet_length(content_key) = 32),  -- keyed digest of the payload
    payload_enc bytea NOT NULL                                 -- nonce || AES-256-GCM(JSON), AAD = content_key
);
ALTER TABLE health.apple_archive_record ALTER COLUMN payload_enc SET STORAGE EXTERNAL;
CREATE INDEX apple_archive_section ON health.apple_archive_record (section, archive_id);
CREATE INDEX apple_archive_events  ON health.apple_archive_record (section, start_at) WHERE section <> 'metrics';

CREATE TABLE health.workout (
    workout_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider_id       smallint NOT NULL REFERENCES health.provider,
    external_id       text NOT NULL CHECK (char_length(external_id) BETWEEN 1 AND 200),
    name              text NOT NULL,
    start_at          timestamptz NOT NULL,
    end_at            timestamptz NOT NULL,
    start_offset_min  smallint NOT NULL,
    end_offset_min    smallint NOT NULL,
    duration_seconds  double precision NOT NULL CHECK (duration_seconds > 0),
    source_id         integer REFERENCES health.source,
    content_hash      bytea NOT NULL CHECK (octet_length(content_hash) = 32),
    archive_id        bigint REFERENCES health.apple_archive_record ON DELETE SET NULL,
    batch_id          bigint NOT NULL REFERENCES health.upload_batch,
    UNIQUE (provider_id, external_id),
    CHECK (end_at > start_at)
);
CREATE INDEX workout_time ON health.workout (provider_id, start_at DESC, workout_id);

CREATE TABLE health.workout_conflict (
    workout_id     bigint PRIMARY KEY REFERENCES health.workout ON DELETE CASCADE,
    first_batch_id bigint NOT NULL REFERENCES health.upload_batch,
    last_batch_id  bigint NOT NULL REFERENCES health.upload_batch
);

CREATE TABLE health.daily_total_label (
    rank      bigint PRIMARY KEY CHECK (rank <> 0),            -- > 0 daily route, arrival order; < 0 backfilled
    sample_id bigint NOT NULL UNIQUE REFERENCES health.health_sample,
    target    text NOT NULL CHECK (target IN ('steps','active_energy_kcal','basal_energy_kcal',
                  'exercise_minutes','distance_km')),
    local_day date,                                            -- the date the total names in its own offset;
                                                               -- NULL when it does not start at local midnight
    batch_id  bigint NOT NULL REFERENCES health.upload_batch
);
CREATE INDEX daily_total_label_day ON health.daily_total_label (local_day, target, rank DESC);

CREATE TABLE health.sample_stat (
    provider_id  smallint NOT NULL REFERENCES health.provider,
    metric_id    smallint NOT NULL REFERENCES health.metric,
    sample_count bigint NOT NULL,
    max_span     interval NOT NULL DEFAULT '0',                -- longest end_at - start_at seen
    PRIMARY KEY (provider_id, metric_id)
);
CREATE TABLE health.archive_stat (section text PRIMARY KEY, record_count bigint NOT NULL);
```

How each kind of Apple Health data is held:

| Data | Representation |
|---|---|
| Numeric samples | One row in `health_sample`, about 115 bytes. Names, units and sources are small dimension tables. |
| Heart-rate range samples | Same row with `minimum` and `maximum`; `value` is the average. |
| Per-day totals from the `/daily` route | Ordinary `health_sample` rows plus a `daily_total_label` row. They still count in `counts` and `latest`, as today. |
| Label ordering | `rank`. A daily-route label takes `max(rank, 0) + 1` under the store's write lock; a backfilled label takes `min(rank, 0) - 1`. Replaying a labelled reading keeps its first rank. This reproduces `apple_daily_totals.sequence`. |
| Summarised sleep (`sleep_total`) | `health_sample` rows of that metric. |
| Sleep segments | `sleep_segment`. |
| Workouts | `workout` for the summary; the full original (route, series) is the linked `apple_archive_record`. |
| Archive-only categories (state of mind, medications, symptoms, cycle tracking, ECG, heart-rate notifications) | `apple_archive_record` only. Section and start time are readable; the name and content are inside the encrypted payload. |
| Original form of every sample and workout | `apple_archive_record`, one encrypted row each, as today. |
| Upload accounting | `upload_batch`, one row per `save` call. `last_upload` and `last_upload_result` are the newest `detail` or `daily` row for Apple. |
| Workout conflicts | `workout_conflict`; the status count is `count(*)`. |

`sample_stat` and `archive_stat` are updated in the same transaction as the inserts they count. They exist because `counts` and `sections` are part of every status response and would otherwise need a two-million-row aggregate. `status` in the ops CLI recomputes and compares them.

**Partitioning.** Not used. At two million rows the table and its three indexes are about 0.5 GB and every hot query is an index range scan on `(provider, metric, time)`. Revisit when the table passes 20 million rows or 5 GB, or the status budget in 2.6 is missed: range-partition by year on `start_at` through a migration, at which point the primary key and the unique index gain `start_at` and the label's foreign key is rewritten.

### 2.3 Clinical records — `0003_clinical.sql`

```sql
CREATE TABLE health.clinical_document (
    document_id   uuid PRIMARY KEY,                             -- rendered as 32 hex characters
    category      text NOT NULL CHECK (category IN ('lab','request','prescription','imaging','other')),
    title         text NOT NULL CHECK (char_length(title) <= 160),
    document_date date,
    filename      text NOT NULL CHECK (char_length(filename) <= 150),
    media_type    text NOT NULL CHECK (media_type IN ('application/pdf','image/jpeg','image/png')),
    note          text CHECK (char_length(note) <= 600),
    byte_size     integer NOT NULL CHECK (byte_size BETWEEN 1 AND 10485760),
    content_key   bytea NOT NULL UNIQUE,                        -- keyed digest of the file bytes
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX clinical_document_date ON health.clinical_document (document_date DESC NULLS LAST);

CREATE TABLE health.clinical_document_content (
    document_id uuid PRIMARY KEY REFERENCES health.clinical_document ON DELETE CASCADE,
    content_enc bytea NOT NULL                                  -- AAD 'content:<id>', as today
);
ALTER TABLE health.clinical_document_content ALTER COLUMN content_enc SET STORAGE EXTERNAL;

CREATE TABLE health.document_review (
    document_id       uuid PRIMARY KEY REFERENCES health.clinical_document ON DELETE CASCADE,
    extractor_version integer NOT NULL,
    extraction        text NOT NULL CHECK (extraction IN ('review','manual')),
    method            text,
    reason            text,
    detected_kind     text NOT NULL,
    report_markers    boolean NOT NULL DEFAULT false,
    report_date       date,
    detail            jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(detail) = 'object'),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE health.review_candidate (
    document_id     uuid NOT NULL REFERENCES health.document_review ON DELETE CASCADE,
    ordinal         integer NOT NULL CHECK (ordinal >= 0),      -- the index the review API selects by
    exam_key        text,
    name            text NOT NULL,
    value_text      text NOT NULL,
    unit            text NOT NULL DEFAULT '',
    reference_range text,                                       -- as printed
    source_page     integer,
    collection_date date,
    match_key       text NOT NULL,                              -- folded name, value, unit and page
    PRIMARY KEY (document_id, ordinal)
);

CREATE TABLE health.review_request_exam (
    document_id uuid NOT NULL REFERENCES health.document_review ON DELETE CASCADE,
    exam_key    text NOT NULL,
    name        text NOT NULL,
    source_page integer,
    PRIMARY KEY (document_id, exam_key)
);

CREATE TABLE health.lab_result (
    result_id       uuid PRIMARY KEY,
    result_date     date NOT NULL,
    name            text NOT NULL CHECK (char_length(name) <= 160),
    exam_key        text,
    value_text      text NOT NULL CHECK (char_length(value_text) <= 80),   -- as printed or entered
    unit            text NOT NULL DEFAULT '' CHECK (char_length(unit) <= 60),
    reference_range text CHECK (char_length(reference_range) <= 120),      -- as printed
    value_num       double precision,                           -- derived, NULL for wording such as "Negativo"
    reference_low   double precision,                           -- derived from the printed range
    reference_high  double precision,
    document_id     uuid REFERENCES health.clinical_document ON DELETE RESTRICT,
    source_page     integer,
    match_key       text,
    verification    text NOT NULL DEFAULT 'owner' CHECK (verification IN ('owner','machine-checked')),
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX lab_result_identity ON health.lab_result
    (document_id, result_date, name, value_text, unit, reference_range, source_page) NULLS NOT DISTINCT;
CREATE UNIQUE INDEX lab_result_document_match ON health.lab_result (document_id, match_key)
    WHERE document_id IS NOT NULL;
CREATE INDEX lab_result_series ON health.lab_result (exam_key, result_date DESC);
CREATE INDEX lab_result_date   ON health.lab_result (result_date DESC);

CREATE TABLE health.followup_item (
    item_id     uuid PRIMARY KEY,
    origin      text NOT NULL CHECK (origin IN ('owner','request')),
    label       text CHECK (char_length(label) <= 160),
    note        text CHECK (char_length(note) <= 600),
    status      text NOT NULL CHECK (status IN ('requested','discuss','completed')),
    document_id uuid REFERENCES health.clinical_document ON DELETE CASCADE,
    exam_key    text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (document_id, exam_key),
    CHECK ((origin = 'owner' AND label IS NOT NULL AND document_id IS NULL)
        OR (origin = 'request' AND document_id IS NOT NULL AND exam_key IS NOT NULL))
);

CREATE TABLE health.reminder (
    slot          boolean PRIMARY KEY DEFAULT true CHECK (slot),
    next_date     date NOT NULL,
    interval_days integer CHECK (interval_days BETWEEN 1 AND 3660),   -- the recurrence
    uid           uuid NOT NULL,
    sequence      integer NOT NULL DEFAULT 0 CHECK (sequence >= 0),
    stamped_at    timestamptz NOT NULL
);
```

Notes that decide behaviour:

- **Results and documents become two tables.** Today both are rows of `entries`. `ON DELETE RESTRICT` on `lab_result.document_id` is the existing "This document is linked to a reviewed result" 409.
- **Review.** Header fields are typed. `detail` holds the rest of the extractor's output verbatim (`exam_groups`, `exams` and any key added later), so the store returns exactly what the extractor produced. Candidates are rows because the review API selects them by index and results match them by content.
- **Approved** is `lab_result.match_key = review_candidate.match_key` within a document. `match_key` is `_result_key` computed in Python, since the folding rules live there. It survives a refreshed review, as today.
- **Derived numeric columns** are filled at write time by `panel_crosscheck.numeric_value` and `parse_reference`. `/panels` keeps computing from the printed text, so its payload cannot drift; the columns are for SQL and the timeline. A change to those parsers needs a migration that recomputes them. **(in flight)**
- **Checklist.** Request-derived items stay computed from `review_request_exam` for documents filed as `request`, including the single "Review this test request" placeholder. `followup_item` stores owner items and the saved status of derived items, with the same deterministic identifier. Recurrence exists only on the reminder (`interval_days`); the code read on 11 December has none on checklist items, so none is added.

### 2.4 Cross-check and egress — `0004_crosscheck.sql` (in flight)

Shapes follow `record_crosscheck`, `log_egress` and `finish_egress` as read on 11 December. Re-read them before writing this file.

```sql
CREATE TABLE health.document_crosscheck (               -- one per document, replaced by each run
    document_id     uuid PRIMARY KEY REFERENCES health.clinical_document ON DELETE CASCADE,
    checked_at      timestamptz NOT NULL,
    model           text NOT NULL,
    model_requested text NOT NULL,
    provider_policy jsonb NOT NULL,
    pages_sent      integer[] NOT NULL,
    pages_total     integer NOT NULL,
    date_resolution jsonb NOT NULL,                      -- {status, local, model, used}
    date_used       date,
    imported        integer NOT NULL,
    pending         integer NOT NULL,
    counts          jsonb NOT NULL,
    unrecognised    jsonb NOT NULL DEFAULT '[]'
);
CREATE TABLE health.crosscheck_item (
    document_id   uuid NOT NULL REFERENCES health.document_crosscheck ON DELETE CASCADE,
    ordinal       integer NOT NULL,
    exam_key      text,
    name          text,
    page          integer NOT NULL,
    outcome       text NOT NULL CHECK (outcome IN ('agree','value_mismatch','unit_mismatch','local_only','model_only')),
    local_value   text, local_unit text,
    model_value   text, model_unit text,
    duplicate     boolean NOT NULL DEFAULT false,
    date_mismatch boolean NOT NULL DEFAULT false,
    saved         boolean NOT NULL DEFAULT false,
    PRIMARY KEY (document_id, ordinal)
);
CREATE TABLE health.egress_log (
    egress_id       uuid PRIMARY KEY,
    started_at      timestamptz NOT NULL,
    document_id     uuid NOT NULL,                        -- no foreign key: the record outlives the document
    document_title  text,
    model           text NOT NULL,
    pages           integer[] NOT NULL,
    page_count      integer NOT NULL,
    provider_policy jsonb NOT NULL,
    status          text NOT NULL,                        -- 'started', 'completed' or a failure reason
    requests        integer NOT NULL DEFAULT 0,
    counts          jsonb,
    finished_at     timestamptz
);
REVOKE ALL ON health.egress_log FROM phi_app;
GRANT SELECT, INSERT ON health.egress_log TO phi_app;
GRANT UPDATE (status, requests, model, counts, finished_at) ON health.egress_log TO phi_app;
```

### 2.5 Profile — `0005_profile.sql`

```sql
CREATE TABLE health.owner_profile (
    slot          boolean PRIMARY KEY DEFAULT true CHECK (slot),
    display_name  text CHECK (char_length(display_name) <= 160),
    date_of_birth date CHECK (date_of_birth >= DATE '1900-01-01'),
    location      text CHECK (char_length(location) <= 160),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE health.body_measurement (                    -- history; one row per change
    measurement_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind           text NOT NULL CHECK (kind IN ('weight_kg','height_cm')),
    value          double precision,                      -- NULL records that the owner cleared it
    recorded_at    timestamptz NOT NULL,
    CHECK (value IS NULL OR (kind = 'weight_kg' AND value BETWEEN 0.1 AND 1000)
                         OR (kind = 'height_cm' AND value BETWEEN 20 AND 300))
);
CREATE INDEX body_measurement_latest ON health.body_measurement (kind, recorded_at DESC, measurement_id DESC);
CREATE TABLE health.daily_goal (
    metric     text PRIMARY KEY CHECK (metric IN ('steps','active_energy_kcal','exercise_minutes',
                   'sleep_hours','distance_km','basal_energy_kcal')),
    target     double precision NOT NULL CHECK (target > 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

`ProfileStore.get` returns the same dictionary: the current `weight_kg` and `height_cm` are the newest row of each kind, with `weight_at` and `height_at` from `recorded_at`. A save appends a measurement row only when the value changed, which is today's timestamp rule. Saving a profile with every field empty deletes the profile row, the goals and the measurement history. The three-goal limit stays in the route.

### 2.6 Projection rules

The rules stay in `health_overview.py`. SQL selects the rows a projection can depend on and the existing `HealthOverview` applies the rules to them. All zone arithmetic is done in Python: the store passes day boundaries as UTC instants, so PostgreSQL's time-zone database is never consulted.

| Rule | SQL | Python |
|---|---|---|
| Future-date bound (24 h) | `start_at <= $horizon` in the latest, body and trend queries | Unchanged constant. The cache validity window comes from the newest included and earliest excluded instants returned by Q1. |
| Latest value per metric | Q1, one index probe per metric; ties go to the lower `sample_id`, as arrival order does today | Shapes the `latest` map |
| `counts`, `sections` | `sample_stat`, `archive_stat` | — |
| Snapshot over raw | Q2 returns the label rank with each row, and adds labelled rows by `local_day` | `HealthOverview.add(row, daily_snapshot_order=rank)` decides; newest rank wins |
| Single-source rule, overlap and interval consistency, incomplete days | Q2 supplies every row that touches the window. `max_span` bounds how far back a row that ends inside the window can start, so the look-back is exact | `_total` and `_DailyActivity`, unchanged |
| Wake-day sleep attribution | Segments with `end_at > first_day - 2 days AND start_at < last_day + 2 days` in asleep stages; `sleep_total` rows around the window | `_sleep_sessions`, `_sleep_by_day`, single-source fallback to the summary, unchanged |
| Intraday daily means | Q3 groups by day bucket, metric and unit and returns sum, count and the newest reading | Picks the newest reading's unit, rounds to one decimal |
| Last reading of the day for other trend metrics | Q3 | — |
| Weight history, height, BMI | All weight and height rows up to the horizon (low volume) | `body_values`, unchanged |
| Workouts | `count(*)`, newest seven, per-day counts by bucket | — |
| ECG count per day | `apple_archive_record` where `section = 'ecg'`, by bucket | The 256-record and 8 MiB omission rule is retired; nothing is decrypted |

Main status queries, run in one `REPEATABLE READ, READ ONLY` transaction:

```sql
-- Q0  change token for the in-process projection cache
SELECT (SELECT max(batch_id) FROM health.upload_batch),
       (SELECT (max(rank), min(rank), count(*)) FROM health.daily_total_label);

-- Q1  counts, latest reading and the next future reading per metric
SELECT m.name, st.sample_count, l.start_at, l.start_offset_min, l.value, l.unit, l.source, f.next_future
FROM health.sample_stat st
JOIN health.metric m USING (metric_id)
LEFT JOIN LATERAL (
    SELECT s.start_at, s.start_offset_min, s.value, u.label AS unit, src.label AS source
    FROM health.health_sample s
    JOIN health.unit u USING (unit_id)
    LEFT JOIN health.source src USING (source_id)
    WHERE s.provider_id = st.provider_id AND s.metric_id = st.metric_id AND s.start_at <= $horizon
    ORDER BY s.start_at DESC, s.sample_id
    LIMIT 1) l ON true
LEFT JOIN LATERAL (
    SELECT min(s.start_at) AS next_future
    FROM health.health_sample s
    WHERE s.provider_id = st.provider_id AND s.metric_id = st.metric_id AND s.start_at > $horizon) f ON true
WHERE st.provider_id = 1;

-- Q2  rows for the five activity totals over the reporting window
SELECT s.sample_id, m.name, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label AS unit, src.label AS source, l.rank
FROM health.health_sample s
JOIN health.metric m USING (metric_id)
JOIN health.unit u USING (unit_id)
LEFT JOIN health.source src USING (source_id)
LEFT JOIN health.daily_total_label l USING (sample_id)
WHERE s.provider_id = 1
  AND ( (s.metric_id = ANY($total_metric_ids)
         AND s.start_at <  $window_end
         AND s.start_at >= $window_start - $max_span
         AND coalesce(s.end_at, s.start_at) >= $window_start)
     OR l.local_day BETWEEN $first_day AND $last_day );

-- Q3  seven-day trend: per day bucket, metric and unit
SELECT m.name, width_bucket(s.start_at, $day_bounds::timestamptz[]) AS day_index, u.label AS unit,
       count(*), sum(s.value),
       (array_agg(s.value    ORDER BY s.start_at DESC, s.sample_id))[1] AS last_value,
       (array_agg(s.start_at ORDER BY s.start_at DESC, s.sample_id))[1] AS last_at
FROM health.health_sample s
JOIN health.metric m USING (metric_id)
JOIN health.unit u USING (unit_id)
WHERE s.provider_id = 1 AND s.metric_id = ANY($trend_metric_ids)
  AND s.start_at >= $window_start AND s.start_at < $window_end AND s.start_at <= $horizon
GROUP BY 1, 2, 3;
```

Expected cost at about two million sample rows (unmeasured):

| Step | Work | Estimate |
|---|---|---|
| Q0 | Two index end-points and a tiny table | under 1 ms |
| Q1 | About 100 metrics, two index probes each | 2–5 ms |
| Q2 | 5 000–40 000 rows for seven days, range scan and transfer | 10–60 ms |
| Q3 | 5 000–50 000 heart-rate, oxygen and respiratory rows aggregated in the server | 5–30 ms |
| Sleep, weight, workouts, ECG, upload metadata | Small range scans | under 10 ms |
| **Uncached status** | | **30–120 ms** |
| Cached status (token unchanged) | Q0 only | 1–2 ms |

Budget for acceptance: p95 under 250 ms uncached on the owner's PC with two million synthetic rows. Today an uncached status decrypts and parses every stored record. The in-process cache is kept with the same key and validity window; its version token becomes Q0, which also sees writes made by the other process.

Returned numbers keep today's shape: an integral value is returned as an integer, as `_number` does at parse time.

### 2.7 Timeline view — `0006_views.sql`

A plain view. Raw samples are deliberately not events; daily totals stand in for them. Everything else is low volume, so each branch is a small indexed scan and there is nothing to refresh.

| Column | Type | Meaning |
|---|---|---|
| `kind` | text | `workout`, `daily_total`, `sleep_summary`, `body_measurement`, `health_record` (archive-only categories), `document`, `lab_result`, `crosscheck`, `reminder` |
| `event_id` | text | `<kind>:<primary key>`, stable |
| `event_date` | date | Calendar date in the record's own offset, or the stated date |
| `event_at` | timestamptz | NULL for date-only events |
| `end_at` | timestamptz | For intervals |
| `title` | text | Workout name, exam name, document title, or a fixed label per archive section |
| `detail` | jsonb | Small kind-specific summary (value and unit, duration, verification, section) |
| `document_id` | uuid | Source document where there is one |

```sql
CREATE VIEW health.timeline_event AS
SELECT 'workout' AS kind, 'workout:' || w.workout_id AS event_id,
       ((w.start_at AT TIME ZONE 'UTC') + make_interval(mins => w.start_offset_min))::date AS event_date,
       w.start_at AS event_at, w.end_at, w.name AS title,
       jsonb_build_object('duration_seconds', w.duration_seconds) AS detail, NULL::uuid AS document_id
FROM health.workout w WHERE w.provider_id = 1
UNION ALL
SELECT 'lab_result', 'lab_result:' || r.result_id, r.result_date, NULL, NULL, r.name,
       jsonb_build_object('value', r.value_text, 'unit', r.unit, 'verification', r.verification), r.document_id
FROM health.lab_result r
UNION ALL
SELECT 'document', 'document:' || d.document_id, coalesce(d.document_date, d.created_at::date), NULL, NULL,
       d.title, jsonb_build_object('category', d.category), d.document_id
FROM health.clinical_document d
UNION ALL
SELECT 'health_record', 'archive:' || a.archive_id,
       (a.start_at AT TIME ZONE 'UTC')::date, a.start_at, NULL, a.section,
       jsonb_build_object('section', a.section), NULL
FROM health.apple_archive_record a
WHERE a.section NOT IN ('metrics', 'workouts') AND a.start_at IS NOT NULL
-- further branches of the same shape: daily_total (newest rank per target and local_day),
-- sleep_summary, body_measurement (profile rows and Apple weight samples), crosscheck, reminder
;
```

Reading pattern: `WHERE event_date BETWEEN $1 AND $2 ORDER BY event_date DESC, event_at DESC NULLS LAST, event_id LIMIT 200`, paged by `(event_date, event_id)`. Sleep nights computed from segments are not in the view because the session rule lives in Python; they remain in the status projection. Materialise only if non-sample events pass about one million rows. A read route and a page for the timeline are a separate product decision and are not part of this change.

## 3. Migrations

### 3.1 Layout and naming

```
src/api/localdb/migrations/
    0001_foundation.sql
    0002_apple_health.sql
    0003_clinical.sql
    0004_crosscheck.sql
    0005_profile.sql
    0006_views.sql
```

`NNNN_snake_case.sql`, four digits, contiguous from 0001. Forward-only: a mistake is corrected by a new file. A merged file is never edited. `.gitattributes` already forces LF; the runner also normalises CRLF to LF before hashing so a Windows checkout cannot cause false drift.

### 3.2 Runner — `python -m src.api.localdb.migrate`

```sql
CREATE TABLE health.schema_migrations (
    version      integer PRIMARY KEY,
    name         text NOT NULL,
    checksum     bytea NOT NULL,          -- SHA-256 of the LF-normalised file
    applied_at   timestamptz NOT NULL DEFAULT now(),
    applied_by   text NOT NULL DEFAULT current_user,
    execution_ms integer NOT NULL
);
```

| Aspect | Behaviour |
|---|---|
| Connection | As `phi_migrator`, from `<profile>\storage\`, or `--database-url-file` and `--migrations-dir` for another target |
| Concurrency | Session-level `pg_advisory_lock` on a fixed key, taken before reading state, with a 60-second `lock_timeout`. A second runner waits, then finds nothing pending. |
| Validation before any change | Every applied version exists on disk with the same checksum; pending versions are all above the newest applied one and contiguous. Otherwise exit 3 and change nothing. |
| Apply | For each pending file: `BEGIN`, run the file, insert its `schema_migrations` row, `COMMIT`. |
| Failed file | That transaction rolls back, so the schema stays at the previous version. The runner stops, prints the version and SQLSTATE, and exits 1. No statement text or values are printed. |
| `status` | Lists applied and pending versions. Exit 0 current, 2 pending, 3 drift or gap. |
| `apply --dry-run` | Runs every pending file inside one transaction and rolls it back. PostgreSQL DDL is transactional, so this is a real rehearsal. |
| `apply` | Takes an encrypted backup first unless `--no-backup` or the database is empty. `--target N` stops early. |
| `verify` | Used by the applications at start: schema at head and checksums equal. Read-only. |
| Guard | Refuses when `local_store_identity.data_class` is not the class the caller expects (`real` by default, `test` under the harness). |
| Non-transactional statements | None today. A file that needs `CREATE INDEX CONCURRENTLY` declares `-- phi:no-transaction` on its first line and must then be idempotent. |

The applications never apply migrations. New code against an old schema reports `schema_behind` (1.4) until the owner runs `apply`. This keeps a schema change an explicit step with a backup in front of it.

### 3.3 The synthetic workspace's `schema.sql`

Leave it alone in this change. It serves a different database in a different Compose project with its own released recovery tooling and hosted check, and its `CREATE TABLE IF NOT EXISTS` pattern works. The runner takes its directory and target as arguments, so the synthetic workspace can adopt it later with a `0001_baseline.sql` equal to today's `schema.sql` and a one-time "mark as applied" for existing databases. Recommend that as a follow-up once the runner has been used for the real store.

### 3.4 First files

| File | Contents |
|---|---|
| `0001_foundation.sql` | Schema `health`, default privileges for `phi_app`, `local_store_identity` |
| `0002_apple_health.sql` | `provider` (seeded), `metric`, `unit`, `source`, `upload_batch`, `health_sample`, `sleep_segment`, `apple_archive_record`, `workout`, `workout_conflict`, `daily_total_label`, `sample_stat`, `archive_stat` and their indexes |
| `0003_clinical.sql` | `clinical_document`, `clinical_document_content`, `document_review`, `review_candidate`, `review_request_exam`, `lab_result`, `followup_item`, `reminder` |
| `0004_crosscheck.sql` | `document_crosscheck`, `crosscheck_item`, `egress_log` and its restricted grants **(in flight)** |
| `0005_profile.sql` | `owner_profile`, `body_measurement`, `daily_goal` |
| `0006_views.sql` | `daily_total_current` (newest rank per target and day) and `timeline_event` |

`schema_migrations` is created by the runner itself.

## 4. Data access layer

### 4.1 Modules

```
src/api/localdb/
    config.py          reads <profile>/storage/, builds connection parameters
    pool.py            one pool per process, typed errors
    identity.py        identity row, key check, start-up verification
    contracts.py       typing.Protocol for the three stores
    migrate.py         runner (section 3)
    spool.py           encrypted upload spool (1.4)
    sync_store.py      SyncStore over PostgreSQL
    projection.py      the status queries of 2.6
    clinical_store.py  ClinicalStore over PostgreSQL
    profile_store.py   ProfileStore over PostgreSQL
    maintenance.py     backup, restore, reset primitives
```

New classes live in new files so that no task edits `sync_store.py`, `personal_clinical.py` or `personal_profile.py` while others are working in them. The existing SQLite classes stay where they are. One wiring task (STORAGE-10) makes the router factories and `create_app` build one backend or the other from `--storage {sqlite,postgres}`. The code default stays `sqlite`; the owner's tasks switch to PostgreSQL through `.\scripts\register_local_health.ps1 -Storage postgres` (step 10 of the cutover below), and `-Storage sqlite` switches back.

### 4.2 Public methods that must not change

| Store | Methods |
|---|---|
| `SyncStore` | `initialize(*, verify_key=False)`, `save(provider, records, *, daily_totals=False) -> dict`, `mark_daily_totals(records, *, dry_run=False) -> int`, `export_details(section) -> Iterator[bytes]`, `status(timezone=None, day=None, *, require_interval_consistency=False, include_metric_trend=False, now=None) -> dict` |
| `ClinicalStore` | `save_entry`, `find_document`, `capture_document`, `refresh_reviews`, `status`, `review`, `update_document`, `save_review`, `results`, `record_crosscheck`, `crosscheck_queue`, `log_egress`, `finish_egress`, `egress`, `add_followup`, `update_followup`, `delete_followup`, `document`, `delete_entry`, `save_reminder`, `delete_reminder`, `calendar` |
| `ProfileStore` | `get`, `save` |

`contracts.py` states these as protocols and a test compares both implementations' signatures against them. Return values keep their keys, key order where the UI depends on it, identifier format (32 hex characters), ISO strings with the original offset, and the `HTTPException` codes raised inside `ClinicalStore`. `initialize` becomes the start-up verification of 1.5 and creates nothing. The clinical methods are listed as read on 11 December **(in flight)**.

Errors: connection, pool-timeout and verification failures raise `LocalStorageUnavailable` with a reason code. `create_app` maps it to the 503 of 1.4 beside the existing `sqlite3.Error` handler, and the scripts catch it where they catch `sqlite3.Error` today.

### 4.3 Connections and transactions

| Topic | Design |
|---|---|
| Pool | `psycopg_pool.ConnectionPool`, opened with `wait=False` so a missing database never blocks start-up; it reconnects in the background. Dashboard `min_size=1, max_size=6`; receiver `min_size=1, max_size=3`; 5-second checkout timeout, the value of today's read timeout. With `limit_concurrency=12` and a 30-connection server limit there is room for scripts and the runner. |
| Dependency | `psycopg-pool` is a separate distribution from `psycopg[binary]`, so this is one new pinned dependency, same project and licence (LGPL-3.0) as psycopg. If it is not accepted, the fallback is a bounded queue of connections with check-on-borrow inside `pool.py`. |
| Session settings | `timezone=UTC`, `application_name`, `statement_timeout` 5 s for reads and 30 s for writes (today's two timeouts), `lock_timeout=5s`, `idle_in_transaction_session_timeout=60s`, `sslmode=disable` on loopback. |
| Threads | Store methods stay synchronous and are called through `run_in_threadpool`, as now. The pool is thread-safe. |
| Read transactions | One per public method. Methods that run several queries (`status` in both stores, `review`) use `REPEATABLE READ, READ ONLY` for one consistent snapshot, as SQLite's `BEGIN` gives today. |
| Write transactions | One per public method, `READ COMMITTED`. Each store's write methods first take `pg_advisory_xact_lock` on that store's key (sync, clinical, profile). This is the single-writer behaviour of `BEGIN IMMEDIATE`, so label ranks, conflict detection and read-modify-write methods need no further locking. |
| Slow work | Encryption of rows, PDF extraction and the hosted cross-check run outside any transaction, as today. |
| Streaming | `export_details` holds one connection with a server-side cursor, fetches 500 rows at a time, decrypts and yields, and releases the connection when the generator closes, including on client disconnect. |
| Queries | Parameterised only. No value is interpolated into SQL, which also keeps values out of server logs. |

### 4.4 Idempotent uploads

| Record | Identity today | PostgreSQL |
|---|---|---|
| Metric sample, sleep segment | Digest of the provider and every field, with start and end normalised to UTC | `dedupe_key` = SHA-256 of the same canonical encoding. `INSERT … ON CONFLICT (dedupe_key) DO NOTHING`. Two readings that differ in any field are both kept, as today. |
| Workout | Provider and workout ID; a content fingerprint detects a changed resend | `ON CONFLICT (provider_id, external_id) DO NOTHING`. When nothing was inserted and `content_hash` differs, upsert `workout_conflict`. The saved summary is kept and the later original is still archived. |
| Archived original | Keyed digest of the canonical payload | `ON CONFLICT (content_key) DO NOTHING` |
| Daily-total label | One label per record, first rank kept | `ON CONFLICT (sample_id) DO NOTHING`. Conflicting totals for one metric and day in one batch are rejected in Python before any write, as today. |
| Document | Keyed digest of the file bytes | `clinical_document.content_key` unique; `capture_document` returns the saved summary and `created = False` |
| Reviewed or machine-checked result | Content match within the document | `ON CONFLICT (document_id, match_key) DO NOTHING` |
| Manually entered result | Digest of its fields | `lab_result_identity`; the existing row's identifier is returned |

A batch is loaded with `COPY` into temporary tables that drop at commit, followed by `INSERT … SELECT … ON CONFLICT DO NOTHING RETURNING`, so a 20 000-record upload is a handful of statements. `stored` is the number of new archive rows when the batch has originals, otherwise the number of new records, exactly as now. `received`, `projected` and `unprojected` are still computed in Python from the parsed batch. The counters in `sample_stat` and `archive_stat` and the `upload_batch` row are written in the same transaction.

## 5. Qdrant

Nothing personal is written to Qdrant by this change, and nothing at all until the owner approves a corpus and a model. BUILD brings the service up, proves it with the existing synthetic benchmark and wires its snapshot.

### 5.1 Service and separation

| Topic | Design |
|---|---|
| Instance | One, for public literature. API key required; a second read-only key for the query path. Telemetry off. |
| Private data | Not in this instance, ever. A private index, if approved later, is a second service with its own volume, port, keys and network, as ADR-001 requires. A separate collection in the same instance is not enough. |
| Enforcement in code | The index client accepts only collection names starting `public_`, writes only the payload keys in 5.2, and requires `visibility = "public"` on every point. A start-up check fails if the instance holds any other collection. |
| Authority | Qdrant is derived and rebuildable. The source registry and chunk text are authoritative in PostgreSQL, in a separate database `phi_research` with its own role that has no rights on `phi_local`. The process that fetches literature therefore cannot read health tables. Those tables are created when the research phase is approved, by a second migration directory run with the same runner. |

### 5.2 Collections, vectors and payload

| Item | Design |
|---|---|
| Physical collection | `public_literature__<model-slug>__v<N>`, one per model revision and chunking revision |
| Alias | `public_literature`, switched only after validation |
| Vectors | Named dense vector `dense` (size fixed by the chosen model, cosine) and named sparse vector `sparse` with the IDF modifier. Queries prefetch both and fuse with RRF, as `evidence_retrieval.py` already does. |
| Point ID | UUIDv5 of `corpus_id/citation_id/chunk_ordinal`, the scheme the benchmark uses |

| Payload key | Type | Indexed | Purpose |
|---|---|---|---|
| `visibility` | keyword, always `public` | yes | Filter before fusion; separation check |
| `corpus_id`, `registry_version` | keyword | yes | Which registry build the point belongs to |
| `source_id`, `source_revision` | keyword | `source_id` | Withdraw or replace one source |
| `citation_id`, `locator` | keyword | no | Resolves to the registry and the section or page anchor (ADR-009) |
| `status` | keyword: `active`, `corrected`, `retracted` | yes | Exclude withdrawn evidence |
| `source_type`, `topics`, `language` | keyword | yes | Filters |
| `published_year` | integer | yes | Range filter |
| `chunk_ordinal`, `text_sha256` | integer, keyword | no | Integrity against the registry |
| `embedding_model`, `embedding_revision`, `dimensions` | keyword, keyword, integer | no | Pinned per ADR-001 |
| `indexed_at` | datetime | no | Audit |

Chunk text is not stored in the payload; a hit is resolved to text in the registry. That keeps rights handling and deletion in one place.

### 5.3 Indexing pipeline

1. **Register.** A source enters the registry with identity, revision, rights, retrieval date, hash and applicability, in state `candidate`.
2. **Review.** Only sources the owner or a reviewer marks `approved` continue, as [PUBLIC_EVIDENCE.md](PUBLIC_EVIDENCE.md) requires.
3. **Parse and chunk.** Chunks keep section and page anchors and a text hash.
4. **Embed.** Through one adapter interface, `embed(texts) -> vectors`, which records model, revision and dimensions.
5. **Write.** Full build: into a new physical collection. Incremental: upsert into the live one when model and chunking revisions are unchanged.
6. **Validate.** Point count equals the registry count, every payload passes the allowlist, and the benchmark's Recall@k and NDCG are not below the previous build.
7. **Switch.** One alias-update request that removes and creates `public_literature`. Keep the previous collection for a set number of days as the rollback, then drop it.
8. **Record.** An `index_run` row: build, model, counts, start, finish, outcome.

A future daily research update is a separate scheduled task, not at sign-in. It queries an allowlist of public sources from a fixed, owner-approved topic list, de-duplicates by DOI or PMID, and adds new items as `candidate`. Nothing is embedded until reviewed. Retractions and corrections found by the job set `status` and delete or replace the affected points by `source_id`. The job makes outbound requests, so it needs its own decision as an exception to ADR-002, and its queries must never be derived from personal records: a search for a condition reveals the condition.

### 5.4 Embedding model options

No choice is made here. Prices are list prices as I know them and must be re-checked when the decision is taken. Speeds are rough for the PC recorded in [MEDGEMMA_RUN_READINESS.md](MEDGEMMA_RUN_READINESS.md) (Core Ultra 7 165U, integrated graphics, 31 GiB RAM) and are unmeasured.

| Option | Examples | Dimensions | Runs | Cost | Privacy | Trade-offs |
|---|---|---|---|---|---|---|
| Lexical only | Qdrant sparse vectors with IDF | none | local | none | Nothing leaves the PC | No model to pin or rebuild. Misses paraphrase and cross-language matches. ADR-001's fallback. |
| Small local model | `multilingual-e5-small`, `bge-small-en-v1.5` | 384 | CPU, ONNX | none | Nothing leaves the PC | Fast and small (about 150 MB per 100 000 chunks). Lower recall on technical text. The English-only variant is unsuitable if questions are asked in Portuguese. |
| Mid local model | EmbeddingGemma, `nomic-embed-text` | 768, reducible | CPU, through a local runtime | none | Nothing leaves the PC | Multilingual. Needs a model runtime the project does not have yet. Licence terms to review. |
| Large local model | `bge-m3`, `multilingual-e5-large` | 1024 | CPU; slow without a GPU | none | Nothing leaves the PC | Best local multilingual quality; `bge-m3` also emits sparse weights. A first build of 100 000 chunks may take many hours on this PC. About 2 GB of model files. |
| Biomedical local model | MedCPT, PubMedBERT-based encoders | 768 | CPU | none | Nothing leaves the PC | Trained on biomedical search. English only. Licence and maintenance to verify. |
| Hosted, small | OpenAI `text-embedding-3-small` | 1536, reducible | provider | about US$0.02 per million tokens; under US$1 for 100 000 chunks | Public text is harmless to send. **Every question is also sent**, and questions reveal health interests. | Simple and fast. Rebuild if the provider retires the model. Needs an egress decision. |
| Hosted, large | OpenAI `text-embedding-3-large`, Voyage, Cohere | 1024–3072 | provider | about US$0.06–0.18 per million tokens | Same as above | Highest quality. Larger vectors (about 1.2 GB per 100 000 chunks at 3072). Same exposure of questions. |
| Hybrid | Hosted for the corpus, local for questions | — | — | — | — | Not possible: corpus and questions must use the same model. |

Decision inputs the owner will need: the languages questions are asked in, whether questions may leave the PC, corpus size, and acceptable build time.

## 6. Operations

### 6.1 Backup

| Item | Design |
|---|---|
| What | `pg_dump -Fc phi_local`, run inside the container over its local socket: `docker compose … exec -T postgres pg_dump -U postgres -Fc phi_local` |
| Encryption | The stream is encrypted on the host before it touches disk: chunked AES-256-GCM with `backup-key`, using the `cryptography` package already in use. The dump contains typed values in clear, so an unencrypted dump is never written. |
| Name | `phi-local-<UTC timestamp>-v<schema version>.pgdump.enc` plus a manifest with schema version, per-table row counts and the file's SHA-256. No values. |
| Where | `PHI_LOCAL_BACKUP_ROOT`, default `<profile>\backups\`. That default survives database loss but not disk loss; a second location on another drive is an owner decision (section 10). |
| When | Daily task, `StartWhenAvailable`; also before every `migrate apply` and every reset. |
| Retention | Proposed 7 daily and 4 weekly. Each file is about the size of the database because encrypted originals do not compress. |
| Keys | `store-key` and `backup-key` are both needed to use a restore. Keep copies of both away from the backup files, as ADR-010 requires. |
| Qdrant | `POST /collections/{name}/snapshots` weekly and before each alias switch, into the snapshots volume, copied to the backup root. The index is rebuildable, so this saves time and is not the only copy. |

### 6.2 Restore drill

`python -m scripts.local_storage restore --drill <file>`:

1. Start a scratch project `personal-health-local-restore` on port 5443 with a fresh volume.
2. Decrypt and `pg_restore` into it.
3. Verify: `migrate status` exits 0; row counts equal the manifest; the key check passes; one archived record and one document decrypt and match their digests.
4. Remove the scratch project and volume.

Run it after cutover, after any migration that changes tables, and quarterly. A real restore is the same procedure into the live project with both tasks stopped, and needs the owner's go-ahead. Records deleted after the backup was taken come back with it (section 10, R7).

### 6.3 Start again from empty

`python -m scripts.local_storage reset` replaces the SQLite reset being built today **(in flight)** and keeps its interface: dry run by default, `--apply`, the phrase `erase my local health data` through a prompt or `--confirm`, `--only apple|clinical`, `--include-profile`, `--delete`, `--purge-backups`, exit 0 done, 1 refused, 3 incomplete.

| Step | Behaviour |
|---|---|
| Preconditions | Refuses while the dashboard or receiver ports are listening or `pg_stat_activity` shows application sessions. Refuses when the identity row is missing. |
| Dry run | Row counts and sizes per scope. No values. |
| Backup | An encrypted dump named `reset-backup-<UTC>` unless `--delete`. |
| Clear | One transaction as `phi_migrator`: `TRUNCATE … RESTART IDENTITY CASCADE` on the tables of the chosen scopes. Kept: `schema_migrations`, `local_store_identity`, roles, credentials, `store-key`, certificates, the upload token and `profile.json`, so a paired iPad keeps working. |
| Egress record | Kept by default with `document_title` blanked; see section 10. |
| After | Spool emptied, `VACUUM`, counters verified at zero. |

A complete rebuild, including roles and passwords, is `docker compose … down -v`, then `init`, `up` and `migrate apply`.

### 6.4 Upgrades

| Change | Procedure |
|---|---|
| Application or schema | Stop both tasks → backup → `migrate status` → `migrate apply --dry-run` → `migrate apply` → start tasks → `scripts.local_storage status`. |
| PostgreSQL minor | Backup → change the digest in the Compose file → `up -d`. The data directory is compatible. |
| PostgreSQL major | Dump → new volume on the new image → restore → verify → switch. No in-place upgrade. |
| Qdrant | Snapshot → change the digest → `up -d`, one minor version at a time. Rebuild from the registry if a version cannot read the old storage. |

### 6.5 Disk and memory

| Item | Estimate at two million samples |
|---|---|
| `health_sample` | 230 MB of rows, 250 MB of indexes |
| `apple_archive_record` | 0.7–1.0 GB of rows, 0.2 GB of indexes |
| Documents | Their own size; 200 PDFs of 1 MB is 0.2 GB |
| Write-ahead log | Up to 0.5 GB |
| **Database total** | **2–2.5 GB** |
| One backup | 1–1.2 GB; 11 retained is 11–13 GB |
| Qdrant | Under 50 MB empty; 0.6–1 GB per 100 000 chunks at 1024 dimensions |
| Images | About 0.3 GB |
| Memory | PostgreSQL about 0.3 GB, Qdrant about 0.15 GB idle, plus Docker Desktop's own virtual machine |

The PC had 421 GiB free on 8 December. Docker Desktop's virtual disk grows and does not shrink by itself.

## 7. Test strategy

**Recommendation: a disposable PostgreSQL per test session, started with Docker.** Not an embedded or substitute engine, and not an in-memory store.

| Option | Verdict |
|---|---|
| Disposable PostgreSQL per session | Chosen. The risks in this change are `ON CONFLICT` semantics, constraints, transaction behaviour and the projection queries; only the real engine tests them. Docker is already required to run the product. |
| Embedded or alternative engine | Rejected. A new dependency and a different dialect; passing tests would not prove the production queries. |
| In-memory repository plus a small integration suite | Rejected. The in-memory store would be a second implementation of dedupe and ordering rules, and the 75 behavioural tests would exercise the fake. |

How the 387 collected tests keep running:

| Group | Count (collected 11 December) | Treatment |
|---|---|---|
| Pure logic: parsers, projections, extractors, synthetic workspace | about 310 | Unchanged. No database. |
| Store-backed behaviour in `test_local_sync`, `test_sync_store_status`, `test_daily_totals_store`, `test_favorite_metric_trend`, `test_personal_clinical`, `test_personal_profile`, `test_health_scripts` | about 60 | The store fixture gains a backend parameter. Each test runs against SQLite always, and against PostgreSQL under `--postgres`. The same assertions prove contract parity. |
| SQLite internals: file bytes contain no plaintext, direct SQL on `apple_daily_totals`, legacy rows, reader-and-writer locking, decrypt counting | about 12 assertions in those files | Stay SQLite-only. PostgreSQL equivalents assert the new facts: `payload_enc` and `content_enc` contain no plaintext; label ranks order correctly; a second status with an unchanged token runs only Q0. Tests that assert a name or reading is absent from the database file have no PostgreSQL equivalent, because those values are readable by design. |
| `test_mobile_health` | 7 | Unchanged; the mobile container stays on SQLite. |

Harness (`tests/conftest.py`):

- `pytest -q` stays Docker-free and runs the unit path as today.
- `pytest -q --postgres tests/unit tests/integration/localdb` is the required check. It uses `PHI_TEST_DATABASE_URL` when set; otherwise it starts the pinned image with a random password, a random loopback port and `--tmpfs` data, and removes it at the end. If neither works the run **fails**; it does not skip.
- Once per session the runner builds a template database from the migration files. Each test gets `CREATE DATABASE … TEMPLATE …` and drops it afterwards.
- The harness refuses port 5442, refuses any database whose identity row says `real`, and only ever creates and drops databases named `phi_test_*`.
- New suites: runner behaviour (lock, drift, failed file, dry run), schema constraints, spool and drain, differential parity (the same synthetic uploads and documents through both backends, comparing `status`, `review`, `panels` and profile payloads across zones and days), and a two-million-row scale test for the budget in 2.6.

CI: a new job with a `postgres` service container on the same digest, a health command of `pg_isready`, a throwaway password set in the workflow, and `PHI_TEST_DATABASE_URL` pointing at it. A `qdrant` service container is needed only for the service smoke test. The job adds the new scripts to the Ruff paths. The existing synthetic job is unchanged. After the SQLite classes are removed, the backend parameter goes and `--postgres` becomes the default.

## 8. Cutover and rollback

Preconditions: BUILD verified at G2, and the owner's explicit approval to stop the running tasks and change this PC.

| # | Who | Step | Evidence |
|---|---|---|---|
| 1 | Owner | Confirm BitLocker or Device Encryption is on for the system drive. Turn on Docker Desktop's start at sign-in. Choose the backup location. | `manage-bde -status C:` reports protection on |
| 2 | Owner or lead with approval | `Stop-ScheduledTask` for the dashboard and the receiver | Ports 3110 and 8743 closed |
| 3 | Lead | Cold copy: `Copy-Item -Recurse <profile> <profile>.pre-postgres-<date>`. Record SHA-256 of the three `*.sqlite3` files. | Hashes recorded |
| 4 | Lead | `git tag pre-postgres-cutover` on the last SQLite-only revision | Tag exists |
| 5 | Lead | `uv sync --locked` | Exit 0 |
| 6 | Lead | `uv run --locked python -m scripts.local_storage init` | `storage\` created; nothing secret printed |
| 7 | Lead | `docker compose --env-file <profile>\storage\compose.env -p personal-health-local -f compose.local-health.yaml up -d --wait` | Both healthy; `docker compose … ps` shows `127.0.0.1:5442` and `127.0.0.1:6343` only |
| 8 | Lead | `uv run --locked python -m src.api.localdb.migrate status`, then `apply`, then `status` | Exit 2, 0, 0; versions 1–6 applied |
| 9 | Lead | `uv run --locked python -m scripts.local_storage status` | Connected, schema current, key check passed, class `real`, all counts zero |
| 10 | Lead with approval | `.\scripts\register_local_health.ps1 -Storage postgres`; start the four tasks | Dashboard opens empty with no storage banner |
| 11 | Owner | On the iPad tap **Run Now** on each automation: detail, daily totals, workouts, other categories. Then manual exports for earlier dates in small windows. | `last_upload` moves; counts rise; a repeated export reports `stored: 0` |
| 12 | Owner | Re-import documents (`import_clinical_folder <folder> --apply` or the Records page). Re-enter profile, goals and reminder. Review or cross-check results as wanted. | Documents, results and checklist visible |
| 13 | Lead | First backup, then the restore drill | Drill passes |
| 14 | Owner | Sign out and in. Start an iPad upload within the first minute. | Receiver answers 202 with `queued`; the batch appears with `spooled = true` after the database is ready |
| 15 | Lead | Recompute the SQLite hashes from step 3 | Unchanged |

**Done** means steps 7–9 and 13–15 are recorded with commands and exit codes, the owner confirms the dashboard matches what the iPad and the documents show for a few spot-checked days and results, and STATUS.md carries the evidence.

**Rollback**, at any point before the SQLite code is removed:

1. Stop the four tasks.
2. `.\scripts\register_local_health.ps1 -Storage sqlite`; start the dashboard and receiver.
3. `docker compose … stop`. Do not pass `-v`; the volumes are kept for diagnosis.
4. Confirm the dashboard shows the pre-cutover data and the SQLite hashes are unchanged.
5. Re-send the dates since cutover from the iPad and re-import any documents added since.

The iPad needs no change in either direction: token, certificate and URL are the same. After STORAGE-16 removes the SQLite classes, rollback is checking out `pre-postgres-cutover` and restoring the profile copy. The owner decides when that window closes and when the old files are deleted.

## 9. BUILD task graph

Write paths are exclusive to their task. Tasks with no dependency between them can run in parallel. Tests are run with `uv run --locked`.

| ID | Role | Depends on | Write paths | Acceptance | Validation |
|---|---|---|---|---|---|
| STORAGE-01 | devops-engineer | — | `compose.local-health.yaml`, `infrastructure/local-health/**`, `scripts/local_storage.py` (`init` only at this stage) | Both services healthy from a throwaway profile; ports on `127.0.0.1` only; digests verified against the registries; roles created; telemetry off | `python -m scripts.local_storage init --home <tmp> --pg-port 5543 --qdrant-port 6443` then `docker compose --env-file <tmp>/storage/compose.env -p phi-local-check -f compose.local-health.yaml up -d --wait`, `… ps`, `… down -v` |
| STORAGE-02 | qa-engineer | — | `tests/conftest.py`, `tests/integration/localdb/conftest.py`, `tests/integration/localdb/test_harness.py` | `--postgres` starts or reuses a database, isolates each test, fails when none is available, refuses a `real` database | `pytest -q --postgres tests/integration/localdb/test_harness.py` |
| STORAGE-03 | backend-engineer | 02 | `src/api/localdb/__init__.py`, `src/api/localdb/migrate.py`, `tests/integration/localdb/test_migrate.py`, `tests/integration/localdb/migration_fixtures/**` | Section 3.2 in full: lock, drift, gap, failed file, dry run, exit codes | `pytest -q --postgres tests/integration/localdb/test_migrate.py` |
| STORAGE-04 | backend-engineer | 02 | `src/api/localdb/config.py`, `pool.py`, `identity.py`, `contracts.py`, `spool.py`, `pyproject.toml`, `uv.lock`, `tests/integration/localdb/test_pool_identity.py`, `tests/unit/test_upload_spool.py` | Pool opens without a database and recovers; identity and key check; spool is encrypted, ordered, bounded and idempotent on replay; dependency pinned and audited | `pytest -q --postgres tests/integration/localdb/test_pool_identity.py tests/unit/test_upload_spool.py` and `pip-audit --strict` |
| STORAGE-05 | database-engineer | 03; cross-check code settled for `0004` | `src/api/localdb/migrations/*.sql`, `tests/integration/localdb/test_schema.py` | Six files apply to an empty database; every constraint in section 2 has a failing-insert test; `phi_app` cannot delete from `egress_log` or run DDL | `pytest -q --postgres tests/integration/localdb/test_schema.py` and `python -m src.api.localdb.migrate status` exit 0 on a scratch database |
| STORAGE-06 | backend-engineer | 04, 05 | `src/api/localdb/sync_store.py`, `src/api/localdb/projection.py`, `tests/integration/localdb/test_sync_store.py` | Section 4.2 methods; section 4.4 semantics; every rule in 2.6 | `pytest -q --postgres tests/integration/localdb/test_sync_store.py` |
| STORAGE-07 | backend-engineer | 04, 05; cross-check code settled | `src/api/localdb/clinical_store.py`, `tests/integration/localdb/test_clinical_store.py` | Section 4.2 methods including cross-check and egress; document bytes round-trip; 404, 409 and 422 cases | `pytest -q --postgres tests/integration/localdb/test_clinical_store.py` |
| STORAGE-08 | backend-engineer | 04, 05 | `src/api/localdb/profile_store.py`, `tests/integration/localdb/test_profile_store.py` | `get` and `save` payloads identical; measurement history appended only on change; empty save clears everything | `pytest -q --postgres tests/integration/localdb/test_profile_store.py` |
| STORAGE-09 | qa-engineer | 06, 07, 08 | `tests/integration/localdb/test_parity.py`, `test_scale.py`, `synthetic_load.py`, and the backend parameter in the existing store-backed test files under `tests/unit/` | Differential parity across zones and days; p95 budget of 2.6 at two million synthetic rows, measured and reported | `pytest -q --postgres tests/unit tests/integration/localdb` |
| STORAGE-10 | backend-engineer | 06, 07, 08; other engineers finished in these files | `src/api/local_sync.py`, the router factories in `src/api/personal_clinical.py` and `src/api/personal_profile.py`, `src/api/apple_daily_totals.py`, `scripts/run_local_sync.py`, `scripts/import_clinical_folder.py`, `scripts/mark_apple_daily_export.py` | `--storage` selects the backend; 503 contract of 1.4; receiver spools and drains; binding, Host, Origin, token and TLS checks unchanged and still tested | `pytest -q --postgres tests/unit/test_local_sync.py tests/unit/test_health_scripts.py` and both Ruff commands in CLAUDE.md |
| STORAGE-11 | frontend-engineer | Contract in 1.4 (no code dependency) | `src/api/sync_ui.js`, `sync_ui.html`, `clinical_ui.js`, `profile_ui.js`, `health_ui.css` | Each `storage` reason shows its message, retries with back-off and clears on recovery; no layout change otherwise; works at 320 px | `node --check` on the three scripts and a Chromium check against a synthetic profile with intercepted 503 responses |
| STORAGE-12 | devops-engineer | 01, 03, 04 | `src/api/localdb/maintenance.py`, the remaining commands of `scripts/local_storage.py`, `scripts/register_local_health.ps1`, `tests/integration/localdb/test_maintenance.py` | Encrypted backup with manifest; restore drill passes; reset per 6.3; four tasks register and uninstall; `-Storage` flag; no secret or value in any output | `pytest -q --postgres tests/integration/localdb/test_maintenance.py` and `.\scripts\register_local_health.ps1 -WhatIf` |
| STORAGE-13 | devops-engineer | 02 | `.github/workflows/local-storage.yml` | Job runs the required check with a service container on pinned digests and minimal token permissions | The workflow passes on the PR |
| STORAGE-14 | qa-engineer | 09, 10, 11, 12 | none (evidence returned to the lead) | Section 8 rehearsed end to end on a throwaway profile and a scratch project, including sign-in race, rollback and hash check | The commands of section 8 with exit codes |
| STORAGE-15 | lead or technical-writer | 14 | `docs/architecture/HEALTH_AUTO_EXPORT.md`, `docs/security/RECOVERY.md`, `README.md`, `CLAUDE.md` (required checks), `docs/adr/README.md`, `docs/project/STATUS.md` | Setup, backup, restore, reset and rollback documented; ADR-015 indexed | `python scripts/validate_framework.py` |
| STORAGE-16 | backend-engineer | Owner closes the rollback window | SQLite `ClinicalStore` and `ProfileStore`, `-Storage sqlite`, `scripts/reset_local_health.py`, SQLite-only tests | One backend for the companion; `sync_store.py` stays for the mobile container | `pytest -q --postgres tests/unit tests/integration/localdb` |

`scripts/local_storage.py` is touched by 01 and 12 in sequence, never at once. STORAGE-01 through 04 can start immediately; 06, 07 and 08 run in parallel; 11 and 13 are independent of the rest.

### 9.1 Additional acceptance from the design security review (11 December 2026)

These criteria are part of the tasks named. They take precedence over earlier sections where the two differ. The lead's choices on the two open questions are marked "Decision"; the owner may override them.

| Finding | Tasks | Acceptance |
|---|---|---|
| M1 values in logs | 01, 04, 07, 10, 12 | PostgreSQL runs with `log_error_verbosity=terse` and `log_min_error_statement=panic`. The client uses terse verbosity. Apps map any `psycopg.Error` to a generic 500 or 503 carrying the SQLSTATE only. Scripts and stores print the SQLSTATE and constraint name, never the exception text. A test breaks a CHECK constraint and a unique index with a canary value; the canary must not appear in container logs, app stderr or the HTTP body. |
| M2 poison spool | 04, 05, 06, 07, 10 | Every database CHECK is mirrored at the store boundary, so a violation is rejected with 422 before spooling. The drain quarantines a file after repeated failures or SQLSTATE class 22 or 23 into `spool\quarantine\`, still encrypted, and continues. Status reports the quarantine count. jsonb input strips or rejects `\u0000`. A failure after a cross-check send still finishes the egress row with a failure status. |
| M3 reset wording | 12 | Reset output says "removed from the database", never "permanently deleted". It lists every retained copy class with count and age: scheduled backups, pre-migration backups, the second-drive copy, the SQLite cold copy and the Docker disk. **Decision:** `--purge-backups` keeps today's meaning, `reset-backup-*` only. A separate `--purge-all-backups` with its own confirmation phrase removes scheduled and pre-migration backups. The second drive is never touched. |
| M4 restore drill | 12 | The decrypted dump streams into `pg_restore` over stdin and is never written to the host disk. The scratch project uses a random password on `127.0.0.1:5443`. Teardown with `down -v` runs in `finally`. `local_storage status` warns while a restore project or volume exists. |
| M5 backup format | 12 | STREAM-style chunked AES-256-GCM: a per-file subkey from a random salt, a counter nonce, a final-chunk flag and the header in the AAD, and the manifest authenticated. Tests show truncation, reordering, appending, bit flips and manifest edits fail before `pg_restore` receives any bytes. |
| L1 egress immutability | 05, 07 | **Decision:** completion is an insert-only `egress_completion` row. `phi_app` cannot UPDATE or DELETE `egress_log`. The ADR wording is "protects against application defects". |
| L2 default privileges | 05 | `phi_app` has SELECT only on `schema_migrations` and `local_store_identity`, proven with `has_table_privilege`. |
| L3 identity row | 03, 04 | `migrate apply --initialize-class real` writes the identity row in the `0001` transaction and refuses when a row already exists. Apps never create it; a missing row means `wrong_database`. |
| L4 port squatting | 04 | Connections use `require_auth=scram-sha-256`. A pool check callback verifies `instance_id` and `key_check` on every new connection. |
| L5 checkout edits | 12 | After `up`, the Storage task checks publishers and image digests and runs `down` (without `-v`) on any mismatch. |
| L6 transient copies | 07 | The PostgreSQL `ClinicalStore` still calls `sweep_transient_copies`. |
| L7 Docker Desktop | 14 | Cutover evidence covers `docker-users` membership, the 2375 port exposure being off, AI features and usage statistics being off, and no diagnostics upload. |
| L8 backup paths | 12 | The backup root passes `local_path()` and is refused under the checkout or a cloud-sync folder. The second-drive copy holds only `.enc` files and manifests. Key escrow is a separate documented step. |
| L9 rollback with spool | 14, 15 | Rollback requires spool depth 0. |
| L10 reset scope | 12 | Reset truncates an explicit table list without CASCADE. A test checks the list against the schema. |
| I4, I5, I6 | 01, 11, 13 | Qdrant CORS off. UI renders only allowlisted reason codes through `textContent`. Workflow actions pinned by SHA with `contents: read`. |

STORAGE-05 `0004` must also carry the follow-up recurrence fields added by PANEL-RECUR-BE.

### 9.2 As built in STORAGE-01 (lead decisions, 11 December 2026)

- The Qdrant image is `qdrant/qdrant:v1.20.2-unprivileged` at the pinned digest `f6076510…`, which belongs to the unprivileged tag, so the service runs as uid 1000. Read section 1.1 with this tag.
- Volumes are Compose-scoped: `personal-health-local_pgdata`, `personal-health-local_qdrant` and `personal-health-local_qdrant-snapshots`. They are named with underscores, not as in section 1.1. Test and restore projects therefore never share the real volumes.
- `init` writes no identity row; it runs before the database exists. The identity row comes from `migrate apply --initialize-class real` (see L3 in 9.1), not from `init` as section 2.1 says.
- `init` writes `storage\storage.json`, which `config.py` in STORAGE-04 reads:
  ```
  {version, data_class, postgres: {host, port, database, migrator_role, migrator_password_file, app_role, app_password_file}, qdrant: {url, api_key_file, read_key_file}, backup: {root, key_file}}
  ```
  File paths in it are relative to `storage\`.
- CROSSCHECK-URINE (11 December 2026): the `0003`/`0004` work must persist these JSON fields of the encrypted store. On `lab_result`: `name_mapping` (only value `'none'`: the printed name is never mapped to an exam later), `printed_name` and `printed_section`. On a review candidate (the AI drafts held in a document's `_model_drafts`): `source` (`'model'`), `outcome` (`'model_only'` or `'unrecognised'`), `printed_name`, `printed_section` and `stale` (computed when the review is read for a model draft without `printed_name`; such a draft cannot be accepted). The cross-check record's `items[]` (outcome `model_only`) and `unrecognised[]` entries also carry `printed_name` and, when the reading printed one, `printed_section`.

## 10. Risks and open decisions

### 10.1 Risks

| ID | Risk | Mitigation |
|---|---|---|
| R1 | Typed health values are readable by anyone with the database password or the Docker disk | Loopback only, password authentication, credentials in the profile directory, disk encryption confirmed before cutover. Accepted by decision D1. |
| R2 | Docker Desktop factory reset, data purge or a damaged WSL disk destroys the volumes | Daily encrypted backup outside Docker; restore drill |
| R3 | The database is not ready when the tasks start, or stops later | Lazy pool, status message with retry, encrypted spool, storage task that waits for the engine |
| R4 | The cross-check, panels and reset code is still changing | `0004` and STORAGE-07 wait for it; wiring is last; shapes marked in flight are re-read at BUILD |
| R5 | Payload drift between backends (number formatting, timestamp strings, ordering) | Differential parity tests while both backends exist |
| R6 | Every sample is stored twice, typed and as an encrypted original; backups do not compress | Accepted for an identical download and counts. If growth matters, a later migration can hold the originals of plain samples per upload instead of per record. |
| R7 | Restoring an old dump revives deleted documents and results | Not solved here. ADR-010's ledger is a follow-up; see D5. |
| R8 | Containers can reach the internet; only DNS and telemetry are turned off | PostgreSQL makes no outbound calls and Qdrant's telemetry is disabled. A firewall rule is hardening the owner deferred. |
| R9 | Any program on the PC can connect to the loopback ports | Same exposure as the passwordless dashboard in ADR-012, plus a password |
| R10 | Full re-import takes many manual exports; Health Auto Export's behaviour on a failed upload is unknown | Spool removes the start-up failure case; exports are idempotent, so overlapping windows are safe |
| R11 | Port 5442 or 6343 is reserved or in use on this PC | Both are configurable; STORAGE-01 checks the excluded ranges |
| R12 | `psycopg-pool` is not accepted | Fallback pool described in 4.3 |
| R13 | Estimates in 2.6 and 6.5 are wrong | STORAGE-09 measures them before G2; partitioning path stated in 2.2 |
| R14 | Hosted embeddings or literature searches reveal the owner's questions | Stated in 5.3 and 5.4 for the later decision |

### 10.2 Decisions for the owner

| ID | Decision | Recommendation |
|---|---|---|
| D1 | Accept that queryable health values are no longer encrypted per record and rely on the database password, the loopback binding and disk encryption | Accept. It is what makes the move worthwhile. Confirm BitLocker or Device Encryption on the system drive before cutover. |
| D2 | Where backups go, how often and how long they are kept | Daily to `<profile>\backups\`, plus a weekly copy to a second drive. Keep 7 daily and 4 weekly, about 12 GB at two million samples. Keep copies of `store-key` and `backup-key` somewhere other than the backups. |
| D3 | Whether the paused mobile container also moves to PostgreSQL | Not now. It keeps its own SQLite store under ADR-013. Decide when native app work resumes. |
| D4 | Whether "start again from empty" also erases the record of what was sent to the hosted model | Keep the record, with document titles blanked. It is the only evidence of what left the PC. |
| D5 | Whether to accept that a restore can bring back deleted records until a deletion ledger exists | Accept for now, and treat any restore older than a week as needing a manual review of deletions. Schedule the ledger before backups are kept longer than a month. |
| D6 | When the rollback window closes and the old SQLite files and profile copy are deleted | After 30 days of normal use and two passing restore drills. Deleting the old files is the owner's action. |
| D7 | Corpus and embedding model for Qdrant, and whether questions may leave the PC | Deferred by agreement. Section 5.4 lists the options. |
| D8 | Whether a timeline page and read route are wanted | Separate from this change. The view makes it a small task when wanted. |
