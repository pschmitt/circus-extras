from functools import partial
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from circus_extras.github_webhook import (
    APP_PATH, MAX_SPOOL_AGE, ApprovalStore, Handler, Spool, arm_pr_approval, maintainer_approval,
    project_for, signature,
)


PROJECT = UUID(int=1)
SECRET = b"test-webhook-secret"


class StockCircus:
    url = "http://unused.invalid/api/v1"

    def __init__(self, failures=()):
        self.opener = self
        self.deliveries = []
        self.failures = list(failures)

    def get(self, path, *, limit, offset):
        assert path == "/projects" and limit == 100
        rows = [
            {"id": str(UUID(int=2)), "repository_url": "https://example.com/owner/repo"},
            {"id": str(PROJECT), "repository_url": "git@github.com:Owner/Repo.git"},
        ]
        return {"items": rows[offset : offset + 1], "total": len(rows)}

    def open(self, request, *, timeout):
        if self.failures:
            raise self.failures.pop(0)
        self.deliveries.append(request)
        return self

    failures = ()

    status = 200

    def read(self, size):
        return b'{"accepted":true}'

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WebhookTest(unittest.TestCase):
    def test_reopen_is_independent_of_worker_approval_and_uses_the_signed_head(self):
        with TemporaryDirectory() as directory:
            authors = Path(directory) / "authors"
            authors.write_text("[123]")
            store = ApprovalStore("test", authors, "psql")
            commit = "a" * 40
            payload = {"action": "reopened", "number": 42, "pull_request": {
                "user": {"id": 124},
                "head": {"sha": commit, "repo": {"full_name": "fork/repo"}},
                "base": {"ref": "main"},
                "draft": False,
                "state": "open",
                "updated_at": "2026-11-30T15:00:00Z",
            }}
            with patch.object(store, "run") as run:
                store.record(payload, "owner/repo", PROJECT)
                self.assertIn("reopen_pull_request", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs, {
                    "project": PROJECT, "number": 42, "commit": commit,
                    "base": "main", "reopened": "2026-11-30T15:00:00+00:00",
                })
                run.reset_mock()
                payload["pull_request"]["draft"] = True
                store.record(payload, "owner/repo", PROJECT)
                run.assert_not_called()

    def test_pr_approval_requires_a_same_repository_non_draft_source(self):
        repo = {"full_name": "Owner/Repo"}
        pr = {
            "user": {"id": 123},
            "head": {"repo": repo, "sha": "a" * 40},
            "base": {"repo": repo, "ref": "main"},
            "draft": False,
            "state": "open",
        }
        payload = {"action": "ready_for_review", "number": 42, "pull_request": pr}
        self.assertEqual(arm_pr_approval(payload, "owner/repo", {123}), (42, "a" * 40))
        self.assertIsNone(arm_pr_approval(payload, "owner/repo", {124}))
        pr["head"]["repo"] = {"full_name": "fork/repo"}
        self.assertIsNone(arm_pr_approval(payload, "owner/repo", {123}))

    def test_a_maintainer_review_approves_the_reviewed_commit(self):
        commit = "b" * 40
        payload = {
            "action": "submitted",
            "repository": {"full_name": "Owner/Repo"},
            "review": {"state": "approved", "user": {"id": 123}, "commit_id": commit},
            "pull_request": {"number": 42, "state": "open"},
        }
        self.assertEqual(maintainer_approval("pull_request_review", payload, "owner/repo", {123}), (42, commit))
        # Someone else's approval, or a review that is not one, approves nothing.
        self.assertIsNone(maintainer_approval("pull_request_review", payload, "owner/repo", {124}))
        payload["review"]["state"] = "commented"
        self.assertIsNone(maintainer_approval("pull_request_review", payload, "owner/repo", {123}))
        payload["review"]["state"] = "approved"
        self.assertIsNone(maintainer_approval("pull_request_review", payload, "other/repo", {123}))

    def test_letting_workflows_run_approves_their_commit(self):
        commit = "c" * 40
        run = {"event": "pull_request", "head_sha": commit, "status": "queued", "conclusion": None,
               "actor": {"id": 999}, "triggering_actor": {"id": 123}}
        payload = {"action": "requested", "repository": {"full_name": "owner/repo"}, "workflow_run": run}
        self.assertEqual(maintainer_approval("workflow_run", payload, "owner/repo", {123}), (None, commit))
        # The run GitHub holds is started as the contributor: no approval yet.
        run["triggering_actor"] = {"id": 999}
        self.assertIsNone(maintainer_approval("workflow_run", payload, "owner/repo", {123}))
        run["triggering_actor"] = {"id": 123}
        run["conclusion"] = "action_required"
        self.assertIsNone(maintainer_approval("workflow_run", payload, "owner/repo", {123}))
        run["conclusion"] = None
        run["event"] = "push"
        self.assertIsNone(maintainer_approval("workflow_run", payload, "owner/repo", {123}))

    def test_store_approves_by_number_or_by_commit(self):
        with TemporaryDirectory() as directory:
            authors = Path(directory) / "authors"
            authors.write_text("[123]")
            store = ApprovalStore("test", authors, "psql")
            review = {"action": "submitted", "repository": {"full_name": "owner/repo"},
                      "review": {"state": "APPROVED", "user": {"id": 123}, "commit_id": "d" * 40},
                      "pull_request": {"number": 7, "state": "open"}}
            run = {"action": "completed", "repository": {"full_name": "owner/repo"},
                   "workflow_run": {"event": "pull_request", "head_sha": "e" * 40, "conclusion": "success",
                                    "triggering_actor": {"id": 123}}}
            with patch.object(store, "run") as call:
                store.record_maintainer("pull_request_review", review, "owner/repo")
                self.assertIn("approve_pull_request(", call.call_args.args[0])
                self.assertEqual(call.call_args.kwargs["number"], 7)
                store.record_maintainer("workflow_run", run, "owner/repo")
                self.assertIn("approve_pull_request_commit(", call.call_args.args[0])
                self.assertEqual(call.call_args.kwargs["commit"], "e" * 40)

    def test_routes_signed_events_and_translates_ready_pull_requests(self):
        circus = StockCircus()
        self.assertEqual(project_for(circus, "owner/repo"), PROJECT)
        with TemporaryDirectory() as directory:
            secret_file = Path(directory) / "secret"
            secret_file.write_bytes(SECRET)
            spool = Spool(Path(directory) / "spool", circus, secret_file)
            handler = partial(Handler, spool=spool, secret_file=secret_file)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}{APP_PATH}"
                    self.assertEqual(self.deliver(url, "opened", signed=False), 401)
                    self.assertEqual(self.deliver(url, "ready_for_review", draft=True), 202)
                    self.assertEqual(self.deliver(url, "ready_for_review"), 202)
                finally:
                    server.shutdown()
                    thread.join()
            self.assertEqual(len(spool.pending()), 2)
            self.assertTrue(spool.drain())
            self.assertEqual(spool.pending(), [])

        delivery, = circus.deliveries
        self.assertEqual(delivery.full_url, f"{circus.url}/webhooks/{PROJECT}/github")
        self.assertEqual(json.loads(delivery.data)["action"], "opened")
        self.assertEqual(delivery.get_header("X-hub-signature-256"), signature(SECRET, delivery.data))

    def test_spool_retries_in_order_while_circus_is_unavailable(self):
        unavailable = HTTPError("http://circus", 502, "Bad Gateway", {}, None)
        circus = StockCircus(failures=[unavailable, URLError("refused")])
        now = [1000.0]
        with TemporaryDirectory() as directory:
            secret_file = Path(directory) / "secret"
            secret_file.write_bytes(SECRET)
            spool = Spool(Path(directory) / "spool", circus, secret_file, clock=lambda: now[0])
            for before, after in (("a" * 40, "b" * 40), ("b" * 40, "c" * 40)):
                spool.add("pull_request", self.payload("synchronize", before=before, after=after))
            self.assertFalse(spool.drain())
            self.assertFalse(spool.drain())
            self.assertEqual(len(spool.pending()), 2)
            # A restarted router picks the spool up where the last one stopped.
            spool = Spool(spool.directory, circus, secret_file, clock=lambda: now[0])
            self.assertTrue(spool.drain())
            self.assertEqual(spool.pending(), [])
        self.assertEqual(
            [json.loads(delivery.data)["before"] for delivery in circus.deliveries], ["a" * 40, "b" * 40],
        )

    def test_spool_drops_rejected_and_expired_deliveries(self):
        rejected = HTTPError("http://circus", 400, "Bad Request", {}, None)
        circus = StockCircus(failures=[rejected])
        now = [1000.0]
        with TemporaryDirectory() as directory:
            secret_file = Path(directory) / "secret"
            secret_file.write_bytes(SECRET)
            spool = Spool(Path(directory) / "spool", circus, secret_file, clock=lambda: now[0])
            spool.add("pull_request", self.payload("synchronize"))
            self.assertTrue(spool.drain())
            spool.add("pull_request", self.payload("synchronize"))
            now[0] += MAX_SPOOL_AGE + 1
            self.assertTrue(spool.drain())
            self.assertEqual(spool.pending(), [])
        self.assertEqual(circus.deliveries, [])

    @staticmethod
    def payload(action, *, draft=False, **extra):
        return json.dumps({
            "repository": {"full_name": "owner/repo"},
            "pull_request": {"draft": draft},
            "action": action,
            **extra,
        }).encode()

    @staticmethod
    def deliver(url, action, *, signed=True, draft=False):
        body = WebhookTest.payload(action, draft=draft)
        request = Request(url, data=body, headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": signature(SECRET, body) if signed else "invalid",
        })
        try:
            with urlopen(request, timeout=5) as response:
                return response.status
        except HTTPError as error:
            error.close()
            return error.code
