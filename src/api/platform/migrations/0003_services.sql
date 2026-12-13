-- 0003 services: heartbeats, service commands, secret status, set-up steps, update findings and
-- data-move steps (CONTAINER_PLATFORM.md 4.2, 4.3, 4.7, 5.2, 5.3, 9.2, 10.3). CONT-02.
--
-- Rights (4.3); the migrator (init) owns everything and writes the 'init' heartbeat.
--   service_heartbeat  every service role writes only its own row (row-level security); the
--                      dashboard reads all rows, the others their own.
--   service_command    the dashboard inserts (source 'web') and reads all; each service role
--                      reads, claims and decides the rows addressed to it; the health worker
--                      also asks the receiver or the dashboard to restart (source 'worker',
--                      after a token rotation or a restore, 3.1 and 7.3) and reads those rows.
--   secret_status      dashboard and health worker: read, insert, update. Names and dates only.
--   setup_step         dashboard: read, insert, update.
--   update_finding     research worker: read, insert, delete (the weekly check replaces the
--                      set as a whole); dashboard: read.
--   migration_step     health worker: read, insert, update; dashboard: read.
-- The receiver has rights on its heartbeat and its service commands only.
--
-- Service commands (design revision 3, review M6) expire 10 minutes after they are requested,
-- as job commands do: a service decides an expired command 'expired', and one requested before
-- its own instance started 'superseded' (no restart loops). It claims a restart and commits the
-- claim before it exits. At most 1 command per service per 60 seconds, whoever asks: the
-- dashboard routes enforce it and a BEFORE INSERT trigger repeats it (SQLSTATE 54000,
-- constraint service_command_rate_limit; routes answer 429).
--
-- Documents: service_heartbeat.counters and migration_step.counts pass ops.check_documents()
-- (0002) with the keys registered in ops.count_key for their service or store; integers only.
--
-- Retention: service_command 30 days, deleted by the migrator.

-- --------------------------------------------------------------------------- service_heartbeat

CREATE TABLE ops.service_heartbeat (
    service        text NOT NULL
                   CONSTRAINT service_heartbeat_pkey PRIMARY KEY
                   CONSTRAINT service_heartbeat_service_check CHECK (service IN (
                       'dashboard', 'receiver', 'research-worker', 'health-worker', 'init')),
    instance_id    uuid NOT NULL,
    started_at     timestamptz NOT NULL,
    heartbeat_at   timestamptz NOT NULL,
    image_revision text NOT NULL
                   CONSTRAINT service_heartbeat_image_revision_check
                   CHECK (image_revision ~ '^[0-9a-f]{7,40}$'),
    state          text NOT NULL
                   CONSTRAINT service_heartbeat_state_check
                   CHECK (state IN ('starting', 'ok', 'degraded')),
    reason_codes   text[] NOT NULL DEFAULT '{}'
                   CONSTRAINT service_heartbeat_reason_codes_check
                   CHECK (ops.all_match(reason_codes, '^[a-z0-9][a-z0-9_.:-]{0,63}$', 32)),
    -- Spool depth, queue length, disk figures ... (4.7, 4.8): registered keys, integers only;
    -- states and switches go in reason_codes or as 0 and 1.
    counters       jsonb NOT NULL DEFAULT '{}'
                   CONSTRAINT service_heartbeat_counters_check CHECK (ops.is_count_map(counters)),
    CONSTRAINT service_heartbeat_times_check CHECK (heartbeat_at >= started_at)
);
CREATE TRIGGER service_heartbeat_codes BEFORE INSERT OR UPDATE ON ops.service_heartbeat
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER service_heartbeat_documents BEFORE INSERT OR UPDATE ON ops.service_heartbeat
    FOR EACH ROW EXECUTE FUNCTION ops.check_documents();

ALTER TABLE ops.service_heartbeat ENABLE ROW LEVEL SECURITY;
CREATE POLICY service_heartbeat_dashboard_select ON ops.service_heartbeat
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY service_heartbeat_dashboard_insert ON ops.service_heartbeat
    FOR INSERT TO phi_ops_dashboard WITH CHECK (service = 'dashboard');
CREATE POLICY service_heartbeat_dashboard_update ON ops.service_heartbeat
    FOR UPDATE TO phi_ops_dashboard
    USING (service = 'dashboard') WITH CHECK (service = 'dashboard');
CREATE POLICY service_heartbeat_research_all ON ops.service_heartbeat
    FOR ALL TO phi_ops_research
    USING (service = 'research-worker') WITH CHECK (service = 'research-worker');
