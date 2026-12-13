-- 0002 jobs: the job catalogue, schedules, commands, runs and log lines (CONTAINER_PLATFORM.md
-- 4.2 to 4.6), with row-level security per worker (4.3). CONT-02.
--
-- Rights (4.3). The migrator owns everything and bypasses row security (init upserts the
-- catalogue, inserts default schedules and its own commands, and prunes old rows).
--   phi_ops_dashboard  SELECT all; INSERT job_command (source 'web', web_allowed kinds only);
--                      UPDATE job_schedule.
--   phi_ops_research   rows of kinds whose worker is 'research': SELECT, claim and decide
--                      job_command, INSERT job_command with source 'worker' or 'exec',
--                      SELECT/INSERT/UPDATE job_run, SELECT/INSERT job_log, SELECT job_schedule
--                      and UPDATE its paused flag (a claimed pause or resume command).
--   phi_ops_health     the same for worker 'health'.
--   phi_ops_receiver   nothing here.
-- job_kind and count_key are readable by the dashboard and both workers (names and limits
-- only); count_key also by the receiver.
--
-- The worker of each command and run is stored on the row and tied to the catalogue by a
-- composite foreign key, so the row policies compare a column instead of joining per row, and
-- a kind cannot move to the other worker while it has commands or runs.
--
-- Commands (design revision 3, review M6). A kind is commanded from the web only when its
-- catalogue row says web_allowed (row policy and trigger); migration.* kinds never are, and
-- take commands from source 'exec' only (`python -m api.platform.cli` through `docker compose
-- exec health-worker`). A command expires 10 minutes after it is requested: a worker decides
-- it 'expired' (claimed after expires_at; never 'accepted') or, when it was requested before
-- the worker instance started, 'superseded'. A worker claims with claimed_at = now() and
-- commits the claim before it acts or exits. Workers re-validate params against the in-code
-- JobSpec.params_schema; the database copy is a second line, not the authority.
--
-- Documents (revision 3): ops.check_documents() checks job_command.params, job_run.progress,
-- job_log.counts (here) and service_heartbeat.counters, migration_step.counts (0003): keys only
-- from the kind's params_schema or counter_keys, or from ops.count_key for a service or store;
-- integers in [0, 2^53) only, apart from progress.phase and enum parameters, which are codes;
-- depth 2, 64 keys and 4 KiB at most. Raises check_violation, constraint <table>_<column>_allowed.
--
-- Retention (4.2): job_command and job_log 30 days, job_run 2 years; the migrator deletes.
-- Deleting a command sets job_run.command_id to NULL (indexed, so the check is not a scan).

-- --------------------------------------------------------------------------- validators

