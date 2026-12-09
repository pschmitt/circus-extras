"""Aggregate the stock Circus API into one dashboard snapshot."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic, time
from urllib.error import HTTPError

from .api import held

EVALUATIONS = 24
HISTORY_PAGE = 24
HISTORY = 10
# Evaluations read per jobset to find HISTORY real runs: a busy repository's newest ones
# are mostly pushes cancelled before they ran, which are dropped before their summaries
# are fetched. (Circus marks finished evaluations superseded too; those count.)
HISTORY_SCAN = 150
MAX_JOBS = 600
SIBLING_SCAN = 1000  # evaluations read back per jobset for a commit's siblings
SIBLING_SLACK = 86400  # seconds a sibling evaluation may be older than the one asked for
JOBSET_TTL = 300
HISTORY_TTL = 60
HELD_SCAN = 2000   # queued builds checked for held ones
OVERVIEW_TTL = 5    # seconds one Circus overview serves every viewer of its kind
QUICK_TTL = 60      # seconds an overview may be old for the first frame, which the next replaces
ROLE_TTL = 30       # seconds a session's role is trusted before asking Circus again
SUMMARY_CACHE = 4096
FETCHERS = 8        # parallel Circus requests while computing repository history
LOG_SEARCH = 400
JOB_LIST = {"run": 300, "queued": 300, "fail": 200, "ok": 100}
# The build statuses behind each state of the jobs view.
JOB_STATUSES = {
    "run": ("running",),
    "queued": ("pending",),
    "ok": ("succeeded",),
    "fail": (
        "failed", "dependency_failed", "failed_with_output", "timeout", "cached_failure",
        "unsupported_system", "log_limit_exceeded", "nar_size_limit_exceeded", "non_deterministic", "oom_killed",
    ),
}

OK = {"succeeded"}
WAITING = {"pending", "running"}
SKIPPED = {"cancelled", "aborted"}


PROGRESS_KEEP = 64      # evaluations whose attribute progress is remembered
PROGRESS_SAMPLES = 120  # samples kept per evaluation

def timestamp(value):
    """Parse an RFC 3339 timestamp from Circus into epoch seconds."""
    if not value:
        return None
    value = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    return datetime.fromisoformat(value).timestamp()


def state(status):
    status = (status or "").lower()
    if status in OK:
        return "ok"
    if status in WAITING:
        return "run" if status == "running" else "queued"
    if status in SKIPPED:
        return "skip"
    return "fail"


def job(build):
    return {
        "id": build["id"],
        "name": build["job_name"],
        "status": build["status"],
        "state": state(build["status"]),
        "system": build.get("system") or "",
        "started": timestamp(build.get("started_at")),
        "completed": timestamp(build.get("completed_at")),
        "aggregate": bool(build.get("is_aggregate")),
        "error": (build.get("error_message") or "")[:300],
        "log": has_log(build),
        "warnings": warnings(build),
        # The worker that built it (none when the output came from a cache).
        "agent": build.get("agent_machine_id"),
        # Queued until its pull request is approved: "arm" or "kvm" runners only.
        "held": held(build),
    }


LOGS_DIR = None   # Circus's build log directory, when the dashboard may read it


def has_log(build):
    """Whether the dashboard can show a log for a finished build: None while it runs.

    A build whose output came from another build (the same derivation) points log_path at
    that build's log, which Circus stops serving once that build is pruned; the dashboard
    reads the file itself when it may (LOGS_DIR). Without a log_path there is none here.
    """
    if build["status"] in {"pending", "running"}:
        return None
    path = build.get("log_path")
    if not path:
        return False
    if build["id"] in path:
        return True
    return bool(LOGS_DIR) and os.path.dirname(path) == str(LOGS_DIR).rstrip("/") and os.access(path, os.R_OK)


# Warnings in a build log, counted as Circus's own log view counts them: nix messages
# at the warning level, and build output lines that start with "warning:" or "warn:"
# or contain " warning:".
WARN_SCAN_LIMIT = 32 * 1024 * 1024   # bytes of one log that are scanned
WARN_CACHE = 20000                   # finished builds whose count is remembered
WARN_CANDIDATE = re.compile(rb"(?im)^.*warn.*$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
warning_counts = {}


def warning_line(text):
    text = ANSI.sub("", text).strip().lower()
    return text.startswith(("warning:", "warn:")) or " warning:" in text


def count_warnings(body):
    """The number of warnings in a build log's text bytes."""
    count = 0
    # Most lines say nothing about warnings: only the few that mention one are parsed.
    for match in WARN_CANDIDATE.finditer(body):
        line = match[0].decode("utf-8", "replace").rstrip("\r")
        if not line.startswith("@nix "):
            count += warning_line(line)
            continue
        try:
            event = json.loads(line[5:])
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("action") == "msg":
            count += event.get("level") == 1
        elif event.get("action") == "result" and event.get("type") in {101, 107}:
            fields = event.get("fields") or []
            count += bool(fields) and isinstance(fields[0], str) and warning_line(fields[0])
    return count


