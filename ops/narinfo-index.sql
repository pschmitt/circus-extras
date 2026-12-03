-- Circus answers every /nix-cache/<hash>.narinfo with
--   SELECT ... FROM narinfo_cache WHERE store_path LIKE '/nix/store/<hash>%'
-- Its primary key on store_path uses the database collation, so Postgres
-- cannot use it for a prefix match and scans the whole table per lookup.
-- With a local nix-daemon substituting from Circus that saturates the
-- database and the server's file descriptors. text_pattern_ops serves the
-- prefix match from an index.
--
-- Runs with autocommit (psql --file), as CREATE INDEX CONCURRENTLY requires.

SELECT to_regclass('public.narinfo_cache') IS NOT NULL AS has_table \gset
\if :has_table
  -- A failed concurrent build leaves an invalid index behind that
  -- IF NOT EXISTS would keep forever.
  SELECT EXISTS (
    SELECT 1 FROM pg_index i
    WHERE i.indexrelid = to_regclass('public.idx_narinfo_cache_store_path_pattern')
      AND NOT i.indisvalid
  ) AS invalid_index \gset
  \if :invalid_index
    DROP INDEX CONCURRENTLY public.idx_narinfo_cache_store_path_pattern;
  \endif
  CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_narinfo_cache_store_path_pattern
    ON public.narinfo_cache (store_path text_pattern_ops);
\else
  -- Circus has not run its migrations yet: fail so systemd retries.
  DO $$ BEGIN RAISE EXCEPTION 'narinfo_cache does not exist yet'; END $$;
\endif
