"""Steer the upstream dispatch order: branch builds first, then idle x86 slots.

Stock Circus dispatches by priority, then by feature count, then by age, and
every new build starts at priority 0. Pull-request evaluations queue the same
host closures as the branch, so a few PRs opened at once bury the branch
behind them. Each queued branch build (an evaluation without a pull request)
is bumped once, which puts it ahead of every unbumped PR build.

Stock Circus also fetches only about as many ready rows as there are free
slots. Ready ARM builds carry two pool features and x86 builds one, so while
ARM rows fill that batch, idle x86 and KVM agents get nothing. A bump lifts a
dependency-ready build that fits an idle agent above them.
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


LOG = logging.getLogger(__name__)
X86 = "x86_64-linux"
# Kept this long so a build or evaluation is never looked at twice.
BRANCH_STATE_SECONDS = 7 * 24 * 3600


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


def prefer_branches(circus, bump, state, *, cap=200, scan_limit=5000):
    """Bump each queued branch build once, so it runs before pull-request builds."""
    now = time()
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

    changed = 0
    for build in circus.builds("pending", limit=scan_limit):
        if changed >= cap:
            break
        # Aggregates never reach a worker; anything already bumped (by hand,
        # by the idle-slot pass or here) already runs ahead of PR builds.
        if build["is_aggregate"] or build["priority"] != 0 or not build.get("evaluation_id"):
            continue
        build_id = str(UUID(build["id"]))
        if state.execute("SELECT 1 FROM branch_bumps WHERE build_id = ?", (build_id,)).fetchone():
            continue
        if not from_branch(build["evaluation_id"]):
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


def nudge(circus, inventory, bump, state, *, psi_threshold=60, cap=32, scan_limit=500):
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

    # An accepted or ambiguous bump may still be waiting for dispatch.
    recent = state.execute("SELECT build_id FROM attempts WHERE attempted_at >= ?", (now - 120,))
    outstanding = {row[0] for row in recent if circus.get(f"/builds/{row[0]}")["status"] == "pending"}
    budget = min(cap - len(outstanding), len(slots) - len(outstanding))
    if budget <= 0:
        return 0
    seen = {b["drv_path"] for b in running}
    pending = sorted(
        circus.builds("pending", system=X86, limit=scan_limit),
        key=lambda b: (-b["priority"], *build_key(b)),
    )

    cursor = state.execute("SELECT created_at, build_id FROM scan_cursor").fetchone()
    prioritized = [build for build in pending if build["priority"] > 0]
    ordinary = [build for build in pending if build["priority"] == 0]
    if cursor:
        ordinary.sort(key=lambda build: build_key(build) <= cursor)

    changed = checked = 0
    last_checked = None
    for build in prioritized + ordinary:
        if changed >= budget or checked >= 64 or not slots:
            break
        build_id = str(UUID(build["id"]))
        drv = build["drv_path"]
        if build["is_aggregate"] or drv in seen:
            continue
        slot = next((i for i, worker in enumerate(slots) if fits(build, worker)), None)
        if slot is None:
            continue
        if build["priority"] == 0 and state.execute(
            "SELECT 1 FROM attempts WHERE build_id = ?", (build_id,),
        ).fetchone():
            continue
        checked += 1
        if build["priority"] == 0:
            last_checked = build_key(build)
        if any(d["status"] != "succeeded" for d in circus.get(f"/builds/{build_id}/dependencies")):
            continue
        slots.pop(slot)
        seen.add(drv)
        if build["priority"] != 0:
            continue
        current = circus.get(f"/builds/{build_id}")
        if current["status"] != "pending" or current["priority"] != 0:
            continue
        # The API increments priority. Record before sending so an interrupted
        # response or a service restart cannot cause a second increment.
        with state:
            inserted = state.execute(
                "INSERT OR IGNORE INTO attempts VALUES (?, ?)", (build_id, now),
            ).rowcount
        if inserted:
            bump(build_id)
            changed += 1
    if last_checked:
        with state:
            state.execute("INSERT OR REPLACE INTO scan_cursor VALUES (1, ?, ?)", last_checked)
    return changed


def run(circus, inventory, writer, state_dir, psi_threshold):
    token = writer.key_file.read_text().strip()
    if not token:
        raise ValueError("Missing priority API key")

    def bump(build_id):
        request = Request(
            f"{writer.url}/builds/{build_id}/bump",
            headers={"Authorization": f"Bearer {token}"},
            method="POST",
        )
        with writer.opener.open(request, timeout=10):
            pass

    state = sqlite3.connect(state_dir / "attempts.sqlite3")
    try:
        prepare_state(state)
        branch = prefer_branches(circus, bump, state)
        if branch:
            LOG.info("Bumped %d queued branch builds ahead of pull requests", branch)
        changed = nudge(circus, inventory, bump, state, psi_threshold=psi_threshold)
        if changed:
            LOG.info("Bumped %d dependency-ready x86 builds", changed)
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
