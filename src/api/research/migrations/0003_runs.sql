-- 0003 runs and index: the daily job's run records, its outbound request log and the chunks
-- that feed Qdrant. Design: docs/architecture/RESEARCH_LAYER.md sections 3, 4, 5.1 and 5.3;
-- docs/architecture/LOCAL_STORAGE.md section 5.3 step 8 (index_run).
--
-- All plaintext, none of it owner data: run counts and error codes, request hosts, paths,
-- constant topic keys and date windows, and public chunk text. Search-box text and Ask AI
-- questions are never stored (section 6.1, 6.5).
--
-- Grants (section 4):
--   phi_research_job  SELECT, INSERT, UPDATE on fetch_run, index_run, chunk; DELETE on chunk;
--                     INSERT, DELETE on outbound_request, plus SELECT (see below)
--   phi_research_ui   SELECT on all four
--
-- Identity columns need no sequence grant: INSERT on the table is enough.

CREATE TABLE research.fetch_run (
    run_id               bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT fetch_run_pkey PRIMARY KEY,
    started_at           timestamptz NOT NULL,
    finished_at          timestamptz,
    outcome              text
                         CONSTRAINT fetch_run_outcome_check
                         CHECK (outcome IN ('done', 'partial', 'failed')),
    -- Plain counts and snapshots, for example the OpenAlex budget (openalex.Budget.snapshot()).
    counts               jsonb NOT NULL DEFAULT '{}'
                         CONSTRAINT fetch_run_counts_check CHECK (jsonb_typeof(counts) = 'object'),
    error_codes          text[] NOT NULL DEFAULT '{}'
                         CONSTRAINT fetch_run_error_codes_check CHECK (
                             cardinality(error_codes) <= 500
                             AND array_position(error_codes, NULL) IS NULL
                             AND array_to_string(error_codes, ',')
                                 ~ '^([a-z0-9][a-z0-9_.:-]{0,127}(,[a-z0-9][a-z0-9_.:-]{0,127})*)?$'),
    -- ClinicalTrials.gov `dataTimestamp` (/api/v2/version), read once per run and applying to
    -- every trial the run stored. The terms ask for this processing date to be shown. The
    -- service gives no time zone, so it is kept as given (RESEARCH-06).
    ctgov_data_timestamp timestamp,
    -- A run is open (no finish, no outcome) or closed (both, finish not before start).
    CONSTRAINT fetch_run_finished_check CHECK (
        (finished_at IS NULL) = (outcome IS NULL)
        AND (finished_at IS NULL OR finished_at >= started_at))
);

