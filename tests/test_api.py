import unittest

from circus_extras.api import Circus, arm_overflow_queue, assigned_workers, ready_queue


class FakeCircus(Circus):
    def __init__(self, pending=(), running=(), dependencies=None, sessions=()):
        self.rows = {"pending": list(pending), "running": list(running)}
        self.dependencies = dependencies or {}
        self.sessions = sessions

    def get(self, path, **params):
        if path in {"/admin/builders/sessions", "/admin/builders/sessions/connected"}:
            return self.sessions
        if path == "/builds":
            builds = self.rows[params["status"]]
            if "system" in params:
                builds = [row for row in builds if row["system"] == params["system"]]
            start = params["offset"]
            return {"items": builds[start : start + params["limit"]], "total": len(builds)}
        build_id = path.split("/")[2]
        return [{"status": status} for status in self.dependencies.get(build_id, ())]


def build(name, *, drv=None, features=(), aggregate=False, machine=None):
    return {
        "id": name,
        "system": "x86_64-linux",
        "drv_path": drv or name,
        "required_features": features,
        "is_aggregate": aggregate,
        "agent_machine_id": machine,
    }


class PolicyTests(unittest.TestCase):
    def test_qemu_waits_for_native_and_rejects_untrusted_arm(self):
        native_feature = "circus-extras-native-arm"
        qemu_feature = "circus-extras-qemu-arm"
        allowed = dict(
            build("allowed", features=(native_feature, qemu_feature)),
            system="aarch64-linux", created_at="2020-01-01T00:00:00Z",
        )
        untrusted = dict(
            allowed, id="untrusted", drv_path="untrusted",
            required_features=(qemu_feature, "circus-extras-block-qemu-arm"),
        )
        circus = FakeCircus(pending=[allowed, untrusted])
        count = lambda inflight: arm_overflow_queue(circus, circus, inflight, 10, 2)[0]["qemu_overflow_count"]
        self.assertEqual(count(1), 0)
        self.assertEqual(count(0), 1)
        circus.sessions = [{
            "machine_id": "native", "systems": ["aarch64-linux"], "current_jobs": 0,
            "max_jobs": 2, "supported_features": [native_feature, qemu_feature],
            "mandatory_features": [native_feature],
        }]
        self.assertEqual(count(0), 0)

    def test_ready_count_ignores_blocked_and_incompatible_work(self):
        circus = FakeCircus(
            pending=[
                build("ready"), build("alias", drv="ready"),
                build("blocked"), build("needs-kvm", features=("kvm",)),
                build("aggregate", aggregate=True), build("running-twice", drv="running"),
            ],
            running=[build("running")],
            dependencies={"ready": ("succeeded",), "blocked": ("pending",)},
        )
        self.assertEqual(ready_queue(circus, "x86_64-linux", [], 100, 9)[0]["count"], 1)

    def test_queue_is_read_oldest_first_in_dispatch_order(self):
        # The API lists newest first: index 0 is the newest build.
        rows = [
            dict(build(f"new-{n}"), created_at=f"2026-01-02T00:{n:02}:00Z", priority=0)
            for n in reversed(range(150))
        ] + [
            dict(build("old"), created_at="2026-01-01T00:00:00Z", priority=0),
            dict(build("bumped"), created_at="2026-01-01T12:00:00Z", priority=10),
        ]
        circus = FakeCircus(pending=rows)
        queued = [row["id"] for row in circus.queued()]
        self.assertEqual(queued[:3], ["bumped", "old", "new-0"])
        self.assertEqual(len(queued), 152)
        self.assertEqual([row["id"] for row in circus.queued(rows=100)][:2], ["bumped", "old"])

    def test_ready_count_sees_old_ready_work_behind_new_blocked_work(self):
        blocked = [
            dict(build(f"new-{n}"), created_at=f"2026-01-02T00:{n:02}:00Z")
            for n in reversed(range(120))
        ]
        ready = dict(build("ready"), created_at="2026-01-01T00:00:00Z")
        circus = FakeCircus(
            pending=blocked + [ready],
            dependencies={row["id"]: ("pending",) for row in blocked} | {"ready": ("succeeded",)},
        )
        self.assertEqual(ready_queue(circus, "x86_64-linux", [], 100, 9)[0]["count"], 1)

    def test_qemu_overflow_sees_branch_work_behind_new_pull_requests(self):
        native_feature = "circus-extras-native-arm"
        qemu_feature = "circus-extras-qemu-arm"
        prs = [
            dict(
                build(f"pr-{n}", features=(native_feature, "circus-extras-block-qemu-arm")),
                system="aarch64-linux", created_at=f"2020-01-02T00:{n:02}:00Z",
            )
            for n in reversed(range(150))
        ]
        branch = dict(
            build("branch", features=(native_feature, qemu_feature)),
            system="aarch64-linux", created_at="2020-01-01T00:00:00Z",
        )
        circus = FakeCircus(pending=prs + [branch], dependencies={"branch": ("succeeded",)})
        self.assertEqual(arm_overflow_queue(circus, circus, 0, 100, 2)[0]["qemu_overflow_count"], 1)

    def test_assignment_overrides_stale_worker_counter(self):
        circus = FakeCircus(
            running=[build("assigned", machine="123")],
            sessions=[
                {"machine_id": "123", "name": "one", "current_jobs": 0, "connected": False},
                {"machine_id": "456", "name": "two", "current_jobs": 0, "connected": True},
            ],
        )
        self.assertEqual(
            assigned_workers(circus, circus),
            [
                {"name": "one", "current_jobs": 1, "status_text": "busy"},
                {"name": "two", "current_jobs": 0, "status_text": "idle"},
            ],
        )

    def test_unknown_assignment_blocks_deletion(self):
        circus = FakeCircus(running=[build("assigned", machine="missing")])
        with self.assertRaisesRegex(ValueError, "unknown worker sessions"):
            assigned_workers(circus, circus)

    def test_complete_inventory_errors_if_truncated(self):
        circus = FakeCircus(running=[build("one"), build("two")])
        with self.assertRaisesRegex(ValueError, "complete assignment inventory"):
            list(circus.builds("running", limit=1, complete=True))


if __name__ == "__main__":
    unittest.main()