def warnings(build):
    """How many warnings a finished build logged, or None when it logged none of its own.

    Circus does not report warnings, so the dashboard counts them in the log files in
    LOGS_DIR, once per build: a finished build's log does not change. A build whose output
    Circus reused points log_path at the log of the earlier build that produced it; those
    warnings are that build's, possibly from an older configuration, and are not counted.
    """
    if build["status"] in {"pending", "running"} or not LOGS_DIR:
        return None
    if build["id"] not in (build.get("log_path") or ""):
        return None
    if build["id"] in warning_counts:
        return warning_counts[build["id"]]
    path = build.get("log_path")
    count = None
    if path:
        try:
            file = Path(path).resolve()
            if file.parent == Path(LOGS_DIR).resolve() and file.is_file():
                with file.open("rb") as handle:
                    count = count_warnings(decompress_log(handle.read(WARN_SCAN_LIMIT)))
        except Exception:   # unreadable, or a compressed log cut off at the limit
            count = None
    while len(warning_counts) >= WARN_CACHE:
        warning_counts.pop(next(iter(warning_counts)), None)
    warning_counts[build["id"]] = count
    return count


def decompress_log(body):
    """A build log as a binary cache stores it (zstd, bzip2, xz, gzip or plain) as text bytes."""
    if body.startswith(b"\x28\xb5\x2f\xfd"):
        from compression import zstd
        return zstd.decompress(body)
    if body.startswith(b"BZh"):
        import bz2
        return bz2.decompress(body)
    if body.startswith(b"\xfd7zXZ\x00"):
        import lzma
        return lzma.decompress(body)
    if body.startswith(b"\x1f\x8b"):
        import gzip
        return gzip.decompress(body)
    return body


def summarize(evaluation, jobs):
    counts = {"ok": 0, "fail": 0, "run": 0, "queued": 0, "skip": 0, "warn": 0, "held": 0}
    for row in jobs:
        counts[row["state"]] += 1
        counts["warn"] += bool(row.get("warnings"))
        counts["held"] += bool(row.get("held"))
    eval_status = evaluation["status"]
    started = [row["started"] for row in jobs if row["started"]]
    completed = [row["completed"] for row in jobs if row["completed"]]
    begin = timestamp(evaluation.get("started_at")) or timestamp(evaluation.get("evaluation_time"))
    if started:
        begin = min([begin, *started]) if begin else min(started)
    finished = eval_status not in {"pending", "running"} and not counts["run"] and not counts["queued"]
    if eval_status in {"failed", "timed_out"} or counts["fail"]:
        result = "fail"
    elif not finished:
        result = "run"
    elif eval_status == "cancelled":
        result = "skip"
    else:
        result = "ok"
    end = max(completed) if completed else timestamp(evaluation.get("finished_at"))
    duration = round(end - begin) if finished and begin and end and end >= begin else None
    return {"result": result, "finished": finished, "duration": duration, "counts": counts}


