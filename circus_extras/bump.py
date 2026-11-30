"""Move queued builds, and the queued builds they wait for, to the front of the queue."""

from urllib.error import HTTPError
from urllib.request import Request


STEP = 10           # priority that one Circus bump adds
SCAN = 2000         # newest pending builds searched for the highest priority
MAX_BUILDS = 500    # queued builds one request may bump, dependencies included
BUMPERS = {"admin", "bump-to-front"}


def may_bump(circus, cookie):
    """Whether the Circus user behind the browser session may bump builds."""
    if not cookie:
        return False
    return circus.get("/users/me", cookie=cookie).get("role") in BUMPERS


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


def to_front(circus, writer, cookie, builds):
    """Raise every queued build above the highest priority in the queue."""
    targets = with_dependencies(circus, cookie, builds)
    if not targets:
        return 0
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


def build_to_front(circus, writer, cookie, build_id):
    return to_front(circus, writer, cookie, [circus.get(f"/builds/{build_id}", cookie=cookie)])


def evaluation_to_front(circus, writer, cookie, evaluation_id):
    return to_front(circus, writer, cookie, list(pending(circus, cookie, MAX_BUILDS, evaluation_id=evaluation_id)))