-- A run's parameter allowlist (4.2): {<name>: {"type": "int", "min": n, "max": m}} or
-- {<name>: {"type": "enum", "values": [<code>, ...]}}; at most 16 names, 1 to 32 distinct
-- values per enum.
CREATE FUNCTION ops.is_params_schema(doc jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(doc) IS DISTINCT FROM 'object' THEN false
        ELSE (SELECT count(*) <= 16 AND coalesce(bool_and(
            name ~ '^[a-z][a-z0-9_]{0,39}$'
            AND CASE
                WHEN jsonb_typeof(spec) <> 'object' THEN false
                WHEN spec ->> 'type' = 'int' THEN
                    (SELECT array_agg(k ORDER BY k COLLATE "C") FROM jsonb_object_keys(spec) AS k)
                        = ARRAY['max', 'min', 'type']
                    AND CASE WHEN ops.is_count(spec -> 'min') AND ops.is_count(spec -> 'max')
                             THEN (spec ->> 'min')::numeric <= (spec ->> 'max')::numeric
                             ELSE false END
                WHEN spec ->> 'type' = 'enum' THEN
                    (SELECT array_agg(k ORDER BY k COLLATE "C") FROM jsonb_object_keys(spec) AS k)
                        = ARRAY['type', 'values']
                    AND CASE WHEN jsonb_typeof(spec -> 'values') = 'array' THEN
                            jsonb_array_length(spec -> 'values') BETWEEN 1 AND 32
                            AND NOT EXISTS (
                                SELECT FROM jsonb_array_elements(spec -> 'values') AS v(item)
                                WHERE jsonb_typeof(item) <> 'string'
                                   OR (item #>> '{}') !~ '^[a-z0-9][a-z0-9_.:-]{0,63}$')
                            AND (SELECT count(DISTINCT item) = count(*)
                                 FROM jsonb_array_elements(spec -> 'values') AS v(item))
                         ELSE false END
                ELSE false
            END), true)
            FROM jsonb_each(doc) AS e(name, spec))
    END
$$;

-- Parameters of a command against its kind's allowlist: every name known, ints in range, enum
-- values listed. Names left out take the job's defaults.
CREATE FUNCTION ops.params_match(params jsonb, allowlist jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN jsonb_typeof(params) IS DISTINCT FROM 'object'
          OR jsonb_typeof(allowlist) IS DISTINCT FROM 'object' THEN false
        ELSE NOT EXISTS (
            SELECT FROM jsonb_each(params) AS p(name, value)
            WHERE NOT coalesce(CASE allowlist -> name ->> 'type'
                WHEN 'int' THEN CASE WHEN ops.is_count(value) THEN
                    value::numeric BETWEEN (allowlist -> name ->> 'min')::numeric
                                       AND (allowlist -> name ->> 'max')::numeric
                    ELSE false END
                WHEN 'enum' THEN jsonb_typeof(value) = 'string'
                    AND (allowlist -> name -> 'values') @> jsonb_build_array(value)
                ELSE false
            END, false))
    END
$$;

-- A run's progress (4.6): {"phase": <code>, "step": n, "steps": m, "counts": {<key>: n}}, every
-- part optional, step <= steps. The counts' keys are checked against the kind's counter_keys
-- by ops.check_documents().
CREATE FUNCTION ops.is_progress(doc jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(doc) IS DISTINCT FROM 'object' THEN false
        ELSE NOT EXISTS (SELECT FROM jsonb_object_keys(doc) AS k(key)
                         WHERE key NOT IN ('phase', 'step', 'steps', 'counts'))
            AND (NOT doc ? 'phase' OR (jsonb_typeof(doc -> 'phase') = 'string'
                                      AND (doc ->> 'phase') ~ '^[a-z][a-z0-9_.]{0,63}$'))
            AND (NOT doc ? 'step' OR ops.is_count(doc -> 'step'))
            AND (NOT doc ? 'steps' OR ops.is_count(doc -> 'steps'))
            AND (NOT doc ? 'counts' OR ops.is_count_map(doc -> 'counts'))
            AND CASE WHEN ops.is_count(doc -> 'step') AND ops.is_count(doc -> 'steps')
                     THEN (doc ->> 'step')::numeric <= (doc ->> 'steps')::numeric
                     ELSE true END
    END
$$;

GRANT EXECUTE ON FUNCTION
    ops.is_params_schema(jsonb), ops.params_match(jsonb, jsonb), ops.is_progress(jsonb)
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health;

-- --------------------------------------------------------------------------- job_kind

-- Upserted from the code registry by init on every start (5.1 step 7).
CREATE TABLE ops.job_kind (
    kind            text NOT NULL
                    CONSTRAINT job_kind_pkey PRIMARY KEY
                    CONSTRAINT job_kind_kind_check
                    CHECK (kind ~ '^[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,39}$'),
    worker          text NOT NULL
                    CONSTRAINT job_kind_worker_check CHECK (worker IN ('research', 'health')),
    schedulable     boolean NOT NULL,
    max_minutes     integer NOT NULL
                    CONSTRAINT job_kind_max_minutes_check CHECK (max_minutes BETWEEN 1 AND 1440),
    params_schema   jsonb NOT NULL DEFAULT '{}'
                    CONSTRAINT job_kind_params_schema_check
                    CHECK (ops.is_params_schema(params_schema)),
    -- Kinds in one group never run at the same time (4.4), e.g. 'research.index', 'storage'.
    exclusive_group text NOT NULL
                    CONSTRAINT job_kind_exclusive_group_check
                    CHECK (exclusive_group ~ '^[a-z][a-z0-9_]{0,23}(\.[a-z][a-z0-9_]{0,39})?$'),
    -- Keys a run may count, in progress.counts (4.6) and job_log.counts.
    counter_keys    text[] NOT NULL DEFAULT '{}'
                    CONSTRAINT job_kind_counter_keys_check
                    CHECK (ops.all_match(counter_keys, '^[a-z][a-z0-9_]{0,63}$', 64)),
    -- May the dashboard command this kind (source 'web')? Off unless the registry says so.
    web_allowed     boolean NOT NULL DEFAULT false,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT job_kind_worker_key UNIQUE (kind, worker),
    -- The data move (section 9) is driven by the lead from the container, never from the web.
    CONSTRAINT job_kind_web_allowed_check
        CHECK (NOT (web_allowed AND left(kind, 10) = 'migration.'))
);
CREATE TRIGGER job_kind_codes BEFORE INSERT OR UPDATE ON ops.job_kind
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT ON TABLE ops.job_kind TO phi_ops_dashboard, phi_ops_research, phi_ops_health;

-- --------------------------------------------------------------------------- count_key

-- Counter allowlist per service ('counters:<service>', service_heartbeat.counters) and per
-- legacy store ('migration:<store>', migration_step.counts). Upserted by init from the code
-- registry, as job_kind is.
CREATE TABLE ops.count_key (
    scope text NOT NULL
          CONSTRAINT count_key_scope_check CHECK (scope IN (
              'counters:dashboard', 'counters:receiver', 'counters:research-worker',
              'counters:health-worker', 'counters:init',
              'migration:apple', 'migration:clinical', 'migration:profile',
              'migration:medicines', 'migration:journal', 'migration:planning',
              'migration:secrets')),
    key   text NOT NULL
          CONSTRAINT count_key_key_check CHECK (key ~ '^[a-z][a-z0-9_]{0,63}$'),
    CONSTRAINT count_key_pkey PRIMARY KEY (scope, key)
);
CREATE TRIGGER count_key_codes BEFORE INSERT OR UPDATE ON ops.count_key
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT ON TABLE ops.count_key
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;

-- --------------------------------------------------------------------------- documents trigger

-- One function for the five data documents (revision 3). Reads the allowlists as the invoking
-- role (each writer can read job_kind or count_key); runs after ops.enforce_codes (trigger
-- names sort *_codes, *_documents, *_rules).
CREATE FUNCTION ops.check_documents() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    col text;
    doc jsonb;
    allowed text[];
    found_scope boolean := true;
    ok boolean;
BEGIN
    CASE TG_TABLE_NAME
    WHEN 'job_command' THEN
        col := 'params';
        doc := NEW.params;
        SELECT ops.params_match(doc, k.params_schema) INTO ok
        FROM ops.job_kind AS k WHERE k.kind = NEW.kind;
        found_scope := FOUND;  -- an unknown kind is left to the foreign key
    WHEN 'job_run' THEN
        col := 'progress';
        doc := NEW.progress;
        SELECT k.counter_keys INTO allowed FROM ops.job_kind AS k WHERE k.kind = NEW.kind;
        found_scope := FOUND;
        ok := jsonb_typeof(doc -> 'counts') IS DISTINCT FROM 'object'
              OR NOT EXISTS (SELECT FROM jsonb_object_keys(doc -> 'counts') AS c(key)
                             WHERE key <> ALL (allowed));
    WHEN 'job_log' THEN
        col := 'counts';
        doc := NEW.counts;
        SELECT k.counter_keys INTO allowed
        FROM ops.job_run AS r JOIN ops.job_kind AS k ON k.kind = r.kind WHERE r.id = NEW.run_id;
        found_scope := FOUND;  -- an unknown or unreadable run is left to the key and row policy
        ok := jsonb_typeof(doc) IS DISTINCT FROM 'object'
              OR NOT EXISTS (SELECT FROM jsonb_object_keys(doc) AS c(key)
                             WHERE key <> ALL (allowed));
    WHEN 'service_heartbeat' THEN
        col := 'counters';
        doc := NEW.counters;
        allowed := ARRAY(SELECT c.key FROM ops.count_key AS c
                         WHERE c.scope = 'counters:' || NEW.service);
        ok := jsonb_typeof(doc) IS DISTINCT FROM 'object'
              OR NOT EXISTS (SELECT FROM jsonb_object_keys(doc) AS d(key)
                             WHERE key <> ALL (allowed));
    WHEN 'migration_step' THEN
        col := 'counts';
        doc := NEW.counts;
        allowed := ARRAY(SELECT c.key FROM ops.count_key AS c
                         WHERE c.scope = 'migration:' || NEW.store);
        ok := jsonb_typeof(doc) IS DISTINCT FROM 'object'
              OR NOT EXISTS (SELECT FROM jsonb_object_keys(doc) AS d(key)
                             WHERE key <> ALL (allowed));
    END CASE;
    IF found_scope AND (
        NOT coalesce(ok, false)
        OR pg_column_size(doc) > 4096
        OR jsonb_path_exists(doc, 'strict $.**{3 to last}')
        OR (SELECT coalesce(sum(CASE WHEN jsonb_typeof(item) = 'object'
                                     THEN (SELECT count(*) FROM jsonb_object_keys(item))
                                     ELSE 0 END), 0)
            FROM jsonb_path_query(doc, 'strict $.**') AS t(item)) > 64)
    THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: a document key or value is not allowed',
            CONSTRAINT = TG_TABLE_NAME || '_' || col || '_allowed',
            SCHEMA = TG_TABLE_SCHEMA, TABLE = TG_TABLE_NAME, COLUMN = col;
    END IF;
    RETURN NEW;
END
$$;

-- --------------------------------------------------------------------------- job_schedule

-- Weekday bit n (0..6) is ISO day n + 1 (bit 0 Monday, bit 6 Sunday); 127 is every day. Month
-- bit n (0..11) is month n + 1; 4095 is every month. first_week_only limits slots to days 1 to
-- 7 of the month, so "quarterly, first Sunday" is weekdays 64, months 585, first_week_only.
CREATE TABLE ops.job_schedule (
    kind            text NOT NULL
                    CONSTRAINT job_schedule_pkey PRIMARY KEY
                    CONSTRAINT job_schedule_kind_fkey REFERENCES ops.job_kind (kind),
    enabled         boolean NOT NULL,
    local_time      time NOT NULL
                    CONSTRAINT job_schedule_local_time_check
                    CHECK (extract(second FROM local_time) = 0),
    weekdays        smallint NOT NULL DEFAULT 127
                    CONSTRAINT job_schedule_weekdays_check CHECK (weekdays BETWEEN 1 AND 127),
    months          smallint NOT NULL DEFAULT 4095
                    CONSTRAINT job_schedule_months_check CHECK (months BETWEEN 1 AND 4095),
    first_week_only boolean NOT NULL DEFAULT false,
    catch_up_hours  smallint NOT NULL DEFAULT 20
                    CONSTRAINT job_schedule_catch_up_hours_check
                    CHECK (catch_up_hours BETWEEN 0 AND 168),
    paused          boolean NOT NULL DEFAULT false,
    revision        integer NOT NULL DEFAULT 1
                    CONSTRAINT job_schedule_revision_check CHECK (revision >= 1),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER job_schedule_codes BEFORE INSERT OR UPDATE ON ops.job_schedule
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();

ALTER TABLE ops.job_schedule ENABLE ROW LEVEL SECURITY;
CREATE POLICY job_schedule_dashboard_select ON ops.job_schedule
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY job_schedule_dashboard_update ON ops.job_schedule
    FOR UPDATE TO phi_ops_dashboard USING (true) WITH CHECK (true);
CREATE POLICY job_schedule_research_select ON ops.job_schedule
    FOR SELECT TO phi_ops_research
    USING (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'research'));
CREATE POLICY job_schedule_research_update ON ops.job_schedule
    FOR UPDATE TO phi_ops_research
    USING (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'research'))
    WITH CHECK (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'research'));
CREATE POLICY job_schedule_health_select ON ops.job_schedule
    FOR SELECT TO phi_ops_health
    USING (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'health'));
CREATE POLICY job_schedule_health_update ON ops.job_schedule
    FOR UPDATE TO phi_ops_health
    USING (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'health'))
    WITH CHECK (kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.worker = 'health'));

