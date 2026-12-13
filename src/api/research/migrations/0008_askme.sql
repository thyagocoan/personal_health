-- 0008 Ask me: model_request rows for the Ask me answer step. Design: docs/architecture/ASK_ME.md
-- 2.3 (the phi_research row), 9.2 (no app cap; one row per attempt) and 14.2 row ASKME-02;
-- review finding M3 (AM20). Number fixed by the lead on 12 Dec 2026, after 0007_exam_intervals.
--
-- Forward-only, check-constraint changes only. No column, table, index or grant changes and no
-- row changes. Four checks are replaced by wider ones under the same names, and one is added:
--   * model_request_feature_check: the 0007 list plus 'askme_answer';
--   * model_request_includes_owner_question_check: true for 'askme_answer' (the owner's typed
--     question is sent);
--   * model_request_question_chars_check: required, 1 to 2000, for 'askme_answer', as for the
--     other steps that always carry a typed question (the page bounds it to 1000 itself);
--   * model_request_includes_owner_data_check: 'askme_answer' may carry the owner block (own data
--     on); with own data off the flag is false. owner_item_count keeps its 0006 rule unchanged;
--   * new model_request_askme_item_ids_check (M3): an 'askme_answer' row never lists the paper IDs
--     sent. They live only in the sealed receipt in phi_local, so phi_research holds nothing that
--     links a public paper to an owner question. item_count still counts the papers.
-- No existing row has feature 'askme_answer', and every existing row satisfies each new check
-- (the other features keep their rules), so re-validation cannot fail and no row is rewritten.
-- 'interval_extract' (0007) keeps its rules: no question, no owner data.
--
-- Plaintext: as before, only counts, lengths, flags, tokens, cost, model and provider names. No
-- question, prompt, answer, record value or owner-data identifier is stored here.
-- Grants are unchanged: phi_research_ui already has SELECT, INSERT on model_request (0004), which
-- is all the Ask me ledger writes and the velocity seed read (rows of the last hour, served by
-- the model_request_at index) need.
-- Rollback: `askme.enabled: false`. The migration stays; its rows stay valid.

ALTER TABLE research.model_request
    DROP CONSTRAINT model_request_feature_check,
    ADD CONSTRAINT model_request_feature_check CHECK (feature IN (
        'summary', 'embed_bulk', 'expand', 'rerank', 'answer', 'price_refresh',
        'chat_expand', 'chat_rerank', 'chat_answer', 'nutrition_plan', 'nutrition_targets',
        'interval_extract', 'askme_answer')),
    DROP CONSTRAINT model_request_includes_owner_question_check,
    ADD CONSTRAINT model_request_includes_owner_question_check CHECK (
        includes_owner_question = (feature IN (
            'expand', 'rerank', 'answer', 'chat_expand', 'chat_rerank', 'chat_answer',
            'nutrition_plan', 'nutrition_targets', 'askme_answer'))),
    DROP CONSTRAINT model_request_question_chars_check,
    ADD CONSTRAINT model_request_question_chars_check CHECK (
        CASE WHEN feature IN ('expand', 'rerank', 'answer',
                              'chat_expand', 'chat_rerank', 'chat_answer', 'askme_answer')
             THEN coalesce(question_chars BETWEEN 1 AND 2000, false)
             WHEN feature IN ('nutrition_plan', 'nutrition_targets')
             THEN question_chars IS NULL OR question_chars BETWEEN 1 AND 2000
             ELSE question_chars IS NULL END),
    DROP CONSTRAINT model_request_includes_owner_data_check,
    ADD CONSTRAINT model_request_includes_owner_data_check CHECK (
        NOT includes_owner_data
        OR feature IN ('chat_expand', 'chat_rerank', 'nutrition_plan', 'nutrition_targets',
                       'askme_answer')),
    -- M3. Named to sort before the other item checks: PostgreSQL reports the first failing check
    -- by name, so a refused askme_answer row names this rule.
    ADD CONSTRAINT model_request_askme_item_ids_check CHECK (
        feature <> 'askme_answer' OR cardinality(item_ids) = 0);
