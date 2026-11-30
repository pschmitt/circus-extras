import unittest
from uuid import UUID

from circus_extras.pr_comments import GitHub, MARKER, comment_body


class FakeGitHub(GitHub):
    def __init__(self, *heads):
        self.heads = iter(heads)
        self.writes = []

    def request(self, repo, path, method="GET", body=None, **query):
        if method != "GET":
            self.writes.append((path, method, body))
        elif path == "pulls/2":
            return {"state": "open", "head": {"sha": next(self.heads)}}
        else:
            return [
                {"id": 5, "body": MARKER, "user": {"login": "human"}},
                {"id": 6, "body": "unrelated", "user": {"login": "app[bot]"}},
                {"id": 7, "body": MARKER, "user": {"login": "app[bot]"}},
            ]


class PRCommentTests(unittest.TestCase):
    def test_comment_updates_only_the_apps_marked_comment(self):
        github = FakeGitHub("tip", "tip")
        github.update_comment("owner/repo", 2, "tip", "app[bot]", "updated")
        self.assertEqual(
            github.writes,
            [("issues/comments/7", "PATCH", {"body": "updated"})],
        )

    def test_comment_does_not_write_after_head_changes(self):
        github = FakeGitHub("tip", "new-tip")
        github.update_comment("owner/repo", 2, "tip", "app[bot]", "updated")
        self.assertEqual(github.writes, [])

    def test_comment_reports_evaluation_and_build_progress(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        body = comment_body(
            evaluation, [{"status": "succeeded"}, {"status": "running"}], "https://ci.example.com",
        )
        self.assertIn("Builds are still running", body)
        self.assertIn("1/2 jobs complete", body)
        self.assertIn(f"https://ci.example.com/evaluation/{UUID(int=1)})", body)
        self.assertNotIn("failed job", body)

    def test_dashboard_comments_link_straight_to_the_failures(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        builds = [{"status": "failed"}, {"status": "dependency_failed"}, {"status": "succeeded"}]
        body = comment_body(evaluation, builds, "https://build.example.com", dashboard=True)
        self.assertIn(f"[View evaluation details](https://build.example.com/evaluation/{UUID(int=1)})", body)
        self.assertIn(f"[2 failed jobs](https://build.example.com/evaluation/{UUID(int=1)}/fail)", body)
