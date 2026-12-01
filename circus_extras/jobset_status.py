"""Post the circus/jobset/<name> commit statuses Circus itself only sends with a static token.

Circus reports a jobset's overall result (evaluation and all of its builds) as the commit
status circus/jobset/<jobset>, but only through its built-in GitHub channel. With the
rotating GitHub App token, Circus talks to the Circus Extras webhook instead, which
forwards per-build statuses, so the jobset statuses never reach GitHub and release gates
waiting for them hang. This sync computes them the way Circus does and posts them with
the App token, on a timer, whenever one changes.
"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from uuid import UUID

from .api import Circus
from .github import GitHub
from .github_webhook import repository_slug

ACTIVE_BUILDS = {"pending", "running"}
FINAL = {"success", "failure"}
DESCRIPTION = "Circus jobset evaluation and builds"


def jobset_state(evaluation, builds):
    """The jobset status for an evaluation and its builds, or None while it says nothing yet.

    Mirrors Circus's EvaluationEvent::github_jobset_status, except that a finished
    evaluation whose builds still run reports pending instead of nothing.
    """
    status = evaluation["status"]
    if status in {"pending", "running"}:
        return "pending" if status == "running" and not builds else None
    if status != "completed":
        return "failure"          # failed, cancelled, timed_out
    if evaluation.get("error_message"):
        return "failure"
    if any(build["status"] in ACTIVE_BUILDS for build in builds):
        return "pending"
    if builds and all(build["status"] == "succeeded" for build in builds):
        return "success"
    return "failure"


def github_jobsets(circus):
    """Jobset id -> (owner/repo, jobset name) for every project hosted on GitHub."""
    def jobsets_for(project):
        repo = repository_slug(project.get("repository_url") or "")
        if repo is None:
            return {}
        rows = circus.items(f"/projects/{UUID(project['id'])}/jobsets")
        return {row["id"]: (repo, row["name"]) for row in rows}

    result = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for rows in pool.map(jobsets_for, circus.items("/projects")):
            result.update(rows)
    return result


def planned_statuses(circus, horizon, known):
    """(key, repo, commit, jobset, evaluation id, state) for the newest evaluation of each
    jobset and commit pushed within horizon. Evaluations whose final status was already
    posted are skipped without reading their builds."""
    cutoff = datetime.now(timezone.utc) - horizon
    jobsets = None
    seen = set()
    for evaluation in circus.items("/evaluations"):
        date = datetime.fromisoformat(evaluation["evaluation_time"].replace("Z", "+00:00"))
        if date < cutoff:
            break
        commit = evaluation["commit_hash"]
        if (evaluation.get("pr_number") or evaluation.get("superseded_by") or evaluation.get("hidden")
                or not re.fullmatch(r"[0-9a-f]{40}", commit)):
            continue
        if jobsets is None:
            jobsets = github_jobsets(circus)
        owner = jobsets.get(evaluation["jobset_id"])
        if owner is None:
            continue
        repo, jobset = owner
        key = f"{repo}@{commit}/{jobset}"
        if key in seen:
            continue                # an older evaluation of the same commit and jobset
        seen.add(key)
        if known.get(key) in FINAL and evaluation["status"] not in {"pending", "running"}:
            yield key, repo, commit, jobset, evaluation["id"], known[key]
            continue
        builds = list(circus.items("/builds", evaluation_id=evaluation["id"]))
        state = jobset_state(evaluation, builds)
        if state is not None:
            yield key, repo, commit, jobset, evaluation["id"], state


def sync(circus, github, state_file, horizon, dashboard_url=None):
    try:
        old = json.loads(state_file.read_text())
    except FileNotFoundError:
        old = {}
    current = {}
    failed = False
    for key, repo, commit, jobset, evaluation_id, state in planned_statuses(circus, horizon, old):
        current[key] = state
        if old.get(key) == state:
            continue
        body = {"state": state, "description": DESCRIPTION, "context": f"circus/jobset/{jobset}"}
        if dashboard_url:
            body["target_url"] = f"{dashboard_url}/#eval/{evaluation_id}"
        try:
            github.request(repo, f"statuses/{commit}", "POST", body)
        except (OSError, URLError, ValueError, KeyError) as error:
            if isinstance(error, HTTPError):
                error.close()
            print(f"Could not post circus/jobset/{jobset} for {repo}@{commit[:7]}: {type(error).__name__}",
                  file=sys.stderr)
            current.pop(key)
            failed = True
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(current))
    temp.replace(state_file)
    return int(failed)


def main():
    parser = ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--dashboard-url", help="Circus Extras origin the statuses link to")
    parser.add_argument("--history-hours", type=int, default=72)
    args = parser.parse_args()
    return sync(
        Circus(args.circus_url, args.api_key_file),
        GitHub(args.github_token_file),
        args.state_file,
        timedelta(hours=args.history_hours),
        args.dashboard_url.rstrip("/") if args.dashboard_url else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
