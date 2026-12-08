from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen
from xml.etree import ElementTree

from circus_extras.__main__ import BOARDS, CHARTS, Handler
from circus_extras.evaluation_chart import alt_text, head_svg, legend, pill_svg, row_svg, tally, version
from circus_extras.pr_comments import comment_body

EVALUATION = "4be3d8b9-044f-4ef1-ab71-96286bf840fc"
SIBLING = "11111111-2222-3333-4444-555555555555"
HELD = ["circus-extras-block-native-arm"]


def build(status, drv, system="x86_64-linux", features=()):
    return {"status": status, "drv_path": drv, "system": system, "required_features": list(features)}


class TallyTests(unittest.TestCase):
    def test_pending_builds_split_into_queued_and_held(self):
        totals = tally([
            build("succeeded", "a"), build("failed", "b"), build("running", "c"),
            build("pending", "d"), build("pending", "e", "aarch64-linux", HELD), build("cancelled", "f"),
        ])
        self.assertEqual(totals, {"ok": 1, "fail": 1, "run": 1, "queued": 1, "held": 1, "done": 3, "total": 6})
        self.assertEqual(alt_text(totals), "3 of 6 jobs done, 1 failed, 1 running, 1 queued, 1 held")

    def test_version_follows_the_counts(self):
        totals = tally([build("pending", "a")])
        same = version(totals, [("x86_64", totals)])
        self.assertEqual(same, version(dict(totals), [("x86_64", dict(totals))]))
        self.assertNotEqual(same, version(tally([build("succeeded", "a")]), [("x86_64", totals)]))


class SvgTests(unittest.TestCase):
    def test_parts_are_valid_svg(self):
        totals = tally([build("succeeded", "a"), build("pending", "b", "aarch64-linux", HELD)])
        head = head_svg(totals)
        self.assertEqual(ElementTree.fromstring(head).get("aria-label"), "1 of 2 jobs done, 1 held")
        self.assertIn(b">held</text>", head)  # the headline state
        self.assertIn(b'fill="url(#hatch)"', head)
        self.assertIn(b"fill:#e6edf3", head_svg(totals, "dark"))
        pill = pill_svg(totals, "held")
        self.assertEqual(ElementTree.fromstring(pill).get("aria-label"), "1 held")
        row = row_svg("<arm>", tally([build("pending", "b", "aarch64-linux", HELD)]))
        self.assertIn(b"&lt;arm&gt;", row)
        self.assertIn(b">0/1</text>", row)
        for body in (head, pill, row):
            self.assertNotIn(b"<script", body)
        self.assertEqual(legend(totals), ["ok", "held"])

    def test_running_builds_pulse(self):
        self.assertIn(b'class="run"', head_svg(tally([build("running", "a")])))


