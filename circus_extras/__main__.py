from argparse import ArgumentParser
from datetime import datetime, timezone
from functools import partial
from hmac import compare_digest
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from .api import Circus, arm_overflow_queue, assigned_workers, exact_output, ready_queue
from .badge import Badges, svg as badge_svg
from .evaluation_chart import Charts
from . import board as board_module
from .board import Board, decompress_log
from .bump import BOOSTS, build_to_front, evaluation_to_front, may_bump
from .forge_meta import BRANCH, LOGO_VERSIONS, SHA, SLUG, ForgeMeta, github_slug
from .github import GitHub
from .native_capacity import worker_pool


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}
DASHBOARD_ROUTES = {
    "/operator/overview",
    "/operator/projects",
    "/operator/recent-builds",
    "/operator/failures",
}
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BUILD_ROUTE = re.compile(rf"/builds/{ID}(?:/(?:dependencies|log(?:/stream)?))?")
PROJECT_ROUTE = re.compile(rf"/projects/{ID}/builds")
BOARD_EVALUATION = re.compile(rf"/board/evaluations/({ID})")
LOG_SOURCE = re.compile(rf"/board/builds/({ID})/log-source")
BUILD_LOG = re.compile(rf"/builds/({ID})/log")
LIVE_LOG_IDLE = 2        # seconds of silence that end a snapshot of a live log
LIVE_LOG_LIMIT = 8 * 1024 * 1024
CACHE_LOG_LIMIT = 32 * 1024 * 1024
DRV_PATH = re.compile(r"/nix/store/([0-9a-z]{32}-[A-Za-z0-9+._?=-]{1,200}\.drv)")


def reused_log(build, directory):
    """The contents of a build's log_path inside Circus's log directory, or None."""
    path = build.get("log_path")
    if not directory or not path:
        return None
    try:
        root = Path(directory).resolve()
        file = Path(path).resolve()
        if file.parent != root or not file.is_file():
            return None
        with file.open("rb") as handle:
            body = handle.read(CACHE_LOG_LIMIT + 1)
    except OSError:
        return None
    if len(body) > CACHE_LOG_LIMIT:
        body = body[-CACHE_LOG_LIMIT:]
    return decompress_log(body)


def cache_log(drv_path, caches, opener=None):
    """(cache URL, log text) of a derivation's build log in the first binary cache that has it."""
    match = DRV_PATH.fullmatch(drv_path or "")
    if not match:
        return None
    from urllib.request import Request, build_opener
    opener = opener or build_opener()
    for cache in caches:
        request = Request(f"{cache}/log/{match[1]}", headers={"User-Agent": "circus-extras"})
        try:
            with opener.open(request, timeout=10) as response:
                body = response.read(CACHE_LOG_LIMIT + 1)
        except HTTPError as error:
            error.close()
            continue
        except (URLError, OSError):
            continue
        if not body or len(body) > CACHE_LOG_LIMIT:
            continue
        try:
            return cache, decompress_log(body)
        except (OSError, ValueError, EOFError, ImportError):
            continue
    return None
BUMP_ROUTE = re.compile(rf"/board/(builds|evaluations)/({ID})/bump")
FORCE_ROUTE = re.compile(rf"/board/evaluations/({ID})/force")
BOARD_JOBS = re.compile(r"/board/jobs/(run|queued|fail|ok)")
EFFECT_LOG = re.compile(r"/effects/([0-9a-f]{40}|[0-9a-f]{64})/([A-Za-z0-9][A-Za-z0-9_.+-]{0,120})/log")
EFFECT_LOG_TAIL = 512 * 1024
BUILD_LINK = re.compile(rf"/build/({ID})(?:/log)?")
PROJECT_LINK = re.compile(rf"/(?:dash|simple)/project/({ID})")
EVALUATION_CHART = re.compile(rf"/badge/evaluation/({ID})\.svg")
BADGE = re.compile(r"/badge/([A-Za-z0-9._-]{1,100}?)(\.svg)?")
EVALUATION_LINK = re.compile(rf"/evaluations?/({ID})(?:/(fail|run|queued|ok|skip|bump|force))?")
OUTPUT_ROUTE = re.compile(r"/job/([a-z0-9_-]+)/([a-z0-9_-]+)/([a-z0-9_.-]+)/latest")
SESSION_COOKIES = ("circus_user_session", "circus_session")
STREAM_INTERVAL = 3
WARM_INTERVAL = 20  # seconds between background refreshes of the shared board data
EFFECT_RUNS = 10       # publishing runs on the board
EFFECT_RUNS_MAX = 50   # publishing runs one /effects request may ask for
BOARDS = {}
BADGES = {}
CHARTS = {}
FORGES = {}


