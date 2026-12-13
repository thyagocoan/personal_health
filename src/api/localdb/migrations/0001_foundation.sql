-- 0001 foundation: schema `health`, the privileges every later file relies on, and the
-- identity table. Design: docs/architecture/LOCAL_STORAGE.md sections 1.2, 2.1, 3.4 and
-- 9.1 (L2, L3).
--
-- Runs as phi_migrator (the runner refuses another role), so phi_migrator owns every object
-- created here and in later files. phi_app receives DML only, through the default
-- privileges below; it never owns anything and has no CREATE right on the schema.
--
-- Not created here: health.schema_migrations (the runner creates it in this transaction and
-- keeps it SELECT-only for phi_app) and the identity row (written in this transaction by
-- `migrate apply --initialize-class`, never by a migration file).
--
-- Statement text and values never appear in runner output; constraint names do, so every
-- constraint in this schema is named.

CREATE SCHEMA health AUTHORIZATION phi_migrator;
REVOKE ALL ON SCHEMA health FROM PUBLIC;
GRANT USAGE ON SCHEMA health TO phi_app;

-- Every table phi_migrator creates in `health` from here on: DML for phi_app, nothing more
-- (no TRUNCATE, REFERENCES or TRIGGER). Files narrow this per table where needed.
ALTER DEFAULT PRIVILEGES FOR ROLE phi_migrator IN SCHEMA health
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO phi_app;
-- Functions are trigger functions only; nobody needs to call them directly.
ALTER DEFAULT PRIVILEGES FOR ROLE phi_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- One row, written once by the runner. Applications read it at start-up (identity.py).
CREATE TABLE health.local_store_identity (
    singleton   boolean NOT NULL DEFAULT true
                CONSTRAINT local_store_identity_pkey PRIMARY KEY
                CONSTRAINT local_store_identity_singleton_check CHECK (singleton),
    instance_id uuid NOT NULL,
    data_class  text NOT NULL
                CONSTRAINT local_store_identity_data_class_check
                CHECK (data_class IN ('real', 'test')),
    -- nonce (12) || AES-256-GCM(marker) || tag (16), AAD = instance_id
    key_check   bytea NOT NULL
                CONSTRAINT local_store_identity_key_check_check
                CHECK (octet_length(key_check) BETWEEN 29 AND 1024),
    created_at  timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON TABLE health.local_store_identity FROM phi_app;
GRANT SELECT ON TABLE health.local_store_identity TO phi_app;
