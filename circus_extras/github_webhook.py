"""Route GitHub App deliveries to Circus's project webhook endpoints."""

from argparse import ArgumentParser
from datetime import datetime
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import UUID

from .api import Circus


APP_PATH = "/api/v1/webhooks/github"
MAX_BODY = 2 * 1024 * 1024
MAINTAINER_EVENTS = {"pull_request_review", "workflow_run"}
SLUG = re.compile(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+")


def signature(secret, body):
    return "sha256=" + hmac.digest(secret, body, "sha256").hex()


def repository_slug(url):
    if url.startswith("git@github.com:"):
        url = "ssh://git@github.com/" + url.removeprefix("git@github.com:")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc.lower() == "github.com":
        pass
    elif parts.scheme == "ssh" and parts.netloc.lower() == "git@github.com":
        pass
    else:
        return None
    if parts.query or parts.fragment:
        return None
    slug = parts.path.removeprefix("/").removesuffix("/").removesuffix(".git")
    return slug.casefold() if SLUG.fullmatch(slug) else None


def project_for(circus, slug):
    offset = 0
    found = None
    while True:
        projects = circus.get("/projects", limit=100, offset=offset)
        for project in projects["items"]:
            if repository_slug(project["repository_url"]) == slug:
                if found is not None:
                    raise ValueError("Ambiguous repository")
                found = UUID(project["id"])
        offset += len(projects["items"])
        if offset >= projects["total"]:
            return found
        if not projects["items"]:
            raise ValueError("Incomplete Circus project list")


def arm_pr_approval(payload, slug, allowed_authors):
    action = payload.get("action")
    if action not in {"opened", "reopened", "synchronize", "ready_for_review"}:
        return None
    try:
        number = payload["number"]
        pr = payload["pull_request"]
        head = pr["head"]
        base = pr["base"]
        author_id = pr["user"]["id"]
    except (KeyError, TypeError):
        return None
    if (
        type(number) is int and 0 < number <= 2_147_483_647
        and type(author_id) is int and author_id in allowed_authors
        and pr.get("draft") is False and pr.get("state") == "open"
        and base.get("ref") == "main"
        and (base.get("repo") or {}).get("full_name", "").casefold() == slug
        and (head.get("repo") or {}).get("full_name", "").casefold() == slug
        and re.fullmatch(r"[0-9a-f]{40}", head.get("sha", ""))
    ):
        return number, head["sha"]
    return None


def maintainer_approval(event, payload, slug, maintainers):
    """(number or None, commit) that a maintainer approved on GitHub, or None.

    A maintainer (someone on the author allowlist) approves one commit by
    approving the pull request in a review, or by letting its workflows run:
    GitHub then starts the runs as the maintainer ("Approve and run
    workflows", also a re-run). Each approval names a commit, so the next push
    needs a new one. Workflow events of pull requests from forks carry no pull
    request number; the database finds it from the commit's evaluations.
    """
    if (payload.get("repository") or {}).get("full_name", "").casefold() != slug:
        return None
    if event == "pull_request_review":
        review = payload.get("review") or {}
        pr = payload.get("pull_request") or {}
        number = pr.get("number")
        commit = review.get("commit_id")
        if (
            payload.get("action") == "submitted"
            and str(review.get("state", "")).casefold() == "approved"
            and (review.get("user") or {}).get("id") in maintainers
            and pr.get("state") == "open"
            and type(number) is int and 0 < number <= 2_147_483_647
            and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)
        ):
            return number, commit
        return None
    if event == "workflow_run":
        run = payload.get("workflow_run") or {}
        commit = run.get("head_sha")
        if (
            run.get("event") == "pull_request"
            # The run GitHub holds for approval is started as the pull request's author.
            and run.get("conclusion") != "action_required"
            and (run.get("triggering_actor") or {}).get("id") in maintainers
            and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)
        ):
            return None, commit
    return None