def number(value):
    return value if type(value) in {int, float} else None


def recent_effects(directory, limit=EFFECT_RUNS, repository=None):
    """The newest publishing runs, optionally of one repository (owner/repo)."""
    runs = all_effects(directory)
    if repository:
        runs = [run for run in runs if run["repository"] == repository]
    return runs[:limit]


def effect_repositories(runs):
    """Each repository with publishing runs: how many, and its newest run's time and effect states."""
    repositories = {}
    for run in runs:
        if not run["repository"]:
            continue
        entry = repositories.setdefault(run["repository"], {
            "repository": run["repository"], "runs": 0, "updated_at": run["updated_at"],
            "states": [effect["state"] for effect in run["effects"]],
        })
        entry["runs"] += 1
    return sorted(repositories.values(), key=lambda entry: entry["repository"].lower())


def all_effects(directory):
    snapshots = []
    if directory is None:
        return snapshots
    for path in Path(directory).glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", path.stem):
            continue
        try:
            if path.is_symlink() or path.stat().st_size > 65_536:
                continue
            record = json.loads(path.read_bytes())
            if record["commit"] != path.stem:
                continue
            effects = [
                {
                    "name": effect["name"][:120],
                    "state": effect["state"][:40],
                    "message": str(effect.get("message") or "")[:300],
                    "started_at": number(effect.get("started_at")),
                    "finished_at": number(effect.get("finished_at")),
                    "after": [str(name)[:120] for name in (effect.get("after") or [])][:16],
                    "log": effect.get("log") is True,
                }
                for effect in record["effects"][:32]
            ]
            snapshots.append({
                "commit": path.stem,
                "updated_at": int(record["updated_at"]),
                "repository": str(record.get("repository") or "")[:200],
                "branch": str(record.get("branch") or "")[:200],
                "dry_run": record.get("dry_run") is True,
                "effects": effects,
            })
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return sorted(snapshots, key=lambda record: record["updated_at"], reverse=True)


