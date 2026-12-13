-- 0007 exam intervals: repeat-testing intervals that publications in the library mention, as
-- verbatim quotes found by AI, and the record of each extraction. Design:
-- docs/architecture/PANEL_EXAM_PLANNING.md 5.1 to 5.5 and 5.10 (EXAMS-02), ADR-023 and
-- RESEARCH_LAYER.md 4 and 6.4. Number assigned by the lead at build (L8), after 0006_chat.
--
-- Forward-only and additive. Two new tables; the only change to an existing object is the
-- wider model_request_feature_check (same name, as 0006 did), which every existing row
-- satisfies, so re-validation cannot fail and no row is rewritten. includes_owner_question,
-- question_chars and includes_owner_data keep their 0006 checks: for 'interval_extract' the
-- flag is false, question_chars NULL and includes_owner_data false, because the request carries
-- only public text (5.3, EX-T1).
-- Rollback: `ai.intervals.enabled: false`; `research_daily purge-intervals` empties both tables.
-- A later forward migration may drop them, only with the owner's agreement and after a backup.
--
-- Everything here is public text and machine output about public papers, in plaintext: no owner
-- data, no owner value, flag, plan or question (the list depends only on the topic key, 5.6).
-- Never chunked or indexed in Qdrant (ADR-016 10). Backed up with the rest of phi_research.
--
-- interval_extraction: one row per item version (content_sha256), basis, extractor and model.
--   extractor is the pre-filter version for state 'no_cue' (model 'none', cost 0, nothing sent)
--   or the prompt version for a model call. A rejected extraction keeps only its codes (5.4).
-- interval_mention: the mentions of a passed extraction. quote, interval_as_printed and
--   population_span are verbatim spans of the stored text; part, part_ordinal, quote_offset and
--   quote_length say where the quote lies, interval_offset where the interval lies within it,
--   and population_part, population_part_ordinal and population_offset where the population
--   span lies (M7; part_ordinal is research.item_text.ordinal; the title has none of its own).
--   A population other than 'not_stated' needs its verbatim span (ER1).
--
-- Checked by the store, not here (a CHECK cannot read other rows): mentions exist only for a
-- 'passed' extraction; a mention's topic_key is one of its extraction's topic_keys; at most 5
-- mentions per topic and 12 per extraction; no two mentions share topic, quote and interval; a
-- new extraction of an item replaces the item's older rows in one transaction.
--
-- Grants (5.5):
--   phi_research_job  SELECT, INSERT, UPDATE, DELETE on both (SELECT for the queue, the
--                     replacement DELETE ... WHERE and ON CONFLICT, as 0004 gives ai_summary)
--   phi_research_ui   SELECT on both (the intervals route and the mention lookup)
-- No health role has any right here; the database grants of research_storage init already keep
-- phi_app and phi_migrator out of phi_research.

ALTER TABLE research.model_request
    DROP CONSTRAINT model_request_feature_check,
    ADD CONSTRAINT model_request_feature_check CHECK (feature IN (
        'summary', 'embed_bulk', 'expand', 'rerank', 'answer', 'price_refresh',
        'chat_expand', 'chat_rerank', 'chat_answer', 'nutrition_plan', 'nutrition_targets',
        'interval_extract'));

