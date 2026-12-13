-- 0002 Apple Health: uploads, typed samples, sleep, workouts, encrypted originals and the
-- counters the status projection reads. Design: docs/architecture/LOCAL_STORAGE.md 2.2, 2.6,
-- 4.4 and 9.1 (M2: every CHECK here is mirrored by the store before it writes or spools).
--
-- Queryable plaintext (readable by anyone holding a database role or the Docker disk, decision
-- D1): metric names, unit and source labels, sample times, offsets and values, sleep stages and
-- times, workout names, IDs, times and durations, archive section and start time, upload
-- counts. Application-encrypted: apple_archive_record.payload_enc (the original record).
--
-- Offsets are whole minutes east of UTC. A daily total belongs to the date in its own offset.
-- Values are bounded to +/-1e12 as the upload parsers bound them; the bound also rejects NaN.

CREATE TABLE health.provider (
    provider_id smallint NOT NULL CONSTRAINT provider_pkey PRIMARY KEY,
    name        text NOT NULL CONSTRAINT provider_name_key UNIQUE
);
INSERT INTO health.provider (provider_id, name) VALUES (1, 'apple'), (2, 'strava');
-- Fixed reference data: the application reads it only.
REVOKE INSERT, UPDATE, DELETE ON TABLE health.provider FROM phi_app;

-- integer, not smallint: an INSERT ... ON CONFLICT DO NOTHING consumes an identity value even
-- when the row exists, so a smallint sequence could run out after a few hundred uploads.
CREATE TABLE health.metric (
    metric_id integer GENERATED ALWAYS AS IDENTITY CONSTRAINT metric_pkey PRIMARY KEY,
    name      text NOT NULL CONSTRAINT metric_name_key UNIQUE
              CONSTRAINT metric_name_check CHECK (name ~ '^[a-z][a-z0-9_]{0,99}$')
);

CREATE TABLE health.unit (
    unit_id integer GENERATED ALWAYS AS IDENTITY CONSTRAINT unit_pkey PRIMARY KEY,
    label   text NOT NULL CONSTRAINT unit_label_key UNIQUE
            CONSTRAINT unit_label_check CHECK (char_length(label) BETWEEN 1 AND 200)
);

CREATE TABLE health.source (
    source_id integer GENERATED ALWAYS AS IDENTITY CONSTRAINT source_pkey PRIMARY KEY,
    label     text NOT NULL CONSTRAINT source_label_key UNIQUE
              CONSTRAINT source_label_check CHECK (char_length(label) BETWEEN 1 AND 200)
);

-- One row per save call. last_upload and last_upload_result are the newest Apple row.
CREATE TABLE health.upload_batch (
    batch_id     bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT upload_batch_pkey PRIMARY KEY,
    provider_id  smallint NOT NULL
                 CONSTRAINT upload_batch_provider_id_fkey REFERENCES health.provider,
    route        text NOT NULL
                 CONSTRAINT upload_batch_route_check CHECK (route IN ('detail', 'daily', 'backfill')),
    received_at  timestamptz NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT now(),
    received     integer NOT NULL,
    stored       integer NOT NULL,
    projected    integer NOT NULL,
    unprojected  integer NOT NULL,
    conflicts    integer NOT NULL DEFAULT 0,
    samples_new  integer NOT NULL DEFAULT 0,
    sleep_new    integer NOT NULL DEFAULT 0,
    workouts_new integer NOT NULL DEFAULT 0,
    archive_new  integer NOT NULL DEFAULT 0,
    labels_new   integer NOT NULL DEFAULT 0,
    spooled      boolean NOT NULL DEFAULT false,
    CONSTRAINT upload_batch_counts_check CHECK (
        received >= 0 AND stored >= 0 AND projected >= 0 AND unprojected >= 0
        AND conflicts >= 0 AND samples_new >= 0 AND sleep_new >= 0 AND workouts_new >= 0
        AND archive_new >= 0 AND labels_new >= 0)
);

