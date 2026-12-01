"""Commit and pull request details from GitHub for the dashboard's hover cards."""

from collections import OrderedDict
import posixpath
import re
from threading import Lock
from time import monotonic
from urllib.parse import quote
from urllib.error import HTTPError

COMMIT_CACHE = 1024
PULL_TTL = 120      # seconds a pull request's details are reused
MISSING_TTL = 600   # seconds a 404 is remembered
MESSAGE_LIMIT = 4000
BODY_LIMIT = 600
SLUG = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
SHA = re.compile(r"[0-9a-f]{7,64}")
BRANCH = re.compile(r"(?!.*\.\.)(?!/)[A-Za-z0-9._/+-]{1,200}(?<!/)")
BRANCH_TTL = 60     # seconds a branch's head is reused
# Where a repository keeps its logo: .github/ first, the convention we settle on, then the
# places some repositories already use.
LOGO_PATHS = (".github/logo.svg", ".github/logo.png", "assets/logo.svg", "assets/logo.png",
              "docs/logo.svg", "docs/logo.png")
LOGO_TTL = 6 * 3600
LOGO_LIMIT = 512 * 1024
LOGO_HOPS = 4       # symlinks followed from one logo path


def image_type(body):
    """The content type of a PNG or SVG file, or None for anything else."""
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    head = body[:2048].lstrip().lower()
    if head.startswith((b"<svg", b"<?xml", b"<!--", b"<!doctype svg")) and b"<svg" in body[:65536].lower():
        return "image/svg+xml"
    return None


def symlink_target(path, body):
    """The repository path a symlink at path points to, or None when body is no such link."""
    try:
        target = body.decode().strip()
    except UnicodeDecodeError:
        return None
    if not target or len(target) > 300 or "\n" in target or target.startswith("/"):
        return None
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    if resolved.startswith("../") or resolved == ".." or not resolved.endswith((".svg", ".png")):
        return None
    return resolved


def github_slug(repository):
    """owner/repo of a GitHub repository URL (https, git@, github: shorthand), else None."""
    url = (repository or "").strip().removeprefix("git+")
    if url.startswith("github:"):
        slug = url.removeprefix("github:")
    else:
        match = re.match(r"^(?:https?://|ssh://)?(?:git@)?github\.com[:/](.+)$", url)
        if not match:
            return None
        slug = match[1]
    slug = re.sub(r"[?#].*$", "", slug).rstrip("/").removesuffix(".git")
    slug = "/".join(slug.split("/")[:2])
    return slug if SLUG.fullmatch(slug) else None


def person(user, git=None):
    git = git or {}
    return {
        "name": (git.get("name") or (user or {}).get("login") or "")[:200],
        "login": ((user or {}).get("login") or "")[:100],
        "avatar": ((user or {}).get("avatar_url") or "")[:300],
        "date": git.get("date"),
    }


def commit_details(data):
    commit = data.get("commit") or {}
    stats = data.get("stats") or {}
    author = person(data.get("author"), commit.get("author"))
    committer = person(data.get("committer"), commit.get("committer"))
    return {
        "sha": data.get("sha"),
        "message": (commit.get("message") or "")[:MESSAGE_LIMIT],
        "author": author,
        "committer": committer if committer["name"] != author["name"] or committer["date"] != author["date"] else None,
        "verified": bool((commit.get("verification") or {}).get("verified")),
        "parents": len(data.get("parents") or []),
        "additions": stats.get("additions"),
        "deletions": stats.get("deletions"),
        "files": len(data.get("files") or []) if data.get("files") is not None else None,
        "url": data.get("html_url"),
    }