GRANT SELECT ON TABLE ops.job_schedule TO phi_ops_dashboard, phi_ops_research, phi_ops_health;
GRANT UPDATE (enabled, local_time, weekdays, months, first_week_only, catch_up_hours, paused,
              revision, updated_at)
    ON TABLE ops.job_schedule TO phi_ops_dashboard;
GRANT UPDATE (paused, revision, updated_at)
    ON TABLE ops.job_schedule TO phi_ops_research, phi_ops_health;

-- --------------------------------------------------------------------------- job_command

CREATE TABLE ops.job_command (
    id           bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT job_command_pkey PRIMARY KEY,
    kind         text NOT NULL,
    worker       text NOT NULL
                 CONSTRAINT job_command_worker_check CHECK (worker IN ('research', 'health')),
    action       text NOT NULL
                 CONSTRAINT job_command_action_check
                 CHECK (action IN ('run_now', 'pause', 'resume', 'cancel')),
    params       jsonb NOT NULL DEFAULT '{}'
                 CONSTRAINT job_command_params_check CHECK (jsonb_typeof(params) = 'object'),
    requested_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL DEFAULT now() + interval '10 minutes',
    source       text NOT NULL
                 CONSTRAINT job_command_source_check
                 CHECK (source IN ('web', 'init', 'worker', 'exec')),
    claimed_at   timestamptz,
    claimed_by   uuid,
    outcome      text
                 CONSTRAINT job_command_outcome_check
                 CHECK (outcome IN ('accepted', 'rejected', 'expired', 'superseded')),
    outcome_code text
                 CONSTRAINT job_command_outcome_code_check CHECK (outcome_code ~ '^[a-z0-9_]{1,40}$'),
    CONSTRAINT job_command_kind_worker_fkey FOREIGN KEY (kind, worker)
        REFERENCES ops.job_kind (kind, worker),
    -- Only run_now takes parameters.
    CONSTRAINT job_command_params_action_check CHECK (action = 'run_now' OR params = '{}'),
    CONSTRAINT job_command_claim_check CHECK ((claimed_at IS NULL) = (claimed_by IS NULL)),
    CONSTRAINT job_command_decided_check CHECK (outcome IS NULL OR claimed_at IS NOT NULL),
    -- A rejection carries its code ('busy', ...); an undecided command carries none.
    CONSTRAINT job_command_outcome_shape_check CHECK (CASE
        WHEN outcome IS NULL THEN outcome_code IS NULL
        WHEN outcome = 'rejected' THEN outcome_code IS NOT NULL
        ELSE true END),
    CONSTRAINT job_command_expires_check
        CHECK (expires_at > requested_at AND expires_at <= requested_at + interval '1 day'),
    -- An expired command is never accepted, and 'expired' means claimed after expires_at.
    CONSTRAINT job_command_expiry_check CHECK (CASE outcome
        WHEN 'accepted' THEN claimed_at <= expires_at
        WHEN 'expired' THEN claimed_at > expires_at
        ELSE true END)
);
-- The claim loop (4.5), every 2 s with SKIP LOCKED: unclaimed commands of a worker requested
-- since its instance started, oldest first.
CREATE INDEX job_command_queue_idx ON ops.job_command (worker, requested_at, id)
    WHERE claimed_at IS NULL;

