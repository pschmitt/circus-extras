from functools import partial
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from circus_extras.__main__ import Handler
from circus_extras.board import Board, state, summarize, timestamp

PROJECT = "11111111-1111-1111-1111-111111111111"
JOBSET = "22222222-2222-2222-2222-222222222222"


def evaluation(eid, *, status="completed", time="2026-11-30T10:00:00Z", pr=None):
    return {
        "id": eid, "jobset_id": JOBSET, "commit_hash": eid * 8, "commit_subject": "subject " + eid,
        "evaluation_time": time, "status": status, "pr_number": pr, "source_scope": "branch:main",
        "started_at": time, "finished_at": None, "hidden": False,
    }


def build(bid, status, started=None, completed=None, name=None):
    return {
        "id": bid, "job_name": name or bid, "status": status, "system": "x86_64-linux",
        "started_at": started, "completed_at": completed, "is_aggregate": False, "error_message": None,
    }


class BoardCircus:
    def __init__(self):
        self.calls = []
        self.evaluations = []
        self.builds = {}
        self.sessions = None  # None: the viewer is no admin

    def get(self, path, cookie=None, **params):
        self.calls.append((path, params))
        if path == "/admin/builders/sessions":
            if self.sessions is None:
                raise HTTPError(path, 403, "Forbidden", {}, BytesIO())
            return self.sessions
        if path == "/operator/overview":
            return {
                "total_builds": 100, "completed_builds": 70, "failed_builds": 5,
                "running_builds": 3, "pending_builds": 7, "worker_online": 1, "worker_total": 2,
                "projects": [{"id": PROJECT, "name": "demo"}],
                "workers": [{"name": "w1", "system": "x86_64-linux", "status_text": "Busy",
                             "status_class": "busy", "current_jobs": 1, "max_jobs": 4}],
                "refreshed_at": "now",
            }
        if path == f"/projects/{PROJECT}/jobsets":
            return {"items": [{"id": JOBSET, "name": "main"}], "total": 1}
        if path == "/projects":
            return {"items": [{"id": PROJECT, "name": "demo", "repository_url": "https://github.com/example/demo"}], "total": 1}
        if path.startswith("/evaluations/"):
            return next(row for row in self.evaluations if row["id"] == path.rsplit("/", 1)[1])
        if path == "/evaluations":
            rows = self.evaluations
            if "jobset_id" in params:
                rows = [row for row in rows if row["jobset_id"] == params["jobset_id"]]
            start = params.get("offset", 0)
            return {"items": rows[start : start + params["limit"]], "total": len(rows)}
        if path.startswith("/builds/"):
            return next(row for rows in self.builds.values() for row in rows if row["id"] == path.rsplit("/", 1)[1])
        if path == "/builds" and "status" in params:
            rows = [dict(row, evaluation_id=eid) for eid, rows in self.builds.items() for row in rows
                    if row["status"] == params["status"]]
            start = params["offset"]
            return {"items": rows[start : start + params["limit"]], "total": len(rows)}
        if path == "/builds" and "evaluation_id" not in params:
            rows = [dict(row, evaluation_id=row.get("evaluation_id", eid)) for eid, rows in self.builds.items()
                    for row in rows if params["job_name"] in row["job_name"]]
            start = params["offset"]
            return {"items": rows[start : start + params["limit"]], "total": len(rows)}
        if path == "/builds":
            rows = self.builds.get(params["evaluation_id"], [])
            start = params["offset"]
            return {"items": rows[start : start + params["limit"]], "total": len(rows)}
        raise AssertionError(path)