class Board:
    def __init__(self, circus):
        self.circus = circus
        self.lock = Lock()
        self.jobsets = {}
        self.jobsets_at = 0
        self.summaries = {}
        self.history = {}
        self.finished_jobs = {}
        self.owners = {}
        self.overviews = {}                                  # admin? -> (time, overview)
        self.skipped = {}                                    # admin? -> (time, cancelled + aborted builds)
        self.fetching = {False: Lock(), True: Lock()}
        self.roles = {}                                      # session cookie -> (time, admin?)
        self.computing_history = Lock()
        self.progress = {}                                   # evaluation id -> [[time, done, total], ...]
        self.held_counts = {}                                # admin? -> (time, held builds)

    def admin(self, cookie):
        """Whether the session belongs to an admin; raises when Circus rejects it.

        The service key (cookie None) reads as a non-admin, like the read-only
        key it is. Every session is checked with Circus before it gets a shared
        overview, so a signed-out visitor never sees one.
        """
        if cookie is None:
            return False
        with self.lock:
            known = self.roles.get(cookie)
        if known and monotonic() - known[0] < ROLE_TTL:
            return known[1]
        admin = self.circus.get("/me", cookie=cookie).get("role") == "admin"
        with self.lock:
            if len(self.roles) > 256:
                self.roles.clear()
            self.roles[cookie] = (monotonic(), admin)
        return admin

    def overview(self, cookie, quick=False):
        """Circus's operator overview, shared for a few seconds by viewers of the same kind.

        Circus computes it from every build each time, which takes a second warm
        and many cold. Admins also see hidden projects, so they get their own
        copy. quick=True is for a first frame that the next one replaces: it
        takes an older overview, and for an admin the non-admin one, a subset.
        """
        admin = self.admin(cookie)
        kinds = (admin, False) if quick and admin else (admin,)
        fresh = QUICK_TTL if quick else OVERVIEW_TTL
        with self.lock:
            for kind in kinds:
                cached = self.overviews.get(kind)
                if cached and monotonic() - cached[0] < fresh:
                    return cached[1]
        with self.fetching[admin]:
            with self.lock:
                cached = self.overviews.get(admin)
            if cached and monotonic() - cached[0] < OVERVIEW_TTL:
                return cached[1]  # another request fetched it while this one waited
            overview = self.circus.get("/operator/overview", cookie=cookie)
            with self.lock:
                self.overviews[admin] = (monotonic(), overview)
            return overview

    def held_total(self, cookie):
        """Queued builds across Circus that wait for pull request approval, not a worker."""
        admin = self.admin(cookie)
        with self.lock:
            cached = self.held_counts.get(admin)
        if cached and monotonic() - cached[0] < OVERVIEW_TTL:
            return cached[1]
        count = sum(bool(held(row)) for row in self.page("/builds", cookie, HELD_SCAN, status="pending"))
        with self.lock:
            self.held_counts[admin] = (monotonic(), count)
        return count

    def page(self, path, cookie, limit, **params):
        rows = []
        while len(rows) < limit:
            page = self.circus.get(path, cookie=cookie, offset=len(rows), limit=min(200, limit - len(rows)), **params)
            rows.extend(page["items"])
            if not page["items"] or len(rows) >= page["total"]:
                break
        return rows

    def jobset_map(self, projects, cookie):
        with self.lock:
            fresh = monotonic() - self.jobsets_at < JOBSET_TTL
            known = {row["project_id"] for row in self.jobsets.values()}
            if fresh and {project["id"] for project in projects} <= known:
                return self.jobsets
        urls = {row["id"]: row.get("repository_url") or "" for row in self.page("/projects", cookie, 200)}
        jobsets = {}
        for project in projects:
            for row in self.page(f"/projects/{project['id']}/jobsets", cookie, 200):
                jobsets[row["id"]] = {
                    "project_id": project["id"],
                    "project": project["name"],
                    "jobset": row["name"],
                    "repo_url": urls.get(project["id"], ""),
                    "expression": row.get("nix_expression"),
                    "branch": row.get("branch") or row.get("branch_pattern"),
                    "systems": row.get("systems") or [],
                    "interval": row.get("check_interval"),
                    "state": row.get("state") or ("enabled" if row.get("enabled", True) else "disabled"),
                    "trigger": row.get("trigger_mode"),
                    "flake": row.get("flake_mode"),
                }
        with self.lock:
            self.jobsets = jobsets
            self.jobsets_at = monotonic()
        return jobsets

    def builds(self, evaluation, cookie):
        jobs = [job(row) for row in self.page("/builds", cookie, MAX_JOBS, evaluation_id=evaluation["id"])]
        jobs.sort(key=lambda row: (row["aggregate"], row["name"]))
        return jobs

    def summary(self, evaluation, cookie):
        with self.lock:
            cached = self.summaries.get(evaluation["id"])
        if cached:
            return cached
        result = summarize(evaluation, self.builds(evaluation, cookie))
        if result["finished"]:
            with self.lock:
                if len(self.summaries) >= SUMMARY_CACHE:
                    self.summaries.pop(next(iter(self.summaries)))
                self.summaries[evaluation["id"]] = result
        return result

    def track_progress(self, row):
        """Samples of an evaluation's attribute count, kept while the dashboard watches it.

        Circus keeps no evaluation log; these samples let the log pane draw a timeline
        of an evaluation, also for a page opened halfway through it.
        """
        done, total = row.get("attrs_done"), row.get("attrs_total")
        evaluating = row["status"] in {"pending", "running"}
        with self.lock:
            samples = self.progress.get(row["id"])
            if samples is None and not evaluating:
                return None
            if samples is None:
                samples = self.progress[row["id"]] = []
                while len(self.progress) > PROGRESS_KEEP:
                    self.progress.pop(next(iter(self.progress)))
            if done is not None and (not samples or samples[-1][1:] != [done, total]):
                samples.append([round(time(), 1), done, total])
                if len(samples) > PROGRESS_SAMPLES:
                    del samples[1:len(samples) - PROGRESS_SAMPLES + 1]   # keep the first one
            return [list(sample) for sample in samples]

    def evaluation(self, row, jobsets, cookie):
        owner = jobsets.get(row["jobset_id"], {})
        with self.lock:
            jobs = self.finished_jobs.get(row["id"])
        if jobs is None:
            jobs = self.builds(row, cookie)
        summary = summarize(row, jobs)
        if summary["finished"]:
            with self.lock:
                if len(self.finished_jobs) >= 8 * EVALUATIONS:
                    self.finished_jobs.pop(next(iter(self.finished_jobs)))
                self.finished_jobs[row["id"]] = jobs
        return {
            "id": row["id"],
            "commit": row["commit_hash"],
            "subject": (row.get("commit_subject") or "")[:200],
            "project_id": owner.get("project_id"),
            "project": owner.get("project", ""),
            "jobset": owner.get("jobset", ""),
            "repo_url": owner.get("repo_url", ""),
            "pr": row.get("pr_number"),
            "branch": row.get("pr_head_branch") or (row.get("source_scope") or "").removeprefix("branch:"),
            "time": timestamp(row.get("evaluation_time")),
            "status": row["status"],
            "attrs_done": row.get("attrs_done"),
            "attrs_total": row.get("attrs_total"),
            "started": timestamp(row.get("started_at")),
            "ended": timestamp(row.get("finished_at")),
            "superseded_by": row.get("superseded_by"),
            "progress": self.track_progress(row),
            "error": (row.get("error_message") or "")[:300],
            "jobs": jobs,
            **summary,
        }

    def repo_history(self, projects, jobsets, cookie):
        key = frozenset(project["id"] for project in projects)
        with self.lock:
            cached = self.history.get(key)
        if cached and monotonic() - cached[0] < HISTORY_TTL:
            return cached[1]
        # One computation at a time: the background refresh and a page load
        # after a restart would otherwise both send hundreds of requests.
        with self.computing_history:
            with self.lock:
                cached = self.history.get(key)
            if cached and monotonic() - cached[0] < HISTORY_TTL:
                return cached[1]
            return self.compute_history(key, projects, jobsets, cookie)

    def compute_history(self, key, projects, jobsets, cookie):
        wanted = [(jobset_id, owner) for jobset_id, owner in jobsets.items() if owner["project_id"] in key]
        with ThreadPoolExecutor(FETCHERS) as pool:
            listed = pool.map(
                lambda item: self.circus.get("/evaluations", cookie=cookie, jobset_id=item[0], limit=HISTORY_SCAN)["items"],
                wanted,
            )
            by_project = {}
            for (jobset_id, owner), rows in zip(wanted, listed):
                real = [
                    row for row in rows
                    if row.get("pr_number") is None and not row.get("hidden")
                    and row.get("status") != "cancelled"
                ]
                # Newest first: only the runs that can be shown get a summary.
                real.sort(key=lambda row: row["evaluation_time"], reverse=True)
                by_project.setdefault(owner["project_id"], []).extend(real[:HISTORY + 2])
            # Summaries in parallel; running evaluations are not cached, so keep them here.
            rows = [row for group in by_project.values() for row in group]
            summaries = dict(zip((row["id"] for row in rows), pool.map(lambda row: self.summary(row, cookie), rows)))
        repos = []
        for project in projects:
            # A push is evaluated once per jobset (x86_64, aarch64, ...): one run per commit.
            commits = {}
            for row in sorted(by_project.get(project["id"], []), key=lambda row: row["evaluation_time"]):
                commits.setdefault(row["commit_hash"], []).append(row)
            runs = []
            for commit, group in commits.items():
                group_summaries = [summaries[row["id"]] for row in group]
                results = {summary["result"] for summary in group_summaries}
                if results == {"skip"}:
                    continue
                result = next(r for r in ("fail", "run", "ok", "skip") if r in results)
                durations = [summary["duration"] for summary in group_summaries]
                runs.append({
                    "id": group[0]["id"],
                    "commit": commit,
                    "time": timestamp(group[0]["evaluation_time"]),
                    "result": result,
                    "duration": max(durations) if None not in durations else None,
                    "jobsets": len(group),
                })
            runs = runs[-HISTORY:]
            done = [run for run in runs if run["result"] in {"ok", "fail"}]
            passed = sorted(run["duration"] for run in done if run["result"] == "ok" and run["duration"] is not None)
            url = next((owner.get("repo_url", "") for owner in jobsets.values() if owner["project_id"] == project["id"]), "")
            repos.append({
                "id": project["id"],
                "name": project["name"],
                "url": url,
                "runs": runs,
                "median": passed[len(passed) // 2] if passed else None,
                "pass_rate": round(100 * sum(run["result"] == "ok" for run in done) / len(done)) if done else None,
            })
        repos.sort(key=lambda repo: -(repo["runs"][-1]["time"] if repo["runs"] else 0))
        with self.lock:
            self.history = {key: (monotonic(), repos)}
        return repos

    def sibling_evaluation(self, row, jobset_id, cookie=None):
        """The newest evaluation of row's commit and pull request in another jobset, or None.

        Circus cannot filter evaluations by commit and lists them newest
        first, so read back page by page. A busy repository soon pushes an
        older pull request's evaluations past any fixed window; the jobsets of
        one push are evaluated within minutes of each other, so stop once the
        rows are a day older than row (or after SIBLING_SCAN rows).
        """
        start = timestamp(row.get("evaluation_time"))
        cutoff = None if start is None else start - SIBLING_SLACK
        offset = 0
        while offset < SIBLING_SCAN:
            page = self.circus.get("/evaluations", cookie=cookie, jobset_id=jobset_id, offset=offset, limit=100)
            items = page["items"]
            for other in items:
                if other["commit_hash"] == row["commit_hash"] and other.get("pr_number") == row.get("pr_number"):
                    return other
                when = timestamp(other.get("evaluation_time"))
                if cutoff is not None and when is not None and when < cutoff:
                    return None
            offset += len(items)
            if not items or offset >= page["total"]:
                return None
        return None

    def evaluation_detail(self, evaluation_id, cookie=None):
        """An evaluation and its sibling jobsets' evaluations of the same commit."""
        row = self.circus.get(f"/evaluations/{evaluation_id}", cookie=cookie)
        with self.lock:
            jobsets = self.jobsets
        if row["jobset_id"] not in jobsets:
            overview = self.overview(cookie)
            jobsets = self.jobset_map([{"id": r["id"], "name": r["name"]} for r in overview["projects"]], cookie)
        project = jobsets.get(row["jobset_id"], {}).get("project_id")
        rows = [row]
        for jobset_id, owner in jobsets.items():
            if jobset_id == row["jobset_id"] or owner["project_id"] != project:
                continue
            sibling = self.sibling_evaluation(row, jobset_id, cookie)
            if sibling is not None:
                rows.append(sibling)
        return [self.evaluation(other, jobsets, cookie) for other in rows]

    def pull_request_evaluations(self, evaluation_id):
        """[(evaluation, jobset name)]: this one and each sibling jobset's newest
        evaluation of the same commit and pull request, read with the service key."""
        row = self.circus.get(f"/evaluations/{evaluation_id}")
        with self.lock:
            jobsets = self.jobsets
        if row["jobset_id"] not in jobsets:
            overview = self.overview(None)
            jobsets = self.jobset_map([{"id": r["id"], "name": r["name"]} for r in overview["projects"]], None)
        project = jobsets.get(row["jobset_id"], {}).get("project_id")
        rows = [(row, jobsets.get(row["jobset_id"], {}).get("jobset", ""))]
        for jobset_id, owner in jobsets.items():
            if jobset_id == row["jobset_id"] or owner["project_id"] != project:
                continue
            sibling = self.sibling_evaluation(row, jobset_id)
            if sibling is not None:
                rows.append((sibling, owner["jobset"]))
        return rows

    def raw_builds(self, evaluation_id):
        """An evaluation's builds as Circus returns them, read with the service key."""
        return self.page("/builds", None, MAX_JOBS, evaluation_id=evaluation_id)

    def owner(self, evaluation_id, cookie):
        """Commit, project and jobset of an evaluation (immutable, so cached)."""
        with self.lock:
            cached = self.owners.get(evaluation_id)
        if cached:
            return cached
        row = self.circus.get(f"/evaluations/{evaluation_id}", cookie=cookie)
        with self.lock:
            jobsets = self.jobsets
        if row["jobset_id"] not in jobsets:
            overview = self.overview(cookie)
            jobsets = self.jobset_map([{"id": r["id"], "name": r["name"]} for r in overview["projects"]], cookie)
        owner = jobsets.get(row["jobset_id"], {})
        result = {
            "id": row["id"],
            "commit": row["commit_hash"],
            "subject": (row.get("commit_subject") or "")[:200],
            "project_id": owner.get("project_id"),
            "project": owner.get("project", ""),
            "jobset": owner.get("jobset", ""),
            "repo_url": owner.get("repo_url", ""),
            "pr": row.get("pr_number"),
            "branch": row.get("pr_head_branch") or (row.get("source_scope") or "").removeprefix("branch:"),
            "time": timestamp(row.get("evaluation_time")),
        }
        with self.lock:
            if len(self.owners) >= SUMMARY_CACHE:
                self.owners.pop(next(iter(self.owners)))
            self.owners[evaluation_id] = result
        return result

    def jobs(self, wanted, cookie=None):
        """Builds in one state across all of Circus, newest first, each with its evaluation."""
        limit = JOB_LIST[wanted]
        rows, total = [], 0
        for status in JOB_STATUSES[wanted]:
            page = self.circus.get("/builds", cookie=cookie, status=status, offset=0, limit=min(200, limit))
            total += page["total"]
            rows.extend(page["items"])
            if len(page["items"]) < page["total"] and page["total"] > 200 and limit > 200:
                rows.extend(self.circus.get("/builds", cookie=cookie, status=status, offset=200, limit=limit - 200)["items"])
        rows.sort(key=lambda row: row.get("started_at") or row.get("created_at") or "", reverse=True)
        rows = rows[:limit]
        entries = []
        for row in rows:
            try:
                owner = self.owner(row["evaluation_id"], cookie)
            except (KeyError, ValueError):
                owner = {"id": row.get("evaluation_id"), "commit": "", "project": "", "jobset": ""}
            entries.append({"job": job(row), "evaluation": owner})
        return {"state": wanted, "total": total, "shown": len(entries), "jobs": entries}

    def workers(self, overview, cookie):
        """Every worker with the builds running on it.

        The overview lists only a few workers and no machine ids; admins (the
        viewer's Circus session, or an admin key) get the full session list.
        """
        try:
            sessions = self.circus.get("/admin/builders/sessions", cookie=cookie)
        except HTTPError as error:
            error.close()
            if error.code not in {401, 403, 404}:
                raise
            return False, [
                {"name": row["name"], "system": row["system"], "status": row["status_text"],
                 "jobs": row["current_jobs"], "max_jobs": row["max_jobs"], "running": []}
                for row in overview["workers"]
            ]
        assigned = {}
        for row in self.page("/builds", cookie, 400, status="running"):
            if not row.get("agent_machine_id"):
                continue
            try:
                owner = self.owner(row["evaluation_id"], cookie)
            except (HTTPError, KeyError, ValueError):
                owner = {"id": row.get("evaluation_id"), "commit": "", "project": "", "jobset": ""}
            assigned.setdefault(row["agent_machine_id"], []).append({"job": job(row), "evaluation": owner})
        workers = []
        for session in sessions:
            running = assigned.get(session["machine_id"], [])
            # A disconnected session keeps the job counter it had when it vanished;
            # only builds Circus still assigns to it count then.
            connected = bool(session.get("connected"))
            jobs = max(session.get("current_jobs") or 0, len(running)) if connected else len(running)
            workers.append({
                "name": session["name"],
                "machine_id": session["machine_id"],
                "system": ", ".join(session.get("systems") or []) or "unknown",
                "status": "offline" if not connected else "busy" if jobs else "idle",
                "connected": connected,
                "jobs": jobs,
                "max_jobs": session.get("max_jobs") or 0,
                "cpus": session.get("cpu_count"),
                "load": session.get("load1"),
                "mem_used": session.get("mem_used"),
                "mem_total": session.get("mem_total"),
                "last_seen": timestamp(session.get("last_seen")),
                "succeeded": session.get("builds_succeeded"),
                "failed": session.get("builds_failed"),
                "running": sorted(running, key=lambda entry: entry["job"]["started"] or 0),
            })
        return True, workers

    def search(self, query, cookie=None, limit=25):
        """Builds anywhere in Circus whose job name contains query, newest first."""
        query = query.strip()[:120]
        if len(query) < 2:
            return {"query": query, "jobs": []}
        rows = self.circus.get("/builds", cookie=cookie, job_name=query, offset=0, limit=limit)["items"]
        entries = []
        for row in rows:
            try:
                owner = self.owner(row["evaluation_id"], cookie)
            except (HTTPError, KeyError, ValueError):
                owner = {"id": row.get("evaluation_id"), "commit": "", "project": "", "jobset": ""}
            entries.append({"job": job(row), "evaluation": owner})
        return {"query": query, "jobs": entries}

    def older(self, cookie=None, offset=0, limit=HISTORY_PAGE, project=None):
        """A page of evaluations further back, for all of Circus or one project, newest first."""
        limit = max(1, min(limit, 60))
        offset = max(0, offset)
        with self.lock:
            jobsets = self.jobsets
        if not jobsets:
            overview = self.overview(cookie)
            jobsets = self.jobset_map([{"id": r["id"], "name": r["name"]} for r in overview["projects"]], cookie)
        if project:
            rows = []
            for jobset_id, owner in jobsets.items():
                if owner["project_id"] == project:
                    rows.extend(self.page("/evaluations", cookie, offset + limit + 1, jobset_id=jobset_id))
            rows.sort(key=lambda row: row["evaluation_time"], reverse=True)
            page, more = rows[offset : offset + limit], len(rows) > offset + limit
        else:
            result = self.circus.get("/evaluations", cookie=cookie, offset=offset, limit=limit)
            page, more = result["items"], offset + len(result["items"]) < result["total"]
        return {
            "offset": offset,
            "project": project,
            "more": more,
            "evaluations": [self.evaluation(row, jobsets, cookie) for row in page],
        }

    def log_source(self, build_id, cookie=None):
        """A build whose log covers build_id: itself, or the build that produced its cached output.

        A build that was substituted from the cache has no log of its own. The
        newest earlier build of the same derivation with a log produced it; failing
        that, the newest build of the same job with a log is the next best thing.
        """
        build = self.circus.get(f"/builds/{build_id}", cookie=cookie)
        if build.get("log_path"):
            return {"id": build["id"], "kind": "own"}
        params = {"job_name": build["job_name"]}
        if build.get("system"):
            params["system"] = build["system"]
        rows = self.page("/builds", cookie, LOG_SEARCH, **params)
        candidates = [
            row for row in rows
            if row["job_name"] == build["job_name"] and row["id"] != build["id"] and row.get("log_path")
        ]
        match = next((row for row in candidates if row["drv_path"] == build["drv_path"]), None)
        kind = "same_derivation"
        if match is None and candidates:
            match, kind = candidates[0], "same_job"
        if match is None:
            return None
        return {
            "id": match["id"],
            "kind": kind,
            "status": match["status"],
            "state": state(match["status"]),
            "evaluation_id": match.get("evaluation_id"),
            "completed": timestamp(match.get("completed_at")),
        }

    def skipped_builds(self, cookie):
        """Cancelled and aborted builds, which Circus's overview does not count; None when unavailable.

        Cached like the overview, per kind of viewer, so a dashboard refresh costs no extra requests.
        """
        admin = self.admin(cookie)
        with self.lock:
            cached = self.skipped.get(admin)
        if cached and monotonic() - cached[0] < OVERVIEW_TTL * 6:
            return cached[1]
        try:
            count = sum(self.circus.get("/builds", cookie=cookie, status=status, limit=1)["total"]
                        for status in sorted(SKIPPED))
        except (OSError, ValueError, KeyError):
            count = None
        with self.lock:
            self.skipped[admin] = (monotonic(), count)
        return count

    def cached_history(self, projects):
        """Repository history from the cache, however old, or None."""
        key = frozenset(project["id"] for project in projects)
        with self.lock:
            cached = self.history.get(key)
        return cached[1] if cached else None

    def snapshot(self, cookie=None, history=True):
        """The board; history=False skips (re)computing repository history for a quick first frame."""
        overview = self.overview(cookie, quick=not history)
        projects = [{"id": row["id"], "name": row["name"]} for row in overview["projects"]]
        jobsets = self.jobset_map(projects, cookie)
        evaluations = self.circus.get("/evaluations", cookie=cookie, limit=EVALUATIONS)["items"]
        complete, workers = self.workers(overview, cookie)
        total = overview["total_builds"]
        finished = total - overview["running_builds"] - overview["pending_builds"]
        skipped = self.skipped_builds(cookie)
        ran = finished - skipped if skipped is not None else 0
        return {
            "totals": {
                "total": total,
                "succeeded": overview["completed_builds"],
                "failed": overview["failed_builds"],
                "running": overview["running_builds"],
                "queued": overview["pending_builds"],
                "held": self.held_total(cookie),
                "success_rate": round(100 * overview["completed_builds"] / finished) if finished > 0 else None,
                "skipped": skipped,
                "ran_rate": round(1000 * overview["completed_builds"] / ran) / 10 if ran else None,
                "workers_online": overview["worker_online"],
                "workers_total": overview["worker_total"],
            },
            "workers": workers,
            "workers_complete": complete,
            "evaluations": [self.evaluation(row, jobsets, cookie) for row in evaluations],
            "repos": self.repo_history(projects, jobsets, cookie) if history else self.cached_history(projects),
            "jobsets": [{"id": key, **{field: value for field, value in row.items() if field != "repo_url"}}
                        for key, row in jobsets.items()],
            "refreshed_at": overview.get("refreshed_at"),
        }