-- Insert: the web only for web_allowed kinds (also a row policy for the dashboard); migration.*
-- from 'exec' only; pause and resume need a schedulable kind. Parameters: ops.check_documents.
-- Update: the request never changes, and a decided command is final.
CREATE FUNCTION ops.job_command_rules() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    spec record;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (NEW.id, NEW.kind, NEW.worker, NEW.action, NEW.params, NEW.requested_at,
            NEW.expires_at, NEW.source)
           IS DISTINCT FROM
           (OLD.id, OLD.kind, OLD.worker, OLD.action, OLD.params, OLD.requested_at,
            OLD.expires_at, OLD.source)
        THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a command request cannot change',
                CONSTRAINT = 'job_command_request_fixed', TABLE = TG_TABLE_NAME;
        END IF;
        IF OLD.outcome IS NOT NULL AND to_jsonb(NEW) <> to_jsonb(OLD) THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a decided command cannot change',
                CONSTRAINT = 'job_command_decided_final', TABLE = TG_TABLE_NAME;
        END IF;
        RETURN NEW;
    END IF;
    SELECT k.schedulable, k.web_allowed INTO spec
    FROM ops.job_kind AS k WHERE k.kind = NEW.kind;
    IF NOT FOUND THEN
        RETURN NEW;  -- the foreign key refuses it
    END IF;
    IF NEW.source = 'web' AND NOT spec.web_allowed THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: this kind cannot be commanded from the web',
            CONSTRAINT = 'job_command_web_allowed', TABLE = TG_TABLE_NAME, COLUMN = 'source';
    END IF;
    IF left(NEW.kind, 10) = 'migration.' AND NEW.source <> 'exec' THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: this kind takes commands from the container only',
            CONSTRAINT = 'job_command_exec_only', TABLE = TG_TABLE_NAME, COLUMN = 'source';
    END IF;
    IF NEW.action IN ('pause', 'resume') AND NOT spec.schedulable THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'ops: this kind has no schedule',
            CONSTRAINT = 'job_command_schedulable', TABLE = TG_TABLE_NAME, COLUMN = 'action';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER job_command_codes BEFORE INSERT OR UPDATE ON ops.job_command
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER job_command_documents BEFORE INSERT OR UPDATE ON ops.job_command
    FOR EACH ROW EXECUTE FUNCTION ops.check_documents();
