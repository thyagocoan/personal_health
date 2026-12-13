-- 0004 cross-check records, AI drafts, the send (egress) log and calendar events. Design:
-- docs/architecture/LOCAL_STORAGE.md 2.4, 9.1 (L1, M2) and 9.2 (CROSSCHECK-URINE). Shapes
-- follow personal_clinical.ClinicalStore (record_crosscheck, _model_drafts, log_egress,
-- finish_egress, egress, _calendar_events) and panel_crosscheck (compare, model_drafts,
-- resolve_date) as read on 11 December 2026. Every CHECK here is mirrored by the store (M2).
--
-- New tables only: columns of the 0003 tables (document date source, the marks of an approved
-- AI draft on lab_result, request intervals, the owner's repeat interval) are declared in 0003.
--
-- Queryable plaintext (decision D1): when and with which model a document was cross-checked,
-- the pages sent, the date comparison, counts, each compared row (exam, page, both readings'
-- value and unit, the name and section as the AI model printed them); the AI drafts waiting
-- for the owner; every send (document id and title, model, pages, provider policy, outcome,
-- counts); calendar events (start date, interval, source). No page image, request or response
-- body is stored anywhere.

-- The last cross-check of a document (ClinicalStore.record_crosscheck), replaced by each run.
-- `checked_at` is the record's "at". The date columns are panel_crosscheck.resolve_date:
-- 'missing' (no single local date), 'local_only' (the AI model printed none), 'agreed' (used
-- for import) or 'mismatch'. date_model holds the dates as the AI model printed them.
CREATE TABLE health.document_crosscheck (
    document_id         uuid NOT NULL CONSTRAINT document_crosscheck_pkey PRIMARY KEY
                        CONSTRAINT document_crosscheck_document_id_fkey
                        REFERENCES health.clinical_document ON DELETE CASCADE,
    checked_at          timestamptz NOT NULL,
    date_local          date
                        CONSTRAINT document_crosscheck_date_local_check
                        CHECK (date_local >= DATE '1900-01-01'),
    date_used           date,
    pages_total         integer NOT NULL,                    -- >= 1: see pages_sent_check
    imported            integer NOT NULL,
    pending             integer NOT NULL,
    model_pending       integer NOT NULL,
    -- counts: rows per outcome, the AI model's rows that named no exam, and local rows on pages
    -- that were not sent.
    agree_count         integer NOT NULL,
    value_mismatch_count integer NOT NULL,
    unit_mismatch_count integer NOT NULL,
    local_only_count    integer NOT NULL,
    model_only_count    integer NOT NULL,
    unrecognised_count  integer NOT NULL,
    not_covered_count   integer NOT NULL,
    pages_sent          integer[] NOT NULL,
    date_model          text[] NOT NULL DEFAULT '{}',
    model               text NOT NULL                          -- the model that answered
                        CONSTRAINT document_crosscheck_model_check
                        CHECK (char_length(model) BETWEEN 1 AND 200),
    model_requested     text NOT NULL
                        CONSTRAINT document_crosscheck_model_requested_check
                        CHECK (char_length(model_requested) BETWEEN 1 AND 200),
    date_status         text NOT NULL
                        CONSTRAINT document_crosscheck_date_status_check
                        CHECK (date_status IN ('missing', 'local_only', 'agreed', 'mismatch')),
    provider_policy     jsonb NOT NULL
                        CONSTRAINT document_crosscheck_provider_check
                        CHECK (jsonb_typeof(provider_policy) = 'object'),
    CONSTRAINT document_crosscheck_counts_check CHECK (
        imported >= 0 AND pending >= 0 AND model_pending >= 0 AND agree_count >= 0
        AND value_mismatch_count >= 0 AND unit_mismatch_count >= 0 AND local_only_count >= 0
        AND model_only_count >= 0 AND unrecognised_count >= 0 AND not_covered_count >= 0),
    -- One-dimensional, from 1, no NULL, every page within the document.
    CONSTRAINT document_crosscheck_pages_sent_check CHECK (
        cardinality(pages_sent) >= 1 AND array_ndims(pages_sent) = 1
        AND array_lower(pages_sent, 1) = 1 AND array_position(pages_sent, NULL) IS NULL
        AND 1 <= ALL (pages_sent) AND pages_total >= ALL (pages_sent)),
    CONSTRAINT document_crosscheck_date_model_check CHECK (
        cardinality(date_model) <= 400
        AND (cardinality(date_model) = 0
             OR (array_ndims(date_model) = 1 AND array_lower(date_model, 1) = 1
                 AND array_position(date_model, NULL) IS NULL))),
    CONSTRAINT document_crosscheck_date_status_shape_check CHECK (
        (date_status = 'missing' AND date_local IS NULL AND date_used IS NULL)
        OR (date_status = 'local_only' AND date_local IS NOT NULL AND date_used IS NULL
            AND cardinality(date_model) = 0)
        OR (date_status = 'agreed' AND date_local IS NOT NULL
            AND date_used IS NOT NULL AND date_used = date_local
            AND cardinality(date_model) >= 1)
        OR (date_status = 'mismatch' AND date_local IS NOT NULL AND date_used IS NULL
            AND cardinality(date_model) >= 1))
);

-- The record's rows: items[] in their order, then unrecognised[] (outcome 'unrecognised'), in
-- one ordinal sequence per document. local_* is the local reading, model_* the AI model's.
-- match_key is the content key (ClinicalStore._item_key, the same folding as
-- review_candidate.match_key) of the local row behind an item; it decides `saved` and which
-- local candidates an agreed item imports. printed_* is the row as the AI model printed it.
CREATE TABLE health.crosscheck_item (
    document_id     uuid NOT NULL
                    CONSTRAINT crosscheck_item_document_id_fkey
                    REFERENCES health.document_crosscheck ON DELETE CASCADE,
    ordinal         integer NOT NULL CONSTRAINT crosscheck_item_ordinal_check CHECK (ordinal >= 0),
    page            integer NOT NULL CONSTRAINT crosscheck_item_page_check CHECK (page >= 1),
    duplicate       boolean NOT NULL DEFAULT false,         -- two readings for one exam and page
    date_mismatch   boolean NOT NULL DEFAULT false,         -- no agreed date: nothing imported
    saved           boolean NOT NULL DEFAULT false,         -- the local row is a saved result
    outcome         text NOT NULL
                    CONSTRAINT crosscheck_item_outcome_check
                    CHECK (outcome IN ('agree', 'value_mismatch', 'unit_mismatch', 'local_only',
                                       'model_only', 'unrecognised')),
    exam_key        text CONSTRAINT crosscheck_item_exam_key_check CHECK (char_length(exam_key) >= 1),
    name            text CONSTRAINT crosscheck_item_name_check CHECK (char_length(name) >= 1),
    local_value     text,
    local_unit      text,
    model_value     text,
    model_unit      text,
    match_key       text CONSTRAINT crosscheck_item_match_key_check CHECK (char_length(match_key) >= 1),
    printed_name    text
                    CONSTRAINT crosscheck_item_printed_name_check
                    CHECK (char_length(printed_name) BETWEEN 1 AND 160),
    printed_section text
                    CONSTRAINT crosscheck_item_printed_section_check
                    CHECK (char_length(printed_section) BETWEEN 1 AND 300),
    CONSTRAINT crosscheck_item_pkey PRIMARY KEY (document_id, ordinal),
    CONSTRAINT crosscheck_item_local_pair_check CHECK ((local_value IS NULL) = (local_unit IS NULL)),
    CONSTRAINT crosscheck_item_model_pair_check CHECK ((model_value IS NULL) = (model_unit IS NULL)),
    -- Which readings each outcome has.
    CONSTRAINT crosscheck_item_outcome_shape_check CHECK (
        (outcome IN ('agree', 'value_mismatch', 'unit_mismatch')
            AND local_value IS NOT NULL AND model_value IS NOT NULL)
        OR (outcome = 'local_only' AND local_value IS NOT NULL AND model_value IS NULL)
        OR (outcome IN ('model_only', 'unrecognised') AND local_value IS NULL
            AND model_value IS NOT NULL)),
    CONSTRAINT crosscheck_item_match_key_pair_check CHECK ((match_key IS NULL) = (local_value IS NULL)),
    -- Rows only the AI model read keep how it printed them; no other row has a printed name.
    CONSTRAINT crosscheck_item_printed_check CHECK (
        (outcome IN ('model_only', 'unrecognised')) = (printed_name IS NOT NULL)
        AND (printed_section IS NULL OR printed_name IS NOT NULL)),
    -- An unrecognised row named no exam and is not an item: it has no item flags.
    CONSTRAINT crosscheck_item_unrecognised_check CHECK (
        outcome <> 'unrecognised'
        OR (exam_key IS NULL AND name IS NOT NULL AND NOT duplicate AND NOT date_mismatch
            AND NOT saved)),
    CONSTRAINT crosscheck_item_model_only_check CHECK (outcome <> 'model_only' OR exam_key IS NOT NULL)
);

-- Values only the AI model read, waiting for the owner (a document's `_model_drafts`, made by
-- panel_crosscheck.model_drafts). Never a result until the owner approves one; approved is
-- lab_result.match_key = model_draft.match_key within the document, as for review_candidate.
-- The review lists them after the local candidates, in ordinal order. A draft that named no
-- exam ('unrecognised') has no exam key and name_mapping 'none'. `stale` marks a draft
-- without the printed name, which cannot be accepted (personal_clinical._stale_draft); it is
-- derived, so it cannot disagree with printed_name.
CREATE TABLE health.model_draft (
    document_id     uuid NOT NULL
                    CONSTRAINT model_draft_document_id_fkey
                    REFERENCES health.clinical_document ON DELETE CASCADE,
    ordinal         integer NOT NULL CONSTRAINT model_draft_ordinal_check CHECK (ordinal >= 0),
    source_page     integer NOT NULL CONSTRAINT model_draft_source_page_check CHECK (source_page >= 1),
    stale           boolean GENERATED ALWAYS AS (printed_name IS NULL) STORED,
    source          text NOT NULL DEFAULT 'model'
                    CONSTRAINT model_draft_source_check CHECK (source = 'model'),
    outcome         text NOT NULL
                    CONSTRAINT model_draft_outcome_check CHECK (outcome IN ('model_only', 'unrecognised')),
    exam_key        text CONSTRAINT model_draft_exam_key_check CHECK (char_length(exam_key) >= 1),
    name            text NOT NULL CONSTRAINT model_draft_name_check CHECK (char_length(name) BETWEEN 1 AND 160),
    -- Limits are openrouter_client._FIELD_LIMITS; the range is panel_crosscheck.MAX_REFERENCE_CHARS.
    value_text      text NOT NULL
                    CONSTRAINT model_draft_value_text_check CHECK (char_length(value_text) BETWEEN 1 AND 80),
    unit            text NOT NULL DEFAULT ''
                    CONSTRAINT model_draft_unit_check CHECK (char_length(unit) <= 60),
    reference_range text
                    CONSTRAINT model_draft_reference_range_check
                    CHECK (char_length(reference_range) BETWEEN 1 AND 120),
    printed_name    text
                    CONSTRAINT model_draft_printed_name_check CHECK (char_length(printed_name) BETWEEN 1 AND 160),
    printed_section text
                    CONSTRAINT model_draft_printed_section_check
                    CHECK (char_length(printed_section) BETWEEN 1 AND 300),
    name_mapping    text CONSTRAINT model_draft_name_mapping_check CHECK (name_mapping = 'none'),
    match_key       text NOT NULL                               -- folded name, value, unit, page
                    CONSTRAINT model_draft_match_key_check CHECK (char_length(match_key) >= 1),
    CONSTRAINT model_draft_pkey PRIMARY KEY (document_id, ordinal),
    -- One row is never listed twice (personal_clinical._merge_model_drafts).
    CONSTRAINT model_draft_match_key_key UNIQUE (document_id, match_key),
    CONSTRAINT model_draft_printed_pair_check CHECK (printed_section IS NULL OR printed_name IS NOT NULL),
    -- A draft names an exam exactly when it is 'model_only'; otherwise its name stays unmapped.
    CONSTRAINT model_draft_outcome_shape_check CHECK (
        (outcome = 'model_only' AND exam_key IS NOT NULL AND name_mapping IS NULL)
        OR (outcome = 'unrecognised' AND exam_key IS NULL AND name_mapping IS NOT NULL))
);

-- Every send of document pages to the hosted model, written before the pages leave
-- (ClinicalStore.log_egress), newest first by `sequence`. document_id has no foreign key: the
-- record outlives the document. The send's outcome is its egress_completion row; a send
-- without one reads as 'started' with 0 requests.
--
-- L1: phi_app may only SELECT and INSERT these two tables, so the application cannot rewrite
-- or remove what was sent. This protects against application defects; anyone with the
-- migrator password or the Docker disk can still change them (decision D1, R1). Blanking
-- titles on reset (D4) therefore runs as phi_migrator.
CREATE TABLE health.egress_log (
    egress_id       uuid NOT NULL CONSTRAINT egress_log_pkey PRIMARY KEY,
    sequence        bigint GENERATED ALWAYS AS IDENTITY
                    CONSTRAINT egress_log_sequence_key UNIQUE,
    started_at      timestamptz NOT NULL,
    document_id     uuid NOT NULL,
    page_count      integer NOT NULL,
    pages           integer[] NOT NULL,
    document_title  text                                    -- NULL once blanked by a reset (D4)
                    CONSTRAINT egress_log_document_title_check
                    CHECK (char_length(document_title) BETWEEN 1 AND 160),
    model           text NOT NULL                           -- the model requested
                    CONSTRAINT egress_log_model_check CHECK (char_length(model) BETWEEN 1 AND 200),
    provider_policy jsonb NOT NULL
                    CONSTRAINT egress_log_provider_check CHECK (jsonb_typeof(provider_policy) = 'object'),
    CONSTRAINT egress_log_pages_check CHECK (
        page_count = cardinality(pages) AND page_count >= 1 AND array_ndims(pages) = 1
        AND array_lower(pages, 1) = 1 AND array_position(pages, NULL) IS NULL AND 1 <= ALL (pages))
);
REVOKE ALL ON TABLE health.egress_log FROM phi_app;
GRANT SELECT, INSERT ON TABLE health.egress_log TO phi_app;

-- The outcome of one send (ClinicalStore.finish_egress): at most one per send, never changed.
-- status is a fixed reason class ('completed', 'failed', 'save-failed' or a provider reason
-- such as 'provider-timeout'), never free text. model is the model that answered, when one
-- did; counts is the cross-check's counts object, only after a completed run that saved.
CREATE TABLE health.egress_completion (
    egress_id   uuid NOT NULL CONSTRAINT egress_completion_pkey PRIMARY KEY
                CONSTRAINT egress_completion_egress_id_fkey REFERENCES health.egress_log,
    finished_at timestamptz NOT NULL DEFAULT now(),
    requests    integer NOT NULL DEFAULT 0 CONSTRAINT egress_completion_requests_check CHECK (requests >= 0),
    status      text NOT NULL
                CONSTRAINT egress_completion_status_check
                CHECK (status ~ '^[a-z][a-z-]{0,39}$' AND status <> 'started'),
    model       text CONSTRAINT egress_completion_model_check CHECK (char_length(model) BETWEEN 1 AND 200),
    counts      jsonb
                CONSTRAINT egress_completion_counts_check
                CHECK (counts IS NULL OR (jsonb_typeof(counts) = 'object' AND status = 'completed'))
);
REVOKE ALL ON TABLE health.egress_completion FROM phi_app;
GRANT SELECT, INSERT ON TABLE health.egress_completion TO phi_app;

-- One calendar entry per repeating checklist exam (ClinicalStore._calendar_events), exported
-- in reminder.ics. uid is the keyed digest of the exam key; the entry is bumped (sequence + 1,
-- new stamped_at = DTSTAMP) when it changes and cancelled, not deleted, when its item no
-- longer repeats. start_date is the next due date; anchor_day is the day of month the
-- interval counts from when it is later than the start's (29 to 31, months and years only).
CREATE TABLE health.calendar_event (
    uid        uuid NOT NULL CONSTRAINT calendar_event_pkey PRIMARY KEY,
    start_date date NOT NULL
               CONSTRAINT calendar_event_start_date_check CHECK (start_date >= DATE '1900-01-01'),
    every      integer NOT NULL,
    anchor_day smallint
               CONSTRAINT calendar_event_anchor_day_check CHECK (anchor_day BETWEEN 29 AND 31),
    cancelled  boolean NOT NULL DEFAULT false,
    sequence   integer NOT NULL CONSTRAINT calendar_event_sequence_check CHECK (sequence >= 0),
    stamped_at timestamptz NOT NULL,
    unit       text NOT NULL
               CONSTRAINT calendar_event_unit_check CHECK (unit IN ('days', 'weeks', 'months', 'years')),
    source     text NOT NULL
               CONSTRAINT calendar_event_source_check CHECK (source IN ('owner', 'document')),
    CONSTRAINT calendar_event_value_check CHECK (
        (unit = 'days' AND every BETWEEN 1 AND 730)
        OR (unit = 'weeks' AND every BETWEEN 1 AND 104)
        OR (unit = 'months' AND every BETWEEN 1 AND 60)
        OR (unit = 'years' AND every BETWEEN 1 AND 5)),
    CONSTRAINT calendar_event_anchor_shape_check CHECK (
        anchor_day IS NULL
        OR (unit IN ('months', 'years') AND anchor_day > extract(day FROM start_date)))
);
