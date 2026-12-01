from functools import partial
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from circus_extras import __main__ as main
from circus_extras.__main__ import Handler
from test_api import FakeCircus, build


class ServerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        key_path = Path(temp.name, "adapter-key")
        key_path.write_text("test-only-key")
        circus = FakeCircus(pending=[build("ready")])
        self.circus = circus
        options = SimpleNamespace(
            autoscaler_key_file=key_path,
            system="x86_64-linux",
            scan_limit=100,
            ready_target=9,
            qemu_overflow=False,
            stock_arm_state_file=None,
            native_worker_key_file=None,
            user_sessions=False,
            adapter_only=False,
            exact_output_project=[],
        )
        self.options = options
        handler = partial(Handler, circus=circus, worker_client=circus, options=options)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_dashboard_uses_local_static_assets(self):
        with urlopen(self.url, timeout=2) as response:
            self.assertIn(b"Circus builds", response.read())
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_queue_requires_the_adapter_key(self):
        endpoint = self.url + "/api/v1/operator/queue"
        with self.assertRaises(HTTPError) as result:
            urlopen(endpoint, timeout=2)
        self.addCleanup(result.exception.close)
        self.assertEqual(result.exception.code, 401)
        request = Request(endpoint, headers={"Authorization": "Bearer test-only-key"})
        with urlopen(request, timeout=2) as response:
            self.assertEqual(json.load(response), [{"system": "x86_64-linux", "count": 1}])

    def test_dashboard_does_not_proxy_admin_paths(self):
        with self.assertRaises(HTTPError) as result:
            urlopen(self.url + "/admin/builders/sessions", timeout=2)
        self.addCleanup(result.exception.close)
        self.assertEqual(result.exception.code, 404)

    def test_stock_x86_queue_counts_generic_work_with_policy_features(self):
        self.options.stock_arm_state_file = Path("unused-for-x86")
        self.circus.rows["pending"] = [
            build("trusted", features=("circus-extras-native-kvm",)),
            build("untrusted", features=("circus-extras-block-native-kvm",)),
            build("kvm", features=("kvm", "circus-extras-native-kvm")),
        ]
        request = Request(
            self.url + "/api/v1/operator/queue?features=big-parallel",
            headers={"Authorization": "Bearer test-only-key"},
        )
        with urlopen(request, timeout=2) as response:
            self.assertEqual(json.load(response), [{"system": "x86_64-linux", "count": 2}])

    def test_private_adapter_does_not_serve_the_dashboard(self):
        self.options.adapter_only = True
        with self.assertRaises(HTTPError) as result:
            urlopen(self.url, timeout=2)
        self.addCleanup(result.exception.close)
        self.assertEqual(result.exception.code, 404)

    def test_native_worker_status_is_authenticated_and_scoped_by_name(self):
        self.options.native_worker_key_file = self.options.autoscaler_key_file
        name = "circus-native-arm-abcdef012345"
        self.circus.sessions = [
            {"machine_id": "native", "name": name, "current_jobs": 1, "connected": True},
            {"machine_id": "other", "name": "some-other-agent", "current_jobs": 2, "connected": True},
        ]
        url = self.url + "/api/v1/operator/native-worker?name=" + name
        with self.assertRaises(HTTPError) as result:
            urlopen(url, timeout=2)
        self.addCleanup(result.exception.close)
        self.assertEqual(result.exception.code, 401)
        request = Request(url, headers={"Authorization": "Bearer test-only-key"})
        with urlopen(request, timeout=2) as response:
            self.assertEqual(json.load(response), {"current_jobs": 1})

    def test_dashboard_forwards_only_circus_session_cookies(self):
        self.options.user_sessions = True

        def overview(path, *, cookie):
            self.assertEqual(path, "/operator/overview")
            self.assertEqual(cookie, "circus_user_session=sample")
            return BytesIO(b"{}")

        self.circus.open = overview
        request = Request(
            self.url + "/operator/overview",
            headers={"Cookie": "unrelated=value; circus_user_session=sample"},
        )
        with urlopen(request, timeout=2) as response:
            self.assertEqual(json.load(response), {})

    def test_exact_output_uses_only_the_requested_branch_commit(self):
        self.options.adapter_only = True
        self.options.exact_output_project = ["project"]
        commit = "a" * 40
        output = "/nix/store/example-build"
        evaluation = {
            "commit_hash": commit,
            "source_scope": "branch:main",
            "hidden": False,
            "pr_number": None,
            "pr_head_branch": None,
            "pr_base_branch": None,
        }

        def items(path, **params):
            if path == "/projects":
                return [{"id": "project-id", "name": "project"}]
            if path == "/projects/project-id/jobsets":
                return [{"id": "jobset-id", "name": "main", "branch": "main"}]
            if path == "/evaluations":
                return [
                    dict(evaluation, id="pr", pr_number=1),
                    dict(evaluation, id="other-commit", commit_hash="b" * 40),
                    dict(evaluation, id="branch"),
                ]
            self.assertEqual(
                params,
                {"evaluation_id": "branch", "job_name": "hosts.example", "status": "succeeded"},
            )
            return [{"build_output_path": output}]

        self.circus.items = items
        endpoint = self.url + "/job/project/main/hosts.example/latest"
        with urlopen(endpoint + "?commit=" + commit, timeout=2) as response:
            self.assertEqual(json.load(response), output)
        with self.assertRaises(HTTPError) as result:
            urlopen(endpoint + "?commit=" + "c" * 40, timeout=2)
        self.addCleanup(result.exception.close)
        self.assertEqual(result.exception.code, 404)


class EffectsAndForgeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        for index, (commit, repository) in enumerate((("a" * 40, "o/one"), ("b" * 40, "o/two"), ("c" * 40, "o/one"))):
            (directory / f"{commit}.json").write_text(json.dumps({
                "commit": commit, "updated_at": 100 + index, "repository": repository, "branch": "main",
                "effects": [{"name": "deploy", "state": "success"}],
            }))
        options = SimpleNamespace(effects_directory=str(directory), user_sessions=False, adapter_only=False,
                                  exact_output_project=[], github_token_file=None)
        forge = SimpleNamespace(
            commit=lambda slug, sha: {"sha": sha, "slug": slug},
            pull=lambda slug, number: None,
            branch=lambda slug, name: {"name": name},
            logo=lambda slug: ("image/png", b"PNG") if slug == "o/one" else None,
        )
        saved = main.FORGES.get(None)
        main.FORGES[None] = forge
        self.addCleanup(lambda: main.FORGES.__setitem__(None, saved) if saved else main.FORGES.pop(None, None))
        handler = partial(Handler, circus=FakeCircus(pending=[]), worker_client=None, options=options)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def get(self, path):
        with urlopen(self.url + path, timeout=2) as response:
            return json.load(response)

    def status(self, path):
        with self.assertRaises(HTTPError) as result:
            urlopen(self.url + path, timeout=2)
        result.exception.close()
        return result.exception.code

    def test_effects_filter_by_repository(self):
        self.assertEqual([run["commit"] for run in self.get("/effects")], ["c" * 40, "b" * 40, "a" * 40])
        self.assertEqual([run["commit"] for run in self.get("/effects?repository=o/one")], ["c" * 40, "a" * 40])
        self.assertEqual(len(self.get("/effects?limit=1")), 1)

    def test_effect_repositories_summarize_every_run(self):
        self.assertEqual(main.all_effects(None), [])
        summary = main.effect_repositories([
            {"repository": "o/one", "updated_at": 2, "effects": [{"state": "failed"}]},
            {"repository": "o/one", "updated_at": 1, "effects": []},
        ])
        self.assertEqual(summary, [{"repository": "o/one", "runs": 2, "updated_at": 2, "states": ["failed"]}])

    def test_commit_details_only_for_known_repositories(self):
        self.assertEqual(self.get("/board/commit?repo=o/one&sha=" + "a" * 40), {"sha": "a" * 40, "slug": "o/one"})
        self.assertEqual(self.status("/board/commit?repo=someone/else&sha=" + "a" * 40), 404)
        self.assertEqual(self.status("/board/commit?repo=o/one&sha=nothex"), 400)
        self.assertEqual(self.status("/board/pr?repo=o/one&number=x"), 400)
        self.assertEqual(self.status("/board/pr?repo=o/one&number=5"), 404)

    def test_logo_only_for_known_repositories(self):
        with urlopen(self.url + "/board/logo?repo=o/one", timeout=2) as response:
            self.assertEqual((response.headers["Content-Type"], response.read()), ("image/png", b"PNG"))
            self.assertIn("sandbox", response.headers["Content-Security-Policy"])
        self.assertEqual(self.status("/board/logo?repo=o/two"), 404)
        self.assertEqual(self.status("/board/logo?repo=someone/else"), 404)
        self.assertEqual(self.status("/board/logo?repo=bad"), 400)

    def test_branch_details_validate_the_name(self):
        self.assertEqual(self.get("/board/branch?repo=o/one&name=feature/x"), {"name": "feature/x"})
        for bad in ("a..b", "/lead", "trail/", "sp%20ace", ""):
            self.assertEqual(self.status(f"/board/branch?repo=o/one&name={bad}"), 400, bad)


class CacheLogTests(unittest.TestCase):
    def test_logs_are_decompressed_and_the_first_cache_wins(self):
        import bz2
        from compression import zstd
        from io import BytesIO as Body
        from circus_extras.__main__ import cache_log, decompress_log
        self.assertEqual(decompress_log(zstd.compress(b"built\n")), b"built\n")
        self.assertEqual(decompress_log(bz2.compress(b"built\n")), b"built\n")
        self.assertEqual(decompress_log(b"plain\n"), b"plain\n")

        class Opener:
            def __init__(self):
                self.urls = []

            def open(self, request, timeout):
                self.urls.append(request.full_url)
                if request.full_url.startswith("http://first"):
                    raise HTTPError(request.full_url, 404, "missing", {}, Body())
                return Body(zstd.compress(b"from second\n"))

        opener = Opener()
        drv = "/nix/store/" + "a" * 32 + "-hello.drv"
        self.assertEqual(cache_log(drv, ["http://first", "http://second"], opener), ("http://second", b"from second\n"))
        self.assertEqual(opener.urls, ["http://first/log/" + "a" * 32 + "-hello.drv", "http://second/log/" + "a" * 32 + "-hello.drv"])
        self.assertIsNone(cache_log("/etc/passwd", ["http://first"], opener))

    def test_reused_log_is_read_only_inside_the_log_directory(self):
        from tempfile import TemporaryDirectory
        from circus_extras.__main__ import reused_log
        with TemporaryDirectory() as directory, TemporaryDirectory() as elsewhere:
            (Path(directory) / "b1.log").write_text("built\n")
            (Path(elsewhere) / "secret").write_text("no\n")
            self.assertEqual(reused_log({"log_path": f"{directory}/b1.log"}, directory), b"built\n")
            self.assertIsNone(reused_log({"log_path": f"{elsewhere}/secret"}, directory))
            self.assertIsNone(reused_log({"log_path": f"{directory}/../{Path(elsewhere).name}/secret"}, directory))
            self.assertIsNone(reused_log({"log_path": f"{directory}/b1.log"}, None))
