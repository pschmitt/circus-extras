from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from circus_extras.__main__ import Handler
from circus_extras.bump import Boosts, build_to_front, evaluation_to_front, may_bump


def build(name, priority=0, status="pending", evaluation="e1", aggregate=False):
    return {"id": name, "priority": priority, "status": status, "evaluation_id": evaluation, "is_aggregate": aggregate}


class FakeCircus:
    """Reads with a session cookie, and a bump key whose bumps add 10 like Circus does."""

    def __init__(self, builds, dependencies=None, role="bump-to-front"):
        self.rows = {row["id"]: row for row in builds}
        self.dependencies = dependencies or {}
        self.role = role
        self.bumps = []

    def get(self, path, *, cookie=None, **params):
        if path == "/me":
            if not cookie:
                raise HTTPError(path, 401, "unauthorized", {}, None)
            return {"role": self.role}
        if path == "/builds":
            rows = [row for row in self.rows.values() if row["status"] == params["status"]
                    and params.get("evaluation_id", row["evaluation_id"]) == row["evaluation_id"]]
            page = rows[params["offset"] : params["offset"] + params["limit"]]
            return {"items": page, "total": len(rows)}
        _, _, build_id, *rest = path.split("/")
        if rest:
            return [self.rows[name] for name in self.dependencies.get(build_id, [])]
        return self.rows[build_id]

    def bump(self, build_id):
        self.bumps.append(build_id)
        self.rows[build_id]["priority"] += 10


class Opener:
    def __init__(self, circus):
        self.circus = circus

    def open(self, request, timeout):
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer bump-key"
        self.circus.bump(request.full_url.split("/")[-2])
        return open("/dev/null", "rb")


def writer(circus, temp):
    key = Path(temp, "bump")
    key.write_text("bump-key\n")
    return SimpleNamespace(url="http://circus/api/v1", key_file=key, opener=Opener(circus))


class BumpTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name

    def test_build_and_its_queued_dependencies_overtake_the_queue(self):
        circus = FakeCircus(
            [build("target"), build("dep", priority=5), build("done", status="succeeded"),
             build("deep"), build("other", priority=25, evaluation="e2")],
            {"target": ["dep", "done"], "dep": ["deep"]},
        )
        self.assertEqual(build_to_front(circus, writer(circus, self.temp), "cookie", "target"), 3)
        for name in ("target", "dep", "deep"):
            self.assertGreater(circus.rows[name]["priority"], 25)
        self.assertEqual(circus.rows["done"]["priority"], 0)
        self.assertEqual(circus.rows["other"]["priority"], 25)

    def test_builds_already_in_front_are_left_alone(self):
        circus = FakeCircus([build("target", priority=30), build("other", priority=20)])
        self.assertEqual(build_to_front(circus, writer(circus, self.temp), "cookie", "target"), 0)
        self.assertEqual(circus.bumps, [])

    def test_evaluation_bumps_queued_jobs_but_not_aggregates_or_other_evaluations(self):
        circus = FakeCircus([
            build("a"), build("b", status="running"), build("all", aggregate=True),
            build("c", evaluation="e2", priority=10),
        ])
        self.assertEqual(evaluation_to_front(circus, writer(circus, self.temp), "cookie", "e1"), 1)
        self.assertEqual(circus.bumps, ["a", "a"])

    def test_only_admins_and_bumpers_may_bump(self):
        self.assertTrue(may_bump(FakeCircus([], role="admin"), "cookie"))
        self.assertTrue(may_bump(FakeCircus([]), "cookie"))
        self.assertFalse(may_bump(FakeCircus([], role="read-only"), "cookie"))
        self.assertFalse(may_bump(FakeCircus([]), ""))


class BumpRouteTests(unittest.TestCase):
    def serve(self, role):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.circus = FakeCircus([build("0" * 8 + "-0000-0000-0000-" + "0" * 12)], role=role)
        options = self.handler_options = SimpleNamespace(user_sessions=True, adapter_only=False)
        handler = partial(Handler, circus=self.circus, worker_client=self.circus, options=options,
                          bump_client=writer(self.circus, temp.name))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/board/builds/{'0' * 8}-0000-0000-0000-{'0' * 12}/bump"

    def post(self, url, headers):
        request = Request(url, method="POST", headers={"Cookie": "circus_user_session=s", **headers})
        try:
            with urlopen(request, timeout=2) as response:
                return response.status
        except HTTPError as error:
            error.close()
            return error.code

    def test_route_needs_the_header_and_the_role(self):
        url = self.serve("bump-to-front")
        self.assertEqual(self.post(url, {}), 403)
        self.assertEqual(self.post(url, {"X-Circus-Extras": "bump", "Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.post(url, {"X-Circus-Extras": "bump"}), 200)
        self.assertEqual(len(self.circus.bumps), 1)

    def test_read_only_users_cannot_bump(self):
        url = self.serve("read-only")
        self.assertEqual(self.post(url, {"X-Circus-Extras": "bump"}), 403)
        self.assertEqual(self.circus.bumps, [])


class ForceRouteTests(BumpRouteTests):
    EVALUATION = "1" * 8 + "-0000-0000-0000-" + "0" * 12

    def serve_force(self, role, database="circus"):
        url = self.serve(role)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        psql = Path(temp.name, "psql")
        self.calls = Path(temp.name, "calls")
        # A stand-in psql: records its arguments and the query, answers 3 released builds.
        psql.write_text(f"#!/bin/sh\necho \"$@\" >> {self.calls}\ncat >> {self.calls}\necho 3\n")
        psql.chmod(0o755)
        self.options.force_database = database
        self.options.psql = str(psql)
        return url.rsplit("/board/", 1)[0] + f"/board/evaluations/{self.EVALUATION}/force"

    def serve(self, role):
        url = super().serve(role)
        self.options = self.handler_options
        return url

    def test_force_needs_the_header_and_the_role(self):
        url = self.serve_force("bump-to-front")
        self.assertEqual(self.post(url, {"X-Circus-Extras": "bump"}), 403)
        self.assertEqual(self.post(url, {"X-Circus-Extras": "force", "Sec-Fetch-Site": "cross-site"}), 403)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.post(url, {"X-Circus-Extras": "force"}), 200)
        calls = self.calls.read_text()
        self.assertIn(f"evaluation={self.EVALUATION}", calls)
        self.assertIn("force_pull_request(:'evaluation')", calls)

    def test_read_only_users_cannot_force(self):
        url = self.serve_force("read-only")
        self.assertEqual(self.post(url, {"X-Circus-Extras": "force"}), 403)
        self.assertFalse(self.calls.exists())

    def test_force_is_off_without_a_database(self):
        url = self.serve_force("bump-to-front", database=None)
        self.assertEqual(self.post(url, {"X-Circus-Extras": "force"}), 404)


if __name__ == "__main__":
    unittest.main()

    def test_boosts_expire(self):
        boosts = Boosts(seconds=60)
        boosts.add(["b", "a"], now=1000)
        self.assertEqual(boosts.active(now=1059), ["a", "b"])
        self.assertEqual(boosts.active(now=1060), [])
