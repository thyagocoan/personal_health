-- 0013 Ask me: saved conversations, the derived owner index, the share log, the persisted stop
-- latch and the deletion-ledger staging table.
-- Design: docs/architecture/ASK_ME.md 7.1 (DDL), 7.2, 7.5, 7.6, C4, C6, C10, C13 (ASKME-01),
-- ADR-022 and ADR-015; CONTAINER_PLATFORM.md 7.5 (revision 4, M-5) for the staging table.
-- Number fixed by the lead on 12 Dec 2026, after 0012_exam_plan.
--
-- Forward-only and additive: new tables, one seeded row in sharing_state, grants. No earlier
-- file is amended, no earlier table is altered and no existing row changes. Rollback: older
-- code ignores the tables; a later forward migration may drop the Ask me tables only with the
-- owner's agreement and after a backup; the share tables are kept (13).
--
-- Application-encrypted (AES-256-GCM, nonce(12) || ciphertext || tag(16), keys derived from
-- store-key): conversation_enc, turn_enc and setting_enc under 'pg askme v1'; vector_enc and
-- text_enc under 'pg askme index v1'. Every question, answer, title, receipt, never-send term,
-- name variant, vector and chunk of document or note text is in those columns only.
--
-- Queryable plaintext (say it plainly): conversation and turn IDs, revisions, turn counts and
-- ordinals, created/updated times, the pending flag and seal revision; chunk IDs, the journal
-- entry or document each chunk came from, source stamps, ordinals, page numbers, model tag,
-- chunk version and index time; per-document index outcome and time; the stop latch (stopped,
-- changed_at, revision); the whole share log (feature, step, model, provider policy, data
-- categories, item count, question length, turn number, time) and its completion (status,
-- attempts, provider slugs, cost); the ledger staging rows (UTC time, conversation UUID or ALL,
-- MAC, key generation). None of these carries question, answer or record text. The share log
-- deliberately has no conversation ID (AM-D4).
--
-- Grants (C4): phi_app gets SELECT, INSERT, UPDATE, DELETE on the five askme_* tables through
-- 0001's default privileges; SELECT and INSERT only on ai_share_log and ai_share_completion;
-- SELECT and UPDATE only on sharing_state (M2a); SELECT and DELETE only on
-- askme_ledger_staging, whose only writer is phi_migrator at restore (M-5). MAINTAIN on
-- askme_turn and askme_conversation lets the dashboard VACUUM after a delete (M6, PostgreSQL
-- 17).
--
-- Reset (7.6): the 'askme' scope of localdb.maintenance; the 'clinical' and 'journal' scopes
-- also truncate askme_chunk and askme_index_state, which are derived. RESET_KEPT holds
-- ai_share_log, ai_share_completion, sharing_state and askme_ledger_staging.

-- Sealed: nonce(12) || AES-256-GCM || tag(16), key purpose 'pg askme v1'.
CREATE TABLE health.askme_conversation (
    conversation_id  uuid CONSTRAINT askme_conversation_pkey PRIMARY KEY,
    revision         integer NOT NULL
                     CONSTRAINT askme_conversation_revision_check CHECK (revision >= 1),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    turn_count       integer NOT NULL DEFAULT 0
                     CONSTRAINT askme_conversation_turn_count_check
                     CHECK (turn_count BETWEEN 0 AND 200),
    conversation_enc bytea NOT NULL
                     CONSTRAINT askme_conversation_conversation_enc_check
                     CHECK (octet_length(conversation_enc) BETWEEN 29 AND 4124)
    -- {title, own_data, categories[], include_age_sex, preview_each_turn}
    -- AAD = conversation_id || 'askme conversation' || revision (4 bytes BE)
);
CREATE INDEX askme_conversation_updated
    ON health.askme_conversation (updated_at DESC, conversation_id);

CREATE TABLE health.askme_turn (
    turn_id         uuid CONSTRAINT askme_turn_pkey PRIMARY KEY,
    conversation_id uuid NOT NULL
                    CONSTRAINT askme_turn_conversation_id_fkey
                    REFERENCES health.askme_conversation ON DELETE CASCADE,
    ordinal         integer NOT NULL
                    CONSTRAINT askme_turn_ordinal_check CHECK (ordinal BETWEEN 1 AND 200),
    created_at      timestamptz NOT NULL DEFAULT now(),
    pending         boolean NOT NULL,  -- true between save-before-send and the final save
    seal_revision   smallint NOT NULL
                    CONSTRAINT askme_turn_seal_revision_check CHECK (seal_revision IN (1, 2)),
    turn_enc        bytea NOT NULL
                    CONSTRAINT askme_turn_turn_enc_check
                    CHECK (octet_length(turn_enc) BETWEEN 29 AND 131100),
    -- {question, state, own_data, verdict, records[], research[], record_refs[], citations[],
    --  notices[], receipt{block, categories, counts, withheld[], history_turns, item_ids,
    --  question_chars, model, providers[], attempts, cost_usd}}
    -- AAD = turn_id || conversation_id || ordinal (4 BE) || 'askme turn' || seal_revision
    CONSTRAINT askme_turn_conversation_id_ordinal_key UNIQUE (conversation_id, ordinal)
);
CREATE INDEX askme_turn_pending ON health.askme_turn (pending) WHERE pending;

