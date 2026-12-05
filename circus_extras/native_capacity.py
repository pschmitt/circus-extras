"""Launch native GitHub workers for the stock Circus scheduler."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
from time import time
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen
from uuid import uuid4

from .api import Circus, ready_queue, skip_while_circus_down
from .github_webhook import SLUG
from .github import GitHub


ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}
LAUNCH_GRACE = 600
# Workers a dashboard bump may start beyond the pool's cap.
BOOST_WORKERS = 2


@dataclass(frozen=True)
class Pool:
    system: str
    prefix: str
    supported: tuple[str, ...]
    mandatory: tuple[str, ...]
    slots: int


POOLS = {
    "arm": Pool(
        "aarch64-linux", "circus-native-arm-",
        ("big-parallel", "circus-extras-native-arm", "circus-extras-qemu-arm", "circus-extras-block-qemu-arm"),
        ("circus-extras-native-arm",), 2,
    ),
    "kvm": Pool(
        "x86_64-linux", "circus-native-kvm-",
        ("big-parallel", "kvm", "nixos-test", "circus-extras-native-kvm"),
        ("kvm", "circus-extras-native-kvm"), 1,
    ),
}


def worker_pool(name):
    return next((pool for pool in POOLS.values() if re.fullmatch(re.escape(pool.prefix) + r"[0-9a-f]{12}", name)), None)


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def reservations(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def active_runs(github, repository, workflow, pool):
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
                if worker_pool(title) == pool:
                    matching[title] = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).timestamp()
            if len(rows) < 100:
                break
            page += 1
    return matching


def calculate(ready, workers, active, now, vm_cap, slots, boosted=0):
    free = sum(workers.values())
    waiting = sum(now - start < LAUNCH_GRACE for name, start in active.items() if name not in workers)
    shortage = max(0, ready - free - waiting * slots)
    create = min(max(0, vm_cap - len(active)), math.ceil(shortage / slots))
    # Bumped builds that would still wait may start up to BOOST_WORKERS more.
    boost_shortage = max(0, boosted - free - (waiting + create) * slots)
    boost_room = max(0, vm_cap + BOOST_WORKERS - len(active) - create)
    create += min(boost_room, math.ceil(boost_shortage / slots))
    return waiting, create


def boosted_ready(circus, pool, url, running_drvs):
    """Bumped builds of this pool that could start right now."""
    if url is None:
        return 0
    try:
        with urlopen(url, timeout=5) as response:
            build_ids = json.load(response)["builds"]
    except (URLError, OSError, ValueError, KeyError):
        return 0
    allowed, mandatory = set(pool.supported), set(pool.mandatory)
    drvs = set()
    for build_id in build_ids[:BOOST_WORKERS * pool.slots * 8]:
        build = circus.get(f"/builds/{build_id}")
        required = set(build.get("effective_features") or build["required_features"])
        if (
            build["status"] != "pending" or build["is_aggregate"] or build.get("system") != pool.system
            or not required <= allowed or not mandatory <= required
            or build["drv_path"] in running_drvs or build["drv_path"] in drvs
        ):
            continue
        if all(row["status"] == "succeeded" for row in circus.get(f"/builds/{build_id}/dependencies")):
            drvs.add(build["drv_path"])
    return len(drvs)


def reconcile(args, circus, builders, github):
    pool = POOLS[args.kind]
    reservation_file = args.directory / "launches.json"
    state_file = args.overflow_state
    now = time()
    active = active_runs(github, args.repository, args.workflow, pool)
    pending = {
        name: created for name, created in reservations(reservation_file).items()
        if name not in active and 0 <= now - created < LAUNCH_GRACE
    }
    active.update(pending)

    running_builds = list(circus.builds("running", system=pool.system, limit=10_000, complete=True))
    running = Counter(build.get("agent_machine_id") for build in running_builds)
    workers = {}
    for worker in builders.get("/admin/builders/sessions/connected"):
        if worker_pool(worker["name"]) == pool:
            used = max(worker["current_jobs"], running[worker["machine_id"]])
            workers[worker["name"]] = max(0, worker["max_jobs"] - used)
            # Count a live worker even if the forge has yet to list its run.
            active.setdefault(worker["name"], now)

    target = args.max_workers * pool.slots
    ready = ready_queue(circus, pool.system, pool.supported, args.scan_limit, target, pool.mandatory)[0]["count"]
    boosted = boosted_ready(circus, pool, args.boost_url, {build["drv_path"] for build in running_builds})
    waiting, desired = calculate(ready, workers, active, now, args.max_workers, pool.slots, boosted)
    unboosted = calculate(ready, workers, active, now, args.max_workers, pool.slots)[1]
    if desired > unboosted:
        print(f"Starting {desired - unboosted} {args.kind} worker(s) beyond the cap for {boosted} bumped build(s)")
    if state_file is not None:
        write_json(state_file, {"inflight": waiting, "updated_at": now})
    write_json(reservation_file, pending)

    path = f"actions/workflows/{quote(args.workflow, safe='')}/dispatches"
    for _ in range(desired):
        name = pool.prefix + uuid4().hex[:12]
        pending[name] = time()
        # Persist before the request. A lost response cannot allocate a duplicate.
        write_json(reservation_file, pending)
        waiting += 1
        if state_file is not None:
            write_json(state_file, {"inflight": waiting, "updated_at": time()})
        github.request(args.repository, path, "POST", {
            "ref": "main",
            "inputs": {"agent_name": name, "worker_kind": args.kind},
        })


@skip_while_circus_down
def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--worker-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--overflow-state", type=Path)
    parser.add_argument("--kind", choices=POOLS, default="arm")
    parser.add_argument("--max-workers", type=int)
    parser.add_argument("--scan-limit", type=int, default=100)
    parser.add_argument("--boost-url", help="Dashboard list of bumped builds that may exceed the worker cap")
    args = parser.parse_args()
    if args.max_workers is None:
        args.max_workers = 4 if args.kind == "arm" else 2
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
