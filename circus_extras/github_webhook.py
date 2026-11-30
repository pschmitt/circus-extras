"""Route GitHub App deliveries to Circus's project webhook endpoints."""

from argparse import ArgumentParser
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import UUID

from .api import Circus


APP_PATH = "/api/v1/webhooks/github"
MAX_BODY = 2 * 1024 * 1024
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


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, circus, secret_file, **kwargs):
        self.circus = circus
        self.secret_file = secret_file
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
        except (URLError, OSError, ValueError, KeyError, TypeError):
            self.respond(502)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--webhook-secret-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8902)
    args = parser.parse_args()
    handler = partial(
        Handler, circus=Circus(args.circus_url, args.api_key_file),
        secret_file=args.webhook_secret_file,
    )
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
