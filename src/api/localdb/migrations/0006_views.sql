-- 0006 views: the current daily total per day and target, and the timeline of non-sample
-- events. Design: docs/architecture/LOCAL_STORAGE.md 2.7 and 3.4. Plain views: nothing to
-- refresh. phi_app gets SELECT on them through the default privileges of 0001 (views are
-- tables for privilege purposes); INSERT, UPDATE and DELETE are revoked below because the
-- views are not meant to be written through.
--
-- Raw samples are deliberately not events; daily totals stand in for them. Cross-check runs
-- (0004) are events; their compared rows and AI drafts are not, and neither are sends or
-- calendar entries.

-- The newest-ranked label per local day and target (rank > 0 daily route in arrival order,
-- rank < 0 backfilled below every earlier label; the largest rank wins).
CREATE VIEW health.daily_total_current AS
SELECT DISTINCT ON (l.local_day, l.target)
       l.local_day,
       l.target,
       l.rank,
       l.sample_id,
       l.batch_id,
       s.value,
       u.label AS unit,
       s.start_at,
       s.start_offset_min
FROM health.daily_total_label l
JOIN health.health_sample s ON s.sample_id = l.sample_id
JOIN health.unit u ON u.unit_id = s.unit_id
WHERE l.local_day IS NOT NULL
ORDER BY l.local_day, l.target, l.rank DESC;
REVOKE INSERT, UPDATE, DELETE ON TABLE health.daily_total_current FROM phi_app;

-- kind        workout, daily_total, sleep_summary, body_measurement, health_record, document,
--             lab_result, crosscheck, reminder
-- event_id    '<kind>:<key>', stable; uuid keys as the API's 32 hex characters
-- event_date  calendar date in the record's own offset, or the stated date. Profile
--             measurements and document upload times have no offset and use UTC.
-- event_at    NULL for date-only events; end_at for intervals
-- detail      small kind-specific summary; never the encrypted payloads
-- Reading pattern: WHERE event_date BETWEEN $1 AND $2
--                  ORDER BY event_date DESC, event_at DESC NULLS LAST, event_id LIMIT 200
-- Sample branches start from the metric and reach samples through the (provider, metric,
-- time) index; OFFSET 0 keeps the planner from flattening the subquery into a scan of every
-- sample (EXPLAIN on 2M rows, STORAGE-05).
CREATE VIEW health.timeline_event AS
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
FROM health.reminder rm;
REVOKE INSERT, UPDATE, DELETE ON TABLE health.timeline_event FROM phi_app;