CREATE POLICY service_heartbeat_health_all ON ops.service_heartbeat
    FOR ALL TO phi_ops_health
    USING (service = 'health-worker') WITH CHECK (service = 'health-worker');
CREATE POLICY service_heartbeat_receiver_all ON ops.service_heartbeat
    FOR ALL TO phi_ops_receiver
    USING (service = 'receiver') WITH CHECK (service = 'receiver');

GRANT SELECT,
      INSERT (service, instance_id, started_at, heartbeat_at, image_revision, state,
              reason_codes, counters),
      UPDATE (instance_id, started_at, heartbeat_at, image_revision, state, reason_codes,
              counters)
    ON TABLE ops.service_heartbeat
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;

-- --------------------------------------------------------------------------- service_command

CREATE TABLE ops.service_command (
    id           bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT service_command_pkey PRIMARY KEY,
    service      text NOT NULL
                 CONSTRAINT service_command_service_check CHECK (service IN (
                     'dashboard', 'receiver', 'research-worker', 'health-worker')),
    action       text NOT NULL
                 CONSTRAINT service_command_action_check
                 CHECK (action IN ('restart', 'pause_uploads', 'resume_uploads')),
    source       text NOT NULL
                 CONSTRAINT service_command_source_check CHECK (source IN ('web', 'worker')),
    requested_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL DEFAULT now() + interval '10 minutes',
    claimed_at   timestamptz,
    claimed_by   uuid,
    outcome      text
                 CONSTRAINT service_command_outcome_check
                 CHECK (outcome IN ('accepted', 'rejected', 'expired', 'superseded')),
    outcome_code text
                 CONSTRAINT service_command_outcome_code_check
                 CHECK (outcome_code ~ '^[a-z0-9_]{1,40}$'),
    -- Only the receiver pauses and resumes uploads.
    CONSTRAINT service_command_action_service_check
        CHECK (action = 'restart' OR service = 'receiver'),
    CONSTRAINT service_command_claim_check CHECK ((claimed_at IS NULL) = (claimed_by IS NULL)),
    CONSTRAINT service_command_decided_check CHECK (outcome IS NULL OR claimed_at IS NOT NULL),
    CONSTRAINT service_command_outcome_shape_check CHECK (CASE
        WHEN outcome IS NULL THEN outcome_code IS NULL
        WHEN outcome = 'rejected' THEN outcome_code IS NOT NULL
        ELSE true END),
    CONSTRAINT service_command_expires_check
        CHECK (expires_at > requested_at AND expires_at <= requested_at + interval '1 day'),
    CONSTRAINT service_command_expiry_check CHECK (CASE outcome
        WHEN 'accepted' THEN claimed_at <= expires_at
        WHEN 'expired' THEN claimed_at > expires_at
        ELSE true END)
);
-- The claim loop (unclaimed rows of one service requested since its instance started) and the
-- rate limit (the newest row of one service).
CREATE INDEX service_command_recent_idx ON ops.service_command (service, requested_at);

-- At most 1 command per service in any 60 seconds, whoever asks. SECURITY DEFINER (owner
-- phi_ops_migrator, which bypasses row security) so the count sees every row of the service,
-- not only the rows the inserting role may read; the transaction lock per service serialises
-- concurrent inserts. It reads one count and never returns row data.
CREATE FUNCTION ops.service_command_rate_limit() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('phi.ops.service_command:' || NEW.service, 0));
    IF EXISTS (SELECT FROM ops.service_command AS c
               WHERE c.service = NEW.service AND c.requested_at > now() - interval '60 seconds')
    THEN
        RAISE EXCEPTION USING ERRCODE = 'program_limit_exceeded',
            MESSAGE = 'ops: too many commands for this service',
            CONSTRAINT = 'service_command_rate_limit', TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END
$$;

-- The request never changes, and a decided command is final.
CREATE FUNCTION ops.service_command_rules() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF (NEW.id, NEW.service, NEW.action, NEW.source, NEW.requested_at, NEW.expires_at)
       IS DISTINCT FROM
       (OLD.id, OLD.service, OLD.action, OLD.source, OLD.requested_at, OLD.expires_at)
    THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: a command request cannot change',
            CONSTRAINT = 'service_command_request_fixed', TABLE = TG_TABLE_NAME;
    END IF;
    IF OLD.outcome IS NOT NULL AND to_jsonb(NEW) <> to_jsonb(OLD) THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: a decided command cannot change',
            CONSTRAINT = 'service_command_decided_final', TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER service_command_codes BEFORE INSERT OR UPDATE ON ops.service_command
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER service_command_rules BEFORE UPDATE ON ops.service_command
    FOR EACH ROW EXECUTE FUNCTION ops.service_command_rules();
