-- 0001 foundation: schema `ops`, its privileges, the identity table, the validators and the
-- trigger that refuses anything but codes. Design: docs/architecture/CONTAINER_PLATFORM.md
-- section 4.2 and 4.3 (ADR-021), CONT-02.
--
-- Database `phi_ops` holds control data only: job and service commands, schedules, runs,
-- progress counts, log codes, heartbeats and set-up state. No personal data, no free text, no
-- secret value. `api.platform.roles.provision` creates it, its five roles and the database-level
-- grants (CONNECT for the ops roles only); the runner refuses a database that holds the health
-- or research store.
--
-- Runs as phi_ops_migrator (the runner refuses another role), so it owns every object created
-- here and in later files. Owners bypass row-level security (no FORCE), which the migrator's
-- pg_dump relies on. The other four roles get USAGE on the schema and explicit per-table and
-- per-column grants in each file. There are no default grants: a table a later file forgets to
-- grant is unreadable, not over-granted.
--
-- Not created here: ops.schema_migrations (the runner creates it in this transaction and keeps
-- it SELECT-only for the reader roles) and the identity row (written in this transaction by
-- `migrate apply --schema ops --initialize-class`, never by a file).
--
-- "Codes only", by construction (4.6):
--   * every text column has a CHECK with its own pattern or a fixed list;
--   * every jsonb column has a shape CHECK built from the validators below;
--   * the trigger ops.enforce_codes(), attached BEFORE INSERT OR UPDATE to every table, repeats
--     a generic rule on every column of the row, whatever later files add: text must match
--     ops.is_code_text, text[] elements too, and jsonb may hold only code strings, code keys
--     and integers in [0, 2^53), three levels deep, 64 keys, 512 items and 4 KiB at most; any
--     column type outside a fixed list of non-text types is refused. It raises
--     check_violation with constraint ops_codes_only and the column name, never the value;
--   * the five data documents (job_command.params, job_run.progress, job_log.counts,
--     service_heartbeat.counters, migration_step.counts) also pass ops.check_documents() (0002,
--     revision 3 of the design): allow-listed keys only, integers only (progress.phase and enum
--     parameters are codes), depth 2, 64 keys and 4 KiB at most.
--
-- Runner output names constraints but never values, so every constraint is named.

CREATE SCHEMA ops AUTHORIZATION phi_ops_migrator;
REVOKE ALL ON SCHEMA ops FROM PUBLIC;
GRANT USAGE ON SCHEMA ops TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;

-- Nothing in this database lives in `public`; nobody may create or look up objects there.
REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- Functions are granted one by one below; nobody may call a new one by default.
ALTER DEFAULT PRIVILEGES FOR ROLE phi_ops_migrator REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- --------------------------------------------------------------------------- validators
-- Pure functions of their arguments (IMMUTABLE), used by CHECK constraints and triggers.
-- PostgreSQL checks EXECUTE for the inserting role, so each writer role is granted them.
-- Every CASE guards a cast: AND does not promise left-to-right evaluation.

