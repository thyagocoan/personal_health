-- 0001 foundation: schema `research`, its privileges and the identity table.
-- Design: docs/architecture/RESEARCH_LAYER.md section 4 (ADR-016), RESEARCH-04.
--
-- Database `phi_research` holds public literature only: no owner health data, ever. It is a
-- separate database from `phi_local`; `scripts/research_storage.py init` creates it, its three
-- roles and the database-level grants (CONNECT only for the research roles, none for phi_app
-- or phi_migrator). The runner refuses a database that holds the health store.
--
-- Runs as phi_research_migrator (the runner refuses another role), so it owns every object
-- created here and in later files. phi_research_job and phi_research_ui get USAGE on the
-- schema and explicit per-table grants in each file. There are deliberately no default
-- privileges for them: a table a later file forgets to grant is unreadable, not over-granted.
--
-- Not created here: research.schema_migrations (the runner creates it in this transaction and
-- keeps it SELECT-only for the two reader roles) and the identity row (written in this
-- transaction by `migrate apply --schema research --initialize-class`, never by a file).
--
-- Runner output names constraints but never values, so every constraint is named.

CREATE SCHEMA research AUTHORIZATION phi_research_migrator;
REVOKE ALL ON SCHEMA research FROM PUBLIC;
GRANT USAGE ON SCHEMA research TO phi_research_job, phi_research_ui;

-- Nothing in this database lives in `public`; nobody may create or look up objects there.
-- (PostgreSQL 15 and later: `public` belongs to pg_database_owner, the migrator here.)
REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- No function is created in this database; should one ever be, nobody may call it by default.
ALTER DEFAULT PRIVILEGES FOR ROLE phi_research_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- One row, written once by the runner. The job and the dashboard read it before any work:
-- class 'research' for the owner's database, 'test' for disposable test databases.
CREATE TABLE research.store_identity (
    singleton   boolean NOT NULL DEFAULT true
                CONSTRAINT store_identity_pkey PRIMARY KEY
                CONSTRAINT store_identity_singleton_check CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL
                CONSTRAINT store_identity_data_class_check
                CHECK (data_class IN ('research', 'test')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT ON TABLE research.store_identity TO phi_research_job, phi_research_ui;