def effect_log(directory, commit, name):
    """The tail of one effect's redacted log, never followed through a symlink."""
    if directory is None:
        return None
    logs = Path(directory) / "logs"
    folder = logs / commit
    if logs.is_symlink() or folder.is_symlink():
        return None
    try:
        fd = os.open(folder / f"{name}.log", os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > EFFECT_LOG_TAIL:
            handle.seek(size - EFFECT_LOG_TAIL)
            handle.readline()
        return handle.read()


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, circus, worker_client, options, bump_client=None, **kwargs):
        self.circus = circus
        self.worker_client = worker_client
        self.bump_client = bump_client
        self.options = options
        self.board = BOARDS.get(id(circus)) or BOARDS.setdefault(id(circus), Board(circus))
        self.badges = BADGES.get(id(circus)) or BADGES.setdefault(id(circus), Badges(self.board))
        self.charts = CHARTS.get(id(circus)) or CHARTS.setdefault(id(circus), Charts(self.board))
        token = getattr(options, "github_token_file", None)
        self.forge = FORGES.get(token) or FORGES.setdefault(token, ForgeMeta(GitHub(token)))
        super().__init__(*args, **kwargs)

    def respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, data):
        self.respond(200, "application/json", json.dumps(data).encode())

    def badge(self, name, image):
        """A repository's latest result, public: the image, or a link to its evaluations."""
        try:
            project, result = self.badges.lookup(name)
        except (HTTPError, URLError, OSError, ValueError, KeyError):
            project, result = None, "unknown"  # a broken image in a README helps nobody
        if not image:
            self.redirect(f"/#repo/{project}" if project else "/")
            return
        body = badge_svg("circus", result)
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=60")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def evaluation_chart(self, evaluation_id, query):
        """A pull request evaluation's chart, public: GitHub's image proxy has no session."""
        params = parse_qs(query)
        theme = "dark" if params.get("theme") == ["dark"] else "light"
        try:
            body, finished = self.charts.chart(evaluation_id, theme, params.get("part", ["head"])[0],
                                               params.get("name", [None])[0])
        except KeyError:
            self.send_error(404)  # no such part, state or jobset
            return
        except HTTPError as error:
            status = error.code
            error.close()
            self.send_error(404 if status == 404 else 502)
            return
        except (URLError, OSError, ValueError):
            self.send_error(502)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Content-Length", str(len(body)))
        # The comment links a new ?v= whenever the counts change.
        self.send_header("Cache-Control", "public, max-age=" + ("86400" if finished else "60"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        try:
            if path in {"/api/v1/operator/queue", "/api/v1/operator/workers"}:
                self.autoscaler(path, parse_qs(url.query, keep_blank_values=True))
            elif path == "/api/v1/operator/native-worker":
                self.native_worker(parse_qs(url.query, keep_blank_values=True))
            elif (match := OUTPUT_ROUTE.fullmatch(path)) and match[1] in self.options.exact_output_project:
                self.output(match.groups(), parse_qs(url.query, keep_blank_values=True))
            elif self.options.adapter_only:
                self.send_error(404)
            elif path in ASSETS:
                file, content_type = ASSETS[path]
                body = (Path(__file__).parent / "static" / file).read_bytes()
                self.respond(200, content_type, body)
            elif path == "/board":
                self.json(self.board_data())
            elif path == "/board/boosts":
                # Bumped build IDs for the native capacity units: they may start
                # workers beyond their cap for these.
                self.json({"builds": BOOSTS.active()})
            elif path == "/board/me":
                bump = self.can_bump()
                self.json({"can_bump": bump, "can_force": bump and getattr(self.options, "force_database", None) is not None})
            elif path == "/board/stream":
                self.board_stream()
            elif path == "/board/older":
                query = parse_qs(url.query)
                project = query.get("project", [None])[0]
                if project is not None and not re.fullmatch(ID, project):
                    self.send_error(400)
                    return
                data = self.board.older(self.dashboard_cookie(), int(query.get("offset", ["0"])[0] or 0),
                                        int(query.get("limit", ["24"])[0] or 24), project)
                commits = {row["commit"] for row in data["evaluations"]}
                data["effects"] = {snapshot["commit"]: snapshot["effects"]
                                   for snapshot in all_effects(self.options.effects_directory) if snapshot["commit"] in commits}
                self.json(data)
            elif path == "/board/search":
                query = parse_qs(url.query).get("q", [""])[0]
                self.json(self.board.search(query, self.dashboard_cookie()))
            elif (match := BOARD_JOBS.fullmatch(path)):
                self.json(self.board.jobs(match[1], self.dashboard_cookie()))
            elif (match := LOG_SOURCE.fullmatch(path)):
                source = self.board.log_source(match[1], self.dashboard_cookie())
                if source is None:
                    self.send_error(404)
                else:
                    self.json(source)
            elif (match := BOARD_EVALUATION.fullmatch(path)):
                evaluations = self.board.evaluation_detail(match[1], self.dashboard_cookie())
                commit = evaluations[0]["commit"]
                effects = next((row["effects"] for row in all_effects(self.options.effects_directory)
                                if row["commit"] == commit), [])
                self.json({"evaluations": evaluations, "effects": {commit: effects}})
            elif (match := BUILD_LOG.fullmatch(path)):
                self.build_log(match[1])
            elif path in DASHBOARD_ROUTES or BUILD_ROUTE.fullmatch(path):
                self.proxy(path)
            elif PROJECT_ROUTE.fullmatch(path):
                self.json(self.circus.get(path, limit=50, cookie=self.dashboard_cookie()))
            elif (match := EFFECT_LOG.fullmatch(path)):
                if self.options.user_sessions:
                    self.circus.get("/builds", limit=1, cookie=self.dashboard_cookie())
                body = effect_log(self.options.effects_directory, *match.groups())
                if body is None:
                    self.send_error(404)
                else:
                    self.respond(200, "text/plain; charset=utf-8", body)
            elif path == "/effects":
                if self.options.user_sessions:
                    self.circus.get("/builds", limit=1, cookie=self.dashboard_cookie())
                query = parse_qs(url.query)
                limit = min(EFFECT_RUNS_MAX, max(1, int(query.get("limit", [str(EFFECT_RUNS)])[0] or EFFECT_RUNS)))
                self.json(recent_effects(self.options.effects_directory, limit, query.get("repository", [None])[0]))
            elif path == "/board/logo":
                self.logo(parse_qs(url.query).get("repo", [""])[0])
            elif path in {"/board/commit", "/board/pr", "/board/branch"}:
                self.forge_details(path, parse_qs(url.query))
            elif (match := BUILD_LINK.fullmatch(path)):
                self.redirect("/#build/" + match[1])
            elif (match := EVALUATION_LINK.fullmatch(path)):
                # The server never bumps or forces on a GET: /bump and /force open the
                # dashboard, whose script acts for a signed-in user allowed to (same-origin POST).
                suffix = {None: "", "bump": "/queued/bump", "force": "/queued/force"}.get(match[2], f"/{match[2]}")
                self.redirect("/#eval/" + match[1] + suffix)
            elif getattr(self.options, "public_badges", False) and (match := EVALUATION_CHART.fullmatch(path)):
                self.evaluation_chart(match[1], url.query)
            elif getattr(self.options, "public_badges", False) and (match := BADGE.fullmatch(path)):
                self.badge(*match.groups())
            elif (match := PROJECT_LINK.fullmatch(path)):
                self.redirect("/#project/" + match[1])
            elif path in {"/dash", "/simple"}:
                self.redirect("/")
            else:
                self.send_error(404)
        except HTTPError as error:
            status = error.code if error.code in {401, 403, 404} else 502
            error.close()
            self.send_error(status)
        except (URLError, OSError, ValueError, KeyError):
            self.send_error(502, "Circus data is unavailable")

    def can_bump(self):
        if self.bump_client is None:
            return False
        try:
            return may_bump(self.circus, self.dashboard_cookie())
        except HTTPError as error:
            error.close()
            if error.code in {401, 403}:
                return False
            raise

    def do_POST(self):
        path = urlsplit(self.path).path
        if (force := FORCE_ROUTE.fullmatch(path)) and not self.options.adapter_only:
            self.force(force[1])
            return
        match = BUMP_ROUTE.fullmatch(path)
        if match is None or self.options.adapter_only:
            self.send_error(404)
            return
        # A custom header cannot be sent cross-site without a CORS preflight,
        # which this server never grants.
        if self.headers.get("X-Circus-Extras") != "bump" or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            self.send_error(403)
            return
        try:
            if not self.can_bump():
                self.send_error(403, "Your Circus account may not bump builds")
                return
            move = build_to_front if match[1] == "builds" else evaluation_to_front
            bumped = move(self.circus, self.bump_client, self.dashboard_cookie(), match[2], BOOSTS)
            self.json({"bumped": bumped})
        except HTTPError as error:
            status = error.code if error.code in {401, 403, 404} else 502
            error.close()
            self.send_error(status)
        except (URLError, OSError, ValueError, KeyError):
            self.send_error(502, "Circus is unavailable")

    def force(self, evaluation):
        """Let one pull request commit onto the ARM and KVM runners ("Approve and build")."""
        if getattr(self.options, "force_database", None) is None:
            self.send_error(404)
            return
        if self.headers.get("X-Circus-Extras") != "force" or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            self.send_error(403)
            return
        try:
            if not self.can_bump():
                self.send_error(403, "Your Circus account may not force builds")
                return
            result = subprocess.run(
                [self.options.psql, "-X", "--no-password", "--quiet", "--tuples-only", "--no-align",
                 "--set", "ON_ERROR_STOP=1", "--dbname", self.options.force_database,
                 "--set", f"evaluation={evaluation}"],
                input="SELECT circus_extras_scheduler.force_pull_request(:'evaluation');",
                text=True, capture_output=True, check=True, timeout=15,
            )
            forced = int(result.stdout.strip() or 0)
            self.log_message("forced evaluation %s: %d queued builds released", evaluation, forced)
            self.json({"forced": forced})
        except HTTPError as error:
            status = error.code if error.code in {401, 403, 404} else 502
            error.close()
            self.send_error(status)
        except (URLError, OSError, ValueError, subprocess.SubprocessError):
            self.send_error(502, "Could not reach the worker policy")

    def board_data(self, history=True):
        data = self.board.snapshot(self.dashboard_cookie(), history=history)
        everything = all_effects(self.options.effects_directory)
        runs = everything[:EFFECT_RUNS]
        data["effects"] = {snapshot["commit"]: snapshot["effects"] for snapshot in runs}
        data["effect_runs"] = runs
        data["effect_repos"] = effect_repositories(everything)
        data["logos"] = dict(LOGO_VERSIONS)
        return data

    def known_repositories(self):
        return known_repositories(self.board, self.options.effects_directory)

    def logo(self, slug):
        """A repository's logo from GitHub, for repositories on this dashboard only."""
        if not SLUG.fullmatch(slug):
            self.send_error(400)
            return
        if self.options.user_sessions:
            self.circus.get("/builds", limit=1, cookie=self.dashboard_cookie())
        known = self.known_repositories()
        if not known:
            # Just started: the repository list is not loaded yet. Not an answer to cache.
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", "10")
            self.end_headers()
            return
        found = self.forge.logo(slug) if slug.lower() in known else None
        if found is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "private, max-age=600")
            self.end_headers()
            return
        content_type, body = found
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=21600")
        self.send_header("X-Content-Type-Options", "nosniff")
        # An SVG from a repository must never run as a page of this origin.
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
        self.end_headers()
        self.wfile.write(body)

    def forge_details(self, path, query):
        """A commit's, branch's or pull request's details from GitHub, for repositories on this dashboard only."""
        slug = query.get("repo", [""])[0]
        if not SLUG.fullmatch(slug):
            self.send_error(400)
            return
        if self.options.user_sessions:
            self.circus.get("/builds", limit=1, cookie=self.dashboard_cookie())
        if slug.lower() not in self.known_repositories():
            self.send_error(404)
            return
        if path == "/board/commit":
            sha = query.get("sha", [""])[0]
            if not SHA.fullmatch(sha):
                self.send_error(400)
                return
            details = self.forge.commit(slug, sha)
        elif path == "/board/branch":
            name = query.get("name", [""])[0]
            if not BRANCH.fullmatch(name):
                self.send_error(400)
                return
            details = self.forge.branch(slug, name)
        else:
            number = query.get("number", [""])[0]
            if not number.isdigit() or len(number) > 9:
                self.send_error(400)
                return
            details = self.forge.pull(slug, int(number))
        if details is None:
            self.send_error(404)
        else:
            self.json(details)

    def board_stream(self):
        """Push a board snapshot whenever it changes, with keep-alive comments."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last = None
        first = True
        while True:
            try:
                # The first frame skips the slow repository history so the page fills at once;
                # the full board follows straight after.
                message = "data: " + json.dumps(self.board_data(history=not first), separators=(",", ":")) + "\n\n"
            except HTTPError as error:
                status = error.code
                error.close()
                message = f"event: failure\ndata: {status}\n\n"
                if status in {401, 403}:
                    self.write_event(message)
                    return
                self.log_error("board stream: Circus answered %s for %s", status, urlsplit(error.url).path)
            except (URLError, OSError, ValueError, KeyError) as error:
                message = "event: failure\ndata: 502\n\n"
                self.log_error("board stream: %s", repr(error)[:300])
            if not self.write_event(": keep-alive\n\n" if message == last else message):
                return
            last = message
            if first:
                first = False
                continue
            sleep(STREAM_INTERVAL)

    def write_event(self, message):
        try:
            self.wfile.write(message.encode())
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return False

    def build_log(self, build_id):
        """The build's log as text, also while it runs or when it came from the cache.

        Circus serves /log only for finished builds with a log file. A running
        build's log is read from its live stream until it pauses; a build whose
        output was substituted redirects to the log of the build that produced it.
        """
        cookie = self.dashboard_cookie()
        try:
            with self.circus.open(f"/builds/{build_id}/log", cookie=cookie) as response:
                self.respond(200, "text/plain; charset=utf-8", response.read())
                return
        except HTTPError as error:
            error.close()
            if error.code != 404:
                raise
        build = self.circus.get(f"/builds/{build_id}", cookie=cookie)
        if build.get("status") == "running":
            self.respond(200, "text/plain; charset=utf-8", self.live_log(build_id, cookie))
            return
        # A reused output points at the log of the build that produced it, which Circus
        # stops serving once that build is pruned; the file itself is still there.
        reused = reused_log(build, getattr(self.options, "circus_logs_dir", None))
        if reused is not None:
            header = b"# log of the earlier build of this derivation: Circus reused its output\n"
            self.respond(200, "text/plain; charset=utf-8", header + reused)
            return
        source = self.board.log_source(build_id, cookie)
        if source and source["id"] != build_id:
            self.redirect(f"/builds/{source['id']}/log")
            return
        # The output came from another machine: niks3 keeps its build log in the binary cache.
        caches = [*(getattr(self.options, "nix_cache_url", None) or []), "https://cache.nixos.org"]
        found = cache_log(build.get("drv_path"), caches)
        if found:
            cache, text = found
            where = "the private binary cache" if cache != "https://cache.nixos.org" else "cache.nixos.org"
            header = f"# build log from {where}: the build ran on another machine\n".encode()
            self.respond(200, "text/plain; charset=utf-8", header + text)
        else:
            self.respond(404, "text/plain; charset=utf-8", b"No log was recorded for this build.\n")

    def live_log(self, build_id, cookie):
        lines = [b"# live log so far (the build is still running; reload for more)\n"]
        size = 0
        event = None
        try:
            with self.circus.open(f"/builds/{build_id}/log/stream", cookie=cookie, timeout=LIVE_LOG_IDLE) as stream:
                for raw in stream:
                    line = raw.rstrip(b"\r\n")
                    if line.startswith(b"event:"):
                        event = line[6:].strip()
                    elif line.startswith(b"data:") and event != b"done":
                        data = line[5:]
                        lines.append((data[1:] if data.startswith(b" ") else data) + b"\n")
                        size += len(data)
                    elif not line:
                        if event == b"done":
                            break
                        event = None
                    if size > LIVE_LOG_LIMIT:
                        lines.append(b"# ... truncated\n")
                        break
        except (TimeoutError, OSError):
            pass  # the stream went quiet: return what we have
        return b"".join(lines)

    def proxy(self, path):
        with self.circus.open(path, cookie=self.dashboard_cookie()) as response:
            if path.endswith("/log/stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                try:
                    for line in response:
                        self.wfile.write(line)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
            else:
                content_type = "text/plain; charset=utf-8" if path.endswith("/log") else "application/json"
                self.respond(200, content_type, response.read())

    def output(self, names, query):
        commits = query.get("commit", [])
        if len(commits) != 1 or not re.fullmatch(r"[0-9a-f]{40}", commits[0]):
            self.send_error(400)
            return
        path = exact_output(self.circus, *names, commits[0])
        if path is None:
            self.send_error(404)
        else:
            self.json(path)

    def dashboard_cookie(self):
        if not self.options.user_sessions:
            return None
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        return "; ".join(cookies[name].OutputString() for name in SESSION_COOKIES if name in cookies)

    def autoscaler(self, path, query):
        if self.options.autoscaler_key_file is None:
            self.send_error(404)
            return
        key = Path(self.options.autoscaler_key_file).read_text().strip()
        supplied = self.headers.get("Authorization", "")
        if not key or not compare_digest(supplied.encode(), f"Bearer {key}".encode()):
            self.send_error(401)
            return
        if path.endswith("/workers"):
            self.json(assigned_workers(self.circus, self.worker_client))
        elif self.options.stock_arm_state_file is not None and "features" not in query:
            state = json.loads(self.options.stock_arm_state_file.read_bytes())
            age = datetime.now(timezone.utc).timestamp() - state["updated_at"]
            if not 0 <= age <= 90 or type(state["inflight"]) is not int or state["inflight"] < 0:
                raise ValueError("Stale or invalid native ARM launch state")
            self.json(arm_overflow_queue(
                self.circus, self.worker_client, state["inflight"],
                self.options.scan_limit, self.options.ready_target,
            ))
        elif self.options.qemu_overflow and "features" not in query:
            self.json(self.circus.get("/operator/queue"))
        else:
            features = [feature for feature in query.get("features", [""])[0].split(",") if feature]
            if self.options.stock_arm_state_file is not None and self.options.system == "x86_64-linux":
                features.extend(("circus-extras-native-kvm", "circus-extras-block-native-kvm"))
            self.json(
                ready_queue(
                    self.circus,
                    self.options.system,
                    features,
                    self.options.scan_limit,
                    self.options.ready_target,
                )
            )

    def native_worker(self, query):
        key_file = self.options.native_worker_key_file
        if key_file is None:
            self.send_error(404)
            return
        key = key_file.read_text().strip()
        supplied = self.headers.get("Authorization", "")
        if not key or not compare_digest(supplied.encode(), f"Bearer {key}".encode()):
            self.send_error(401)
            return
        names = query.get("name", [])
        if len(names) != 1 or worker_pool(names[0]) is None:
            self.send_error(400)
            return
        rows = [row for row in assigned_workers(self.circus, self.worker_client)
                if row["name"] == names[0] and row["status_text"] != "offline"]
        if len(rows) == 1:
            self.json({"current_jobs": rows[0]["current_jobs"]})
        else:
            self.send_error(404)


def known_repositories(board, effects_directory):
    """GitHub repositories (owner/repo) that Circus builds or that have publishing runs."""
    with board.lock:
        urls = [row.get("repo_url") for row in board.jobsets.values()]
    slugs = {github_slug(url) for url in urls}
    slugs.update(run["repository"] for run in all_effects(effects_directory))
    return {slug.lower() for slug in slugs if slug}


def warm_logos(board, forge, effects_directory):
    """Load every known repository's logo in the background, so pages do not wait for GitHub."""
    done = {}   # slug -> when its logo was last loaded
    while True:
        # The repository list fills in with the board; repositories that appear later
        # are picked up on the next round. Every logo is refreshed twice a day.
        try:
            slugs = known_repositories(board, effects_directory)
        except (OSError, ValueError):
            slugs = set()
        now = monotonic()
        due = sorted(slug for slug in slugs if now - done.get(slug, -1e9) > 12 * 3600)
        failed = 0
        for slug in due:
            try:
                forge.logo(slug)
            except Exception as error:   # noqa: BLE001 - a thread must not die of one repository
                failed += 1
                print(f"logo warm-up: {slug}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
                continue
            done[slug] = now
        if due:
            print(f"logo warm-up: {len(due) - failed} of {len(due)} repositories loaded", file=sys.stderr, flush=True)
        # Cheap when nothing is due: the jobset list can arrive after the effects' repositories.
        sleep(30)


def keep_warm(board):
    """Keep the overview, jobsets and repository history fresh with the service key.

    A page load then finds them ready instead of waiting for Circus to
    compute them cold, which takes seconds.
    """
    while True:
        try:
            board.snapshot(None, history=True)
        except (HTTPError, URLError, OSError, ValueError, KeyError):
            pass
        sleep(WARM_INTERVAL)


def main():
    parser = ArgumentParser(description="Read-only Circus dashboard and demand adapter")
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--api-key-file")
    parser.add_argument("--worker-key-file", help="Admin key for the internal worker inventory only")
    parser.add_argument("--exact-output-project", action="append", default=[], help="Allow internal exact-commit output lookup for the named project")
    parser.add_argument("--autoscaler-key-file", help="Enable the local rworker integration")
    parser.add_argument("--system", default="x86_64-linux")
    parser.add_argument("--scan-limit", default=100, type=int)
    parser.add_argument("--ready-target", default=9, type=int)
    parser.add_argument("--qemu-overflow", action="store_true", help="Use the scheduler's QEMU overflow report")
    parser.add_argument("--stock-arm-state-file", type=Path, help="Use stock ARM scheduling with the native dispatch receipts")
    parser.add_argument("--native-worker-key-file", type=Path, help="Enable authenticated native worker status")
    parser.add_argument("--effects-directory", help="Directory with public publishing-effect summaries")
    parser.add_argument("--user-sessions", action="store_true", help="Use Circus browser sessions for the dashboard")
    parser.add_argument("--bump-key-file", help="Circus key with the bump-to-front role; lets permitted users bump builds")
    parser.add_argument("--force-database",
                        help="Local database with the worker policy: lets users who may bump force a pull request's held builds")
    parser.add_argument("--psql", default="psql", help="psql for --force-database")
    parser.add_argument("--public-badges", action="store_true",
                        help="Serve /badge/<repository>.svg to anyone, read with the API key")
    parser.add_argument("--github-token-file", type=Path,
                        help="GitHub token for commit and pull request details in hover cards (else anonymous)")
    parser.add_argument("--logo-cache-dir", type=Path,
                        help="Directory that keeps repository logos across restarts")
    parser.add_argument("--circus-logs-dir", type=Path,
                        help="Circus's build log directory, read for builds whose log Circus no longer serves")
    parser.add_argument("--nix-cache-url", action="append",
                        help="Binary cache (HTTP) to look up build logs in when Circus has none; repeatable")
    parser.add_argument("--adapter-only", action="store_true", help="Serve only the private autoscaler routes")
    parser.add_argument("--port", default=8900, type=int)
    options = parser.parse_args()
    board_module.LOGS_DIR = options.circus_logs_dir
    if options.autoscaler_key_file and not options.worker_key_file:
        parser.error("--autoscaler-key-file requires --worker-key-file")
    if options.adapter_only and not options.autoscaler_key_file:
        parser.error("--adapter-only requires --autoscaler-key-file")
    if options.scan_limit < 1 or options.ready_target < 1:
        parser.error("scan limits must be positive")
    if options.stock_arm_state_file and (options.qemu_overflow or not options.autoscaler_key_file):
        parser.error("--stock-arm-state-file requires the autoscaler and replaces --qemu-overflow")
    if options.bump_key_file and not options.user_sessions:
        parser.error("--bump-key-file requires --user-sessions to tell who may bump")
    if options.force_database and not options.bump_key_file:
        parser.error("--force-database requires --bump-key-file: only users who may bump may force")
    if options.native_worker_key_file and not options.autoscaler_key_file:
        parser.error("--native-worker-key-file requires the autoscaler worker inventory")
    # The dashboard answers at once while Circus restarts; its next refresh tries again.
    circus = Circus(options.circus_url, options.api_key_file, retry_delays=())
    worker_client = Circus(options.circus_url, options.worker_key_file, retry_delays=())
    bump_client = Circus(options.circus_url, options.bump_key_file, retry_delays=()) if options.bump_key_file else None
    if options.api_key_file and not options.adapter_only:
        board = BOARDS.setdefault(id(circus), Board(circus))
        Thread(target=keep_warm, args=(board,), daemon=True).start()
        token = options.github_token_file
        forge = FORGES.setdefault(token, ForgeMeta(GitHub(token), options.logo_cache_dir))
        Thread(target=warm_logos, args=(board, forge, options.effects_directory), daemon=True).start()
    handler = partial(Handler, circus=circus, worker_client=worker_client, options=options, bump_client=bump_client)
    with ThreadingHTTPServer(("127.0.0.1", options.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
