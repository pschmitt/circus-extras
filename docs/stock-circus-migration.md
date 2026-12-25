# Stock Circus migration

Agents in pool VMs already register with the Circus queue runner using
join tokens. Like rworker's dynamic Nix builders, the VM lifecycle can
stay outside the scheduler. Circus needs the live agent connection rather
than an entry in the Nix machines file.

Stock Circus's ephemeral lifecycle supports idle and lifetime limits for
OIDC agents. It rejects ephemeral mode with join tokens, which the VM
images use. Keep VM retirement in rworker for those agents.

| Behavior | Stock or external implementation | Remaining work |
| --- | --- | --- |
| Dashboard | Use the stock API for builds, projects, dependencies, workers and logs. Count build warnings in the log files, which needs read access to the log directory (`circusLogs.group`). | Exercise the dashboard against a test instance behind the existing SSO policy. |
| Native VM scale-up | Scan pending builds for the requested system and count compatible ready derivations. | Compare decisions against a production-shaped backlog. The stock operator queue samples pending work and does not provide a ready count. |
| VM scale-down | rworker requires a quiet period. The adapter reads the full sessions list and compares it with running build assignments. | A scheduler drain operation would prevent new assignments between the final check and worker deletion. |
| Native-first QEMU overflow | rworker provisions the VM. Keep the scheduler's overflow report and final native-capacity check. | Upstream equivalent required to preserve that policy exactly. |
| GitHub webhook delivery | The router spools push and pull request deliveries and forwards them in order, retrying while Circus is down: for `only_build_latest` jobsets Circus rejects a pull request push whose `before` is not the last commit it saw, so one lost delivery would stall that pull request for good. | None while Circus keeps that check; drop the spool if Circus learns to recover from a gap. |
| GitHub PR and private inputs | Keep the current build and authentication behavior during staging. | Audit verified PR routing, private GitHub evaluation, token rotation, snapshot builds, and PR status updates against stock. |
| Database and artifacts | Start stock Circus against a copy of the deployed database. | Verify migration compatibility, queue recovery, callbacks and image publication before any production switch. |

The deployment runs unmodified upstream Circus; circus-extras does not
fork or patch it (see `AGENTS.md`). Behaviour that stock Circus lacks is
built here on top of its API and files, or it is left out.

## Direct database access

Three `serverTuning` parts work on the Circus database itself, because the
API has no equivalent. Check them when Circus changes its schema.

- `ops/narinfo-index.sql` adds an index to `narinfo_cache` (read-only for
  Circus data).
- `ops/build-output-index.sql` adds an index on `builds.build_output_path`
  (read-only for Circus data). Without it every cache miss scans `builds`.
- `ops/requeue-orphaned-evaluations.sql` runs before every circus-evaluator
  start and puts the evaluations a dead evaluator left in `running` back to
  `pending`. It is Circus's own `sweep_orphaned` statement without the age
  limit (`git_timeout + nix_timeout + 5 min`), so it depends on the
  `evaluations` columns `status`, `orphaned_count`, `started_at`,
  `inputs_hash` and `evaluation_time`. It assumes one evaluator per database.
  The API cannot cancel or requeue an evaluation, and `POST
  /evaluations/trigger` answers 409 for a commit that already has one.
