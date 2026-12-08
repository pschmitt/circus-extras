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
# Narrow enough that a phone shows it near its own size, so the text stays
# readable; GitHub scales wider images down to the comment's width.
WIDTH = 400
# Bump when the drawing changes: it is part of the image URLs, so GitHub's
# image proxy, which caches by URL, fetches the new drawing.
LAYOUT = 3
NAME_WIDTH = 112
COUNT_WIDTH = 60
# Text colours of GitHub's light and dark themes. Inside an <img> the SVG's
# own prefers-color-scheme follows the OS, not GitHub's theme, so the comment
# picks a variant with <picture>, which GitHub matches to its theme.
THEMES = {
    "light": {"text": "#1f2328", "dim": "#59636e", "edge": "#d1d9e0"},
    "dark": {"text": "#e6edf3", "dim": "#9198a1", "edge": "#3d444d"},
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
    text = repr((LAYOUT, totals, sorted((name, sorted(counts.items())) for name, counts in jobsets)))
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


def text_width(text):
    """Rough width of 13px system sans, in pixels."""
    narrow, wide = set("fijlrt.,:;!|' "), set("mwMW")
    return sum(4 if char in narrow else 10 if char in wide else 7.4 for char in text)


def document(width, height, label, theme, body):
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height}" viewBox="0 0 {width:.0f} {height}"'
        f' role="img" aria-label="{escape(label)}">',
        f"<title>{escape(label)}</title>",
        "<style>"
        "text{font:15px -apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif;"
        f"fill:{THEMES[theme]['text']}}}"
        f".dim{{fill:{THEMES[theme]['dim']}}}"
        ".big{font-size:17px;font-weight:600}.small{font-size:14px}.num{font-weight:600;font-variant-numeric:tabular-nums}"
        ".track{fill:#8c959f;fill-opacity:.18}"
        f".edge{{fill:none;stroke:{THEMES[theme]['edge']}}}"
        f".icon{{fill:none;stroke:{THEMES[theme]['text']};stroke-width:2;stroke-linecap:round;stroke-linejoin:round;opacity:.75}}"
        ".run{animation:pulse 1.6s ease-in-out infinite}"
        "@keyframes pulse{50%{opacity:.5}}"
        "@media (prefers-reduced-motion:reduce){.run{animation:none}}"
        "</style>",
        '<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="6" height="6" fill="#d4a72c"/><rect width="3" height="6" fill="#eac54f"/></pattern></defs>',
        *body,
        "</svg>",
    ]).encode()


def headline(totals):
    if totals["fail"]:
        return "failing", "#cf222e"
    if totals["done"] < totals["total"]:
        return ("held", "#bf8700") if totals["held"] and not totals["run"] else ("running", "#2f81f7")
    if totals["total"]:
        return "passed", "#2da44e"
    return "no jobs", "#8c959f"


def head_svg(totals, theme="light"):
    """How far the builds are, and the bar of all of them."""
    state, colour = headline(totals)
    legend_items, lines = legend_row(totals, 66)
    return document(WIDTH, 66 + LEGEND_LINE * (lines - 1) + 6, alt_text(totals), theme, [
        f'<text class="big" x="0" y="19">{totals["done"]} <tspan class="dim">of</tspan> {totals["total"]}'
        f' <tspan class="dim">jobs done</tspan></text>',
        f'<text class="big" x="{WIDTH}" y="19" text-anchor="end" style="fill:{colour}">{state}</text>',
        *bar(totals, 0, 31, WIDTH, 12),
        *legend_items,
    ])


LEGEND_LINE = 22


def legend_row(totals, y):
    """A dot, the state and its count for each state with builds, under the bar.

    Wraps onto further lines when the states do not fit; returns the SVG
    elements and the number of lines."""
    labels = {key: (label, colour) for key, label, colour in PARTS}
    items, x, lines = [], 0, 1
    for key in legend(totals):
        label, colour = labels[key]
        # text_width measures 13px and runs a little wide; the legend is 14px.
        width = 15 + 0.92 * text_width(f"{label} ({totals[key]})") * 14 / 13
        if x and x + width > WIDTH:
            x, y, lines = 0, y + LEGEND_LINE, lines + 1
        dot = "url(#hatch)" if key == "held" else colour
        items += [
            f'<circle cx="{x + 5:.0f}" cy="{y - 5}" r="5" fill="{dot}"/>',
            f'<text class="small" x="{x + 15:.0f}" y="{y}"><tspan class="dim">{label}</tspan>'
            f' (<tspan class="num">{totals[key]}</tspan>)</text>',
        ]
        x += width + 16
    return items, lines