class ApprovalStore:
    def __init__(self, database, author_file, psql):
        self.database = database
        self.author_file = author_file
        self.psql = psql

    def record(self, payload, slug, project):
        if payload.get("action") == "closed":
            number = payload.get("number")
            closed_at = (payload.get("pull_request") or {}).get("closed_at")
            if type(number) is int and 0 < number <= 2_147_483_647 and closed_at:
                closed_at = datetime.fromisoformat(closed_at.replace("Z", "+00:00"))
                if closed_at.tzinfo is not None:
                    self.run(
                        "SELECT circus_extras_scheduler.close_pull_request(:'project', :'number', :'closed');",
                        project=project, number=number, closed=closed_at.isoformat(),
                    )
            return
        allowed_authors = json.loads(self.author_file.read_bytes())
        approval = arm_pr_approval(payload, slug, allowed_authors)
        if approval is not None:
            number, commit = approval
            self.run(
                "SELECT circus_extras_scheduler.approve_pull_request(:'repository', :'number', :'commit');",
                repository=f"https://github.com/{slug}", number=number, commit=commit,
            )
        if payload.get("action") == "reopened":
            self.reopen(payload, project)

    def record_maintainer(self, event, payload, slug):
        """Approve the commit a maintainer approved on GitHub, if any."""
        maintainers = json.loads(self.author_file.read_bytes())
        approval = maintainer_approval(event, payload, slug, maintainers)
        if approval is None:
            return
        number, commit = approval
        repository = f"https://github.com/{slug}"
        if number is None:
            self.run(
                "SELECT circus_extras_scheduler.approve_pull_request_commit(:'repository', :'commit');",
                repository=repository, commit=commit,
            )
        else:
            self.run(
                "SELECT circus_extras_scheduler.approve_pull_request(:'repository', :'number', :'commit');",
                repository=repository, number=number, commit=commit,
            )

    def reopen(self, payload, project):
        number = payload.get("number")
        pr = payload.get("pull_request") or {}
        commit = (pr.get("head") or {}).get("sha")
        base = (pr.get("base") or {}).get("ref")
        updated_at = pr.get("updated_at")
        if (
            type(number) is not int or not 0 < number <= 2_147_483_647
            or pr.get("state") != "open" or pr.get("draft") is not False
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or not isinstance(base, str) or not base or not isinstance(updated_at, str)
        ):
            return
        reopened_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if reopened_at.tzinfo is not None:
            self.run(
                "SELECT circus_extras_scheduler.reopen_pull_request(:'project', :'number', :'commit', :'base', :'reopened');",
                project=project, number=number, commit=commit, base=base, reopened=reopened_at.isoformat(),
            )

    def run(self, sql, **parameters):
        args = [
            self.psql, "-X", "--no-password", "--quiet", "--set", "ON_ERROR_STOP=1",
            "--dbname", self.database,
        ]
        for key, value in parameters.items():
            args.extend(("--set", f"{key}={value}"))
        subprocess.run(
            args, input=sql, text=True, check=True, timeout=10, stdout=subprocess.DEVNULL,
        )


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, circus, secret_file, approval_store=None, **kwargs):
        self.circus = circus
        self.secret_file = secret_file
        self.approval_store = approval_store
        args[0].settimeout(15)
        super().__init__(*args, **kwargs)

    def respond(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != APP_PATH:
            self.respond(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.respond(400)
            return
        if not 0 < length <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            self.respond(413)
            return
        try:
            body = self.rfile.read(length)
            secret = self.secret_file.read_bytes().strip()
            supplied = self.headers.get("X-Hub-Signature-256", "").encode()
            if not secret or not hmac.compare_digest(supplied, signature(secret, body).encode()):
                self.respond(401)
                return
            event = self.headers.get("X-GitHub-Event")
            if event in MAINTAINER_EVENTS:
                # Approvals for the worker policy only; Circus has no use for these.
                payload = json.loads(body)
                slug = payload["repository"]["full_name"]
                if not SLUG.fullmatch(slug):
                    raise ValueError("Invalid GitHub repository")
                if self.approval_store is not None:
                    self.approval_store.record_maintainer(event, payload, slug.casefold())
                self.respond(202)
                return
            if event not in {"push", "pull_request"}:
                self.respond(202)
                return
            try:
                payload = json.loads(body)
                slug = payload["repository"]["full_name"]
                if not SLUG.fullmatch(slug):
                    raise ValueError("Invalid GitHub repository")
            except (KeyError, ValueError, TypeError):
                self.respond(400)
                return
            project = project_for(self.circus, slug.casefold())
            if project is None:
                self.respond(202)
                return
            if event == "pull_request" and self.approval_store is not None:
                self.approval_store.record(payload, slug.casefold(), project)
            if event == "pull_request" and payload.get("action") == "ready_for_review":
                if not isinstance(payload.get("pull_request"), dict) or payload["pull_request"].get("draft") is not False:
                    self.respond(202)
                    return
                payload["action"] = "opened"
                body = json.dumps(payload).encode()
            request = Request(
                f"{self.circus.url}/webhooks/{project}/github",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": event,
                    "X-Hub-Signature-256": signature(secret, body),
                },
            )
            with self.circus.opener.open(request, timeout=15) as response:
                self.respond(response.status, response.read(8192))
        except HTTPError as error:
            error.close()
            self.respond(502)
        except (URLError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            self.respond(502)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--webhook-secret-file", type=Path, required=True)
    parser.add_argument("--approval-database")
    parser.add_argument("--approval-author-file", type=Path)
    parser.add_argument("--psql", default="psql")
    parser.add_argument("--port", type=int, default=8902)
    args = parser.parse_args()
    if bool(args.approval_database) != bool(args.approval_author_file):
        parser.error("PR admission requires both a local approval database and an author allowlist")
    approval_store = None
    if args.approval_database:
        approval_store = ApprovalStore(args.approval_database, args.approval_author_file, args.psql)
    handler = partial(
        Handler, circus=Circus(args.circus_url, args.api_key_file),
        secret_file=args.webhook_secret_file,
        approval_store=approval_store,
    )
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
