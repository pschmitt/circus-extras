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
| GitHub PR and private inputs | Keep the current build and authentication behavior during staging. | Audit verified PR routing, private GitHub evaluation, token rotation, snapshot builds, and PR status updates against stock. |
| Database and artifacts | Start stock Circus against a copy of the deployed database. | Verify migration compatibility, queue recovery, callbacks and image publication before any production switch. |

The [stock-extras candidate](https://github.com/pschmitt/circus/tree/stock-extras)
starts from upstream and keeps the scheduler, snapshot, cache, private
fetch, and GitHub integration patches used by the deployment. The bundled
dashboard is upstream's. The candidate and deployment branch contain the
same migration files.

Start by switching the dashboard. Then stage the external demand adapter
beside the current autoscaler and compare its decisions without allowing it
to create or remove VMs. Keep scheduler patches until the staged service
preserves the behavior that depends on them.