CREATE TRIGGER job_command_rules BEFORE INSERT OR UPDATE ON ops.job_command
    FOR EACH ROW EXECUTE FUNCTION ops.job_command_rules();

ALTER TABLE ops.job_command ENABLE ROW LEVEL SECURITY;
CREATE POLICY job_command_dashboard_select ON ops.job_command
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY job_command_dashboard_insert ON ops.job_command
    FOR INSERT TO phi_ops_dashboard
    WITH CHECK (source = 'web'
                AND kind IN (SELECT k.kind FROM ops.job_kind AS k WHERE k.web_allowed));
CREATE POLICY job_command_research_select ON ops.job_command
    FOR SELECT TO phi_ops_research USING (worker = 'research');
CREATE POLICY job_command_research_insert ON ops.job_command
    FOR INSERT TO phi_ops_research
    WITH CHECK (worker = 'research' AND source IN ('worker', 'exec'));
CREATE POLICY job_command_research_update ON ops.job_command
    FOR UPDATE TO phi_ops_research USING (worker = 'research') WITH CHECK (worker = 'research');
CREATE POLICY job_command_health_select ON ops.job_command
    FOR SELECT TO phi_ops_health USING (worker = 'health');
CREATE POLICY job_command_health_insert ON ops.job_command
    FOR INSERT TO phi_ops_health
    WITH CHECK (worker = 'health' AND source IN ('worker', 'exec'));
