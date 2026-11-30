-- Convert the database used by Circus stock-extras to upstream d874a2e.
-- Stop the Circus writers first and take a restorable backup.
BEGIN;

LOCK TABLE _sqlx_migrations, evaluations, evaluation_snapshots, builds
  IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
  IF EXISTS (SELECT FROM _sqlx_migrations WHERE version > 61) OR
     (SELECT count(*) FROM _sqlx_migrations
      WHERE success AND (version, encode(checksum, 'hex')) IN (
        (58, 'c3a1865dc57d8e5867f91a33974e17af65613927574ac12cd0060e3a26ed19170dbc9748db1e88a015517a82c956f391'),
        (59, '8ea5f2ee0823c9a21bf9ffe624d5c35c6d76721d131baa7c7dcea3f7c98b49cd0052c99cd988cf251fd0c742c14c1561'),
        (60, '74fcdced555cca17d391c2d3650dadd2af3c1ea96fe511f044757cae36bafdbed6f7687734a8a6be1b2e53e053747db9'),
        (61, 'fb661618ab284e40db39c2e9a64711f5e3172951802a540a1c9334a03fb599c7df682c41e8ac506b4fb0145b09f34f55')
      )) <> 4 THEN
    RAISE EXCEPTION 'Unexpected Circus migration history';
  END IF;

  IF EXISTS (SELECT FROM evaluations
             WHERE trigger_kind = 'snapshot' AND status IN ('pending', 'running'))
     OR EXISTS (SELECT FROM builds b JOIN evaluations e ON e.id = b.evaluation_id
                WHERE e.trigger_kind = 'snapshot' AND b.status IN ('pending', 'running')) THEN
    RAISE EXCEPTION 'Snapshot work is still pending or running';
  END IF;
END
$$;

CREATE SCHEMA circus_extras_archive;
-- Upstream retention may remove evaluations. Keep their archived sources
-- independently and avoid FK checks against the restricted archive schema.
ALTER TABLE evaluation_snapshots DROP CONSTRAINT evaluation_snapshots_evaluation_id_fkey;
ALTER TABLE evaluation_snapshots SET SCHEMA circus_extras_archive;
UPDATE evaluations SET trigger_kind = 'manual' WHERE trigger_kind = 'snapshot';
ALTER TABLE evaluations DROP CONSTRAINT evaluations_trigger_kind_check;
ALTER TABLE evaluations ADD CONSTRAINT evaluations_trigger_kind_check
  CHECK (trigger_kind IN ('source_change', 'manual', 'interval'));
DELETE FROM _sqlx_migrations WHERE version BETWEEN 58 AND 61;

COMMIT;
