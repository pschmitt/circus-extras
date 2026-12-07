import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from circus_extras import store_lock_reaper
from circus_extras.store_lock_reaper import scan

AGENT = 990


class FakeProc:
    """A /proc with daemon workers, their --stdio sessions and /proc/locks."""

    def __init__(self, root):
        self.root = Path(root) / "proc"
        self.store = Path(root) / "store"
        self.root.mkdir()
        self.store.mkdir()
        self.locks = []

    def process(self, pid, args, uid=0, cpu=0, rchar=0, children=(), start=100):
        base = self.root / str(pid)
        (base / "fd").mkdir(parents=True)
        (base / "task" / str(pid)).mkdir(parents=True)
        (base / "cmdline").write_text("\0".join(args) + "\0")
        (base / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        fields = ["S"] + ["0"] * 10 + [str(cpu), "0", "0", "0"] + ["0"] * 4 + [str(start)]
        (base / "stat").write_text(f"{pid} (nix-daemon) " + " ".join(fields))
        (base / "io").write_text(f"rchar: {rchar}\nwchar: 0\n")
        (base / "task" / str(pid) / "children").write_text(" ".join(map(str, children)))

    def hold(self, pid, name, fd=7, waiting=False):
        lock = self.store / f"{name}.lock"
        lock.touch()
        os.symlink(lock, self.root / str(pid) / "fd" / str(fd))
        arrow = "-> " if waiting else ""
        self.locks.append(f"1: {arrow}FLOCK  ADVISORY  WRITE {pid} 00:2c:{lock.stat().st_ino} 0 EOF")
        (self.root / "locks").write_text("\n".join(self.locks) + "\n")

    def session(self, worker, client, uid=AGENT, **kwargs):
        self.process(client, ["nix-daemon", "--stdio", "--option", "builders", ""], uid=uid)
        self.process(worker, ["nix-daemon", str(client)], **kwargs)


class ScanTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = FakeProc(tmp.name)
        patcher = patch.object(store_lock_reaper, "STORE_LOCK", str(self.proc.store) + "/")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_at(self, state, now):
        return scan(self.proc.root, {AGENT}, state, now, 900)

    def test_idle_lock_holder_turns_stale_after_the_threshold(self):
        self.proc.session(20, 10)
        self.proc.hold(20, "abc-builder.pl")
        state = {}
        self.assertEqual(self.run_at(state, 1000), [])
        self.assertEqual(self.run_at(state, 1600), [])
        [(worker, session, locks, idle, forks)] = self.run_at(state, 1900)
        self.assertEqual((worker, session, idle, forks), (20, 10, 900, []))
        self.assertTrue(locks[0].endswith("abc-builder.pl.lock"))

    def test_progress_restarts_the_clock(self):
        self.proc.session(20, 10)
        self.proc.hold(20, "abc-builder.pl")
        state = {}
        self.run_at(state, 1000)
        (self.proc.root / "20" / "io").write_text("rchar: 5\nwchar: 0\n")
        self.assertEqual(self.run_at(state, 1900), [])
        self.assertEqual(len(self.run_at(state, 2800)), 1)

    def test_running_builder_is_left_alone(self):
        self.proc.session(20, 10, children=(30,))
        self.proc.hold(20, "abc-out")
        state = {}
        self.run_at(state, 0)
        self.assertEqual(self.run_at(state, 5000), [])

    def test_a_fork_that_never_ran_its_builder_does_not_count_as_one(self):
        self.proc.session(20, 10, children=(30,))
        self.proc.process(30, ["nix-daemon", "10"])
        self.proc.hold(20, "abc-out")
        state = {}
        self.run_at(state, 0)
        [(worker, session, _, _, forks)] = self.run_at(state, 900)
        self.assertEqual((worker, session, forks), (20, 10, [30]))

    def test_a_moving_fork_restarts_the_clock(self):
        self.proc.session(20, 10, children=(30,))
        self.proc.process(30, ["nix-daemon", "10"])
        self.proc.hold(20, "abc-out")
        state = {}
        self.run_at(state, 0)
        (self.proc.root / "30" / "io").write_text("rchar: 5\nwchar: 0\n")
        self.assertEqual(self.run_at(state, 900), [])

    def test_without_a_store_lock_nothing_happens(self):
        self.proc.session(20, 10)
        state = {}
        self.run_at(state, 0)
        self.assertEqual(self.run_at(state, 5000), [])
        self.assertEqual(state, {})

    def test_waiting_for_a_lock_is_not_holding_it(self):
        self.proc.session(20, 10)
        self.proc.hold(20, "abc-out", waiting=True)
        state = {}
        self.run_at(state, 0)
        self.assertEqual(self.run_at(state, 5000), [])

    def test_other_users_sessions_and_plain_daemon_clients_are_ignored(self):
        self.proc.session(20, 10, uid=1000)
        self.proc.hold(20, "abc-out")
        self.proc.process(40, ["nixos-rebuild"])
        self.proc.process(41, ["nix-daemon", "40"])
        self.proc.hold(41, "def-out")
        state = {}
        self.run_at(state, 0)
        self.assertEqual(self.run_at(state, 5000), [])

    def test_a_reused_pid_starts_over(self):
        self.proc.session(20, 10)
        self.proc.hold(20, "abc-out")
        state = {}
        self.run_at(state, 0)
        (self.proc.root / "20" / "stat").write_text("20 (nix-daemon) " + " ".join(["S"] + ["0"] * 18 + ["555"]))
        self.assertEqual(self.run_at(state, 5000), [])