-- Column order keeps 8-byte columns first so rows pack without padding.
CREATE TABLE health.health_sample (
    sample_id        bigint GENERATED ALWAYS AS IDENTITY
                     CONSTRAINT health_sample_pkey PRIMARY KEY,           -- arrival order
    start_at         timestamptz NOT NULL,
    end_at           timestamptz,
    value            double precision NOT NULL
                     CONSTRAINT health_sample_value_check CHECK (value BETWEEN -1e12 AND 1e12),
    minimum          double precision
                     CONSTRAINT health_sample_minimum_check CHECK (minimum BETWEEN -1e12 AND 1e12),
    maximum          double precision
                     CONSTRAINT health_sample_maximum_check CHECK (maximum BETWEEN -1e12 AND 1e12),
    batch_id         bigint NOT NULL
                     CONSTRAINT health_sample_batch_id_fkey REFERENCES health.upload_batch,
    source_id        integer                                               -- NULL: none named
                     CONSTRAINT health_sample_source_id_fkey REFERENCES health.source,
    metric_id        integer NOT NULL
                     CONSTRAINT health_sample_metric_id_fkey REFERENCES health.metric,
    unit_id          integer NOT NULL
                     CONSTRAINT health_sample_unit_id_fkey REFERENCES health.unit,
    provider_id      smallint NOT NULL
                     CONSTRAINT health_sample_provider_id_fkey REFERENCES health.provider,
    start_offset_min smallint NOT NULL
                     CONSTRAINT health_sample_start_offset_check
                     CHECK (start_offset_min BETWEEN -1439 AND 1439),
    end_offset_min   smallint
                     CONSTRAINT health_sample_end_offset_check
                     CHECK (end_offset_min BETWEEN -1439 AND 1439),
    dedupe_key       bytea NOT NULL
                     CONSTRAINT health_sample_dedupe_key_check CHECK (octet_length(dedupe_key) = 32),
    CONSTRAINT health_sample_interval_check CHECK (end_at IS NULL OR end_at >= start_at),
    CONSTRAINT health_sample_end_pair_check CHECK ((end_at IS NULL) = (end_offset_min IS NULL)),
    CONSTRAINT health_sample_range_pair_check CHECK ((minimum IS NULL) = (maximum IS NULL)),
    CONSTRAINT health_sample_range_order_check
        CHECK (minimum IS NULL OR (minimum <= value AND value <= maximum))
);
CREATE UNIQUE INDEX health_sample_dedupe ON health.health_sample (dedupe_key);
CREATE INDEX health_sample_series
    ON health.health_sample (provider_id, metric_id, start_at DESC, sample_id);

CREATE TABLE health.sleep_segment (
    segment_id       bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT sleep_segment_pkey PRIMARY KEY,
    start_at         timestamptz NOT NULL,
    end_at           timestamptz NOT NULL,
    batch_id         bigint NOT NULL
                     CONSTRAINT sleep_segment_batch_id_fkey REFERENCES health.upload_batch,
    source_id        integer CONSTRAINT sleep_segment_source_id_fkey REFERENCES health.source,
    provider_id      smallint NOT NULL
                     CONSTRAINT sleep_segment_provider_id_fkey REFERENCES health.provider,
    start_offset_min smallint NOT NULL
                     CONSTRAINT sleep_segment_start_offset_check
                     CHECK (start_offset_min BETWEEN -1439 AND 1439),
    end_offset_min   smallint NOT NULL
                     CONSTRAINT sleep_segment_end_offset_check
                     CHECK (end_offset_min BETWEEN -1439 AND 1439),
    stage            text NOT NULL
                     CONSTRAINT sleep_segment_stage_check
                     CHECK (stage IN ('awake', 'asleep', 'in_bed', 'core', 'rem', 'deep', 'unspecified')),
    dedupe_key       bytea NOT NULL
                     CONSTRAINT sleep_segment_dedupe_key_key UNIQUE
                     CONSTRAINT sleep_segment_dedupe_key_check CHECK (octet_length(dedupe_key) = 32),
    CONSTRAINT sleep_segment_interval_check CHECK (end_at > start_at)
);
CREATE INDEX sleep_segment_time ON health.sleep_segment (provider_id, end_at);

