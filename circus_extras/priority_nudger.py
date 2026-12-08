"""Steer the upstream dispatch order: branch builds first, then idle x86 slots.

Stock Circus dispatches by priority, then by feature count, then by age, and
every new build starts at priority 0. Pull-request evaluations queue the same
host closures as the branch, so a few PRs opened at once bury the branch
behind them. Each queued branch build (an evaluation without a pull request)
is bumped once, which puts it ahead of every unbumped PR build. A PR build
that has waited long, or whose evaluation is nearly finished, gets the same
single bump, so it then competes with branch builds by age instead of waiting
behind every later branch evaluation.

Stock Circus also fetches only about as many ready rows as there are free
slots. Ready ARM builds carry two pool features and x86 builds one, so while
ARM rows fill that batch, idle x86 and KVM agents get nothing. The branch pass
lifts ARM builds too, so one bump is not enough: a dependency-ready build that
fits an idle agent is bumped until its priority is above every pending build of
another system. Those builds cannot take an x86 slot, so the ceiling only moves
when ARM priorities do, and lifted builds never raise it.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
from time import time
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import UUID

from .api import Circus, skip_while_circus_down


REFUSED = {400, 404, 409, 422}  # bump refused: the build is no longer queued
LOG = logging.getLogger(__name__)
X86 = "x86_64-linux"
# Kept this long so a build or evaluation is never looked at twice.
BRANCH_STATE_SECONDS = 7 * 24 * 3600
# Each call to the bump API adds this much priority.
BUMP_STEP = 10
# A lift that has not landed after this long is retried from a fresh read.
LIFT_RETRY_SECONDS = 120
# A pull-request build waiting this long joins the branch builds' priority.
PR_AGE_SECONDS = 30 * 60
# Sooner for an evaluation that has at most PR_NEARLY_DONE builds left.
PR_NEARLY_DONE = 3
PR_NEARLY_DONE_AGE_SECONDS = 10 * 60


def bumps_needed(priority, ceiling):
    """Bumps that take ``priority`` strictly above ``ceiling``."""
    if priority > ceiling:
        return 0
    return (ceiling - priority) // BUMP_STEP + 1


def free_slots(worker, running, psi_threshold, now):
    disabled = worker.get("disabled_until")
    if (
        not worker["connected"] or worker.get("revoked_at")
        or (disabled and datetime.fromisoformat(disabled) > now)
        or any((worker.get(field) or 0) > psi_threshold for field in (
            "cpu_psi_avg10", "mem_psi_avg10", "io_psi_avg10",
        ))
    ):
        return 0
    used = max(worker["current_jobs"], running[worker["machine_id"]])
    return max(0, worker["max_jobs"] - used)


def fits(build, worker):
    features = build.get("effective_features")
    if features is None:
        features = build["required_features"]
    features = set(features)
    return (
        features <= set(worker["supported_features"])
        and set(worker["mandatory_features"]) <= features
    )


def prepare_state(state):
    with state:
        state.execute(
            "CREATE TABLE IF NOT EXISTS attempts (build_id TEXT PRIMARY KEY, attempted_at REAL NOT NULL)"
        )
        state.execute(
            "CREATE TABLE IF NOT EXISTS scan_cursor ("
            "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
            "created_at TEXT NOT NULL, build_id TEXT NOT NULL)"
        )
        state.execute(
            "CREATE TABLE IF NOT EXISTS branch_bumps (build_id TEXT PRIMARY KEY, bumped_at REAL NOT NULL)"
        )
        state.execute(
            "CREATE TABLE IF NOT EXISTS evaluations ("
            "id TEXT PRIMARY KEY, from_branch INTEGER NOT NULL, seen_at REAL NOT NULL)"
        )


def build_key(build):
    return build["created_at"], build["id"]


def waited(build, now):
    created = datetime.fromisoformat(build["created_at"].replace("Z", "+00:00"))
    return now - created.timestamp()


def prefer_branches(circus, bump, state, *, cap=200, scan_limit=5000, now=None):
    """Bump each queued branch build once, so it runs before pull-request builds.

    Pull-request builds that have waited long, sooner when their evaluation is
    nearly done, get the same single bump: equal priority, then age decides.
    """
    now = time() if now is None else now
    with state:
        state.execute("DELETE FROM branch_bumps WHERE bumped_at < ?", (now - BRANCH_STATE_SECONDS,))
        state.execute("DELETE FROM evaluations WHERE seen_at < ?", (now - BRANCH_STATE_SECONDS,))

    def from_branch(evaluation_id):
        row = state.execute(
            "SELECT from_branch FROM evaluations WHERE id = ?", (evaluation_id,),
        ).fetchone()
        if row is not None:
            return bool(row[0])
        branch = circus.get(f"/evaluations/{evaluation_id}").get("pr_number") is None
        with state:
            state.execute("INSERT OR REPLACE INTO evaluations VALUES (?, ?, ?)", (evaluation_id, int(branch), now))
        return branch

    pending = list(circus.builds("pending", limit=scan_limit))
    left = Counter(b.get("evaluation_id") for b in pending if not b["is_aggregate"])

    def overdue(build):
        age = waited(build, now)
        return age >= PR_AGE_SECONDS or (
            left[build["evaluation_id"]] <= PR_NEARLY_DONE and age >= PR_NEARLY_DONE_AGE_SECONDS
        )

    changed = 0
    for build in pending:
        if changed >= cap:
            break
        # Aggregates never reach a worker; anything already bumped (by hand,
        # by the idle-slot pass or here) already runs ahead of PR builds.
        if build["is_aggregate"] or build["priority"] != 0 or not build.get("evaluation_id"):
            continue
        build_id = str(UUID(build["id"]))
        if state.execute("SELECT 1 FROM branch_bumps WHERE build_id = ?", (build_id,)).fetchone():
            continue
        if not overdue(build) and not from_branch(build["evaluation_id"]):
            continue
        # The API increments priority. Record before sending so an interrupted
        # response or a restart cannot cause a second increment.
        with state:
            state.execute("INSERT OR IGNORE INTO branch_bumps VALUES (?, ?)", (build_id, now))
        try:
            bump(build_id)
        except HTTPError as error:
            # Circus refuses builds that left the queue in the meantime.
            error.close()
            if error.code not in {400, 404, 409, 422}:
                raise
            continue
        changed += 1
    return changed


def nudge(circus, inventory, bump, state, *, psi_threshold=60, cap=32, scan_limit=5000):
    try:
        workers = inventory.get("/admin/builders/sessions/connected")
    except URLError as error:
        if not isinstance(error.reason, ConnectionRefusedError):
            raise
        LOG.info("Circus API is not listening yet; retrying on the next timer tick")
        return 0
    running = list(circus.builds("running", limit=10_000, complete=True))
    assignments = Counter(b.get("agent_machine_id") for b in running)
    now = time()
    clock = datetime.fromtimestamp(now, timezone.utc)
    # Agents with mandatory features (the native KVM pool) take only builds
    # that carry them; list them last so general builds try general slots.
    slots = sorted((
        w for w in workers if X86 in w["systems"]
        for _ in range(free_slots(w, assignments, psi_threshold, clock))
    ), key=lambda worker: bool(worker["mandatory_features"]))
    if not slots:
        return 0

    with state:
        state.execute("DELETE FROM attempts WHERE attempted_at < ?", (now - BRANCH_STATE_SECONDS,))
    # A lift that may still be waiting for dispatch.
    recent = {
        row[0] for row in state.execute(
            "SELECT build_id FROM attempts WHERE attempted_at >= ?", (now - LIFT_RETRY_SECONDS,),
        )
    }
    outstanding = {build_id for build_id in recent if circus.get(f"/builds/{build_id}")["status"] == "pending"}
    budget = min(cap - len(outstanding), len(slots) - len(outstanding))
    if budget <= 0:
        return 0
    seen = {b["drv_path"] for b in running}
    pending, others = [], []
    for build in circus.builds("pending", limit=scan_limit):
        (pending if build.get("system") in (X86, None) else others).append(build)
    # Pending builds of other systems never take an x86 slot. Stock Circus
    # ranks them ahead whenever their priority is at least as high (they carry
    # more features), so a lifted build must end up strictly above them.
    ceiling = max((b["priority"] for b in others if not b["is_aggregate"]), default=0)
    ceiling = max(ceiling, 0)
    pending.sort(key=lambda b: (-b["priority"], *build_key(b)))

    cursor = state.execute("SELECT created_at, build_id FROM scan_cursor").fetchone()
    ahead = [build for build in pending if build["priority"] > ceiling]
    behind = [build for build in pending if build["priority"] <= ceiling]
    if cursor:
        behind.sort(key=lambda build: build_key(build) <= cursor)

    changed = checked = 0
    last_checked = None
    for build in ahead + behind:
        if changed >= budget or checked >= 64 or not slots:
            break
        build_id = str(UUID(build["id"]))
        drv = build["drv_path"]
        if build["is_aggregate"] or drv in seen:
            continue
        slot = next((i for i, worker in enumerate(slots) if fits(build, worker)), None)
        if slot is None:
            continue
        lift = build["priority"] <= ceiling
        if lift and build_id in recent:
            continue
        checked += 1
        if lift:
            last_checked = build_key(build)
        if any(d["status"] != "succeeded" for d in circus.get(f"/builds/{build_id}/dependencies")):
            continue
        slots.pop(slot)
        seen.add(drv)
        if not lift:
            continue
        # Count from a fresh read: an earlier lift may have landed after its
        # response was lost.
        current = circus.get(f"/builds/{build_id}")
        if current["status"] != "pending":
            continue
        needed = bumps_needed(current["priority"], ceiling)
        if not needed:
            continue
        # Record before sending so an interrupted response or a restart waits
        # LIFT_RETRY_SECONDS and then rereads the priority instead of guessing.
        with state:
            state.execute("INSERT OR REPLACE INTO attempts VALUES (?, ?)", (build_id, now))
        for _ in range(needed):
            bump(build_id)
        changed += 1
    if last_checked:
        with state:
            state.execute("INSERT OR REPLACE INTO scan_cursor VALUES (1, ?, ?)", last_checked)
    return changed


def bumper(writer, token):
    """bump(build_id) through the priority API; a build that left the queue is skipped."""

    def bump(build_id):
        request = Request(
            f"{writer.url}/builds/{build_id}/bump",
            headers={"Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with writer.opener.open(request, timeout=10):
                pass
        except HTTPError as error:
            # Circus refuses builds that left the queue since they were read
            # (most often: a worker just took them). Nothing to lift then.
            error.close()
            if error.code not in REFUSED:
                raise
            LOG.debug("Build %s left the queue before its bump (HTTP %d)", build_id, error.code)

    return bump


def run(circus, inventory, writer, state_dir, psi_threshold):
    token = writer.key_file.read_text().strip()
    if not token:
        raise ValueError("Missing priority API key")

    bump = bumper(writer, token)

    state = sqlite3.connect(state_dir / "attempts.sqlite3")
    try:
        prepare_state(state)
        branch = prefer_branches(circus, bump, state)
        if branch:
            LOG.info("Bumped %d queued branch builds ahead of pull requests", branch)
        changed = nudge(circus, inventory, bump, state, psi_threshold=psi_threshold)
        if changed:
            LOG.info("Lifted %d dependency-ready x86 builds above other systems", changed)
    finally:
        state.close()


@skip_while_circus_down
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", required=True)
    parser.add_argument("--worker-key-file", required=True)
    parser.add_argument("--priority-key-file", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--psi-threshold", type=float, default=60)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    run(
        Circus(args.circus_url, args.api_key_file),
        Circus(args.circus_url, args.worker_key_file),
        Circus(args.circus_url, args.priority_key_file),
        args.state_dir,
        args.psi_threshold,
    )


if __name__ == "__main__":
    main()