class BoardTests(unittest.TestCase):
    def test_timestamps_accept_nanoseconds(self):
        self.assertEqual(timestamp("1970-01-01T00:01:00.123456789Z"), 60.123456)
        self.assertIsNone(timestamp(None))

    def test_progress_is_sampled_while_evaluating_and_kept_after(self):
        board = Board(None)
        row = {"id": "e1", "status": "running", "attrs_done": 1, "attrs_total": 10}
        self.assertEqual(len(board.track_progress(row)), 1)
        self.assertEqual(len(board.track_progress(row)), 1)  # unchanged count, no new sample
        row["attrs_done"] = 4
        samples = board.track_progress(row)
        self.assertEqual([sample[1:] for sample in samples], [[1, 10], [4, 10]])
        row["status"] = "completed"
        self.assertEqual(len(board.track_progress(row)), 2)
        self.assertIsNone(board.track_progress({"id": "never-watched", "status": "completed"}))

    def test_a_build_has_a_log_only_when_it_wrote_its_own(self):
        from circus_extras.board import has_log
        self.assertTrue(has_log({"id": "b1", "status": "succeeded", "log_path": "/var/lib/circus/logs/b1.log"}))
        self.assertFalse(has_log({"id": "b2", "status": "succeeded", "log_path": "/var/lib/circus/logs/b1.log"}))
        from tempfile import TemporaryDirectory
        from circus_extras import board as board_module
        with TemporaryDirectory() as directory:
            (Path(directory) / "b1.log").write_text("built\n")
            board_module.LOGS_DIR = directory
            try:
                self.assertTrue(has_log({"id": "b2", "status": "succeeded", "log_path": f"{directory}/b1.log"}))
                self.assertFalse(has_log({"id": "b2", "status": "succeeded", "log_path": f"{directory}/gone.log"}))
            finally:
                board_module.LOGS_DIR = None
        self.assertFalse(has_log({"id": "b3", "status": "succeeded", "log_path": None}))
        self.assertIsNone(has_log({"id": "b4", "status": "running", "log_path": None}))

    def test_states(self):
        self.assertEqual([state(s) for s in ("succeeded", "running", "pending", "cancelled", "dependency_failed")],
                         ["ok", "run", "queued", "skip", "fail"])

    def test_summary_duration_spans_first_start_to_last_completion(self):
        jobs = [
            {"state": "ok", "started": 100.0, "completed": 160.0},
            {"state": "ok", "started": 110.0, "completed": 400.0},
        ]
        result = summarize({"status": "completed", "started_at": None, "evaluation_time": None}, jobs)
        self.assertEqual(result, {"result": "ok", "finished": True, "duration": 300,
                                  "counts": {"ok": 2, "fail": 0, "run": 0, "queued": 0, "skip": 0, "warn": 0, "held": 0}})
        running = summarize({"status": "completed"}, [{"state": "run", "started": 1.0, "completed": None}])
        self.assertEqual((running["result"], running["finished"], running["duration"]), ("run", False, None))

    def test_snapshot_combines_totals_evaluations_and_history(self):
        circus = BoardCircus()
        circus.evaluations = [
            evaluation("c", time="2026-11-30T12:00:00Z", status="running"),
            evaluation("p", time="2026-11-30T11:30:00Z", pr=7),
            evaluation("b", time="2026-11-30T11:00:00Z"),
            evaluation("a", time="2026-11-30T10:00:00Z"),
        ]
        circus.builds = {
            "a": [build("a1", "succeeded", "2026-11-30T10:00:10Z", "2026-11-30T10:02:10Z")],
            "b": [build("b1", "failed", "2026-11-30T11:00:00Z", "2026-11-30T11:00:30Z")],
            "c": [build("c2", "running", "2026-11-30T12:00:05Z", name="zz"), build("c1", "pending", name="aa")],
            "p": [build("p1", "succeeded", "2026-11-30T11:30:00Z", "2026-11-30T11:31:00Z")],
        }
        board = Board(circus)
        data = board.snapshot()
        self.assertEqual(data["totals"]["success_rate"], 78)
        self.assertEqual(data["totals"]["held"], 0)
        # Held builds count across Circus, not only in the listed evaluations.
        circus.builds["old"] = [dict(build("h1", "pending"), system="aarch64-linux",
                                     required_features=["circus-extras-block-native-arm"])]
        board.held_counts.clear()
        self.assertEqual(board.held_total(None), 1)
        self.assertEqual(data["workers"][0]["jobs"], 1)
        first = data["evaluations"][0]
        self.assertEqual((first["project"], first["branch"], first["result"]), ("demo", "main", "run"))
        self.assertEqual([job["name"] for job in first["jobs"]], ["aa", "zz"])
        repo = data["repos"][0]
        self.assertEqual([run["id"] for run in repo["runs"]], ["a", "b", "c"])
        self.assertEqual([run["result"] for run in repo["runs"]], ["ok", "fail", "run"])
        self.assertEqual((repo["median"], repo["pass_rate"]), (130, 50))
        self.assertEqual((repo["url"], first["repo_url"]), ("https://github.com/example/demo",) * 2)

        # Finished evaluations are cached; only the running one is fetched again.
        circus.calls.clear()
        board.history.clear()
        board.snapshot()
        fetched = [params["evaluation_id"] for path, params in circus.calls if path == "/builds"]
        self.assertEqual(sorted(fetched), ["c", "c"])


    def test_history_counts_each_commit_once_and_detail_finds_sibling_jobsets(self):
        circus = BoardCircus()
        arm = "33333333-3333-3333-3333-333333333333"
        original = circus.get

        def get(path, cookie=None, **params):
            if path == f"/projects/{PROJECT}/jobsets":
                return {"items": [{"id": JOBSET, "name": "main"}, {"id": arm, "name": "main-arm"}], "total": 2}
            return original(path, cookie=cookie, **params)

        circus.get = get
        main = evaluation("m")
        sibling = dict(evaluation("n"), jobset_id=arm, commit_hash=main["commit_hash"])
        circus.evaluations = [main, sibling]
        circus.builds = {
            "m": [build("m1", "succeeded", "2026-11-30T10:00:00Z", "2026-11-30T10:01:00Z")],
            "n": [build("n1", "failed", "2026-11-30T10:00:00Z", "2026-11-30T10:05:00Z")],
        }
        board = Board(circus)
        runs = board.snapshot()["repos"][0]["runs"]
        self.assertEqual([(run["result"], run["duration"], run["jobsets"]) for run in runs], [("fail", 300, 2)])
        detail = board.evaluation_detail("m")
        self.assertEqual(sorted(row["jobset"] for row in detail), ["main", "main-arm"])


    def test_sibling_jobsets_are_found_past_newer_evaluations(self):
        # A busy repository evaluates other commits after this one; its sibling
        # must still be found, by reading further back, and the search must
        # stop once the rows are much older than the evaluation asked for.
        circus = BoardCircus()
        arm = "33333333-3333-3333-3333-333333333333"
        original = circus.get

        def get(path, cookie=None, **params):
            if path == f"/projects/{PROJECT}/jobsets":
                return {"items": [{"id": JOBSET, "name": "x86_64"}, {"id": arm, "name": "aarch64"}], "total": 2}
            return original(path, cookie=cookie, **params)

        circus.get = get
        main = evaluation("m", time="2026-12-07T02:05:58Z", pr=216)
        newer = [dict(evaluation(f"{index:02d}", time="2026-12-08T10:00:00Z", pr=300 + index), jobset_id=arm)
                 for index in range(150)]
        sibling = dict(evaluation("n", time="2026-12-07T02:05:58Z", pr=216), jobset_id=arm, commit_hash=main["commit_hash"])
        circus.evaluations = [main, *newer, sibling]
        circus.builds = {"m": [], "n": []}
        board = Board(circus)
        rows = board.pull_request_evaluations("m")
        self.assertEqual(sorted(name for _, name in rows), ["aarch64", "x86_64"])
        self.assertEqual(sorted(row["jobset"] for row in board.evaluation_detail("m")), ["aarch64", "x86_64"])

        circus.calls.clear()
        old = [dict(evaluation(f"o{index:02d}", time="2026-12-01T00:00:00Z"), jobset_id=arm) for index in range(300)]
        circus.evaluations = [main, *newer, *old]
        self.assertEqual([name for _, name in board.pull_request_evaluations("m")], ["x86_64"])
        pages = [params for path, params in circus.calls if path == "/evaluations"]
        self.assertEqual([page["offset"] for page in pages], [0, 100])

    def test_cached_build_borrows_the_log_of_the_build_that_produced_it(self):
        circus = BoardCircus()
        cached = dict(build("new", "succeeded", name="pkg"), drv_path="/nix/store/a.drv", log_path=None)
        producer = dict(build("old", "succeeded", name="pkg"), drv_path="/nix/store/a.drv", log_path="/logs/old")
        other = dict(build("other", "succeeded", name="pkg"), drv_path="/nix/store/b.drv", log_path="/logs/other")
        lookalike = dict(build("pkg2", "succeeded", name="pkg-extra"), drv_path="/nix/store/a.drv", log_path="/logs/x")
        circus.builds = {"e1": [cached, other, lookalike, producer]}
        board = Board(circus)
        self.assertEqual(board.log_source("new")["id"], "old")
        self.assertEqual(board.log_source("new")["kind"], "same_derivation")
        circus.builds = {"e1": [cached, other]}
        self.assertEqual((board.log_source("new")["id"], board.log_source("new")["kind"]), ("other", "same_job"))
        circus.builds = {"e1": [cached]}
        self.assertIsNone(board.log_source("new"))


    def test_jobs_list_spans_all_of_circus_with_context(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation("a"), evaluation("b")]
        circus.builds = {
            "a": [build("a1", "running", "2026-11-30T10:00:00Z"), build("a2", "dependency_failed", "2026-11-30T09:00:00Z")],
            "b": [build("b1", "running", "2026-11-30T11:00:00Z"), build("b2", "failed", "2026-11-30T12:00:00Z")],
        }
        board = Board(circus)
        board.snapshot()
        running = board.jobs("run")
        self.assertEqual((running["total"], [entry["job"]["id"] for entry in running["jobs"]]), (2, ["b1", "a1"]))
        self.assertEqual(running["jobs"][0]["evaluation"]["project"], "demo")
        failed = board.jobs("fail")
        self.assertEqual(sorted(entry["job"]["id"] for entry in failed["jobs"]), ["a2", "b2"])
        self.assertEqual(failed["total"], 2)


    def test_admins_see_every_worker_with_its_running_builds(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation("a")]
        running = dict(build("a1", "running", "2026-11-30T10:00:00Z"), agent_machine_id="m1")
        circus.builds = {"a": [running]}
        board = Board(circus)
        data = board.snapshot()
        self.assertEqual((data["workers_complete"], data["workers"][0]["running"]), (False, []))
        circus.sessions = [
            {"machine_id": "m1", "name": "arm-1", "systems": ["aarch64-linux"], "connected": True,
             "current_jobs": 0, "max_jobs": 2, "cpu_count": 8, "load1": 1.5},
            {"machine_id": "m2", "name": "x86-1", "systems": ["x86_64-linux"], "connected": False,
             "current_jobs": 0, "max_jobs": 4},
        ]
        data = board.snapshot()
        arm, x86 = data["workers"]
        self.assertTrue(data["workers_complete"])
        self.assertEqual((arm["status"], arm["jobs"], arm["running"][0]["job"]["id"]), ("busy", 1, "a1"))
        self.assertEqual(arm["running"][0]["evaluation"]["project"], "demo")
        self.assertEqual((x86["status"], x86["running"]), ("offline", []))
        circus.sessions[1].update(current_jobs=3, last_seen="2026-11-24T20:09:00Z")
        stale = board.snapshot()["workers"][1]
        self.assertEqual((stale["status"], stale["jobs"], stale["connected"]), ("offline", 0, False))


    def test_search_finds_builds_by_job_name_with_their_evaluation(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation("a")]
        circus.builds = {"a": [build("a1", "succeeded", name="packages.rbw"), build("a2", "failed", name="checks.fmt")]}
        board = Board(circus)
        board.snapshot()
        found = board.search("rbw")
        self.assertEqual([entry["job"]["id"] for entry in found["jobs"]], ["a1"])
        self.assertEqual(found["jobs"][0]["evaluation"]["project"], "demo")
        self.assertEqual(board.search("r")["jobs"], [])


    def test_older_pages_for_circus_and_for_one_repository(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation(f"e{n}", time=f"2026-11-30T{10 + n:02d}:00:00Z") for n in range(5)][::-1]
        circus.builds = {row["id"]: [] for row in circus.evaluations}
        board = Board(circus)
        board.snapshot()
        page = board.older(offset=1, limit=2)
        self.assertEqual(([row["id"] for row in page["evaluations"]], page["more"]), (["e3", "e2"], True))
        repo = board.older(project=PROJECT, offset=3, limit=5)
        self.assertEqual(([row["id"] for row in repo["evaluations"]], repo["more"]), (["e1", "e0"], False))
        self.assertEqual(board.older(project="00000000-0000-0000-0000-000000000000")["evaluations"], [])


