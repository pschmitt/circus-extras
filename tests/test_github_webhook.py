from functools import partial
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

from circus_extras.github_webhook import APP_PATH, Handler, arm_pr_approval, project_for, signature


PROJECT = UUID(int=1)
SECRET = b"test-webhook-secret"


class StockCircus:
    url = "http://unused.invalid/api/v1"

    def __init__(self):
        self.opener = self
        self.deliveries = []

    def get(self, path, *, limit, offset):
        assert path == "/projects" and limit == 100
        rows = [
            {"id": str(UUID(int=2)), "repository_url": "https://example.com/owner/repo"},
            {"id": str(PROJECT), "repository_url": "git@github.com:Owner/Repo.git"},
        ]
        return {"items": rows[offset : offset + 1], "total": len(rows)}

    def open(self, request, *, timeout):
        self.deliveries.append(request)
        return self

    status = 200

    def read(self, size):
        return b'{"accepted":true}'

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WebhookTest(unittest.TestCase):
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

    def test_routes_signed_events_and_translates_ready_pull_requests(self):
        circus = StockCircus()
        self.assertEqual(project_for(circus, "owner/repo"), PROJECT)
        with TemporaryDirectory() as directory:
            secret_file = Path(directory) / "secret"
            secret_file.write_bytes(SECRET)
            handler = partial(Handler, circus=circus, secret_file=secret_file)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}{APP_PATH}"
                    self.assertEqual(self.deliver(url, "opened", signed=False), 401)
                    self.assertEqual(self.deliver(url, "ready_for_review", draft=True), 202)
                    self.assertEqual(self.deliver(url, "ready_for_review"), 200)
                finally:
                    server.shutdown()
                    thread.join()

        delivery, = circus.deliveries
        self.assertEqual(delivery.full_url, f"{circus.url}/webhooks/{PROJECT}/github")
        self.assertEqual(json.loads(delivery.data)["action"], "opened")
        self.assertEqual(delivery.get_header("X-hub-signature-256"), signature(SECRET, delivery.data))

    @staticmethod
    def deliver(url, action, *, signed=True, draft=False):
        body = json.dumps({
            "repository": {"full_name": "owner/repo"},
            "pull_request": {"draft": draft},
            "action": action,
        }).encode()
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
