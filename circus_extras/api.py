"""Read-only client for the Circus API."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Circus:
    def __init__(self, url, key_file=None):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Expected the base HTTP(S) URL of Circus")
        self.url = url.rstrip("/") + "/api/v1"
        self.key_file = Path(key_file) if key_file else None
        self.opener = build_opener(NoRedirects())

    def open(self, path, *, cookie=None, **params):
        url = self.url + path
        if params:
            url += "?" + urlencode(params)
        headers = {}
        if cookie is not None:
            headers["Cookie"] = cookie
        elif self.key_file is not None:
            headers["Authorization"] = "Bearer " + self.key_file.read_text().strip()
        return self.opener.open(Request(url, headers=headers), timeout=15)

    def get(self, path, *, cookie=None, **params):
        with self.open(path, cookie=cookie, **params) as response:
            return json.load(response)

    def builds(self, status, *, system=None, limit=100, complete=False):
        params = {"status": status, "limit": min(limit, 100)}
        if system:
            params["system"] = system
        offset = 0
        while offset < limit:
            result = self.get("/builds", offset=offset, **params)
            items = result["items"]
            yield from items[: limit - offset]
            offset += len(items)
            if complete and result["total"] > offset and (offset >= limit or not items):
                raise ValueError("Unable to verify a complete assignment inventory")
            if not items or offset >= result["total"]:
                return


def ready_queue(circus, system, features, scan_limit, target):
    """Count enough ready, unique derivations to make a scale-up decision."""
    allowed = set(features)
    running = {
        build["drv_path"]
        for build in circus.builds("running", system=system, limit=10_000, complete=True)
    }
    candidates = {}
    for build in circus.builds("pending", system=system, limit=scan_limit):
        required = build.get("effective_features")
        if required is None:
            required = build["required_features"]
        drv = build["drv_path"]
        if not build["is_aggregate"] and drv not in running and allowed.issuperset(required):
            candidates.setdefault(drv, build["id"])

    def is_ready(build_id):
        dependencies = circus.get(f"/builds/{build_id}/dependencies")
        return all(dependency["status"] == "succeeded" for dependency in dependencies)

    ready = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(candidates.values())
        for offset in range(0, len(ids), 8):
            ready += sum(pool.map(is_ready, ids[offset : offset + 8]))
            if ready >= target:
                break
    return [{"system": system, "count": ready}]


def assigned_workers(circus, worker_client):
    """Use the complete session list and count active assignments by machine."""
    sessions = worker_client.get("/admin/builders/sessions")
    counts = Counter(
        build["agent_machine_id"]
        for build in circus.builds("running", limit=10_000, complete=True)
        if build.get("agent_machine_id")
    )
    known = {session["machine_id"] for session in sessions}
    if counts.keys() - known:
        raise ValueError("Running assignments refer to unknown worker sessions")

    rows = []
    for session in sessions:
        jobs = max(session["current_jobs"], counts[session["machine_id"]])
        status = "offline"
        if jobs:
            status = "busy"
        elif session["connected"]:
            status = "idle"
        rows.append({"name": session["name"], "current_jobs": jobs, "status_text": status})
    return rows
