-- 0003 clinical records: documents, extraction reviews, lab results, the checklist and the
-- appointment reminder. Design: docs/architecture/LOCAL_STORAGE.md 2.3 and 9.1 (M2: every
-- CHECK here is mirrored by the store, which answers 422 before writing).
--
-- Queryable plaintext (decision D1): document category, title, date and who set it, file
-- name, media type, note, size; the extractor's review (detected kind, exam names, candidate
-- rows with values, units and printed ranges, requested exams with the repeat interval and the
-- wording it was read from); lab results (date, name, value, unit, printed range, derived
-- numbers, and for an approved AI draft the name and section as the AI model printed them);
-- checklist labels, notes, statuses and the owner's repeat intervals; the reminder date and
-- interval.
-- Application-encrypted: clinical_document_content.content_enc (the original file).
--
-- Identifiers are the API's 32-hex-character IDs stored as uuid.
--
-- Split with 0004 (decided in STORAGE-05b, before any file was applied anywhere): every
-- column of a table created here is declared here, so each table has one definition and 0004
-- needs no ALTER TABLE. That covers clinical_document.date_source, the lab_result marks of an
-- approved AI draft (name_mapping, printed_name, printed_section), the interval columns of
-- review_request_exam and the owner's repeat interval on followup_item. 0004 adds only new
-- tables: cross-check records, AI drafts, the egress log and calendar events.

CREATE TABLE health.clinical_document (
    document_id   uuid NOT NULL CONSTRAINT clinical_document_pkey PRIMARY KEY,
    document_date date
                  CONSTRAINT clinical_document_date_check CHECK (document_date >= DATE '1900-01-01'),
    byte_size     integer NOT NULL
                  CONSTRAINT clinical_document_byte_size_check
                  CHECK (byte_size BETWEEN 1 AND 10485760),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    category      text NOT NULL
                  CONSTRAINT clinical_document_category_check
                  CHECK (category IN ('lab', 'request', 'prescription', 'imaging', 'other')),
    title         text NOT NULL
                  CONSTRAINT clinical_document_title_check CHECK (char_length(title) BETWEEN 1 AND 160),
    filename      text NOT NULL
                  CONSTRAINT clinical_document_filename_check
                  CHECK (char_length(filename) BETWEEN 1 AND 150),
    media_type    text NOT NULL
                  CONSTRAINT clinical_document_media_type_check
                  CHECK (media_type IN ('application/pdf', 'image/jpeg', 'image/png')),
    note          text
                  CONSTRAINT clinical_document_note_check CHECK (char_length(note) BETWEEN 1 AND 600),
    -- Who set document_date (personal_clinical._date_source): the owner, a cross-check whose
    -- two readings agreed, or the folder import from the printed date. A machine-set date may
    -- be replaced by an agreed cross-check; an owner's never is. A date the owner cleared keeps
    -- 'owner', so no cross-check fills it in again.
    date_source   text
                  CONSTRAINT clinical_document_date_source_check
                  CHECK (date_source IN ('owner', 'crosscheck-agreed', 'extracted')),
    content_key   bytea NOT NULL                                -- keyed digest of the file bytes
                  CONSTRAINT clinical_document_content_key_key UNIQUE
                  CONSTRAINT clinical_document_content_key_check CHECK (octet_length(content_key) = 32),
    CONSTRAINT clinical_document_date_source_pair_check CHECK (
        (document_date IS NOT NULL AND date_source IS NOT NULL)
        OR (document_date IS NULL AND (date_source IS NULL OR date_source = 'owner')))
);
CREATE INDEX clinical_document_date ON health.clinical_document (document_date DESC NULLS LAST);

CREATE TABLE health.clinical_document_content (
    document_id uuid NOT NULL CONSTRAINT clinical_document_content_pkey PRIMARY KEY
                CONSTRAINT clinical_document_content_document_id_fkey
                REFERENCES health.clinical_document ON DELETE CASCADE,
    -- nonce (12) || AES-256-GCM(file) || tag (16), AAD 'content:<id>'
    content_enc bytea NOT NULL
                CONSTRAINT clinical_document_content_enc_check CHECK (octet_length(content_enc) >= 29)
);
ALTER TABLE health.clinical_document_content ALTER COLUMN content_enc SET STORAGE EXTERNAL;

