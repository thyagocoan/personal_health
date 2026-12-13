-- 0004 one-shot acknowledgements (CONTAINER_PLATFORM.md revision 4: 2.5, 6, 7.3, 7.4; security
-- re-check M-2 and M-3). CONT-02.
--
-- The handoff and keyin volumes carry one-shot files (<file-id>.once). The writer owns the file;
-- the reader has group read only, so it cannot delete or replace it. The reader records that it
-- consumed (or refused) a file here, and the writer polls for the row and deletes the file.
-- No key material is in the row: the channel, the file ID (the 32 hex characters of the name),
-- a code and the time.
--
--   channel          writer         reader (inserts the acknowledgement)
--   handoff_reveal   health worker  dashboard
--   keyin_confirm    dashboard      health worker
--   keyin_rotate     dashboard      health worker
--   keyin_restore    dashboard      health worker
--
-- Rights: each reader inserts only its own channels and cannot read them back; each writer reads
-- only the channels it writes. Nobody but the migrator updates or deletes a row, and the time is
-- the database's (no role may supply it).
--
-- Once only: the primary key (channel, file_id) makes a second acknowledgement of the same file
-- fail with a unique violation. A reader inserts and commits its row before it acts on the
-- content (for handoff_reveal, before it returns the key), and treats a unique violation as
-- "already consumed": refuse, do not act.
--
-- Retention: 30 days, deleted by the migrator.

CREATE TABLE ops.oneshot_ack (
    channel text NOT NULL
            CONSTRAINT oneshot_ack_channel_check CHECK (channel IN (
                'handoff_reveal', 'keyin_confirm', 'keyin_rotate', 'keyin_restore')),
    file_id text NOT NULL
            CONSTRAINT oneshot_ack_file_id_check CHECK (file_id ~ '^[0-9a-f]{32}$'),
    code    text NOT NULL
            CONSTRAINT oneshot_ack_code_check CHECK (code IN (
                'consumed', 'refused_type', 'refused_owner', 'refused_size', 'refused_link')),
    at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT oneshot_ack_pkey PRIMARY KEY (channel, file_id)
);
CREATE TRIGGER oneshot_ack_codes BEFORE INSERT OR UPDATE ON ops.oneshot_ack
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();

ALTER TABLE ops.oneshot_ack ENABLE ROW LEVEL SECURITY;
CREATE POLICY oneshot_ack_dashboard_insert ON ops.oneshot_ack
    FOR INSERT TO phi_ops_dashboard WITH CHECK (channel = 'handoff_reveal');
CREATE POLICY oneshot_ack_dashboard_select ON ops.oneshot_ack
    FOR SELECT TO phi_ops_dashboard
    USING (channel IN ('keyin_confirm', 'keyin_rotate', 'keyin_restore'));
CREATE POLICY oneshot_ack_health_insert ON ops.oneshot_ack
    FOR INSERT TO phi_ops_health
    WITH CHECK (channel IN ('keyin_confirm', 'keyin_rotate', 'keyin_restore'));
CREATE POLICY oneshot_ack_health_select ON ops.oneshot_ack
    FOR SELECT TO phi_ops_health USING (channel = 'handoff_reveal');

GRANT SELECT, INSERT (channel, file_id, code)
    ON TABLE ops.oneshot_ack TO phi_ops_dashboard, phi_ops_health;
