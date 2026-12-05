from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

from io import BytesIO
from urllib.error import HTTPError

from circus_extras.jobset_status import log_tail, waiting_for, check_run, jobset_state, sync

PROJECT = str(UUID(int=1))
JOBSET = str(UUID(int=2))
ARM = str(UUID(int=3))


def evaluation(number, jobset=JOBSET, status="completed", commit="a" * 40, age=timedelta(), **extra):
    return {"id": str(UUID(int=100 + number)), "jobset_id": jobset, "status": status,
            "commit_hash": commit, "evaluation_time": (datetime.now(timezone.utc) - age).isoformat(), **extra}


class FakeCircus:
    def __init__(self, evaluations, builds):
        self.evaluations = evaluations
        self.builds = builds
        self.build_reads = []

    def items(self, path, **params):
        if path == "/projects":
            return [{"id": PROJECT, "repository_url": "https://github.com/o/r"}]
        if path == f"/projects/{PROJECT}/jobsets":
            return [{"id": JOBSET, "name": "main"}, {"id": ARM, "name": "main-arm"}]
        if path == "/evaluations":
            return self.evaluations
        if path == "/builds":
            self.build_reads.append(params["evaluation_id"])
            return [{"id": f"b{index}", "job_name": f"job{index}", "system": "x86_64-linux", "status": status}
                    for index, status in enumerate(self.builds.get(params["evaluation_id"], []))]
        raise AssertionError(path)


class FakeGitHub:
    def __init__(self):
        self.posts = []

    def request(self, repo, path, method="GET", body=None, **query):
        self.posts.append((repo, path, method, body))
        if path == "check-runs":
            return {"id": 42}
        return None


class NoChecksGitHub(FakeGitHub):
    def request(self, repo, path, method="GET", body=None, **query):
        if path.startswith("check-runs"):
            raise HTTPError("https://api.github.com", 403, "no", {}, BytesIO())
        return super().request(repo, path, method, body, **query)