-- The extractor's output for one document. Header fields are typed; `detail` keeps everything
-- else (exam_groups, exams, request_interval, interval_ambiguities, language, number_style and
-- any key added later) verbatim.
CREATE TABLE health.document_review (
    document_id       uuid NOT NULL CONSTRAINT document_review_pkey PRIMARY KEY
                      CONSTRAINT document_review_document_id_fkey
                      REFERENCES health.clinical_document ON DELETE CASCADE,
    extractor_version integer NOT NULL
                      CONSTRAINT document_review_version_check CHECK (extractor_version >= 0),
    report_date       date
                      CONSTRAINT document_review_report_date_check
                      CHECK (report_date >= DATE '1900-01-01'),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    report_markers    boolean NOT NULL DEFAULT false,
    extraction        text NOT NULL
                      CONSTRAINT document_review_extraction_check
                      CHECK (extraction IN ('review', 'manual')),
    detected_kind     text NOT NULL
                      CONSTRAINT document_review_kind_check
                      CHECK (detected_kind ~ '^[a-z][a-z0-9_-]{0,39}$'),
    method            text CONSTRAINT document_review_method_check
                      CHECK (char_length(method) BETWEEN 1 AND 200),
    reason            text CONSTRAINT document_review_reason_check
                      CHECK (char_length(reason) BETWEEN 1 AND 200),
    detail            jsonb NOT NULL DEFAULT '{}'
                      CONSTRAINT document_review_detail_check CHECK (jsonb_typeof(detail) = 'object')
);

-- Draft result rows, in the extractor's order; the review API selects them by ordinal and
-- saved results match them by match_key.
CREATE TABLE health.review_candidate (
    document_id     uuid NOT NULL
                    CONSTRAINT review_candidate_document_id_fkey
                    REFERENCES health.document_review ON DELETE CASCADE,
    ordinal         integer NOT NULL CONSTRAINT review_candidate_ordinal_check CHECK (ordinal >= 0),
    source_page     integer CONSTRAINT review_candidate_source_page_check CHECK (source_page >= 1),
    collection_date date
                    CONSTRAINT review_candidate_collection_date_check
                    CHECK (collection_date >= DATE '1900-01-01'),
    exam_key        text CONSTRAINT review_candidate_exam_key_check CHECK (char_length(exam_key) >= 1),
    name            text NOT NULL
                    CONSTRAINT review_candidate_name_check CHECK (char_length(name) >= 1),
    value_text      text NOT NULL,
    unit            text NOT NULL DEFAULT '',
    reference_range text,                                       -- as printed
    match_key       text NOT NULL                               -- folded name, value, unit, page
                    CONSTRAINT review_candidate_match_key_check CHECK (char_length(match_key) >= 1),
    CONSTRAINT review_candidate_pkey PRIMARY KEY (document_id, ordinal)
);

-- Exams a test request lists, in the extractor's order (the checklist follows it). The
-- interval_* columns are the exam's `interval` (clinical_exams._with_scope): the repeat
-- interval the request itself printed, for this exam ('exam') or for the whole request
-- ('request'), with the wording and page it was read from. All five or none; limits are
-- clinical_exams.INTERVAL_LIMITS.
CREATE TABLE health.review_request_exam (
    document_id          uuid NOT NULL
                         CONSTRAINT review_request_exam_document_id_fkey
                         REFERENCES health.document_review ON DELETE CASCADE,
    ordinal              integer NOT NULL
                         CONSTRAINT review_request_exam_ordinal_check CHECK (ordinal >= 0),
    source_page          integer
                         CONSTRAINT review_request_exam_source_page_check CHECK (source_page >= 1),
    interval_every       integer,
    interval_source_page integer
                         CONSTRAINT review_request_exam_interval_page_check
                         CHECK (interval_source_page >= 1),
    exam_key             text NOT NULL
                         CONSTRAINT review_request_exam_exam_key_check CHECK (char_length(exam_key) >= 1),
    name                 text NOT NULL
                         CONSTRAINT review_request_exam_name_check CHECK (char_length(name) >= 1),
    interval_unit        text
                         CONSTRAINT review_request_exam_interval_unit_check
                         CHECK (interval_unit IN ('days', 'weeks', 'months', 'years')),
    interval_scope       text
                         CONSTRAINT review_request_exam_interval_scope_check
                         CHECK (interval_scope IN ('exam', 'request')),
    interval_source_text text                                   -- as printed
                         CONSTRAINT review_request_exam_interval_text_check
                         CHECK (char_length(interval_source_text) >= 1),
    CONSTRAINT review_request_exam_pkey PRIMARY KEY (document_id, exam_key),
    CONSTRAINT review_request_exam_ordinal_key UNIQUE (document_id, ordinal),
    CONSTRAINT review_request_exam_interval_value_check CHECK (
        (interval_unit = 'days' AND interval_every BETWEEN 1 AND 730)
        OR (interval_unit = 'weeks' AND interval_every BETWEEN 1 AND 104)
        OR (interval_unit = 'months' AND interval_every BETWEEN 1 AND 60)
        OR (interval_unit = 'years' AND interval_every BETWEEN 1 AND 5)),
    CONSTRAINT review_request_exam_interval_pair_check CHECK (
        num_nulls(interval_every, interval_unit, interval_scope, interval_source_text,
                  interval_source_page) IN (0, 5))
);

