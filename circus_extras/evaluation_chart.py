"""A pull request's builds as an SVG chart, for its status comment.

GitHub strips inline SVG from comments and only shows remote images, through
its camo proxy, which fetches them without a session. So the chart is public:
anyone with the evaluation's (random, unguessable) id can see its counts and
jobset names, which is what the comment itself shows anyway.
"""

from collections import Counter
from hashlib import sha256
from html import escape
from threading import Lock
from time import monotonic

from .api import held

FAILED_BUILDS = {
    "failed", "dependency_failed", "failed_with_output", "timeout", "cached_failure",
    "log_limit_exceeded", "nar_size_limit_exceeded", "non_deterministic", "oom_killed",
}
ACTIVE = {"pending", "running"}
# Bar segments in order: key, label, colour.
PARTS = (
    ("ok", "succeeded", "#2da44e"),
    ("fail", "failed", "#cf222e"),
    ("run", "running", "#2f81f7"),
    ("queued", "queued", "#8c959f"),
    ("held", "held", "#d4a72c"),
)
WIDTH = 720
NAME_WIDTH = 150
COUNT_WIDTH = 70
SLOT = 140
# Text colours of GitHub's light and dark themes. Inside an <img> the SVG's
# own prefers-color-scheme follows the OS, not GitHub's theme, so the comment
# picks a variant with <picture>, which GitHub matches to its theme.
THEMES = {
    "light": {"text": "#1f2328", "dim": "#59636e"},
    "dark": {"text": "#e6edf3", "dim": "#9198a1"},
}
CACHE_TTL = 20
CACHE_SIZE = 256


def tally(builds):
    """Counts of the bar's segments, plus done and total."""
    counts = Counter()
    for build in builds:
        status = build["status"]
        if status == "succeeded":
            counts["ok"] += 1
        elif status in FAILED_BUILDS:
            counts["fail"] += 1
        elif status == "running":
            counts["run"] += 1
        elif status == "pending":
            counts["held" if held(build) else "queued"] += 1
    counts["total"] = len(builds)
    counts["done"] = len(builds) - sum(build["status"] in ACTIVE for build in builds)
    return {key: counts[key] for key in ("ok", "fail", "run", "queued", "held", "done", "total")}


def version(totals, jobsets):
    """A short digest of what the chart shows: a new one makes camo fetch it again."""
    text = repr((totals, sorted((name, sorted(counts.items())) for name, counts in jobsets)))
    return sha256(text.encode()).hexdigest()[:12]


def alt_text(totals):
    words = [f"{totals['done']} of {totals['total']} jobs done"]
    words += [f"{totals[key]} {label}" for key, label, _ in PARTS[1:] if totals[key]]
    return ", ".join(words)


def bar(counts, x, y, width, height):
    """Rounded track with one rect per non-empty segment, each at least 3px wide."""
    shown = [(key, counts[key], colour) for key, _, colour in PARTS if counts[key]]
    whole = sum(count for _, count, _ in shown)
    radius = height / 2
    out = [f'<rect class="track" x="{x}" y="{y}" width="{width}" height="{height}" rx="{radius}"/>']
    if not whole:
        return out
    widths = [max(3.0, width * count / whole) for _, count, _ in shown]
    scale = width / sum(widths)
    clip = f"c{x}-{y}"
    out.append(f'<clipPath id="{clip}"><rect x="{x}" y="{y}" width="{width}" height="{height}" rx="{radius}"/></clipPath>')
    out.append(f'<g clip-path="url(#{clip})">')
    left = x
    for (key, count, colour), segment in zip(shown, widths):
        segment *= scale
        fill = "url(#hatch)" if key == "held" else colour
        out.append(f'<rect class="{key}" x="{left:.2f}" y="{y}" width="{segment + 0.5:.2f}" height="{height}" fill="{fill}"/>')
        left += segment
    out.append("</g>")
    return out


