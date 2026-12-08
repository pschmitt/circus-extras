"""Synchronize a single GitHub App status comment for each active Circus PR."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from uuid import UUID

from .api import Circus, held, skip_while_circus_down
from .evaluation_chart import FAILED_BUILDS, PARTS, alt_text, legend, tally, version
from .github import GitHub as GitHubClient
from .github_webhook import repository_slug


MARKER = "<!-- circus-pr-status -->"
ACTIVE = {"pending", "running"}
EVALUATION_LABELS = {
    "pending": "Evaluation queued",
    "running": "Evaluation is running",
    "failed": "Evaluation failed",
    "timed_out": "Evaluation timed out",
    "cancelled": "Evaluation was cancelled",
}
EVALUATION_BROKEN = ("failed", "timed_out", "cancelled")


class GitHub(GitHubClient):
    def update_comment(self, repo, number, commit, author, body):
        # A merged or closed pull request keeps getting its final numbers: builds
        # often finish after a merge. Only a new comment needs an open one.
        pull = self.request(repo, f"pulls/{number}")
        if pull["head"]["sha"] != commit:
            return
        page = 1
        previous = None
        while previous is None:
            comments = self.request(repo, f"issues/{number}/comments", per_page=100, page=page)
            previous = next((
                comment for comment in comments
                if (comment.get("user") or {}).get("login") == author
                and MARKER in (comment.get("body") or "")
            ), None)
            if len(comments) < 100:
                break
            page += 1
        if previous and previous["body"] == body:
            return
        # A synchronize event may arrive while the existing comment is read.
        pull = self.request(repo, f"pulls/{number}")
        if pull["head"]["sha"] != commit or (previous is None and pull["state"] != "open"):
            return
        if previous is None:
            self.request(repo, f"issues/{number}/comments", "POST", {"body": body})
        else:
            self.request(repo, f"issues/comments/{int(previous['id'])}", "PATCH", {"body": body})


STATUS_ICON = {"succeeded": "✅", "running": "🏃", "pending": "⏳", "cancelled": "⚪", "aborted": "⚪"}
BAR_CELLS = 20
FAILED_SHOWN = 10
JOBS_SHOWN = 100


def seconds(build):
    start, end = build.get("started_at"), build.get("completed_at")
    if not start or not end:
        return None
    parse = lambda value: datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00")))
    return max(0, (parse(end) - parse(start)).total_seconds())


def human(value):
    if value is None:
        return "—"
    value = round(value)
    if value < 60:
        return f"{value}s"
    minutes = value // 60
    if minutes < 60:
        return f"{minutes}m {value % 60:02d}s"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def progress_bar(succeeded, failed, running, queued, link=None):
    """Coloured squares, at least one per non-empty state, BAR_CELLS wide.

    With link (the dashboard's evaluation URL) each square opens the evaluation
    filtered to its state, with the count as the link title.
    """
    total = succeeded + failed + running + queued
    if not total:
        return ""
    parts = [
        ["🟩", succeeded, "ok", "succeeded"], ["🟥", failed, "fail", "failed"],
        ["🟦", running, "run", "running"], ["⬜", queued, "queued", "queued"],
    ]
    cells = [max(1, round(BAR_CELLS * part[1] / total)) if part[1] else 0 for part in parts]
    while sum(cells) > BAR_CELLS:
        cells[cells.index(max(cells))] -= 1
    while sum(cells) < BAR_CELLS:
        cells[cells.index(max(cells))] += 1
    if link is None:
        return "".join(square * cell for (square, *_), cell in zip(parts, cells))
    return "".join(
        f'[{square}]({link}/{state} "{count} {label}")' * cell
        for (square, count, state, label), cell in zip(parts, cells)
    )


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def jobset_rows(jobsets, public_url):
    """One line per jobset: its own builds, linked to its evaluation."""
    lines = ["| | Jobset | ✅ | ❌ | 🏃 | ⏳ |", "|:-:|---|:-:|:-:|:-:|:-:|"]
    for jobset in sorted(jobsets, key=lambda row: row["name"]):
        counts = Counter(build["status"] for build in jobset["builds"])
        failed = sum(counts[status] for status in FAILED_BUILDS)
        status = jobset["evaluation"]["status"]
        if status in EVALUATION_BROKEN:
            icon = "⚠️"
        elif failed:
            icon = "❌"
        elif status in ACTIVE or counts["running"] or counts["pending"]:
            icon = "⏳"
        else:
            icon = "✅"
        link = f"{public_url}/evaluation/{UUID(jobset['evaluation']['id'])}"
        lines.append(
            f"| {icon} | [`{cell(jobset['name'])}`]({link}) | {counts['succeeded']} | {failed}"
            f" | {counts['running']} | {counts['pending']} |"
        )
    return lines + [""]


CHART_LINKS = {"ok": "ok", "fail": "fail", "run": "run", "queued": "queued", "held": "force"}


def chart_image(evaluation, builds, public_url, jobsets):
    """The dashboard's SVG chart of these builds, in linked parts.

    GitHub strips image maps, so each part is an image of its own with its own
    link: the bar opens the evaluation, each legend pill the evaluation's jobs
    in that state, each jobset row that jobset's evaluation. The version query
    changes with the counts, so GitHub's image proxy fetches new parts whenever
    the comment changes, and the comment changes only when the counts do.
    """
    totals = tally(builds)
    named = [(row["name"], tally(row["builds"])) for row in jobsets or ()]
    evaluation_id = UUID(evaluation["id"])
    base = f"{public_url}/badge/evaluation/{evaluation_id}.svg?v={version(totals, named)}"
    detail = f"{public_url}/evaluation/{evaluation_id}"

    def picture(href, query, alt):
        # GitHub picks the <source> that matches its own theme, not the OS's.
        return (
            f'<a href="{href}"><picture><source media="(prefers-color-scheme: dark)" srcset="{base}&{query}&theme=dark">'
            f'<img alt="{alt}" src="{base}&{query}&theme=light"></picture></a>'
        )

    lines = [picture(detail, "part=head", alt_text(totals))]
    labels = {key: label for key, label, _ in PARTS}
    lines.append(" ".join(
        picture(f"{detail}/{CHART_LINKS[key]}", f"part=pill&name={key}", f"{totals[key]} {labels[key]}")
        for key in legend(totals)
    ))
    if jobsets and len(jobsets) > 1:
        for row in sorted(jobsets, key=lambda row: row["name"]):
            alt = cell(f"{row['name']}: {alt_text(tally(row['builds']))}").replace('"', "")
            href = f"{public_url}/evaluation/{UUID(row['evaluation']['id'])}"
            lines.append(picture(href, f"part=jobset&name={quote(row['name'], safe='')}", alt))
    return "<br>\n".join(lines)


def comment_body(evaluation, builds, public_url, dashboard=False, jobsets=None, chart=False):
    counts = Counter(build["status"] for build in builds)
    active = sum(counts[status] for status in ACTIVE)
    failed_builds = [build for build in builds if build["status"] in FAILED_BUILDS]
    failed = len(failed_builds)
    total = counts.total()
    status = evaluation["status"]
    label = EVALUATION_LABELS.get(status)
    if label is None:
        if active:
            label = "Builds are still running"
        elif failed:
            label = "Some builds failed"
        elif total and counts["succeeded"] == total:
            label = "All builds passed"
        else:
            label = "Evaluation finished"

    # GitHub callouts: green when all is well, red for failures, amber when the
    # evaluation itself broke or has not started yet, blue while there is
    # still work to do.
    queued = status == "pending"
    if status in {"failed", "timed_out", "cancelled"}:
        kind, icon = "WARNING", "⚠️"
    elif queued:
        kind, icon = "WARNING", "⏳"
    elif failed:
        kind, icon = "CAUTION", "❌"
    elif status in ACTIVE or active:
        kind, icon = "NOTE", "🔎" if status in ACTIVE else "⏳"
    elif total and counts["succeeded"] == total:
        kind, icon = "TIP", "✅"
    else:
        kind, icon = "NOTE", "ℹ️"

    commit = evaluation["commit_hash"][:12]
    detail = f"{public_url}/evaluation/{UUID(evaluation['id'])}"
    durations = [value for value in map(seconds, builds) if value is not None]
    facts = []
    if total:
        facts.append(f"{total} jobs discovered" if status == "running" else f"{total - active}/{total} jobs complete")
    if not active and durations:
        facts.append(f"⏱️ longest job {human(max(durations))}")
    gates = Counter(gate for gate in map(held, builds) if gate)
    waiting = sum(gates.values())
    # The chart already shows how the builds are doing; the status callout is
    # only needed without it (queued or broken evaluations, no chart).
    charted = bool(total and not queued and chart and status not in EVALUATION_BROKEN)
    lines = [MARKER, f"### 🎪 Circus · {commit}", ""]
    if not charted:
        lines += [f"> [!{kind}]", f"> {icon} **{label}**" + (f" · {' · '.join(facts)}" if facts else "")]
        if status == "failed" and evaluation.get("error_message"):
            lines.append(f"> <sub>{cell(evaluation['error_message'])[:300]}</sub>")
    elif waiting:
        lines.append("> [!WARNING]")
    if waiting:
        runners = " and ".join(name for gate, name in (("arm", "ARM"), ("kvm", "KVM")) if gates[gate])
        lines += ([">"] if not charted else []) + [
            f"> ⏸️ **{waiting} build{' is' if waiting == 1 else 's are'} held**: pull requests run on the"
            f" {runners} runners only once approved, and this one is not yet. A maintainer can"
            " release this commit's builds" + (f" with [▶️ Build anyway]({detail}/force)." if dashboard else " on the dashboard."),
        ]
    if not charted or waiting:
        lines.append("")

    # Until the evaluation runs, the tables would only show stale or zero counts.
    if charted:
        lines += [chart_image(evaluation, builds, public_url, jobsets), ""]
    elif total and not queued:
        lines += [
            progress_bar(counts["succeeded"], failed, counts["running"], counts["pending"], detail if dashboard else None),
            "",
            "| ✅ Succeeded | ❌ Failed | 🏃 Running | ⏳ Queued |",
            "|:-:|:-:|:-:|:-:|",
            f"| **{counts['succeeded']}** | **{failed}** | **{counts['running']}** | **{counts['pending']}** |",
            "",
        ]
    if jobsets and len(jobsets) > 1 and not queued and not charted:
        lines += jobset_rows(jobsets, public_url)

    if failed_builds:
        lines.append(f"#### ❌ Failed job{'' if failed == 1 else 's'}")
        lines.append("")
        for build in sorted(failed_builds, key=lambda row: row.get("job_name") or "")[:FAILED_SHOWN]:
            reason = "" if build["status"] == "failed" else f" · _{build['status'].replace('_', ' ')}_"
            name = f"`{cell(build.get('job_name') or 'job')}`"
            if build.get("id"):
                name = f"[{name}]({public_url}/build/{UUID(build['id'])})"
            lines.append(f"- {name} · `{build.get('system') or '?'}`{reason}")
        if failed > FAILED_SHOWN:
            more = f"{detail}/fail" if dashboard else detail
            lines.append(f"- … and [{failed - FAILED_SHOWN} more]({more})")
        lines.append("")

    if total:
        lines += [f"<details><summary>📋 All {total} jobs</summary>", "", "| | Job | System | Duration |", "|:-:|---|---|--:|"]
        order = {status: index for index, status in enumerate(["failed", "running", "pending"])}
        ranked = sorted(builds, key=lambda row: (0 if row["status"] in FAILED_BUILDS else order.get(row["status"], 3), row.get("job_name") or ""))
        for build in ranked[:JOBS_SHOWN]:
            icon_ = "❌" if build["status"] in FAILED_BUILDS else STATUS_ICON.get(build["status"], "•")
            lines.append(f"| {icon_} | `{cell(build.get('job_name') or 'job')}` | `{build.get('system') or '?'}` | {human(seconds(build))} |")
        if total > JOBS_SHOWN:
            lines.append(f"| | … {total - JOBS_SHOWN} more on the [evaluation page]({detail}) | | |")
        lines += ["", "</details>", ""]

    # The chart's headline already opens the evaluation.
    links = [] if charted else [f"🔗 [**View evaluation details**]({detail})"]
    if dashboard and counts["pending"] > waiting:
        # Opens the queued jobs with the bump button highlighted; bumping needs a click there.
        links.append(f"⏫ [Bump {counts['pending'] - waiting} queued to front]({detail}/bump)")
    if dashboard and failed:
        # The Circus Extras dashboard can open the evaluation filtered to its failures.
        links.append(f"[{failed} failed job{'' if failed == 1 else 's'}]({detail}/fail)")
    # A bare SHA, so GitHub links it to the commit.
    links.append(f"commit {commit}")
    lines.append(" · ".join(links))
    return "\n".join(lines)


def github_jobsets(circus):
    def jobsets_for(project):
        repo = repository_slug(project["repository_url"])
        if repo is None:
            return {}
        rows = circus.items(f"/projects/{UUID(project['id'])}/jobsets")
        return {row["id"]: (repo, row["name"]) for row in rows}

    result = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for rows in pool.map(jobsets_for, circus.items("/projects")):
            result.update(rows)
    return result


# Worst first: the order in which one build of a derivation stands for all.
BUILD_RANK = ("failed", "running", "pending")


def build_rank(build):
    status = build["status"]
    if status in FAILED_BUILDS:
        return 0
    return 1 + BUILD_RANK.index(status) if status in BUILD_RANK else len(BUILD_RANK) + 1


def merge_evaluations(evaluations, builds_by_evaluation):
    """One view of every jobset's evaluation of the same pull-request commit.

    A pull request is evaluated once per jobset; the comment covers all of
    them. Jobsets can list the same job, so each job (name and derivation)
    counts once, with its worst status. Aliases (two job names for one
    derivation) still count twice, as in each jobset's own counts. The
    headline evaluation is the one that needs attention.
    """
    by_drv = {}
    for evaluation in evaluations:
        for build in builds_by_evaluation[evaluation["id"]]:
            drv = build.get("drv_path")
            key = (build.get("job_name"), drv) if drv else build.get("id") or id(build)
            if key not in by_drv or build_rank(build) < build_rank(by_drv[key]):
                by_drv[key] = build
    builds = list(by_drv.values())

    def attention(evaluation):
        own = builds_by_evaluation[evaluation["id"]]
        status = evaluation["status"]
        if status in EVALUATION_BROKEN:
            return 0
        if any(build["status"] in FAILED_BUILDS for build in own):
            return 1
        if status in ACTIVE or any(build["status"] in ACTIVE for build in own):
            return 2
        return 3

    headline = min(evaluations, key=attention)
    status = headline["status"]
    if status not in EVALUATION_BROKEN:
        statuses = {evaluation["status"] for evaluation in evaluations}
        status = next((value for value in ("running", "pending") if value in statuses), status)
    return dict(headline, status=status), builds


def planned_comments(circus, public_url, horizon, dashboard=False, chart=False):
    repositories = None
    pulls = {}
    cutoff = datetime.now(timezone.utc) - horizon
    for evaluation in circus.items("/evaluations"):
        date = datetime.fromisoformat(evaluation["evaluation_time"].replace("Z", "+00:00"))
        if date < cutoff:
            break
        number = evaluation.get("pr_number")
        commit = evaluation["commit_hash"]
        if not number or not re.fullmatch(r"[0-9a-f]{40}", commit) or evaluation.get("superseded_by"):
            continue
        if repositories is None:
            repositories = github_jobsets(circus)
        jobset = repositories.get(evaluation["jobset_id"])
        if jobset is None:
            continue
        repo = jobset[0]
        # Newest first: the first commit seen is the pull request's head.
        head = pulls.setdefault((repo, number), {"commit": commit, "evaluations": {}})
        if head["commit"] != commit:
            continue
        # Each jobset's newest evaluation of the head commit.
        head["evaluations"].setdefault(evaluation["jobset_id"], evaluation)
    for (repo, number), head in pulls.items():
        evaluations = list(head["evaluations"].values())
        builds_by_evaluation = {
            evaluation["id"]: list(circus.items("/builds", evaluation_id=evaluation["id"]))
            for evaluation in evaluations
        }
        evaluation, builds = merge_evaluations(evaluations, builds_by_evaluation)
        jobsets = [
            {
                "name": repositories[row["jobset_id"]][1],
                "evaluation": row,
                "builds": builds_by_evaluation[row["id"]],
            }
            for row in evaluations
        ]
        active = evaluation["status"] in ACTIVE or any(build["status"] in ACTIVE for build in builds)
        body = comment_body(evaluation, builds, public_url, dashboard, jobsets, chart)
        yield repo, number, head["commit"], body, active


def sync(circus, github, author, public_url, state_file, horizon, dashboard=False, chart=False):
    initializing = False
    try:
        old = json.loads(state_file.read_text())
    except FileNotFoundError:
        old = {}
        initializing = True
    current = {}
    failed = False
    for repo, number, commit, body, active in planned_comments(circus, public_url, horizon, dashboard, chart):
        key = f"{repo}#{number}"
        current[key] = body
        if old.get(key) == body or (initializing and not active):
            continue
        try:
            github.update_comment(repo, number, commit, author, body)
        except (OSError, URLError, ValueError, KeyError) as error:
            if isinstance(error, HTTPError):
                error.close()
            print(f"Could not sync Circus comment for {repo}#{number}: {type(error).__name__}", file=sys.stderr)
            current.pop(key)
            failed = True
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(current))
    temp.replace(state_file)
    return int(failed)


@skip_while_circus_down
def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--circus-url", required=True)
    parser.add_argument("--public-url", required=True, help="Circus origin, used for links without --dashboard-url")
    parser.add_argument("--dashboard-url", help="Circus Extras dashboard origin for the comment links")
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--history-hours", type=int, default=72)
    parser.add_argument("--chart", action="store_true",
                        help="Show the dashboard's public SVG chart instead of the emoji bar (needs --dashboard-url)")
    args = parser.parse_args()
    for option, value in (("--public-url", args.public_url), ("--dashboard-url", args.dashboard_url)):
        if value is None:
            continue
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
            parser.error(f"{option} requires an HTTPS origin")
    if args.chart and args.dashboard_url is None:
        parser.error("--chart requires --dashboard-url")
    return sync(
        Circus(args.circus_url, args.api_key_file),
        GitHub(args.github_token_file),
        args.author,
        (args.dashboard_url or args.public_url).rstrip("/"),
        args.state_file,
        timedelta(hours=args.history_hours),
        dashboard=args.dashboard_url is not None,
        chart=args.chart,
    )


if __name__ == "__main__":
    raise SystemExit(main())