-- Saved results: entered by the owner, approved from a review, or machine-checked.
-- value_text, unit and reference_range are as printed or entered and are what the API shows;
-- value_num and reference_low/high are derived at write time for SQL and the timeline only.
-- A result approved from an AI draft also keeps printed_name and printed_section, as the AI
-- model printed them, and name_mapping 'none' when the draft named no exam: its name is then
-- never mapped to an exam afterwards (panel_crosscheck.NAME_MAPPING / NAME_UNMAPPED).
CREATE TABLE health.lab_result (
    result_id       uuid NOT NULL CONSTRAINT lab_result_pkey PRIMARY KEY,
    result_date     date NOT NULL
                    CONSTRAINT lab_result_date_check CHECK (result_date >= DATE '1900-01-01'),
    value_num       double precision
                    CONSTRAINT lab_result_value_num_check
                    CHECK (value_num > '-Infinity' AND value_num < 'Infinity'),
    reference_low   double precision
                    CONSTRAINT lab_result_reference_low_check
                    CHECK (reference_low > '-Infinity' AND reference_low < 'Infinity'),
    reference_high  double precision
                    CONSTRAINT lab_result_reference_high_check
                    CHECK (reference_high > '-Infinity' AND reference_high < 'Infinity'),
    document_id     uuid
                    CONSTRAINT lab_result_document_id_fkey
                    REFERENCES health.clinical_document ON DELETE RESTRICT,
    created_at      timestamptz NOT NULL DEFAULT now(),
    source_page     integer CONSTRAINT lab_result_source_page_check CHECK (source_page >= 1),
    name            text NOT NULL
                    CONSTRAINT lab_result_name_check CHECK (char_length(name) BETWEEN 1 AND 160),
    exam_key        text CONSTRAINT lab_result_exam_key_check CHECK (char_length(exam_key) >= 1),
    value_text      text NOT NULL
                    CONSTRAINT lab_result_value_text_check CHECK (char_length(value_text) BETWEEN 1 AND 80),
    unit            text NOT NULL DEFAULT ''
                    CONSTRAINT lab_result_unit_check CHECK (char_length(unit) <= 60),
    reference_range text
                    CONSTRAINT lab_result_reference_range_check
                    CHECK (char_length(reference_range) BETWEEN 1 AND 120),
    match_key       text CONSTRAINT lab_result_match_key_check CHECK (char_length(match_key) >= 1),
    verification    text NOT NULL DEFAULT 'owner'
                    CONSTRAINT lab_result_verification_check
                    CHECK (verification IN ('owner', 'machine-checked')),
    name_mapping    text CONSTRAINT lab_result_name_mapping_check CHECK (name_mapping = 'none'),
    -- Limits are openrouter_client._FIELD_LIMITS (test name 160, section 300).
    printed_name    text
                    CONSTRAINT lab_result_printed_name_check CHECK (char_length(printed_name) BETWEEN 1 AND 160),
    printed_section text
                    CONSTRAINT lab_result_printed_section_check
                    CHECK (char_length(printed_section) BETWEEN 1 AND 300),
    CONSTRAINT lab_result_reference_order_check
        CHECK (reference_low IS NULL OR reference_high IS NULL OR reference_low <= reference_high),
    -- Results from a document carry the content key that marks their candidate approved;
    -- results entered by hand have neither.
    CONSTRAINT lab_result_document_match_pair_check CHECK ((document_id IS NULL) = (match_key IS NULL)),
    CONSTRAINT lab_result_machine_checked_check
        CHECK (verification = 'owner' OR document_id IS NOT NULL),
    -- Only a row from a document's AI draft carries what the AI model printed.
    CONSTRAINT lab_result_printed_document_check
        CHECK (document_id IS NOT NULL OR num_nulls(name_mapping, printed_name, printed_section) = 3),
    CONSTRAINT lab_result_printed_pair_check CHECK (printed_section IS NULL OR printed_name IS NOT NULL),
    -- An unmapped name has no exam.
    CONSTRAINT lab_result_name_mapping_exam_check CHECK (name_mapping IS NULL OR exam_key IS NULL)
);
CREATE UNIQUE INDEX lab_result_identity ON health.lab_result
    (document_id, result_date, name, value_text, unit, reference_range, source_page) NULLS NOT DISTINCT;
