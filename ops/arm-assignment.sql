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
ALTER TABLE circus_extras_scheduler.repositories
  ADD COLUMN IF NOT EXISTS native_kvm boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS kvm_pull_requests boolean NOT NULL DEFAULT false CHECK (NOT kvm_pull_requests OR native_kvm);

CREATE TABLE IF NOT EXISTS circus_extras_scheduler.approved_pull_requests (
  repository_url text NOT NULL REFERENCES circus_extras_scheduler.repositories ON DELETE CASCADE,
  number integer NOT NULL CHECK (number > 0),
  commit_hash text NOT NULL CHECK (commit_hash ~ '^[0-9a-f]{40}$'),
  PRIMARY KEY (repository_url, number, commit_hash)
);

-- Serialize close/reopen per PR and ignore deliveries older than the last one.
CREATE TABLE IF NOT EXISTS circus_extras_scheduler.pull_request_lifecycle (
  project_id uuid NOT NULL REFERENCES public.projects ON DELETE CASCADE,
  number integer NOT NULL CHECK (number > 0),
  event_at timestamptz NOT NULL,
  PRIMARY KEY (project_id, number)
);

-- Approve one commit of a pull request, and release that commit's builds
-- that are already queued (a GitHub review or workflow approval comes after
-- the evaluation). The approval names the commit, so the next push is held
-- again until it is approved in turn.
CREATE OR REPLACE FUNCTION circus_extras_scheduler.approve_pull_request(
  pr_repository text, pr_number integer, pr_commit text
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  approved_repository text;
BEGIN
  SELECT r.repository_url INTO approved_repository
  FROM circus_extras_scheduler.repositories AS r
  WHERE lower(r.repository_url) = pr_repository AND (r.arm_pull_requests OR r.kvm_pull_requests);
  IF approved_repository IS NULL THEN
    RETURN;
  END IF;
  INSERT INTO circus_extras_scheduler.approved_pull_requests
  VALUES (approved_repository, approve_pull_request.pr_number, pr_commit)
  ON CONFLICT DO NOTHING;

  -- The arm_assignment trigger runs on this no-op update.
  UPDATE public.builds AS b SET required_features = b.required_features
  FROM public.evaluations AS e
  JOIN public.jobsets AS j ON j.id = e.jobset_id
  JOIN public.projects AS p ON p.id = j.project_id
  WHERE b.evaluation_id = e.id AND p.repository_url = approved_repository
    AND e.pr_number = approve_pull_request.pr_number AND e.commit_hash = pr_commit AND b.status = 'pending';
END;
$$;

-- Approve a commit whose pull request number the caller does not know: GitHub
-- leaves it out of workflow events of pull requests from forks. The number
-- comes from Circus's own evaluations of the commit.
CREATE OR REPLACE FUNCTION circus_extras_scheduler.approve_pull_request_commit(
  pr_repository text, pr_commit text
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  found_number integer;
  approved integer := 0;
BEGIN
  FOR found_number IN
    SELECT DISTINCT e.pr_number
    FROM public.evaluations AS e
    JOIN public.jobsets AS j ON j.id = e.jobset_id
    JOIN public.projects AS p ON p.id = j.project_id
    WHERE lower(p.repository_url) = pr_repository AND e.commit_hash = pr_commit
      AND e.pr_number IS NOT NULL
  LOOP
    PERFORM circus_extras_scheduler.approve_pull_request(pr_repository, found_number, pr_commit);
    approved := approved + 1;
  END LOOP;
  RETURN approved;
END;
$$;

CREATE OR REPLACE FUNCTION circus_extras_scheduler.close_pull_request(
  pr_project uuid, pr_number integer, pr_closed_at timestamptz
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
BEGIN
  INSERT INTO circus_extras_scheduler.pull_request_lifecycle AS lifecycle
  VALUES (pr_project, pr_number, pr_closed_at)
  ON CONFLICT (project_id, number) DO UPDATE
  SET event_at = excluded.event_at
  WHERE lifecycle.event_at < excluded.event_at;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  UPDATE public.evaluations e
  SET status = 'cancelled', error_message = 'GitHub pull request closed'
  FROM public.jobsets j
  WHERE e.jobset_id = j.id AND j.project_id = pr_project
    AND e.pr_number = close_pull_request.pr_number AND e.evaluation_time <= pr_closed_at
    AND e.status IN ('pending', 'running');

  UPDATE public.builds b
  SET status = 'cancelled', completed_at = pr_closed_at, error_message = 'GitHub pull request closed'
  FROM public.evaluations e JOIN public.jobsets j ON j.id = e.jobset_id
  WHERE b.evaluation_id = e.id AND j.project_id = pr_project
    AND e.pr_number = close_pull_request.pr_number AND e.evaluation_time <= pr_closed_at
    AND b.status IN ('pending', 'running');
END;
$$;

CREATE OR REPLACE FUNCTION circus_extras_scheduler.reopen_pull_request(
  pr_project uuid, pr_number integer, pr_commit text, pr_base text, pr_reopened_at timestamptz
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
BEGIN
  INSERT INTO circus_extras_scheduler.pull_request_lifecycle AS lifecycle
  VALUES (pr_project, pr_number, pr_reopened_at)
  ON CONFLICT (project_id, number) DO UPDATE
  SET event_at = excluded.event_at
  WHERE lifecycle.event_at <= excluded.event_at;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  WITH reopened AS (
    UPDATE public.evaluations e
    SET status = 'pending', evaluation_time = now(), error_message = NULL,
        inputs_hash = NULL, started_at = NULL, finished_at = NULL, orphaned_count = 0
    FROM public.jobsets j
    WHERE e.jobset_id = j.id AND j.project_id = pr_project
      AND j.enabled AND j.trigger_mode = 'source_change' AND e.pr_base_branch = pr_base
      AND e.pr_number = reopen_pull_request.pr_number AND e.commit_hash = pr_commit
      AND e.source_scope = 'change-request:' || reopen_pull_request.pr_number::text
      AND e.superseded_by IS NULL AND e.evaluation_time <= pr_reopened_at
      AND (
        (e.status = 'cancelled' AND e.error_message = 'GitHub pull request closed')
        OR (e.status = 'completed' AND EXISTS (
          SELECT FROM public.builds b
          WHERE b.evaluation_id = e.id AND b.status = 'cancelled'
            AND b.error_message = 'GitHub pull request closed'
            AND b.completed_at <= pr_reopened_at
        ))
      )
    RETURNING e.id
  )
  DELETE FROM public.builds b USING reopened
  WHERE b.evaluation_id = reopened.id AND b.status NOT IN ('running', 'succeeded');
END;
$$;

-- "Approve and build" on the dashboard: approve one evaluation's pull request for
-- the commit it built, and reclassify that commit's queued builds in every
-- jobset of the project. The approval names the commit, so the next push is
-- held again. Repositories that admit no pull requests at all stay closed.
-- Returns the number of queued builds reclassified (0: nothing to force).
CREATE OR REPLACE FUNCTION circus_extras_scheduler.force_pull_request(forced_evaluation uuid)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  forced_repository text;
  forced_number integer;
  forced_commit text;
  forced_project uuid;
  touched integer;
BEGIN
  SELECT r.repository_url, e.pr_number, e.commit_hash, j.project_id
  INTO forced_repository, forced_number, forced_commit, forced_project
  FROM public.evaluations AS e
  JOIN public.jobsets AS j ON j.id = e.jobset_id
  JOIN public.projects AS p ON p.id = j.project_id
  JOIN circus_extras_scheduler.repositories AS r ON r.repository_url = p.repository_url
  WHERE e.id = forced_evaluation AND e.pr_number IS NOT NULL AND e.commit_hash ~ '^[0-9a-f]{40}$'
    AND NOT e.hidden AND e.superseded_by IS NULL
    AND (r.arm_pull_requests OR r.kvm_pull_requests);
  IF forced_repository IS NULL THEN
    RETURN 0;
  END IF;

  INSERT INTO circus_extras_scheduler.approved_pull_requests
  VALUES (forced_repository, forced_number, forced_commit)
  ON CONFLICT DO NOTHING;

  -- The arm_assignment trigger runs on this no-op update.
  UPDATE public.builds AS b SET required_features = b.required_features
  FROM public.evaluations AS e
  JOIN public.jobsets AS j ON j.id = e.jobset_id
  WHERE b.evaluation_id = e.id AND j.project_id = forced_project
    AND e.pr_number = forced_number AND e.commit_hash = forced_commit AND b.status = 'pending';
  GET DIAGNOSTICS touched = ROW_COUNT;
  RETURN touched;
END;
$$;

REVOKE EXECUTE ON FUNCTION circus_extras_scheduler.force_pull_request(uuid) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION circus_extras_scheduler.approve_pull_request(text, integer, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION circus_extras_scheduler.approve_pull_request_commit(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION circus_extras_scheduler.close_pull_request(uuid, integer, timestamptz) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION circus_extras_scheduler.reopen_pull_request(uuid, integer, text, text, timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION circus_extras_scheduler.arm_assignment()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  reserved constant text[] := ARRAY[
    'circus-extras-native-arm', 'circus-extras-qemu-arm',
    'circus-extras-block-native-arm', 'circus-extras-block-qemu-arm',
    'circus-extras-native-kvm', 'circus-extras-block-native-kvm'
  ];
  policy text[];
  native_allowed boolean;
  qemu_allowed boolean;
  kvm_allowed boolean;
BEGIN
  IF NEW.system IS NULL OR NEW.system NOT IN ('aarch64-linux', 'x86_64-linux') THEN
    RETURN NEW;
  END IF;

  -- Manual (operator) evaluations of the jobset's own branch carry no
  -- source_scope; they count as branch builds as long as no PR is attached.
  -- Interval evaluations stay blocked: Circus builds them with --rebuild, which
  -- fails on ephemeral agents and puts them into failure backoff.
  SELECT r.native_arm AND (
           (e.source_scope = 'branch:' || j.branch OR
            e.source_scope IS NULL AND e.trigger_kind = 'manual') AND
           e.pr_number IS NULL AND e.pr_head_branch IS NULL AND e.pr_base_branch IS NULL
           OR r.arm_pull_requests AND approved.number IS NOT NULL
         ),
         -- Approved pull requests may overflow to QEMU like branch builds.
         r.qemu_arm AND (
           (e.source_scope = 'branch:' || j.branch OR
            e.source_scope IS NULL AND e.trigger_kind = 'manual') AND
           e.pr_number IS NULL AND e.pr_head_branch IS NULL AND e.pr_base_branch IS NULL
           OR r.arm_pull_requests AND approved.number IS NOT NULL
         ),
         r.native_kvm AND (
           (e.source_scope = 'branch:' || j.branch OR
            e.source_scope IS NULL AND e.trigger_kind = 'manual') AND
           e.pr_number IS NULL AND e.pr_head_branch IS NULL AND e.pr_base_branch IS NULL
           OR r.kvm_pull_requests AND approved.number IS NOT NULL
         )
  INTO native_allowed, qemu_allowed, kvm_allowed
  FROM public.evaluations AS e
  JOIN public.jobsets AS j ON j.id = e.jobset_id
  JOIN public.projects AS p ON p.id = j.project_id
  JOIN circus_extras_scheduler.repositories AS r ON r.repository_url = p.repository_url
  LEFT JOIN circus_extras_scheduler.approved_pull_requests AS approved
    ON approved.repository_url = r.repository_url AND approved.number = e.pr_number
      AND approved.commit_hash = e.commit_hash
  WHERE e.id = NEW.evaluation_id AND NOT e.hidden AND e.superseded_by IS NULL;

  IF NEW.system = 'aarch64-linux' THEN
    policy := ARRAY[
      CASE WHEN native_allowed THEN 'circus-extras-native-arm' ELSE 'circus-extras-block-native-arm' END,
      CASE WHEN qemu_allowed THEN 'circus-extras-qemu-arm' ELSE 'circus-extras-block-qemu-arm' END
    ];
  ELSE
    policy := ARRAY[
      CASE WHEN kvm_allowed THEN 'circus-extras-native-kvm' ELSE 'circus-extras-block-native-kvm' END
    ];
  END IF;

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
