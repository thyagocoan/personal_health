-- 0014 OCR agreement: the rule a cross-check was judged under, both readings' printed range and
-- flag, the range and flag mismatch counts, the mark on results saved under the full rule, and
-- the SHA-256 of each page image sent. Design: docs/architecture/OCR_AGREEMENT.md revision 3,
-- 5.1 (DDL), 3.5, 10.2 C5, 12 and 14; ADR-024; ADR-015. Number fixed by the lead, after
-- 0013_askme. Every CHECK here is mirrored by localdb.clinical_store (LOCAL_STORAGE 9.1 M2).
--
-- Forward-only and additive. No earlier file is amended and no existing row changes: every new
-- column is nullable with no default, so ADD COLUMN rewrites no table and nothing is backfilled.
-- Three 0004 CHECKs are replaced under the same names, each a superset of the one it replaces,
-- so every existing row still satisfies them. Each statement may run again (IF NOT EXISTS,
-- DROP ... IF EXISTS before ADD), as the runner's own transaction would run it.
--
-- NULL means "recorded before 0014" (or by code that did not name it), and reads back as an
-- absent key, as the SQLite-era store kept such records (CONT-13 verification compares reads
-- byte for byte):
--   agreement_rule NULL       judged under the ADR-014 rule; read as 'value-unit'
--   *_mismatch_count NULL     the record had no range or flag counts (both NULL or neither)
--   local_/model_reference,   that reading gave no range or flag, or the record predates 0014
--   local_/model_flag NULL
--   lab_result.agreement NULL not saved under the full rule
--   egress_log.page_sha256    the send listed no hashes (every send before 0014)
--   NULL
-- The design sketch (5.1) has agreement_rule NOT NULL DEFAULT 'value-unit' and the counts NOT
-- NULL DEFAULT 0; the nullable form keeps those reads identical to the SQLite store's and still
-- lists scan-strict rows with agreement_rule = 'scan-strict'.
--
-- Queryable plaintext (decision D1), like the 0004 readings beside them: the rule name and the
-- two counts; each compared row's printed range and flag as each reading gave them (at most 240
-- and 8 characters); the 'scan-strict' mark on a result; the SHA-256 of each page image sent
-- (64 lower-case hex characters each, one per page in the order of `pages`). A hash identifies
-- an image only to someone holding the same image; no page image is stored.
--
-- Grants: unchanged. phi_app keeps DML on document_crosscheck, crosscheck_item and lab_result
-- through 0001's default privileges, and SELECT and INSERT only on egress_log (L1): the hashes
-- are written with the send and can never be changed by the application.
--
-- Listing (12): lab_result rows with agreement = 'scan-strict', by document, and
-- document_crosscheck rows with agreement_rule = 'scan-strict' (14, before running older
-- code). No index: a single owner's lab results and cross-check records are thousands of rows,
-- read by a sequential scan in well under a millisecond (OCR-AGREE-06 hand-back).
--
-- Rollback: see OCR_AGREEMENT 14. Before older code runs, delete the document_crosscheck rows
-- with agreement_rule = 'scan-strict' (their items go with them); the columns may stay, older
-- code ignores them. Dropping them is a later forward migration, run only with the owner's
-- agreement and after a backup.

-- The rule each cross-check record was judged under, and its range and flag mismatch counts.
ALTER TABLE health.document_crosscheck
    ADD COLUMN IF NOT EXISTS agreement_rule text
        CONSTRAINT document_crosscheck_agreement_rule_check
        CHECK (agreement_rule IN ('value-unit', 'scan-strict')),
    ADD COLUMN IF NOT EXISTS range_mismatch_count integer,
    ADD COLUMN IF NOT EXISTS flag_mismatch_count integer;

ALTER TABLE health.document_crosscheck
    DROP CONSTRAINT IF EXISTS document_crosscheck_counts_check,
    ADD CONSTRAINT document_crosscheck_counts_check CHECK (
        imported >= 0 AND pending >= 0 AND model_pending >= 0 AND agree_count >= 0
        AND value_mismatch_count >= 0 AND unit_mismatch_count >= 0 AND local_only_count >= 0
        AND model_only_count >= 0 AND unrecognised_count >= 0 AND not_covered_count >= 0
        AND coalesce(range_mismatch_count, 0) >= 0 AND coalesce(flag_mismatch_count, 0) >= 0),
    -- Both 0014 counts or neither. A scan-strict record has them; under any other rule (or
    -- none) a range or flag is never compared, so they are absent or zero.
    DROP CONSTRAINT IF EXISTS document_crosscheck_rule_counts_check,
    ADD CONSTRAINT document_crosscheck_rule_counts_check CHECK (
        (range_mismatch_count IS NULL) = (flag_mismatch_count IS NULL)
        AND CASE WHEN agreement_rule = 'scan-strict' THEN range_mismatch_count IS NOT NULL
                 ELSE coalesce(range_mismatch_count, 0) = 0
                      AND coalesce(flag_mismatch_count, 0) = 0 END);