-- The original of every record, encrypted. Section and start time stay readable; names and
-- content are only inside payload_enc.
CREATE TABLE health.apple_archive_record (
    archive_id       bigint GENERATED ALWAYS AS IDENTITY
                     CONSTRAINT apple_archive_record_pkey PRIMARY KEY,
    start_at         timestamptz,                                     -- when the record has one
    batch_id         bigint NOT NULL
                     CONSTRAINT apple_archive_record_batch_id_fkey REFERENCES health.upload_batch,
    start_offset_min smallint
                     CONSTRAINT apple_archive_record_start_offset_check
                     CHECK (start_offset_min BETWEEN -1439 AND 1439),
    section          text NOT NULL
                     CONSTRAINT apple_archive_record_section_check
                     CHECK (section IN ('metrics', 'workouts', 'stateOfMind', 'medications',
                                        'symptoms', 'cycleTracking', 'ecg', 'heartRateNotifications')),
    content_key      bytea NOT NULL                                   -- keyed digest of the payload
                     CONSTRAINT apple_archive_record_content_key_key UNIQUE
                     CONSTRAINT apple_archive_record_content_key_check
                     CHECK (octet_length(content_key) = 32),
    -- nonce (12) || AES-256-GCM(JSON) || tag (16), AAD = content_key
    payload_enc      bytea NOT NULL
                     CONSTRAINT apple_archive_record_payload_check CHECK (octet_length(payload_enc) >= 29),
    CONSTRAINT apple_archive_record_start_pair_check
        CHECK ((start_at IS NULL) = (start_offset_min IS NULL))
);
-- Already encrypted, so compression only costs CPU.
ALTER TABLE health.apple_archive_record ALTER COLUMN payload_enc SET STORAGE EXTERNAL;
CREATE INDEX apple_archive_section ON health.apple_archive_record (section, archive_id);
CREATE INDEX apple_archive_events ON health.apple_archive_record (section, start_at)
    WHERE section <> 'metrics';

CREATE TABLE health.workout (
    workout_id       bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT workout_pkey PRIMARY KEY,
    start_at         timestamptz NOT NULL,
    end_at           timestamptz NOT NULL,
    duration_seconds double precision NOT NULL,
    archive_id       bigint
                     CONSTRAINT workout_archive_id_fkey
                     REFERENCES health.apple_archive_record ON DELETE SET NULL,
    batch_id         bigint NOT NULL CONSTRAINT workout_batch_id_fkey REFERENCES health.upload_batch,
    source_id        integer CONSTRAINT workout_source_id_fkey REFERENCES health.source,
    provider_id      smallint NOT NULL
                     CONSTRAINT workout_provider_id_fkey REFERENCES health.provider,
    start_offset_min smallint NOT NULL
                     CONSTRAINT workout_start_offset_check CHECK (start_offset_min BETWEEN -1439 AND 1439),
    end_offset_min   smallint NOT NULL
                     CONSTRAINT workout_end_offset_check CHECK (end_offset_min BETWEEN -1439 AND 1439),
    external_id      text NOT NULL
                     CONSTRAINT workout_external_id_check CHECK (char_length(external_id) BETWEEN 1 AND 200),
    name             text NOT NULL
                     CONSTRAINT workout_name_check CHECK (char_length(name) BETWEEN 1 AND 200),
    content_hash     bytea NOT NULL
                     CONSTRAINT workout_content_hash_check CHECK (octet_length(content_hash) = 32),
    CONSTRAINT workout_external_key UNIQUE (provider_id, external_id),
    CONSTRAINT workout_interval_check CHECK (end_at > start_at),
    -- As the upload parser: positive, and at most the elapsed time plus one second.
    CONSTRAINT workout_duration_check CHECK (
        duration_seconds > 0
        AND duration_seconds <= extract(epoch FROM end_at - start_at)::double precision + 1)
);
CREATE INDEX workout_time ON health.workout (provider_id, start_at DESC, workout_id);
-- Keeps the ON DELETE SET NULL trigger cheap when archive rows are removed (measured: about
-- 6 s without it for a 50,000-row delete over 3,000 workouts).
CREATE INDEX workout_archive ON health.workout (archive_id) WHERE archive_id IS NOT NULL;

