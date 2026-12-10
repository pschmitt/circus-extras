from io import BytesIO
import unittest
from urllib.error import HTTPError

from circus_extras.forge_meta import ForgeMeta, github_slug


class FakeGitHub:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def raw(self, repo, path, limit):
        self.calls.append((repo, path))
        answer = self.answers.get(path, 404)
        if isinstance(answer, int):
            raise HTTPError("https://api.github.com", answer, "nope", {}, BytesIO())
        return answer

    def request(self, repo, path, **query):
        self.calls.append((repo, path))
        answer = self.answers[path]
        if isinstance(answer, int):
            raise HTTPError("https://api.github.com", answer, "nope", {}, BytesIO())
        return answer


COMMIT = {
    "sha": "a" * 40,
    "html_url": "https://github.com/o/r/commit/" + "a" * 40,
    "parents": [{}],
    "stats": {"additions": 3, "deletions": 1},
    "files": [{}, {}],
    "author": {"login": "octo", "avatar_url": "x"},
    "commit": {
        "message": "Subject line\n\nBody text",
        "author": {"name": "Octo Cat", "date": "2026-11-30T10:00:00Z"},
        "committer": {"name": "Octo Cat", "date": "2026-11-30T10:00:00Z"},
        "verification": {"verified": True},
    },
}


class ForgeMetaTests(unittest.TestCase):
    def test_slug_of_common_repository_urls(self):
        for url in ("https://github.com/o/r", "https://github.com/o/r.git", "git@github.com:o/r.git",
                    "github:o/r", "git+https://github.com/o/r/", "ssh://git@github.com/o/r"):
            self.assertEqual(github_slug(url), "o/r", url)
        self.assertIsNone(github_slug("https://gitlab.com/o/r"))
        self.assertIsNone(github_slug(""))

    def test_commit_details_are_fetched_once(self):
        github = FakeGitHub({f"commits/{'a' * 40}": COMMIT})
        forge = ForgeMeta(github)
        details = forge.commit("o/r", "a" * 40)
        forge.commit("o/r", "a" * 40)
        self.assertEqual(len(github.calls), 1)
        self.assertEqual(details["message"], "Subject line\n\nBody text")
        self.assertEqual(details["author"]["login"], "octo")
        self.assertIsNone(details["committer"])
        self.assertTrue(details["verified"])
        self.assertEqual((details["additions"], details["deletions"], details["files"]), (3, 1, 2))

    def test_pull_request_state_and_missing_ones(self):
        github = FakeGitHub({
            "pulls/7": {"number": 7, "title": "Add it", "state": "closed", "merged_at": "2026-11-30T10:00:00Z",
                        "user": {"login": "octo"}, "head": {"ref": "feature"}, "base": {"ref": "main"},
                        "labels": [{"name": "deps"}], "comments": 1, "review_comments": 2},
            "pulls/8": 404,
        })
        forge = ForgeMeta(github)
        pull = forge.pull("o/r", 7)
        self.assertEqual((pull["state"], pull["head"], pull["base"], pull["comments"]), ("merged", "feature", "main", 3))
        self.assertEqual(pull["labels"], ["deps"])
        self.assertIsNone(forge.pull("o/r", 8))
        self.assertIsNone(forge.pull("o/r", 8))
        self.assertEqual(github.calls.count(("o/r", "pulls/8")), 1)

    def test_other_errors_are_not_cached(self):
        github = FakeGitHub({"pulls/9": 500})
        forge = ForgeMeta(github)
        for _ in range(2):
            with self.assertRaises(HTTPError):
                forge.pull("o/r", 9)
        self.assertEqual(len(github.calls), 2)


if __name__ == "__main__":
    unittest.main()


class BranchTests(unittest.TestCase):
    def test_branch_head_and_open_pull_requests(self):
        github = FakeGitHub({
            "branches/feature%2Fx": {"name": "feature/x", "protected": True, "commit": COMMIT,
                                     "_links": {"html": "https://github.com/o/r/tree/feature/x"}},
            "pulls": [{"number": 7, "title": "Add x", "draft": False}],
        })
        branch = ForgeMeta(github).branch("o/r", "feature/x")
        self.assertEqual(branch["subject"], "Subject line")
        self.assertTrue(branch["protected"])
        self.assertTrue(branch["verified"])
        self.assertEqual(branch["pulls"], [{"number": 7, "title": "Add x", "draft": False}])


class LogoTests(unittest.TestCase):
    def test_first_logo_path_that_exists_wins_and_is_cached(self):
        github = FakeGitHub({"assets/logo.svg": b"<svg/>", ".github/logo.png": b"not an image"})
        meta = ForgeMeta(github)
        self.assertEqual(meta.logo("o/r"), ("image/svg+xml", b"<svg/>"))
        self.assertEqual(meta.logo("o/r"), ("image/svg+xml", b"<svg/>"))
        # All locations are asked at once; the cached answer asks none again.
        self.assertEqual(len(github.calls), 6)

    def test_found_logos_are_listed_with_a_version(self):
        from circus_extras.forge_meta import LOGO_VERSIONS
        LOGO_VERSIONS.clear()
        ForgeMeta(FakeGitHub({"assets/logo.svg": b"<svg/>"})).logo("O/Logo")
        ForgeMeta(FakeGitHub({})).logo("o/none")
        self.assertEqual(set(LOGO_VERSIONS), {"o/logo"})
        self.assertEqual(len(LOGO_VERSIONS["o/logo"]), 12)
        # A changed logo gets a new version.
        before = LOGO_VERSIONS["o/logo"]
        ForgeMeta(FakeGitHub({"assets/logo.svg": b"<svg id='new'/>"})).logo("o/logo")
        self.assertNotEqual(LOGO_VERSIONS["o/logo"], before)
        LOGO_VERSIONS.clear()

    def test_logo_survives_a_restart_on_disk(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            ForgeMeta(FakeGitHub({".github/logo.png": b"\x89PNG\r\n\x1a\nx"}), directory).logo("o/r")
            ForgeMeta(FakeGitHub({}), directory).logo("o/none")
            fresh = FakeGitHub({})
            again = ForgeMeta(fresh, directory)
            self.assertEqual(again.logo("o/r"), ("image/png", b"\x89PNG\r\n\x1a\nx"))
            self.assertIsNone(again.logo("o/none"))
            self.assertEqual(fresh.calls, [])

    def test_no_logo_is_remembered(self):
        github = FakeGitHub({})
        meta = ForgeMeta(github)
        self.assertIsNone(meta.logo("o/r"))
        calls = len(github.calls)
        self.assertIsNone(meta.logo("o/r"))
        self.assertEqual(len(github.calls), calls)

    def test_symlinked_logo_is_followed_inside_the_repository(self):
        github = FakeGitHub({".github/logo.svg": b"../art/logo.svg", "art/logo.svg": b"<?xml version='1.0'?><svg/>"})
        self.assertEqual(ForgeMeta(github).logo("o/r")[0], "image/svg+xml")

    def test_symlink_out_of_the_repository_is_ignored(self):
        github = FakeGitHub({".github/logo.svg": b"../../etc/logo.svg", ".github/logo.png": b"\x89PNG\r\n\x1a\nrest"})
        self.assertEqual(ForgeMeta(github).logo("o/r"), ("image/png", b"\x89PNG\r\n\x1a\nrest"))
