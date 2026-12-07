"""End circus-agent Nix sessions that hold a store lock and have stopped moving.

circus-agent talks to the host's Nix daemon through `nix-daemon --stdio`, one
session per build. When the agent abandons a transfer half-way but keeps the
pipe open, the daemon worker behind that session waits for data forever while
holding the lock of the store path it was adding. Every other Nix process that
needs the path (nixos-upgrade, other builds) then waits on that lock without a
word. On 2026-12-02 such a session held a lock on rofl-15 for ten hours.

Each run looks at the root daemon workers whose client is a `--stdio` session
of one of the given users. A worker that holds a /nix/store/*.lock, has no
child process (no builder) and has used no CPU and done no I/O, and whose
session has not either, since the run that first saw it so, is stale once that
has lasted the given time: the session and its worker are killed. Everything
else is left alone. Run it as root, from a timer.

A child that still runs the worker's own command line is a fork that never
exec'd its builder, not a build: on 2026-12-07 such a fork hung on a futex on
rofl-16 for seven hours while its parent waited on the build's pty. Those
children do not count as builders; they are watched with the worker and
killed with it (they share its lock).
"""

import argparse
import json
import logging
import os
from pathlib import Path
import pwd
import signal
from time import time

LOG = logging.getLogger(__name__)
STORE_LOCK = "/nix/store/"


def read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return None


def cmdline(proc, pid):
    raw = read(proc / str(pid) / "cmdline")
    return raw.rstrip("\0").split("\0") if raw else []


def stat_fields(proc, pid):
    """Fields of /proc/PID/stat after the command name (field 3 onwards)."""
    raw = read(proc / str(pid) / "stat")
    if not raw:
        return None
    return raw[raw.rindex(")") + 2:].split()


def uid(proc, pid):
    for line in (read(proc / str(pid) / "status") or "").splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[1])
    return None


def activity(proc, pid):
    """What changes while a process does anything: CPU time and bytes moved."""
    fields = stat_fields(proc, pid)
    if fields is None:
        return None
    io = {}
    for line in (read(proc / str(pid) / "io") or "").splitlines():
        key, _, value = line.partition(":")
        io[key] = int(value)
    # utime, stime, cutime, cstime are fields 14-17, here at index 11-14.
    return [*map(int, fields[11:15]), io.get("rchar", 0), io.get("wchar", 0)]


def start_time(proc, pid):
    fields = stat_fields(proc, pid)
    return int(fields[19]) if fields else None


def children(proc, pid):
    found = []
    for task in (proc / str(pid) / "task").glob("*/children"):
        found += [int(child) for child in (read(task) or "").split()]
    return found


def stuck_forks(proc, pid):
    """Children of PID, or None when one of them is a real builder (not a copy of PID)."""
    own = cmdline(proc, pid)
    found = children(proc, pid)
    return found if all(cmdline(proc, child) == own for child in found) else None


def held_locks(proc):
    """pid -> inodes of the write locks it holds (blocked waiters left out)."""
    held = {}
    for line in (read(proc / "locks") or "").splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[1] == "->" or parts[3] != "WRITE":
            continue
        held.setdefault(int(parts[4]), set()).add(int(parts[5].rsplit(":", 1)[1]))
    return held


def store_locks(proc, pid, inodes):
    """The /nix/store/*.lock files among the process's open files whose lock it holds."""
    paths = []
    for fd in (proc / str(pid) / "fd").glob("*"):
        try:
            target = os.readlink(fd)
            if target.startswith(STORE_LOCK) and target.endswith(".lock") and os.stat(fd).st_ino in inodes:
                paths.append(target)
        except OSError:
            continue
    return sorted(paths)


def sessions(proc, users):
    """(worker pid, session pid) of root daemon workers serving a --stdio session of USERS."""
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        args = cmdline(proc, entry.name)
        if len(args) != 2 or Path(args[0]).name != "nix-daemon" or not args[1].isdigit():
            continue
        client = int(args[1])
        client_args = cmdline(proc, client)
        if (
            client_args and Path(client_args[0]).name == "nix-daemon" and "--stdio" in client_args
            and uid(proc, client) in users
        ):
            found.append((int(entry.name), client))
    return found


def scan(proc, users, state, now, stale_after):
    """Update STATE in place; return [(worker, session, locks, idle seconds, forks)] to end."""
    held = held_locks(proc)
    seen = {}
    stale = []
    for worker, session in sessions(proc, users):
        locks = store_locks(proc, worker, held.get(worker, set()))
        forks = stuck_forks(proc, worker)
        if not locks or forks is None:
            continue
        key = f"{worker}:{start_time(proc, worker)}"
        marks = [activity(proc, worker), activity(proc, session), *(activity(proc, fork) for fork in forks)]
        if None in marks:
            continue
        previous = state.get(key)
        since = previous["since"] if previous and previous["marks"] == marks else now
        seen[key] = {"marks": marks, "since": since}
        if now - since >= stale_after:
            stale.append((worker, session, locks, now - since, forks))
    state.clear()
    state.update(seen)
    return stale


def end(worker, session, forks=()):
    # The session first: circus-agent sees its build fail instead of waiting on it.
    # Forks inherit the worker's lock, so they go too.
    for pid, sig in ((session, signal.SIGTERM), *((fork, signal.SIGKILL) for fork in forks), (worker, signal.SIGKILL)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--user", action="append", required=True, help="owner of the --stdio sessions to watch")
    parser.add_argument("--stale-minutes", type=float, default=15)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--proc", type=Path, default=Path("/proc"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    users = set()
    for name in args.user:
        try:
            users.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            LOG.info("no user %s, skipped", name)
    try:
        state = json.loads(args.state_file.read_text())
    except (OSError, ValueError):
        state = {}

    for worker, session, locks, idle, forks in scan(args.proc, users, state, time(), args.stale_minutes * 60):
        LOG.warning(
            "%s nix-daemon session %d (worker %d): no progress for %dm while holding %s",
            "would end" if args.dry_run else "ending", session, worker, idle // 60, ", ".join(locks),
        )
        if not args.dry_run:
            end(worker, session, forks)

    tmp = args.state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(args.state_file)


if __name__ == "__main__":
    main()