CREATE TABLE health.workout_conflict (
    workout_id     bigint NOT NULL CONSTRAINT workout_conflict_pkey PRIMARY KEY
                   CONSTRAINT workout_conflict_workout_id_fkey
                   REFERENCES health.workout ON DELETE CASCADE,
    first_batch_id bigint NOT NULL
                   CONSTRAINT workout_conflict_first_batch_id_fkey REFERENCES health.upload_batch,
    last_batch_id  bigint NOT NULL
                   CONSTRAINT workout_conflict_last_batch_id_fkey REFERENCES health.upload_batch,
    CONSTRAINT workout_conflict_batch_order_check CHECK (last_batch_id >= first_batch_id)
);

-- Labels a sample as a per-day total. rank > 0: daily route, arrival order; rank < 0:
-- backfilled, below every earlier label. The newest (largest) rank wins for a day and target.
CREATE TABLE health.daily_total_label (
    rank      bigint NOT NULL CONSTRAINT daily_total_label_pkey PRIMARY KEY
              CONSTRAINT daily_total_label_rank_check CHECK (rank <> 0),
    sample_id bigint NOT NULL
              CONSTRAINT daily_total_label_sample_id_key UNIQUE
              CONSTRAINT daily_total_label_sample_id_fkey REFERENCES health.health_sample,
    batch_id  bigint NOT NULL
              CONSTRAINT daily_total_label_batch_id_fkey REFERENCES health.upload_batch,
    -- The date the total names in its own offset; NULL when it does not start at local midnight.
    local_day date,
    target    text NOT NULL
              CONSTRAINT daily_total_label_target_check
              CHECK (target IN ('steps', 'active_energy_kcal', 'basal_energy_kcal',
                                'exercise_minutes', 'distance_km'))
);
CREATE INDEX daily_total_label_day ON health.daily_total_label (local_day, target, rank DESC);

-- Counters kept in the same transaction as the rows they count.
CREATE TABLE health.sample_stat (
    provider_id  smallint NOT NULL
                 CONSTRAINT sample_stat_provider_id_fkey REFERENCES health.provider,
    metric_id    integer NOT NULL CONSTRAINT sample_stat_metric_id_fkey REFERENCES health.metric,
    sample_count bigint NOT NULL CONSTRAINT sample_stat_count_check CHECK (sample_count >= 0),
    max_span     interval NOT NULL DEFAULT '0'                -- longest end_at - start_at seen
                 CONSTRAINT sample_stat_max_span_check CHECK (max_span >= interval '0'),
    CONSTRAINT sample_stat_pkey PRIMARY KEY (provider_id, metric_id)
);

CREATE TABLE health.archive_stat (
    section      text NOT NULL CONSTRAINT archive_stat_pkey PRIMARY KEY
                 CONSTRAINT archive_stat_section_check
                 CHECK (section IN ('metrics', 'workouts', 'stateOfMind', 'medications',
                                    'symptoms', 'cycleTracking', 'ecg', 'heartRateNotifications')),
    record_count bigint NOT NULL CONSTRAINT archive_stat_count_check CHECK (record_count >= 0)
);
