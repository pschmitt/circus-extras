# Deployment

Import the flake's default NixOS module:

```nix
{
  imports = [ inputs.circus-extras.nixosModules.default ];

  services.circus-extras = {
    enable = true;
    circusUrl = "https://circus.example.com";
    apiKeyFile = "/run/secrets/circus-extras-viewer";
  };
}
```

The service listens on loopback. Put the dashboard behind an authenticated
reverse proxy. A dashboard viewer can read any build that the configured
Circus viewer key can read. Use a viewer key scoped to that dashboard
audience. The app only proxies the listed dashboard and build routes.
Set `effectsDirectory` and `effectsGroup` to show the publishing service's
public status snapshots. The dashboard lists the names and states of effects.

Commit and pull request labels show a hover card with the commit message,
author, dates and diff size, or the pull request's title, state, branches
and labels. The dashboard reads them from GitHub, only for repositories that
Circus builds or that have publishing runs, and caches them. With
`githubStatuses` enabled it uses that rotating GitHub App token, so private
repositories work too; without it, it asks GitHub anonymously.

Circus posts the `circus/jobset/<jobset>` commit statuses (a jobset's
evaluation and all its builds) only through its own GitHub channel, which
needs a static token. With `githubStatuses` enabled, a timer
(`circus-extras-jobset-statuses`) posts them instead: every 45 seconds it
works out each jobset's result for pushes of the last three days, the same
way Circus does, and posts the ones that changed. Pull requests and
superseded evaluations get none, as in Circus. Release gates that wait for
these statuses depend on it. Set `githubStatuses.dashboardUrl` to link each
status to its evaluation on the dashboard.

The same timer keeps a GitHub check run per jobset and commit, pull requests
included ("circus / main"), with the build counts and the failed and running
jobs linked to their logs. Check runs appear in the Checks tab of commits and
pull requests; the Actions tab only lists GitHub Actions runs, so nothing
from outside can appear there. They need the App's **Checks: read and write**
permission; until it is granted the timer skips them and keeps posting the
statuses. Where a check run exists, the matching `circus/jobset/*` status is
no longer posted (a status posted earlier is still brought to its final
state), so each jobset shows once; the ci-workflows release gate reads the
check runs and falls back to the statuses. New check runs are only created for pushes of the last six hours.
Turn them off with `githubStatuses.checks = false`.

For an existing Circus dashboard origin, enable `userSessions` to pass
only the Circus session cookies to the read-only API calls. Keep
`/login` and the identity provider callbacks routed to Circus on the same
origin. Configure Circus to require authentication for API reads.

With `userSessions` on, set `bumpKeyFile` to a Circus key with the
`bump-to-front` role to show **Bump to front** buttons: on the evaluation
page for its queued jobs, and in the card of a queued job. Only users whose
own Circus role is `admin` or `bump-to-front` see and can use them. A bump
raises each queued build, and the queued builds it depends on, above the
highest priority among the newest 2000 queued builds. The dashboard makes
the bump with the configured key, not with the user's session.

Set `publicBadges` (with `apiKeyFile`) to serve README badges to anyone.
`/badge/<repository>.svg` shows the result of the latest push to the
default branches, as on the repositories page: passing, failing, running
or unknown. `/badge/<repository>` redirects to the repository's
evaluations. Anyone who knows a repository's name can then see its result,
so leave this off when names or results of private repositories matter.

```markdown
[![circus](https://build.example.com/badge/my-repo.svg)](https://build.example.com/badge/my-repo)
```

## rworker autoscaler

Enable `autoscaler.enable` to run a separate adapter process. Set
`autoscaler.workerKeyFile` to a Circus admin key and
`autoscaler.keyFile` to a shared bearer key for this service and rworker.
The admin key is used exclusively for the full builder session inventory.
The dashboard only sends the viewer key to Circus.

Point rworker's Circus demand URL at the service and set its API key file to
the shared key. Forward `/api/v1/operator/queue` and
`/api/v1/operator/workers` if rworker runs on another host. Keep these routes
on the private network. Use `autoscaler.extraArgs` to pass `--system`,
`--scan-limit` or `--ready-target`. Set the target one above the rworker
launch threshold. The adapter's count is sufficient for the launch
decision and can be smaller than the actual ready queue.

The adapter reads the queue in dispatch order: by priority, then oldest
first (up to 2000 pending builds, fetched in parallel), so a burst of new evaluations cannot hide
older, ready work. The scan limit (default 100) caps the candidates whose
dependencies it checks through the stock API, after the cheap feature
filters. Set a larger scan limit for pools where many compatible candidates
still wait for dependencies.
The adapter deliberately reports API errors rather than assuming there
are no assigned jobs. It cannot make the job check and VM removal atomic.

The `--qemu-overflow` mode forwards the queue report from a Circus instance
with the native-first overflow hook. Stock Circus does not expose that
report. Requests with an explicit `features` query still use the native
demand scan, so a single adapter can serve both pool types. The two modes
share the assigned-worker checks. Pass `--adapter-only` for a dedicated
service that cannot serve dashboard routes.
