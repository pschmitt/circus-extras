"""Deliver authoritative Circus build statuses through a rotating GitHub App token."""

from argparse import ArgumentParser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from uuid import UUID

from .api import Circus
from .github import GitHub
from .github_webhook import project_for, repository_slug


STATES = {
    "succeeded": ("success", "Build succeeded"),
    "failed": ("failure", "Build failed"),
    "dependency_failed": ("failure", "Build failed"),
    "failed_with_output": ("failure", "Build failed"),
    "non_deterministic": ("failure", "Build failed"),
    "cached_failure": ("failure", "Build failed previously"),
    "running": ("pending", "Build in progress"),
    "pending": ("pending", "Build queued"),
    "cancelled": ("error", "Build cancelled"),
    "aborted": ("error", "Build aborted"),
    "timeout": ("error", "Build timed out"),
    "unsupported_system": ("error", "Unsupported system"),
    "log_limit_exceeded": ("error", "Log limit exceeded"),
    "nar_size_limit_exceeded": ("error", "NAR size limit exceeded"),
    "oom_killed": ("failure", "Build failed (OOM)"),
}


def commit_status(circus, payload):
    repository = repository_slug(payload["project_url"])
    if repository is None:
        return None
    project = project_for(circus, repository)
    if project is None:
        return None
    build = circus.get(f"/builds/{UUID(payload['build_id'])}")
    evaluation = circus.get(f"/evaluations/{UUID(build['evaluation_id'])}")
    if (
        build["job_name"] != payload["build_job"]
        or evaluation["commit_hash"] != payload["commit_hash"]
        or not re.fullmatch(r"[0-9a-f]{40}", evaluation["commit_hash"])
        or evaluation["hidden"]
    ):
        return None
    jobsets = circus.items(f"/projects/{project}/jobsets")
    if not any(row["id"] == evaluation["jobset_id"] for row in jobsets):
        return None
    state, description = STATES[build["status"]]
    return repository, evaluation["commit_hash"], {
        "state": state,
        "description": description,
        "context": "circus/" + build["job_name"],
    }


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, circus, github, **kwargs):
        self.circus = circus
        self.github = github
        args[0].settimeout(15)
        super().__init__(*args, **kwargs)

    def do_POST(self):
        if self.path != "/github-build-status":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 64 * 1024 or self.headers.get("Transfer-Encoding"):
                self.send_error(413)
                return
            payload = json.loads(self.rfile.read(length))
            status = commit_status(self.circus, payload)
            if status is not None:
                repository, commit, value = status
                self.github.request(repository, f"statuses/{commit}", "POST", value)
        except HTTPError as error:
            error.close()
            self.send_error(502)
            return
        except (URLError, OSError, ValueError, KeyError, TypeError):
            self.send_error(502)
            return
        self.send_response(204)
        self.end_headers()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8906)
    args = parser.parse_args()
    handler = partial(
        Handler, circus=Circus(args.circus_url, args.api_key_file),
        github=GitHub(args.github_token_file),
    )
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
