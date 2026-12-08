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

CREATE TABLE IF NOT EXISTS public.wearable_imports (
    import_id uuid PRIMARY KEY,
    capture_id uuid NOT NULL UNIQUE,
    source_format text NOT NULL CHECK (source_format IN ('apple-health', 'fit', 'tcx', 'gpx', 'csv')),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_size integer NOT NULL CHECK (source_size > 0 AND source_size <= 8388608),
    normalized jsonb NOT NULL CHECK (jsonb_typeof(normalized) = 'object'),
    UNIQUE (source_format, source_sha256)
);

DO $migration$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.wearable_imports'::regclass
          AND conname = 'wearable_imports_source_format_check'
          AND pg_get_constraintdef(oid) NOT LIKE '%tcx%'
    ) THEN
        ALTER TABLE public.wearable_imports DROP CONSTRAINT wearable_imports_source_format_check;
        ALTER TABLE public.wearable_imports ADD CONSTRAINT wearable_imports_source_format_check
            CHECK (source_format IN ('apple-health', 'fit', 'tcx', 'gpx', 'csv'));
    END IF;
END
$migration$;

CREATE TABLE IF NOT EXISTS public.workspace_records (
    ledger_id uuid PRIMARY KEY,
    record_id uuid NOT NULL,
    family text NOT NULL,
    revision integer NOT NULL CHECK (revision BETWEEN 1 AND 20),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_size integer NOT NULL CHECK (source_size BETWEEN 1 AND 524288),
    sealed bytea NOT NULL CHECK (octet_length(sealed) <= 1048832),
    UNIQUE (family, record_id)
);