CREATE UNIQUE INDEX lab_result_document_match ON health.lab_result (document_id, match_key)
    WHERE document_id IS NOT NULL;
CREATE INDEX lab_result_series ON health.lab_result (exam_key, result_date DESC);
CREATE INDEX lab_result_date ON health.lab_result (result_date DESC);

-- The checklist: the owner's own items, and the saved status of items derived from a request
-- (same deterministic identifier as today). Derived items without a saved status have no row.
-- origin 'request' is one exam a request lists; 'review-request' is the single "Review this
-- test request" item of a request with no listed exam (identifier from the document and
-- "review-request"; the API shows it with no exam key). Only a listed exam may carry the
-- owner's repeat interval (override_every and override_unit, both or neither; limits are
-- clinical_exams.INTERVAL_LIMITS). The interval the request printed is in review_request_exam.
CREATE TABLE health.followup_item (
    item_id        uuid NOT NULL CONSTRAINT followup_item_pkey PRIMARY KEY,
    document_id    uuid
                   CONSTRAINT followup_item_document_id_fkey
                   REFERENCES health.clinical_document ON DELETE CASCADE,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    override_every integer,
    origin         text NOT NULL
                   CONSTRAINT followup_item_origin_check
                   CHECK (origin IN ('owner', 'request', 'review-request')),
    label          text CONSTRAINT followup_item_label_check CHECK (char_length(label) BETWEEN 1 AND 160),
    note           text CONSTRAINT followup_item_note_check CHECK (char_length(note) BETWEEN 1 AND 600),
    -- 'requested' is the older spelling of 'recommended'; both mean open.
    status         text NOT NULL
                   CONSTRAINT followup_item_status_check
                   CHECK (status IN ('recommended', 'requested', 'discuss', 'completed')),
    exam_key       text CONSTRAINT followup_item_exam_key_check CHECK (char_length(exam_key) >= 1),
    override_unit  text
                   CONSTRAINT followup_item_override_unit_check
                   CHECK (override_unit IN ('days', 'weeks', 'months', 'years')),
    CONSTRAINT followup_item_document_exam_key UNIQUE (document_id, exam_key),
    CONSTRAINT followup_item_origin_shape_check CHECK (
        (origin = 'owner' AND label IS NOT NULL AND document_id IS NULL AND exam_key IS NULL)
        OR (origin = 'request' AND document_id IS NOT NULL AND exam_key IS NOT NULL
            AND label IS NULL AND note IS NULL)
        OR (origin = 'review-request' AND document_id IS NOT NULL AND exam_key IS NULL
            AND label IS NULL AND note IS NULL)),
    CONSTRAINT followup_item_override_value_check CHECK (
        (override_unit = 'days' AND override_every BETWEEN 1 AND 730)
        OR (override_unit = 'weeks' AND override_every BETWEEN 1 AND 104)
        OR (override_unit = 'months' AND override_every BETWEEN 1 AND 60)
        OR (override_unit = 'years' AND override_every BETWEEN 1 AND 5)),
    CONSTRAINT followup_item_override_pair_check CHECK ((override_every IS NULL) = (override_unit IS NULL)),
    CONSTRAINT followup_item_override_origin_check CHECK (override_every IS NULL OR origin = 'request')
);
-- One "Review this test request" item per request.
CREATE UNIQUE INDEX followup_item_review_request ON health.followup_item (document_id)
    WHERE origin = 'review-request';

-- The one appointment reminder, exported as an iCalendar event.
CREATE TABLE health.reminder (
    slot          boolean NOT NULL DEFAULT true CONSTRAINT reminder_pkey PRIMARY KEY
                  CONSTRAINT reminder_slot_check CHECK (slot),
    next_date     date NOT NULL
                  CONSTRAINT reminder_next_date_check CHECK (next_date >= DATE '1900-01-01'),
    interval_days integer                                       -- the recurrence; NULL: none
                  CONSTRAINT reminder_interval_days_check CHECK (interval_days BETWEEN 1 AND 3660),
    sequence      integer NOT NULL DEFAULT 0 CONSTRAINT reminder_sequence_check CHECK (sequence >= 0),
    uid           uuid NOT NULL,
    stamped_at    timestamptz NOT NULL                          -- DTSTAMP of the current sequence
);
