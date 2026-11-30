-- Apply as the database owner before starting a stock Circus runner.
-- The operator populates repositories and verified PR approvals separately.
BEGIN;

CREATE SCHEMA IF NOT EXISTS circus_extras_scheduler;
REVOKE ALL ON SCHEMA circus_extras_scheduler FROM PUBLIC;

CREATE TABLE IF NOT EXISTS circus_extras_scheduler.repositories (
  repository_url text PRIMARY KEY,
  native_arm boolean NOT NULL,
  qemu_arm boolean NOT NULL CHECK (NOT qemu_arm OR native_arm),
  arm_pull_requests boolean NOT NULL CHECK (NOT arm_pull_requests OR native_arm)
);

CREATE TABLE IF NOT EXISTS circus_extras_scheduler.approved_pull_requests (
  repository_url text NOT NULL REFERENCES circus_extras_scheduler.repositories ON DELETE CASCADE,
  number integer NOT NULL CHECK (number > 0),
  commit_hash text NOT NULL CHECK (commit_hash ~ '^[0-9a-f]{40}$'),
  PRIMARY KEY (repository_url, number, commit_hash)
);

CREATE OR REPLACE FUNCTION circus_extras_scheduler.arm_assignment()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  reserved constant text[] := ARRAY[
    'circus-extras-native-arm', 'circus-extras-qemu-arm',
    'circus-extras-block-native-arm', 'circus-extras-block-qemu-arm'
  ];
  policy text[];
  native_allowed boolean;
  qemu_allowed boolean;
BEGIN
  IF NEW.system IS DISTINCT FROM 'aarch64-linux' THEN
    RETURN NEW;
  END IF;

  SELECT r.native_arm AND (
           e.source_scope = 'branch:' || j.branch AND
           e.pr_number IS NULL AND e.pr_head_branch IS NULL AND e.pr_base_branch IS NULL
           OR r.arm_pull_requests AND approved.number IS NOT NULL
         ),
         r.qemu_arm AND e.source_scope = 'branch:' || j.branch AND
         e.pr_number IS NULL AND e.pr_head_branch IS NULL AND e.pr_base_branch IS NULL
  INTO native_allowed, qemu_allowed
  FROM public.evaluations AS e
  JOIN public.jobsets AS j ON j.id = e.jobset_id
  JOIN public.projects AS p ON p.id = j.project_id
  JOIN circus_extras_scheduler.repositories AS r ON r.repository_url = p.repository_url
  LEFT JOIN circus_extras_scheduler.approved_pull_requests AS approved
    ON approved.repository_url = r.repository_url AND approved.number = e.pr_number
      AND approved.commit_hash = e.commit_hash
  WHERE e.id = NEW.evaluation_id AND NOT e.hidden AND e.superseded_by IS NULL;

  policy := ARRAY[
    CASE WHEN native_allowed THEN 'circus-extras-native-arm' ELSE 'circus-extras-block-native-arm' END,
    CASE WHEN qemu_allowed THEN 'circus-extras-qemu-arm' ELSE 'circus-extras-block-qemu-arm' END
  ];

  -- Also retain the blockers in required_features. Stock Circus unions that
  -- floor with feature names read from unbuilt derivations at reservation time.
  NEW.required_features := ARRAY(
    SELECT DISTINCT feature FROM unnest(NEW.required_features || policy) AS feature
    WHERE NOT (feature = ANY(reserved)) OR feature = ANY(policy)
    ORDER BY feature
  );
  IF NEW.effective_features IS NOT NULL THEN
    NEW.effective_features := ARRAY(
      SELECT DISTINCT feature FROM unnest(NEW.effective_features || policy) AS feature
      WHERE NOT (feature = ANY(reserved)) OR feature = ANY(policy)
      ORDER BY feature
    );
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS circus_extras_classify_arm ON public.builds;
CREATE TRIGGER circus_extras_classify_arm
BEFORE INSERT OR UPDATE OF required_features, effective_features, system, evaluation_id, status ON public.builds
FOR EACH ROW
WHEN (NEW.status = 'pending')
EXECUTE FUNCTION circus_extras_scheduler.arm_assignment();

COMMIT;
