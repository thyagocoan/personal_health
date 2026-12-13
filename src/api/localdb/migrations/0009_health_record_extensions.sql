-- 0009 health_record_extensions: medicines and supplements with an optional dose-date log, the
-- notes and symptoms journal, training plan revisions, and their timeline branches. Design:
-- docs/architecture/HEALTH_RECORD_EXTENSIONS.md 3.2, 5.1, 6, 7.1 and 9.1, ADR-020 and ADR-015,
-- with the design review findings L7 and L8 (HEALTH_PAGE_AND_CHAT.md 15.2). Number assigned by
-- the lead at build (L1, L8). Forward-only and additive: no earlier file is amended. Rollback is
-- a later forward migration, run only with the owner's agreement, that drops the five tables
-- and replaces health.timeline_event with the 0006 definition again.
--
-- Application-encrypted (nonce (12) || AES-256-GCM || tag (16)); the stores seal and open them:
--   medicine.entry_enc        JSON {name, amount_text, schedule_text, notes}, key purpose
--                             `pg medicine v1`, AAD = medicine_id || 'entry' || revision
--                             (4 bytes, big-endian), so an old ciphertext cannot be replayed under
--                             a new revision. The name is encrypted (OD2). At most 12 KiB + 28.
--   medicine_dose.dose_enc    JSON {time, amount_text, note}, same key purpose, AAD = dose_id ||
--                             'dose'. NULL when all three are empty. At most 2,800 bytes + 28.
--   journal_entry.entry_enc   JSON {time, text, tags}, key purpose `pg journal v1`, AAD =
--                             entry_id || 'journal' || revision. At most 17 KiB + 28.
--
-- Queryable plaintext, kept in the clear because the medicine lane, the timeline and the date
-- windows query it:
--   medicine        start_date, stop_date, kind (medicine | supplement), form (closed set),
--                   revision, created_at, updated_at
--   medicine_dose   medicine_id, taken_on, created_at
--   journal_entry   entry_date, revision, created_at, updated_at
--   training_plan_revision      saved_at, cleared, seeded
--   training_plan_revision_day  weekday, session_type, minutes, intensity (the plan rows, as
--                               health.training_plan_day already holds them, decision D1)
-- No owner-written free text is a column here: the only text columns are the closed sets
-- medicine.kind, medicine.form and the plan rows' weekday, session_type and intensity.
--
-- Residual risk (L7, EX19, accepted in HEALTH_RECORD_EXTENSIONS.md 3.2): dose dates and start
-- and stop dates are in the clear beside the medicine's form. Anyone who can read this database
-- (a pg_dump, a backup file opened with its key, or a session with phi_app rights) can infer a
-- regimen's cadence, for example that an injected medicine is taken weekly, without seeing its
-- name, amount, schedule or notes. The journal's entry dates show on which days notes were
-- written. Encrypting the dates would move the lane and timeline windows into Python over every
-- row; that is possible later if the owner wants it.
--
-- Range limits that depend on today's date (start_date and taken_on no later than today + 366
-- or + 1 days, entry_date no later than today + 1 day) and the 5,000-doses-per-medicine cap are
-- checked in Python: a CHECK must not depend on the clock.

-- One medicine or supplement, as the owner entered it (3.1). Deleting it deletes its doses.
CREATE TABLE health.medicine (
    medicine_id uuid NOT NULL CONSTRAINT medicine_pkey PRIMARY KEY,
    revision    integer NOT NULL CONSTRAINT medicine_revision_check CHECK (revision >= 1),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    start_date  date
                CONSTRAINT medicine_start_date_check CHECK (start_date >= DATE '1900-01-01'),
    stop_date   date
                CONSTRAINT medicine_stop_date_check CHECK (stop_date >= DATE '1900-01-01'),
    kind        text NOT NULL
                CONSTRAINT medicine_kind_check CHECK (kind IN ('medicine', 'supplement')),
    form        text NOT NULL
                CONSTRAINT medicine_form_check
                CHECK (form IN ('tablet', 'capsule', 'liquid', 'injection', 'topical', 'patch',
                                'inhaler', 'drops', 'powder', 'other')),
    entry_enc   bytea NOT NULL
                CONSTRAINT medicine_entry_check
                CHECK (octet_length(entry_enc) BETWEEN 29 AND 12316),               -- 12 KiB + 28
    CONSTRAINT medicine_dates_check
        CHECK (stop_date IS NULL OR start_date IS NULL OR stop_date >= start_date)
);