def branch_details(data, pulls):
    head = data.get("commit") or {}
    commit = head.get("commit") or {}
    message = commit.get("message") or ""
    return {
        "name": data.get("name"),
        "protected": bool(data.get("protected")),
        "sha": head.get("sha"),
        "subject": message.split("\n", 1)[0][:300],
        "author": person(head.get("author"), commit.get("author")),
        "verified": bool((commit.get("verification") or {}).get("verified")),
        "pulls": [{"number": pull.get("number"), "title": (pull.get("title") or "")[:200], "draft": bool(pull.get("draft"))}
                  for pull in (pulls or [])[:3]],
        "url": (data.get("_links") or {}).get("html"),
    }


def pull_details(data):
    return {
        "number": data.get("number"),
        "title": (data.get("title") or "")[:300],
        "state": "merged" if data.get("merged_at") else data.get("state"),
        "draft": bool(data.get("draft")),
        "author": person(data.get("user")),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "merged_at": data.get("merged_at"),
        "closed_at": data.get("closed_at"),
        "head": ((data.get("head") or {}).get("ref") or "")[:200],
        "base": ((data.get("base") or {}).get("ref") or "")[:200],
        "commits": data.get("commits"),
        "additions": data.get("additions"),
        "deletions": data.get("deletions"),
        "files": data.get("changed_files"),
        "comments": (data.get("comments") or 0) + (data.get("review_comments") or 0),
        "labels": [str(label.get("name"))[:60] for label in (data.get("labels") or [])][:8],
        "body": (data.get("body") or "")[:BODY_LIMIT],
        "url": data.get("html_url"),
    }


class ForgeMeta:
    """Cached GitHub lookups: a commit never changes, a pull request is re-read every few minutes."""

    def __init__(self, github):
        self.github = github
        self.lock = Lock()
        self.cache = OrderedDict()   # key -> (time, ttl, value or None)

    def cached(self, key, ttl, fetch, missing=MISSING_TTL):
        with self.lock:
            entry = self.cache.get(key)
            if entry and (entry[1] is None or monotonic() - entry[0] < entry[1]):
                self.cache.move_to_end(key)
                return entry[2]
        try:
            value = fetch()
            keep = ttl if value is not None else missing
        except HTTPError as error:
            error.close()
            if error.code not in {404, 422}:
                raise
            value, keep = None, missing
        with self.lock:
            self.cache[key] = (monotonic(), keep, value)
            while len(self.cache) > COMMIT_CACHE:
                self.cache.popitem(last=False)
        return value

    def commit(self, slug, sha):
        return self.cached(("commit", slug, sha), None,
                           lambda: commit_details(self.github.request(slug, f"commits/{sha}")))

    def branch(self, slug, name):
        def fetch():
            data = self.github.request(slug, f"branches/{quote(name, safe='')}")
            owner = slug.split("/")[0]
            try:
                pulls = self.github.request(slug, "pulls", state="open", head=f"{owner}:{name}", per_page=3)
            except HTTPError as error:
                error.close()
                pulls = []
            return branch_details(data, pulls)
        return self.cached(("branch", slug, name), BRANCH_TTL, fetch)

    def logo(self, slug):
        """(content type, bytes) of the repository's logo, or None."""
        def fetch():
            for path in LOGO_PATHS:
                found = self.image(slug, path)
                if found:
                    return found
            return None
        return self.cached(("logo", slug), LOGO_TTL, fetch, missing=LOGO_TTL)

    def image(self, slug, path):
        """An SVG or PNG at path, following symlinks inside the repository."""
        for _ in range(LOGO_HOPS):
            try:
                body = self.github.raw(slug, path, LOGO_LIMIT)
            except HTTPError as error:
                error.close()
                if error.code != 404:
                    raise
                return None
            if not body:
                return None
            kind = image_type(body)
            if kind:
                return kind, body
            # GitHub can answer a symlink with its target path instead of the file.
            target = symlink_target(path, body)
            if target is None:
                return None
            path = target
        return None

    def pull(self, slug, number):
        return self.cached(("pull", slug, number), PULL_TTL,
                           lambda: pull_details(self.github.request(slug, f"pulls/{number}")))
