import sqlite3
from unittest import TestCase
from unittest.mock import patch
from urllib.error import URLError
from uuid import UUID

from circus_extras.priority_nudger import nudge


def worker(name, system, jobs, features=()):
    return {
        "machine_id": name, "name": name, "systems": [system], "connected": True,
        "max_jobs": 2, "current_jobs": jobs, "supported_features": list(features),
        "mandatory_features": [],
    }


def build(number, priority=0, features=()):
    return {
        "id": str(UUID(int=number)), "drv_path": f"drv-{number}", "status": "pending",
        "is_aggregate": False, "priority": priority, "created_at": "2026-01-01T00:00:00Z",
        "required_features": list(features),
    }


class API:
    def __init__(self):
        self.workers = [
            worker("circus-native-arm-abcdef123456", "aarch64-linux", 2),
            worker("x86", "x86_64-linux", 0, ("big-parallel",)),
        ]
        self.rows = [build(1), build(2), build(3)]
        self.blocked = set()

    def builds(self, status, **kwargs):
        return (row for row in self.rows if row["status"] == status)

    def get(self, path):
        if path == "/admin/builders/sessions/connected":
            return self.workers
        _, _, build_id, *rest = path.split("/")
        if rest:
            return [{"status": "pending"}] if build_id in self.blocked else []
        return next(row for row in self.rows if row["id"] == build_id)


class PriorityNudgerTests(TestCase):
    def setUp(self):
        self.api = API()
        self.state = sqlite3.connect(":memory:")
        self.addCleanup(self.state.close)
        self.state.execute("CREATE TABLE attempts (build_id TEXT PRIMARY KEY, attempted_at REAL NOT NULL)")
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

    def test_idle_arm_does_not_trigger_steering(self):
        self.api.workers[0]["current_jobs"] = 1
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