def svg(totals, jobsets=(), theme="light"):
    """The chart: a headline, the whole bar, a legend and one small bar per jobset."""
    jobsets = sorted(jobsets) if len(jobsets) > 1 else []
    if totals["fail"]:
        state, colour = "failing", "#cf222e"
    elif totals["done"] < totals["total"]:
        state, colour = ("held" if totals["held"] and not totals["run"] else "running"), "#2f81f7"
        if state == "held":
            colour = "#bf8700"
    elif totals["total"]:
        state, colour = "passed", "#2da44e"
    else:
        state, colour = "no jobs", "#8c959f"
    legend = [(key, label, hue) for key, label, hue in PARTS if totals[key] or key == "ok"]
    height = 82 + 26 * len(jobsets) + (10 if jobsets else 0)
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" viewBox="0 0 {WIDTH} {height}"'
        f' role="img" aria-label="{escape(alt_text(totals))}">',
        f"<title>{escape(alt_text(totals))}</title>",
        "<style>"
        "text{font:13px -apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif;"
        f"fill:{THEMES[theme]['text']}}}"
        f".dim{{fill:{THEMES[theme]['dim']}}}"
        ".big{font-size:15px;font-weight:600}.num{font-weight:600;font-variant-numeric:tabular-nums}"
        ".track{fill:#8c959f;fill-opacity:.18}"
        ".run{animation:pulse 1.6s ease-in-out infinite}"
        "@keyframes pulse{50%{opacity:.5}}"
        "@media (prefers-reduced-motion:reduce){.run{animation:none}}"
        "</style>",
        '<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="6" height="6" fill="#d4a72c"/><rect width="3" height="6" fill="#eac54f"/></pattern></defs>',
        f'<text class="big" x="0" y="18">{totals["done"]} <tspan class="dim">of</tspan> {totals["total"]}'
        f' <tspan class="dim">jobs done</tspan></text>',
        f'<text class="big" x="{WIDTH}" y="18" text-anchor="end" style="fill:{colour}">{state}</text>',
        *bar(totals, 0, 30, WIDTH, 14),
    ]
    for index, (key, label, hue) in enumerate(legend):
        x = index * SLOT
        dot = "url(#hatch)" if key == "held" else hue
        out.append(f'<circle cx="{x + 5}" cy="67" r="5" fill="{dot}"/>')
        out.append(f'<text x="{x + 16}" y="72"><tspan class="num">{totals[key]}</tspan> <tspan class="dim">{label}</tspan></text>')
    y = 96
    for name, counts in jobsets:
        short = name if len(name) <= 20 else name[:19] + "…"
        out.append(f'<text x="0" y="{y + 10}">{escape(short)}</text>')
        out += bar(counts, NAME_WIDTH, y, WIDTH - NAME_WIDTH - COUNT_WIDTH, 10)
        out.append(
            f'<text class="dim num" x="{WIDTH}" y="{y + 10}" text-anchor="end">{counts["done"]}/{counts["total"]}</text>'
        )
        y += 26
    out.append("</svg>")
    return "\n".join(out).encode()


class Charts:
    """Charts of pull request evaluations, read with the service's own key.

    camo fetches each new version once, but a busy comment can be opened by
    many people at the same time, so results are kept for a few seconds.
    """

    def __init__(self, board):
        self.board = board
        self.lock = Lock()
        self.cache = {}

    def chart(self, evaluation_id, theme="light"):
        """(SVG, finished) of the evaluation and its sibling jobsets, as in the comment."""
        key = (evaluation_id, theme)
        with self.lock:
            cached = self.cache.get(key)
        if cached and monotonic() - cached[0] < CACHE_TTL:
            return cached[1]
        from .pr_comments import merge_evaluations  # pr_comments imports this module

        rows = self.board.pull_request_evaluations(evaluation_id)
        builds = {row["id"]: self.board.raw_builds(row["id"]) for row, _ in rows}
        _, merged = merge_evaluations([row for row, _ in rows], builds)
        totals = tally(merged)
        named = [(name, tally(builds[row["id"]])) for row, name in rows]
        result = svg(totals, named, theme), totals["done"] == totals["total"]
        with self.lock:
            if len(self.cache) >= CACHE_SIZE:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (monotonic(), result)
        return result