class SignedOutCircus:
    def get(self, path, cookie=None, **params):
        raise HTTPError(path, 401, "Unauthorized", {}, BytesIO())


class BoardRouteTests(unittest.TestCase):
    def serve(self, circus, effects_directory=None):
        options = SimpleNamespace(user_sessions=False, adapter_only=False, exact_output_project=[],
                                  effects_directory=effects_directory)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, circus=circus, worker_client=circus, options=options))
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_board_route_returns_a_snapshot(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation("a")]
        circus.builds = {"a": [build("a1", "succeeded", "2026-11-30T10:00:10Z", "2026-11-30T10:02:10Z")]}
        with urlopen(self.serve(circus) + "/board", timeout=5) as response:
            data = json.load(response)
        self.assertEqual(data["evaluations"][0]["jobs"][0]["state"], "ok")
        self.assertEqual(data["effects"], {})

    def test_effect_logs_are_served_and_symlinks_refused(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            commit = "a" * 40
            (Path(tmp) / f"{commit}.json").write_text(json.dumps({
                "commit": commit, "updated_at": 5, "repository": "o/r", "branch": "main",
                "effects": [{"name": "publish.a", "state": "failed", "message": "exit 1",
                             "started_at": 1, "finished_at": 4, "after": ["publish.b"], "log": True}],
            }))
            logs = Path(tmp) / "logs" / commit
            logs.mkdir(parents=True)
            (logs / "publish.a.log").write_text("line one\nline two\n")
            os.symlink("/etc/hostname", logs / "publish.b.log")
            url = self.serve(BoardCircus(), tmp)
            with urlopen(url + f"/effects/{commit}/publish.a/log", timeout=5) as response:
                self.assertEqual(response.read(), b"line one\nline two\n")
            for name in ("publish.b", "missing"):
                with self.assertRaises(HTTPError) as error:
                    urlopen(url + f"/effects/{commit}/{name}/log", timeout=5)
                self.addCleanup(error.exception.close)
                self.assertEqual(error.exception.code, 404)
            with urlopen(url + "/effects", timeout=5) as response:
                run = json.load(response)[0]
            self.assertEqual((run["repository"], run["effects"][0]["after"], run["effects"][0]["log"]),
                             ("o/r", ["publish.b"], True))

    def test_evaluation_links_redirect_into_the_dashboard(self):
        from http.client import HTTPConnection
        url = self.serve(BoardCircus())
        host, port = url.removeprefix("http://").split(":")
        for path, target in ((f"/evaluation/{PROJECT}", f"/#eval/{PROJECT}"), (f"/evaluation/{PROJECT}/fail", f"/#eval/{PROJECT}/fail"),
                             (f"/evaluation/{PROJECT}/bump", f"/#eval/{PROJECT}/queued/bump")):
            connection = HTTPConnection(host, int(port), timeout=5)
            connection.request("GET", path)
            response = connection.getresponse()
            self.assertEqual((response.status, response.getheader("Location")), (302, target))
            connection.close()

    def test_pwa_assets_are_served(self):
        url = self.serve(BoardCircus())
        with urlopen(url + "/manifest.webmanifest", timeout=5) as response:
            self.assertEqual(response.headers["Content-Type"], "application/manifest+json")
            manifest = json.load(response)
        self.assertEqual(manifest["display"], "standalone")
        for icon in manifest["icons"]:
            with urlopen(url + icon["src"], timeout=5) as response:
                self.assertEqual(response.headers["Content-Type"], icon["type"])
        with urlopen(url + "/sw.js", timeout=5) as response:
            self.assertIn("javascript", response.headers["Content-Type"])

    def test_stream_sends_a_quick_first_frame_then_history(self):
        circus = BoardCircus()
        circus.evaluations = [evaluation("a")]
        circus.builds = {"a": [build("a1", "succeeded", "2026-11-30T10:00:10Z", "2026-11-30T10:02:10Z")]}
        frames = []
        with urlopen(self.serve(circus) + "/board/stream", timeout=5) as response:
            for line in response:
                if line.startswith(b"data: "):
                    frames.append(json.loads(line[6:]))
                if len(frames) == 2:
                    break
        self.assertIsNone(frames[0]["repos"])
        self.assertEqual(frames[0]["evaluations"][0]["id"], "a")
        self.assertEqual(frames[1]["repos"][0]["name"], "demo")

    def test_stream_reports_sign_out_and_closes(self):
        with urlopen(self.serve(SignedOutCircus()) + "/board/stream", timeout=5) as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")
            self.assertEqual(response.read(), b"event: failure\ndata: 401\n\n")


class LogCircus(BoardCircus):
    """Serves /log only for finished builds and /log/stream for running ones, like Circus."""

    def open(self, path, cookie=None, timeout=15, **params):
        build_id = path.split("/")[2]
        row = next(row for rows in self.builds.values() for row in rows if row["id"] == build_id)
        if path.endswith("/log/stream"):
            return BytesIO(b"data: compiling\n\ndata: linking\n\nevent: done\ndata: Build completed\n\n")
        if row.get("log_path"):
            return BytesIO(b"finished log\n")
        raise HTTPError(path, 404, "Not Found", {}, BytesIO())


DONE, LIVE, CACHED = (f"9999999{n}-9999-9999-9999-999999999999" for n in range(3))


class BuildLogRouteTests(unittest.TestCase):
    serve = BoardRouteTests.serve

    def test_finished_running_and_cached_build_logs(self):
        circus = LogCircus()
        circus.builds = {"e": [
            dict(build(DONE, "succeeded", name="pkg"), drv_path="/a.drv", log_path="/logs/done"),
            dict(build(LIVE, "running", name="other"), drv_path="/b.drv", log_path=None),
            dict(build(CACHED, "succeeded", name="pkg"), drv_path="/a.drv", log_path=None),
        ]}
        url = self.serve(circus)
        with urlopen(url + f"/builds/{DONE}/log", timeout=5) as response:
            self.assertEqual(response.read(), b"finished log\n")
        with urlopen(url + f"/builds/{LIVE}/log", timeout=5) as response:
            self.assertEqual(response.read().splitlines()[1:], [b"compiling", b"linking"])
        with urlopen(url + f"/builds/{CACHED}/log", timeout=5) as response:
            self.assertEqual((response.url.rsplit("/", 2)[1], response.read()), (DONE, b"finished log\n"))


if __name__ == "__main__":
    unittest.main()


class WarningCountTest(unittest.TestCase):
    def test_counts_warnings_like_circus(self):
        from circus_extras.board import count_warnings
        log = b"\n".join([
            b"warning: plain line",
            b"src/main.rs:3: warning: unused variable",
            b"\x1b[33mwarning:\x1b[0m coloured",
            b"no warnings here",
            b"Warnings were not counted",
            b'@nix {"action":"msg","level":1,"msg":"warning: Git tree is dirty"}',
            b'@nix {"action":"msg","level":0,"msg":"error: warning about nothing"}',
            b'@nix {"action":"result","id":1,"type":101,"fields":["warning: from the builder"]}',
            b'@nix {"action":"result","id":1,"type":101,"fields":["building, no warn"]}',
            b"@nix {broken warn",
        ])
        self.assertEqual(count_warnings(log), 5)

    def test_reads_each_finished_log_once(self):
        import tempfile
        from circus_extras import board as board_module
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "b1.log"
            log.write_bytes(b"warning: one\nwarning: two\n")
            old = board_module.LOGS_DIR
            board_module.LOGS_DIR = directory
            board_module.warning_counts.clear()
            try:
                row = {**build("b1", "succeeded"), "log_path": str(log)}
                self.assertEqual(board_module.warnings(row), 2)
                log.write_bytes(b"")
                self.assertEqual(board_module.warnings(row), 2)
                self.assertIsNone(board_module.warnings({**build("b2", "running"), "log_path": str(log)}))
                outside = {**build("b3", "failed"), "log_path": "/etc/passwd"}
                self.assertIsNone(board_module.warnings(outside))
                # b4 reused b1's output: b1's warnings are not b4's.
                job = board_module.job({**build("b4", "failed"), "log_path": str(log)})
                self.assertIsNone(job["warnings"])
                own = Path(directory) / "b5.log"
                own.write_bytes(b"no warnings\n")
                self.assertEqual(board_module.warnings({**build("b5", "failed"), "log_path": str(own)}), 0)
                self.assertEqual(summarize(evaluation("e"), [
                    {**board_module.job(row), "warnings": 2}, job])["counts"]["warn"], 1)
            finally:
                board_module.LOGS_DIR = old
                board_module.warning_counts.clear()


class HeldTests(unittest.TestCase):
    def test_only_pull_request_gates_count_as_held(self):
        from circus_extras.api import held
        arm = {"status": "pending", "system": "aarch64-linux", "required_features": ["circus-extras-block-native-arm"]}
        self.assertEqual(held(arm), "arm")
        self.assertIsNone(held({**arm, "status": "running"}))
        kvm = {"status": "pending", "system": "x86_64-linux", "required_features": ["kvm", "circus-extras-block-native-kvm"]}
        self.assertEqual(held(kvm), "kvm")
        # Untrusted x86 builds without KVM run on the homelab agents: they are not held.
        self.assertIsNone(held({**kvm, "required_features": ["circus-extras-block-native-kvm"]}))
        self.assertIsNone(held({"status": "pending", "system": "aarch64-linux", "required_features": ["circus-extras-native-arm"]}))
