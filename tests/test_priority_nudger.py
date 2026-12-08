from datetime import datetime, timezone
import sqlite3
from unittest import TestCase
from unittest.mock import patch
from urllib.error import URLError
from uuid import UUID

from circus_extras.priority_nudger import nudge, prefer_branches, prepare_state


# The fixtures' created_at, as a timestamp.
FRESH = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()


def worker(name, system, jobs, features=(), mandatory=(), max_jobs=2):
    return {
        "machine_id": name, "name": name, "systems": [system], "connected": True,
        "max_jobs": max_jobs, "current_jobs": jobs, "supported_features": list(features),
        "mandatory_features": list(mandatory),
    }


def build(number, priority=0, features=(), system=None):
    row = {
        "id": str(UUID(int=number)), "drv_path": f"drv-{number}", "status": "pending",
        "is_aggregate": False, "priority": priority, "created_at": "2026-01-01T00:00:00Z",
        "required_features": list(features),
    }
    if system:
        row["system"] = system
    return row


class API:
    def __init__(self):
        self.workers = [
            worker("circus-native-arm-abcdef123456", "aarch64-linux", 2),
            worker("x86", "x86_64-linux", 0, ("big-parallel",)),
        ]
        self.rows = [build(1), build(2), build(3)]
        self.blocked = set()
        self.evaluation_reads = 0

    def builds(self, status, **kwargs):
        return (row for row in self.rows if row["status"] == status)

    def get(self, path):
        if path == "/admin/builders/sessions/connected":
            return self.workers
        if path.startswith("/evaluations/"):
            self.evaluation_reads += 1
            return {"pr_number": 7 if path.endswith("/pr") else None}
        _, _, build_id, *rest = path.split("/")
        if rest:
            return [{"status": "pending"}] if build_id in self.blocked else []
        return next(row for row in self.rows if row["id"] == build_id)


