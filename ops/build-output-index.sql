-- For a /nix-cache request on a path it does not hold, Circus runs
--   SELECT ... FROM builds WHERE build_output_path = '/nix/store/...'
-- without an index on that column, so every miss scans all of builds. A burst
-- of misses (agents reconnecting after a queue-runner restart) then takes the
-- whole connection pool and the API stops answering.
--
-- Runs with autocommit (psql --file), as CREATE INDEX CONCURRENTLY requires.

SELECT to_regclass('public.builds') IS NOT NULL AS has_table \gset
\if :has_table
  -- A failed concurrent build leaves an invalid index behind that
  -- IF NOT EXISTS would keep forever.
  SELECT EXISTS (
    SELECT 1 FROM pg_index i
    WHERE i.indexrelid = to_regclass('public.circus_extras_builds_output_path')
      AND NOT i.indisvalid
  ) AS invalid_index \gset
  \if :invalid_index
    DROP INDEX CONCURRENTLY public.circus_extras_builds_output_path;
  \endif
  CREATE INDEX CONCURRENTLY IF NOT EXISTS circus_extras_builds_output_path
    ON public.builds (build_output_path) WHERE build_output_path IS NOT NULL;
\else
  -- Circus has not run its migrations yet: fail so systemd retries.
  DO $$ BEGIN RAISE EXCEPTION 'builds does not exist yet'; END $$;
\endif