def legend(totals):
    """The states the legend shows: those with builds, and always succeeded."""
    return [key for key, _, _ in PARTS if totals[key] or key == "ok"]


def pill_svg(totals, key, theme="light"):
    """One legend entry, as a pill of its own so the comment can link it."""
    label = dict((part, name) for part, name, _ in PARTS)[key]
    hue = dict((part, colour) for part, _, colour in PARTS)[key]
    count = str(totals[key])
    width = 30 + text_width(f"{count} {label}") + 10
    dot = "url(#hatch)" if key == "held" else hue
    return document(width, 24, f"{count} {label}", theme, [
        f'<rect class="edge" x=".5" y=".5" width="{width - 1:.0f}" height="23" rx="11.5"/>',
        f'<circle cx="15" cy="12" r="5" fill="{dot}"/>',
        f'<text x="26" y="16.5"><tspan class="num">{count}</tspan> <tspan class="dim">{label}</tspan></text>',
    ])


# REF_ICONS.system in static/app.js, on a 24-unit grid.
SYSTEM_ICON = (
    '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/>'
    '<path d="M9.5 2.5v3.5M14.5 2.5v3.5M9.5 18v3.5M14.5 18v3.5M2.5 9.5H6M2.5 14.5H6M18 9.5h3.5M18 14.5h3.5"/>'
)


def row_svg(name, counts, theme="light"):
    """One jobset: its name, its bar and done/total."""
    short = name if len(name) <= 10 else name[:9] + "…"
    return document(WIDTH, 26, f"{name}: {alt_text(counts)}", theme, [
        # The dashboard's system icon (a chip), as in its job lists.
        f'<g class="icon" transform="translate(0 5) scale(.6667)">{SYSTEM_ICON}</g>',
        f'<text x="22" y="18">{escape(short)}</text>',
        *bar(counts, NAME_WIDTH, 9, WIDTH - NAME_WIDTH - COUNT_WIDTH, 8),
        f'<text class="dim num" x="{WIDTH}" y="18" text-anchor="end">{counts["done"]}/{counts["total"]}</text>',
    ])


class Charts:
    """Charts of pull request evaluations, read with the service's own key.

    camo fetches each new version once, but a busy comment can be opened by
    many people at the same time, so results are kept for a few seconds.
    """

    def __init__(self, board):
        self.board = board
        self.lock = Lock()
        self.cache = {}

    def counts(self, evaluation_id):
        """(totals, {jobset: counts}) of the evaluation and its sibling jobsets, as in the comment."""
        with self.lock:
            cached = self.cache.get(evaluation_id)
        if cached and monotonic() - cached[0] < CACHE_TTL:
            return cached[1]
        from .pr_comments import merge_evaluations  # pr_comments imports this module

        rows = self.board.pull_request_evaluations(evaluation_id)
        builds = {row["id"]: self.board.raw_builds(row["id"]) for row, _ in rows}
        _, merged = merge_evaluations([row for row, _ in rows], builds)
        result = tally(merged), {name: tally(builds[row["id"]]) for row, name in rows}
        with self.lock:
            if len(self.cache) >= CACHE_SIZE:
                self.cache.pop(next(iter(self.cache)))
            self.cache[evaluation_id] = (monotonic(), result)
        return result

    def chart(self, evaluation_id, theme="light", part="head", name=None):
        """(SVG, finished) of one part: head, a legend pill (name: its state) or a jobset row.

        Raises KeyError for a state or jobset the evaluation does not have."""
        totals, jobsets = self.counts(evaluation_id)
        if part == "head":
            body = head_svg(totals, theme)
        elif part == "pill" and name in dict((key, 1) for key, _, _ in PARTS):
            body = pill_svg(totals, name, theme)
        elif part == "jobset":
            body = row_svg(name, jobsets[name], theme)
        else:
            raise KeyError(part)
        return body, totals["done"] == totals["total"]