CREATE TABLE health.askme_setting (
    slot        boolean DEFAULT true
                CONSTRAINT askme_setting_pkey PRIMARY KEY
                CONSTRAINT askme_setting_slot_check CHECK (slot),
    revision    integer NOT NULL CONSTRAINT askme_setting_revision_check CHECK (revision >= 1),
    setting_enc bytea NOT NULL
                CONSTRAINT askme_setting_setting_enc_check
                CHECK (octet_length(setting_enc) BETWEEN 29 AND 16412)
    -- AAD = 'askme setting' || revision (4 bytes BE)   (I2)
    -- {never_send[] (<= 200 terms of 3-60 chars), name_variants[] (<= 10, H1.1), preview_default,
    --  key_seen_at (M2c), consent_seen_at (M2b notice, ASKME-D4),
    --  velocity{min_seconds, per_hour} (M1; N5: the only place the velocity bound is stored)}
);

-- M2a: the persisted "Stop all sharing now" latch. Plaintext, one row; kept through resets.
CREATE TABLE health.sharing_state (
    slot       boolean DEFAULT true
               CONSTRAINT sharing_state_pkey PRIMARY KEY
               CONSTRAINT sharing_state_slot_check CHECK (slot),
    stopped    boolean NOT NULL DEFAULT false,
    changed_at timestamptz NOT NULL DEFAULT now(),
    revision   integer NOT NULL CONSTRAINT sharing_state_revision_check CHECK (revision >= 1)
);
-- phi_app: SELECT, UPDATE. An unreadable row at start means stopped (fail closed). phi_app
-- cannot INSERT, so the one row is written here: not stopped, revision 1.
INSERT INTO health.sharing_state (slot, stopped, revision) VALUES (true, false, 1);
-- M6: GRANT MAINTAIN ON health.askme_turn, health.askme_conversation TO phi_app (PostgreSQL 17).

-- Derived owner index (3). Key purpose 'pg askme index v1'.
CREATE TABLE health.askme_chunk (
    chunk_id         uuid CONSTRAINT askme_chunk_pkey PRIMARY KEY,
    journal_entry_id uuid CONSTRAINT askme_chunk_journal_entry_id_fkey
                     REFERENCES health.journal_entry ON DELETE CASCADE,
    document_id      uuid CONSTRAINT askme_chunk_document_id_fkey
                     REFERENCES health.clinical_document ON DELETE CASCADE,
    source_stamp     text NOT NULL
                     CONSTRAINT askme_chunk_source_stamp_check
                     CHECK (char_length(source_stamp) BETWEEN 1 AND 40),
    ordinal          integer NOT NULL CONSTRAINT askme_chunk_ordinal_check CHECK (ordinal >= 0),
    page             integer CONSTRAINT askme_chunk_page_check CHECK (page >= 1),
    model_tag        text NOT NULL
                     CONSTRAINT askme_chunk_model_tag_check CHECK (model_tag = 'me5l1024'),
    chunk_version    text NOT NULL
                     CONSTRAINT askme_chunk_chunk_version_check CHECK (chunk_version = 'k1'),
    indexed_at       timestamptz NOT NULL DEFAULT now(),
    vector_enc       bytea NOT NULL
                     CONSTRAINT askme_chunk_vector_enc_check
                     CHECK (octet_length(vector_enc) = 4124),  -- 1024 x float32 + 28
    text_enc         bytea NOT NULL
                     CONSTRAINT askme_chunk_text_enc_check
                     CHECK (octet_length(text_enc) BETWEEN 29 AND 8220),
    -- AAD = chunk_id || 'askme vector' | 'askme text' || source id || source_stamp
    CONSTRAINT askme_chunk_check CHECK ((journal_entry_id IS NULL) <> (document_id IS NULL))
);
CREATE INDEX askme_chunk_journal
    ON health.askme_chunk (journal_entry_id) WHERE journal_entry_id IS NOT NULL;
CREATE INDEX askme_chunk_document
    ON health.askme_chunk (document_id) WHERE document_id IS NOT NULL;

CREATE TABLE health.askme_index_state (
    document_id  uuid CONSTRAINT askme_index_state_pkey PRIMARY KEY
                 CONSTRAINT askme_index_state_document_id_fkey
                 REFERENCES health.clinical_document ON DELETE CASCADE,
    source_stamp text NOT NULL,
    outcome      text NOT NULL
                 CONSTRAINT askme_index_state_outcome_check
                 CHECK (outcome IN ('indexed', 'no_text', 'too_large', 'failed')),
    at           timestamptz NOT NULL DEFAULT now()
);

