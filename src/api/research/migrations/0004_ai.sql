-- 0004 AI: summaries of public papers and the record of every model request.
-- Design: docs/architecture/RESEARCH_LAYER.md sections 4, 6.4, 6.5 and 6.6.
--
-- ai_summary holds model-written text about public papers, in plaintext. It is never chunked
-- or indexed (section 5.1) and is backed up rather than regenerated (section 8).
--
-- model_request records what went to the provider: feature, model, counts, cost, the length of
-- an owner question and the public item IDs sent. It has no column for a prompt, a question or
-- an answer, and the free-text-looking columns (model, provider, outcome) are restricted to
-- short identifier-like strings, so neither can be stored here by mistake.
--
-- Grants (section 4):
--   phi_research_job  INSERT, UPDATE, DELETE on ai_summary, plus SELECT (see below);
--                     INSERT, SELECT on model_request
--   phi_research_ui   SELECT on both; INSERT on model_request (Ask AI)
-- Nobody but the migrator can change or delete a model_request row.

CREATE TABLE research.ai_summary (
    item_id                uuid NOT NULL
                           CONSTRAINT ai_summary_item_id_fkey
                           REFERENCES research.item ON DELETE CASCADE,
    -- research.item.content_sha256 of the version summarised
    content_sha256         bytea NOT NULL
                           CONSTRAINT ai_summary_content_sha256_check
                           CHECK (octet_length(content_sha256) = 32),
    model                  text NOT NULL
                           CONSTRAINT ai_summary_model_check
                           CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$'),
    prompt_version         text NOT NULL
                           CONSTRAINT ai_summary_prompt_version_check
                           CHECK (prompt_version ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    created_at             timestamptz NOT NULL DEFAULT now(),
    state                  text NOT NULL
                           CONSTRAINT ai_summary_state_check
                           CHECK (state IN ('passed', 'rejected')),
    rejection_codes        text[] NOT NULL DEFAULT '{}'
                           CONSTRAINT ai_summary_rejection_codes_check CHECK (
                               cardinality(rejection_codes) <= 32
                               AND array_position(rejection_codes, NULL) IS NULL
                               AND array_to_string(rejection_codes, ',')
                                   ~ '^([a-z0-9][a-z0-9_.:-]{0,63}(,[a-z0-9][a-z0-9_.:-]{0,63})*)?$'),
    plain_summary          text
                           CONSTRAINT ai_summary_plain_summary_check
                           CHECK (char_length(plain_summary) BETWEEN 1 AND 1200),
    design                 text
                           CONSTRAINT ai_summary_design_check CHECK (design ~ '^[a-z0-9_]{1,64}$'),
    population             text
                           CONSTRAINT ai_summary_population_check
                           CHECK (char_length(population) BETWEEN 1 AND 400),
    sample_size            integer
                           CONSTRAINT ai_summary_sample_size_check CHECK (sample_size > 0),
    sample_size_as_printed text
                           CONSTRAINT ai_summary_sample_size_as_printed_check
                           CHECK (char_length(sample_size_as_printed) BETWEEN 1 AND 64),
    follow_up              text
                           CONSTRAINT ai_summary_follow_up_check
                           CHECK (char_length(follow_up) BETWEEN 1 AND 200),
    main_finding           text
                           CONSTRAINT ai_summary_main_finding_check
                           CHECK (char_length(main_finding) BETWEEN 1 AND 600),
    -- Output field of section 6.4: the kind of intervention studied, never an amount.
    intervention_described text
                           CONSTRAINT ai_summary_intervention_described_check
                           CHECK (char_length(intervention_described) BETWEEN 1 AND 200),
    limitations            jsonb
                           CONSTRAINT ai_summary_limitations_check CHECK (
                               limitations IS NULL
                               OR CASE WHEN jsonb_typeof(limitations) = 'array'
                                       THEN jsonb_array_length(limitations) <= 3
                                       ELSE false END),
    limitations_stated     boolean,
    basis                  text NOT NULL
                           CONSTRAINT ai_summary_basis_check CHECK (basis IN ('abstract', 'full_text')),
    cost_usd               numeric(10, 6) NOT NULL
                           CONSTRAINT ai_summary_cost_usd_check CHECK (cost_usd >= 0),
    -- Section 6.4 design check: the AI's design disagreed with the indexed publication type.
    -- The AI design is then stored as 'unclear' (never replaced by the index's type) and the
    -- page shows the indexed type with a note that the readings differ.
    design_disagrees_with_index boolean NOT NULL DEFAULT false,
    CONSTRAINT ai_summary_design_disagrees_with_index_check CHECK (
        NOT design_disagrees_with_index OR (state = 'passed' AND design = 'unclear')),
    -- A passed summary has text and no rejection codes; a rejected one has at least one code.
    CONSTRAINT ai_summary_state_consistency_check CHECK (
        (state = 'passed' AND rejection_codes = '{}' AND plain_summary IS NOT NULL)
        OR (state = 'rejected' AND cardinality(rejection_codes) > 0)),
    CONSTRAINT ai_summary_pkey PRIMARY KEY (item_id, content_sha256, model, prompt_version)
);

CREATE TABLE research.model_request (
    request_id              bigint GENERATED ALWAYS AS IDENTITY
                            CONSTRAINT model_request_pkey PRIMARY KEY,
    at                      timestamptz NOT NULL,
    feature                 text NOT NULL
                            CONSTRAINT model_request_feature_check CHECK (feature IN (
                                'summary', 'embed_bulk', 'expand', 'rerank', 'answer',
                                'price_refresh')),
    model                   text NOT NULL
                            CONSTRAINT model_request_model_check
                            CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$'),
    provider                text
                            CONSTRAINT model_request_provider_check
                            CHECK (provider ~ '^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$'),
    prompt_tokens           integer
                            CONSTRAINT model_request_prompt_tokens_check CHECK (prompt_tokens >= 0),
    completion_tokens       integer
                            CONSTRAINT model_request_completion_tokens_check
                            CHECK (completion_tokens >= 0),
    cached_tokens           integer
                            CONSTRAINT model_request_cached_tokens_check CHECK (cached_tokens >= 0),
    cost_usd                numeric(10, 6) NOT NULL DEFAULT 0
                            CONSTRAINT model_request_cost_usd_check CHECK (cost_usd >= 0),
    -- Items (or, for embed_bulk, chunks) in the request.
    item_count              integer NOT NULL DEFAULT 0
                            CONSTRAINT model_request_item_count_check CHECK (item_count >= 0),
    -- Public item IDs sent (section 6.5: "the item IDs sent"); empty for embed_bulk.
    item_ids                uuid[] NOT NULL DEFAULT '{}'
                            CONSTRAINT model_request_item_ids_check CHECK (
                                cardinality(item_ids) <= item_count
                                AND array_position(item_ids, NULL) IS NULL),
    -- Exactly the Ask AI steps carry the owner's question; only its length is kept.
    includes_owner_question boolean NOT NULL
                            CONSTRAINT model_request_includes_owner_question_check CHECK (
                                includes_owner_question = (feature IN ('expand', 'rerank', 'answer'))),
    question_chars          integer,
    http_status             integer
                            CONSTRAINT model_request_http_status_check
                            CHECK (http_status BETWEEN 100 AND 599),
    outcome                 text NOT NULL
                            CONSTRAINT model_request_outcome_check
                            CHECK (outcome ~ '^[a-z][a-z0-9_-]{0,31}$'),
    CONSTRAINT model_request_question_chars_check CHECK (
        CASE WHEN includes_owner_question
             THEN coalesce(question_chars BETWEEN 1 AND 2000, false)
             ELSE question_chars IS NULL END)
);
-- Spend against the daily and monthly caps is a sum over a UTC day or month (section 6.6).
CREATE INDEX model_request_at ON research.model_request (at);

-- Section 4 lists INSERT, UPDATE, DELETE. SELECT is added because PostgreSQL needs it for the
-- WHERE clause of any UPDATE or DELETE, for ON CONFLICT ... DO UPDATE and for the job to find
-- items still waiting for a summary.
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE research.ai_summary TO phi_research_job;
GRANT SELECT, INSERT ON TABLE research.model_request TO phi_research_job;

GRANT SELECT ON TABLE research.ai_summary, research.model_request TO phi_research_ui;
GRANT INSERT ON TABLE research.model_request TO phi_research_ui;
