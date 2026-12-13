-- Synthetic fixture for the migration runner tests (STORAGE-03). Not the real 0001.
CREATE SCHEMA health;
GRANT USAGE ON SCHEMA health TO phi_app;
-- Default DML for phi_app, as the real 0001 will grant: the runner must still keep
-- schema_migrations SELECT-only for phi_app (L2).
ALTER DEFAULT PRIVILEGES IN SCHEMA health
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO phi_app;

CREATE TABLE health.local_store_identity (
    singleton   boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL CHECK (data_class IN ('real', 'test')),
    key_check   bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
REVOKE INSERT, UPDATE, DELETE ON health.local_store_identity FROM phi_app;