-- Share tables, as ADR-018 9.6 with the Ask me additions. No earlier migration created them.
CREATE TABLE health.ai_share_log (
    share_id        uuid CONSTRAINT ai_share_log_pkey PRIMARY KEY,
    at              timestamptz NOT NULL DEFAULT now(),
    feature         text NOT NULL
                    CONSTRAINT ai_share_log_feature_check
                    CHECK (feature IN ('askme', 'research_chat', 'nutrition_plan',
                                       'nutrition_targets')),
    step            text NOT NULL
                    CONSTRAINT ai_share_log_step_check
                    CHECK (step IN ('answer', 'expand', 'rerank', 'plan', 'targets', 'consent')),
    model           text NOT NULL,
    provider_policy text NOT NULL,
    result_ids      uuid[],            -- NULL for askme (no record IDs are logged)
    field_classes   text[] NOT NULL,   -- closed set, checked by the trigger-free CHECK below
    item_count      integer NOT NULL
                    CONSTRAINT ai_share_log_item_count_check CHECK (item_count BETWEEN 0 AND 1000),
    question_chars  integer NOT NULL
                    CONSTRAINT ai_share_log_question_chars_check
                    CHECK (question_chars BETWEEN 0 AND 2000),
    turn            integer CONSTRAINT ai_share_log_turn_check CHECK (turn BETWEEN 1 AND 200),
    CONSTRAINT ai_share_log_field_classes_check CHECK (field_classes <@ ARRAY[
        'lab_result', 'apple_activity', 'apple_sleep', 'apple_heart', 'apple_blood_pressure',
        'apple_body', 'apple_workout', 'medicine', 'medicine_dose', 'journal_text', 'profile',
        'age_band', 'age_sex', 'document_text', 'question_details', 'history_with_own_data',
        'consent_global_on', 'consent_global_off', 'consent_conversation_on',
        'consent_conversation_off', 'sharing_stopped', 'sharing_resumed', 'position', 'value',
        'range', 'timing', 'verification']::text[]),
    -- N4 (ASKME-D4): consent and sharing rows carry no model, policy, question or items.
    CONSTRAINT ai_share_log_consent_shape_check CHECK (step <> 'consent' OR (
        cardinality(field_classes) = 1
        AND field_classes <@ ARRAY['consent_global_on', 'consent_global_off',
            'consent_conversation_on', 'consent_conversation_off', 'sharing_stopped',
            'sharing_resumed']::text[]
        AND item_count = 0 AND question_chars = 0
        AND model = 'none' AND provider_policy = 'none'
        AND result_ids IS NULL AND turn IS NULL)),
    CONSTRAINT ai_share_log_consent_step_check CHECK (step = 'consent' OR NOT (
        field_classes && ARRAY['consent_global_on', 'consent_global_off',
            'consent_conversation_on', 'consent_conversation_off', 'sharing_stopped',
            'sharing_resumed']::text[]))
);
CREATE TABLE health.ai_share_completion (
    share_id  uuid CONSTRAINT ai_share_completion_pkey PRIMARY KEY
              CONSTRAINT ai_share_completion_share_id_fkey
              REFERENCES health.ai_share_log,  -- no cascade; neither is deleted
    at        timestamptz NOT NULL DEFAULT now(),
    status    text NOT NULL
              CONSTRAINT ai_share_completion_status_check
              CHECK (status IN ('sent', 'failed', 'outcome_unknown', 'provider_mismatch')),
    attempts  smallint NOT NULL
              CONSTRAINT ai_share_completion_attempts_check CHECK (attempts BETWEEN 0 AND 3),
    providers text[] NOT NULL,
    cost_usd  numeric(10, 6)
);
-- phi_app: SELECT, INSERT only on both (C4).

-- Deletion-ledger staging (CONTAINER_PLATFORM 7.5, M-5). At a restore, health-worker writes
-- the chosen chain here as phi_migrator (entries and MACs, no content); at start the dashboard
-- verifies it with store-key, re-seeds the askme-ledger file if the live chain is a prefix of
-- it (or takes the union on a fork), then deletes the rows. entry is the exact ledger line
-- '<UTC ISO, microseconds> <conversation uuid or ALL>' that the MAC covers (api.askme.ledger).
CREATE TABLE health.askme_ledger_staging (
    ordinal        integer
                   CONSTRAINT askme_ledger_staging_pkey PRIMARY KEY
                   CONSTRAINT askme_ledger_staging_ordinal_check CHECK (ordinal >= 1),
    entry          text NOT NULL
                   CONSTRAINT askme_ledger_staging_entry_check CHECK (entry ~ (
                       '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z '
                       '(ALL|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$')),
    mac            bytea NOT NULL
                   CONSTRAINT askme_ledger_staging_mac_check CHECK (octet_length(mac) = 32),
    key_generation text NOT NULL
                   CONSTRAINT askme_ledger_staging_key_generation_check
                   CHECK (key_generation ~ '^[0-9a-f]{16}$'),
    staged_at      timestamptz NOT NULL DEFAULT now()
);

REVOKE UPDATE, DELETE ON TABLE health.ai_share_log FROM phi_app;
REVOKE UPDATE, DELETE ON TABLE health.ai_share_completion FROM phi_app;
REVOKE INSERT, DELETE ON TABLE health.sharing_state FROM phi_app;
REVOKE INSERT, UPDATE ON TABLE health.askme_ledger_staging FROM phi_app;
GRANT MAINTAIN ON TABLE health.askme_turn, health.askme_conversation TO phi_app;
