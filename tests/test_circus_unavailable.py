from http.client import RemoteDisconnected
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from circus_extras import api
from circus_extras.api import Circus, CircusUnavailable, skip_while_circus_down


class Opener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return BytesIO(outcome)


def http_error(code):
    return HTTPError("http://circus/api/v1/x", code, "error", {}, None)


class RetryTest(TestCase):
    def client(self, *outcomes):
        circus = Circus("http://circus", retry_delays=(1, 2))
        circus.opener = Opener(*outcomes)
        return circus

    def test_waits_for_a_restarting_circus(self):
        circus = self.client(URLError(ConnectionRefusedError()), http_error(502), b'{"ok": true}')
        with patch.object(api, "sleep") as sleep:
            self.assertEqual(circus.get("/x"), {"ok": True})
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    def test_gives_up_after_the_last_wait(self):
        circus = self.client(*[RemoteDisconnected()] * 3)
        with patch.object(api, "sleep"), self.assertRaises(CircusUnavailable):
            circus.get("/x")
        self.assertEqual(circus.opener.calls, 3)

    def test_a_wrong_request_fails_at_once(self):
        circus = self.client(http_error(404))
        with patch.object(api, "sleep") as sleep, self.assertRaises(HTTPError):
            circus.get("/x")
        sleep.assert_not_called()

    def test_no_retries_when_disabled(self):
        circus = Circus("http://circus", retry_delays=())
        circus.opener = Opener(URLError(ConnectionRefusedError()))
        with self.assertRaises(CircusUnavailable):
            circus.get("/x")


class SkipTest(TestCase):
    def test_a_down_circus_skips_the_run(self):
        @skip_while_circus_down
        def main():
            raise CircusUnavailable("Circus is unavailable")
        with patch("sys.stderr"):
            self.assertEqual(main(), 0)

    def test_other_failures_still_fail(self):
        @skip_while_circus_down
        def main():
            raise ValueError("bad response")
        with self.assertRaises(ValueError):
            main()

    def test_the_result_passes_through(self):
        self.assertEqual(skip_while_circus_down(lambda: 3)(), 3)
