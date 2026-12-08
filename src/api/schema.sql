CREATE TABLE IF NOT EXISTS public.storage_identity (
    singleton boolean PRIMARY KEY CHECK (singleton),
    instance_id uuid NOT NULL,
    ledger_id uuid NOT NULL
);

CREATE TABLE IF NOT EXISTS public.insole_sessions (
    session_id uuid PRIMARY KEY,
    capture_id uuid NOT NULL UNIQUE,
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_size integer NOT NULL CHECK (source_size > 0 AND source_size <= 8388608),
    provenance jsonb NOT NULL CHECK (jsonb_typeof(provenance) = 'object')
);
