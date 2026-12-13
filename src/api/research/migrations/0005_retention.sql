-- 0005 retention: the two-year limit on run records and the model request ledger.
-- Design: docs/architecture/RESEARCH_LAYER.md section 3.5 (RESEARCH-11b).
--
-- Section 3.5 keeps model_request, fetch_run and index_run for two years. Section 4 gives the
-- job no DELETE on these tables, and 0004 states that nobody but the migrator can change or
-- delete a model_request row. Rather than widen those grants, the migrator owns one function
-- that deletes only rows older than two years by the server's clock, and the job may call it.
-- The job cannot choose the cutoff, the tables or the rows.
--
-- Only closed runs go: an open fetch_run or index_run (no finished_at) is never deleted.
-- Deleting a fetch_run sets index_run.fetch_run_id and outbound_request.run_id to NULL
-- (ON DELETE SET NULL in 0003); item_topic.first_run_id has no foreign key.
--
-- SECURITY DEFINER with a fixed search_path; EXECUTE is revoked from PUBLIC (also the default
-- from 0001) and granted to phi_research_job only. The dashboard role cannot call it.

CREATE FUNCTION research.prune_run_records()
    RETURNS TABLE (model_requests bigint, fetch_runs bigint, index_runs bigint)
    LANGUAGE plpgsql
    VOLATILE
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    cutoff constant timestamptz := pg_catalog.now() - interval '2 years';
    n_model bigint;
    n_fetch bigint;
    n_index bigint;
BEGIN
    DELETE FROM research.model_request WHERE at < cutoff;
    GET DIAGNOSTICS n_model = ROW_COUNT;
    DELETE FROM research.index_run WHERE finished_at IS NOT NULL AND finished_at < cutoff;
    GET DIAGNOSTICS n_index = ROW_COUNT;
    DELETE FROM research.fetch_run WHERE finished_at IS NOT NULL AND finished_at < cutoff;
    GET DIAGNOSTICS n_fetch = ROW_COUNT;
    RETURN QUERY SELECT n_model, n_fetch, n_index;
END;
$$;

REVOKE ALL ON FUNCTION research.prune_run_records() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION research.prune_run_records() TO phi_research_job;
