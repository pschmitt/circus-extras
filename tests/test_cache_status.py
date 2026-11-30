from functools import partial
from http.server import ThreadingHTTPServer
from io import BytesIO
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

from circus_extras.github_status import commit_status
from circus_extras.s3_cache import Handler


class CacheTest(unittest.TestCase):
    def test_cache_only_serves_known_nix_object_paths(self):
        class Client:
            def head_object(self, *, Bucket, Key):
                return {"ContentLength": 3}

            def get_object(self, *, Bucket, Key):
                return {"ContentLength": 3, "Body": BytesIO(b"nar")}

        handler = partial(Handler, client=Client(), bucket="cache", client_error=OSError)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                address = f"http://127.0.0.1:{server.server_port}"
                with urlopen(Request(address + "/" + "a" * 32 + ".narinfo", method="HEAD"), timeout=2) as response:
                    self.assertEqual(response.headers["Content-Length"], "3")
                with urlopen(address + "/nar/abc.nar.zst", timeout=2) as response:
                    self.assertEqual(response.read(), b"nar")
                with self.assertRaises(HTTPError) as result:
                    urlopen(address + "/arbitrary-key", timeout=2)
                result.exception.close()
                self.assertEqual(result.exception.code, 404)
            finally:
                server.shutdown()
                thread.join()


class StatusTest(unittest.TestCase):
    def test_status_uses_the_canonical_build_and_repository(self):
        build_id, eval_id, project_id, jobset_id = [str(UUID(int=i)) for i in range(1, 5)]
        commit = "a" * 40
        repo = "https://github.com/example-owner/repo"

        class Circus:
            def get(self, path, **params):
                return {
                    "/projects": {"items": [{"id": project_id, "repository_url": repo}], "total": 1},
                    f"/builds/{build_id}": {"job_name": "target", "status": "succeeded", "evaluation_id": eval_id},
                    f"/evaluations/{eval_id}": {"commit_hash": commit, "jobset_id": jobset_id, "hidden": False},
                }[path]

            def items(self, path):
                return [{"id": jobset_id}] if path == f"/projects/{project_id}/jobsets" else []

        captured = {"project_url": repo, "build_id": build_id, "build_job": "target", "commit_hash": commit}
        status = commit_status(Circus(), captured)
        self.assertEqual(status[0:2], ("example-owner/repo", commit))
        self.assertEqual(status[2]["state"], "success")
        self.assertIsNone(commit_status(Circus(), dict(captured, commit_hash="b" * 40)))
        self.assertIsNone(commit_status(Circus(), dict(captured, project_url=repo + "-elsewhere")))