-- A jsonb integer in [0, 2^53), so the dashboard's JavaScript reads it exactly. Scale 0, so
-- 1.0 and 1.5 are refused; booleans and strings are not numbers.
CREATE FUNCTION ops.is_count(value jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(value) IS DISTINCT FROM 'number' THEN false
                ELSE scale(value::numeric) = 0
                     AND value::numeric BETWEEN 0 AND 9007199254740991
           END
$$;

-- Every element of a one-dimensional text array is present and matches `pattern`; at most
-- `max_items` elements.
CREATE FUNCTION ops.all_match(items text[], pattern text, max_items integer) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT items IS NOT NULL
       AND cardinality(items) <= max_items
       AND (cardinality(items) = 0 OR array_ndims(items) = 1)
       AND NOT EXISTS (SELECT FROM unnest(items) AS e(item) WHERE item IS NULL OR item !~ pattern)
$$;

-- The generic jsonb rule of ops.enforce_codes(): code strings (lower case), code keys and
-- integers in [0, 2^53) only; no boolean, no null; at most three levels below the top (an enum
-- in params_schema), 64 keys in all, 512 items and 4,096 bytes.
CREATE FUNCTION ops.is_code_document(doc jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT doc IS NOT NULL
       AND pg_column_size(doc) <= 4096
       AND NOT jsonb_path_exists(doc, 'strict $.**{4 to last}')
       AND (SELECT count(*) <= 512
                   AND coalesce(sum(CASE WHEN jsonb_typeof(item) = 'object'
                                         THEN (SELECT count(*) FROM jsonb_object_keys(item))
                                         ELSE 0 END), 0) <= 64
                   AND coalesce(bool_and(
                       CASE jsonb_typeof(item)
                           WHEN 'string' THEN (item #>> '{}') ~ '^[a-z0-9][a-z0-9_.:-]{0,63}$'
                           WHEN 'number' THEN ops.is_count(item)
                           WHEN 'array' THEN true
                           WHEN 'object' THEN NOT EXISTS (
                               SELECT FROM jsonb_object_keys(item) AS k(key)
                               WHERE key !~ '^[a-z][a-z0-9_]{0,63}$')
                           ELSE false
                       END), true)
            FROM jsonb_path_query(doc, 'strict $.**') AS t(item))
$$;

-- {<code key>: <count>} with at most 64 keys: job_log.counts, progress counts, heartbeat
-- counters, migration_step.counts.
CREATE FUNCTION ops.is_count_map(doc jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(doc) IS DISTINCT FROM 'object' THEN false
                ELSE (SELECT count(*) <= 64
                             AND coalesce(bool_and(key ~ '^[a-z][a-z0-9_]{0,63}$'
                                                   AND ops.is_count(value)), true)
                      FROM jsonb_each(doc) AS e(key, value))
           END
$$;

CREATE FUNCTION ops.is_code_text(value text) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT value ~ '^[A-Za-z0-9_][A-Za-z0-9_.:+/~-]{0,95}$'
$$;

GRANT EXECUTE ON FUNCTION
    ops.is_count(jsonb), ops.all_match(text[], text, integer),
    ops.is_code_document(jsonb), ops.is_count_map(jsonb), ops.is_code_text(text)
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;

-- --------------------------------------------------------------------------- codes-only trigger

CREATE FUNCTION ops.enforce_codes() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    doc constant jsonb := to_jsonb(NEW);
    col record;
    value jsonb;
    ok boolean;
BEGIN
    FOR col IN
        SELECT a.attname::text AS name, a.atttypid::regtype AS type
        FROM pg_catalog.pg_attribute AS a
        WHERE a.attrelid = TG_RELID AND a.attnum > 0 AND NOT a.attisdropped
    LOOP
        value := doc -> col.name;
        CONTINUE WHEN value IS NULL OR jsonb_typeof(value) = 'null';
        IF col.type = 'text'::regtype THEN
            ok := jsonb_typeof(value) = 'string'
                  AND ops.is_code_text(value #>> '{}');
        ELSIF col.type = 'text[]'::regtype THEN
            ok := NOT EXISTS (
                SELECT FROM jsonb_array_elements(value) AS e(item)
                WHERE jsonb_typeof(item) IS DISTINCT FROM 'string'
                   OR NOT ops.is_code_text(item #>> '{}'));
        ELSIF col.type = 'jsonb'::regtype THEN
            ok := ops.is_code_document(value);
        ELSE
            -- Types that cannot carry text. Anything else (varchar, json, bytea, xml, arrays
            -- of other types ...) is refused, so a later column cannot bypass this rule.
            ok := col.type = ANY (ARRAY[
                'boolean', 'smallint', 'integer', 'bigint', 'numeric',
                'timestamp with time zone', 'time without time zone', 'date', 'uuid'
            ]::regtype[]);
        END IF;
        IF NOT ok THEN
            RAISE EXCEPTION USING
                ERRCODE = 'check_violation',
                MESSAGE = 'ops: a value is not a code',
                CONSTRAINT = 'ops_codes_only',
                SCHEMA = TG_TABLE_SCHEMA,
                TABLE = TG_TABLE_NAME,
                COLUMN = col.name;
        END IF;
    END LOOP;
    RETURN NEW;
END
$$;

-- --------------------------------------------------------------------------- identity

-- One row, written once by the runner. Services read it before any work: 'real' for the
-- owner's platform, 'test' for rehearsals and disposable test databases.
CREATE TABLE ops.store_identity (
    singleton   boolean NOT NULL DEFAULT true
                CONSTRAINT store_identity_pkey PRIMARY KEY
                CONSTRAINT store_identity_singleton_check CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL
                CONSTRAINT store_identity_data_class_check CHECK (data_class IN ('real', 'test')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER store_identity_codes BEFORE INSERT OR UPDATE ON ops.store_identity
    FOR EACH ROW EXECUTE FUNCTION ops.enforce_codes();
GRANT SELECT ON TABLE ops.store_identity
    TO phi_ops_dashboard, phi_ops_research, phi_ops_health, phi_ops_receiver;
