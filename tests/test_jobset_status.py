from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

from circus_extras.jobset_status import jobset_state, sync

PROJECT = str(UUID(int=1))
JOBSET = str(UUID(int=2))
ARM = str(UUID(int=3))


def evaluation(number, jobset=JOBSET, status="completed", commit="a" * 40, **extra):
    return {"id": str(UUID(int=100 + number)), "jobset_id": jobset, "status": status,
            "commit_hash": commit, "evaluation_time": datetime.now(timezone.utc).isoformat(), **extra}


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
            return [{"status": status} for status in self.builds.get(params["evaluation_id"], [])]
        raise AssertionError(path)


class FakeGitHub:
    def __init__(self):
        self.posts = []

    def request(self, repo, path, method="GET", body=None, **query):
        self.posts.append((repo, path, method, body))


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
        self.assertEqual(json.loads(self.state.read_text())["o/r@" + "a" * 40 + "/main-arm"], "success")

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