class PriorityNudgerTests(TestCase):
    def setUp(self):
        self.api = API()
        self.state = sqlite3.connect(":memory:")
        self.addCleanup(self.state.close)
        prepare_state(self.state)
        self.bumped = []

    def run_nudger(self, bump=None, **kwargs):
        return nudge(self.api, self.api, bump or self.bumped.append, self.state, **kwargs)

    def test_only_uses_idle_slots_and_leaves_existing_priorities_alone(self):
        manual = build(4, priority=5)
        self.api.rows[0]["required_features"] = ["kvm"]
        self.api.blocked.add(self.api.rows[1]["id"])
        self.api.rows.append(manual)
        self.assertEqual(self.run_nudger(), 1)
        self.assertEqual(self.bumped, [self.api.rows[2]["id"]])
        self.assertEqual(self.run_nudger(), 0)

    def test_steers_while_arm_is_idle_or_absent(self):
        self.api.workers[0]["current_jobs"] = 1
        self.assertEqual(self.run_nudger(), 2)
        for row in self.api.rows[:2]:
            row["status"] = "running"
        self.api.workers[1]["current_jobs"] = 1
        del self.api.workers[0]
        self.assertEqual(self.run_nudger(), 1)
        self.assertEqual(self.bumped[-1], self.api.rows[2]["id"])

    def test_budget_follows_free_slots_beyond_eight(self):
        self.api.workers[1]["max_jobs"] = 12
        self.api.rows = [build(number) for number in range(1, 21)]
        self.assertEqual(self.run_nudger(), 12)

    def test_kvm_agent_takes_only_builds_with_its_mandatory_features(self):
        kvm = ("kvm", "circus-extras-native-kvm")
        self.api.workers[1]["current_jobs"] = 2
        self.api.workers.append(worker(
            "circus-native-kvm-abcdef123456", "x86_64-linux", 0,
            ("big-parallel", "nixos-test", *kvm), kvm, max_jobs=1,
        ))
        smoke = build(4, features=kvm)
        blocked = build(5, features=("kvm", "circus-extras-block-native-kvm"))
        self.api.rows = [build(1), blocked, smoke]
        self.assertEqual(self.run_nudger(), 1)
        self.assertEqual(self.bumped, [smoke["id"]])

    def test_general_builds_do_not_fill_general_slots_with_kvm_jobs(self):
        kvm = ("kvm", "circus-extras-native-kvm")
        self.api.rows = [build(1, features=kvm)]
        self.assertEqual(self.run_nudger(), 0)

    def test_startup_defers_when_the_api_is_not_listening(self):
        with patch.object(self.api, "get", side_effect=URLError(ConnectionRefusedError())):
            self.assertEqual(self.run_nudger(), 0)
        self.assertFalse(self.bumped)

    def test_pressure_on_x86_does_not_trigger_steering(self):
        self.api.workers[1]["cpu_psi_avg10"] = 65
        self.assertEqual(self.run_nudger(), 0)

    def test_does_not_repeat_a_bump_after_an_ambiguous_response(self):
        def timed_out(build_id):
            self.bumped.append(build_id)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.run_nudger(timed_out, cap=1)
        self.assertEqual(self.run_nudger(cap=1), 0)
        self.assertEqual(self.bumped, [self.api.rows[0]["id"]])

    def test_resumes_after_blocked_candidates_and_wraps(self):
        self.api.rows = [build(number) for number in range(1, 66)]
        self.api.blocked = {row["id"] for row in self.api.rows[:-1]}
        with patch.object(self.api, "get", wraps=self.api.get) as get:
            self.assertEqual(self.run_nudger(), 0)
            self.assertEqual(sum(
                call.args[0].endswith("/dependencies") for call in get.call_args_list
            ), 64)
        self.api.rows[0]["status"] = "succeeded"
        self.assertEqual(self.run_nudger(cap=1), 1)
        last = self.api.rows[-1]
        self.assertEqual(self.bumped, [last["id"]])
        last["status"] = "running"
        self.api.blocked.remove(self.api.rows[1]["id"])
        self.assertEqual(self.run_nudger(cap=1), 1)
        self.assertEqual(self.bumped[-1], self.api.rows[1]["id"])

    def test_lifts_x86_above_branch_bumped_arm_builds(self):
        arm = ("circus-extras-native-arm", "circus-extras-qemu-arm")
        self.api.rows = [
            build(1, priority=10, features=arm, system="aarch64-linux"),
            build(2, priority=10),
            build(3),
        ]
        self.assertEqual(self.run_nudger(), 2)
        # Branch-bumped x86 needs one bump to pass ARM at 10, an unbumped one two.
        self.assertEqual(self.bumped.count(self.api.rows[1]["id"]), 1)
        self.assertEqual(self.bumped.count(self.api.rows[2]["id"]), 2)
        self.assertNotIn(self.api.rows[0]["id"], self.bumped)

    def test_builds_above_other_systems_are_left_alone(self):
        arm = ("circus-extras-native-arm",)
        self.api.rows = [build(1, priority=10, features=arm, system="aarch64-linux"), build(2, priority=20)]
        self.assertEqual(self.run_nudger(), 0)
        self.assertFalse(self.bumped)

    def test_retries_a_lift_that_did_not_land_from_a_fresh_read(self):
        arm = ("circus-extras-native-arm",)
        self.api.rows = [build(1, priority=10, features=arm, system="aarch64-linux"), build(2)]
        target = self.api.rows[1]
        self.assertEqual(self.run_nudger(), 1)
        self.assertEqual(self.run_nudger(), 0)
        # Pretend one of the two bumps landed, and the retry window passed.
        target["priority"] = 10
        self.state.execute("UPDATE attempts SET attempted_at = 0")
        self.assertEqual(self.run_nudger(), 1)
        self.assertEqual(self.bumped.count(target["id"]), 3)

    def test_branch_builds_are_bumped_once_ahead_of_pull_requests(self):
        branch = dict(build(1), evaluation_id="main")
        pr = dict(build(2), evaluation_id="pr")
        manual = dict(build(3, priority=10), evaluation_id="main")
        aggregate = dict(build(4), evaluation_id="main", is_aggregate=True)
        self.api.rows = [branch, pr, manual, aggregate]
        self.assertEqual(prefer_branches(self.api, self.bumped.append, self.state, now=FRESH), 1)
        self.assertEqual(self.bumped, [branch["id"]])
        # The bump has not reached the row yet: never bump the same build twice.
        self.assertEqual(prefer_branches(self.api, self.bumped.append, self.state, now=FRESH), 0)
        # Each evaluation is looked up once, then remembered.
        self.assertEqual(self.api.evaluation_reads, 2)

    def test_branch_bump_skips_builds_that_left_the_queue(self):
        from urllib.error import HTTPError

        self.api.rows = [dict(build(1), evaluation_id="main"), dict(build(2), evaluation_id="main")]

        def gone_then_ok(build_id):
            if build_id == self.api.rows[0]["id"]:
                raise HTTPError("url", 404, "gone", {}, None)
            self.bumped.append(build_id)

        self.assertEqual(prefer_branches(self.api, gone_then_ok, self.state), 1)
        self.assertEqual(self.bumped, [self.api.rows[1]["id"]])

    def test_pull_request_builds_that_waited_join_the_branch_priority(self):
        busy = [dict(build(n), evaluation_id="a/pr") for n in range(1, 5)]
        nearly_done = dict(build(5), evaluation_id="b/pr")
        self.api.rows = busy + [nearly_done]
        # Fresh: no PR build is bumped.
        self.assertEqual(prefer_branches(self.api, self.bumped.append, self.state, now=FRESH), 0)
        # Past the short threshold only the nearly finished evaluation moves.
        self.assertEqual(prefer_branches(self.api, self.bumped.append, self.state, now=FRESH + 11 * 60), 1)
        self.assertEqual(self.bumped, [nearly_done["id"]])
        # Past the long threshold the rest follow, each exactly once.
        self.assertEqual(prefer_branches(self.api, self.bumped.append, self.state, now=FRESH + 31 * 60), 4)
        self.assertEqual(sorted(self.bumped), sorted(b["id"] for b in self.api.rows))


class BumperTests(unittest.TestCase):
    def test_a_build_that_left_the_queue_is_skipped(self):
        from io import BytesIO
        from types import SimpleNamespace
        from urllib.error import HTTPError

        from circus_extras.priority_nudger import bumper

        codes = []

        class Opener:
            def open(self, request, timeout):
                raise HTTPError(request.full_url, codes.pop(0), "refused", {}, BytesIO())

        bump = bumper(SimpleNamespace(url="http://circus/api/v1", opener=Opener()), "token")
        codes.append(400)
        bump("b1")  # a worker took it meanwhile: no error
        codes.append(500)
        with self.assertRaises(HTTPError) as caught:
            bump("b1")
        caught.exception.close()