class CheckRunTests(unittest.TestCase):
    def test_check_run_reports_progress_and_lists_failed_jobs(self):
        builds = [{"id": "x", "job_name": "checks.fmt", "system": "x86_64-linux", "status": "failed"},
                  {"id": "y", "job_name": "packages.app", "system": "aarch64-linux", "status": "succeeded"}]
        body = check_run({"id": "e", "status": "completed"}, builds, "main", "https://build.example.com")
        self.assertEqual((body["name"], body["status"], body["conclusion"]), ("circus / main", "completed", "failure"))
        self.assertEqual(body["output"]["title"], "1 of 2 builds failed")
        self.assertIn("[checks.fmt](https://build.example.com/#build/x)", body["output"]["text"])
        self.assertEqual(body["details_url"], "https://build.example.com/#eval/e")
        running = check_run({"id": "e", "status": "running", "attrs_done": 3, "attrs_total": 9}, [], "main")
        self.assertEqual((running["status"], running["output"]["title"]), ("in_progress", "Evaluating · 3/9 attributes"))
        superseded = check_run({"id": "e", "status": "cancelled", "superseded_by": "f"}, [], "main")
        self.assertEqual(superseded["conclusion"], "skipped")

    def test_check_run_explains_queued_running_and_failed_jobs(self):
        builds = [
            {"id": "f", "job_name": "hosts.a", "system": "x86_64-linux", "status": "failed"},
            {"id": "r", "job_name": "hosts.b", "system": "x86_64-linux", "status": "running",
             "started_at": "2026-12-05T17:53:16Z"},
            {"id": "q", "job_name": "hosts.c", "system": "aarch64-linux", "status": "pending"},
        ]
        body = check_run({"id": "e", "status": "completed"}, builds, "cloud",
                         notes={"q": "2 dependencies"}, logs={"f": "error: boom"})
        text = body["output"]["text"]
        self.assertIn("| hosts.b | `x86_64-linux` | 17:53 UTC |", text)
        self.assertIn("| hosts.c | `aarch64-linux` | 2 dependencies |", text)
        self.assertIn("```\nerror: boom\n```", text)

    def test_a_shared_derivation_names_its_running_build_and_the_other_waiters(self):
        class Evaluations:
            def get(self, path):
                return {"pr_number": 1221}
        running = {"/nix/store/x.drv": {"id": "r", "evaluation_id": "e2", "started_at": "2026-12-05T17:53:16Z"}}
        from collections import Counter
        note = waiting_for(Evaluations(), {"id": "q", "drv_path": "/nix/store/x.drv"}, running,
                           Counter({"/nix/store/x.drv": 8}), {}, "https://build.example.com")
        self.assertEqual(note, "the same derivation, building for [PR #1221](https://build.example.com/#build/r)"
                               " since 17:53 UTC · 7 more evaluations wait for it too")

    def test_log_tail_keeps_the_last_lines_without_colours(self):
        body = "".join(f"\x1b[31mline {n}\x1b[0m\n" for n in range(40)).encode()
        tail = log_tail(body).splitlines()
        self.assertEqual((len(tail), tail[0], tail[-1]), (25, "line 15", "line 39"))

    def test_checks_are_created_once_then_updated_pull_requests_included(self):
        main, pull = evaluation(1, status="running"), evaluation(2, pr_number=7, commit="b" * 40)
        circus = FakeCircus([main, pull], {pull["id"]: ["succeeded"]})
        github = FakeGitHub()
        sync(circus, github, self.temp_state(), timedelta(hours=1), checks=True)
        paths = [(path, method) for _, path, method, _ in github.posts]
        self.assertIn(("check-runs", "POST"), paths)
        self.assertNotIn(("statuses/" + "b" * 40, "POST"), paths)   # no status for a pull request
        self.assertEqual(sum(path == "check-runs" for path, _ in paths), 2)
        github.posts.clear()
        main["status"] = "completed"
        circus.builds[main["id"]] = ["succeeded"]
        sync(circus, github, self.state, timedelta(hours=1), checks=True)
        self.assertIn(("check-runs/42", "PATCH"), [(path, method) for _, path, method, _ in github.posts])
        github.posts.clear()
        sync(circus, github, self.state, timedelta(hours=1), checks=True)
        self.assertEqual(github.posts, [])                           # nothing changed

    def test_check_run_replaces_the_status_but_an_earlier_status_is_finished(self):
        main, arm = evaluation(1), evaluation(2, jobset=ARM, status="running")
        circus = FakeCircus([main, arm], {main["id"]: ["succeeded"]})
        state = self.temp_state()
        state.write_text(json.dumps({"o/r@" + "a" * 40 + "/main": "pending"}))   # posted before checks
        github = FakeGitHub()
        sync(circus, github, state, timedelta(hours=1), checks=True)
        statuses = [body["context"] for _, path, _, body in github.posts if path.startswith("statuses/")]
        self.assertEqual(statuses, ["circus/jobset/main"])          # finished, main-arm gets none
        self.assertEqual(sum(path == "check-runs" for _, path, _, _ in github.posts), 2)

    def test_missing_permission_skips_checks_but_keeps_statuses(self):
        main = evaluation(1)
        circus = FakeCircus([main], {main["id"]: ["succeeded"]})
        github = NoChecksGitHub()
        self.assertEqual(sync(circus, github, self.temp_state(), timedelta(hours=1), checks=True), 0)
        self.assertEqual([path for _, path, _, _ in github.posts], ["statuses/" + "a" * 40])

    def test_old_pushes_get_no_new_check_run(self):
        old = evaluation(1, age=timedelta(hours=10))
        circus = FakeCircus([old], {old["id"]: ["succeeded"]})
        github = FakeGitHub()
        sync(circus, github, self.temp_state(), timedelta(hours=24), checks=True)
        self.assertEqual([path for _, path, _, _ in github.posts], ["statuses/" + "a" * 40])

    def temp_state(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "statuses.json"
        return self.state


class JobsetStateTests(unittest.TestCase):
    def test_states_follow_circus(self):
        self.assertEqual(jobset_state({"status": "running"}, []), "pending")
        self.assertIsNone(jobset_state({"status": "running"}, [{"status": "pending"}]))
        self.assertIsNone(jobset_state({"status": "pending"}, []))
        self.assertEqual(jobset_state({"status": "completed"}, [{"status": "succeeded"}]), "success")
        self.assertEqual(jobset_state({"status": "completed"}, [{"status": "succeeded"}, {"status": "running"}]), "pending")
        self.assertEqual(jobset_state({"status": "completed"}, [{"status": "succeeded"}, {"status": "failed"}]), "failure")
        self.assertEqual(jobset_state({"status": "completed", "error_message": "boom"}, [{"status": "succeeded"}]), "failure")
        self.assertEqual(jobset_state({"status": "completed"}, []), "failure")
        self.assertEqual(jobset_state({"status": "timed_out"}, []), "failure")


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "statuses.json"

    def test_posts_each_jobset_once_and_only_on_change(self):
        main, arm = evaluation(1), evaluation(2, jobset=ARM)
        circus = FakeCircus([main, arm], {main["id"]: ["succeeded"], arm["id"]: ["running"]})
        github = FakeGitHub()
        self.assertEqual(sync(circus, github, self.state, timedelta(hours=1), "https://build.example.com"), 0)
        posted = {body["context"]: body["state"] for _, _, _, body in github.posts}
        self.assertEqual(posted, {"circus/jobset/main": "success", "circus/jobset/main-arm": "pending"})
        self.assertEqual(github.posts[0][:3], ("o/r", "statuses/" + "a" * 40, "POST"))
        self.assertEqual(github.posts[0][3]["target_url"], f"https://build.example.com/#eval/{main['id']}")

        github.posts.clear()
        circus.build_reads.clear()
        circus.builds[arm["id"]] = ["succeeded"]
        sync(circus, github, self.state, timedelta(hours=1))
        self.assertEqual([body["context"] for *_, body in github.posts], ["circus/jobset/main-arm"])
        self.assertEqual(circus.build_reads, [arm["id"]])  # the final main status is not read again
        self.assertEqual(json.loads(self.state.read_text())["o/r@" + "a" * 40 + "/main-arm"]["status"], "success")

    def test_skips_pull_requests_superseded_and_older_duplicates(self):
        newest = evaluation(1)
        older = evaluation(2)          # same commit and jobset, listed after the newest
        rows = [newest, older, evaluation(3, pr_number=7, commit="b" * 40),
                evaluation(4, superseded_by=str(UUID(int=9)), commit="c" * 40)]
        circus = FakeCircus(rows, {newest["id"]: ["succeeded"], older["id"]: ["failed"]})
        github = FakeGitHub()
        sync(circus, github, self.state, timedelta(hours=1))
        self.assertEqual([(path, body["state"]) for _, path, _, body in github.posts],
                         [("statuses/" + "a" * 40, "success")])

    def test_a_failed_post_is_retried_next_time(self):
        main = evaluation(1)
        circus = FakeCircus([main], {main["id"]: ["succeeded"]})

        class Broken(FakeGitHub):
            def request(self, *args, **kwargs):
                raise OSError("down")

        self.assertEqual(sync(circus, Broken(), self.state, timedelta(hours=1)), 1)
        github = FakeGitHub()
        sync(circus, github, self.state, timedelta(hours=1))
        self.assertEqual(len(github.posts), 1)


if __name__ == "__main__":
    unittest.main()