-- One row per index build or incremental update (LOCAL_STORAGE §5.3 step 8).
CREATE TABLE research.index_run (
    run_id             bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT index_run_pkey PRIMARY KEY,
    fetch_run_id       bigint
                       CONSTRAINT index_run_fetch_run_id_fkey
                       REFERENCES research.fetch_run ON DELETE SET NULL,
    -- Physical Qdrant collection, for example public_literature__me5l1024__v1. The index
    -- client accepts only public_* collections (LOCAL_STORAGE §5.1).
    build              text NOT NULL
                       CONSTRAINT index_run_build_check CHECK (build ~ '^public_[a-z0-9_]{1,200}$'),
    mode               text NOT NULL
                       CONSTRAINT index_run_mode_check CHECK (mode IN ('full', 'incremental')),
    embedding_model    text NOT NULL
                       CONSTRAINT index_run_embedding_model_check
                       CHECK (embedding_model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$'),
    embedding_revision text NOT NULL
                       CONSTRAINT index_run_embedding_revision_check
                       CHECK (embedding_revision ~ '^[!-~]{1,128}$'),
    dimensions         integer NOT NULL
                       CONSTRAINT index_run_dimensions_check CHECK (dimensions BETWEEN 1 AND 65536),
    chunking_version   text NOT NULL
                       CONSTRAINT index_run_chunking_version_check
                       CHECK (chunking_version ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    alias_switched     boolean NOT NULL DEFAULT false,
    started_at         timestamptz NOT NULL,
    finished_at        timestamptz,
    outcome            text
                       CONSTRAINT index_run_outcome_check
                       CHECK (outcome IN ('done', 'partial', 'failed')),
    counts             jsonb NOT NULL DEFAULT '{}'
                       CONSTRAINT index_run_counts_check CHECK (jsonb_typeof(counts) = 'object'),
    error_codes        text[] NOT NULL DEFAULT '{}'
                       CONSTRAINT index_run_error_codes_check CHECK (
                           cardinality(error_codes) <= 500
                           AND array_position(error_codes, NULL) IS NULL
                           AND array_to_string(error_codes, ',')
                               ~ '^([a-z0-9][a-z0-9_.:-]{0,127}(,[a-z0-9][a-z0-9_.:-]{0,127})*)?$'),
    CONSTRAINT index_run_finished_check CHECK (
        (finished_at IS NULL) = (outcome IS NULL)
        AND (finished_at IS NULL OR finished_at >= started_at))
);

-- Requests to the public literature hosts only. Model calls, including OpenRouter's public
-- price and ZDR lists, go to research.model_request; the host list keeps them out of here.
-- The path never carries a query string: the topic and window have their own columns.
CREATE TABLE research.outbound_request (
    request_id  bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT outbound_request_pkey PRIMARY KEY,
    run_id      bigint
                CONSTRAINT outbound_request_run_id_fkey
                REFERENCES research.fetch_run ON DELETE SET NULL,
    at          timestamptz NOT NULL,
    host        text NOT NULL
                CONSTRAINT outbound_request_host_check CHECK (host IN (
                    'eutils.ncbi.nlm.nih.gov', 'www.ebi.ac.uk', 'clinicaltrials.gov',
                    'api.biorxiv.org', 'api.crossref.org', 'api.openalex.org')),
    path        text NOT NULL
                CONSTRAINT outbound_request_path_check
                CHECK (char_length(path) <= 512 AND path ~ '^/[!-~]*$' AND path !~ '[?#]'),
    topic_key   text
                CONSTRAINT outbound_request_topic_key_check
                CHECK (topic_key ~ '^(exam|activity|goal|custom):[a-z0-9_]{1,64}$'),
    window_from date,
    window_to   date,
    http_status integer
                CONSTRAINT outbound_request_http_status_check CHECK (http_status BETWEEN 100 AND 599),
    bytes_in    integer CONSTRAINT outbound_request_bytes_in_check CHECK (bytes_in >= 0),
    CONSTRAINT outbound_request_window_check CHECK (window_from <= window_to)
);
-- Retention (90 days) and the per-host 30-day counts on the status page scan by time.
CREATE INDEX outbound_request_at ON research.outbound_request (at);

-- Chunks of item text for Qdrant (section 5.1). The text here is authoritative; Qdrant holds
-- vectors and an allow-listed payload only. AI summaries are never chunked.
CREATE TABLE research.chunk (
    chunk_id         uuid NOT NULL CONSTRAINT chunk_pkey PRIMARY KEY,
    item_id          uuid NOT NULL
                     CONSTRAINT chunk_item_id_fkey REFERENCES research.item ON DELETE CASCADE,
    ordinal          integer NOT NULL CONSTRAINT chunk_ordinal_check CHECK (ordinal >= 0),
    locator          text NOT NULL
                     CONSTRAINT chunk_locator_check CHECK (char_length(locator) BETWEEN 1 AND 200),
    body             text NOT NULL
                     CONSTRAINT chunk_body_check CHECK (char_length(body) BETWEEN 1 AND 20000),
    language         text CONSTRAINT chunk_language_check CHECK (language ~ '^[a-z]{2,3}$'),
    token_count      integer NOT NULL
                     CONSTRAINT chunk_token_count_check CHECK (token_count BETWEEN 1 AND 8192),
    body_sha256      bytea NOT NULL
                     CONSTRAINT chunk_body_sha256_check CHECK (octet_length(body_sha256) = 32),
    chunking_version text NOT NULL
                     CONSTRAINT chunk_chunking_version_check
                     CHECK (chunking_version ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    -- The physical collection the chunk's point was written to; NULL until written.
    indexed_build    text
                     CONSTRAINT chunk_indexed_build_check
                     CHECK (indexed_build ~ '^public_[a-z0-9_]{1,200}$'),
    body_tsv         tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED,
    CONSTRAINT chunk_item_id_ordinal_chunking_version_key UNIQUE (item_id, ordinal, chunking_version)
);
-- PostgreSQL full-text search is the last search fallback (section 6.1 step 5).
CREATE INDEX chunk_body_tsv ON research.chunk USING gin (body_tsv);
-- Replay after an interrupted run starts from chunks not yet written (section 3.6). Small:
-- in steady state it holds only the current run's chunks.
CREATE INDEX chunk_unindexed ON research.chunk (item_id) WHERE indexed_build IS NULL;

GRANT SELECT, INSERT, UPDATE ON TABLE research.fetch_run, research.index_run, research.chunk
    TO phi_research_job;
GRANT DELETE ON TABLE research.chunk TO phi_research_job;
-- Section 4 lists INSERT and DELETE. SELECT is added because PostgreSQL needs it for the
-- retention DELETE's WHERE clause (at < now() - 90 days) and for `research_daily status`.
GRANT SELECT, INSERT, DELETE ON TABLE research.outbound_request TO phi_research_job;

GRANT SELECT ON TABLE
    research.fetch_run, research.index_run, research.outbound_request, research.chunk
    TO phi_research_ui;