-- A dose date the owner logged (OD3). Nothing is ever inferred or computed from these rows.
CREATE TABLE health.medicine_dose (
    dose_id     uuid NOT NULL CONSTRAINT medicine_dose_pkey PRIMARY KEY,
    medicine_id uuid NOT NULL
                CONSTRAINT medicine_dose_medicine_id_fkey
                REFERENCES health.medicine ON DELETE CASCADE,
    taken_on    date NOT NULL
                CONSTRAINT medicine_dose_taken_on_check CHECK (taken_on >= DATE '1900-01-01'),
    created_at  timestamptz NOT NULL DEFAULT now(),
    dose_enc    bytea
                CONSTRAINT medicine_dose_enc_check
                CHECK (octet_length(dose_enc) BETWEEN 29 AND 2828)                  -- 2,800 + 28
);
-- One medicine's doses newest first (GET /v1/medicines/{id}/doses, keyset on taken_on and
-- dose_id), the dose count and last dose date per medicine, and the foreign key's cascade.
CREATE INDEX medicine_dose_time
    ON health.medicine_dose (medicine_id, taken_on DESC, dose_id DESC);

-- A journal note (5.1). Only the date is in the clear; tag filters run in Python.
CREATE TABLE health.journal_entry (
    entry_id   uuid NOT NULL CONSTRAINT journal_entry_pkey PRIMARY KEY,
    entry_date date NOT NULL
               CONSTRAINT journal_entry_date_check CHECK (entry_date >= DATE '1900-01-01'),
    revision   integer NOT NULL CONSTRAINT journal_entry_revision_check CHECK (revision >= 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    entry_enc  bytea NOT NULL
               CONSTRAINT journal_entry_enc_check
               CHECK (octet_length(entry_enc) BETWEEN 29 AND 17436)                -- 17 KiB + 28
);
-- GET /v1/journal: a date window newest first, keyset on (entry_date, entry_id).
CREATE INDEX journal_entry_date ON health.journal_entry (entry_date DESC, entry_id);

-- Training plan revisions (7.1, OD4): appended in the transaction that saves or clears the
-- plan, never changed. A cleared revision has no day rows; any other has all seven, checked at
-- commit. A seeded revision records the plan found on first read and is never a clearing.
-- phi_app may SELECT and INSERT only; rows go only with the owner profile (ON DELETE CASCADE).
CREATE TABLE health.training_plan_revision (
    revision_id  bigint GENERATED ALWAYS AS IDENTITY
                 CONSTRAINT training_plan_revision_pkey PRIMARY KEY,
    saved_at     timestamptz NOT NULL,
    cleared      boolean NOT NULL,
    seeded       boolean NOT NULL DEFAULT false,
    profile_slot boolean NOT NULL DEFAULT true
                 CONSTRAINT training_plan_revision_profile_fkey
                 REFERENCES health.owner_profile (slot) ON DELETE CASCADE,
    CONSTRAINT training_plan_revision_seeded_check CHECK (NOT (seeded AND cleared))
);

-- The plan of one revision, with the checks of health.training_plan_day (0005).
CREATE TABLE health.training_plan_revision_day (
    revision_id  bigint NOT NULL
                 CONSTRAINT training_plan_revision_day_revision_fkey
                 REFERENCES health.training_plan_revision ON DELETE CASCADE,
    minutes      smallint,
    weekday      text NOT NULL
                 CONSTRAINT training_plan_revision_day_weekday_check
                 CHECK (weekday IN ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')),
    session_type text NOT NULL
                 CONSTRAINT training_plan_revision_day_session_type_check
                 CHECK (session_type IN ('rest', 'run', 'walk', 'cycle', 'swim', 'strength',
                                         'hiit', 'yoga', 'sport', 'other')),
    intensity    text
                 CONSTRAINT training_plan_revision_day_intensity_check
                 CHECK (intensity IN ('easy', 'moderate', 'hard')),
    CONSTRAINT training_plan_revision_day_pkey PRIMARY KEY (revision_id, weekday),
    CONSTRAINT training_plan_revision_day_session_check CHECK (
        (session_type = 'rest' AND minutes IS NULL AND intensity IS NULL)
        OR (session_type <> 'rest' AND minutes IS NOT NULL AND minutes BETWEEN 1 AND 600))
);

REVOKE UPDATE, DELETE ON TABLE health.training_plan_revision FROM phi_app;
REVOKE UPDATE, DELETE ON TABLE health.training_plan_revision_day FROM phi_app;

-- A revision holds no day rows when it clears the plan and all seven otherwise, checked at
-- commit so a store can insert the revision and then its days. A revision deleted in the same
-- transaction (with the profile) is skipped.
CREATE FUNCTION health.check_plan_revision() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    revisions bigint[] := ARRAY[]::bigint[];
    revision bigint;
    is_cleared boolean;
    days bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        revisions := revisions || OLD.revision_id;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        revisions := revisions || NEW.revision_id;
    END IF;
    FOREACH revision IN ARRAY revisions LOOP
        SELECT r.cleared INTO is_cleared
            FROM health.training_plan_revision r WHERE r.revision_id = revision;
        CONTINUE WHEN NOT FOUND;
        SELECT count(*) INTO days
            FROM health.training_plan_revision_day d WHERE d.revision_id = revision;
        IF days <> (CASE WHEN is_cleared THEN 0 ELSE 7 END) THEN
            RAISE EXCEPTION USING
                ERRCODE = '23514',
                CONSTRAINT = TG_NAME,
                MESSAGE = 'a plan revision has all seven days, or none when it clears the plan';
        END IF;
    END LOOP;
    RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER training_plan_revision_complete
    AFTER INSERT OR UPDATE ON health.training_plan_revision
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION health.check_plan_revision();

CREATE CONSTRAINT TRIGGER training_plan_revision_day_complete
    AFTER INSERT OR UPDATE OR DELETE ON health.training_plan_revision_day
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION health.check_plan_revision();

-- health.timeline_event: the 0006 definition (the latest; 0007 and 0008 do not replace it)
-- restated unchanged, with four branches added at the end. Columns keep their names, order and
-- types, as CREATE OR REPLACE VIEW requires. Medicine branches carry the date and the closed-set
-- form under the fixed title 'Medicine'; journal branches carry the date only under the fixed
-- title 'Journal entry'. No name, amount, schedule, note, text or tag reaches the view.
-- kind        workout, daily_total, sleep_summary, body_measurement, health_record, document,
--             lab_result, crosscheck, reminder, medicine_start, medicine_stop, medicine_dose,
--             journal
CREATE OR REPLACE VIEW health.timeline_event AS
SELECT 'workout'::text AS kind,
       'workout:' || w.workout_id AS event_id,
       ((w.start_at AT TIME ZONE 'UTC') + make_interval(mins => w.start_offset_min))::date
           AS event_date,
       w.start_at AS event_at,
       w.end_at AS end_at,
       w.name AS title,
       jsonb_build_object('duration_seconds', w.duration_seconds) AS detail,
       NULL::uuid AS document_id
FROM health.workout w
WHERE w.provider_id = 1
UNION ALL
SELECT 'daily_total',
       'daily_total:' || d.target || ':' || d.local_day,
       d.local_day,
       NULL,
       NULL,
       d.target,
       jsonb_build_object('value', d.value, 'unit', d.unit),
       NULL
FROM health.daily_total_current d
UNION ALL
-- A sleep summary names its own day: the date of its start in its own offset.
SELECT 'sleep_summary',
       'sleep_summary:' || s.sample_id,
       ((s.start_at AT TIME ZONE 'UTC') + make_interval(mins => s.start_offset_min))::date,
       s.start_at,
       s.end_at,
       m.name,
       jsonb_build_object('value', s.value, 'unit', u.label),
       NULL
FROM health.metric m
CROSS JOIN LATERAL (
    SELECT * FROM health.health_sample x WHERE x.provider_id = 1 AND x.metric_id = m.metric_id
    OFFSET 0) s
JOIN health.unit u ON u.unit_id = s.unit_id
WHERE m.name = 'sleep_total'
UNION ALL
SELECT 'body_measurement',
       'body_measurement:' || b.measurement_id,
       (b.recorded_at AT TIME ZONE 'UTC')::date,
       b.recorded_at,
       NULL,
       b.kind,
       jsonb_build_object('value', b.value, 'source', 'profile'),
       NULL
FROM health.body_measurement b
WHERE b.value IS NOT NULL
UNION ALL
-- Apple weight and height readings (health_overview.WEIGHT and HEIGHT names).
SELECT 'body_measurement',
       'body_sample:' || s.sample_id,
       ((s.start_at AT TIME ZONE 'UTC') + make_interval(mins => s.start_offset_min))::date,
       s.start_at,
       NULL,
       m.name,
       jsonb_build_object('value', s.value, 'unit', u.label, 'source', 'apple'),
       NULL
FROM health.metric m
CROSS JOIN LATERAL (
    SELECT * FROM health.health_sample x WHERE x.provider_id = 1 AND x.metric_id = m.metric_id
    OFFSET 0) s
JOIN health.unit u ON u.unit_id = s.unit_id
WHERE m.name IN ('weight', 'weight_body_mass', 'weight_and_body_mass', 'body_mass', 'height')
UNION ALL
-- Archive-only categories. The section is the title; names and content stay encrypted.
SELECT 'health_record',
       'archive:' || a.archive_id,
       ((a.start_at AT TIME ZONE 'UTC') + make_interval(mins => a.start_offset_min))::date,
       a.start_at,
       NULL,
       a.section,
       jsonb_build_object('section', a.section),
       NULL
FROM health.apple_archive_record a
WHERE a.section NOT IN ('metrics', 'workouts') AND a.start_at IS NOT NULL
UNION ALL
SELECT 'document',
       'document:' || replace(d.document_id::text, '-', ''),
       coalesce(d.document_date, (d.created_at AT TIME ZONE 'UTC')::date),
       NULL,
       NULL,
       d.title,
       jsonb_build_object('category', d.category, 'media_type', d.media_type,
                          'date_source', d.date_source),
       d.document_id
FROM health.clinical_document d
UNION ALL
SELECT 'lab_result',
       'lab_result:' || replace(r.result_id::text, '-', ''),
       r.result_date,
       NULL,
       NULL,
       r.name,
       jsonb_build_object('value', r.value_text, 'unit', r.unit, 'exam_key', r.exam_key,
                          'verification', r.verification),
       r.document_id
FROM health.lab_result r
UNION ALL
-- The last cross-check of a document, on the UTC date it ran. Machine-checked: the title is a
-- fixed label and the detail holds counts only, never values.
SELECT 'crosscheck',
       'crosscheck:' || replace(c.document_id::text, '-', ''),
       (c.checked_at AT TIME ZONE 'UTC')::date,
       c.checked_at,
       NULL,
       'Cross-check',
       jsonb_build_object('model', c.model, 'date_status', c.date_status,
                          'imported', c.imported, 'pending', c.pending,
                          'model_pending', c.model_pending, 'agree', c.agree_count,
                          'value_mismatch', c.value_mismatch_count,
                          'unit_mismatch', c.unit_mismatch_count,
                          'local_only', c.local_only_count, 'model_only', c.model_only_count,
                          'unrecognised', c.unrecognised_count,
                          'not_covered', c.not_covered_count),
       c.document_id
FROM health.document_crosscheck c
UNION ALL
SELECT 'reminder',
       'reminder:' || replace(rm.uid::text, '-', ''),
       rm.next_date,
       NULL,
       NULL,
       'Appointment reminder',
       jsonb_build_object('interval_days', rm.interval_days),
       NULL
FROM health.reminder rm
UNION ALL
-- 0009: medicines and the journal. Dates and form only; the title is a fixed label.
SELECT 'medicine_start',
       'medicine_start:' || replace(md.medicine_id::text, '-', ''),
       md.start_date,
       NULL,
       NULL,
       'Medicine',
       jsonb_build_object('form', md.form),
       NULL
FROM health.medicine md
WHERE md.start_date IS NOT NULL
UNION ALL
SELECT 'medicine_stop',
       'medicine_stop:' || replace(md.medicine_id::text, '-', ''),
       md.stop_date,
       NULL,
       NULL,
       'Medicine',
       jsonb_build_object('form', md.form),
       NULL
FROM health.medicine md
WHERE md.stop_date IS NOT NULL
UNION ALL
SELECT 'medicine_dose',
       'medicine_dose:' || replace(ds.dose_id::text, '-', ''),
       ds.taken_on,
       NULL,
       NULL,
       'Medicine',
       jsonb_build_object('form', md.form),
       NULL
FROM health.medicine_dose ds
JOIN health.medicine md ON md.medicine_id = ds.medicine_id
UNION ALL
SELECT 'journal',
       'journal:' || replace(j.entry_id::text, '-', ''),
       j.entry_date,
       NULL,
       NULL,
       'Journal entry',
       '{}'::jsonb,
       NULL
FROM health.journal_entry j;
REVOKE INSERT, UPDATE, DELETE ON TABLE health.timeline_event FROM phi_app;
