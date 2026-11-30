from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener, urlopen

from circus_extras.__main__ import BADGES, BOARDS, Handler
from circus_extras.badge import result, svg


def run(state):
    return {"result": state}


class ResultTests(unittest.TestCase):
    def test_the_last_finished_push_decides(self):
        self.assertEqual(result([run("fail"), run("ok")]), "passing")
        self.assertEqual(result([run("ok"), run("fail"), run("run")]), "failing")
        self.assertEqual(result([run("run")]), "running")
        self.assertEqual(result([]), "unknown")

    def test_badge_names_the_result_and_escapes_text(self):
        body = svg("circus", "passing").decode()
        self.assertIn("circus: passing", body)
        self.assertIn("#2ea043", body)
        self.assertIn("&lt;x&gt;", svg("<x>", "unknown").decode())


class FakeBoard:
    """The board's history, and a record of who asked."""

    def __init__(self, circus):
        self.circus = circus
        self.cookies = []

    def overview(self, cookie):
        self.cookies.append(cookie)
        return self.circus.get("/operator/overview", cookie=cookie)

    def jobset_map(self, projects, cookie):
        self.cookies.append(cookie)
        return {}

    def repo_history(self, projects, jobsets, cookie):
        self.cookies.append(cookie)
        return [{"id": "p1", "name": "alles", "runs": [run("ok")]}]


class FakeCircus:
    def get(self, path, *, cookie=None, **params):
        assert path == "/operator/overview" and cookie is None
        return {"projects": [{"id": "p1", "name": "alles"}]}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class BadgeRouteTests(unittest.TestCase):
    def serve(self, public):
        circus = FakeCircus()
        BOARDS[id(circus)] = board = FakeBoard(circus)
        self.addCleanup(BOARDS.pop, id(circus), None)
        self.addCleanup(BADGES.pop, id(circus), None)
        options = SimpleNamespace(user_sessions=True, adapter_only=False, public_badges=public)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, circus=circus, worker_client=circus, options=options))
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", board

    def test_badge_is_public_and_read_with_the_service_key(self):
        base, board = self.serve(True)
        with urlopen(f"{base}/badge/alles.svg", timeout=2) as response:
            self.assertEqual(response.headers["Content-Type"], "image/svg+xml")
            self.assertIn(b"circus: passing", response.read())
        with urlopen(f"{base}/badge/nope.svg", timeout=2) as response:
            self.assertIn(b"circus: unknown", response.read())
        self.assertEqual(set(board.cookies), {None})

    def test_badge_link_leads_to_the_repository(self):
        base, _ = self.serve(True)
        with self.assertRaises(HTTPError) as caught:
            build_opener(NoRedirect).open(f"{base}/badge/alles", timeout=2)
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual(caught.exception.headers["Location"], "/#repo/p1")
        caught.exception.close()

    def test_badges_are_off_unless_enabled(self):
        base, _ = self.serve(False)
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{base}/badge/alles.svg", timeout=2)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
