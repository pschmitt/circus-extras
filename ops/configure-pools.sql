-- Supply a JSON repository policy array via psql -v repositories=...
BEGIN;

CREATE TEMP TABLE circus_pool_policy ON COMMIT DROP AS
SELECT * FROM jsonb_to_recordset(:'repositories'::jsonb) AS r(
  repository_url text,
  native_arm boolean,
  qemu_arm boolean,
  arm_pull_requests boolean,
  native_kvm boolean,
  kvm_pull_requests boolean
);

INSERT INTO circus_extras_scheduler.repositories (
  repository_url, native_arm, qemu_arm, arm_pull_requests, native_kvm, kvm_pull_requests
)
SELECT repository_url, native_arm, qemu_arm, arm_pull_requests, native_kvm, kvm_pull_requests
FROM circus_pool_policy
ON CONFLICT (repository_url) DO UPDATE SET
  native_arm = excluded.native_arm, qemu_arm = excluded.qemu_arm,
  arm_pull_requests = excluded.arm_pull_requests, native_kvm = excluded.native_kvm,
  kvm_pull_requests = excluded.kvm_pull_requests;

DELETE FROM circus_extras_scheduler.repositories r
WHERE NOT EXISTS (SELECT FROM circus_pool_policy p WHERE p.repository_url = r.repository_url);

-- Reclassify queued builds so a policy change also reaches builds queued
-- before it (the arm_assignment trigger runs on this no-op update).
UPDATE public.builds SET required_features = required_features
WHERE status = 'pending' AND system IN ('aarch64-linux', 'x86_64-linux');

GRANT USAGE ON SCHEMA circus_extras_scheduler TO "circus-extras-github-webhook";
GRANT EXECUTE ON FUNCTION circus_extras_scheduler.approve_pull_request(text, integer, text) TO "circus-extras-github-webhook";
GRANT EXECUTE ON FUNCTION circus_extras_scheduler.approve_pull_request_commit(text, text) TO "circus-extras-github-webhook";
GRANT EXECUTE ON FUNCTION circus_extras_scheduler.close_pull_request(uuid, integer, timestamptz) TO "circus-extras-github-webhook";
GRANT EXECUTE ON FUNCTION circus_extras_scheduler.reopen_pull_request(uuid, integer, text, text, timestamptz) TO "circus-extras-github-webhook";

-- The dashboard's role, when "Approve and build" is enabled (pullRequestForce).
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'circus-extras') THEN
    GRANT USAGE ON SCHEMA circus_extras_scheduler TO "circus-extras";
    GRANT EXECUTE ON FUNCTION circus_extras_scheduler.force_pull_request(uuid) TO "circus-extras";
  END IF;
END
$$;

COMMIT;