CREATE POLICY job_command_health_update ON ops.job_command
    FOR UPDATE TO phi_ops_health USING (worker = 'health') WITH CHECK (worker = 'health');

GRANT SELECT, INSERT (kind, worker, action, params, source)
    ON TABLE ops.job_command TO phi_ops_dashboard, phi_ops_research, phi_ops_health;
GRANT UPDATE (claimed_at, claimed_by, outcome, outcome_code)
    ON TABLE ops.job_command TO phi_ops_research, phi_ops_health;

-- --------------------------------------------------------------------------- job_run

CREATE TABLE ops.job_run (
    id              bigint GENERATED ALWAYS AS IDENTITY CONSTRAINT job_run_pkey PRIMARY KEY,
    kind            text NOT NULL,
    worker          text NOT NULL
                    CONSTRAINT job_run_worker_check CHECK (worker IN ('research', 'health')),
    trigger         text NOT NULL
                    CONSTRAINT job_run_trigger_check
                    CHECK (trigger IN ('schedule', 'catch_up', 'retry', 'run_now', 'init')),
    command_id      bigint
                    CONSTRAINT job_run_command_fkey
                    REFERENCES ops.job_command (id) ON DELETE SET NULL,
    scheduled_for   timestamptz,
    state           text NOT NULL
                    CONSTRAINT job_run_state_check CHECK (state IN (
                        'starting', 'running', 'cancelling', 'succeeded', 'partial', 'cancelled',
                        'failed_config', 'unavailable', 'skipped_locked', 'failed_internal',
                        'interrupted')),
    started_at      timestamptz NOT NULL,
    heartbeat_at    timestamptz NOT NULL,
    finished_at     timestamptz,
    exit_code       smallint,
    error_codes     text[] NOT NULL DEFAULT '{}'
                    CONSTRAINT job_run_error_codes_check
                    CHECK (ops.all_match(error_codes, '^[a-z0-9][a-z0-9_.:-]{0,63}$', 32)),
    progress        jsonb NOT NULL DEFAULT '{}'
                    CONSTRAINT job_run_progress_check CHECK (ops.is_progress(progress)),
    worker_instance uuid NOT NULL,
    image_revision  text NOT NULL
                    CONSTRAINT job_run_image_revision_check
                    CHECK (image_revision ~ '^[0-9a-f]{7,40}$'),
    CONSTRAINT job_run_kind_worker_fkey FOREIGN KEY (kind, worker)
        REFERENCES ops.job_kind (kind, worker),
    -- Active states have no finish time; finished states have one.
    CONSTRAINT job_run_finished_check
        CHECK ((state IN ('starting', 'running', 'cancelling')) = (finished_at IS NULL)),
    CONSTRAINT job_run_times_check
        CHECK (heartbeat_at >= started_at AND (finished_at IS NULL OR finished_at >= started_at)),
    -- Scheduled, catch-up and retry runs name their slot; the others have none.
    CONSTRAINT job_run_slot_check
        CHECK ((trigger IN ('schedule', 'catch_up', 'retry')) = (scheduled_for IS NOT NULL)),
    CONSTRAINT job_run_exit_code_check
        CHECK (exit_code IS NULL OR (finished_at IS NOT NULL AND exit_code BETWEEN -128 AND 255)),
    CONSTRAINT job_run_command_check CHECK (command_id IS NULL OR trigger IN ('run_now', 'init'))
);
-- A slot runs once (4.4, also on a DST day whose slot occurs twice); retries are separate.
CREATE UNIQUE INDEX job_run_slot_once ON ops.job_run (kind, scheduled_for)
    WHERE trigger IN ('schedule', 'catch_up');
