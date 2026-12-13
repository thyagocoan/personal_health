-- 0009 item details: authors, trial sponsors, who checked a licence and when, and when a paper
-- was split into chunks and vectorised. RESEARCH-LIBRARY-DETAILS (owner option 1, 13 Dec 2026),
-- for the Library list (GET /v1/research/library/items).
--
-- Forward-only and additive. No earlier file is amended and no existing row changes: every new
-- column is either nullable or has a constant default, so adding it rewrites nothing; existing
-- rows read authors '{}', licence_checked_by '{}' and NULL elsewhere, which the list shows as
-- "not recorded". The daily run fills authors and sponsors in for older papers a batch at a
-- time (`details_at IS NULL` is its queue); nothing here back-dates a time it does not know.
--
-- All public metadata, in plaintext, as the rest of research.item:
--   authors             display names in the source's order ("Smith J", a group name), at most
--                       25, each 1 to 200 characters with no U+001F (normalise.MAX_AUTHORS)
--   sponsor             ClinicalTrials.gov lead sponsor of a trial registration
--   details_at          when the source last returned the paper's record with its authors or
--                       sponsor; NULL until it has (set exactly when details_state is found or
--                       none_listed)
--   details_state       found (names or a sponsor), none_listed (the record lists none) or
--                       not_found (the source did not return the record); NULL: never asked
--   details_tries       times the backfill asked; a paper not found is asked again on later
--                       runs, at most 3 times in all (store.DETAILS_MAX_TRIES)
--   licence_checked_by  enrichers that answered the licence and open-access check
--   licence_checked_at  when one last answered; set exactly when licence_checked_by is not empty
--   chunked_at          when the current chunks were written
--   chunk.vectorised_at when the chunk's vector was written to its build (indexed_build)
--   chunk.vector_origin made on this PC ('local') or by OpenRouter ('hosted')
-- Authors and sponsor are display metadata: they are not part of item.content_sha256, so
-- filling them in never re-chunks or re-summarises a paper (normalise.DETAIL_FIELDS).
--
-- chunk_version_item serves the Library list's per-paper chunk counts from the index alone
-- (index-only scan of the current chunking version); about 36,000 rows on the owner's PC.
--
-- Grants are unchanged and cover the new columns: table-level privileges apply to every column,
-- including ones added later. phi_research_job keeps SELECT, INSERT, UPDATE on item and chunk
-- (0002, 0003); phi_research_ui keeps SELECT on both.
-- Rollback: the columns stay; older code never names them.

ALTER TABLE research.item
    ADD COLUMN authors text[] NOT NULL DEFAULT '{}'
        CONSTRAINT item_authors_check CHECK (
            cardinality(authors) <= 25
            AND array_position(authors, NULL) IS NULL
            AND strpos(array_to_string(authors, ''), E'\x1f') = 0
            AND array_to_string(authors, E'\x1f') ~ '^([^\x1f]{1,200}(\x1f[^\x1f]{1,200})*)?$'),
    ADD COLUMN sponsor text
        CONSTRAINT item_sponsor_check CHECK (char_length(sponsor) BETWEEN 1 AND 300),
    ADD COLUMN details_at timestamptz,
    ADD COLUMN details_state text
        CONSTRAINT item_details_state_check CHECK (
            details_state IN ('found', 'none_listed', 'not_found')),
    ADD COLUMN details_tries smallint NOT NULL DEFAULT 0
        CONSTRAINT item_details_tries_check CHECK (details_tries BETWEEN 0 AND 100),
    ADD COLUMN licence_checked_by text[] NOT NULL DEFAULT '{}'
        CONSTRAINT item_licence_checked_by_check CHECK (
            licence_checked_by <@ ARRAY['europepmc', 'openalex']::text[]
            AND array_position(licence_checked_by, NULL) IS NULL),
    ADD COLUMN licence_checked_at timestamptz,
    ADD COLUMN chunked_at timestamptz,
    ADD CONSTRAINT item_licence_checked_at_check CHECK (
        (cardinality(licence_checked_by) = 0) = (licence_checked_at IS NULL)),
    ADD CONSTRAINT item_details_at_check CHECK (
        coalesce(details_state IN ('found', 'none_listed'), false) = (details_at IS NOT NULL));

ALTER TABLE research.chunk
    ADD COLUMN vectorised_at timestamptz,
    ADD COLUMN vector_origin text
        CONSTRAINT chunk_vector_origin_check CHECK (vector_origin IN ('local', 'hosted'));

CREATE INDEX chunk_version_item ON research.chunk (chunking_version, item_id)
    INCLUDE (indexed_build, vector_origin, vectorised_at);
