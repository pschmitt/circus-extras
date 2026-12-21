import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from circus_extras import cache_sync as cs

A = f"/nix/store/{'a' * 32}-iso"
B = f"/nix/store/{'b' * 32}-gone"


def completed(stdout="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


class SyncTest(unittest.TestCase):
    def test_pushes_only_rows_still_in_the_store(self) -> None:
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[0] == "psql":
                return completed(f"{A}\n{B}\n{A}\n")
            if cmd[:2] == ["nix-store", "--check-validity"]:
                return completed(f"{B}\n")
            return completed()

        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.json"
            secrets.write_text(json.dumps({"pub": {"data": {"token": "t", "server_url": "https://n"}}}))
            args = SimpleNamespace(psql="psql", database="circus", hours=30, niks3="niks3",
                                   secrets_file=secrets, secret_name="pub", runtime_dir=Path(tmp))
            with patch.object(cs.subprocess, "run", side_effect=run):
                self.assertEqual(cs.sync(args), 0)

        realise = [c for c in calls if c[0][:2] == ["nix-store", "--realise"]]
        self.assertEqual(realise[0][0][-1], A)
        self.assertNotIn(B, realise[0][0])
        pushed = [c for c in calls if c[0][0] == "niks3"]
        self.assertEqual(pushed[0][1]["input"], f"{A}\n")
        self.assertEqual(pushed[0][1]["env"]["NIKS3_SERVER_URL"], "https://n")

    def test_nothing_to_do_without_rows(self) -> None:
        with patch.object(cs.subprocess, "run", return_value=completed("")) as run:
            args = SimpleNamespace(psql="psql", database="circus", hours=30)
            self.assertEqual(cs.sync(args), 0)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
