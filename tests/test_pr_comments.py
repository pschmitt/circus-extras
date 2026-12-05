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

    def test_comment_uses_callouts_progress_and_lists_failures(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "b" * 40}
        builds = [
            {"id": str(UUID(int=10)), "job_name": "checks.fmt", "system": "x86_64-linux", "status": "failed",
             "started_at": "2026-11-30T10:00:00Z", "completed_at": "2026-11-30T10:00:30Z"},
            {"id": str(UUID(int=11)), "job_name": "packages.app", "system": "aarch64-linux", "status": "succeeded",
             "started_at": "2026-11-30T10:00:00Z", "completed_at": "2026-11-30T10:04:12.123456789Z"},
        ]
        body = comment_body(evaluation, builds, "https://build.example.com", dashboard=True)
        self.assertIn("> [!CAUTION]", body)
        self.assertIn("❌ **Some builds failed** · 2/2 jobs complete · ⏱️ longest job 4m 12s", body)
        base = f"https://build.example.com/evaluation/{UUID(int=1)}"
        self.assertIn(f'[🟩]({base}/ok "1 succeeded")' * 10 + f'[🟥]({base}/fail "1 failed")' * 10, body)
        self.assertIn(f"- [`checks.fmt`](https://build.example.com/build/{UUID(int=10)}) · `x86_64-linux`", body)
        self.assertIn("<details><summary>📋 All 2 jobs</summary>", body)
        passed = comment_body(evaluation, builds[1:], "https://build.example.com")
        self.assertIn("> [!TIP]", passed)
        self.assertNotIn("Failed job", passed)

    def test_dashboard_comments_link_straight_to_the_failures(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        builds = [{"status": "failed"}, {"status": "dependency_failed"}, {"status": "succeeded"}]
        body = comment_body(evaluation, builds, "https://build.example.com", dashboard=True)
        self.assertIn(f"[**View evaluation details**](https://build.example.com/evaluation/{UUID(int=1)})", body)
        self.assertIn(f"[2 failed jobs](https://build.example.com/evaluation/{UUID(int=1)}/fail)", body)

    def test_plain_comments_keep_unlinked_squares_and_no_bump_link(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        body = comment_body(evaluation, [{"status": "succeeded"}, {"status": "pending"}], "https://ci.example.com")
        self.assertIn("🟩" * 10 + "⬜" * 10, body)
        self.assertNotIn("/bump", body)

    def test_dashboard_comments_link_the_queued_jobs_to_the_bump_button(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        builds = [{"status": "succeeded"}, {"status": "running"}, {"status": "pending"}, {"status": "pending"}]
        body = comment_body(evaluation, builds, "https://build.example.com", dashboard=True)
        base = f"https://build.example.com/evaluation/{UUID(int=1)}"
        self.assertIn(f'[🟦]({base}/run "1 running")', body)
        self.assertIn(f"⏫ [Bump 2 queued to front]({base}/bump)", body)
        done = comment_body(evaluation, builds[:2], "https://build.example.com", dashboard=True)
        self.assertNotIn("/bump", done)
