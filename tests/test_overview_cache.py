from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from circus_extras.board import Board


class FakeCircus:
    """Overviews that say who fetched them; sessions are admin, user or invalid."""

    def __init__(self):
        self.fetches = []

    def get(self, path, *, cookie=None, **params):
        if path == "/me":
            if cookie not in {"admin", "user"}:
                raise HTTPError(path, 401, "unauthorized", {}, None)
            return {"role": "admin" if cookie == "admin" else "read-only"}
        assert path == "/operator/overview"
        self.fetches.append(cookie)
        sleep(0.05)
        return {"by": cookie}


class OverviewCacheTests(unittest.TestCase):
    def setUp(self):
        self.circus = FakeCircus()
        self.board = Board(self.circus)
        self.start = monotonic()

    def test_viewers_of_one_kind_share_one_fetch(self):
        self.assertEqual(self.board.overview(None), {"by": None})
        self.assertEqual(self.board.overview("user"), {"by": None})
        self.assertEqual(self.circus.fetches, [None])

    def test_admins_get_their_own_overview(self):
        self.board.overview(None)
        self.assertEqual(self.board.overview("admin"), {"by": "admin"})
        self.assertEqual(self.board.overview(None), {"by": None})

    def test_a_quick_admin_frame_may_use_the_subset(self):
        self.board.overview(None)
        self.assertEqual(self.board.overview("admin", quick=True), {"by": None})
        self.assertEqual(self.circus.fetches, [None])

    def test_a_non_admin_never_gets_the_admin_overview(self):
        self.board.overview("admin")
        self.assertEqual(self.board.overview("user", quick=True), {"by": "user"})

    def test_signed_out_visitors_get_nothing_from_the_cache(self):
        self.board.overview(None)
        for cookie in ("", "forged"):
            with self.assertRaises(HTTPError) as caught:
                self.board.overview(cookie)
            self.assertEqual(caught.exception.code, 401)

    def test_concurrent_cold_requests_fetch_once(self):
        threads = [Thread(target=self.board.overview, args=("user",)) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.circus.fetches), 1)

    def test_a_first_frame_takes_an_older_overview(self):
        self.board.overview(None)
        with patch("circus_extras.board.monotonic", side_effect=lambda: self.start + 30):
            self.assertEqual(self.board.overview("user", quick=True), {"by": None})
            self.assertEqual(self.board.overview("user"), {"by": "user"})

    def test_the_shared_overview_expires(self):
        self.board.overview(None)
        with patch("circus_extras.board.monotonic", return_value=10**9):
            self.board.overview(None)
        self.assertEqual(len(self.circus.fetches), 2)


if __name__ == "__main__":
    unittest.main()
