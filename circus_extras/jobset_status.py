"""Report Circus jobsets to GitHub: circus/jobset/<name> commit statuses and check runs.

Circus reports a jobset's overall result (evaluation and all of its builds) as the commit
status circus/jobset/<jobset>, but only through its built-in GitHub channel, which needs a
static token. With the rotating GitHub App token, Circus talks to the Circus Extras
webhook instead, which forwards per-build statuses, so the jobset statuses never reach
GitHub and release gates waiting for them hang. This sync computes them the way Circus
does and posts them with the App token, on a timer, whenever one changes.

With --checks it also keeps one GitHub check run per jobset and commit ("circus / main"),
pull requests included, with the build counts, the failed jobs with the end of their
logs, the running jobs with their start time, and the queued jobs with what each one waits
for. Check runs
show in the Checks tab of commits and pull requests; they need the App's Checks
permission, and are skipped (with one message per run) while it is missing.
"""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from uuid import UUID

from .api import Circus, skip_while_circus_down
from .github import GitHub
from .github_webhook import repository_slug

ACTIVE_BUILDS = {"pending", "running"}
FINAL = {"success", "failure"}
DESCRIPTION = "Circus jobset evaluation and builds"
SHOWN_JOBS = 30          # jobs listed per section of a check run
OUTPUT_LIMIT = 60000     # GitHub's limit is 65535 characters per output field
SHOWN_LOGS = 3           # failed jobs whose log tail a check run shows
LOG_TAIL_LINES = 25
LOG_TAIL_BYTES = 64 * 1024
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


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


def log_tail(body):
    """The last LOG_TAIL_LINES lines of a build log, without terminal colours."""
    text = ANSI.sub("", body[-LOG_TAIL_BYTES:].decode("utf-8", "replace"))
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-LOG_TAIL_LINES:])


def started(build):
    value = build.get("started_at")
    if not value:
        return "—"
    return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%H:%M UTC")


def shared_note(circus, build, running, queued, origins, dashboard_url):
    """The build of the same derivation that runs, and who else waits for it."""
    other = running[build["drv_path"]]
    evaluation_id = other.get("evaluation_id")
    if evaluation_id not in origins:
        try:
            row = circus.get(f"/evaluations/{evaluation_id}")
            origins[evaluation_id] = f"PR #{row['pr_number']}" if row.get("pr_number") else "a branch push"
        except (HTTPError, KeyError):
            origins[evaluation_id] = "another evaluation"
    where = origins[evaluation_id]
    if dashboard_url and other.get("id"):
        where = f"[{where}]({dashboard_url}/#build/{other['id']})"
    note = f"the same derivation, building for {where} since {started(other)}"
    # Other evaluations' queued builds of this derivation get the same result.
    others = queued[build["drv_path"]] - 1
    if others > 0:
        note += f" · {others} more evaluation{'' if others == 1 else 's'} wait{'s' if others == 1 else ''} for it too"
    return note


def waiting_for(circus, build, running, queued=None, origins=None, dashboard_url=None):
    """Why a queued build has not started yet."""
    if build.get("is_aggregate"):
        return "its constituents"
    if build["drv_path"] in running:
        return shared_note(circus, build, running, queued or Counter(), {} if origins is None else origins,
                           dashboard_url)
    deps = circus.get(f"/builds/{build['id']}/dependencies")
    left = sum(dep["status"] != "succeeded" for dep in deps)
    if left:
        return f"{left} dependenc{'y' if left == 1 else 'ies'}"
    return f"a free worker (ready, priority {build.get('priority', 0)})"


