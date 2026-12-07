"""Read-only client for the Circus API."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from http.client import RemoteDisconnected
import json
from pathlib import Path
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Waits between attempts while Circus is down: a restart (with its declarative
# bootstrap) usually takes 10 to 30 seconds.
RETRY_DELAYS = (1, 2, 4, 8, 15)
# Queued builds read for a scaling decision, oldest first.
QUEUE_ROWS = 2000
GATEWAY_ERRORS = {502, 503, 504}


def held(build):
    """Why a queued build waits for approval rather than for a worker, or None.

    The worker policy (ops/arm-assignment.sql) keeps unapproved pull requests
    off the GitHub ARM and KVM runners. Their queued builds carry a block
    feature that no worker offers, so they stay queued until the pull request
    is approved (an author on the allowlist) or forced for its commit.
    """
    if build.get("status") != "pending":
        return None
    features = set(build.get("required_features") or ())
    if build.get("system") == "aarch64-linux" and "circus-extras-block-native-arm" in features:
        return "arm"
    if "kvm" in features and "circus-extras-block-native-kvm" in features:
        return "kvm"
    return None


class CircusUnavailable(Exception):
    """Circus did not answer, even after waiting for it."""


def unavailable(error):
    """Whether ERROR means Circus is down or restarting, not that the request was wrong."""
    if isinstance(error, HTTPError):
        return error.code in GATEWAY_ERRORS
    if isinstance(error, URLError):
        return isinstance(error.reason, (ConnectionError, TimeoutError, OSError))
    return isinstance(error, (ConnectionError, TimeoutError, RemoteDisconnected))


def skip_while_circus_down(main):
    """For timer jobs: a run that cannot reach Circus is skipped, not failed; the timer runs it again."""
    @wraps(main)
    def run(*args, **kwargs):
        try:
            return main(*args, **kwargs)
        except CircusUnavailable as error:
            print(f"{error}; skipping this run", file=sys.stderr)
            return 0
    return run


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Circus:
    def __init__(self, url, key_file=None, retry_delays=RETRY_DELAYS):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Expected the base HTTP(S) URL of Circus")
        self.url = url.rstrip("/") + "/api/v1"
        self.key_file = Path(key_file) if key_file else None
        self.opener = build_opener(NoRedirects())
        self.retry_delays = tuple(retry_delays)

    def open(self, path, *, cookie=None, timeout=15, **params):
        url = self.url + path
        if params:
            url += "?" + urlencode(params)
        headers = {}
        if cookie is not None:
            headers["Cookie"] = cookie
        elif self.key_file is not None:
            headers["Authorization"] = "Bearer " + self.key_file.read_text().strip()
        for delay in (*self.retry_delays, None):
            try:
                return self.opener.open(Request(url, headers=headers), timeout=timeout)
            except (URLError, ConnectionError, TimeoutError, RemoteDisconnected) as error:
                if not unavailable(error):
                    raise
                if delay is None:
                    raise CircusUnavailable(f"Circus is unavailable ({error})") from error
                sleep(delay)

    def get(self, path, *, cookie=None, **params):
        with self.open(path, cookie=cookie, **params) as response:
            return json.load(response)

    def items(self, path, **params):
        offset = 0
        while True:
            page = self.get(path, offset=offset, limit=100, **params)
            yield from page["items"]
            offset += len(page["items"])
            if offset >= page["total"]:
                return
            if not page["items"]:
                raise ValueError("Incomplete Circus response")

    def queued(self, *, system=None, rows=QUEUE_ROWS):
        """Pending builds in the order the queue runner dispatches them.

        The API lists builds newest first. After a burst of new work (a
        large evaluation, several pull requests at once) the newest rows are
        mostly builds still waiting for dependencies, and the older,
        dispatchable ones fall outside any fixed window. Read from the oldest
        end instead, up to ROWS rows, and sort by priority, then age.
        """
        params = {"status": "pending"}
        if system:
            params["system"] = system
        total = self.get("/builds", offset=0, limit=1, **params)["total"]
        offsets = [max(0, end - 100) for end in range(total, max(0, total - rows), -100)]

        def page(offset):
            return self.get("/builds", offset=offset, limit=100, **params)["items"]

        # Each page costs a full query upstream; a scaling request must stay
        # well inside the autoscaler's 20 second timeout.
        found = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for items in pool.map(page, offsets):
                for build in items:
                    found.setdefault(build["id"], build)
        return sorted(
            found.values(),
            key=lambda build: (-build.get("priority", 0), build.get("created_at", ""), build["id"]),
        )

    def builds(self, status, *, system=None, limit=100, complete=False):
        params = {"status": status, "limit": min(limit, 100)}
        if system:
            params["system"] = system
        offset = 0
        while offset < limit:
            result = self.get("/builds", offset=offset, **params)
            items = result["items"]
            yield from items[: limit - offset]
            offset += len(items)
            if complete and result["total"] > offset and (offset >= limit or not items):
                raise ValueError("Unable to verify a complete assignment inventory")
            if not items or offset >= result["total"]:
                return


def exact_output(circus, project_name, jobset_name, job_name, commit):
    project = next((row for row in circus.items("/projects") if row["name"] == project_name), None)
    if project is None:
        return None
    jobsets = circus.items(f"/projects/{project['id']}/jobsets")
    jobset = next((row for row in jobsets if row["name"] == jobset_name), None)
    if jobset is None:
        return None
    scope = "branch:" + (jobset["branch"] or "main")
    evaluations = circus.items("/evaluations", jobset_id=jobset["id"], status="completed")
    evaluation = next((
        row for row in evaluations
        if row["commit_hash"] == commit
        and row["source_scope"] == scope
        and not row["hidden"]
        and all(row[field] is None for field in ("pr_number", "pr_head_branch", "pr_base_branch"))
    ), None)
    if evaluation is None:
        return None
    builds = circus.items("/builds", evaluation_id=evaluation["id"], job_name=job_name, status="succeeded")
    return next((row["build_output_path"] for row in builds if row["build_output_path"]), None)


def ready_queue(circus, system, features, scan_limit, target, mandatory=()):
    """Count enough ready, unique derivations to make a scale-up decision."""
    allowed = set(features)
    running = {
        build["drv_path"]
        for build in circus.builds("running", system=system, limit=10_000, complete=True)
    }
    candidates = {}
    for build in circus.queued(system=system):
        if len(candidates) >= scan_limit:
            break
        required = build.get("effective_features")
        if required is None:
            required = build["required_features"]
        drv = build["drv_path"]
        if (
            not build["is_aggregate"] and drv not in running
            and allowed.issuperset(required) and set(mandatory).issubset(required)
        ):
            candidates.setdefault(drv, build["id"])

    def is_ready(build_id):
        dependencies = circus.get(f"/builds/{build_id}/dependencies")
        return all(dependency["status"] == "succeeded" for dependency in dependencies)

    ready = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(candidates.values())
        for offset in range(0, len(ids), 8):
            ready += sum(pool.map(is_ready, ids[offset : offset + 8]))
            if ready >= target:
                break
    return [{"system": system, "count": ready}]


def arm_overflow_queue(circus, worker_client, native_launches, scan_limit, target, grace_seconds=600):
    """Sample ready ARM jobs whose admission class permits QEMU."""
    native_feature = "circus-extras-native-arm"
    overflow_feature = "circus-extras-qemu-arm"
    blocked_feature = "circus-extras-block-qemu-arm"
    qemu_features = {native_feature, overflow_feature}
    system = "aarch64-linux"
    if native_launches:
        return [{"system": system, "qemu_overflow_count": 0}]

    now = datetime.now(timezone.utc)
    active = list(circus.builds("running", system=system, limit=10_000, complete=True))
    assignments = Counter(build.get("agent_machine_id") for build in active)
    native_free = []
    sessions = worker_client.get("/admin/builders/sessions/connected")
    for session in sessions:
        if (
            system in session["systems"]
            and max(session["current_jobs"], assignments[session["machine_id"]]) < session["max_jobs"]
            and not session.get("revoked_at")
            and (
                not session.get("disabled_until")
                or datetime.fromisoformat(session["disabled_until"].replace("Z", "+00:00")) <= now
            )
        ):
            supported = set(session["supported_features"])
            mandatory = set(session["mandatory_features"])
            if overflow_feature not in mandatory:
                native_free.append((supported, mandatory))

    running = {build["drv_path"] for build in active}
    cutoff = now - timedelta(seconds=grace_seconds)
    seen = set()
    candidates = []
    for build in circus.queued(system=system):
        if len(candidates) >= scan_limit:
            break
        required = set(build["required_features"])
        if overflow_feature not in required or blocked_feature in required:
            continue
        features = set(build.get("effective_features") or required)
        if (
            build["is_aggregate"]
            or build["drv_path"] in running
            or build["drv_path"] in seen
            or datetime.fromisoformat(build["created_at"].replace("Z", "+00:00")) > cutoff
            or not qemu_features.issuperset(features)
            or any(mandatory <= features <= supported for supported, mandatory in native_free)
        ):
            continue
        seen.add(build["drv_path"])
        candidates.append(build["id"])

    def is_ready(build_id):
        dependencies = circus.get(f"/builds/{build_id}/dependencies")
        return all(dependency["status"] == "succeeded" for dependency in dependencies)

    count = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for offset in range(0, len(candidates), 8):
            count += sum(pool.map(is_ready, candidates[offset : offset + 8]))
            if count >= target:
                break
    return [{"system": system, "qemu_overflow_count": min(count, target)}]


def assigned_workers(circus, worker_client):
    """Use the complete session list and count active assignments by machine."""
    sessions = worker_client.get("/admin/builders/sessions")
    counts = Counter(
        build["agent_machine_id"]
        for build in circus.builds("running", limit=10_000, complete=True)
        if build.get("agent_machine_id")
    )
    known = {session["machine_id"] for session in sessions}
    if counts.keys() - known:
        raise ValueError("Running assignments refer to unknown worker sessions")

    rows = []
    for session in sessions:
        jobs = max(session["current_jobs"], counts[session["machine_id"]])
        status = "offline"
        if jobs:
            status = "busy"
        elif session["connected"]:
            status = "idle"
        rows.append({"name": session["name"], "current_jobs": jobs, "status_text": status})
    return rows
