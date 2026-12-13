-- 0006 chat: model_request rows for the research chat and the ADR-019 nutrition features.
-- Design: docs/architecture/HEALTH_PAGE_AND_CHAT.md sections 7.6 and 9.6 (CHAT-01; review
-- findings M5 with HB-1, L8, I2). Number assigned by the lead at build (L8), after 0005.
--
-- Forward-only and additive. No earlier file is amended and no existing row changes:
--   * two new columns; `includes_owner_data` has a constant default, so adding it rewrites
--     nothing and every existing row reads false, `owner_item_count` NULL;
--   * three checks are replaced by wider ones under the same names. Each old row satisfies the
--     new check (the old features keep their old rules), so re-validation cannot fail.
-- Rollback: `chat.enabled: false` in research-ui.json. The migration stays; its rows stay valid.
--
-- Features added: chat_expand, chat_rerank, chat_answer (the chat, section 7.1) and
-- nutrition_plan, nutrition_targets (ADR-019, added now so it needs no further migration).
-- All five send text the owner typed or chose, so `includes_owner_question` is true for them,
-- as spend.QUESTION_FEATURES says.
--
-- question_chars: required (1 to 2000) for the Ask AI and chat steps, which always carry a
-- typed question; a nutrition row may have none (NULL) or a length; every other row has NULL.
--
-- Owner data (Phase B, which ships off): the table holds only a flag and a count, never an ID,
-- a value or a hash of what was shared (section 9.6, I2). The flag may be true only on the
-- steps that can receive the owner block: chat_expand, chat_rerank, nutrition_plan and
-- nutrition_targets. chat_answer is always false, because the answer step never receives the
-- block (HB-1, stricter than M5). owner_item_count is at least 1 exactly when the flag is true,
-- and NULL otherwise.
--
-- Grants are unchanged: both roles keep SELECT, INSERT on the table (0004), and new columns
-- follow the table's grants. spend.INSERT_SQL leaves the two columns to their defaults;
-- spend.INSERT_OWNER_SQL names them.

ALTER TABLE research.model_request
    ADD COLUMN includes_owner_data boolean NOT NULL DEFAULT false,
    ADD COLUMN owner_item_count integer,
    DROP CONSTRAINT model_request_feature_check,
    ADD CONSTRAINT model_request_feature_check CHECK (feature IN (
        'summary', 'embed_bulk', 'expand', 'rerank', 'answer', 'price_refresh',
        'chat_expand', 'chat_rerank', 'chat_answer', 'nutrition_plan', 'nutrition_targets')),
    DROP CONSTRAINT model_request_includes_owner_question_check,
    ADD CONSTRAINT model_request_includes_owner_question_check CHECK (
        includes_owner_question = (feature IN (
            'expand', 'rerank', 'answer', 'chat_expand', 'chat_rerank', 'chat_answer',
            'nutrition_plan', 'nutrition_targets'))),
    DROP CONSTRAINT model_request_question_chars_check,
    ADD CONSTRAINT model_request_question_chars_check CHECK (
        CASE WHEN feature IN ('expand', 'rerank', 'answer',
                              'chat_expand', 'chat_rerank', 'chat_answer')
             THEN coalesce(question_chars BETWEEN 1 AND 2000, false)
             WHEN feature IN ('nutrition_plan', 'nutrition_targets')
             THEN question_chars IS NULL OR question_chars BETWEEN 1 AND 2000
             ELSE question_chars IS NULL END),
    ADD CONSTRAINT model_request_includes_owner_data_check CHECK (
        NOT includes_owner_data
        OR feature IN ('chat_expand', 'chat_rerank', 'nutrition_plan', 'nutrition_targets')),
    ADD CONSTRAINT model_request_owner_item_count_check CHECK (
        CASE WHEN includes_owner_data
             THEN coalesce(owner_item_count >= 1, false)
             ELSE owner_item_count IS NULL END);