-- Runs of a kind, newest first (GET jobs/{kind}/runs; last run per kind; catch-up check).
CREATE INDEX job_run_kind_started_idx ON ops.job_run (kind, started_at, id);
-- Active runs of a worker by heartbeat (stale-run recovery at worker start, 4.5).
CREATE INDEX job_run_active_idx ON ops.job_run (worker, heartbeat_at) WHERE finished_at IS NULL;
-- The foreign key from job_command retention (ON DELETE SET NULL).
CREATE INDEX job_run_command_idx ON ops.job_run (command_id) WHERE command_id IS NOT NULL;

-- Update: identity columns never change, states only move forward (starting, running, cancelling, finished), a finished run is final
-- apart from command_id going to NULL when its command is pruned.
CREATE FUNCTION ops.job_run_rules() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.command_id IS DISTINCT FROM OLD.command_id AND NEW.command_id IS NOT NULL THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a run keeps its command',
                CONSTRAINT = 'job_run_command_fixed', TABLE = TG_TABLE_NAME;
        END IF;
        IF (to_jsonb(NEW) - 'command_id') = (to_jsonb(OLD) - 'command_id') THEN
            RETURN NEW;
        END IF;
        IF OLD.finished_at IS NOT NULL THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a finished run is final',
                CONSTRAINT = 'job_run_finished_final', TABLE = TG_TABLE_NAME;
        END IF;
        IF (NEW.id, NEW.kind, NEW.worker, NEW.trigger, NEW.scheduled_for, NEW.started_at,
            NEW.worker_instance, NEW.image_revision)
           IS DISTINCT FROM
           (OLD.id, OLD.kind, OLD.worker, OLD.trigger, OLD.scheduled_for, OLD.started_at,
            OLD.worker_instance, OLD.image_revision)
        THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a run keeps its identity',
                CONSTRAINT = 'job_run_identity_fixed', TABLE = TG_TABLE_NAME;
        END IF;
        IF (CASE NEW.state WHEN 'starting' THEN 0 WHEN 'running' THEN 1
                           WHEN 'cancelling' THEN 2 ELSE 3 END)
           < (CASE OLD.state WHEN 'starting' THEN 0 WHEN 'running' THEN 1
                             WHEN 'cancelling' THEN 2 ELSE 3 END)
        THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'ops: a run state only moves forward',
                CONSTRAINT = 'job_run_state_order', TABLE = TG_TABLE_NAME, COLUMN = 'state';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER job_run_codes BEFORE INSERT OR UPDATE ON ops.job_run
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER job_run_documents BEFORE INSERT OR UPDATE ON ops.job_run
    FOR EACH ROW EXECUTE FUNCTION ops.check_documents();
CREATE TRIGGER job_run_rules BEFORE INSERT OR UPDATE ON ops.job_run
    FOR EACH ROW EXECUTE FUNCTION ops.job_run_rules();