def job_details(circus, builds, tails, queue=None, dashboard_url=None):
    """Notes for queued jobs, and log tails for failed ones (cached in tails).

    queue: (running builds by derivation, queued builds per derivation, evaluation
    origins), read once per sync and shared by every evaluation.
    """
    queued = sorted((b for b in builds if b["status"] == "pending"), key=lambda b: b.get("job_name") or "")
    notes = {}
    if queued:
        if queue is None:
            queue = read_queue(circus)
        running, waiting, origins = queue
        for build in queued[:SHOWN_JOBS]:
            notes[build["id"]] = waiting_for(circus, build, running, waiting, origins, dashboard_url)
    failed = sorted((b for b in builds if b["status"] not in ACTIVE_BUILDS | {"succeeded"}),
                    key=lambda b: b.get("job_name") or "")
    logs = {}
    for build in failed[:SHOWN_LOGS]:
        if build["id"] not in tails:
            try:
                with circus.open(f"/builds/{build['id']}/log") as response:
                    tails[build["id"]] = log_tail(response.read())
            except HTTPError as error:
                error.close()
                if error.code != 404:
                    raise
                tails[build["id"]] = ""
        if tails[build["id"]]:
            logs[build["id"]] = tails[build["id"]]
    return notes, logs


def read_queue(circus):
    running = {build["drv_path"]: build for build in circus.builds("running", limit=10_000)}
    waiting = Counter(build["drv_path"] for build in circus.builds("pending", limit=10_000))
    return running, waiting, {}


def check_run(evaluation, builds, jobset, dashboard_url=None, notes=None, logs=None):
    """The check run body (without head_sha) for an evaluation and its builds.

    notes: what each queued build waits for; logs: the end of failed builds' logs.
    """
    status = evaluation["status"]
    counts = {"succeeded": 0, "failed": 0, "running": 0, "pending": 0}
    for build in builds:
        kind = build["status"] if build["status"] in counts else "failed"
        counts[kind] += 1
    total = len(builds)
    body = {"name": f"circus / {jobset}", "external_id": evaluation["id"]}
    if dashboard_url:
        body["details_url"] = f"{dashboard_url}/#eval/{evaluation['id']}"
    if evaluation.get("superseded_by"):
        body.update(status="completed", conclusion="skipped")
        title = "Superseded by a newer push"
    elif status == "pending":
        body["status"] = "queued"
        title = "Waiting for the evaluator"
    elif status == "running":
        body["status"] = "in_progress"
        done, attrs = evaluation.get("attrs_done"), evaluation.get("attrs_total")
        title = f"Evaluating · {done or 0}/{attrs} attributes" if attrs else "Evaluating"
    elif status != "completed" or evaluation.get("error_message"):
        body.update(status="completed", conclusion="timed_out" if status == "timed_out" else "failure")
        title = "Evaluation timed out" if status == "timed_out" else "Evaluation failed"
    elif counts["running"] or counts["pending"]:
        body["status"] = "in_progress"
        title = f"{counts['succeeded']}/{total} builds succeeded · {counts['running']} running · {counts['pending']} queued"
    else:
        ok = total and counts["succeeded"] == total
        body.update(status="completed", conclusion="success" if ok else "failure")
        title = (f"All {total} builds succeeded" if ok else
                 f"{counts['failed']} of {total} builds failed" if total else "The evaluation produced no builds")
    # GitHub shows the title as the heading already.
    summary = []
    if total:
        summary.append(f"✅ {counts['succeeded']} succeeded · ❌ {counts['failed']} failed · "
                       f"🔄 {counts['running']} running · ⏳ {counts['pending']} queued")
    if evaluation.get("error_message"):
        summary += ["", "```", evaluation["error_message"][:4000], "```"]
    if dashboard_url:
        summary += ["", f"[Open the evaluation on the dashboard]({dashboard_url}/#eval/{evaluation['id']})"]
    notes, logs = notes or {}, logs or {}

    def link(build):
        name = (build.get("job_name") or "job").replace("|", "\\|")
        if dashboard_url and build.get("id"):
            name = f"[{name}]({dashboard_url}/#build/{build['id']})"
        return name

    text = []
    sections = (
        ("Failed jobs", lambda b: b["status"] not in counts or b["status"] == "failed",
         "Status", lambda b: b["status"].replace("_", " ")),
        ("Running jobs", lambda b: b["status"] == "running", "Started", started),
        ("Queued jobs", lambda b: b["status"] == "pending", "Waiting for", lambda b: notes.get(b["id"], "—")),
    )
    for heading, wanted, column, value in sections:
        rows = sorted((b for b in builds if wanted(b)), key=lambda b: b.get("job_name") or "")
        if not rows:
            continue
        text += [f"### {heading}", "", f"| Job | System | {column} |", "| --- | --- | --- |"]
        for build in rows[:SHOWN_JOBS]:
            text.append(f"| {link(build)} | `{build.get('system') or '?'}` | {str(value(build)).replace('|', '\\|')} |")
        if len(rows) > SHOWN_JOBS:
            text.append(f"| … and {len(rows) - SHOWN_JOBS} more | | |")
        text.append("")
        if heading == "Failed jobs":
            for build in rows:
                if build["id"] in logs:
                    text += [f"<details><summary>Log of {link(build)} (last {LOG_TAIL_LINES} lines)</summary>",
                             "", "```", logs[build["id"]].replace("```", "ˋˋˋ"), "```", "", "</details>", ""]
    body["output"] = {"title": title[:250], "summary": "\n".join(summary)[:OUTPUT_LIMIT]}
    if text:
        body["output"]["text"] = "\n".join(text)[:OUTPUT_LIMIT]
    return body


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