CREATE TRIGGER service_command_rate_limit BEFORE INSERT ON ops.service_command
    FOR EACH ROW EXECUTE FUNCTION ops.service_command_rate_limit();

ALTER TABLE ops.service_command ENABLE ROW LEVEL SECURITY;
CREATE POLICY service_command_dashboard_select ON ops.service_command
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY service_command_dashboard_insert ON ops.service_command
    FOR INSERT TO phi_ops_dashboard WITH CHECK (source = 'web');
CREATE POLICY service_command_dashboard_update ON ops.service_command
    FOR UPDATE TO phi_ops_dashboard
    USING (service = 'dashboard') WITH CHECK (service = 'dashboard');
CREATE POLICY service_command_research_select ON ops.service_command
    FOR SELECT TO phi_ops_research USING (service = 'research-worker');
CREATE POLICY service_command_research_update ON ops.service_command
    FOR UPDATE TO phi_ops_research
    USING (service = 'research-worker') WITH CHECK (service = 'research-worker');
CREATE POLICY service_command_health_select ON ops.service_command
    FOR SELECT TO phi_ops_health USING (service = 'health-worker' OR source = 'worker');
CREATE POLICY service_command_health_insert ON ops.service_command
    FOR INSERT TO phi_ops_health
    WITH CHECK (source = 'worker' AND action = 'restart'
                AND service IN ('receiver', 'dashboard'));
CREATE POLICY service_command_health_update ON ops.service_command
    FOR UPDATE TO phi_ops_health
    USING (service = 'health-worker') WITH CHECK (service = 'health-worker');
CREATE POLICY service_command_receiver_select ON ops.service_command
    FOR SELECT TO phi_ops_receiver USING (service = 'receiver');
CREATE POLICY service_command_receiver_update ON ops.service_command
    FOR UPDATE TO phi_ops_receiver USING (service = 'receiver') WITH CHECK (service = 'receiver');

GRANT SELECT, UPDATE (claimed_at, claimed_by, outcome, outcome_code)
    ON TABLE ops.service_command
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;
GRANT INSERT (service, action, source)
    ON TABLE ops.service_command TO phi_ops_dashboard, phi_ops_health;

-- --------------------------------------------------------------------------- secret_status

-- Names and dates only; never a value, prefix, suffix, length or hash (5.3).
CREATE TABLE ops.secret_status (
    name                text NOT NULL
                        CONSTRAINT secret_status_pkey PRIMARY KEY
                        CONSTRAINT secret_status_name_check CHECK (name ~ '^[a-z0-9-]{3,48}$'),
    set_at              timestamptz,
    verified_at         timestamptz,
    verify_code         text
                        CONSTRAINT secret_status_verify_code_check
                        CHECK (verify_code ~ '^[a-z0-9_]{1,40}$'),
    limit_remaining_usd numeric(10, 4),
    CONSTRAINT secret_status_verified_check CHECK (verified_at IS NULL OR set_at IS NOT NULL),
    CONSTRAINT secret_status_verify_shape_check
        CHECK (verify_code IS NULL OR verified_at IS NOT NULL)
);
CREATE TRIGGER secret_status_codes BEFORE INSERT OR UPDATE ON ops.secret_status
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT,
      INSERT (name, set_at, verified_at, verify_code, limit_remaining_usd),
      UPDATE (set_at, verified_at, verify_code, limit_remaining_usd)
    ON TABLE ops.secret_status TO phi_ops_dashboard, phi_ops_health;

-- --------------------------------------------------------------------------- setup_step

CREATE TABLE ops.setup_step (
    step  text NOT NULL
          CONSTRAINT setup_step_pkey PRIMARY KEY
          CONSTRAINT setup_step_step_check CHECK (step ~ '^[a-z][a-z0-9_]{1,39}$'),
    state text NOT NULL
          CONSTRAINT setup_step_state_check CHECK (state IN ('todo', 'done', 'skipped', 'failed')),
    at    timestamptz,
    code  text CONSTRAINT setup_step_code_check CHECK (code ~ '^[a-z0-9_]{1,40}$'),
    CONSTRAINT setup_step_at_check CHECK (state = 'todo' OR at IS NOT NULL)
);
CREATE TRIGGER setup_step_codes BEFORE INSERT OR UPDATE ON ops.setup_step
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT, INSERT (step, state, at, code), UPDATE (state, at, code)
    ON TABLE ops.setup_step TO phi_ops_dashboard;

