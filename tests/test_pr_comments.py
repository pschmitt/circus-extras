import unittest
from uuid import UUID

from circus_extras.pr_comments import GitHub, MARKER, comment_body, merge_evaluations


class FakeGitHub(GitHub):
    def __init__(self, *heads, state="open", comments=None):
        self.heads = iter(heads)
        self.writes = []
        self.state = state
        self.comments = comments

    def request(self, repo, path, method="GET", body=None, **query):
        if method != "GET":
            self.writes.append((path, method, body))
        elif path == "pulls/2":
            return {"state": self.state, "head": {"sha": next(self.heads)}}
        elif self.comments is not None:
            return self.comments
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

    def test_a_merged_pull_request_still_gets_its_final_numbers(self):
        github = FakeGitHub("tip", "tip", state="closed")
        github.update_comment("owner/repo", 2, "tip", "app[bot]", "updated")
        self.assertEqual(github.writes, [("issues/comments/7", "PATCH", {"body": "updated"})])

    def test_a_closed_pull_request_gets_no_new_comment(self):
        github = FakeGitHub("tip", "tip", state="closed", comments=[])
        github.update_comment("owner/repo", 2, "tip", "app[bot]", "new")
        self.assertEqual(github.writes, [])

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


    def test_held_pull_request_builds_are_explained_and_offer_approve_and_build(self):
        evaluation = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        arm = {"status": "pending", "system": "aarch64-linux",
               "required_features": ["circus-extras-block-native-arm", "circus-extras-block-qemu-arm"]}
        builds = [{"status": "succeeded"}, arm, dict(arm), {"status": "pending", "system": "x86_64-linux"}]
        body = comment_body(evaluation, builds, "https://build.example.com", dashboard=True)
        base = f"https://build.example.com/evaluation/{UUID(int=1)}"
        self.assertIn("**2 builds are held**", body)
        self.assertIn("ARM runners", body)
        # The callout carries the only Approve and build link; the footer does not repeat it.
        self.assertEqual(body.count(f"({base}/force)"), 1)
        self.assertIn(f"> **[▶️ Approve and build]({base}/force)**", body)
        # Bumping cannot move held builds: the bump link counts the others only.
        self.assertIn(f"⏫ [Bump 1 queued to front]({base}/bump)", body)
        plain = comment_body(evaluation, builds, "https://ci.example.com")
        self.assertIn("on the dashboard", plain)
        self.assertNotIn("/force", plain)

    def test_queued_evaluation_warns_without_tables(self):
        queued = {"id": str(UUID(int=1)), "status": "pending", "commit_hash": "a" * 40}
        other = {"id": str(UUID(int=2)), "status": "completed", "commit_hash": "a" * 40}
        jobsets = [
            {"name": "cloud", "evaluation": queued, "builds": []},
            {"name": "workstations", "evaluation": other, "builds": [{"status": "succeeded"}]},
        ]
        body = comment_body(queued, [{"status": "succeeded"}], "https://ci.example.com", jobsets=jobsets)
        self.assertIn("> [!WARNING]", body)
        self.assertIn("Evaluation queued", body)
        self.assertNotIn("| Jobset |", body)
        self.assertNotIn("Succeeded |", body)
        self.assertNotIn("🟩", body)

class MergeEvaluationTests(unittest.TestCase):
    def test_comment_covers_every_jobset_of_the_pull_request(self):
        cached = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        cloud = {"id": str(UUID(int=2)), "status": "completed", "commit_hash": "a" * 40}
        builds = {
            cached["id"]: [{"status": "succeeded", "drv_path": f"d{n}"} for n in range(3)],
            # d0 is shared and still queued in the cloud jobset.
            cloud["id"]: [{"status": "pending", "drv_path": "d0"}, {"status": "succeeded", "drv_path": "c1"}],
        }
        evaluation, merged = merge_evaluations([cached, cloud], builds)
        self.assertEqual(evaluation["id"], cloud["id"])
        self.assertEqual(len(merged), 4)
        body = comment_body(evaluation, merged, "https://ci.example.com")
        self.assertIn("Builds are still running", body)
        self.assertIn("3/4 jobs complete", body)
        self.assertNotIn("All builds passed", body)

    def test_aliases_count_as_jobs_like_the_jobset_rows(self):
        arm = {"id": "arm", "status": "completed", "commit_hash": "a" * 40}
        x86 = {"id": "x86", "status": "completed", "commit_hash": "a" * 40}
        builds = {
            # packages.default aliases packages.rbw: two jobs, one derivation.
            "arm": [{"status": "pending", "job_name": "packages.rbw", "drv_path": "d"},
                    {"status": "pending", "job_name": "packages.default", "drv_path": "d"}],
            "x86": [{"status": "succeeded", "job_name": "packages.rbw", "drv_path": "x"}],
        }
        _, merged = merge_evaluations([arm, x86], builds)
        self.assertEqual(len(merged), 3)

    def test_a_running_jobset_keeps_the_comment_active(self):
        done = {"id": "done", "status": "completed", "commit_hash": "a" * 40}
        busy = {"id": "busy", "status": "running", "commit_hash": "a" * 40}
        evaluation, _ = merge_evaluations([done, busy], {"done": [], "busy": []})
        self.assertEqual(evaluation["status"], "running")

    def test_comment_lists_each_jobset_with_its_own_counts(self):
        cached = {"id": str(UUID(int=1)), "status": "completed", "commit_hash": "a" * 40}
        cloud = {"id": str(UUID(int=2)), "status": "completed", "commit_hash": "a" * 40}
        jobsets = [
            {"name": "workstations", "evaluation": cached, "builds": [{"status": "succeeded"}] * 3},
            {"name": "cloud", "evaluation": cloud, "builds": [{"status": "succeeded"}, {"status": "pending"}]},
        ]
        builds = [build for jobset in jobsets for build in jobset["builds"]]
        body = comment_body(cloud, builds, "https://ci.example.com", jobsets=jobsets)
        self.assertIn(f"| ⏳ | [`cloud`](https://ci.example.com/evaluation/{UUID(int=2)}) | 1 | 0 | 0 | 1 |", body)
        self.assertIn("| ✅ | [`workstations`]", body)
        self.assertLess(body.index("`cloud`"), body.index("`workstations`"))
        # A single jobset needs no breakdown.
        self.assertNotIn("| Jobset |", comment_body(cloud, builds, "https://ci.example.com", jobsets=jobsets[1:]))
