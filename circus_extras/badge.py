"""Public README badges: the latest result of each repository, as an SVG."""

from base64 import b64encode
from html import escape
from pathlib import Path
from threading import Lock
from time import monotonic


TTL = 60  # seconds a computed set of results is reused
LOGO = "data:image/svg+xml;base64," + b64encode((Path(__file__).parent / "static" / "favicon.svg").read_bytes()).decode()
STYLE = {
    "passing": "#2ea043",
    "failing": "#cf222e",
    "running": "#2f81f7",
    "unknown": "#6e7781",
}


def text_width(text):
    """Rough width of 11px Verdana, the badge font, in pixels."""
    narrow, wide = set("fijlrt.,:;!|' "), set("mwMW")
    return sum(4 if char in narrow else 10 if char in wide else 7 for char in text)


def svg(label, message):
    """A flat badge in the style of shields.io."""
    color = STYLE.get(message, STYLE["unknown"])
    # The dashboard's logo sits before the label, like a shields.io logo.
    left, right = text_width(label) + 12 + 17, text_width(message) + 12
    width = left + right
    label, message = escape(label), escape(message)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="20" role="img" aria-label="{label}: {message}">
<title>{label}: {message}</title>
<linearGradient id="s" x2="0" y2="100%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/><stop offset="1" stop-opacity=".1"/></linearGradient>
<clipPath id="r"><rect width="{width}" height="20" rx="3" fill="#fff"/></clipPath>
<g clip-path="url(#r)"><rect width="{left}" height="20" fill="#555"/><rect x="{left}" width="{right}" height="20" fill="{color}"/><rect width="{width}" height="20" fill="url(#s)"/></g>
<image x="5" y="3" width="14" height="14" href="{LOGO}"/>
<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">
<text x="{(left + 17) / 2}" y="15" fill="#010101" fill-opacity=".3">{label}</text><text x="{(left + 17) / 2}" y="14">{label}</text>
<text x="{left + right / 2}" y="15" fill="#010101" fill-opacity=".3">{message}</text><text x="{left + right / 2}" y="14">{message}</text>
</g></svg>
""".encode()


def result(runs):
    """passing or failing for the last finished push, running while the first one runs."""
    finished = [run for run in runs if run["result"] in {"ok", "fail"}]
    if finished:
        return "passing" if finished[-1]["result"] == "ok" else "failing"
    return "running" if any(run["result"] == "run" for run in runs) else "unknown"


class Badges:
    """Repository results read with the service's own key, never a visitor's session."""

    def __init__(self, board):
        self.board = board
        self.lock = Lock()
        self.repos = {}
        self.at = None

    def lookup(self, name):
        """(project id, result) of a repository by name, or (None, "unknown")."""
        with self.lock:
            if self.at is None or monotonic() - self.at >= TTL:
                overview = self.board.overview(None)
                projects = [{"id": row["id"], "name": row["name"]} for row in overview["projects"]]
                jobsets = self.board.jobset_map(projects, None)
                history = self.board.repo_history(projects, jobsets, None)
                self.repos = {repo["name"]: (repo["id"], result(repo["runs"])) for repo in history}
                self.at = monotonic()
            return self.repos.get(name, (None, "unknown"))