class CommentTests(unittest.TestCase):
    def test_chart_replaces_the_emoji_bar_and_tables(self):
        evaluation = {"id": EVALUATION, "status": "completed", "commit_hash": "0" * 40}
        builds = [build("succeeded", "a"), build("pending", "b", "aarch64-linux", HELD)]
        jobsets = [{"name": "x86_64", "evaluation": evaluation, "builds": builds[:1]},
                   {"name": "aarch64", "evaluation": evaluation, "builds": builds[1:]}]
        body = comment_body(evaluation, builds, "https://build.example.com", True, jobsets, chart=True)
        chart = f"https://build.example.com/badge/evaluation/{EVALUATION}.svg"
        self.assertIn(f'<a href="https://build.example.com/evaluation/{EVALUATION}"><picture>', body)
        self.assertRegex(body, rf'srcset="{chart}\?v=[0-9a-f]{{12}}&part=head&theme=dark"')
        self.assertIn('<img alt="1 of 2 jobs done, 1 held" src="', body)
        # Legend pills link to the jobs in their state; held ones to the force page.
        self.assertIn(f'<a href="https://build.example.com/evaluation/{EVALUATION}/ok"><picture>', body)
        self.assertIn(f'<a href="https://build.example.com/evaluation/{EVALUATION}/force"><picture>', body)
        self.assertIn("part=pill&name=held&theme=light", body)
        self.assertIn("part=jobset&name=aarch64&theme=light", body)
        self.assertIn('alt="aarch64: 0 of 1 jobs done, 1 held"', body)
        self.assertNotIn("🟩", body)
        self.assertNotIn("| ✅ Succeeded", body)
        self.assertNotIn("| | Jobset |", body)
        # Held builds keep their callout, without the status line the chart replaces.
        self.assertIn("> [!WARNING]\n> ⏸️ **1 build is held**", body)
        self.assertNotIn("jobs complete", body)
        running = [build("succeeded", "a"), build("running", "b")]
        quiet = comment_body(evaluation, running, "https://build.example.com", True, None, chart=True)
        self.assertNotIn("> [!", quiet)
        self.assertIn("part=head", quiet)
        self.assertNotIn("View evaluation details", quiet)
        self.assertIn("### 🎪 Circus · 000000000000\n", quiet)
        self.assertTrue(quiet.endswith("commit 000000000000"))
        plain = comment_body(evaluation, builds, "https://build.example.com", True, jobsets)
        self.assertIn("🟩", plain)
        self.assertNotIn("/badge/evaluation/", plain)


class FakeBoard:
    def __init__(self, circus):
        self.circus = circus
        self.calls = 0

    def pull_request_evaluations(self, evaluation_id):
        self.calls += 1
        if evaluation_id != EVALUATION:
            raise HTTPError("u", 404, "missing", {}, None)
        return [({"id": EVALUATION, "status": "completed"}, "x86_64"), ({"id": SIBLING, "status": "completed"}, "aarch64")]

    def raw_builds(self, evaluation_id):
        if evaluation_id == EVALUATION:
            return [build("succeeded", "a"), build("succeeded", "shared")]
        return [build("pending", "b", "aarch64-linux", HELD), build("succeeded", "shared")]


class ChartRouteTests(unittest.TestCase):
    def serve(self, public=True):
        circus = object()
        BOARDS[id(circus)] = board = FakeBoard(circus)
        self.addCleanup(BOARDS.pop, id(circus), None)
        self.addCleanup(CHARTS.pop, id(circus), None)
        options = SimpleNamespace(user_sessions=True, adapter_only=False, public_badges=public)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, circus=circus, worker_client=circus, options=options))
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", board

    def test_chart_is_public_merged_and_cached(self):
        base, board = self.serve()
        for _ in range(2):
            with urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg?v=abc", timeout=2) as response:
                self.assertEqual(response.headers["Content-Type"], "image/svg+xml")
                self.assertEqual(response.headers["Cache-Control"], "public, max-age=60")
                body = response.read()
        # The shared derivation counts once, as in the comment.
        self.assertIn(b'aria-label="2 of 3 jobs done, 1 held"', body)
        self.assertEqual(board.calls, 1)
        with urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg?theme=dark", timeout=2) as response:
            self.assertIn(b"fill:#e6edf3", response.read())
        with urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg?part=pill&name=held", timeout=2) as response:
            self.assertIn(b'aria-label="1 held"', response.read())
        with urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg?part=jobset&name=aarch64", timeout=2) as response:
            self.assertIn(b'aria-label="aarch64: 1 of 2 jobs done, 1 held"', response.read())
        for query in ("part=jobset&name=nope", "part=pill&name=nope", "part=nope"):
            with self.assertRaises(HTTPError) as caught:
                urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg?{query}", timeout=2)
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()

    def test_unknown_evaluation_and_disabled_badges_are_404(self):
        base, _ = self.serve()
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{base}/badge/evaluation/{SIBLING}.svg", timeout=2)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()
        base, _ = self.serve(public=False)
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{base}/badge/evaluation/{EVALUATION}.svg", timeout=2)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