def recent_evaluations(circus, horizon):
    """(key, repo, jobset, evaluation) for the newest evaluation of each jobset and commit."""
    cutoff = datetime.now(timezone.utc) - horizon
    jobsets = None
    seen = set()
    for evaluation in circus.items("/evaluations"):
        date = datetime.fromisoformat(evaluation["evaluation_time"].replace("Z", "+00:00"))
        if date < cutoff:
            break
        if evaluation.get("hidden") or not re.fullmatch(r"[0-9a-f]{40}", evaluation["commit_hash"]):
            continue
        if jobsets is None:
            jobsets = github_jobsets(circus)
        owner = jobsets.get(evaluation["jobset_id"])
        if owner is None:
            continue
        repo, jobset = owner
        key = f"{repo}@{evaluation['commit_hash']}/{jobset}"
        if key in seen:
            continue                # an older evaluation of the same commit and jobset
        seen.add(key)
        yield key, repo, jobset, evaluation


def entry(value):
    """A state file entry; older files hold the bare status string."""
    return {"status": value} if isinstance(value, str) else dict(value or {})


def digest(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


class NoChecks(Exception):
    """The App lacks the Checks permission."""


def post_check(github, repo, commit, body, known):
    """Create or update the check run; returns its id."""
    try:
        if known.get("check"):
            github.request(repo, f"check-runs/{known['check']}", "PATCH", body)
            return known["check"]
        created = github.request(repo, "check-runs", "POST", {**body, "head_sha": commit})
        return created["id"]
    except HTTPError as error:
        error.close()
        if error.code == 403:
            raise NoChecks() from None
        if error.code == 404 and known.get("check"):
            known.pop("check")     # deleted on GitHub: create it anew next time
        raise


def sync(circus, github, state_file, horizon, dashboard_url=None, checks=False, check_horizon=timedelta(hours=6)):
    try:
        old = {key: entry(value) for key, value in json.loads(state_file.read_text()).items()}
    except FileNotFoundError:
        old = {}
    current = {}
    failed = False
    # A finished build's log does not change: its tail is fetched once.
    tails_file = state_file.with_name(state_file.stem + "-log-tails.json")
    try:
        tails = json.loads(tails_file.read_text())
    except (FileNotFoundError, ValueError):
        tails = {}
    shown = set()
    queue = None
    check_cutoff = datetime.now(timezone.utc) - check_horizon
    for key, repo, jobset, evaluation in recent_evaluations(circus, horizon):
        commit = evaluation["commit_hash"]
        known = old.get(key, {})
        settled = evaluation["status"] not in {"pending", "running"}
        recent = datetime.fromisoformat(evaluation["evaluation_time"].replace("Z", "+00:00")) >= check_cutoff
        # New check runs only for recent pushes, so granting the permission does not
        # flood older commits; existing ones keep being updated.
        wants_check = checks and (recent or bool(known.get("check")))
        # The commit status duplicates the check run, so it is only posted where there is
        # no check run, and kept up to date where one was posted before.
        wants_status = (not evaluation.get("pr_number") and not evaluation.get("superseded_by")
                        and (not wants_check or known.get("status") not in {None, *FINAL}))
        status_done = not wants_status or known.get("status") in FINAL
        check_done = not wants_check or known.get("check_final")
        if settled and status_done and check_done:
            current[key] = known        # final everywhere: its builds are not read again
            continue
        builds = list(circus.items("/builds", evaluation_id=evaluation["id"]))
        record = dict(known)
        if wants_check:
            try:
                if queue is None and any(build["status"] == "pending" for build in builds):
                    queue = read_queue(circus)
                notes, logs = job_details(circus, builds, tails, queue, dashboard_url)
            except (OSError, URLError, ValueError, KeyError) as error:
                print(f"Could not read job details for {key}: {type(error).__name__}", file=sys.stderr)
                notes, logs = {}, {}
            shown.update(build["id"] for build in builds)
            body = check_run(evaluation, builds, jobset, dashboard_url, notes, logs)
            if known.get("digest") != digest(body) or known.get("evaluation") != evaluation["id"]:
                if known.get("evaluation") not in {None, evaluation["id"]}:
                    record.pop("check", None)   # a re-evaluation gets a check run of its own
                try:
                    record["check"] = post_check(github, repo, commit, body, record)
                    record.update(digest=digest(body), evaluation=evaluation["id"],
                                  check_final=body["status"] == "completed")
                except NoChecks:
                    print("The GitHub App lacks the Checks permission; skipping check runs", file=sys.stderr)
                    checks = False
                    wants_status = not evaluation.get("pr_number") and not evaluation.get("superseded_by")
                except (OSError, URLError, ValueError, KeyError) as error:
                    print(f"Could not update the check run for {key}: {type(error).__name__}", file=sys.stderr)
                    failed = True
        state = jobset_state(evaluation, builds) if wants_status else None
        if state is not None and known.get("status") != state:
            body = {"state": state, "description": DESCRIPTION, "context": f"circus/jobset/{jobset}"}
            if dashboard_url:
                body["target_url"] = f"{dashboard_url}/#eval/{evaluation['id']}"
            try:
                github.request(repo, f"statuses/{commit}", "POST", body)
                record["status"] = state
            except (OSError, URLError, ValueError, KeyError) as error:
                if isinstance(error, HTTPError):
                    error.close()
                print(f"Could not post circus/jobset/{jobset} for {repo}@{commit[:7]}: {type(error).__name__}",
                      file=sys.stderr)
                failed = True
        if record:
            current[key] = record
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(current))
    temp.replace(state_file)
    temp = tails_file.with_suffix(".tmp")
    temp.write_text(json.dumps({key: value for key, value in tails.items() if key in shown}))
    temp.replace(tails_file)
    return int(failed)


@skip_while_circus_down
def main():
    parser = ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--dashboard-url", help="Circus Extras origin the statuses and checks link to")
    parser.add_argument("--checks", action="store_true", help="Also keep a check run per jobset and commit")
    parser.add_argument("--history-hours", type=int, default=72)
    parser.add_argument("--check-hours", type=int, default=6, help="Create check runs only for pushes this recent")
    args = parser.parse_args()
    return sync(
        Circus(args.circus_url, args.api_key_file),
        GitHub(args.github_token_file),
        args.state_file,
        timedelta(hours=args.history_hours),
        args.dashboard_url.rstrip("/") if args.dashboard_url else None,
        checks=args.checks,
        check_horizon=timedelta(hours=args.check_hours),
    )


if __name__ == "__main__":
    raise SystemExit(main())