ALTER TABLE ops.job_run ENABLE ROW LEVEL SECURITY;
CREATE POLICY job_run_dashboard_select ON ops.job_run
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY job_run_research_select ON ops.job_run
    FOR SELECT TO phi_ops_research USING (worker = 'research');
CREATE POLICY job_run_research_insert ON ops.job_run
    FOR INSERT TO phi_ops_research WITH CHECK (worker = 'research');
CREATE POLICY job_run_research_update ON ops.job_run
    FOR UPDATE TO phi_ops_research USING (worker = 'research') WITH CHECK (worker = 'research');
CREATE POLICY job_run_health_select ON ops.job_run
    FOR SELECT TO phi_ops_health USING (worker = 'health');
CREATE POLICY job_run_health_insert ON ops.job_run
    FOR INSERT TO phi_ops_health WITH CHECK (worker = 'health');
CREATE POLICY job_run_health_update ON ops.job_run
    FOR UPDATE TO phi_ops_health USING (worker = 'health') WITH CHECK (worker = 'health');

GRANT SELECT ON TABLE ops.job_run TO phi_ops_dashboard, phi_ops_research, phi_ops_health;
GRANT INSERT (kind, worker, trigger, command_id, scheduled_for, state, started_at, heartbeat_at,
              finished_at, exit_code, error_codes, progress, worker_instance, image_revision)
    ON TABLE ops.job_run TO phi_ops_research, phi_ops_health;
GRANT UPDATE (state, heartbeat_at, finished_at, exit_code, error_codes, progress)
    ON TABLE ops.job_run TO phi_ops_research, phi_ops_health;

-- --------------------------------------------------------------------------- job_log

-- A code plus integer counts (4.6). At most 2,000 lines a run: the reporter keeps the last
-- line for its 'log.dropped' count.
CREATE TABLE ops.job_log (
    run_id bigint NOT NULL
           CONSTRAINT job_log_run_fkey REFERENCES ops.job_run (id) ON DELETE CASCADE,
    seq    integer NOT NULL CONSTRAINT job_log_seq_check CHECK (seq BETWEEN 1 AND 2000),
    at     timestamptz NOT NULL,
    level  text NOT NULL CONSTRAINT job_log_level_check CHECK (level IN ('info', 'warn', 'error')),
    code   text NOT NULL CONSTRAINT job_log_code_check CHECK (code ~ '^[a-z][a-z0-9_.]{0,63}$'),
    counts jsonb NOT NULL DEFAULT '{}'
           CONSTRAINT job_log_counts_check CHECK (ops.is_count_map(counts)),
    CONSTRAINT job_log_pkey PRIMARY KEY (run_id, seq)
);
CREATE TRIGGER job_log_codes BEFORE INSERT OR UPDATE ON ops.job_log
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
CREATE TRIGGER job_log_documents BEFORE INSERT OR UPDATE ON ops.job_log
    FOR EACH ROW EXECUTE FUNCTION ops.check_documents();

ALTER TABLE ops.job_log ENABLE ROW LEVEL SECURITY;
CREATE POLICY job_log_dashboard_select ON ops.job_log
    FOR SELECT TO phi_ops_dashboard USING (true);
CREATE POLICY job_log_research_select ON ops.job_log
    FOR SELECT TO phi_ops_research
    USING (EXISTS (SELECT FROM ops.job_run AS r
                   WHERE r.id = job_log.run_id AND r.worker = 'research'));
CREATE POLICY job_log_research_insert ON ops.job_log
    FOR INSERT TO phi_ops_research
    WITH CHECK (EXISTS (SELECT FROM ops.job_run AS r
                        WHERE r.id = job_log.run_id AND r.worker = 'research'));
CREATE POLICY job_log_health_select ON ops.job_log
    FOR SELECT TO phi_ops_health
    USING (EXISTS (SELECT FROM ops.job_run AS r
                   WHERE r.id = job_log.run_id AND r.worker = 'health'));
CREATE POLICY job_log_health_insert ON ops.job_log
    FOR INSERT TO phi_ops_health
    WITH CHECK (EXISTS (SELECT FROM ops.job_run AS r
                        WHERE r.id = job_log.run_id AND r.worker = 'health'));

GRANT SELECT ON TABLE ops.job_log TO phi_ops_dashboard, phi_ops_research, phi_ops_health;
GRANT INSERT ON TABLE ops.job_log TO phi_ops_research, phi_ops_health;
