"""Synchronize a single GitHub App status comment for each active Circus PR."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener
from uuid import UUID

from .api import Circus, NoRedirects
from .github_webhook import repository_slug


MARKER = "<!-- circus-pr-status -->"
ACTIVE = {"pending", "running"}
EVALUATION_LABELS = {
    "pending": "Evaluation queued",
    "running": "Evaluation is running",
    "failed": "Evaluation failed",
    "timed_out": "Evaluation timed out",
    "cancelled": "Evaluation was cancelled",
}
FAILED_BUILDS = {
    "failed", "dependency_failed", "failed_with_output", "timeout", "cached_failure",
    "log_limit_exceeded", "nar_size_limit_exceeded", "non_deterministic", "oom_killed",
}


class GitHub:
    def __init__(self, token_file, api_version="2022-11-28"):
        self.token_file = token_file
        self.api_version = api_version
        self.opener = build_opener(NoRedirects())

    def request(self, repo, path, method="GET", body=None, **query):
        url = f"https://api.github.com/repos/{repo}/{path}"
        if query:
            url += "?" + urlencode(query)
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + self.token_file.read_text().strip(),
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": self.api_version,
            "User-Agent": "circus-extras",
        }
        data = json.dumps(body).encode() if body is not None else None
        with self.opener.open(Request(url, data, headers, method=method), timeout=15) as response:
            body = response.read()
            return json.loads(body) if body else None

    def update_comment(self, repo, number, commit, author, body):
        pull = self.request(repo, f"pulls/{number}")
        if pull["state"] != "open" or pull["head"]["sha"] != commit:
            return
        page = 1
        previous = None
        while previous is None:
            comments = self.request(repo, f"issues/{number}/comments", per_page=100, page=page)
            previous = next((
                comment for comment in comments
                if (comment.get("user") or {}).get("login") == author
                and MARKER in (comment.get("body") or "")
            ), None)
            if len(comments) < 100:
                break
            page += 1
        if previous and previous["body"] == body:
            return
        # A synchronize event may arrive while the existing comment is read.
        pull = self.request(repo, f"pulls/{number}")
        if pull["state"] != "open" or pull["head"]["sha"] != commit:
            return
        if previous is None:
            self.request(repo, f"issues/{number}/comments", "POST", {"body": body})
        else:
            self.request(repo, f"issues/comments/{int(previous['id'])}", "PATCH", {"body": body})


def comment_body(evaluation, builds, public_url):
    counts = Counter(build["status"] for build in builds)
    active = sum(counts[status] for status in ACTIVE)
    failed = sum(counts[status] for status in FAILED_BUILDS)
    total = counts.total()
    label = EVALUATION_LABELS.get(evaluation["status"])
    if label is None:
        if active:
            label = "Builds are still running"
        elif failed:
            label = "Some builds failed"
        elif total and counts["succeeded"] == total:
            label = "All builds passed"
        else:
            label = "Evaluation finished"
    progress = ""
    if total:
        headline = (f"{total} jobs discovered" if evaluation["status"] == "running"
                    else f"{total - active}/{total} jobs complete")
        progress = (
            f"**{headline}** · {counts['succeeded']} succeeded · {failed} failed"
            f" · {counts['running']} running · {counts['pending']} queued\n\n"
        )
    commit = evaluation["commit_hash"][:12]
    detail = f"{public_url}/evaluation/{UUID(evaluation['id'])}"
    return f"{MARKER}\n### Circus: {label}\n\n{progress}Commit `{commit}` · [View evaluation details]({detail})"


def github_jobsets(circus):
    def jobsets_for(project):
        repo = repository_slug(project["repository_url"])
        if repo is None:
            return {}
        rows = circus.items(f"/projects/{UUID(project['id'])}/jobsets")
        return {row["id"]: repo for row in rows}

    result = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for rows in pool.map(jobsets_for, circus.items("/projects")):
            result.update(rows)
    return result


def planned_comments(circus, public_url, horizon):
    repositories = None
    seen = set()
    cutoff = datetime.now(timezone.utc) - horizon
    for evaluation in circus.items("/evaluations"):
        date = datetime.fromisoformat(evaluation["evaluation_time"].replace("Z", "+00:00"))
        if date < cutoff:
            break
        number = evaluation.get("pr_number")
        commit = evaluation["commit_hash"]
        if not number or not re.fullmatch(r"[0-9a-f]{40}", commit) or evaluation.get("superseded_by"):
            continue
        if repositories is None:
            repositories = github_jobsets(circus)
        repo = repositories.get(evaluation["jobset_id"])
        key = repo, number
        if repo is None or key in seen:
            continue
        seen.add(key)
        builds = list(circus.items("/builds", evaluation_id=evaluation["id"]))
        active = evaluation["status"] in ACTIVE or any(build["status"] in ACTIVE for build in builds)
        yield repo, number, commit, comment_body(evaluation, builds, public_url), active


def sync(circus, github, author, public_url, state_file, horizon):
    initializing = False
    try:
        old = json.loads(state_file.read_text())
    except FileNotFoundError:
        old = {}
        initializing = True
    current = {}
    failed = False
    for repo, number, commit, body, active in planned_comments(circus, public_url, horizon):
        key = f"{repo}#{number}"
        current[key] = body
        if old.get(key) == body or (initializing and not active):
            continue
        try:
            github.update_comment(repo, number, commit, author, body)
        except (OSError, URLError, ValueError, KeyError) as error:
            if isinstance(error, HTTPError):
                error.close()
            print(f"Could not sync Circus comment for {repo}#{number}: {type(error).__name__}", file=sys.stderr)
            current.pop(key)
            failed = True
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(current))
    temp.replace(state_file)
    return int(failed)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--public-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--history-hours", type=int, default=72)
    args = parser.parse_args()
    url = urlsplit(args.public_url)
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
        parser.error("--public-url requires an HTTPS origin")
    return sync(
        Circus(args.circus_url, args.api_key_file),
        GitHub(args.github_token_file),
        args.author,
        args.public_url.rstrip("/"),
        args.state_file,
        timedelta(hours=args.history_hours),
    )


if __name__ == "__main__":
    raise SystemExit(main())
