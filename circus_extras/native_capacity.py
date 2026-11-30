"""Launch native GitHub workers for the stock Circus scheduler."""

from argparse import ArgumentParser
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import re
from time import time
from urllib.parse import quote
from uuid import uuid4

from .api import Circus, ready_queue
from .github_webhook import SLUG
from .pr_comments import GitHub


ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}
ARM_FEATURES = [
    "big-parallel", "circus-extras-native-arm", "circus-extras-qemu-arm",
    "circus-extras-block-qemu-arm",
]
PREFIX = "circus-native-arm-"
LAUNCH_GRACE = 600
NATIVE_SLOTS = 2


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def reservations(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def active_runs(github, repository, workflow):
    path = f"actions/workflows/{quote(workflow, safe='')}/runs"
    matching = {}
    for status in ACTIVE:
        page = 1
        while True:
            result = github.request(
                repository, path, status=status, event="workflow_dispatch", branch="main",
                per_page=100, page=page,
            )
            rows = result["workflow_runs"]
            for run in rows:
                title = run["display_title"]
                if title.startswith(PREFIX):
                    matching[title] = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).timestamp()
            if len(rows) < 100:
                break
            page += 1
    return matching


def calculate(ready, workers, active, now, vm_cap, slots):
    free = sum(workers.values())
    waiting = sum(now - start < LAUNCH_GRACE for name, start in active.items() if name not in workers)
    shortage = max(0, ready - free - waiting * slots)
    slots_to_create = min(max(0, vm_cap - len(active)), math.ceil(shortage / slots))
    return waiting, slots_to_create


def reconcile(args, circus, builders, github):
    reservation_file = args.directory / "launches.json"
    state_file = args.overflow_state
    now = time()
    active = active_runs(github, args.repository, args.workflow)
    pending = {
        name: created for name, created in reservations(reservation_file).items()
        if name not in active and 0 <= now - created < LAUNCH_GRACE
    }
    active.update(pending)

    running = Counter(
        build.get("agent_machine_id")
        for build in circus.builds("running", system="aarch64-linux", limit=10_000, complete=True)
    )
    workers = {}
    for worker in builders.get("/admin/builders/sessions/connected"):
        if worker["name"].startswith(PREFIX):
            used = max(worker["current_jobs"], running[worker["machine_id"]])
            workers[worker["name"]] = max(0, worker["max_jobs"] - used)
            # Count a live worker even if the forge has yet to list its run.
            active.setdefault(worker["name"], now)

    target = args.max_workers * NATIVE_SLOTS
    ready = ready_queue(circus, "aarch64-linux", ARM_FEATURES, args.scan_limit, target)[0]["count"]
    waiting, desired = calculate(ready, workers, active, now, args.max_workers, NATIVE_SLOTS)
    write_json(state_file, {"inflight": waiting, "updated_at": now})
    write_json(reservation_file, pending)

    path = f"actions/workflows/{quote(args.workflow, safe='')}/dispatches"
    for _ in range(desired):
        name = PREFIX + uuid4().hex[:12]
        pending[name] = time()
        # Persist before the request. A lost response cannot allocate a duplicate.
        write_json(reservation_file, pending)
        waiting += 1
        write_json(state_file, {"inflight": waiting, "updated_at": time()})
        github.request(args.repository, path, "POST", {
            "ref": "main",
            "inputs": {"agent_name": name},
        })


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--worker-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--overflow-state", type=Path, required=True)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--scan-limit", type=int, default=100)
    args = parser.parse_args()
    if (
        not SLUG.fullmatch(args.repository)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", args.workflow)
        or min(args.max_workers, args.scan_limit) < 1
    ):
        parser.error("Invalid repository, workflow or worker capacity")
    reconcile(
        args, Circus(args.circus_url, args.api_key_file),
        Circus(args.circus_url, args.worker_key_file),
        GitHub(args.github_token_file, api_version="2026-03-10"),
    )


if __name__ == "__main__":
    main()
