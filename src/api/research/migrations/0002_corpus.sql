-- 0002 corpus: sources, topics, cursors, items with their topics, links and text, and the
-- owner's marks. Design: docs/architecture/RESEARCH_LAYER.md sections 2, 3.4 and 4; the field
-- rules mirror src/api/research/normalise.py (Item), so a valid Item always fits.
--
-- Everything here is public metadata stored in plaintext, except research.owner_mark: the
-- owner's saved and hidden marks are owner data (they show interest in a paper). They stay in
-- this local database, are never sent anywhere and never reach Qdrant (section 7.2). The job
-- may read them only to drop hidden items from the index.
--
-- Grants follow the role table of section 4 exactly:
--   phi_research_job  SELECT, INSERT, UPDATE on source, topic, fetch_cursor, item, item_topic,
--                     item_link, item_text; DELETE on item_text; SELECT on owner_mark
--   phi_research_ui   SELECT on everything; INSERT, UPDATE, DELETE on owner_mark

-- One row per public service the job reads, plus openrouter for the model provider. A new
-- source needs an egress decision (ADR-016, RD1) and therefore a new migration.
CREATE TABLE research.source (
    source_id          text NOT NULL
                       CONSTRAINT source_pkey PRIMARY KEY
                       CONSTRAINT source_source_id_check CHECK (source_id IN (
                           'pubmed', 'europepmc', 'ctgov', 'biorxiv', 'crossref', 'openalex',
                           'openrouter')),
    host               text NOT NULL
                       CONSTRAINT source_host_check CHECK (
                           char_length(host) <= 253
                           AND host ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'),
    terms_url          text NOT NULL
                       CONSTRAINT source_terms_url_check
                       CHECK (char_length(terms_url) <= 2000 AND terms_url ~ '^https://[!-~]+$'),
    attribution        text NOT NULL
                       CONSTRAINT source_attribution_check
                       CHECK (char_length(attribution) BETWEEN 1 AND 300),
    rights_reviewed_on date NOT NULL,
    enabled            boolean NOT NULL DEFAULT true
);

-- Topics come from src/api/research/topic_queries.json (repository constants, section 2.1).
CREATE TABLE research.topic (
    topic_key     text NOT NULL
                  CONSTRAINT topic_pkey PRIMARY KEY
                  CONSTRAINT topic_topic_key_check
                  CHECK (topic_key ~ '^(exam|activity|goal|custom):[a-z0-9_]{1,64}$'),
    label         text NOT NULL
                  CONSTRAINT topic_label_check CHECK (char_length(label) BETWEEN 1 AND 120),
    group_key     text
                  CONSTRAINT topic_group_key_check CHECK (group_key ~ '^[a-z0-9_]{1,64}$'),
    -- exam: keys come from the lab catalogue; activity: and goal: from the fixed vocabulary.
    origin        text NOT NULL
                  CONSTRAINT topic_origin_check CHECK (origin = CASE split_part(topic_key, ':', 1)
                      WHEN 'exam' THEN 'catalogue'
                      WHEN 'custom' THEN 'custom'
                      ELSE 'vocabulary' END),
    enabled       boolean NOT NULL DEFAULT true,
    query_version text NOT NULL
                  CONSTRAINT topic_query_version_check
                  CHECK (query_version ~ '^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$')
);

-- How far each source and topic pair is fetched. Whole-feed sources (medRxiv and bioRxiv,
-- Crossref) use topic_key '*', so this column cannot reference research.topic.
CREATE TABLE research.fetch_cursor (
    source_id     text NOT NULL
                  CONSTRAINT fetch_cursor_source_id_fkey REFERENCES research.source,
    topic_key     text NOT NULL
                  CONSTRAINT fetch_cursor_topic_key_check CHECK (
                      topic_key = '*' OR topic_key ~ '^(exam|activity|goal|custom):[a-z0-9_]{1,64}$'),
    covered_until date NOT NULL,
    CONSTRAINT fetch_cursor_pkey PRIMARY KEY (source_id, topic_key)
);

-- One public record. canonical_key and rights_class are derived exactly as normalise.py
-- derives them; the two CHECKs below hold the stored row to that derivation.
-- source_id is the source that produced the stored version (Item.source_id), so a stored row
-- can be read back into an Item; it is not in section 4's illustrative DDL.
CREATE TABLE research.item (
    item_id               uuid NOT NULL CONSTRAINT item_pkey PRIMARY KEY,
    canonical_key         text NOT NULL CONSTRAINT item_canonical_key_key UNIQUE,
    source_id             text NOT NULL
                          CONSTRAINT item_source_id_fkey REFERENCES research.source,
    kind                  text NOT NULL
                          CONSTRAINT item_kind_check CHECK (kind IN ('article', 'preprint', 'trial')),
    pmid                  bigint
                          CONSTRAINT item_pmid_key UNIQUE
                          CONSTRAINT item_pmid_check CHECK (pmid BETWEEN 1 AND 9999999999),
    pmcid                 text CONSTRAINT item_pmcid_check CHECK (pmcid ~ '^PMC[0-9]{1,10}$'),
    doi                   text
                          CONSTRAINT item_doi_check
                          CHECK (doi ~ '^10\.[0-9]{4,9}/[!-~]{1,250}$' AND doi = lower(doi)),
    nct_id                text
                          CONSTRAINT item_nct_id_key UNIQUE
                          CONSTRAINT item_nct_id_check CHECK (nct_id ~ '^NCT[0-9]{8}$'),
    preprint_server       text
                          CONSTRAINT item_preprint_server_check
                          CHECK (preprint_server IN ('medrxiv', 'biorxiv')),
    preprint_version      integer
                          CONSTRAINT item_preprint_version_check
                          CHECK (preprint_version BETWEEN 1 AND 9999),
    published_version_key text
                          CONSTRAINT item_published_version_key_check CHECK (published_version_key ~
                              '^(pmid:[1-9][0-9]{0,9}|doi:10\.[0-9]{4,9}/[!-~]{1,250}|nct:NCT[0-9]{8}|ppr:(medrxiv|biorxiv):10\.[0-9]{4,9}/[!-~]{1,250})$'),
    title                 text NOT NULL
                          CONSTRAINT item_title_check CHECK (char_length(title) BETWEEN 1 AND 1000),
    journal               text
                          CONSTRAINT item_journal_check CHECK (char_length(journal) BETWEEN 1 AND 300),
    language              text CONSTRAINT item_language_check CHECK (language ~ '^[a-z]{2,3}$'),
    published_date        date,
    entry_date            date,
    -- Slugs (normalise.slug): lower-case ASCII words joined by single underscores.
    study_type            text[] NOT NULL DEFAULT '{}'
                          CONSTRAINT item_study_type_check CHECK (
                              cardinality(study_type) <= 24
                              AND array_position(study_type, NULL) IS NULL
                              AND array_to_string(study_type, ',')
                                  ~ '^([a-z0-9]+(_[a-z0-9]+)*(,[a-z0-9]+(_[a-z0-9]+)*)*)?$'),
    population_tag        text NOT NULL DEFAULT 'unknown'
                          CONSTRAINT item_population_tag_check CHECK (
                              population_tag IN ('human', 'animal', 'human_and_animal', 'unknown')),
    journal_flags         text[] NOT NULL DEFAULT '{}'
                          CONSTRAINT item_journal_flags_check CHECK (
                              array_position(journal_flags, NULL) IS NULL
                              AND array_to_string(journal_flags, ',')
                                  ~ '^([a-z0-9]+(_[a-z0-9]+)*(,[a-z0-9]+(_[a-z0-9]+)*)*)?$'),
    status                text NOT NULL DEFAULT 'active'
                          CONSTRAINT item_status_check CHECK (
                              status IN ('active', 'corrected', 'concern', 'retracted', 'withdrawn')),
    status_sources        text[] NOT NULL DEFAULT '{}'
                          CONSTRAINT item_status_sources_check CHECK (status_sources
                              <@ ARRAY['pubmed', 'crossref', 'openalex', 'ctgov', 'biorxiv']::text[]),
    licence               text
                          CONSTRAINT item_licence_check CHECK (licence ~ '^[a-z0-9][a-z0-9 .-]{0,63}$'),
    rights_class          text NOT NULL
                          CONSTRAINT item_rights_class_check CHECK (
                              rights_class IN ('public_domain', 'open_cc', 'abstract_only',
                                               'preprint_licence', 'registry')
                              AND (kind = 'trial') = (rights_class = 'registry')
                              AND (kind = 'preprint') = (rights_class = 'preprint_licence')),
    is_open_access        boolean,
    trial_status          text
                          CONSTRAINT item_trial_status_check CHECK (trial_status ~ '^[a-z0-9_]{1,40}$'),
    trial_phase           text
                          CONSTRAINT item_trial_phase_check
                          CHECK (trial_phase ~ '^[a-z0-9_]{1,40}(\|[a-z0-9_]{1,40}){0,7}$'),
    record_revision       text NOT NULL
                          CONSTRAINT item_record_revision_check
                          CHECK (char_length(record_revision) BETWEEN 1 AND 64),
    content_sha256        bytea NOT NULL
                          CONSTRAINT item_content_sha256_check CHECK (octet_length(content_sha256) = 32),
    first_seen_at         timestamptz NOT NULL,
    last_seen_at          timestamptz NOT NULL,
    CONSTRAINT item_seen_check CHECK (last_seen_at >= first_seen_at),
    -- normalise.canonical_key: trial nct:; preprint ppr:<server>:<doi> when both are known;
    -- otherwise pmid:, else doi:. A NULL result (no usable identifier) fails.
    CONSTRAINT item_canonical_key_check CHECK (canonical_key IS NOT DISTINCT FROM CASE
        WHEN kind = 'trial' THEN 'nct:' || nct_id
        WHEN kind = 'preprint' AND preprint_server IS NOT NULL AND doi IS NOT NULL
            THEN 'ppr:' || preprint_server || ':' || doi
        WHEN pmid IS NOT NULL THEN 'pmid:' || pmid
        ELSE 'doi:' || doi
    END)
);
CREATE INDEX item_published_date ON research.item (published_date DESC);
CREATE INDEX item_study_type ON research.item USING gin (study_type);
-- Crossref notices and OpenAlex enrichment are matched to the corpus by DOI (section 3.2,
-- steps 6 and 7). Not unique: a preprint and its journal version are separate items.
CREATE INDEX item_doi ON research.item (doi) WHERE doi IS NOT NULL;

-- first_run_id names the fetch_run that first tagged the pair. It has no foreign key on
-- purpose: item rows are kept indefinitely, fetch_run rows for two years (section 3.5).
CREATE TABLE research.item_topic (
    item_id      uuid NOT NULL
                 CONSTRAINT item_topic_item_id_fkey REFERENCES research.item ON DELETE CASCADE,
    topic_key    text NOT NULL
                 CONSTRAINT item_topic_topic_key_fkey REFERENCES research.topic,
    first_run_id bigint NOT NULL
                 CONSTRAINT item_topic_first_run_id_check CHECK (first_run_id > 0),
    CONSTRAINT item_topic_pkey PRIMARY KEY (item_id, topic_key)
);
-- Topic cards and the topic filter start from the topic (section 6.2).
CREATE INDEX item_topic_topic ON research.item_topic (topic_key, item_id);

-- "from_item <relation> to_key" (normalise.py). to_key may name an item not stored yet.
CREATE TABLE research.item_link (
    from_item uuid NOT NULL
              CONSTRAINT item_link_from_item_fkey REFERENCES research.item ON DELETE CASCADE,
    to_key    text NOT NULL
              CONSTRAINT item_link_to_key_check CHECK (to_key ~
                  '^(pmid:[1-9][0-9]{0,9}|doi:10\.[0-9]{4,9}/[!-~]{1,250}|nct:NCT[0-9]{8}|ppr:(medrxiv|biorxiv):10\.[0-9]{4,9}/[!-~]{1,250})$'),
    -- Crossref withdrawal and removal notices are stored as retraction_in, with item.status
    -- 'withdrawn' (RESEARCH-06).
    relation  text NOT NULL
              CONSTRAINT item_link_relation_check CHECK (relation IN (
                  'retraction_in', 'erratum_in', 'concern_in', 'trial_of', 'publication_of',
                  'preprint_of', 'published_as')),
    CONSTRAINT item_link_pkey PRIMARY KEY (from_item, to_key, relation)
);
-- Reverse lookups: which stored items point at this key (journal version, trial reports).
CREATE INDEX item_link_target ON research.item_link (to_key);

CREATE TABLE research.item_text (
    item_id       uuid NOT NULL
                  CONSTRAINT item_text_item_id_fkey REFERENCES research.item ON DELETE CASCADE,
    ordinal       integer NOT NULL CONSTRAINT item_text_ordinal_check CHECK (ordinal >= 0),
    part          text NOT NULL
                  CONSTRAINT item_text_part_check
                  CHECK (part IN ('abstract', 'trial_summary', 'full_text')),
    section_label text
                  CONSTRAINT item_text_section_label_check
                  CHECK (char_length(section_label) BETWEEN 1 AND 120),
    body          text NOT NULL
                  CONSTRAINT item_text_body_check CHECK (char_length(body) BETWEEN 1 AND 20000),
    CONSTRAINT item_text_pkey PRIMARY KEY (item_id, ordinal)
);

-- Owner data (see the header). No cascade: an item with a mark cannot be deleted by accident.
CREATE TABLE research.owner_mark (
    item_id   uuid NOT NULL
              CONSTRAINT owner_mark_pkey PRIMARY KEY
              CONSTRAINT owner_mark_item_id_fkey REFERENCES research.item,
    mark      text NOT NULL CONSTRAINT owner_mark_mark_check CHECK (mark IN ('saved', 'hidden')),
    marked_at timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE ON TABLE
    research.source, research.topic, research.fetch_cursor, research.item, research.item_topic,
    research.item_link, research.item_text
    TO phi_research_job;
GRANT DELETE ON TABLE research.item_text TO phi_research_job;
GRANT SELECT ON TABLE research.owner_mark TO phi_research_job;

GRANT SELECT ON TABLE
    research.source, research.topic, research.fetch_cursor, research.item, research.item_topic,
    research.item_link, research.item_text, research.owner_mark
    TO phi_research_ui;
GRANT INSERT, UPDATE, DELETE ON TABLE research.owner_mark TO phi_research_ui;
