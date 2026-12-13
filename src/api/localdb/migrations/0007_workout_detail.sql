-- 0007 workout details and the training preference. Design: docs/architecture/TRAINING_WORKOUTS.md
-- 2.2, 2.3 and 2.7, ADR-017 (with its amendment: H1, M2, L6, L7, L8) and ADR-015. Forward-only;
-- 0002 is not amended. Rollback (ADR-017) is a later forward migration that drops both tables;
-- the originals in apple_archive_record are untouched.
--
-- Application-encrypted (nonce (12) || AES-256-GCM || tag (16), key purpose
-- `pg workout detail v1`, as the SQLite workout_detail table seals them):
--   summary_enc  JSON summary without name and source (health.workout holds those): the
--                derived values, has_route, route_points, has_heart_rate_series,
--                unmapped_name and completeness. AAD = ref || 'summary' || derivation_version
--                (2 bytes, big-endian).
--   detail_enc   zlib(JSON detail): route, series, splits, segments, laps, events, and every
--                free-text field of the upload other than name and source (stroke style,
--                salinity, event and segment type text, unconverted unit labels). AAD = ref ||
--                'detail' || derivation_version (2 bytes, big-endian). Read with the 4 MiB
--                decompression cap of sync_store.MAX_DETAIL_JSON_BYTES.
-- The version in the associated data means a row cannot be replayed under another version.
--
-- Queryable plaintext: which workout and archived original a detail belongs to, its ref and
-- derivation version; the map mode, zoom cap and the owner's heart-rate zone limits.
-- No coordinate, bounding box, series value or free text is a column here (L8): the only text
-- column in this file is workout_preference.map_mode, a closed set.

-- One derived detail per workout, from an original whose summary matches the saved workout
-- (TRAINING_WORKOUTS.md 2.3). The most complete current-version derivation wins; a row from an
-- older derivation_version is always replaced; on a tie the stored row stays.
-- ref is the public handle: the first 16 bytes of HMAC(pg archive identity key,
-- 'workout ref' || provider || external_id), shown as 32 lowercase hex characters (L6).
CREATE TABLE health.workout_detail (
    workout_id         bigint NOT NULL CONSTRAINT workout_detail_pkey PRIMARY KEY
                       CONSTRAINT workout_detail_workout_id_fkey
                       REFERENCES health.workout ON DELETE CASCADE,
    -- The original the detail was derived from; without it the detail goes too.
    archive_id         bigint NOT NULL
                       CONSTRAINT workout_detail_archive_id_fkey
                       REFERENCES health.apple_archive_record ON DELETE CASCADE,
    derivation_version smallint NOT NULL
                       CONSTRAINT workout_detail_version_check CHECK (derivation_version >= 1),
    ref                bytea NOT NULL
                       CONSTRAINT workout_detail_ref_key UNIQUE
                       CONSTRAINT workout_detail_ref_check CHECK (octet_length(ref) = 16),
    summary_enc        bytea NOT NULL
                       CONSTRAINT workout_detail_summary_check
                       CHECK (octet_length(summary_enc) BETWEEN 29 AND 65564),       -- 64 KiB + 28
    detail_enc         bytea NOT NULL
                       CONSTRAINT workout_detail_payload_check
                       CHECK (octet_length(detail_enc) BETWEEN 29 AND 8388636)       -- 8 MiB + 28
);
-- Already compressed and encrypted: stored out of line without another compression attempt.
ALTER TABLE health.workout_detail ALTER COLUMN detail_enc SET STORAGE EXTERNAL;
CREATE INDEX workout_detail_archive ON health.workout_detail (archive_id);

-- The owner's training settings (training_preferences.py): one row, or none, which reads as
-- DEFAULT_MAP_MODE. Deliberately no foreign key to owner_profile (H1): saving or clearing the
-- profile never touches it. map_mode has no default (M2): the application writes it on every
-- save, so the default lives in one constant in the code. Zone limits are whole beats per
-- minute from 1 to 400, 2 to 7 of them, each above the one before; NULL means no zones. The
-- zone note is free text, so it is encrypted (key purpose `pg workout preference v1`,
-- AAD 'workout preference note v1'; at most 200 characters, 4 bytes each, + 28) and only
-- exists with zones.
CREATE TABLE health.workout_preference (
    singleton        boolean NOT NULL DEFAULT true CONSTRAINT workout_preference_pkey PRIMARY KEY
                     CONSTRAINT workout_preference_singleton_check CHECK (singleton),
    map_max_zoom     smallint NOT NULL DEFAULT 15
                     CONSTRAINT workout_preference_zoom_check CHECK (map_max_zoom BETWEEN 12 AND 17),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    hr_zone_upper    smallint[],
    hr_zone_note_enc bytea
                     CONSTRAINT workout_preference_note_check
                     CHECK (octet_length(hr_zone_note_enc) BETWEEN 29 AND 828),
    map_mode         text NOT NULL
                     CONSTRAINT workout_preference_map_check CHECK (map_mode IN ('off', 'ask', 'auto')),
    -- Index n beyond the array is NULL, so each comparison only binds where both exist.
    CONSTRAINT workout_preference_zones_check CHECK (
        hr_zone_upper IS NULL
        OR (cardinality(hr_zone_upper) BETWEEN 2 AND 7 AND array_ndims(hr_zone_upper) = 1
            AND array_lower(hr_zone_upper, 1) = 1 AND array_position(hr_zone_upper, NULL) IS NULL
            AND 1 <= ALL (hr_zone_upper) AND 400 >= ALL (hr_zone_upper)
            AND hr_zone_upper[1] < hr_zone_upper[2]
            AND coalesce(hr_zone_upper[2] < hr_zone_upper[3], true)
            AND coalesce(hr_zone_upper[3] < hr_zone_upper[4], true)
            AND coalesce(hr_zone_upper[4] < hr_zone_upper[5], true)
            AND coalesce(hr_zone_upper[5] < hr_zone_upper[6], true)
            AND coalesce(hr_zone_upper[6] < hr_zone_upper[7], true))),
    CONSTRAINT workout_preference_note_zones_check
        CHECK (hr_zone_note_enc IS NULL OR hr_zone_upper IS NOT NULL)
);
