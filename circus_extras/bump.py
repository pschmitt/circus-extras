"""Move queued builds, and the queued builds they wait for, to the front of the queue."""

from threading import Lock
from time import time
from urllib.error import HTTPError
from urllib.request import Request


STEP = 10           # priority that one Circus bump adds
SCAN = 2000         # newest pending builds searched for the highest priority
MAX_BUILDS = 500    # queued builds one request may bump, dependencies included
BUMPERS = {"admin", "bump-to-front"}
BOOST_SECONDS = 20 * 60  # how long a bump may start workers beyond the usual cap


class Boosts:
    """Builds bumped from the dashboard. The native capacity units read them and
    start workers beyond their cap, so a bumped build starts now instead of
    after a running build finishes."""

    def __init__(self, seconds=BOOST_SECONDS):
        self.seconds = seconds
        self.lock = Lock()
        self.until = {}

    def add(self, build_ids, now=None):
        expires = (time() if now is None else now) + self.seconds
        with self.lock:
            for build_id in build_ids:
                self.until[build_id] = expires

    def active(self, now=None):
        now = time() if now is None else now
        with self.lock:
            self.until = {key: value for key, value in self.until.items() if value > now}
            return sorted(self.until)


BOOSTS = Boosts()


def may_bump(circus, cookie):
    """Whether the Circus user behind the browser session may bump builds."""
    if not cookie:
        return False
    return circus.get("/me", cookie=cookie).get("role") in BUMPERS


def pending(circus, cookie, limit, **params):
    offset = 0
    while offset < limit:
        page = circus.get("/builds", cookie=cookie, status="pending", offset=offset, limit=100, **params)
        yield from page["items"]
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return


def with_dependencies(circus, cookie, builds):
    """The queued builds plus every queued build they depend on, transitively."""
    queue = list(builds)
    found = {}
    while queue and len(found) < MAX_BUILDS:
        build = queue.pop()
        if build["id"] in found or build["status"] != "pending":
            continue
        found[build["id"]] = build
        queue.extend(circus.get(f"/builds/{build['id']}/dependencies", cookie=cookie))
    return list(found.values())


def to_front(circus, writer, cookie, builds, boosts=None):
    """Raise every queued build above the highest priority in the queue."""
    targets = with_dependencies(circus, cookie, builds)
    if not targets:
        return 0
    if boosts is not None:
        # Builds already at the front count too: the user asked for them now.
        boosts.add(build["id"] for build in targets if not build["is_aggregate"])
    chosen = {build["id"] for build in targets}
    top = max((build["priority"] for build in pending(circus, cookie, SCAN) if build["id"] not in chosen),
              default=0)
    token = writer.key_file.read_text().strip()
    if not token:
        raise ValueError("Missing bump API key")
    bumped = 0
    for build in targets:
        # Aggregates never reach a worker; their constituents are in targets.
        rounds = 0 if build["is_aggregate"] else max(0, -(-(top + 1 - build["priority"]) // STEP))
        try:
            for _ in range(rounds):
                request = Request(
                    f"{writer.url}/builds/{build['id']}/bump",
                    headers={"Authorization": f"Bearer {token}"},
                    method="POST",
                )
                with writer.opener.open(request, timeout=10):
                    pass
        except HTTPError as error:
            # Circus refuses builds that left the queue in the meantime.
            error.close()
            if error.code not in {400, 404, 409, 422}:
                raise
            continue
        bumped += bool(rounds)
    return bumped


def build_to_front(circus, writer, cookie, build_id, boosts=None):
    return to_front(circus, writer, cookie, [circus.get(f"/builds/{build_id}", cookie=cookie)], boosts)


def evaluation_to_front(circus, writer, cookie, evaluation_id, boosts=None):
    builds = list(pending(circus, cookie, MAX_BUILDS, evaluation_id=evaluation_id))
    return to_front(circus, writer, cookie, builds, boosts)
