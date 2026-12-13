-- 0012 exam plan: the owner's plan for the next sample of each exam, one row per exam key.
-- Design: docs/architecture/PANEL_EXAM_PLANNING.md 3.2, 5.7 and 6.1 to 6.3 (EXAMS-03), ADR-023
-- and ADR-015. Number assigned by the lead at build (L8), after 0011_planning.
--
-- Forward-only and additive: one new table. No earlier file is amended, no earlier table is
-- altered and no existing row changes. The owner's earlier per-request intervals
-- (followup_item.override_every and override_unit) stay where they are and are read through,
-- never copied or rewritten (6.3). Rollback: older code ignores the table; a later forward
-- migration may drop it, only with the owner's agreement and after a backup (12).
--
-- Modes (3.2): 'interval' (every and unit, from the owner or chosen from a publication),
-- 'date' (a typed target date) and 'none' (the owner chose no next date). set_on is the
-- owner's local date when the plan was saved; a 'date' plan is used up once a sample dated
-- after it is saved (derived on read, nothing is written then). Limits are
-- clinical_exams.INTERVAL_LIMITS. The store mirrors every CHECK and answers 422 first (9.1 M2);
-- it also checks what a CHECK cannot: the exam key is in the catalogue, a typed date is today
-- or later and at most five years ahead, the evidence keys are the closed set of 6.1, and the
-- chosen interval lies within the mention's range and unit.
--
-- Queryable plaintext under decision D1, like the rest of the clinical record: every column.
-- exam_key, mode, every, unit, interval_source, target_date, set_on and the times show which
-- tests the owner plans and when. evidence is a snapshot of public text chosen by the owner
-- (publication title, journal, year, study types, the verbatim quote, the interval as printed,
-- the AI's population category, extraction metadata and the mention and canonical keys); the
-- choice itself is owner data. Nothing here is application-encrypted, sent anywhere or
-- shareable in the chat (10, ADR-018 unchanged). Residual (11): anyone who can read this
-- database can see which tests the owner plans, as for all clinical rows today.
--
-- Reset: the 'clinical' scope of localdb.maintenance. Backups: part of the phi_local dump.

CREATE TABLE health.exam_plan (
    exam_key        text NOT NULL
                    CONSTRAINT exam_plan_pkey PRIMARY KEY
                    CONSTRAINT exam_plan_exam_key_check CHECK (exam_key ~ '^[a-z0-9_]{1,64}$'),
    mode            text NOT NULL
                    CONSTRAINT exam_plan_mode_check CHECK (mode IN ('interval', 'date', 'none')),
    every           integer,
    unit            text
                    CONSTRAINT exam_plan_unit_check
                    CHECK (unit IN ('days', 'weeks', 'months', 'years')),
    interval_source text
                    CONSTRAINT exam_plan_interval_source_check
                    CHECK (interval_source IN ('owner', 'evidence')),
    target_date     date
                    CONSTRAINT exam_plan_target_date_check
                    CHECK (target_date >= DATE '1900-01-01'),
    set_on          date NOT NULL,
    -- Snapshot of the chosen mention, only for interval_source 'evidence' (6.1).
    evidence        jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT exam_plan_shape_check CHECK (
        (mode = 'interval' AND every IS NOT NULL AND unit IS NOT NULL
            AND interval_source IS NOT NULL AND target_date IS NULL)
        OR (mode = 'date' AND target_date IS NOT NULL AND every IS NULL AND unit IS NULL
            AND interval_source IS NULL)
        OR (mode = 'none' AND every IS NULL AND unit IS NULL AND interval_source IS NULL
            AND target_date IS NULL)),
    -- A CASE, not ORs of comparisons: with every set and unit NULL each OR branch would be
    -- NULL and the CHECK would pass.
    CONSTRAINT exam_plan_value_check CHECK (
        every IS NULL OR CASE unit
            WHEN 'days' THEN every BETWEEN 1 AND 730
            WHEN 'weeks' THEN every BETWEEN 1 AND 104
            WHEN 'months' THEN every BETWEEN 1 AND 60
            WHEN 'years' THEN every BETWEEN 1 AND 5
            ELSE false END),
    -- coalesce: interval_source is NULL for 'date' and 'none', and a NULL comparison would let
    -- evidence through on those modes.
    CONSTRAINT exam_plan_evidence_check CHECK (
        coalesce(interval_source = 'evidence', false) = (evidence IS NOT NULL)
        AND (evidence IS NULL
             OR (jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 4096)))
);
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE health.exam_plan TO phi_app;