-- Each compared row's printed range and flag, as each reading gave them. Limits:
-- ocr_agreement.MAX_RANGE_CHARS (the transcription's range cap, also used for the local
-- reading, whose extractor has no cap of its own) and clinical_exams.MAX_PRINTED_FLAG.
ALTER TABLE health.crosscheck_item
    ADD COLUMN IF NOT EXISTS local_reference text
        CONSTRAINT crosscheck_item_local_reference_check
        CHECK (char_length(local_reference) BETWEEN 1 AND 240),
    ADD COLUMN IF NOT EXISTS model_reference text
        CONSTRAINT crosscheck_item_model_reference_check
        CHECK (char_length(model_reference) BETWEEN 1 AND 240),
    ADD COLUMN IF NOT EXISTS local_flag text
        CONSTRAINT crosscheck_item_local_flag_check
        CHECK (char_length(local_flag) BETWEEN 1 AND 8),
    ADD COLUMN IF NOT EXISTS model_flag text
        CONSTRAINT crosscheck_item_model_flag_check
        CHECK (char_length(model_flag) BETWEEN 1 AND 8);

ALTER TABLE health.crosscheck_item
    DROP CONSTRAINT IF EXISTS crosscheck_item_outcome_check,
    ADD CONSTRAINT crosscheck_item_outcome_check
        CHECK (outcome IN ('agree', 'value_mismatch', 'unit_mismatch', 'local_only',
                           'model_only', 'unrecognised', 'range_mismatch', 'flag_mismatch')),
    -- Which readings each outcome has; the two new outcomes compare both readings.
    DROP CONSTRAINT IF EXISTS crosscheck_item_outcome_shape_check,
    ADD CONSTRAINT crosscheck_item_outcome_shape_check CHECK (
        (outcome IN ('agree', 'value_mismatch', 'unit_mismatch', 'range_mismatch',
                     'flag_mismatch')
            AND local_value IS NOT NULL AND model_value IS NOT NULL)
        OR (outcome = 'local_only' AND local_value IS NOT NULL AND model_value IS NULL)
        OR (outcome IN ('model_only', 'unrecognised') AND local_value IS NULL
            AND model_value IS NOT NULL)),
    -- A printed range or flag belongs to a reading that is there.
    DROP CONSTRAINT IF EXISTS crosscheck_item_reading_extra_check,
    ADD CONSTRAINT crosscheck_item_reading_extra_check CHECK (
        (local_value IS NOT NULL OR num_nulls(local_reference, local_flag) = 2)
        AND (model_value IS NOT NULL OR num_nulls(model_reference, model_flag) = 2));

-- Results the cross-check saved under the full rule (OCR_AGREEMENT 3, 4.2): always
-- machine-checked, never an owner approval.
ALTER TABLE health.lab_result
    ADD COLUMN IF NOT EXISTS agreement text
        CONSTRAINT lab_result_agreement_check CHECK (agreement = 'scan-strict');

ALTER TABLE health.lab_result
    DROP CONSTRAINT IF EXISTS lab_result_agreement_verification_check,
    ADD CONSTRAINT lab_result_agreement_verification_check
        CHECK (agreement IS NULL OR verification = 'machine-checked');

-- C5: what was sent, for forensics. One-dimensional, from 1, one hash per page sent, no NULL,
-- each 64 lower-case hex characters: the joined text is page_count groups of 64 hex characters
-- with exactly page_count - 1 commas, so no element can hold a comma or another length. The
-- insert-only grants above are unchanged.
ALTER TABLE health.egress_log
    ADD COLUMN IF NOT EXISTS page_sha256 text[]
        CONSTRAINT egress_log_page_sha256_check CHECK (
            page_sha256 IS NULL
            OR (cardinality(page_sha256) = page_count AND array_ndims(page_sha256) = 1
                AND array_lower(page_sha256, 1) = 1
                AND array_position(page_sha256, NULL) IS NULL
                AND char_length(array_to_string(page_sha256, ',')) = 65 * page_count - 1
                AND array_to_string(page_sha256, ',') ~ '^[0-9a-f]{64}(,[0-9a-f]{64})*$'));