-- --------------------------------------------------------------------------- update_finding

-- Section 10.3; replaced as a whole by each platform.update_check run (research worker).
CREATE TABLE ops.update_finding (
    -- e.g. base:python, pypi:cryptography, debian:tesseract-ocr, qdrant
    component    text NOT NULL
                 CONSTRAINT update_finding_component_check
                 CHECK (component ~ '^[a-z0-9][a-z0-9_.:+/-]{0,95}$'),
    kind         text NOT NULL
                 CONSTRAINT update_finding_kind_check
                 CHECK (kind IN ('digest', 'advisory', 'release')),
    current      text NOT NULL
                 CONSTRAINT update_finding_current_check
                 CHECK (current ~ '^[A-Za-z0-9_.:+~-]{1,80}$'),
    available    text
                 CONSTRAINT update_finding_available_check
                 CHECK (available ~ '^[A-Za-z0-9_.:+~-]{1,80}$'),
    -- OSV, CVE, GHSA, DSA ...
    advisory_ids text[] NOT NULL DEFAULT '{}'
                 CONSTRAINT update_finding_advisory_ids_check
                 CHECK (ops.all_match(advisory_ids, '^[A-Z]+-[A-Za-z0-9-]{3,40}$', 64)),
    severity     text
                 CONSTRAINT update_finding_severity_check
                 CHECK (severity IN ('critical', 'high', 'medium', 'low', 'unknown')),
    checked_at   timestamptz NOT NULL,
    CONSTRAINT update_finding_pkey PRIMARY KEY (component, kind),
    -- An advisory names its IDs and severity; a digest or release names what is available.
    CONSTRAINT update_finding_shape_check CHECK (CASE kind
        WHEN 'advisory' THEN cardinality(advisory_ids) >= 1 AND severity IS NOT NULL
        ELSE available IS NOT NULL AND cardinality(advisory_ids) = 0 AND severity IS NULL
        END)
);
CREATE TRIGGER update_finding_codes BEFORE INSERT OR UPDATE ON ops.update_finding
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT ON TABLE ops.update_finding TO phi_ops_dashboard, phi_ops_research;
GRANT INSERT, DELETE ON TABLE ops.update_finding TO phi_ops_research;

-- --------------------------------------------------------------------------- migration_step

-- Section 9.2; one row per legacy store and phase, counts and match totals only (9.3).
CREATE TABLE ops.migration_step (
    -- The six legacy stores (9.1: records.sqlite3 is 'apple') and the imported secrets.
    store          text NOT NULL
                   CONSTRAINT migration_step_store_check CHECK (store IN (
                       'apple', 'clinical', 'profile', 'medicines', 'journal', 'planning',
                       'secrets')),
    -- Phases A to F of 9.2.
    phase          text NOT NULL
                   CONSTRAINT migration_step_phase_check
                   CHECK (phase IN ('a', 'b', 'c', 'd', 'e', 'f')),
    state          text NOT NULL
                   CONSTRAINT migration_step_state_check
                   CHECK (state IN ('pending', 'running', 'done', 'failed', 'skipped')),
    counts         jsonb NOT NULL DEFAULT '{}'
                   CONSTRAINT migration_step_counts_check CHECK (ops.is_count_map(counts)),
    digest_matches integer,
    digest_total   integer,
    at             timestamptz NOT NULL,
    CONSTRAINT migration_step_pkey PRIMARY KEY (store, phase),
    CONSTRAINT migration_step_digests_check CHECK (
        (digest_matches IS NULL) = (digest_total IS NULL)
        AND (digest_total IS NULL OR digest_matches BETWEEN 0 AND digest_total))
);
CREATE TRIGGER migration_step_codes BEFORE INSERT OR UPDATE ON ops.migration_step
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER migration_step_documents BEFORE INSERT OR UPDATE ON ops.migration_step
    FOR EACH ROW EXECUTE FUNCTION ops.check_documents();
GRANT SELECT ON TABLE ops.migration_step TO phi_ops_dashboard, phi_ops_health;
GRANT INSERT (store, phase, state, counts, digest_matches, digest_total, at),
      UPDATE (state, counts, digest_matches, digest_total, at)
    ON TABLE ops.migration_step TO phi_ops_health;