CREATE TABLE research.interval_extraction (
    item_id         uuid NOT NULL
                    CONSTRAINT interval_extraction_item_id_fkey
                    REFERENCES research.item ON DELETE CASCADE,
    -- research.item.content_sha256 of the version read
    content_sha256  bytea NOT NULL
                    CONSTRAINT interval_extraction_content_sha256_check
                    CHECK (octet_length(content_sha256) = 32),
    basis           text NOT NULL
                    CONSTRAINT interval_extraction_basis_check
                    CHECK (basis IN ('abstract', 'full_text')),
    -- prefilter_v1 (no_cue) or interval_v1 (the prompt)
    extractor       text NOT NULL
                    CONSTRAINT interval_extraction_extractor_check
                    CHECK (extractor ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    -- 'none' exactly for no_cue
    model           text NOT NULL
                    CONSTRAINT interval_extraction_model_check
                    CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$'),
    created_at      timestamptz NOT NULL DEFAULT now(),
    state           text NOT NULL
                    CONSTRAINT interval_extraction_state_check
                    CHECK (state IN ('no_cue', 'passed', 'none_found', 'rejected')),
    -- The item's exam topics the request listed (5.3). One-dimensional, no NULL, each
    -- 'exam:<key>'; joining and splitting again gives as many elements, so an element holding
    -- the separator cannot pass as two.
    topic_keys      text[] NOT NULL
                    CONSTRAINT interval_extraction_topic_keys_check CHECK (
                        CASE WHEN array_ndims(topic_keys) = 1
                                  AND cardinality(topic_keys) BETWEEN 1 AND 32
                             THEN array_position(topic_keys, NULL) IS NULL
                                  AND array_to_string(topic_keys, ' ')
                                      ~ '^exam:[a-z0-9_]{1,64}( exam:[a-z0-9_]{1,64})*$'
                                  AND cardinality(string_to_array(
                                      array_to_string(topic_keys, ' '), ' '))
                                      = cardinality(topic_keys)
                             ELSE false END),
    -- Validator codes (5.4), as ai_summary keeps them.
    rejection_codes text[] NOT NULL DEFAULT '{}'
                    CONSTRAINT interval_extraction_rejection_codes_check CHECK (
                        CASE WHEN cardinality(rejection_codes) = 0 THEN true
                             WHEN array_ndims(rejection_codes) = 1
                                  AND cardinality(rejection_codes) <= 32
                             THEN array_position(rejection_codes, NULL) IS NULL
                                  AND array_to_string(rejection_codes, ',')
                                      ~ '^[a-z0-9][a-z0-9_.:-]{0,63}(,[a-z0-9][a-z0-9_.:-]{0,63})*$'
                                  AND cardinality(string_to_array(
                                      array_to_string(rejection_codes, ','), ','))
                                      = cardinality(rejection_codes)
                             ELSE false END),
    cost_usd        numeric(10, 6) NOT NULL DEFAULT 0
                    CONSTRAINT interval_extraction_cost_usd_check CHECK (cost_usd >= 0),
    -- A rejected extraction has at least one code; any other state has none.
    CONSTRAINT interval_extraction_rejected_check
        CHECK ((state = 'rejected') = (cardinality(rejection_codes) > 0)),
    -- No cue: nothing was sent, so no model and no cost. Model 'none' means exactly that.
    CONSTRAINT interval_extraction_no_cue_check
        CHECK ((state = 'no_cue') = (model = 'none') AND (state <> 'no_cue' OR cost_usd = 0)),
    CONSTRAINT interval_extraction_pkey
        PRIMARY KEY (item_id, content_sha256, basis, extractor, model)
);

CREATE TABLE research.interval_mention (
    mention_id          uuid NOT NULL CONSTRAINT interval_mention_pkey PRIMARY KEY,
    item_id             uuid NOT NULL,
    content_sha256      bytea NOT NULL,
    basis               text NOT NULL,
    extractor           text NOT NULL,
    model               text NOT NULL,
    topic_key           text NOT NULL
                        CONSTRAINT interval_mention_topic_key_fkey REFERENCES research.topic
                        CONSTRAINT interval_mention_topic_key_check
                        CHECK (topic_key ~ '^exam:[a-z0-9_]{1,64}$'),
    ordinal             smallint NOT NULL
                        CONSTRAINT interval_mention_ordinal_check CHECK (ordinal BETWEEN 1 AND 12),
    statement_kind      text NOT NULL
                        CONSTRAINT interval_mention_statement_kind_check CHECK (statement_kind IN (
                            'guideline_or_consensus', 'review_finding', 'authors_conclusion')),
    every_low           smallint NOT NULL,
    every_high          smallint,
    unit                text NOT NULL
                        CONSTRAINT interval_mention_unit_check
                        CHECK (unit IN ('days', 'weeks', 'months', 'years')),
    interval_as_printed text NOT NULL
                        CONSTRAINT interval_mention_interval_as_printed_check
                        CHECK (char_length(interval_as_printed) BETWEEN 1 AND 64),
    quote               text NOT NULL
                        CONSTRAINT interval_mention_quote_check
                        CHECK (char_length(quote) BETWEEN 20 AND 600),
    part                text NOT NULL
                        CONSTRAINT interval_mention_part_check
                        CHECK (part IN ('title', 'abstract', 'full_text')),
    part_ordinal        integer NOT NULL
                        CONSTRAINT interval_mention_part_ordinal_check CHECK (part_ordinal >= 0),
    quote_offset        integer NOT NULL
                        CONSTRAINT interval_mention_quote_offset_check CHECK (quote_offset >= 0),
    population          text NOT NULL
                        CONSTRAINT interval_mention_population_check CHECK (population IN (
                            'general_adults', 'children_or_adolescents', 'older_adults',
                            'pregnancy', 'people_with_a_condition', 'people_on_a_treatment',
                            'not_stated')),
    population_span     text
                        CONSTRAINT interval_mention_population_span_check
                        CHECK (char_length(population_span) BETWEEN 1 AND 200),
    -- M7: where the spans lie in the stored text, so the page shows the located source text
    -- and not the model's string. quote_length is the length of the located span in the stored
    -- part; interval_offset is the position of interval_as_printed within the quote.
    quote_length        integer NOT NULL
                        CONSTRAINT interval_mention_quote_length_check
                        CHECK (quote_length BETWEEN 20 AND 600),
    interval_offset     integer NOT NULL
                        CONSTRAINT interval_mention_interval_offset_check
                        CHECK (interval_offset >= 0),
    population_part     text
                        CONSTRAINT interval_mention_population_part_check
                        CHECK (population_part IN ('title', 'abstract', 'full_text')),
    population_part_ordinal integer
                        CONSTRAINT interval_mention_population_part_ordinal_check
                        CHECK (population_part_ordinal >= 0),
    population_offset   integer
                        CONSTRAINT interval_mention_population_offset_check
                        CHECK (population_offset >= 0),
    -- The population span and its three location columns are all present or all absent.
    CONSTRAINT interval_mention_population_location_check CHECK (
        (population_span IS NULL) = (population_offset IS NULL)
        AND (population_offset IS NULL) = (population_part IS NULL)
        AND (population_part IS NULL) = (population_part_ordinal IS NULL)),
    -- ER1: a population other than 'not_stated' must be backed by a verbatim span.
    CONSTRAINT interval_mention_population_span_required_check
        CHECK (population = 'not_stated' OR population_span IS NOT NULL),
    CONSTRAINT interval_mention_every_high_check
        CHECK (every_high IS NULL OR every_high > every_low),
    -- clinical_exams.INTERVAL_LIMITS. unit and every_low are NOT NULL, so no branch is NULL.
    -- Named to sort after interval_mention_unit_check: PostgreSQL reports the first failing
    -- check by name, and an unknown unit fails both.
    CONSTRAINT interval_mention_value_check CHECK (
        (unit = 'days' AND every_low BETWEEN 1 AND 730 AND coalesce(every_high, 1) <= 730)
        OR (unit = 'weeks' AND every_low BETWEEN 1 AND 104 AND coalesce(every_high, 1) <= 104)
        OR (unit = 'months' AND every_low BETWEEN 1 AND 60 AND coalesce(every_high, 1) <= 60)
        OR (unit = 'years' AND every_low BETWEEN 1 AND 5 AND coalesce(every_high, 1) <= 5)),
    -- A quote or population span from the full text needs a full-text reading.
    CONSTRAINT interval_mention_part_basis_check CHECK (
        (part <> 'full_text' AND population_part IS DISTINCT FROM 'full_text')
        OR basis = 'full_text'),
    CONSTRAINT interval_mention_extraction_fkey
        FOREIGN KEY (item_id, content_sha256, basis, extractor, model)
        REFERENCES research.interval_extraction ON DELETE CASCADE,
    CONSTRAINT interval_mention_ordinal_key
        UNIQUE (item_id, content_sha256, basis, extractor, model, topic_key, ordinal)
);
-- The intervals route reads one topic's mentions (5.6, section 8); deleting a topic needs it too.
CREATE INDEX interval_mention_topic ON research.interval_mention (topic_key);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    research.interval_extraction, research.interval_mention TO phi_research_job;
GRANT SELECT ON TABLE research.interval_extraction, research.interval_mention TO phi_research_ui;
