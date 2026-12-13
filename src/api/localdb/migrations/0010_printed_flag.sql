-- 0010 printed_flag: the flag a lab report printed after a result's reference range ("H", "L",
-- "*" or similar), kept verbatim and never interpreted (HEALTH-03C; HEALTH_PAGE_AND_CHAT.md 2.2
-- and 15.1 HP-1: flags come only from the owner's own report). Number assigned by the lead at
-- build (L8). Forward-only and additive: no earlier file is amended and no existing row changes.
-- Rows saved before this file keep NULL, read as "no printed flag"; nothing is backfilled.
-- Rollback is a later forward migration, run only with the owner's agreement, that drops the
-- three columns.
--
-- Queryable plaintext, like reference_range beside it (decision D1); 1 to 8 characters
-- (clinical_exams.MAX_PRINTED_FLAG), NULL when the row printed none. The store mirrors the
-- CHECK and answers 422 before writing (9.1 M2).
--   review_candidate.printed_flag  read by the local extractor after the printed range
--   lab_result.printed_flag        carried from the review row when the owner approves it or
--                                  an agreed cross-check imports it
--   model_draft.printed_flag       an AI draft's flag; the cross-check reading asks for none
--                                  today, so it stays NULL until that reading does

ALTER TABLE health.review_candidate
    ADD COLUMN IF NOT EXISTS printed_flag text
        CONSTRAINT review_candidate_printed_flag_check
        CHECK (char_length(printed_flag) BETWEEN 1 AND 8);

ALTER TABLE health.lab_result
    ADD COLUMN IF NOT EXISTS printed_flag text
        CONSTRAINT lab_result_printed_flag_check
        CHECK (char_length(printed_flag) BETWEEN 1 AND 8);

ALTER TABLE health.model_draft
    ADD COLUMN IF NOT EXISTS printed_flag text
        CONSTRAINT model_draft_printed_flag_check
        CHECK (char_length(printed_flag) BETWEEN 1 AND 8);
