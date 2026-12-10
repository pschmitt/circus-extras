const $ = selector => document.querySelector(selector);
const notice = $("#notice");
const live = $("#live");
const liveText = $("#live-text");
const tip = $("#tip");
const logSection = $("#log");
const logBody = $("#log-body");
const MAX_LOG_LINES = 2000;
const ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const STATE_LABEL = {ok: "succeeded", fail: "failed", run: "running", queued: "queued", skip: "cancelled"};

// A build that failed only because something it depends on failed never ran and has no log.
const DEPENDENCY = /\bdependency\s+(\S+?)\s+finished as\b/;

function plainError(job) {
  return String(job?.error || "").replace(/\u001b?\[[0-9;?]*[A-Za-z]/g, "");
}

function dependencyFailed(job) {
  return job?.state === "fail" && (job.status === "dependency_failed" || DEPENDENCY.test(plainError(job)));
}

function jobLabel(job) {
  if (job.held && job.state === "queued") return "held";
  return dependencyFailed(job) ? "dep. failed" : STATE_LABEL[job.state];
}

// Follow "dependency X finished as failed" inside the evaluation to the build that really failed.
function rootFailure(job, evaluation) {
  const jobs = evaluation?.jobs || [];
  const seen = new Set();
  let current = job;
  while (current && dependencyFailed(current) && !seen.has(current.id)) {
    seen.add(current.id);
    const name = plainError(current).match(DEPENDENCY)?.[1];
    const next = name && jobs.find(other => other.name === name || other.name.endsWith(name) || name.endsWith(other.name.replace(/^drv:/, "")));
    if (!next) return {job: null, name, hops: seen.size};
    current = next;
  }
  return {job: current === job ? null : current, name: current?.name, hops: seen.size};
}
const FILTERS = [["all", "all"], ["fail", "failed"], ["warn", "with warnings"], ["run", "running"], ["queued", "queued"], ["ok", "succeeded"], ["skip", "cancelled"]];

// Whether a job is shown under an evaluation's filter: a state, or "warn" for jobs that logged warnings.
function inFilter(job, filter) {
  if (!filter || filter === "all") return true;
  return filter === "warn" ? job.warnings > 0 : job.state === filter;
}

function warningText(count) {
  return `${count} warning${count === 1 ? "" : "s"}`;
}

const view = {
  rateRan: (() => { try { return localStorage.getItem("rate-mode") !== "all"; } catch { return true; } })(),
  data: null,
  jobs: new Map(),        // build id -> {job, evaluation}
  runs: new Map(),        // evaluation id -> repo run (history bars)
  repo: null,             // project id filter
  effectsRepo: null,      // owner/repo filter of the effects page
  effectRuns: null,       // {repo, runs, at, loading} publishing runs of the filtered repository
  evalId: null,           // evaluation detail view
  evalFilter: "all",
  evalBump: false,        // #eval/<id>/queued/bump: bump the queued builds once (a PR comment's bump link)
  evalForce: false,       // #eval/<id>/queued/force: point at "Approve and build" (a PR comment's link); never clicks it
  jobsFilter: null,       // jobs across Circus in one state (from the totals)
  jobFacets: {},          // jobs list narrowed by status, project, jobset, system
  jobFacetsState: null,   // the jobs tab the status facet belongs to
  jobList: null,          // {state, total, shown, jobs: [{job, evaluation}]}
  detail: null,           // {id, evaluations, effects, at} fetched for evaluations not on the board
  selected: null,         // build id picked by the viewer
  follow: true,
  log: {id: null, state: null, stream: null, lines: 0, warnFor: null},
  effectsOpen: new Set(),  // commits whose folded effects are shown
  extra: new Map(),       // builds opened by permalink that are not on the board
  cardFilters: new Map(),  // group key -> job name filter typed into that card
  cardFilterOpen: new Set(),  // group keys whose filter is expanded while still empty
  tipTarget: null,
  tipHover: false,
  canBump: false,         // the signed-in Circus user may bump builds to the front
  canForce: false,        // ... and may approve a pull request's held builds ("Approve and build")
  permissionsLoaded: false,  // canBump is known (the answer of /board/me arrived, or failed)
  bumps: new Map(),       // "kind:ids" -> {busy, text} of a bump in flight or just done
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function link(href, className, ...content) {
  const node = el("a", className);
  node.href = href;
  node.append(...content);
  return node;
}

function external(href, className, ...content) {
  const node = link(href, className, ...content);
  node.target = "_blank";
  node.rel = "noopener";
  return node;
}

// Web address of a repository from its Circus URL (https, git@host:owner/repo, github:owner/repo).
function webUrl(repository) {
  if (!repository) return null;
  let url = repository.trim().replace(/^git\+/, "");
  const shorthand = url.match(/^(github|gitlab|codeberg):([^/]+\/[^/?#]+)/);
  if (shorthand) url = `https://${{github: "github.com", gitlab: "gitlab.com", codeberg: "codeberg.org"}[shorthand[1]]}/${shorthand[2]}`;
  const scp = url.match(/^(?:ssh:\/\/)?git@([^:/]+)[:/](.+)$/);
  if (scp) url = `https://${scp[1]}/${scp[2]}`;
  if (!/^https?:\/\//.test(url)) return null;
  return url.replace(/\.git$/, "").replace(/\/+$/, "").replace(/[?#].*$/, "");
}

function forge(repository) {
  const base = webUrl(repository);
  if (!base) return null;
  const gitlab = /gitlab/.test(base);
  return {
    base,
    commit: sha => `${base}/${gitlab ? "-/commit" : "commit"}/${sha}`,
    pr: number => `${base}/${gitlab ? "-/merge_requests" : "pull"}/${number}`,
    tree: branch => `${base}/${gitlab ? "-/tree" : "tree"}/${branch}`,
  };
}

// owner/repo of a GitHub repository, the only forge the hover cards ask for details.
function githubSlug(repository) {
  const base = webUrl(repository);
  const match = base?.match(/^https?:\/\/github\.com\/([^/]+\/[^/]+)$/);
  return match ? match[1] : null;
}

function commitLink(commit, repository) {
  const site = forge(repository);
  const node = site ? external(site.commit(commit), "sha", commit.slice(0, 7)) : el("code", "sha", commit.slice(0, 7));
  const slug = githubSlug(repository);
  if (slug) node.dataset.forge = `commit|${slug}|${commit}`;
  else node.title = site ? "Open the commit" : commit;
  return node;
}

// Small icons that tell a git branch, a pull request and a Circus jobset apart. Branch and
// pull request are GitHub's own Octicons (MIT), filled on a 16-unit grid; the jobset is a stroked stack.
const REF_ICONS = {
  branch: {box: 16, fill: true, path: '<path d="M9.5 3.25a2.25 2.25 0 1 1 3 2.122V6A2.5 2.5 0 0 1 10 8.5H6a1 1 0 0 0-1 1v1.128a2.251 2.251 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.5 0v1.836A2.493 2.493 0 0 1 6 7h4a1 1 0 0 0 1-1v-.628A2.25 2.25 0 0 1 9.5 3.25Zm-6 0a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0Zm8.25-.75a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5ZM4.25 12a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Z"/>'},
  pr: {box: 16, fill: true, path: '<path d="M1.5 3.25a2.25 2.25 0 1 1 3 2.122v5.256a2.251 2.251 0 1 1-1.5 0V5.372A2.25 2.25 0 0 1 1.5 3.25Zm5.677-.177L9.573.677A.25.25 0 0 1 10 .854V2.5h1A2.5 2.5 0 0 1 13.5 5v5.628a2.251 2.251 0 1 1-1.5 0V5a1 1 0 0 0-1-1h-1v1.646a.25.25 0 0 1-.427.177L7.177 3.427a.25.25 0 0 1 0-.354ZM3.75 2.5a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Zm0 9.5a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Zm8.25.75a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0Z"/>'},
  jobset: {box: 24, fill: false, path: '<path d="M12 3 3 7.5l9 4.5 9-4.5z"/><path d="m3 12 9 4.5 9-4.5M3 16.5 12 21l9-4.5"/>'},
  // A Nix system (x86_64-linux, aarch64-linux, …): a chip, the same everywhere a system is named.
  system: {box: 24, fill: false, path: '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9.5 2.5v3.5M14.5 2.5v3.5M9.5 18v3.5M14.5 18v3.5M2.5 9.5H6M2.5 14.5H6M18 9.5h3.5M18 14.5h3.5"/>'},
};

function refIcon(kind) {
  const {box, fill, path} = REF_ICONS[kind];
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", `0 0 ${box} ${box}`);
  icon.setAttribute("class", `ref-icon ref-icon-${kind}${fill ? " filled" : ""}`);
  icon.setAttribute("aria-hidden", "true");
  icon.innerHTML = path;
  return icon;
}

function whereLink(group) {
  const site = forge(group.repo_url);
  const jobset = !group.pr && !group.branch;
  const label = group.pr ? `#${group.pr}` : group.branch || group.evaluations?.[0]?.jobset || "";
  const href = site && (group.pr ? site.pr(group.pr) : group.branch ? site.tree(group.branch) : null);
  const node = href ? external(href, "ref", label) : el("span", "ref", label);
  node.prepend(refIcon(group.pr ? "pr" : jobset ? "jobset" : "branch"));
  node.title = group.pr ? `pull request #${group.pr}` : jobset ? `jobset ${label}` : `branch ${label}`;
  const slug = githubSlug(group.repo_url);
  if (group.pr) {
    node.dataset.kind = "pr";
    if (slug) node.dataset.forge = `pr|${slug}|${group.pr}`;
  } else if (group.branch && slug) node.dataset.forge = `branch|${slug}|${group.branch}`;
  return node;
}

// Hover cards from the board's own data: a repository (Circus project) or one of its jobsets.
function repoInfo(node, projectId) {
  if (projectId) node.dataset.info = `repo|${projectId}`;
  return node;
}

function jobsetInfo(projectId, name, node = el("span", "jobset-ref", name)) {
  if (projectId && name) node.dataset.info = `jobset|${projectId}|${name}`;
  if (name) {
    node.prepend(refIcon("jobset"));
    node.classList.add("has-icon");
  }
  return node;
}

// A Nix system with its icon; every place that names a system uses this.
function systemLabel(system, className = "") {
  const node = el("span", `system-ref has-icon ${className}`.trim(), system);
  node.prepend(refIcon("system"));
  node.title = `system ${system}`;
  return node;
}

// "<jobset icon+name> · <system icon+name>" for a job row; LEAD puts a " · " in front.
function jobsetMeta(evaluation, withJobset, system, lead) {
  const parts = [];
  if (withJobset && evaluation.jobset) parts.push(jobsetInfo(evaluation.project_id, evaluation.jobset));
  if (system) parts.push(systemLabel(system));
  return parts.flatMap((part, index) => index || lead ? [" · ", part] : [part]);
}

// A repository's logo from GitHub (.github/logo.svg and the like), over a lettered placeholder.
const pageStart = Date.now();
const logoState = new Map();  // slug -> "ok" | time (ms) the logo last failed to load
const LOGO_RETRY = 5 * 60 * 1000;
// Repositories without a logo are remembered across reloads for a while, so the
// dashboard does not ask for (and log a 404 for) every missing logo on each visit.
const LOGO_FORGET = 12 * 60 * 60 * 1000;
try {
  for (const [slug, time] of Object.entries(JSON.parse(localStorage.getItem("logo-missing") || "{}"))) {
    if (Date.now() - time < LOGO_FORGET) logoState.set(slug, time);
  }
} catch { /* nothing remembered */ }

function logoMissing(slug) {
  // The server knows this repository has a logo: whatever this browser remembers is stale.
  if (logoVersion(slug)) return false;
  const state = logoState.get(slug);
  if (typeof state !== "number") return false;
  // A failure seen in this page is retried after a few minutes; a remembered one after hours.
  return Date.now() - state < (state < pageStart ? LOGO_FORGET : LOGO_RETRY);
}

function logoVersion(slug) {
  return (view.data?.logos || {})[slug.toLowerCase()] || "";
}

function rememberMissingLogos() {
  const missing = Object.fromEntries([...logoState].filter(([, state]) => typeof state === "number"));
  try { localStorage.setItem("logo-missing", JSON.stringify(missing)); } catch { /* private mode */ }
}

function repoLogo(repo, size = "") {
  const node = el("span", `repo-logo ${size}`.trim(), (repo.name || "?").replace(/^[^A-Za-z0-9]+/, "").charAt(0).toUpperCase() || "?");
  node.setAttribute("aria-hidden", "true");
  node.style.setProperty("--hue", prefixHue(repo.name || ""));
  const slug = githubSlug(repo.url || "");
  if (!slug || logoMissing(slug)) return node;
  const image = el("img");
  image.alt = "";
  image.decoding = "async";
  image.loading = "lazy";
  const version = logoVersion(slug);
  // The version makes a changed logo a new address, past the browser's six-hour cache.
  image.src = `/board/logo?repo=${encodeURIComponent(slug)}${version ? `&v=${version}` : ""}`;
  if (logoState.get(slug) === "ok") node.classList.add("has-logo");
  image.addEventListener("load", () => {
    const remembered = typeof logoState.get(slug) === "number";
    logoState.set(slug, "ok");
    if (remembered) rememberMissingLogos();
    node.classList.add("has-logo");
  });
  // A failure (no logo, or the dashboard was still starting) is retried after a while.
  image.addEventListener("error", () => { logoState.set(slug, Date.now()); rememberMissingLogos(); image.remove(); });
  node.append(image);
  return node;
}

// A small logo in front of a repository's name, wherever the name is shown.
function withLogo(node, name, url) {
  // The name goes into its own span so a link's hover underline stays off the logo.
  const label = el("span", "logo-label");
  label.append(...node.childNodes);
  node.replaceChildren(repoLogo({name, url: url || repoUrl(name)}, "mini"), label);
  node.classList.add("with-logo");
  return node;
}

function repoUrl(name) {
  return (view.data?.repos || []).find(repo => repo.name === name)?.url || "";
}

// Circus records a commit's subject only once an evaluation of it starts;
// borrow it from any other evaluation of the same commit.
function subjectOf(group) {
  const known = group.evaluations.find(row => row.subject)?.subject
    || view.data?.evaluations.find(row => row.commit === group.commit && row.subject)?.subject
    || view.detail?.evaluations?.find(row => row.commit === group.commit && row.subject)?.subject;
  if (known) return {text: known};
  // Not evaluated yet: take the subject from GitHub instead.
  const slug = githubSlug(group.repo_url);
  if (slug && group.commit) {
    const key = `commit|${slug}|${group.commit}`;
    const entry = forgeDetails.get(key);
    if (entry?.data?.message) return {text: entry.data.message.split("\n")[0]};
    if (!entry) loadForge(key).then(() => { if (forgeDetails.get(key)?.data) render(); });
  }
  if (group.evaluations.every(row => row.status === "cancelled")) return {text: "superseded before evaluation", missing: true};
  if (group.evaluations.some(row => row.status === "pending" || row.status === "running")) return {text: "not evaluated yet", missing: true};
  return {text: "no commit message", missing: true};
}

function isDetail(group) {
  return Boolean(view.evalId && group.evaluations?.some(row => row.id === view.evalId));
}

// Trailers at the end of a commit message ("Co-Authored-By: …", "Signed-off-by: …") say
// nothing about the change: leave them out of the card.
const TRAILER = /^[A-Za-z][A-Za-z0-9-]*: \S/;

function withoutTrailers(body) {
  const paragraphs = body.split(/\n\s*\n/);
  const last = paragraphs.at(-1)?.split("\n") || [];
  if (last.length && last.every(line => TRAILER.test(line) || /^\s/.test(line)) && TRAILER.test(last[0])) paragraphs.pop();
  return paragraphs.join("\n\n").trim();
}

// On an evaluation's own page the card has room for the whole commit message from GitHub.
function commitPanel(group) {
  const slug = githubSlug(group.repo_url);
  if (!slug || !group.commit) return null;
  const key = `commit|${slug}|${group.commit}`;
  let entry = forgeDetails.get(key);
  if (!entry) {
    loadForge(key).then(() => { if (view.evalId) render(); });
    entry = forgeDetails.get(key);
  }
  const data = entry?.data;
  if (!data) return entry?.loading ? el("div", "commit-panel muted small", "loading the commit message…") : null;
  const panel = el("div", "commit-panel");
  const body = withoutTrailers(data.message.split("\n").slice(1).join("\n").trim());
  if (body) panel.append(el("div", "commit-body", body));
  const meta = el("div", "commit-meta small muted");
  const author = data.author;
  meta.append(el("span", "commit-author", who(author)));
  if (author?.date) meta.append(` committed ${when(author.date)}`);
  if (data.verified) meta.append(" ", verifiedPill());
  if (data.additions != null) {
    meta.append(" · ", el("span", "plus", `+${fmt(data.additions)}`), " ", el("span", "minus", `−${fmt(data.deletions)}`));
    if (data.files != null) meta.append(` · ${data.files} file${data.files === 1 ? "" : "s"}`);
  }
  panel.append(meta);
  return panel;
}

function cardHead(group) {
  const head = el("div", "eval-head");
  const left = el("span", "head-left");
  if (group.project_id) left.append(repoInfo(withLogo(link(`#repo/${group.project_id}`, "repo-tag", group.project), group.project, group.repo_url), group.project_id));
  const subject = subjectOf(group);
  const title = link(`#eval/${group.id}`, "subject plain", subject.text);
  if (subject.missing) title.classList.add("missing");
  const slug = githubSlug(group.repo_url);
  if (slug && !isDetail(group)) {
    // Hovering the subject shows the whole commit message; a click still opens the evaluation.
    title.dataset.forge = `commit|${slug}|${group.commit}`;
    title.dataset.tipClick = "follow";
  }
  left.append(title);
  const right = el("span", "head-right");
  right.append(whereLink(group));
  right.append(commitLink(group.commit, group.repo_url), el("span", "eval-meta", ago(group.time)));
  head.append(left);
  if (group.total) head.append(cardFilter(group));
  head.append(right);
  return head;
}

const FILTER_ICON = '<path d="M3 5h18l-7 8v6l-4 2v-8z"/>';

// The job filter is an icon until it is clicked; it stays open while it holds text.
function cardFilter(group) {
  if (!view.cardFilters.get(group.key) && !view.cardFilterOpen.has(group.key)) {
    const button = el("button", "card-filter-toggle");
    button.type = "button";
    button.title = "Filter jobs";
    button.setAttribute("aria-label", `Filter the jobs of ${group.commit.slice(0, 7)}`);
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.innerHTML = FILTER_ICON;
    button.append(icon);
    button.addEventListener("click", () => {
      view.cardFilterOpen.add(group.key);
      render();
      [...document.querySelectorAll("input[data-card-filter]")].find(node => node.dataset.cardFilter === group.key)?.focus();
    });
    return button;
  }
  const box = el("label", "card-filter open");
  const input = el("input");
  input.type = "search";
  input.placeholder = "filter jobs…";
  input.value = view.cardFilters.get(group.key) || "";
  input.dataset.cardFilter = group.key;
  input.setAttribute("aria-label", `Filter the jobs of ${group.commit.slice(0, 7)}`);
  input.autocomplete = "off";
  input.spellcheck = false;
  const count = el("span", "card-filter-count");
  const match = jobMatcher(input.value);
  if (match) count.textContent = `${group.jobs.filter(match).length} / ${group.total}`;
  input.addEventListener("input", () => {
    if (input.value) view.cardFilters.set(group.key, input.value);
    else view.cardFilters.delete(group.key);
    render();
  });
  input.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.stopPropagation();
      view.cardFilters.delete(group.key);
      view.cardFilterOpen.delete(group.key);
      render();
    }
  });
  input.addEventListener("blur", () => {
    // A live refresh replaces the input (and refocuses the new one): only a real blur closes it.
    if (!input.isConnected || input.value) return;
    setTimeout(() => {
      const active = document.activeElement;
      if (active?.dataset?.cardFilter === group.key || view.cardFilters.get(group.key)) return;
      if (view.cardFilterOpen.delete(group.key)) render();
    }, 0);
  });
  box.append(input, count);
  return box;
}

const LINKABLE = /\b(evaluation|build)\s+([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b|https?:\/\/[^\s"'<>]+/g;

function linkify(text) {
  const parts = [];
  let last = 0;
  for (const match of text.matchAll(LINKABLE)) {
    parts.push(text.slice(last, match.index));
    if (match[2]) {
      const target = link(`#${match[1] === "build" ? "build" : "eval"}/${match[2]}`, "mono", match[2].slice(0, 8));
      target.title = match[2];
      parts.push(`${match[1]} `, target);
      // An evaluation we know: name its commit too, and light up its card on hover.
      const known = match[1] === "evaluation" ? evaluationById(match[2]) : null;
      if (match[1] === "evaluation") target.dataset.peek = match[2];
      if (known?.commit) parts.push(" (", commitLink(known.commit, known.repo_url), ")");
    }
    else parts.push(external(match[0], null, match[0]));
    last = match.index + match[0].length;
  }
  parts.push(text.slice(last));
  return parts.filter(part => part !== "");
}

// An evaluation from the board, the older pages or the open detail view.
function evaluationById(id) {
  for (const rows of [view.data?.evaluations, view.older?.evaluations, view.detail?.evaluations]) {
    const found = rows?.find(row => row.id === id);
    if (found) return found;
  }
  return null;
}

function plainText(text) {
  return String(text || "").replace(/\u001b?\[[0-9;?]*[A-Za-z]/g, "");
}

function jobMatcher(query) {
  const terms = (query || "").toLowerCase().split(/\s+/).filter(Boolean);
  return terms.length ? job => terms.every(term => job.name.toLowerCase().includes(term)) : null;
}

function fmt(value) {
  return value == null ? "—" : Number(value).toLocaleString("en-US");
}

function human(seconds) {
  if (seconds == null || seconds < 0) return "—";
  seconds = Math.round(seconds);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function ago(epoch) {
  if (!epoch) return "";
  const seconds = Date.now() / 1000 - epoch;
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function jobDuration(job) {
  if (!job.started) return null;
  return (job.completed || Date.now() / 1000) - job.started;
}

// Dates and times: ISO dates and a 24-hour clock in local time, whatever the browser's locale.
function pad(value) {
  return String(value).padStart(2, "0");
}

function timeOfDay(seconds) {
  const date = new Date(seconds * 1000);
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function clock(epoch) {
  if (!epoch) return "—";
  const date = new Date(epoch * 1000);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${timeOfDay(epoch)}`;
}

function ticker(node, since, suffix = "", prefix = "") {
  node.dataset.since = String(since);
  node.dataset.suffix = suffix;
  node.dataset.prefix = prefix;
  node.textContent = prefix + human(Date.now() / 1000 - since) + suffix;
  return node;
}

/* ---------- routing ---------- */

function readHash() {
  const [page, id, extra, action] = location.hash.slice(1).split("/");
  view.repo = null;
  view.jobset = null;
  view.effectsRepo = page === "effects" && id && extra ? decodeURIComponent(`${id}/${extra}`) : null;
  view.evalId = null;
  view.evalFilter = "all";
  view.evalBump = false;
  view.evalForce = false;
  view.jobsFilter = null;
  view.workerId = page === "workers" && ID.test(id || "") ? id : null;
  if (page === "jobs") view.jobsFilter = FILTERS.some(([key]) => key === id) ? id : "all";
  if ((page === "repo" || page === "project") && ID.test(id || "")) {
    view.repo = id;
    view.jobset = extra ? decodeURIComponent(extra) : null;
  }
  if (page === "eval" && ID.test(id || "")) {
    view.evalId = id;
    view.evalFilter = FILTERS.some(([key]) => key === extra) ? extra : "all";
    view.evalBump = action === "bump";
    view.evalForce = action === "force";
  }
  if (page === "build" && ID.test(id || "")) {
    view.selected = id;
    view.follow = false;
  }
}

function setHash(hash) {
  history.replaceState(null, "", hash || location.pathname);
}

/* ---------- grouping: one card per commit, one row per jobset ---------- */

function groupEvaluations(evaluations) {
  const groups = new Map();
  for (const evaluation of evaluations) {
    const key = `${evaluation.project_id}|${evaluation.commit}|${evaluation.pr ?? ""}`;
    if (!groups.has(key)) groups.set(key, {key, evaluations: []});
    groups.get(key).evaluations.push(evaluation);
  }
  return [...groups.values()].map(group => {
    const rows = group.evaluations;
    const first = rows[0];
    const counts = {ok: 0, fail: 0, run: 0, queued: 0, skip: 0, warn: 0, held: 0};
    for (const row of rows) for (const key in counts) counts[key] += row.counts[key] || 0;
    const durations = rows.map(row => row.duration);
    return {
      ...group,
      id: first.id,
      commit: first.commit,
      subject: first.subject,
      project: first.project,
      project_id: first.project_id,
      pr: first.pr,
      branch: first.branch,
      repo_url: first.repo_url,
      time: Math.max(...rows.map(row => row.time || 0)),
      counts,
      total: rows.reduce((sum, row) => sum + row.jobs.length, 0),
      finished: rows.every(row => row.finished),
      duration: durations.includes(null) ? null : Math.max(...durations),
      jobs: rows.flatMap(row => row.jobs),
    };
  });
}

function boardGroups() {
  return groupEvaluations(view.data?.evaluations || []);
}

function detailGroup() {
  if (!view.evalId) return null;
  const onBoard = boardGroups().find(group => group.evaluations.some(row => row.id === view.evalId));
  if (onBoard) return onBoard;
  if (view.detail?.id === view.evalId) return groupEvaluations(view.detail.evaluations)[0] || null;
  return null;
}

async function loadDetail(id) {
  if (view.detail?.id === id && (view.detail.loading || Date.now() - view.detail.at < 5000)) return;
  view.detail = {id, evaluations: view.detail?.id === id ? view.detail.evaluations : [], effects: {}, at: Date.now(), loading: true};
  try {
    const response = await fetch(`/board/evaluations/${id}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (view.evalId !== id) return;
    view.detail = {id, evaluations: data.evaluations, effects: data.effects, at: Date.now(), loading: false};
  } catch {
    view.detail = {id, evaluations: [], effects: {}, at: Date.now(), loading: false, missing: true};
  }
  render();
}

/* ---------- board rendering ---------- */

// The success rate has two readings: against the builds that really ran to a verdict (the default), or
// against every finished build, where cancelled and aborted ones count as misses. A click flips between them.
function successTile(totals, finished) {
  const skipped = totals.skipped;
  if (view.rateRan && totals.ran_rate != null) {
    return ["Success rate", `${totals.ran_rate.toFixed(1)}%`, `of ${fmt(finished - skipped)} ran`, "ok",
      `Without the ${fmt(skipped)} cancelled builds. Click to count them as failed.`];
  }
  return ["Success rate", totals.success_rate == null ? "—" : `${totals.success_rate}%`, `of ${fmt(finished)} finished`, "ok",
    skipped ? `Including ${fmt(skipped)} cancelled builds as failed. Click to leave them out.` : ""];
}

function successToggle() {
  const tile = el("button", "stat");
  tile.type = "button";
  tile.addEventListener("click", () => {
    view.rateRan = !view.rateRan;
    try { localStorage.setItem("rate-mode", view.rateRan ? "ran" : "all"); } catch { /* private mode */ }
    renderTotals(view.data.totals);
  });
  return tile;
}

// Queued builds of recent pull requests that wait for approval, not for a worker.
// Held builds across Circus; older dashboards only know those of the listed evaluations.
function heldNow(totals) {
  return totals?.held ?? heldTotal();
}

function heldTotal() {
  return (view.data?.evaluations || []).reduce((sum, row) => sum + (row.counts?.held || 0), 0);
}

function renderTotals(totals) {
  const finished = totals.total - totals.running - totals.queued;
  const tiles = [
    ["Total builds", fmt(totals.total), "all tracked builds"],
    ["Succeeded", fmt(totals.succeeded), totals.total ? `${Math.round(100 * totals.succeeded / totals.total)}% of all builds` : "", "ok"],
    ["Failed", fmt(totals.failed), totals.total ? `${(100 * totals.failed / totals.total).toFixed(2)}% of all builds` : "", "fail"],
    ["Running", fmt(totals.running), view.data?.workers_complete && view.data.workers?.length ? poolSummary(view.data.workers)
      : `${totals.workers_online}/${totals.workers_total} workers online`, "run"],
    ["Queued", fmt(totals.queued), heldNow(totals) ? `pending · ${fmt(heldNow(totals))} held` : "pending now"],
    successTile(totals, finished),
  ];
  const targets = {"Total builds": "#", Failed: "#jobs/fail", Running: "#jobs/run", Queued: "#jobs/queued", Succeeded: "#jobs/ok"};
  $("#totals").replaceChildren(...tiles.map(([label, value, sub, tone, hint]) => {
    const tile = label === "Success rate" ? successToggle() : targets[label] ? link(targets[label], "stat") : el("div", "stat");
    if (tone) tile.dataset.tone = tone;
    const small = el("small");
    small.append(sub);
    if (hint) tile.title = hint;
    tile.append(el("span", null, label), el("strong", null, value), small);
    return tile;
  }));
}

function renderRepos(repos) {
  if (!repos) {
    // The first frame comes without history; it follows a few seconds later.
    $("#repo-list").replaceChildren(loadingNote("Loading repository history…"));
    return;
  }
  view.runs.clear();
  const sort = $("#repo-sort").value;
  const latest = repo => repo.runs.at(-1)?.time || 0;
  const sorters = {
    name: (a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: "base"}),
    recent: (a, b) => latest(b) - latest(a),
    // A repository whose latest push failed comes first, then the lowest pass rate.
    failing: (a, b) => (b.runs.at(-1)?.result === "fail") - (a.runs.at(-1)?.result === "fail") || (a.pass_rate ?? 101) - (b.pass_rate ?? 101),
    slowest: (a, b) => (b.median ?? -1) - (a.median ?? -1),
  };
  const query = $("#repo-filter").value.trim().toLowerCase();
  const total = repos.length;
  if (query) repos = repos.filter(repo => repo.name.toLowerCase().includes(query));
  repos = [...repos].sort((a, b) => (sorters[sort] || sorters.name)(a, b) || sorters.name(a, b));
  const rows = repos.map(repo => {
    const row = el("div", "repo");
    if (!view.evalId && view.repo === repo.id) row.classList.add("current");
    const last = repo.runs.at(-1);
    const edge = {ok: "ok", fail: "fail", run: "run"}[last?.result] || "queued";
    row.style.setProperty("--edge", `var(--${edge})`);
    const metric = (value, label, tone) => {
      const node = el("span", "metric");
      node.append(el("b", null, value), el("span", null, label));
      if (tone) node.dataset.tone = tone;
      return node;
    };
    const rate = metric(repo.pass_rate == null ? "—" : `${repo.pass_rate}%`, "pass rate",
      repo.pass_rate == null ? "" : repo.pass_rate >= 90 ? "ok" : repo.pass_rate >= 50 ? "warn" : "fail");
    const median = metric(repo.median == null ? "—" : human(repo.median), "median");
    const bars = el("span", "bars");
    const longest = Math.max(1, ...repo.runs.map(run => run.duration || 0));
    for (const run of repo.runs) {
      view.runs.set(run.id, {...run, repo: repo.name, repo_id: repo.id, repo_url: repo.url});
      const bar = link(`#eval/${run.id}`, `bar-run r-${run.result}`);
      bar.dataset.run = run.id;
      bar.setAttribute("aria-label", `${run.commit.slice(0, 7)} ${STATE_LABEL[run.result] || run.result}`);
      bar.style.height = `${run.duration ? Math.max(4, Math.round(run.duration / longest * 30)) : run.result === "run" ? 30 : 4}px`;
      bars.append(bar);
    }
    const site = forge(repo.url);
    const id = el("span", "repo-id");
    // The repository opens its evaluations here; the forge link sits in the subtitle.
    const name = link(`#repo/${repo.id}`, "repo-name", repo.name);
    const sub = el("span", "repo-sub");
    if (last) {
      const commit = commitLink(last.commit, repo.url);
      sub.append(commit, " ", link(`#eval/${last.id}`, "plain", STATE_LABEL[last.result] || last.result), ` · ${ago(last.time)}`);
    }
    if (site) {
      if (last) sub.append(" · ");
      sub.append(external(site.base, "plain", /gitlab/.test(site.base) ? "GitLab ↗" : "GitHub ↗"));
    }
    id.append(name, sub);
    const ident = el("span", "repo-ident");
    ident.append(repoLogo(repo), id);
    row.append(ident, bars, median, rate);
    row.addEventListener("click", event => {
      if (!event.target.closest("a") && !getSelection()?.toString()) location.hash = `#repo/${repo.id}`;
    });
    return row;
  });
  $("#repo-filter-count").textContent = query ? `${repos.length} / ${total}` : "";
  $("#repo-list").replaceChildren(...(rows.length ? rows : [el("p", "empty", query ? `No repository matches “${query}”.` : "No repositories.")]));
}

// 12x12 stroke icons for the publish states: done, failed, skipped, running, waiting.
const EFFECT_ICON = {
  ok: "M2.5 6.5 5 9l4.5-5.5",
  fail: "M3 3l6 6M9 3 3 9",
  skip: "M6 1.5a4.5 4.5 0 1 1 0 9a4.5 4.5 0 1 1 0-9M2.8 9.2l6.4-6.4",
  run: "M6 1.5a4.5 4.5 0 1 1-4.5 4.5",
  wait: "M6 1.5a4.5 4.5 0 1 1 0 9a4.5 4.5 0 1 1 0-9M6 3.5V6l1.8 1.2",
};

function effectIcon(tone) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 12 12");
  svg.setAttribute("class", `effect-icon effect-icon-${tone}`);
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", EFFECT_ICON[tone]);
  svg.append(path);
  return svg;
}

const effectByKey = new Map();   // "commit|name" -> {effect, group}, for the chips' cards

function effectChips(effects, group) {
  const box = el("span", "effects");
  for (const effect of effects || []) {
    const state = effect.state.toLowerCase();
    const tone = /success|succeeded|done|published|ok/.test(state) ? "ok" : /fail|error/.test(state) ? "fail"
      : /skip/.test(state) ? "skip" : /run|progress/.test(state) ? "run" : /pend|queue|wait/.test(state) ? "wait" : "";
    const chip = el("span", "effect");
    chip.dataset.tone = tone;
    if (group) {
      effectByKey.set(`${group.commit}|${effect.name}`, {effect, group});
      chip.dataset.info = `effect|${group.commit}|${effect.name}`;
    } else chip.title = `${effect.name}: ${effect.state}`;
    // The state is an icon in front of the name; an unknown state keeps its word.
    if (EFFECT_ICON[tone]) chip.append(effectIcon(tone), effect.name);
    else chip.append(`${effect.name} · ${effect.state}`);
    box.append(chip);
  }
  return box;
}

function evaluationNote(evaluation) {
  if (evaluation.status === "pending" || evaluation.status === "running") {
    const done = evaluation.attrs_total ? ` · ${evaluation.attrs_done || 0}/${evaluation.attrs_total} attributes` : "";
    const note = el("span", "eval-note");
    const word = el("span", "working", "evaluating");
    // Cards are rebuilt on every update: start the dots in step with the clock so they keep going.
    word.style.setProperty("--phase", `-${Date.now() % 1400}ms`);
    note.append(word, done);
    return note;
  }
  if (evaluation.status === "cancelled" && !evaluation.error) return el("span", "eval-note", "cancelled · superseded by a newer push");
  if (evaluation.error) {
    const note = el("span", "eval-note");
    note.append(...linkify(evaluation.error));
    if (!evaluation.superseded_by) note.dataset.tone = "fail";
    return note;
  }
  return null;
}

// The jobsets of one folded line, each a link to its evaluation; hovering one lights up its card.
function jobsetNames(rows, detail = () => "") {
  const names = el("span", "jobset-names");
  rows.forEach((row, index) => {
    if (index) names.append(", ");
    const name = jobsetInfo(row.project_id, row.jobset, link(`#eval/${row.id}`, "jobset-name", row.jobset || "jobset"));
    name.dataset.eval = row.id;
    names.append(name);
    const more = detail(row);
    if (more) names.append(el("span", "muted", ` ${more}`));
  });
  return names;
}

function evaluatingLine(rows) {
  const row = el("div", "jobset-head");
  const word = el("span", "working", "evaluating");
  word.style.setProperty("--phase", `-${Date.now() % 1400}ms`);
  const note = el("span", "eval-note");
  note.append(word);
  row.append(note, jobsetNames(rows, evaluation =>
    evaluation.attrs_total ? `${evaluation.attrs_done || 0}/${evaluation.attrs_total}` : ""));
  return row;
}

function supersededLine(rows) {
  const row = el("div", "jobset-head");
  const newer = [...new Set(rows.map(evaluation => evaluation.superseded_by))].map(evaluationById);
  const commits = new Set(newer.map(evaluation => evaluation?.commit));
  const note = el("span", "eval-note");
  if (commits.size === 1 && newer[0]?.commit) {
    note.append("superseded by ", commitLink(newer[0].commit, newer[0].repo_url));
    note.dataset.peek = rows[0].superseded_by;
  } else note.append("superseded by newer pushes");
  row.append(note, jobsetNames(rows));
  return row;
}

function matrix(evaluation, target, filter, match) {
  const grid = el("div", "matrix");
  grid.setAttribute("role", "group");
  const c = evaluation.counts;
  grid.setAttribute("aria-label", `${evaluation.jobset || evaluation.commit.slice(0, 7)}: ${c.ok} of ${evaluation.jobs.length} jobs succeeded, ${c.fail} failed, ${c.run} running`);
  for (const job of evaluation.jobs) {
    if (match && !match(job)) continue;
    const cell = el("button", `cell s-${job.state}`);
    cell.type = "button";
    cell.dataset.build = job.id;
    cell.setAttribute("aria-label", `${job.name}, ${STATE_LABEL[job.state]}${job.warnings ? `, ${warningText(job.warnings)}` : ""}`);
    if (job.warnings) cell.classList.add("warned");
    if (job.id === target?.id) cell.classList.add("selected");
    if (!inFilter(job, filter)) cell.classList.add("dim");
    grid.append(cell);
  }
  return grid;
}

function countLink(group, state, ...content) {
  const node = link(`#eval/${group.id}/${state}`, "count", ...content);
  node.dataset.state = state;
  return node;
}

// A click on a card's empty space opens its evaluation; its squares, labels, links and
// filter keep their own clicks.
function openOnClick(card, group) {
  if (group.evaluations?.some(row => row.id === view.evalId)) return card;
  card.classList.add("clickable");
  card.addEventListener("keydown", event => {
    if (event.target === card && event.key === "Enter") location.hash = `#eval/${group.id}`;
  });
  card.addEventListener("click", event => {
    if (event.defaultPrevented || getSelection()?.toString()) return;
    if (event.target.closest("a, button, input, select, textarea, label, [data-forge], [data-info], [data-build], [data-run]")) return;
    location.hash = `#eval/${group.id}`;
  });
  return card;
}

function groupCard(group, effects, {target, filter} = {}) {
  const card = openOnClick(buildCard(group, effects, {target, filter}), group);
  card.dataset.key = group.key || group.id;
  // j/k focus the card itself; Tab stops once per card, on its selected or first square.
  card.tabIndex = -1;
  const cells = [...card.querySelectorAll(".matrix .cell")];
  for (const cell of cells) cell.tabIndex = -1;
  const entry = cells.find(cell => cell.classList.contains("selected")) || cells[0];
  if (entry) entry.tabIndex = 0;
  return card;
}

function buildCard(group, effects, {target, filter} = {}) {
  if (!filter && group.evaluations.every(row => row.status === "cancelled" && !row.jobs.length)) {
    const card = el("article", "eval compact");
    card.append(cardHead(group));
    const notes = el("span", "eval-note compact-note");
    for (const row of group.evaluations) {
      if (notes.childNodes.length) notes.append(" · ");
      notes.append(jobsetInfo(row.project_id, row.jobset), ": ", ...(row.error ? linkify(row.error) : ["superseded by a newer push"]));
    }
    card.append(notes);
    return card;
  }
  const card = el("article", "eval");
  if (group.key && group.key === loggedGroupKey(target)) {
    card.classList.add("logged");
  }
  if (view.peek && group.evaluations.some(row => row.id === view.peek)) card.classList.add("peek");
  card.append(cardHead(group));
  if (isDetail(group)) {
    card.classList.add("detail");
    const panel = commitPanel(group);
    if (panel) card.append(panel);
  }

  // Jobsets are named in the body, above their squares, not next to the branch in the header.
  const multiple = group.evaluations.length > 1;
  let lastRow = null;
  // Jobsets without builds that are still evaluating, or that a newer push replaced, say
  // the same thing each: fold them into one line instead of one line per jobset.
  const folded = new Set();
  if (multiple) {
    const quiet = evaluation => !evaluation.jobs.length && !(evaluation.error && !evaluation.superseded_by);
    const evaluating = group.evaluations.filter(row => quiet(row) && !row.superseded_by && (row.status === "pending" || row.status === "running"));
    const replaced = group.evaluations.filter(row => quiet(row) && row.superseded_by);
    for (const rows of [evaluating, replaced]) {
      if (rows.length > 1) rows.forEach(row => folded.add(row.id));
    }
    if (folded.has(evaluating[0]?.id)) {
      lastRow = evaluatingLine(evaluating);
      const section = el("div", "jobset folded");
      section.append(lastRow);
      card.append(section);
    }
  }
  for (const evaluation of group.evaluations) {
    if (folded.has(evaluation.id)) continue;
    const section = el("div", "jobset");
    section.dataset.eval = evaluation.id;
    // A newer push replaced this jobset's evaluation: grey it out.
    if (evaluation.superseded_by) section.classList.add("superseded");
    // One line per jobset: its name and counts, then its state ("evaluating…", superseded, errors).
    const row = el("div", "jobset-head");
    if (!multiple && evaluation.jobset && evaluation.jobset !== group.branch) {
      row.append(jobsetInfo(evaluation.project_id, evaluation.jobset, link(`#eval/${evaluation.id}`, "jobset-name", evaluation.jobset)));
    } else if (multiple) {
      const c = evaluation.counts;
      row.append(jobsetInfo(evaluation.project_id, evaluation.jobset, link(`#eval/${evaluation.id}`, "jobset-name", evaluation.jobset || "jobset")));
      if (evaluation.jobs.length) {
        row.append(el("span", "jobset-counts",
          `${c.ok}/${evaluation.jobs.length} ok${c.fail ? ` · ${c.fail} failed` : ""}${c.run ? ` · ${c.run} running` : ""}${c.queued ? ` · ${c.queued} queued` : ""}${c.held ? ` (${c.held} held)` : ""}`));
      }
    }
    const note = evaluationNote(evaluation);
    if (note) row.append(note);
    if (row.childNodes.length) {
      section.append(row);
      lastRow = row;
    }
    const match = jobMatcher(view.cardFilters.get(group.key));
    if (evaluation.jobs.length) {
      if (match && !evaluation.jobs.some(match)) section.append(el("span", "eval-note", "no matching jobs"));
      else section.append(matrix(evaluation, target, filter, match));
    }
    card.append(section);
  }
  const replaced = group.evaluations.filter(row => folded.has(row.id) && row.superseded_by);
  if (replaced.length) {
    lastRow = supersededLine(replaced);
    const section = el("div", "jobset folded superseded");
    section.append(lastRow);
    card.append(section);
  }

  if (!group.total) {
    // Where the footer shows the elapsed time: at the right, on the last jobset's line.
    const pending = el("span", "eval-note since-push");
    if (!group.finished) ticker(pending, group.time, " ago", "pushed ");
    if (pending.textContent) (lastRow || card.appendChild(el("div", "jobset-head"))).append(pending);
    return card;
  }
  const c = group.counts;
  const total = group.total || 1;
  const foot = el("div", "eval-foot");
  const progress = el("span", "progress");
  for (const [key, count] of [["ok", c.ok], ["fail", c.fail], ["run", c.run]]) {
    const part = el("i", `p-${key}`);
    part.style.width = `${100 * count / total}%`;
    progress.append(part);
  }
  const duration = el("span");
  if (group.finished) duration.textContent = human(group.duration);
  else {
    const first = Math.min(...group.jobs.map(job => job.started || Infinity));
    ticker(duration, Number.isFinite(first) ? first : group.time, " elapsed");
  }
  // The counts sit in one right-aligned group of fixed width: every bar is as wide.
  const stats = el("span", "eval-stats");
  stats.append(
    countLink(group, "ok", el("strong", null, String(c.ok)), `/${group.total} ok`),
    countLink(group, "fail", `${c.fail} failed`),
    countLink(group, "run", `${c.run} running`),
    countLink(group, "queued", `${c.queued} queued`),
    duration,
  );
  // Held builds wait for approval, not for a worker: say so next to the counts.
  if (c.held) {
    const held = countLink(group, "queued", el("span", "held-icon", "⏸"), `${c.held} held`);
    held.classList.add("held");
    held.title = `${c.held} queued build${c.held === 1 ? "" : "s"} wait for approval: pull requests run on the ARM and KVM runners only once approved`;
    stats.prepend(held);
  }
  // Only when some job warned: the fixed columns above stay as they are.
  if (c.warn) {
    const warned = countLink(group, "warn", warnIcon(), String(c.warn));
    warned.classList.add("warned");
    warned.title = `${c.warn} job${c.warn === 1 ? "" : "s"} logged warnings`;
    stats.prepend(warned);
  }
  foot.append(progress, stats, effectChips(effects[group.commit], group));
  foot.querySelector('[data-state="fail"]').classList.toggle("failed", c.fail > 0);
  card.append(foot);
  return card;
}

/* ---------- repository picker in the title ---------- */

const scopeMenu = el("div", "scope-menu");
scopeMenu.hidden = true;
scopeMenu.setAttribute("role", "dialog");
scopeMenu.setAttribute("aria-label", "Choose a repository");
const scopeInput = el("input");
scopeInput.type = "search";
scopeInput.placeholder = "find a repository…";
scopeInput.autocomplete = "off";
scopeInput.spellcheck = false;
scopeInput.setAttribute("aria-label", "Find a repository");
const scopeList = el("div", "scope-list");
scopeList.setAttribute("role", "listbox");
scopeMenu.append(scopeInput, scopeList);
document.body.append(scopeMenu);
const scope = {active: 0, options: [], anchor: "scope-button"};

// The picker of the page shown: evaluations filter by Circus project, effects by owner/repo.
function scopeCurrent() {
  if (scope.anchor === "log-job") return view.log.id;
  if (scope.anchor === "jobset-button") return view.jobset;
  return currentPage() === "effects" ? view.effectsRepo : view.repo;
}

// The builds of the evaluation (all its jobsets) that the log shows.
function logSiblings() {
  const id = view.log.id;
  if (!id) return [];
  if (id.startsWith("all:")) return followedGroup()?.jobs || [];
  const evaluation = view.jobs.get(id)?.evaluation;
  const group = [...visibleGroups(), ...boardGroups(), detailGroup()].find(entry => entry?.jobs?.some(job => job.id === id));
  return group?.jobs || evaluation?.jobs || [];
}

function scopeAnchor() {
  return document.getElementById(scope.anchor);
}

function scopeButton(label, id = "scope-button", repo = null) {
  const button = el("button", "scope-button");
  button.type = "button";
  button.id = id;
  const open = !scopeMenu.hidden && scope.anchor === id;
  button.setAttribute("aria-haspopup", "listbox");
  button.setAttribute("aria-expanded", String(open));
  const text = el("span", null, label);
  if (repo) withLogo(text, repo.name, repo.url);
  button.append(text);
  const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chevron.setAttribute("viewBox", "0 0 24 24");
  chevron.setAttribute("aria-hidden", "true");
  chevron.innerHTML = '<path d="m6 9 6 6 6-6"/>';
  button.append(chevron);
  button.addEventListener("click", event => {
    event.stopPropagation();
    if (scopeMenu.hidden || scope.anchor !== id) openScope(id);
    else closeScope();
  });
  if (open) requestAnimationFrame(placeScope);
  return button;
}

function effectResult(states) {
  if (states.some(state => state === "failed")) return "fail";
  if (states.some(state => state === "running" || state === "pending")) return "run";
  if (states.some(state => state === "success")) return "ok";
  return "skip";
}

function scopeOptions() {
  const query = scopeInput.value.trim().toLowerCase();
  if (scope.anchor === "log-job") {
    const group = followedGroup();
    const head = group?.jobs.length && !view.jobsFilter
      ? [{id: `all:${group.key || group.id}`, name: "All builds", search: "all builds", count: group.jobs.length, countTitle: "builds in this evaluation"}]
      : [];
    return head.concat(logSiblings().map(job => ({id: job.id, name: job.name, result: job.state, system: job.system,
      owner: [STATE_LABEL[job.state], job.started ? human(jobDuration(job)) : null].filter(Boolean).join(" · ")})))
      .filter(option => !query || option.name.toLowerCase().includes(query));
  }
  if (scope.anchor === "jobset-button") return jobsetOptions().filter(option => !query || option.name.toLowerCase().includes(query));
  if (currentPage() === "effects") {
    const repos = view.data?.effect_repos || [];
    const options = [{id: null, name: "All repositories", search: "all repositories", count: repos.reduce((sum, repo) => sum + repo.runs, 0)}];
    for (const repo of repos) {
      const [owner, name] = repo.repository.split("/");
      options.push({id: repo.repository, name, url: `https://github.com/${repo.repository}`, search: repo.repository.toLowerCase(), owner,
        result: effectResult(repo.states), time: repo.updated_at, count: repo.runs, countTitle: "publishing runs recorded"});
    }
    return options.filter(option => !query || option.search.includes(query));
  }
  const counts = new Map();
  for (const group of boardGroups()) counts.set(group.project_id, (counts.get(group.project_id) || 0) + 1);
  const repos = [...(view.data?.repos || [])].sort((a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: "base"}));
  const options = [{id: null, name: "All repositories", result: null, count: boardGroups().length}];
  for (const repo of repos) {
    options.push({id: repo.id, name: repo.name, url: repo.url, result: repo.runs.at(-1)?.result || "queued",
      time: repo.runs.at(-1)?.time, rate: repo.pass_rate, count: counts.get(repo.id) || 0});
  }
  return options.filter(option => !query || option.name.toLowerCase().includes(query));
}

function renderScope() {
  scope.options = scopeOptions();
  scope.active = Math.min(scope.active, Math.max(0, scope.options.length - 1));
  scopeList.replaceChildren(...(scope.options.length ? scope.options.map((option, index) => {
    const item = el("button", "scope-item");
    item.type = "button";
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", String(index === scope.active));
    if (option.id === scopeCurrent()) item.classList.add("current");
    const mark = el("span", option.id && !String(option.id).startsWith("all:") ? `mark s-${option.result}` : "mark all");
    const name = el("span", "scope-name", option.name);
    if (option.url) withLogo(name, option.name, option.url);
    if (option.icon) {
      name.prepend(refIcon(option.icon));
      name.classList.add("has-icon");
    }
    if (scope.anchor === "log-job") middleText(name, option.name);
    const meta = el("span", "scope-meta");
    if (option.id) {
      const parts = [option.owner, option.system ? systemLabel(option.system) : null, option.rate == null ? null : `${option.rate}%`, option.time ? ago(option.time) : null].filter(Boolean);
      meta.append(...parts.flatMap((part, index) => index ? [" · ", part] : [part]));
    }
    if (scope.anchor === "log-job") item.classList.add("build-item");
    const count = el("span", "scope-count", option.count ? String(option.count) : "");
    count.title = option.countTitle || "evaluations on the board";
    item.append(mark, name, meta, count);
    item.addEventListener("click", () => chooseScope(index));
    item.addEventListener("mousemove", () => {
      if (scope.active !== index) {
        scope.active = index;
        highlightScope();
      }
    });
    return item;
  }) : [el("div", "scope-empty", scope.anchor === "log-job" ? "No build matches." : scope.anchor === "jobset-button" ? "No jobset matches." : "No repository matches.")]));
}

function highlightScope() {
  scopeList.querySelectorAll(".scope-item").forEach((node, index) => node.setAttribute("aria-selected", String(index === scope.active)));
  scopeList.querySelectorAll(".scope-item")[scope.active]?.scrollIntoView({block: "nearest"});
}

function placeScope() {
  const button = scopeAnchor();
  if (!button) return closeScope();
  const box = button.getBoundingClientRect();
  // The build picker spans the log pane: derivation names are long.
  const pane = scope.anchor === "log-job" ? logSection.getBoundingClientRect() : null;
  const width = Math.min(pane ? Math.max(380, pane.width) : 380, innerWidth - 16);
  scopeMenu.style.width = `${width}px`;
  scopeMenu.style.left = `${Math.max(8, Math.min(pane ? pane.left : box.left, innerWidth - width - 8))}px`;
  scopeMenu.style.top = `${box.bottom + 6}px`;
  button.setAttribute("aria-expanded", "true");
}

function openScope(id = "scope-button") {
  hideTip();
  scope.anchor = id;
  scopeInput.value = "";
  const what = id === "log-job" ? "build" : id === "jobset-button" ? "jobset" : "repository";
  scopeInput.placeholder = `find a ${what}…`;
  scopeInput.setAttribute("aria-label", `Find a ${what}`);
  scopeMenu.setAttribute("aria-label", `Choose a ${what}`);
  scope.active = Math.max(0, scopeOptions().findIndex(option => option.id === scopeCurrent()));
  renderScope();
  scopeMenu.hidden = false;
  placeScope();
  highlightScope();
  scopeInput.focus({preventScroll: true});
}

function closeScope() {
  scopeMenu.hidden = true;
  scopeAnchor()?.setAttribute("aria-expanded", "false");
}

function chooseScope(index) {
  const option = scope.options[index];
  if (!option) return;
  closeScope();
  if (scope.anchor === "log-job") {
    if (String(option.id).startsWith("all:")) {
      view.follow = true;
      view.selected = null;
      if (location.hash.startsWith("#build/")) setHash(view.repo ? `#repo/${view.repo}` : "");
      render();
    } else tail(option.id);
    return;
  }
  if (scope.anchor === "jobset-button") return pickJobset(option.id);
  if (currentPage() === "effects") {
    location.hash = option.id ? `#effects/${option.id}` : "#effects";
    return;
  }
  if (location.hash.startsWith("#jobs") || location.hash.startsWith("#eval")) location.hash = option.id ? `#repo/${option.id}` : "#";
  else pickRepo(option.id);
}

scopeInput.addEventListener("input", () => { scope.active = 0; renderScope(); });
scopeInput.addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); scope.active = Math.min(scope.options.length - 1, scope.active + 1); highlightScope(); }
  if (event.key === "ArrowUp") { event.preventDefault(); scope.active = Math.max(0, scope.active - 1); highlightScope(); }
  if (event.key === "Enter") { event.preventDefault(); chooseScope(scope.active); }
  if (event.key === "Escape") { event.preventDefault(); closeScope(); scopeAnchor()?.focus(); }
});
document.addEventListener("click", event => {
  if (!scopeMenu.hidden && !scopeMenu.contains(event.target) && !event.target.closest(".scope-button, #log-job")) closeScope();
});
addEventListener("resize", () => { if (!scopeMenu.hidden) placeScope(); });
addEventListener("scroll", () => { if (!scopeMenu.hidden) placeScope(); }, {passive: true});

/* ---------- older evaluations: paging back, and a repository's own history ---------- */

view.older = {key: null, evaluations: [], offset: 0, more: true, loading: false, at: 0};

function olderKey() {
  return view.repo || "all";
}

async function loadOlder({reset = false} = {}) {
  const key = olderKey();
  const older = view.older;
  if (older.loading && older.key === key) return;
  if (reset || older.key !== key) {
    // A repository starts at its newest evaluation; all of Circus continues after the live list.
    // A refresh keeps showing the previous page until the new one arrives.
    view.older = {key, evaluations: older.key === key ? older.evaluations : [], effects: older.key === key ? older.effects : {},
      offset: view.repo ? 0 : (view.data?.evaluations.length || 0), more: true, loading: false, at: 0, replace: true};
  }
  const page = view.older;
  page.loading = true;  // the caller draws the loading state; only the result re-renders
  try {
    const query = new URLSearchParams({offset: String(page.offset), limit: "24"});
    if (view.repo) query.set("project", view.repo);
    const response = await fetch(`/board/older?${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (view.older !== page) return;
    if (page.replace) {
      page.evaluations = data.evaluations;
      page.replace = false;
    } else {
      const known = new Set(page.evaluations.map(row => row.id));
      page.evaluations.push(...data.evaluations.filter(row => !known.has(row.id)));
    }
    page.offset += data.evaluations.length;
    page.more = data.more;
    page.effects = {...(page.effects || {}), ...(data.effects || {})};
    page.error = null;
  } catch (error) {
    page.error = error.message;
  }
  page.loading = false;
  page.at = Date.now();
  render();
}

// The repository's evaluations on the board, live and paged back, before the jobset filter.
function repoEvaluations() {
  const live = (view.data?.evaluations || []).filter(row => !view.repo || row.project_id === view.repo);
  if (view.older.key !== olderKey()) return live;
  const ids = new Set(live.map(row => row.id));
  return [...live, ...view.older.evaluations.filter(row => !ids.has(row.id))]
    .sort((a, b) => (b.time || 0) - (a.time || 0));
}

function shownEvaluations() {
  const rows = repoEvaluations();
  return view.repo && view.jobset ? rows.filter(row => row.jobset === view.jobset) : rows;
}

// The jobset picker: the repository's jobsets, newest evaluation's state and how many are shown.
function jobsetOptions() {
  const rows = repoEvaluations();
  const names = new Set((view.data?.jobsets || []).filter(entry => entry.project_id === view.repo).map(entry => entry.jobset));
  for (const row of rows) if (row.jobset) names.add(row.jobset);
  const options = [{id: null, name: "All jobsets", count: rows.length, countTitle: "evaluations shown"}];
  for (const name of [...names].sort((a, b) => a.localeCompare(b))) {
    const mine = rows.filter(row => row.jobset === name);
    const last = mine[0];
    const result = !last ? "queued" : last.counts.fail ? "fail" : last.counts.run || last.counts.queued ? "run" : "ok";
    options.push({id: name, name, icon: "jobset", result, time: last?.time, count: mine.length, countTitle: "evaluations shown"});
  }
  return options;
}

function pickJobset(name) {
  view.jobset = name;
  view.follow = true;
  view.selected = null;
  setHash(`#repo/${view.repo}${name ? `/${encodeURIComponent(name)}` : ""}`);
  render();
}

/* ---------- evaluation list filter ---------- */

const EVAL_SHOW = [
  ["all", "All evaluations", "all"],
  ["evaluating", "Evaluating", "eval"],
  ["building", "Building", "run"],
  ["finished", "Finished", "ok"],
  ["failed", "Failed", "fail"],
];

function loadEvalFilter() {
  try {
    const saved = JSON.parse(localStorage.getItem("evalFilter") || "{}");
    // Superseded evaluations are hidden until the switch in the filter menu turns that off.
    return {hideSuperseded: saved.hideSuperseded ?? true, show: EVAL_SHOW.some(([key]) => key === saved.show) ? saved.show : "all"};
  } catch {
    return {hideSuperseded: true, show: "all"};
  }
}

view.listFilter = loadEvalFilter();

function saveEvalFilter() {
  try {
    localStorage.setItem("evalFilter", JSON.stringify(view.listFilter));
  } catch { /* the filter then lasts for this page only */ }
}

function filterActive() {
  return view.listFilter.hideSuperseded || view.listFilter.show !== "all";
}

function superseded(group) {
  return group.evaluations.every(row => row.superseded_by || (row.status === "cancelled" && !row.jobs.length));
}

function groupPhase(group) {
  if (group.evaluations.some(row => row.status === "pending" || row.status === "running")) return "evaluating";
  if (group.counts.run || group.counts.queued) return "building";
  return "finished";
}

function failedGroup(group) {
  return Boolean(group.counts.fail) || group.evaluations.some(row => row.status === "failed" || row.status === "timed_out" || row.error && !row.superseded_by);
}

function passesEvalFilter(group) {
  const {hideSuperseded, show} = view.listFilter;
  if (hideSuperseded && superseded(group)) return false;
  if (show === "failed") return failedGroup(group);
  if (show !== "all") return groupPhase(group) === show && !(show !== "evaluating" && superseded(group));
  return true;
}

// The funnel button and its menu; the evaluations list and the jobs list each fill it.
function filterButton(fill = renderFilterMenu, label = "Filter evaluations", active = view.listFilter.show !== "all") {
  const button = el("button", "filter-button");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-haspopup", "dialog");
  button.setAttribute("aria-expanded", String(Boolean(filterMenu.isConnected && !filterMenu.hidden)));
  // For evaluations, hiding superseded ones is the default: only a phase filter marks the button.
  if (active) button.classList.add("active");
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  icon.innerHTML = FILTER_ICON;
  button.append(icon);
  button.addEventListener("click", event => {
    event.stopPropagation();
    if (filterMenu.hidden) openFilterMenu(button, fill, label);
    else filterMenu.hidden = true;
  });
  return button;
}

const filterMenu = el("div", "filter-menu");
filterMenu.hidden = true;
filterMenu.setAttribute("role", "dialog");
filterMenu.setAttribute("aria-label", "Filter evaluations");
document.body.append(filterMenu);

function renderFilterMenu() {
  // Counts of the evaluations loaded, so each choice says what it would show.
  const groups = groupEvaluations(shownEvaluations());
  const visible = view.listFilter.hideSuperseded ? groups.filter(group => !superseded(group)) : groups;
  const count = {
    all: visible.length,
    evaluating: visible.filter(group => groupPhase(group) === "evaluating").length,
    building: visible.filter(group => groupPhase(group) === "building" && !superseded(group)).length,
    finished: visible.filter(group => groupPhase(group) === "finished" && !superseded(group)).length,
    failed: visible.filter(failedGroup).length,
  };
  const title = el("div", "filter-title", "Filter evaluations");
  const hide = el("label", "filter-toggle");
  const box = el("input");
  box.type = "checkbox";
  box.setAttribute("role", "switch");
  box.checked = view.listFilter.hideSuperseded;
  box.addEventListener("change", () => {
    view.listFilter.hideSuperseded = box.checked;
    saveEvalFilter();
    renderFilterMenu();
    render();
  });
  const text = el("span", "filter-toggle-text");
  text.append(el("span", null, "Hide superseded"), el("small", null, `replaced by a newer push · ${groups.filter(superseded).length}`));
  hide.append(text, box);
  const heading = el("div", "filter-heading", "Show");
  const options = EVAL_SHOW.map(([key, label, tone]) => {
    const option = el("label", "filter-choice");
    option.dataset.tone = tone;
    const radio = el("input");
    radio.type = "radio";
    radio.name = "eval-show";
    radio.value = key;
    radio.checked = view.listFilter.show === key;
    radio.addEventListener("change", () => {
      view.listFilter.show = key;
      saveEvalFilter();
      renderFilterMenu();
      render();
    });
    option.append(radio, el("span", "filter-mark"), el("span", "filter-label", label), el("span", "filter-count", String(count[key])));
    return option;
  });
  const reset = el("button", "filter-reset", "Clear filters");
  reset.type = "button";
  reset.disabled = !filterActive();
  reset.addEventListener("click", () => {
    view.listFilter = {hideSuperseded: false, show: "all"};
    saveEvalFilter();
    renderFilterMenu();
    render();
  });
  filterMenu.replaceChildren(title, hide, heading, ...options, reset);
}

function openFilterMenu(button, fill = renderFilterMenu, label = "Filter evaluations") {
  filterMenu.setAttribute("aria-label", label);
  fill();
  filterMenu.hidden = false;
  const box = button.getBoundingClientRect();
  filterMenu.style.maxHeight = `${Math.max(160, innerHeight - box.bottom - 16)}px`;
  const width = filterMenu.offsetWidth;
  filterMenu.style.left = `${Math.max(8, Math.min(box.left, innerWidth - width - 8))}px`;
  filterMenu.style.top = `${box.bottom + 6}px`;
  button.setAttribute("aria-expanded", "true");
  filterMenu.querySelector("input")?.focus({preventScroll: true});
}

document.addEventListener("click", event => {
  if (!filterMenu.hidden && !filterMenu.contains(event.target) && !event.target.closest(".filter-button")) filterMenu.hidden = true;
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !filterMenu.hidden) {
    filterMenu.hidden = true;
    document.querySelector(".filter-button")?.focus();
  }
});
addEventListener("scroll", () => { filterMenu.hidden = true; }, {passive: true});

// Cards whose data did not change are reused instead of rebuilt (hundreds of squares each).
const cardCache = new Map();   // group key -> {signature, node}

function cachedCard(group, effects, target) {
  const signature = JSON.stringify([
    group, effects[group.commit] ?? null, group.jobs.some(job => job.id === target?.id) ? target.id : null,
    loggedGroupKey(target) === group.key,
    view.cardFilters.get(group.key) ?? "", view.cardFilterOpen.has(group.key), ago(group.time),
    subjectOf(group).text, (view.data?.jobsets || []).length,
  ]);
  const cached = cardCache.get(group.key);
  if (cached?.signature === signature) return cached.node;
  const node = groupCard(group, effects, {target});
  cardCache.set(group.key, {signature, node});
  return node;
}

function pruneCards(groups) {
  const keep = new Set(groups.map(group => group.key));
  for (const key of cardCache.keys()) if (!keep.has(key)) cardCache.delete(key);
}

function renderBoard() {
  // A repository's view loads its own recent evaluations; the live list only covers the newest ones.
  // Refresh a repository's own list every 15 s while only its first page is shown.
  if (view.repo && view.older.key !== view.repo) loadOlder({reset: true});
  else if (view.repo && !view.older.loading && view.older.offset <= 24 && Date.now() - view.older.at > 15000) loadOlder({reset: true});
  const all = groupEvaluations(shownEvaluations());
  const groups = all.filter(passesEvalFilter);
  const repo = (view.data.repos || []).find(row => row.id === view.repo);
  const pickers = [scopeButton(repo ? repo.name : view.repo ? "filtered" : "all repositories", undefined, repo)];
  if (view.repo) {
    const jobset = scopeButton(view.jobset || "all jobsets", "jobset-button");
    jobset.classList.add("jobset-button");
    jobsetInfo(null, view.jobset || "all", jobset.firstChild);
    pickers.push(jobset);
  }
  $("#evals-title").replaceChildren("Evaluations ", ...pickers, filterButton());
  const target = currentTarget();
  const effects = {...(view.older.effects || {}), ...(view.data.effects || {})};
  const cards = groups.map(group => cachedCard(group, effects, target));
  pruneCards(groups);
  const page = view.older.key === olderKey() ? view.older : null;
  const loadingRepo = view.repo && page?.loading && !cards.length;
  const more = el("div", "load-more");
  // While a repository's first page loads, the empty-list note carries the only spinner.
  if (page?.loading) { if (!loadingRepo) more.append(loadingNote("Loading older evaluations…")); }
  else if (page && !page.more) more.append(el("span", "muted small", "That's all of them."));
  else {
    const button = el("button", "load-more-button", page?.error ? `Couldn't load (${page.error}); try again` : "Load older evaluations");
    button.type = "button";
    button.addEventListener("click", () => { loadOlder(); render(); });
    more.append(button);
  }
  let empty;
  if (loadingRepo) empty = loadingNote("Loading this repository's evaluations…");
  else if (all.length && filterActive()) {
    empty = el("div", "empty");
    const clear = el("button", "load-more-button", "Clear filters");
    clear.type = "button";
    clear.addEventListener("click", () => {
      view.listFilter = {hideSuperseded: false, show: "all"};
      saveEvalFilter();
      render();
    });
    empty.append(el("p", null, `None of the ${all.length} evaluations shown match the filter.`), clear);
  } else empty = el("p", "empty", view.jobset ? `No evaluations of the ${view.jobset} jobset.`
    : view.repo ? "No evaluations for this repository." : "No evaluations yet.");
  $("#evals").replaceChildren(...(cards.length ? cards : [empty]), more);
}

// The worker that ran a build, by machine id, from the builder sessions on the board
// (Circus lists them to admins; they include runners that have since disconnected).
let workerNames = {data: null, names: new Map()};
function workerById(machineId) {
  if (workerNames.data !== view.data) {
    workerNames = {data: view.data, names: new Map((view.data?.workers || []).filter(w => w.machine_id).map(w => [w.machine_id, w]))};
  }
  return workerNames.names.get(machineId) || null;
}

function workerName(machineId) {
  return workerById(machineId)?.name || null;
}

// circus-native-arm-3ffcfa5e27ff -> arm·3ffcfa, circus-5ea65b9b -> 5ea65b9b, rofl-16 -> rofl-16:
// the icon already tells GitHub runner, rworker VM and server apart.
function shortWorker(name) {
  const native = name.match(/^circus-native-(arm|kvm)-([0-9a-f]{6})/);
  if (native) return `${native[1]}·${native[2]}`;
  return name.match(/^(?:circus|rworker)-(.+)$/)?.[1] || name;
}

// Where a build ran: the worker's icon and short name, "cache" for an output that was
// substituted instead of built, nothing while it waits.
function workerBadge(job, {card = true} = {}) {
  const node = el("span", "job-worker");
  if (job.agent) {
    const name = workerName(job.agent);
    if (name) {
      node.append(platformIcon(name), el("span", "job-worker-name", shortWorker(name)));
      // Hover or click: the worker's card, with a link to it on the workers tab.
      if (card) node.dataset.info = `worker|${job.agent}`;
      else node.title = name;
    } else {
      node.append(el("span", "job-worker-name", job.agent.slice(0, 8)));
      node.title = `Worker ${job.agent} (not in the builder sessions Circus lists to you)`;
    }
  } else if (job.state === "ok" && !job.aggregate) {
    node.classList.add("cached");
    node.textContent = "cache";
    node.title = "Not built here: the output came from a binary cache or an earlier build";
  }
  return node;
}

function jobRow(job, evaluation, multiple, target, context = false) {
  const row = el("div", context ? "job-row with-context" : "job-row");
  row.dataset.job = job.id;
  if (job.id === target?.id) row.classList.add("selected");
  const pill = el("span", "pill", jobLabel(job));
  pill.dataset.state = job.state;
  if (dependencyFailed(job)) pill.dataset.dependency = "true";
  if (job.held && job.state === "queued") {
    pill.dataset.held = "";
    pill.title = `Waits for approval: pull requests run on the ${job.held.toUpperCase()} runners only once approved`;
  }
  const name = el("button", "job-name", job.name);
  name.type = "button";
  name.dataset.job = job.id;
  const main = el("span", "job-main");
  main.append(name);
  if (job.warnings) {
    const warned = el("span", "job-warn");
    warned.append(warnIcon(), String(job.warnings));
    warned.title = `${warningText(job.warnings)} in the log`;
    main.append(warned);
  }
  if (job.error) {
    const error = el("span", "job-error", plainText(job.error));
    error.title = plainText(job.error);
    main.append(error);
  }
  const duration = el("span", "job-duration");
  if (job.state === "run" && job.started) ticker(duration, job.started);
  else duration.textContent = job.started ? human(jobDuration(job)) : "—";
  // Circus recorded no log of its own when the output came from an earlier build or a
  // binary cache; the link then looks the log up there instead.
  const raw = link(`/builds/${job.id}/log`, job.log === false ? "job-log none" : "job-log", job.log === false ? "cache log ↗" : "raw ↗");
  raw.title = job.log === false
    ? "Circus has no log of its own: looks for the build that produced the output, then the binary cache"
    : "Open the full log in a new tab";
  raw.target = "_blank";
  raw.rel = "noopener";
  if (job.state === "queued") raw.hidden = true;
  const cells = [pill, main];
  if (context) {
    const commit = el("span", "job-commit");
    if (evaluation.commit) commit.append(commitLink(evaluation.commit, evaluation.repo_url));
    // Repository, jobset and system stack, one per line: the row is
    // several lines tall anyway, and none of them gets cut off.
    const where = el("span", "job-meta stacked");
    const lines = [withLogo(link(`#eval/${evaluation.id}`, "plain", evaluation.project || "evaluation"), evaluation.project, evaluation.repo_url)];
    if (evaluation.jobset) lines.push(jobsetInfo(evaluation.project_id, evaluation.jobset));
    if (job.system) lines.push(systemLabel(job.system));
    for (const part of lines) {
      const line = el("span", "job-meta-line");
      line.append(part);
      where.append(line);
    }
    cells.push(commit, where);
  } else {
    const meta = el("span", "job-meta");
    meta.append(...jobsetMeta(evaluation, multiple, job.system, false));
    cells.push(meta);
  }
  row.append(...cells, workerBadge(job), duration, raw);
  return row;
}

function renderDetail() {
  const group = detailGroup();
  if (!group) {
    loadDetail(view.evalId);
    const missing = view.detail?.id === view.evalId && view.detail.missing;
    $("#evals-title").replaceChildren("Evaluation");
    $("#evals").replaceChildren(link("#", "back", "← all evaluations"), el("p", "empty", missing ? "This evaluation was not found." : "Loading…"));
    return;
  }
  if (view.detail?.id === view.evalId && !view.data.evaluations.some(row => row.id === view.evalId)) loadDetail(view.evalId);
  const filter = view.evalFilter;
  const effects = view.detail?.id === view.evalId ? view.detail.effects : view.data.effects || {};
  // The card below names the repository and the commit: the title does not repeat them.
  $("#evals-title").replaceChildren("Evaluation");
  const target = currentTarget();
  const card = groupCard(group, effects, {target, filter});

  const tabs = el("nav", "filters");
  tabs.setAttribute("aria-label", "Filter jobs");
  for (const [key, label] of FILTERS) {
    const count = key === "all" ? group.total : group.counts[key];
    if (!count && key !== "all" && key !== filter) continue;
    const tab = link(`#eval/${group.id}/${key}`, "filter", `${label} `, el("b", null, String(count)));
    tab.dataset.state = key;
    if (key === filter) tab.setAttribute("aria-current", "true");
    tabs.append(tab);
  }
  // Held builds cannot be bumped: no worker may take them until they are released.
  const queued = group.evaluations.filter(evaluation => evaluation.counts.queued > (evaluation.counts.held || 0)).map(evaluation => evaluation.id);
  if (view.canBump && queued.length) {
    const button = bumpButton("evaluations", queued, "Bump queued to front", "filter bump");
    // Opened from a PR comment's bump link: bump right away, once. Drop /bump
    // from the address first so a reload or a shared link cannot bump again.
    if (view.evalBump) {
      view.evalBump = false;
      history.replaceState(null, "", location.hash.replace(/\/bump$/, ""));
      button.dataset.spotlight = "";
      button.addEventListener("animationend", () => delete button.dataset.spotlight, {once: true});
      requestAnimationFrame(() => {
        button.focus({preventScroll: false});
        button.click();
      });
    }
    tabs.append(button);
  } else if (view.evalBump && view.permissionsLoaded) {
    // The bump link found no button to point at: say why instead of showing nothing.
    view.evalBump = false;
    if (!queued.length) toast("Nothing is queued in this evaluation anymore", "info");
    else toast("Your Circus account may not bump builds", "failed");
  }

  const multiple = group.evaluations.length > 1;
  const list = el("div", "job-list");
  const order = {fail: 0, run: 1, queued: 2, skip: 3, ok: 4};
  const rows = group.evaluations
    .flatMap(evaluation => evaluation.jobs.map(job => ({job, evaluation})))
    .filter(({job}) => inFilter(job, filter))
    .filter(({job}) => !jobMatcher(view.cardFilters.get(group.key)) || jobMatcher(view.cardFilters.get(group.key))(job))
    .sort((a, b) => order[a.job.state] - order[b.job.state] || dependencyFailed(a.job) - dependencyFailed(b.job) || a.job.name.localeCompare(b.job.name));
  for (const {job, evaluation} of rows) list.append(jobRow(job, evaluation, multiple, target));
  if (!rows.length) list.append(el("p", "empty", `No ${FILTERS.find(([key]) => key === filter)[1]} jobs.`));

  const back = link(view.repo ? `#repo/${view.repo}` : "#", "back", "← all evaluations");
  const held = heldBanner(group);
  $("#evals").replaceChildren(...[back, card, held, tabs, list].filter(Boolean));
}

function bytes(value) {
  if (value == null) return null;
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value, unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
  return `${size.toFixed(size >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`;
}

function openBuild(entry) {
  // Jump to the build's evaluation with its log tailing.
  view.selected = entry.job.id;
  view.follow = false;
  view.keepSelection = true;
  logSection.dataset.open = "true";
  location.hash = `#eval/${entry.evaluation.id}`;
}

// Where a worker runs, from the names Circus Extras and rworker give them.
const SVG_NS = "http://www.w3.org/2000/svg";
const PLATFORMS = {
  github: {
    title: "GitHub Actions runner",
    view: "0 0 16 16",
    path: "M8 0c4.42 0 8 3.58 8 8a8.01 8.01 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82a7.5 7.5 0 0 0-4 0C4.49 3.1 3.82 3.32 3.82 3.32c-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A8 8 0 0 1 0 8c0-4.42 3.58-8 8-8Z",
  },
  openstack: {
    title: "OpenStack VM (rworker)",
    view: "0 0 24 24",
    path: "M18.575 9.29h5.418v5.42h-5.418zM0 9.29h5.419v5.42H0zm18.575 7.827a1.207 1.207 0 0 1-1.206 1.206H6.623a1.207 1.207 0 0 1-1.205-1.206v-.858H0v5.252a2.236 2.236 0 0 0 2.229 2.23h19.53A2.237 2.237 0 0 0 24 21.512V16.26h-5.425zM21.763.258H2.233a2.236 2.236 0 0 0-2.23 2.23V7.74h5.419v-.858a1.206 1.206 0 0 1 1.205-1.206h10.746a1.206 1.206 0 0 1 1.205 1.206v.858H24V2.487A2.237 2.237 0 0 0 21.763.258Z",
  },
  server: {
    title: "Long-lived build host",
    view: "0 0 24 24",
    stroke: true,
    path: "M4 4h16v6H4zM4 14h16v6H4zM8 7h.01M8 17h.01",
  },
};

function workerPlatform(name) {
  if (/^circus-native-(?:arm|kvm)-/.test(name)) return "github";
  if (/^(?:circus|rworker)-/.test(name)) return "openstack";
  return "server";
}

function platformIcon(name) {
  return kindIcon(workerPlatform(name));
}

function kindIcon(kind) {
  const spec = PLATFORMS[kind];
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", spec.view);
  svg.setAttribute("class", `platform platform-${kind}`);
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", spec.title);
  const title = document.createElementNS(SVG_NS, "title");
  title.textContent = spec.title;
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", spec.path);
  svg.append(title, path);
  return svg;
}

function workerTile(worker) {
  const item = el("div", "worker-item");
  if (worker.machine_id) {
    item.dataset.worker = worker.machine_id;
    if (worker.machine_id === view.workerId) item.classList.add("selected");
  }
  const row = el("div", "worker");
  const status = el("span", "worker-status", worker.jobs ? `${worker.jobs}/${worker.max_jobs} busy` : worker.status.toLowerCase());
  status.dataset.busy = String(worker.jobs > 0);
  const pips = el("span", "slots");
  for (let slot = 0; slot < Math.min(Math.max(worker.max_jobs, worker.jobs), 16); slot++) {
    const pip = el("i", slot < worker.jobs ? (slot < worker.max_jobs ? "on" : "on over") : null);
    // A busy slot is its build: hovering it opens the build's card (log, evaluation,
    // commit), a click opens the build, like the job's line below.
    const entry = slot < worker.jobs ? worker.running?.[slot] : null;
    if (entry) {
      pip.dataset.build = entry.job.id;
      pip.addEventListener("click", () => openBuild(entry));
    }
    else if (slot >= worker.jobs) pip.title = "free slot";
    pips.append(pip);
  }
  const name = el("span", "worker-id");
  const heading = el("span", "worker-heading");
  heading.append(platformIcon(worker.name), el("span", "worker-name", worker.name));
  name.append(heading);
  const facts = [];
  if (worker.load != null) facts.push(`load ${worker.load.toFixed(2)}${worker.cpus ? ` / ${worker.cpus} cpu` : ""}`);
  if (worker.mem_total) facts.push(`mem ${bytes(worker.mem_used)} / ${bytes(worker.mem_total)}`);
  if (worker.status === "offline" && worker.last_seen) facts.push(`seen ${ago(worker.last_seen)}`);
  if (facts.length) {
    // One span per fact: on phones each fact gets its own line (style.css).
    const line = el("span", "worker-facts");
    line.append(...facts.map(fact => el("span", "worker-fact", fact)));
    name.append(line);
  }
  row.append(name, systemLabel(worker.system, "worker-system"), pips, status);
  item.append(row);
  if (worker.running?.length) {
    const list = el("div", "worker-builds");
    for (const entry of worker.running) {
      const line = el("div", "worker-build");
      const jobLink = link(`#eval/${entry.evaluation.id}`, "worker-job", entry.job.name);
      jobLink.dataset.build = entry.job.id;
      jobLink.addEventListener("click", event => {
        event.preventDefault();
        openBuild(entry);
      });
      // Commit, repository and jobset each get a column of the list's
      // subgrid, so they line up across rows (style.css).
      const commit = el("span", "worker-build-meta worker-build-commit");
      if (entry.evaluation.commit) commit.append(commitLink(entry.evaluation.commit, entry.evaluation.repo_url));
      const project = el("span", "worker-build-meta worker-build-project");
      project.append(withLogo(link(`#eval/${entry.evaluation.id}`, "plain", entry.evaluation.project || "evaluation"), entry.evaluation.project, entry.evaluation.repo_url));
      const jobset = el("span", "worker-build-meta worker-build-jobset");
      if (entry.evaluation.jobset) jobset.append(jobsetInfo(entry.evaluation.project_id, entry.evaluation.jobset));
      const elapsed = el("span", "job-duration");
      if (entry.job.started) ticker(elapsed, entry.job.started);
      line.append(el("span", "worker-build-dot"), jobLink, commit, project, jobset, elapsed);
      list.append(line);
    }
    item.append(list);
  }
  return item;
}

const JOB_TABS = [["fail", "failed", "failed"], ["run", "running", "running"], ["queued", "queued", "queued"], ["ok", "succeeded", "succeeded"]];

async function loadJobs(state) {
  const current = view.jobList;
  if (current?.state === state && (current.loading || Date.now() - current.at < 5000)) return;
  view.jobList = {...(current?.state === state ? current : {state, jobs: []}), loading: true, at: Date.now()};
  try {
    const response = await fetch(`/board/jobs/${state}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (view.jobsFilter !== state) return;
    view.jobList = {...data, at: Date.now(), loading: false};
  } catch {
    view.jobList = {state, jobs: [], error: true, at: Date.now(), loading: false};
  }
  render();
}

// The jobs list can be narrowed by these; the choices and their counts come
// from the loaded jobs, each counted with the other facets applied.
const JOB_FACETS = [
  ["status", entry => jobStatusKey(entry.job)],
  ["project", entry => entry.evaluation.project || ""],
  ["jobset", entry => entry.evaluation.jobset || ""],
  ["system", entry => entry.job.system || ""],
];

function jobStatusKey(job) {
  return job.held && job.state === "queued" ? "held" : job.status || "";
}

function jobStatusName(key) {
  if (key === "held") return "held for approval";
  if (key === "pending") return "waiting for a worker";
  return key.replaceAll("_", " ");
}

function facetMatch(entry, except) {
  return JOB_FACETS.every(([key, value]) => key === except || !view.jobFacets[key] || value(entry) === view.jobFacets[key]);
}

const FACET_NAMES = {status: "Status", project: "Project", jobset: "Jobset", system: "System"};

function jobStatusTone(key) {
  if (key === "held") return "held";
  if (key === "pending") return "queued";
  if (key === "running") return "run";
  if (key === "succeeded") return "ok";
  return "fail";
}

// The jobs list's funnel menu: one section per facet with more than one value,
// each choice counted with the other facets applied.
function renderJobFilterMenu() {
  const rows = view.jobList?.state === view.jobsFilter ? view.jobList.jobs || [] : [];
  const sections = [];
  for (const [key, value] of JOB_FACETS) {
    const counts = new Map();
    let any = 0;
    for (const entry of rows) {
      if (!facetMatch(entry, key)) continue;
      any++;
      const found = value(entry);
      if (found) counts.set(found, (counts.get(found) || 0) + 1);
    }
    const chosen = view.jobFacets[key];
    if (chosen && !counts.has(chosen)) counts.set(chosen, 0);
    if (counts.size < 2 && !chosen) continue;  // nothing to choose between
    const named = found => key === "status" ? jobStatusName(found) : found;
    const choices = [["", `Any ${key}`, any, "all"],
      ...[...counts].sort((a, b) => named(a[0]).localeCompare(named(b[0]), undefined, {numeric: true}))
        .map(([found, count]) => [found, named(found), count, key === "status" ? jobStatusTone(found) : "plain"])];
    sections.push(el("div", "filter-heading", FACET_NAMES[key]));
    for (const [found, label, count, tone] of choices) {
      const option = el("label", "filter-choice");
      option.dataset.tone = tone;
      const radio = el("input");
      radio.type = "radio";
      radio.name = `job-${key}`;
      radio.value = found;
      radio.checked = (chosen || "") === found;
      radio.addEventListener("change", () => {
        view.jobFacets[key] = found || null;
        renderJobFilterMenu();
        render();
      });
      option.append(radio, el("span", "filter-mark"), el("span", "filter-label", label), el("span", "filter-count", fmt(count)));
      sections.push(option);
    }
  }
  if (!sections.length) sections.push(el("p", "filter-empty", "Nothing to filter: these jobs share one status, project, jobset and system."));
  const reset = el("button", "filter-reset", "Clear filters");
  reset.type = "button";
  reset.disabled = !jobFacetsActive();
  reset.addEventListener("click", () => {
    view.jobFacets = {};
    renderJobFilterMenu();
    render();
  });
  filterMenu.replaceChildren(el("div", "filter-title", "Filter jobs"), ...sections, reset);
}

function jobFacetsActive() {
  return Object.values(view.jobFacets).some(Boolean);
}

function renderJobs() {
  const filter = JOB_TABS.some(([key]) => key === view.jobsFilter) ? view.jobsFilter : "run";
  const totals = view.data?.totals || {};
  const counts = {fail: totals.failed, run: totals.running, queued: totals.queued, ok: totals.succeeded};
  const label = JOB_TABS.find(([key]) => key === filter)[1];
  // Statuses differ per tab; the other facets carry over.
  if (view.jobFacetsState !== filter) {
    view.jobFacets = {...view.jobFacets, status: null};
    view.jobFacetsState = filter;
  }
  loadJobs(filter);
  const listing = view.jobList?.state === filter ? view.jobList : null;
  $("#evals-title").replaceChildren("Jobs ", el("span", "muted", `· ${label} · across Circus`),
    filterButton(renderJobFilterMenu, "Filter jobs", jobFacetsActive()));
  const tabs = el("nav", "filters");
  tabs.setAttribute("aria-label", "Jobs by state");
  for (const [key, name] of JOB_TABS) {
    const tab = link(`#jobs/${key}`, "filter", `${name} `, el("b", null, fmt(counts[key])));
    if (key === "queued" && heldNow(totals)) {
      const held = el("span", "tab-held", ` · ${fmt(heldNow(totals))} held`);
      held.title = "Held for approval: pull requests run on the ARM/KVM runners only once approved";
      tab.append(held);
    }
    tab.dataset.state = key;
    if (key === filter) tab.setAttribute("aria-current", "true");
    tabs.append(tab);
  }
  const target = currentTarget();
  const list = el("div", "job-list");
  const loaded = listing?.jobs || [];
  const rows = loaded.filter(entry => facetMatch(entry));
  for (const {job, evaluation} of rows) list.append(jobRow(job, evaluation, true, target, true));
  if (!listing || (listing.loading && !loaded.length)) list.append(el("p", "empty", "Loading…"));
  else if (listing.error) list.append(el("p", "empty", "The job list is unavailable right now."));
  else if (!loaded.length) list.append(el("p", "empty", `No ${label} jobs.`));
  else if (!rows.length) list.append(el("p", "empty", `No ${label} jobs match these filters.`));
  const parts = [link("#", "back", "← all evaluations"), tabs];
  if (listing && listing.total > listing.shown) {
    parts.push(el("p", "list-note", `Showing the newest ${fmt(listing.shown)} of ${fmt(listing.total)} ${label} jobs`
      + (rows.length < loaded.length ? `, ${fmt(rows.length)} of them match.` : ".")));
  } else if (rows.length < loaded.length) {
    parts.push(el("p", "list-note", `${fmt(rows.length)} of ${fmt(loaded.length)} ${label} jobs match.`));
  }
  parts.push(list);
  $("#evals").replaceChildren(...parts);
}

function workerOffline(worker) {
  return worker.connected === false || (worker.connected == null && /offline|disconnected/i.test(worker.status));
}

// Online workers per pool, as platform icons with counts: autoscaled pools
// leave many offline workers behind, so "7/85 online" says little.
function poolSummary(workers) {
  const counts = {github: 0, openstack: 0, server: 0};
  for (const worker of workers) if (!workerOffline(worker)) counts[workerPlatform(worker.name)]++;
  const pools = Object.entries(counts).filter(([, n]) => n);
  if (!pools.length) return "no workers online";
  const line = el("span", "pools");
  line.title = pools.map(([kind, n]) => `${n} ${PLATFORMS[kind].title}`).join(", ") + " online";
  for (const [kind, n] of pools) {
    const pool = el("span", "pool");
    pool.append(`${n}×`, kindIcon(kind));
    line.append(pool);
  }
  return line;
}

function renderWorkers(workers) {
  const busy = workers.reduce((sum, worker) => sum + worker.jobs, 0);
  const offline = workerOffline;
  // Sorted by name only, so rows never jump around as jobs come and go.
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: "base", numeric: true});
  const online = workers.filter(worker => !offline(worker)).sort(byName);
  const away = workers.filter(offline).sort(byName);
  const slots = online.reduce((sum, worker) => sum + worker.max_jobs, 0);
  $("#workers-sum").textContent = `${online.length} online · ${busy}/${slots} slots busy`
    + (view.data.workers_complete === false ? " · Circus lists only some workers to non-admins" : "");
  $("#worker-list").replaceChildren(...(online.length ? online.map(workerTile) : [el("p", "empty", "No workers online.")]));
  const details = $("#workers-offline");
  details.hidden = !away.length;
  details.querySelector("summary").textContent = `${away.length} offline worker${away.length === 1 ? "" : "s"} (hidden)`;
  // A worker linked from a build (#workers/<machine id>) may be offline: show that section.
  if (view.workerId && away.some(worker => worker.machine_id === view.workerId)) details.open = true;
  if (details.open || !details.dataset.rendered) {
    $("#workers-offline-list").replaceChildren(...away.map(workerTile));
    details.dataset.rendered = "true";
  }
  // Scroll to it once per visit, not on every live refresh.
  if (view.workerId && view.workerScrolled !== view.workerId) {
    const tile = document.querySelector(`.worker-item[data-worker="${CSS.escape(view.workerId)}"]`);
    if (tile) {
      tile.scrollIntoView({block: "center", behavior: "smooth"});
      view.workerScrolled = view.workerId;
    }
  }
}

const EFFECT_STATE = {success: "ok", failed: "fail", running: "run", pending: "queued", skipped: "skip", dry_run: "skip"};
const EFFECT_LABEL = {success: "succeeded", failed: "failed", running: "running", pending: "pending", skipped: "skipped", dry_run: "dry run"};
const effectLogs = new Map();   // "commit/name" -> {open, text, at, loading}
const openPres = new Map();     // log elements kept across refreshes, so scrolling survives

async function loadEffectLog(key, force) {
  const entry = effectLogs.get(key);
  if (!entry || entry.loading || (!force && Date.now() - entry.at < 3000)) return;
  entry.loading = true;
  let retry = false;
  try {
    const response = await fetch(`/effects/${key}/log`, {cache: "no-store"});
    if (response.ok) entry.text = await response.text();
    else if (response.status === 404) entry.text = "No log was recorded for this effect.";
    else {
      // A restart or a proxy hiccup, not a missing log: say so and try again.
      entry.text = entry.text && !entry.failed ? entry.text : `Couldn't load the log (HTTP ${response.status}), retrying…`;
      retry = true;
    }
  } catch {
    entry.text = entry.text && !entry.failed ? entry.text : "Couldn't reach the dashboard, retrying…";
    retry = true;
  }
  entry.failed = retry;
  entry.at = Date.now();
  entry.loading = false;
  if (retry) setTimeout(() => { if (effectLogs.get(key)?.open) loadEffectLog(key, true); }, 4000);
  const pre = document.querySelector(`pre[data-effect-log="${key}"]`);
  if (pre) fillEffectLog(pre, entry.text);
}

function fillEffectLog(pre, text) {
  const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
  const lines = text.replace(/\n$/, "").split("\n").map(readable).filter(line => line != null);
  pre.replaceChildren(...lines.flatMap(line => [el("span", lineClass(line), line), "\n"]));
  if (atEnd || !pre.dataset.filled) pre.scrollTop = pre.scrollHeight;
  pre.dataset.filled = "true";
}

function effectRow(run, effect) {
  const state = EFFECT_STATE[effect.state] || "skip";
  const key = `${run.commit}/${effect.name}`;
  const row = el("div", "effect-row");
  const pill = el("span", "pill", EFFECT_LABEL[effect.state] || effect.state);
  pill.dataset.state = state;
  const main = el("span", "effect-main");
  main.append(el("span", "effect-name", effect.name));
  if (effect.message) main.append(el("span", "effect-message", effect.message));
  if (effect.after?.length) main.append(el("span", "effect-after", `after ${effect.after.join(", ")}`));
  const duration = el("span", "job-duration");
  if (effect.state === "running" && effect.started_at) ticker(duration, effect.started_at);
  else duration.textContent = effect.started_at && effect.finished_at ? human(effect.finished_at - effect.started_at) : "—";
  const when = el("span", "effect-when", effect.finished_at ? ago(effect.finished_at) : effect.started_at ? `started ${ago(effect.started_at)}` : "");
  const toggle = el("button", "effect-toggle", effectLogs.get(key)?.open ? "hide log" : "log");
  toggle.type = "button";
  toggle.disabled = !effect.log;
  toggle.title = effect.log ? "Show this effect's output" : "No output recorded (older runs and skipped effects have none)";
  toggle.addEventListener("click", () => {
    const entry = effectLogs.get(key) || {open: false, text: "", at: 0};
    entry.open = !entry.open;
    effectLogs.set(key, entry);
    renderEffects();
    if (entry.open) loadEffectLog(key, true);
  });
  row.append(pill, main, when, duration, toggle);
  const wrapper = el("div", "effect-item");
  wrapper.append(row);
  const entry = effectLogs.get(key);
  if (entry?.open) {
    let pre = openPres.get(key);
    if (!pre) {
      pre = el("pre", "effect-log");
      pre.dataset.effectLog = key;
      pre.tabIndex = 0;
      fillEffectLog(pre, entry.text || "loading…");
    }
    wrapper.append(pre);
    if (effect.state === "running") loadEffectLog(key, false);
  }
  return wrapper;
}

async function loadEffectRuns(repo) {
  view.effectRuns = {repo, runs: view.effectRuns?.repo === repo ? view.effectRuns.runs : null, at: Date.now(), loading: true};
  const entry = view.effectRuns;
  try {
    const query = new URLSearchParams({repository: repo, limit: "30"});
    const response = await fetch(`/effects?${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    entry.runs = await response.json();
    entry.error = null;
  } catch (error) {
    entry.error = error.message;
  }
  entry.loading = false;
  entry.at = Date.now();
  if (view.effectRuns === entry) renderEffects();
}

// The live board carries the newest runs of every repository; a filtered view loads more of its own.
function shownEffectRuns() {
  const live = view.data?.effect_runs || [];
  const repo = view.effectsRepo;
  if (!repo) return live;
  const stale = view.effectRuns?.repo !== repo || (!view.effectRuns.loading && Date.now() - view.effectRuns.at > 10000);
  if (stale) loadEffectRuns(repo);
  const byCommit = new Map();
  for (const run of view.effectRuns?.repo === repo ? view.effectRuns.runs || [] : []) byCommit.set(run.commit, run);
  for (const run of live) if (run.repository === repo) byCommit.set(run.commit, run);
  return [...byCommit.values()].sort((a, b) => b.updated_at - a.updated_at);
}

function renderEffects() {
  if (currentPage() !== "effects") return;
  const repo = view.effectsRepo;
  const runs = shownEffectRuns();
  $("#effects-title").replaceChildren("Effects ", scopeButton(repo ? repo.split("/").pop() : "all repositories", "effects-scope"));
  $("#effects-sub").textContent = repo
    ? `publishing after successful builds · ${repo} · last ${runs.length} commit${runs.length === 1 ? "" : "s"}`
    : "publishing after successful builds · last 10 commits";
  openPres.clear();
  for (const pre of document.querySelectorAll("pre[data-effect-log]")) openPres.set(pre.dataset.effectLog, pre);
  const cards = runs.map(run => {
    const card = el("article", "effect-card");
    const group = boardGroups().find(item => item.commit === run.commit);
    const repository = group?.repo_url || (run.repository ? `https://github.com/${run.repository}` : "");
    const head = el("div", "eval-head");
    const left = el("span", "head-left");
    const site = forge(repository);
    const name = group?.project || run.repository.split("/").pop() || "repository";
    // The repository tag filters this page to it, like it does on the evaluations.
    const tag = withLogo(run.repository ? link(`#effects/${run.repository}`, "repo-tag", name) : el("span", "repo-tag", name), name, repository);
    if (run.repository) tag.title = `Only ${run.repository}`;
    left.append(tag);
    const subject = group ? subjectOf(group) : null;
    if (group) left.append(link(`#eval/${group.id}`, "subject plain", subject.text));
    const counts = {};
    for (const effect of run.effects) counts[effect.state] = (counts[effect.state] || 0) + 1;
    left.append(el("span", "effect-summary", Object.entries(counts).map(([state, count]) => `${count} ${EFFECT_LABEL[state] || state}`).join(" · ")));
    const right = el("span", "head-right");
    if (run.dry_run) right.append(el("span", "pill", "dry run"));
    if (run.branch) right.append(whereLink({repo_url: repository, branch: run.branch}));
    right.append(commitLink(run.commit, repository), el("span", "eval-meta", ago(run.updated_at)));
    head.append(left, right);
    const list = el("div", "effect-list");
    // Only failed and running effects, and any with an open log, need a row each; the
    // others (succeeded, skipped, still waiting) fold into one line.
    const quiet = effect => ["success", "skipped", "dry_run", "pending"].includes(effect.state) && !effectLogs.get(`${run.commit}/${effect.name}`)?.open;
    const folded = run.effects.filter(quiet);
    const open = view.effectsOpen.has(run.commit) || folded.length < 3;
    list.append(...run.effects.filter(effect => open || !quiet(effect)).map(effect => effectRow(run, effect)));
    if (folded.length >= 3) {
      const toggle = el("button", "effect-fold");
      toggle.type = "button";
      toggle.setAttribute("aria-expanded", String(open));
      const states = {};
      for (const effect of folded) states[effect.state] = (states[effect.state] || 0) + 1;
      const summary = Object.entries(states).map(([state, count]) => `${count} ${EFFECT_LABEL[state] || state}`).join(" · ");
      toggle.append(open ? "show fewer" : `${summary}: ${folded.map(effect => effect.name).join(", ")}`);
      toggle.addEventListener("click", () => {
        if (!view.effectsOpen.delete(run.commit)) view.effectsOpen.add(run.commit);
        renderEffects();
      });
      list.append(toggle);
    }
    card.append(head, list);
    return card;
  });
  const loading = repo && view.effectRuns?.repo === repo && view.effectRuns.runs == null;
  const empty = loading ? loadingNote("Loading this repository's publishing runs…")
    : el("p", "empty", repo ? `No publishing runs recorded for ${repo}.` : "No publishing runs recorded.");
  $("#effect-list").replaceChildren(...(cards.length ? cards : [empty]));
}

const PAGES = ["repos", "workers", "effects"];

function currentPage() {
  const page = location.hash.slice(1).split("/")[0];
  return PAGES.includes(page) ? page : "evals";
}

function markNav() {
  const current = currentPage();
  const changed = document.body.dataset.page !== current;
  document.body.dataset.page = current;
  // The view inside the page: "eval" and "jobs" pages leave the lifetime totals out.
  document.body.dataset.view = location.hash.slice(1).split("/")[0];
  if (changed && view.data) {
    if (current === "effects") renderEffects();
    else if (current === "repos") renderRepos(view.data.repos);
    else if (current === "workers") renderWorkers(view.data.workers);
  }
  for (const anchor of document.querySelectorAll(".nav a")) {
    if (anchor.dataset.nav === current) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  }
}

function indexJobs() {
  view.jobs.clear();
  const evaluations = [...(view.data?.evaluations || [])];
  if (view.detail?.id === view.evalId) evaluations.push(...view.detail.evaluations);
  if (view.older.key === olderKey()) evaluations.push(...view.older.evaluations);
  for (const evaluation of evaluations) {
    for (const job of evaluation.jobs) if (!view.jobs.has(job.id)) view.jobs.set(job.id, {job, evaluation});
  }
  for (const worker of view.data?.workers || []) {
    for (const entry of worker.running || []) if (!view.jobs.has(entry.job.id)) view.jobs.set(entry.job.id, entry);
  }
  if (view.jobsFilter && view.jobList?.state === view.jobsFilter) {
    for (const entry of view.jobList.jobs || []) if (!view.jobs.has(entry.job.id)) view.jobs.set(entry.job.id, entry);
  }
}

function loadingNote(text) {
  const note = el("div", "loading");
  note.append(el("span", "spinner"), el("span", null, text));
  return note;
}

// A view that fails to draw says so instead of leaving the old one up.
function guarded(draw) {
  try {
    draw();
  } catch (error) {
    console.error(error);
    $("#evals").replaceChildren(link("#", "back", "← all evaluations"),
      el("p", "empty", `This view could not be drawn (${error.message}). Reload the page to pick up the latest dashboard.`));
  }
}

function renderLoading() {
  const page = currentPage();
  document.body.dataset.page = page;
  markNav();
  const what = view.evalId ? `evaluation ${view.evalId.slice(0, 8)}…`
    : view.jobsFilter ? "jobs" : view.repo ? "this repository's evaluations" : "the latest evaluations";
  if (view.signedOut) return;
  if (page === "evals") {
    $("#evals").replaceChildren(loadingNote(`Loading ${what} from Circus…`), ...[0, 1, 2].map(() => el("div", "eval skeleton")));
  }
  $("#worker-list").replaceChildren(loadingNote("Loading workers…"));
  $("#effect-list").replaceChildren(loadingNote("Loading publishing runs…"));
  $("#repo-list").replaceChildren(loadingNote("Loading repositories…"));
}

function render() {
  requestAnimationFrame(fitLog);
  requestAnimationFrame(syncLive);
  const data = view.data;
  // Without the board yet, a click still lands somewhere: the jobs list loads
  // on its own, everything else says it is waiting for Circus.
  if (!data) {
    if (view.jobsFilter) guarded(renderJobs);
    else renderLoading();
    markNav();
    settleIn();
    return;
  }
  const active = document.activeElement;
  const focused = focusKey(active);
  const typing = active?.dataset?.cardFilter
    ? {key: active.dataset.cardFilter, start: active.selectionStart, end: active.selectionEnd}
    : null;
  guarded(renderPage);
  // A live update rebuilt (or re-inserted) the focused square or card: focus it again.
  if (focused && document.activeElement !== active) {
    // Quietly: no hover card pops up again for a square the viewer already looked at.
    view.refocusing = true;
    document.querySelector(focused)?.focus({preventScroll: true});
    view.refocusing = false;
  }
  if (typing) {
    const input = [...document.querySelectorAll("input[data-card-filter]")].find(node => node.dataset.cardFilter === typing.key);
    if (input) {
      input.focus({preventScroll: true});
      input.setSelectionRange(typing.start, typing.end);
    }
  }
}

function renderPage() {
  const data = view.data;
  if (!scopeMenu.hidden) renderScope();
  indexJobs();
  renderTotals(data.totals);
  // Only the page on screen: the board updates every few seconds, and rebuilding the
  // hidden pages too made Firefox stall. markNav draws a page when it is opened.
  const page = currentPage();
  if (page === "repos") renderRepos(data.repos);
  else if (page === "workers") renderWorkers(data.workers);
  else if (page === "effects") renderEffects();
  else if (view.evalId) renderDetail();
  else if (view.jobsFilter) renderJobs();
  else renderBoard();
  markNav();
  syncLog();
  refreshTip();
  settleIn();
}

// Fade the content in when the view changes, not when a poll re-renders it.
const calm = matchMedia("(prefers-reduced-motion: reduce)");
function settleIn() {
  const route = [currentPage(), view.evalId, view.jobsFilter, view.repo, view.jobset, view.effectsRepo].join("|");
  const changed = view.route !== undefined && view.route !== route;
  view.route = route;
  if (!changed || calm.matches) return;
  const target = currentPage() === "evals" ? $("#evals") : $("main");
  target?.animate([{opacity: 0, transform: "translateY(6px)"}, {opacity: 1, transform: "none"}],
                  {duration: 220, easing: "cubic-bezier(.2, .7, .3, 1)"});
}

function pickRepo(id) {
  view.repo = id;
  view.jobset = null;
  view.evalId = null;
  // The log follows the new scope instead of keeping a build of another repository.
  view.follow = true;
  view.selected = null;
  setHash(id ? `#repo/${id}` : "");
  render();
}

/* ---------- log panel ---------- */

function visibleGroups() {
  if (view.evalId) {
    const group = detailGroup();
    return group ? [group] : [];
  }
  if (view.jobsFilter) {
    const jobs = (view.jobList?.state === view.jobsFilter ? view.jobList.jobs : []).map(entry => entry.job);
    return [{jobs}];
  }
  return groupEvaluations(shownEvaluations()).filter(passesEvalFilter);
}

function currentTarget() {
  if (!view.follow && view.selected) {
    return view.jobs.get(view.selected)?.job || view.extra.get(view.selected) || {id: view.selected, name: "loading…", state: "queued"};
  }
  // A list of failed or running builds follows its first entry. Elsewhere no square is
  // selected and the log pane shows all builds of the top evaluation together.
  if (view.jobsFilter && !view.evalId) {
    const pool = visibleGroups()[0]?.jobs || [];
    return pool.find(job => job.state === "run") || pool.find(job => job.state !== "queued") || pool[0] || null;
  }
  return null;
}

function followedGroup() {
  // The newest evaluation that has builds; ones still evaluating have nothing to show yet.
  if (view.jobsFilter && !view.evalId) return null;
  return visibleGroups().find(group => group.jobs.length) || null;
}

// The card whose builds the log pane shows: the selected square's, else the followed one.
function loggedGroupKey(target) {
  if (target) {
    const evaluation = view.jobs.get(target.id)?.evaluation;
    const group = evaluation && boardGroups().find(entry => entry.evaluations.some(row => row.id === evaluation.id));
    return group?.key || null;
  }
  return followedGroup()?.key || null;
}

function waitingText() {
  const top = visibleGroups()[0];
  if (top && !view.jobsFilter) {
    const name = `${top.project || "this repository"} ${String(top.commit || "").slice(0, 7)}`.trim();
    return top.total ? `Nothing to show for ${name} with this filter.` : `Waiting for ${name} to finish evaluating…`;
  }
  if (view.repo) {
    const repo = (view.data?.repos || []).find(entry => entry.id === view.repo);
    return `Waiting for the first build of ${repo?.name || "this repository"}…`;
  }
  return "Waiting for builds…";
}

async function loadExtra(id) {
  if (view.extra.has(id)) return;
  view.extra.set(id, {id, name: "loading…", state: "queued"});
  try {
    const response = await fetch(`/builds/${id}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const build = await response.json();
    const state = {succeeded: "ok", running: "run", pending: "queued", cancelled: "skip", aborted: "skip"}[build.status] || "fail";
    const epoch = value => value ? Date.parse(value) / 1000 : null;
    view.extra.set(id, {id, name: build.job_name, status: build.status, state, system: build.system || "",
      started: epoch(build.started_at), completed: epoch(build.completed_at), error: build.error_message || ""});
  } catch {
    view.extra.set(id, {id, name: "build not found", state: "skip"});
  }
  syncLog();
}

async function offerRootLog(job) {
  const id = job.id;
  const evaluation = view.jobs.get(job.id)?.evaluation;
  const root = rootFailure(job, evaluation);
  const dependency = plainError(job).match(DEPENDENCY)?.[1] || "a dependency";
  const banner = el("div", "log-banner");
  banner.append(el("strong", null, "This build never ran"), ` — ${dependency} failed first, so it has no log of its own.`);
  if (!root.job) {
    banner.append(el("br"), `The failing dependency${root.name ? ` (${root.name})` : ""} is not part of this evaluation's jobs.`);
    flushLines();
    logBody.prepend(banner);
    return;
  }
  const chain = root.hops > 1 ? ` (${root.hops} steps down the dependency chain)` : "";
  const shown = el("div", "log-banner-shown");
  shown.append("Showing the log of the root cause", chain, ": ", el("code", null, root.job.name));
  const open = el("button", "tip-action", "Open that job");
  open.type = "button";
  open.addEventListener("click", () => tail(root.job.id));
  banner.append(shown, open);
  logBody.replaceChildren(banner);
  view.log.lines = 0;
  $("#log-raw").href = `/builds/${root.job.id}/log`;
  $("#log-raw").hidden = false;
  try {
    const response = await fetch(`/builds/${root.job.id}/log`, {cache: "no-store"});
    if (view.log.id !== id) return;
    const text = response.ok ? await response.text() : "The root cause's log is unavailable too.";
    appendLines(text.replace(/\n$/, "").split("\n").slice(-MAX_LOG_LINES));
    logBody.scrollTop = logBody.scrollHeight;
  } catch {
    if (view.log.id === id) statusLines(["The root cause's log is unavailable right now."]);
  }
}

function lineClass(text) {
  if (/\berror\b|failed|FAILED|panicked/.test(text)) return "l-err";
  if (/\bwarning\b/i.test(text)) return "l-warn";
  if (/test result: ok|succeeded|\bpassed\b/.test(text)) return "l-ok";
  if (/^running phase|^(building|evaluating) /.test(text)) return "l-step";
  if (/^copying path|^substitut|^post-installation|^shrinking|^patching|^checking for references/.test(text)) return "l-dim";
  return null;
}

const ANSI = /\u001b\[[0-9;?]*[ -\/]*[@-~]/g;

function readable(line) {
  if (!line.startsWith("@nix ")) return line.replace(ANSI, "");
  try {
    const event = JSON.parse(line.slice(5));
    const text = event.action === "msg" ? event.msg
      : event.action === "result" && event.type === 101 ? event.fields?.[0]
      : event.action === "start" ? event.text
      : null;
    return text ? String(text).replace(ANSI, "") : null;
  } catch {
    return line.replace(ANSI, "");
  }
}

const PREFIX_HUES = [210, 150, 35, 280, 0, 180, 95, 320];

function prefixHue(label) {
  let hash = 0;
  for (const char of label) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return PREFIX_HUES[hash % PREFIX_HUES.length];
}

// A message about the log rather than a line of it: shown in italics.
function statusLines(lines, label = null) {
  appendLines(lines, label, true);
}

// Lines are queued and written once per frame: a live stream sends many small messages,
// and writing each one forced a layout of the whole log (Firefox stalled, maximized most).
let pendingLines = [];
let pendingCount = 0;
let flushQueued = false;

function appendLines(lines, label = null, status = false) {
  lines = lines.map(readable).filter(line => line != null && line !== "");
  if (!lines.length) return;
  pendingLines.push({lines, label, status});
  pendingCount += lines.length;
  // A hidden tab runs no frames: keep only what the log could show anyway.
  while (pendingCount > MAX_LOG_LINES && pendingLines.length > 1) pendingCount -= pendingLines.shift().lines.length;
  if (!flushQueued) {
    flushQueued = true;
    requestAnimationFrame(flushLines);
  }
}

// Store hashes are long and say little: show "/nix/store/…-name". The hash stays in the
// text (hidden, not removed), so copying a line still copies the whole path.
const STORE_HASH = /(\/nix\/store\/[0-9a-z]{32})(?=-)/g;

function storePaths(text) {
  const parts = [];
  let last = 0;
  for (const match of text.matchAll(STORE_HASH)) {
    parts.push(text.slice(last, match.index));
    const hash = el("span", "store-hash", match[1]);
    hash.title = match[1];
    parts.push(hash);
    last = match.index + match[0].length;
  }
  parts.push(text.slice(last));
  return parts.filter(part => part !== "");
}

function flushLines() {
  flushQueued = false;
  if (!pendingLines.length) return;
  const batch = pendingLines;
  pendingLines = [];
  pendingCount = 0;
  const atEnd = logBody.scrollTop + logBody.clientHeight >= logBody.scrollHeight - 24;
  const cursor = logBody.querySelector(".cursor");
  const fragment = document.createDocumentFragment();
  for (const {lines, label, status} of batch) {
    for (const text of lines.slice(-MAX_LOG_LINES)) {
      // Several builds in one log: name the build once when the lines switch to it,
      // not in front of every line, so the lines keep the narrow pane's width.
      if (label && label !== view.log.label) {
        view.log.label = label;
        const prefix = el("span", "log-prefix", `▸ ${label}`);
        prefix.style.color = `hsl(${prefixHue(label)} 60% 68%)`;
        fragment.append(prefix, "\n");
        view.log.lines++;
      }
      const line = el("span", status ? "l-status" : lineClass(text));
      line.append(...storePaths(text));
      fragment.append(line, "\n");
      view.log.lines++;
    }
  }
  logBody.insertBefore(fragment, cursor);
  trimLog(cursor);
  if (atEnd) logBody.scrollTop = logBody.scrollHeight;
  if (view.log.warnFor && view.log.warnFor === view.log.id && firstWarning()) view.log.warnFor = null;
}

// Drop the oldest whole lines beyond MAX_LOG_LINES in one range deletion.
function trimLog(cursor) {
  let excess = view.log.lines - MAX_LOG_LINES;
  if (excess <= 0) return;
  let node = logBody.firstChild;
  let last = null;
  while (node && node !== cursor && excess > 0) {
    if (node.nodeType === Node.TEXT_NODE && node.data.endsWith("\n")) {
      excess--;
      view.log.lines--;
    }
    last = node;
    node = node.nextSibling;
  }
  if (!last) return;
  const range = document.createRange();
  range.setStartBefore(logBody.firstChild);
  range.setEndAfter(last);
  range.deleteContents();
}

function resetLog(withCursor) {
  pendingLines = [];   // queued lines belong to the log being replaced
  pendingCount = 0;
  view.log.stream?.close();
  view.log.stream = null;
  for (const stream of view.log.all?.streams.values() || []) stream.close();
  view.log.all = null;
  view.log.lines = 0;
  view.log.label = null;
  logBody.replaceChildren();
  if (withCursor) logBody.append(el("span", "cursor", "▌"));
}

async function openLog(job) {
  view.log.id = job.id;
  view.log.state = job.state;
  const raw = $("#log-raw");
  raw.href = `/builds/${job.id}/log`;
  raw.hidden = job.state === "queued";
  if (job.state === "run") {
    resetLog(true);
    const stream = new EventSource(`/builds/${job.id}/log/stream`);
    view.log.stream = stream;
    stream.onmessage = ({data}) => appendLines(data.split("\n"));
    stream.addEventListener("done", () => {
      stream.close();
      logBody.querySelector(".cursor")?.remove();
    });
    stream.onerror = () => {
      stream.close();
      if (view.log.stream === stream) {
        view.log.stream = null;
        logBody.querySelector(".cursor")?.remove();
        statusLines(["— live log disconnected; select the job again to reconnect —"]);
      }
    };
    return;
  }
  resetLog(false);
  if (job.state === "queued") {
    statusLines(job.held
      ? [`held: this pull request is not approved for the ${job.held.toUpperCase()} runners.`,
        "It starts once the pull request is approved, or a maintainer approves this commit with “Approve and build” on its evaluation."]
      : [`waiting for a ${job.system || "matching"} worker…`]);
    return;
  }
  const id = job.id;
  // The board already knows this build has no log: go straight to the producer's.
  if (job.log === false) return offerProducerLog(job);
  try {
    const response = await fetch(`/builds/${id}/log`, {cache: "no-store"});
    if (view.log.id !== id) return;
    if (!response.ok) return offerProducerLog(job);
    const text = await response.text();
    if (!text.trim()) return offerProducerLog(job);
    appendLines(text.replace(/\n$/, "").split("\n").slice(-MAX_LOG_LINES));
    logBody.scrollTop = logBody.scrollHeight;
  } catch {
    if (view.log.id === id) statusLines(["No log available."]);
  }
}

// A build substituted from the cache has no log; offer the one of the build that produced it.
async function offerProducerLog(job) {
  const id = job.id;
  if (dependencyFailed(job)) return offerRootLog(job);
  statusLines([job.started && job.completed && job.completed - job.started < 5
    ? "No log: this build's output came straight from the cache."
    : "No log was recorded for this build."]);
  let source = null;
  try {
    const response = await fetch(`/board/builds/${id}/log-source`, {cache: "no-store"});
    if (response.ok) source = await response.json();
  } catch { /* lookup is best effort */ }
  if (view.log.id !== id) return;
  if (!source || source.id === id) {
    statusLines(["No earlier build of this job has a log either."]);
    return;
  }
  const note = el("span", "log-offer");
  const label = source.kind === "same_derivation"
    ? `The build that produced this output (${STATE_LABEL[source.state] || source.status}${source.completed ? `, ${ago(source.completed)}` : ""}) has one.`
    : `An earlier build of this job (a different derivation, ${STATE_LABEL[source.state] || source.status}${source.completed ? `, ${ago(source.completed)}` : ""}) has one.`;
  const button = el("button", "tip-action", "Show that log");
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const response = await fetch(`/builds/${source.id}/log`, {cache: "no-store"});
      if (view.log.id !== id) return;
      resetLog(false);
      statusLines([`— log of build ${source.id}${source.kind === "same_derivation" ? ", which produced this output" : ", same job, different derivation"} —`]);
      appendLines((response.ok ? await response.text() : "That log is unavailable.").replace(/\n$/, "").split("\n").slice(-MAX_LOG_LINES));
      logBody.scrollTop = logBody.scrollHeight;
      $("#log-raw").href = `/builds/${source.id}/log`;
      $("#log-raw").hidden = false;
    } catch {
      button.disabled = false;
    }
  });
  const links = el("span", "log-offer-actions");
  links.append(button);
  if (source.evaluation_id) links.append(link(`#eval/${source.evaluation_id}`, "tip-action", "Its evaluation"));
  note.append(label, links);
  flushLines();
  logBody.append(note);
}

function logMeta(job, owner) {
  const meta = $("#log-meta");
  const parts = [];
  if (owner) {
    const commit = commitLink(owner.commit, owner.repo_url);
    parts.push(commit, " ", repoInfo(withLogo(link(`#eval/${owner.id}`, "plain", owner.project || "evaluation"), owner.project, owner.repo_url), owner.project_id));
    if (owner.jobset) parts.push(" · ", jobsetInfo(owner.project_id, owner.jobset, link(`#eval/${owner.id}`, "plain", owner.jobset)));
  }
  if (job.system) parts.push(" · ", systemLabel(job.system));
  // The state is the dot's colour (and its title), not repeated here.
  const dot = $("#log-dot");
  dot.title = STATE_LABEL[job.state] || job.state;
  dot.setAttribute("aria-label", dot.title);
  dot.removeAttribute("aria-hidden");
  const duration = el("span");
  if (job.state === "run" && job.started) ticker(duration, job.started);
  else if (job.started) duration.textContent = human(jobDuration(job));
  if (job.started) parts.push(" · ", duration);
  if (job.warnings) {
    const jump = el("button", "log-warn");
    jump.type = "button";
    jump.append(warnIcon(), warningText(job.warnings));
    jump.title = "Jump to the next warning";
    jump.addEventListener("click", nextWarning);
    parts.push(" · ", jump);
  }
  meta.replaceChildren(...parts);
}

// Opens a job's log at its first warning; a log still loading jumps once the line arrives.
function showWarnings(id) {
  const loaded = view.log.id === id && logBody.querySelector(".l-warn");
  view.log.warnFor = loaded ? null : id;
  tail(id);
  if (loaded) firstWarning();
}

function firstWarning() {
  const line = logBody.querySelector(".l-warn");
  if (!line) return false;
  for (const flashed of logBody.querySelectorAll(".flash")) flashed.classList.remove("flash");
  line.scrollIntoView({block: "start", behavior: "smooth"});
  line.classList.add("flash");
  return true;
}

// Scrolls the log to the first warning below the top of the view, then wraps around.
function nextWarning() {
  const lines = [...logBody.querySelectorAll(".l-warn")];
  if (!lines.length) return;
  const top = logBody.getBoundingClientRect().top;
  const next = lines.find(line => line.getBoundingClientRect().top > top + 4) || lines[0];
  for (const line of logBody.querySelectorAll(".flash")) line.classList.remove("flash");
  next.scrollIntoView({block: "start", behavior: "smooth"});
  next.classList.add("flash");
}

function warnIcon() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("class", "warn-icon");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = '<path d="M8 1.8 15 14H1z"/><path d="M8 6.2v3.6M8 11.6v.1"/>';
  return svg;
}

const ALL_STREAMS = 4;       // live logs at once; the browser allows six connections per host
const ALL_TAIL = 40;         // lines of each finished build in the combined log
const ALL_FETCH_LIMIT = 24;  // beyond this many finished builds, only failed ones are fetched

function jobLabels(group) {
  // Prefix by job name, and by jobset too when the evaluation has several.
  const labels = new Map();
  const rows = group.evaluations || [];
  for (const row of rows) {
    for (const job of row.jobs || []) labels.set(job.id, rows.length > 1 && row.jobset ? `${row.jobset}/${job.name}` : job.name);
  }
  for (const job of group.jobs) if (!labels.has(job.id)) labels.set(job.id, job.name);
  return labels;
}

function syncAll(group) {
  const key = `all:${group.key || group.id}`;
  const jobs = group.jobs;
  const counts = {ok: 0, fail: 0, run: 0, queued: 0, skip: 0};
  for (const job of jobs) counts[job.state] = (counts[job.state] || 0) + 1;
  setJobName("all builds");
  $("#log-job").disabled = jobs.length === 0;
  const meta = [];
  const commit = commitLink(group.commit, group.repo_url);
  meta.push(commit, " ", repoInfo(withLogo(link(`#eval/${group.id}`, "plain", group.project || "evaluation"), group.project, group.repo_url), group.project_id),
    ` · ${jobs.length} build${jobs.length === 1 ? "" : "s"}`);
  for (const state of ["run", "fail", "queued"]) if (counts[state]) meta.push(` · ${counts[state]} ${STATE_LABEL[state]}`);
  $("#log-meta").replaceChildren(...meta);
  $("#log-dot").dataset.state = counts.run ? "run" : counts.fail ? "fail" : counts.queued ? "queued" : "ok";
  $("#log-raw").hidden = true;
  view.log.waiting = null;
  if (view.log.id !== key) {
    resetLog(true);
    view.log.id = key;
    view.log.state = null;
    view.log.all = {streams: new Map(), handled: new Set(), fetches: [], fetching: 0, skipped: 0, noted: false};
  }
  const all = view.log.all;
  const labels = jobLabels(group);
  const finished = jobs.filter(job => job.state === "ok" || job.state === "fail" || job.state === "skip");
  const many = finished.length > ALL_FETCH_LIMIT;
  for (const job of jobs) {
    if (all.handled.has(job.id)) continue;
    const label = labels.get(job.id);
    if (job.state === "run" && all.streams.size < ALL_STREAMS) {
      all.handled.add(job.id);
      const stream = new EventSource(`/builds/${job.id}/log/stream`);
      all.streams.set(job.id, stream);
      const end = () => {
        stream.close();
        if (view.log.all === all) all.streams.delete(job.id);
        if (view.log.all === all) syncLog();  // a free slot for the next running build
      };
      stream.onmessage = ({data}) => { if (view.log.all === all) appendLines(data.split("\n"), label); };
      stream.addEventListener("done", end);
      stream.onerror = end;
    } else if (finished.includes(job)) {
      all.handled.add(job.id);
      if (job.state === "skip") continue;
      if (many && job.state !== "fail") {
        all.skipped++;
        continue;
      }
      all.fetches.push({job, label});
    }
  }
  pumpAll(all);
  if (all.skipped && !all.noted && !all.fetches.length && !all.fetching) {
    all.noted = true;
    statusLines([`— ${all.skipped} more finished builds; pick one in the title to see its log —`]);
  }
  const busy = counts.run || counts.queued || all.streams.size || all.fetching || all.fetches.length;
  if (!busy) logBody.querySelector(".cursor")?.remove();
}

// Circus keeps no evaluation log: while an evaluation has no builds yet, the log pane shows
// a timeline from what Circus does record (its times, status and the attribute count the
// dashboard samples).
function evaluating(row) {
  return row.status === "pending" || row.status === "running";
}

function timelineLines(group) {
  const lines = [];
  const rows = group.evaluations || [];
  for (const row of rows) {
    const who = rows.length > 1 && row.jobset ? row.jobset : null;
    const add = (time, text, cls = null) => lines.push({time, text, cls, who});
    if (row.time) add(row.time, `queued for evaluation${row.jobset ? ` · jobset ${row.jobset}` : ""}`, "l-dim");
    if (row.started) add(row.started, "evaluation started", "l-step");
    const samples = row.progress || [];
    samples.forEach(([time, done, total], index) => {
      const previous = samples[index - 1];
      const step = previous ? ` (+${fmt(done - previous[1])} in ${human(time - previous[0])})` : "";
      add(time, `${fmt(done)}/${fmt(total)} attributes${step}`);
    });
    if (evaluating(row)) {
      const first = samples[0];
      const last = samples.at(-1);
      const parts = [row.status === "pending" ? "waiting for the evaluator" : "evaluating"];
      if (last) parts.push(`${fmt(last[1])}/${fmt(last[2])} attributes`);
      if (first && last && last[0] > first[0] && last[1] > first[1]) {
        const rate = (last[1] - first[1]) / (last[0] - first[0]);
        parts.push(`${rate >= 1 ? rate.toFixed(1) : rate.toFixed(2)} attributes/s`);
        if (last[2] > last[1]) parts.push(`about ${human((last[2] - last[1]) / rate)} left`);
      } else if (!last && row.status === "running") parts.push("no attribute count yet");
      add(null, parts.join(" · "), "l-status");
    } else if (row.status === "failed" || row.status === "timed_out" || row.error) {
      add(row.ended, `${row.status === "timed_out" ? "evaluation timed out" : "evaluation failed"}${row.error ? `: ${row.error}` : ""}`, "l-err");
    } else if (row.status === "cancelled") {
      add(row.ended, row.superseded_by ? `superseded by evaluation ${row.superseded_by}` : "cancelled", "l-status");
    } else {
      const took = row.started && row.ended ? ` in ${human(row.ended - row.started)}` : "";
      add(row.ended, `evaluation finished${took} · ${row.jobs?.length || 0} builds`, "l-ok");
    }
  }
  return lines;
}

function syncTimeline(group) {
  const key = `eval:${group.key || group.id}`;
  const rows = group.evaluations || [];
  setJobName("evaluation");
  $("#log-job").disabled = true;
  const commit = commitLink(group.commit, group.repo_url);
  $("#log-meta").replaceChildren(commit, " ",
    repoInfo(withLogo(link(`#eval/${group.id}`, "plain", group.project || "evaluation"), group.project, group.repo_url), group.project_id),
    ` · ${rows.some(evaluating) ? "evaluating" : rows.some(row => row.status === "failed" || row.error) ? "failed" : "evaluated"}`);
  $("#log-dot").dataset.state = rows.some(evaluating) ? "run" : rows.some(row => row.status === "failed" || row.error) ? "fail" : "ok";
  $("#log-raw").hidden = true;
  view.log.waiting = null;
  const lines = timelineLines(group);
  const signature = JSON.stringify(lines);
  if (view.log.id === key && view.log.timeline === signature) return;
  const atEnd = logBody.scrollTop + logBody.clientHeight >= logBody.scrollHeight - 24;
  resetLog(rows.some(evaluating));
  view.log.id = key;
  view.log.state = null;
  view.log.timeline = signature;
  const cursor = logBody.querySelector(".cursor");
  const fragment = document.createDocumentFragment();
  for (const line of lines) {
    fragment.append(el("span", "l-dim", line.time ? timeOfDay(line.time) : "  ·  ·  "), " ");
    if (line.who) {
      const prefix = el("span", "log-prefix", line.who);
      prefix.style.color = `hsl(${prefixHue(line.who)} 60% 68%)`;
      fragment.append(prefix, " ");
    }
    fragment.append(el("span", line.cls, line.text), "\n");
  }
  fragment.append(el("span", "l-status", "Circus keeps no evaluation log; this timeline is built from its progress."), "\n");
  logBody.insertBefore(fragment, cursor);
  if (atEnd) logBody.scrollTop = logBody.scrollHeight;
}

// The evaluation the log pane follows before any of its builds exist.
function timelineGroup() {
  if (view.jobsFilter && !view.evalId) return null;
  const groups = visibleGroups();
  const top = groups[0];
  if (!top || top.jobs.length || !top.evaluations?.length) return null;
  return view.evalId || !groups.some(group => group.jobs.length) ? top : null;
}

async function pumpAll(all) {
  while (all.fetching < 2 && all.fetches.length) {
    const {job, label} = all.fetches.shift();
    all.fetching++;
    (async () => {
      let lines;
      let status = false;
      try {
        // The board already knows when a build has no log: no request for those.
        const response = job.log === false ? null : await fetch(`/builds/${job.id}/log`, {cache: "no-store"});
        const text = response?.ok ? await response.text() : "";
        lines = text.trim() ? text.replace(/\n$/, "").split("\n").slice(-ALL_TAIL) : ["no log: the output came from the cache"];
        status = !text.trim();
      } catch {
        lines = ["log unavailable"];
        status = true;
      }
      all.fetching--;
      if (view.log.all !== all) return;
      appendLines(lines, label, status);
      pumpAll(all);
      if (!all.fetching && !all.fetches.length) syncLog();
    })();
  }
}

function syncLog() {
  if (!view.follow && view.selected && !view.jobs.has(view.selected)) loadExtra(view.selected);
  const job = currentTarget();
  const dot = $("#log-dot");
  const pick = $("#log-job");
  const followed = job ? null : followedGroup();
  const pending = job ? null : timelineGroup();
  if (pending) {
    syncTimeline(pending);
    return;
  }
  view.log.timeline = null;
  if (followed?.jobs.length) {
    syncAll(followed);
    if (!scopeMenu.hidden && scope.anchor === "log-job") renderScope();
    return;
  }
  if (!job) {
    setJobName("no build yet");
    pick.disabled = true;
    $("#log-meta").textContent = "";
    $("#log-raw").hidden = true;
    dot.dataset.state = "";
    const text = waitingText();
    if (view.log.id !== null || view.log.waiting !== text) {
      resetLog(true);
      view.log.id = null;
      view.log.state = null;
      view.log.waiting = text;
      logBody.prepend(el("span", "log-waiting", text + "\n"));
    }
    return;
  }
  view.log.waiting = null;
  const owner = view.jobs.get(job.id)?.evaluation;
  setJobName(job.name);
  logMeta(job, owner);
  dot.dataset.state = job.state;
  // A running job that finished keeps its streamed log; anything else reloads.
  const finishedStream = view.log.id === job.id && view.log.state === "run" && job.state !== "run";
  if (view.log.id !== job.id || (view.log.state !== job.state && !finishedStream)) openLog(job);
  else if (finishedStream) view.log.state = job.state;
  pick.disabled = logSiblings().length < 2;
  if (!scopeMenu.hidden && scope.anchor === "log-job") renderScope();
}

$("#log-job").addEventListener("click", event => {
  event.stopPropagation();  // on phones the header also opens and closes the dock
  if (scopeMenu.hidden || scope.anchor !== "log-job") openScope("log-job");
  else closeScope();
});
$("#log-toggle").addEventListener("keydown", event => {
  if (event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    event.currentTarget.click();
  }
});

function tail(id) {
  view.selected = id;
  view.follow = false;
  if (!view.evalId) setHash(`#build/${id}`);
  logSection.dataset.open = "true";
  $("#log-toggle").setAttribute("aria-expanded", "true");
  hideTip();
  render();
  if (matchMedia("(max-width: 760px)").matches === false && logSection.getBoundingClientRect().top < 0) {
    logSection.scrollIntoView({block: "start", behavior: "smooth"});
  }
}

// The log column sits beside the evaluations, or below them when the window is too narrow
// for both (the layout wraps).
function logBeside() {
  const evals = $(".evals");
  return !evals || logSection.closest(".side").getBoundingClientRect().left > evals.getBoundingClientRect().left + 1;
}

// On wide screens the log pane fills the space from its top edge to the bottom of the window,
// so its last lines are in view before the page is scrolled far enough for it to stick.
// Below the evaluations it keeps its window-high default size: fitted there, every scroll
// down would raise its top edge and grow it upwards.
function fitLog() {
  if (matchMedia("(max-width: 760px)").matches || logSection.classList.contains("maximized") || !logBeside()) {
    logSection.style.removeProperty("height");
    return;
  }
  const top = Math.max(0, logSection.getBoundingClientRect().top);
  const atEnd = logBody.scrollTop + logBody.clientHeight >= logBody.scrollHeight - 24;
  const height = Math.max(420, Math.round(innerHeight - top - 16));
  // Only a real change: a new height can resize the page, which measures again.
  if (Math.abs(height - logSection.offsetHeight) < 2) return;
  logSection.style.height = `${height}px`;
  if (atEnd) logBody.scrollTop = logBody.scrollHeight;
}
addEventListener("scroll", () => requestAnimationFrame(fitLog), {passive: true});
addEventListener("resize", fitLog);
requestAnimationFrame(fitLog);
// The totals and cards above the pane fill in after the first paint: measure again when they move it.
new ResizeObserver(() => requestAnimationFrame(fitLog)).observe(document.body);

// Maximize the log pane over the page; the button or Escape restores it.
function setMaximized(on) {
  const atEnd = logBody.scrollTop + logBody.clientHeight >= logBody.scrollHeight - 24;
  logSection.classList.toggle("maximized", on);
  $("#log-max").setAttribute("aria-pressed", String(on));
  $("#log-max").setAttribute("aria-label", on ? "Restore the log" : "Maximize the log");
  $("#log-max").title = on ? "Restore the log (Esc)" : "Maximize the log (Esc restores it)";
  fitLog();
  if (atEnd) logBody.scrollTop = logBody.scrollHeight;
}
$("#log-max").addEventListener("click", event => {
  event.stopPropagation();
  setMaximized(!logSection.classList.contains("maximized"));
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && logSection.classList.contains("maximized") && tip.hidden) setMaximized(false);
});

// A long build name shortens in the middle: a derivation's hash goes, its name stays.
function middleText(node, text) {
  text = String(text);
  node.title = text;
  node.classList.add("middle");
  const drv = text.match(/^((?:drv:)?[0-9a-z]{32})(-.+)$/);
  const cut = drv ? drv[1].length : Math.max(0, text.length - 24);
  node.replaceChildren(el("span", "mid-head", text.slice(0, cut)), el("span", "mid-tail", text.slice(cut)));
  return node;
}

function setJobName(text) {
  middleText($("#log-job-name"), text);
}

// "live" in the log footer while a log streams in.
function syncLive() {
  const streaming = Boolean(view.log.stream) || Boolean(view.log.all?.streams.size);
  $("#log-live").hidden = !streaming;
}
setInterval(syncLive, 1000);

// The phone log dock has three sizes: closed, open and tall.
const DOCK = ["closed", "open", "tall"];

function dockSize() {
  return logSection.dataset.open !== "true" ? "closed" : logSection.dataset.size === "tall" ? "tall" : "open";
}

function setDock(size) {
  logSection.dataset.open = String(size !== "closed");
  logSection.dataset.size = size === "tall" ? "tall" : "";
  $("#log-toggle").setAttribute("aria-expanded", String(size !== "closed"));
}

$("#log-toggle").addEventListener("click", () => {
  if (!matchMedia("(max-width: 760px)").matches) return;
  setDock(dockSize() === "closed" ? "open" : "closed");
});

// Flick the dock header up to grow it and down to shrink it.
let flick = null;
for (const handle of [$(".log-head"), $(".grabber")]) {
  handle.addEventListener("touchstart", event => {
    if (event.touches.length === 1) {
      flick = {y: event.touches[0].clientY, t: Date.now()};
    }
  }, {passive: true});
}
addEventListener("touchend", event => {
  if (!flick) return;
  const dy = event.changedTouches[0].clientY - flick.y;
  const fast = Date.now() - flick.t < 600;
  flick = null;
  if (Math.abs(dy) < 24 || !fast) return;
  const step = DOCK.indexOf(dockSize()) + (dy < 0 ? 1 : -1);
  setDock(DOCK[Math.max(0, Math.min(DOCK.length - 1, step))]);
  logSection.dataset.flicked = "true";  // the tap that ends a flick must not toggle again
  setTimeout(() => delete logSection.dataset.flicked, 400);
}, {passive: true});
addEventListener("touchcancel", () => { flick = null; }, {passive: true});
$("#log-toggle").addEventListener("click", event => {
  if (logSection.dataset.flicked) event.stopImmediatePropagation();
}, true);

let lastPointer = "mouse";
addEventListener("pointerdown", event => { lastPointer = event.pointerType; }, {capture: true, passive: true});

$("#evals").addEventListener("click", event => {
  // A job row opens its log; links inside it keep their own job.
  if (event.target.closest("a") || getSelection()?.toString()) return;
  // A worker badge opens its card (pinned) instead of the job's log.
  const badge = event.target.closest(".job-worker[data-info]");
  if (badge) return pinTip(badge);
  const cell = event.target.closest("button.cell, .job-row");
  if (!cell) return;
  const id = cell.dataset.build || cell.dataset.job;
  if (!cell.matches("button.cell")) return tail(id);
  // A click on a square opens its card and keeps it open. With a mouse it also opens the log;
  // a tap only opens the card, whose "Tail log" button opens the log.
  const touch = lastPointer === "touch" || lastPointer === "pen";
  if (!touch) tail(id);
  const square = cell.isConnected ? cell : document.querySelector(`[data-build="${CSS.escape(id)}"]`);
  if (square) pinTip(square);
});

/* ---------- hover card ---------- */

let hideTimer = null;
let showTimer = null;
const SHOW_DELAY = 450;      // rest on a square this long before its card opens
const SWITCH_DELAY = 300;    // moving from one square to the next while a card is open

function row(label, value) {
  const line = el("div", "tip-row");
  const cell = el("b");
  cell.append(value);
  line.append(label instanceof Node ? label : el("span", null, label), cell);
  return line;
}

function action(label, onClick) {
  const button = el("button", "tip-action", label);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

// Every action button in a hover card (and in the log's notes) gets an icon that matches
// its label, as an inline SVG like the app's other icons. A label that is replaced
// ("Copied") gets its icon back from the observer.
const ACTION_ICONS = [
  [/^(show|tail)\b.*log|^open that job/i, "log"],
  [/^(raw|cache) log/i, "file"],
  [/evaluation/i, "grid"],
  [/^commit/i, "commit"],
  [/^(pr #|pull request)/i, "pr"],
  [/^branch/i, "branch"],
  [/^repository/i, "repo"],
  [/^cop(y|ied)|^couldn't copy/i, "copy"],
  [/^worker/i, "server"],
  [/^publishing/i, "publish"],
  [/^bump/i, "bump"],
];
const ACTION_PATHS = {
  log: '<path d="m4 17 6-5-6-5"/><path d="M12 19h8"/>',
  file: '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M8 13h8M8 17h5"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  commit: '<circle cx="12" cy="12" r="3.5"/><path d="M3 12h5.5M15.5 12H21"/>',
  pr: '<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M6 8.5v7M18 15.5V9a3 3 0 0 0-3-3h-4m2.5-2.5L11 6l2.5 2.5"/>',
  branch: '<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="6" r="2.5"/><path d="M6 8.5v7M18 8.5a6 6 0 0 1-6 6H8"/>',
  repo: '<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5z"/><path d="M5 19.5A1.5 1.5 0 0 0 6.5 21H19v-3"/>',
  copy: '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/>',
  server: '<rect x="4" y="4" width="16" height="6" rx="1.5"/><rect x="4" y="14" width="16" height="6" rx="1.5"/><path d="M8 7h.01M8 17h.01"/>',
  publish: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/>',
  bump: '<path d="M12 20V5"/><path d="m6 11 6-6 6 6"/><path d="M5 3h14"/>'
};

function iconActions(root) {
  for (const node of root.querySelectorAll(".tip-action")) {
    if (node.querySelector(":scope > .action-icon")) continue;
    const icon = node.dataset.icon || ACTION_ICONS.find(([pattern]) => pattern.test(node.textContent.trim()))?.[1];
    if (!icon) continue;
    node.dataset.icon = icon;
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "action-icon");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = ACTION_PATHS[icon];
    node.prepend(svg);
  }
}
for (const root of [tip, logBody]) {
  new MutationObserver(() => iconActions(root)).observe(root, {childList: true, subtree: true});
}

// Why some queued builds will not start, and (for a maintainer) the button that releases them.
function heldBanner(group) {
  const count = group.counts.held || 0;
  if (!count) {
    view.evalForce = false;
    return null;
  }
  const runners = [...new Set(group.evaluations.flatMap(row => row.jobs).filter(job => job.held && job.state === "queued").map(job => job.held.toUpperCase()))].join(" and ");
  const banner = el("div", "held-banner");
  const text = el("p");
  text.append(el("strong", null, `⏸ ${count} build${count === 1 ? " is" : "s are"} held`),
    ` · pull requests run on the ${runners} runners only once approved, and this one is not: its author is not on the allowlist or it comes from a fork. `,
    "Everything else keeps building; these wait until a maintainer approves this commit.");
  banner.append(text);
  const target = group.evaluations.find(row => row.counts.held);
  if (view.canForce && group.pr && target) {
    const button = forceButton(target.id, group, count);
    banner.append(button);
    // Opened from a PR comment's "Approve and build" link: point at the button. Running a
    // stranger's code needs a deliberate click, so the link never presses it.
    if (view.evalForce) {
      view.evalForce = false;
      history.replaceState(null, "", location.hash.replace(/\/force$/, ""));
      button.dataset.spotlight = "";
      button.addEventListener("animationend", () => delete button.dataset.spotlight, {once: true});
      requestAnimationFrame(() => button.focus({preventScroll: false}));
    }
  } else if (view.evalForce && view.permissionsLoaded) {
    view.evalForce = false;
    toast("Your Circus account may not approve held builds", "failed");
  }
  return banner;
}

// Approve the pull request for this commit only and release its held builds onto the runners.
function forceButton(evaluationId, group, count) {
  const key = `force:${evaluationId}`;
  const state = view.bumps.get(key);
  const button = el("button", "filter bump force");
  const arrow = el("span", "bump-arrow", "▶");
  arrow.setAttribute("aria-hidden", "true");
  const label = "Approve and build";
  const text = el("span", "bump-text", state?.text || label);
  button.append(arrow, text);
  button.type = "button";
  button.disabled = Boolean(state);
  if (state) button.dataset.bump = state.tone;
  button.title = "Approve this commit and run its held builds on the runners. Only this commit: a new push needs a new approval.";
  button.addEventListener("click", async () => {
    const commit = (group.commit || "").slice(0, 12);
    if (!confirm(`Approve pull request #${group.pr} (${commit}) and build it on the runners?\n\nThis runs the pull request's code on our ARM and KVM runners, for this commit only. A new push needs a new approval.`)) return;
    const show = (message, tone) => {
      view.bumps.set(key, {text: message, tone});
      text.textContent = message;
      button.dataset.bump = tone;
      button.dataset.fresh = "";
      button.disabled = true;
    };
    show("Approving…", "busy");
    try {
      const response = await fetch(`/board/evaluations/${evaluationId}/force`, {method: "POST", headers: {"X-Circus-Extras": "force"}});
      if (!response.ok) throw new Error(response.status === 403 ? "not allowed" : `HTTP ${response.status}`);
      const released = (await response.json()).forced;
      show(released ? `Approved · ${released} building` : "Nothing to approve", released ? "done" : "failed");
      toast(released ? `Approved #${group.pr}: ${released} held build${released === 1 ? "" : "s"} now run on the runners`
        : "Nothing was approved: the evaluation is superseded, or its repository admits no pull requests", released ? "done" : "info");
    } catch (error) {
      show(`Approval failed: ${error.message}`, "failed");
      toast(`Approval failed: ${error.message}`, "failed");
    }
    setTimeout(() => view.bumps.delete(key), 6000);
  });
  return button;
}

// Move queued builds (and the queued builds they wait for) to the front of the queue.
function bumpButton(kind, ids, label, className) {
  const key = `${kind}:${ids.join(",")}`;
  const state = view.bumps.get(key);
  const button = el("button", className);
  const arrow = el("span", "bump-arrow", "↑");
  arrow.setAttribute("aria-hidden", "true");
  const text = el("span", "bump-text", state?.text || label);
  button.append(arrow, text);
  button.type = "button";
  button.disabled = Boolean(state);
  if (state) button.dataset.bump = state.tone;
  button.title = "Raise these queued builds, and the queued builds they need, above everything else in the queue";
  button.addEventListener("click", async () => {
    const show = (message, tone) => {
      view.bumps.set(key, {text: message, tone});
      text.textContent = message;
      button.dataset.bump = tone;
      button.dataset.fresh = "";
      button.disabled = true;
    };
    show("Bumping…", "busy");
    try {
      let bumped = 0;
      for (const id of ids) {
        const response = await fetch(`/board/${kind}/${id}/bump`, {method: "POST", headers: {"X-Circus-Extras": "bump"}});
        if (!response.ok) throw new Error(response.status === 403 ? "not allowed" : `HTTP ${response.status}`);
        bumped += (await response.json()).bumped;
      }
      show(bumped ? `Bumped ${bumped} to the front` : "Already at the front", "done");
      toast(bumped ? `Bumped ${bumped} queued build${bumped === 1 ? "" : "s"} to the front of the queue`
        : "These builds are already at the front of the queue", "done");
    } catch (error) {
      show(`Bump failed: ${error.message}`, "failed");
      toast(`Bump failed: ${error.message}`, "failed");
    }
    setTimeout(() => {
      view.bumps.delete(key);
      if (button.isConnected) {
        text.textContent = label;
        delete button.dataset.bump;
        delete button.dataset.fresh;
        button.disabled = false;
      }
    }, 4000);
  });
  return button;
}

async function loadPermissions() {
  try {
    const response = await fetch("/board/me", {cache: "no-store"});
    if (response.ok) {
      const me = await response.json();
      view.canBump = Boolean(me.can_bump);
      view.canForce = Boolean(me.can_force);
    }
  } catch { /* bumping stays hidden */ }
  view.permissionsLoaded = true;
  render();
}

// A short notice at the bottom of the screen, announced to screen readers.
// tone: "done", "failed" or "info". Click to dismiss; it leaves on its own after a few seconds.
function toast(message, tone = "info") {
  let stack = $("#toasts");
  if (!stack) {
    stack = el("div", "toasts");
    stack.id = "toasts";
    stack.setAttribute("role", "status");
    stack.setAttribute("aria-live", "polite");
    document.body.append(stack);
  }
  const node = el("div", "toast", message);
  node.dataset.tone = tone;
  const leave = () => {
    node.dataset.leaving = "";
    setTimeout(() => node.remove(), 200);
  };
  node.addEventListener("click", leave);
  stack.append(node);
  setTimeout(leave, 5000);
}

/* ---------- commit and pull request cards ---------- */

const forgeDetails = new Map();   // "commit|owner/repo|sha" or "pr|owner/repo|n" -> {loading, data, error}

async function loadForge(key) {
  const [kind, slug, id] = key.split("|");
  const entry = {loading: true};
  forgeDetails.set(key, entry);
  try {
    const query = new URLSearchParams(kind === "commit" ? {repo: slug, sha: id} : kind === "branch" ? {repo: slug, name: id} : {repo: slug, number: id});
    const response = await fetch(`/board/${kind}?${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error(response.status === 404 ? "not found on GitHub" : `HTTP ${response.status}`);
    entry.data = await response.json();
  } catch (error) {
    entry.error = error.message;
    setTimeout(() => { if (forgeDetails.get(key) === entry) forgeDetails.delete(key); }, 30000);
  }
  entry.loading = false;
  entry.at = Date.now();
  if (view.tipTarget === key && !tip.hidden) {
    const target = tipElementFor(key);
    if (target) {
      view.tipElement = target;
      placeTip(target);
    }
  }
}

function epoch(iso) {
  const value = Date.parse(iso || "");
  return Number.isNaN(value) ? null : value / 1000;
}

function when(iso) {
  const time = epoch(iso);
  return time ? `${ago(time)} · ${clock(time)}` : "—";
}

function who(person) {
  if (!person) return "—";
  return person.login && person.login !== person.name ? `${person.name} (@${person.login})` : person.name || "—";
}

function changes(data) {
  if (data.additions == null && data.deletions == null) return null;
  const node = el("b", "tip-changes");
  node.append(el("span", "plus", `+${fmt(data.additions)}`), " ", el("span", "minus", `−${fmt(data.deletions)}`));
  if (data.files != null) node.append(` · ${data.files} file${data.files === 1 ? "" : "s"}`);
  const line = el("div", "tip-row");
  line.append(el("span", null, "changes"), node);
  return line;
}

function copyAction(label, text) {
  const button = action(label, async () => {
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "Copied";
    } catch {
      button.textContent = "Couldn't copy";
    }
    setTimeout(() => { button.textContent = label; }, 1500);
  });
  return button;
}

function forgeContent(key, target) {
  const [kind, slug, id] = key.split("|");
  let entry = forgeDetails.get(key);
  if (!entry) {
    loadForge(key);
    entry = forgeDetails.get(key);
  }
  // A label that links within the dashboard (a commit subject) gets the forge's link instead.
  const href = target.getAttribute("href")?.startsWith("#") ? entry.data?.url || null : target.href;
  const actions = el("div", "tip-actions");
  if (href) actions.append(external(href, "tip-action", {commit: "Commit ↗", branch: "Branch ↗"}[kind] || "Pull request ↗"));
  if (kind === "commit") actions.append(copyAction("Copy SHA", id));
  const data = entry.data;
  if (!data) {
    const title = el("div", "tip-name", kind === "commit" ? `${slug} · ${id.slice(0, 7)}` : kind === "branch" ? `${slug} · ${id}` : `${slug} #${id}`);
    const note = el("div", "tip-note", entry.loading ? "loading details from GitHub…" : `no details: ${entry.error}`);
    if (entry.loading) note.prepend(el("span", "spinner"));
    return [title, note, actions];
  }
  if (kind === "branch") {
    const pills = el("div", "tip-pills");
    pills.append(refPill("branch", data.name));
    if (data.protected) pills.append(el("span", "pill", "protected"));
    const parts = [pills];
    if (data.sha) {
      const head = el("div", "tip-title", data.subject || "(no commit message)");
      parts.push(el("div", "tip-note", "latest commit"), head,
        row("commit", shaLabel(data.sha, `https://github.com/${slug}`, data.verified)),
        row("author", who(data.author)), row("committed", when(data.author.date)));
    }
    for (const pull of data.pulls) {
      const site = forge(`https://github.com/${slug}`);
      const label = `#${pull.number} ${pull.title}${pull.draft ? " (draft)" : ""}`;
      parts.push(row("open PR", site ? external(site.pr(pull.number), "plain", label) : label));
    }
    if (data.sha) actions.append(copyAction("Copy SHA", data.sha));
    parts.push(row("repository", repoLabel(slug)), actions);
    return parts;
  }
  if (kind === "commit") {
    const [subject, ...rest] = data.message.split("\n");
    const body = rest.join("\n").trim();
    const parts = [el("div", "tip-title", subject || "(no commit message)")];
    if (body) parts.push(el("div", "tip-message", body));
    const pills = el("div", "tip-pills");
    pills.append(shaLabel(data.sha, `https://github.com/${slug}`));
    if (data.verified) pills.append(verifiedPill());
    if (data.parents > 1) pills.append(el("span", "pill", "merge commit"));
    parts.push(pills, row("author", who(data.author)), row("authored", when(data.author.date)));
    if (data.committer) parts.push(row("committer", who(data.committer)), row("committed", when(data.committer.date)));
    const diff = changes(data);
    if (diff) parts.push(diff);
    parts.push(row("repository", repoLabel(slug)), actions);
    return parts;
  }
  const state = data.draft && data.state === "open" ? "draft" : data.state;
  const pill = el("span", "pill", state);
  pill.dataset.pr = state;
  const head = el("div", "tip-pills");
  head.append(pill, refPill("pr", `#${data.number}`));
  // One line, head → base: a long head branch is cut short (its full name is the title).
  const branches = el("span", "tip-branches");
  const tree = branch => `https://github.com/${slug}/tree/${branch.split("/").map(encodeURIComponent).join("/")}`;
  branches.append(refPill("branch", data.head, tree(data.head)), el("span", "tip-arrow", "→"), refPill("branch", data.base, tree(data.base)));
  const parts = [el("div", "tip-title", data.title), head,
    row("author", who(data.author)), row("branch", branches), row("opened", when(data.created_at))];
  if (data.merged_at) parts.push(row("merged", when(data.merged_at)));
  else if (data.closed_at) parts.push(row("closed", when(data.closed_at)));
  else parts.push(row("updated", when(data.updated_at)));
  if (data.commits != null) parts.push(row("commits", String(data.commits)));
  const diff = changes(data);
  if (diff) parts.push(diff);
  if (data.comments) parts.push(row("comments", String(data.comments)));
  if (data.labels.length) {
    const labels = el("div", "tip-pills");
    labels.append(...data.labels.map(name => el("span", "pill", name)));
    parts.push(labels);
  }
  // Not plainText: its escape-code cleanup would eat "[n" of a Markdown link "[name](…)".
  const body = String(data.body || "").replace(/<!--[\s\S]*?-->/g, "").trim();
  if (body) {
    const message = el("div", "tip-message md");
    message.append(markdown(body));
    parts.push(message);
  }
  parts.push(row("repository", repoLabel(slug)), actions);
  return parts;
}

/* ---------- Markdown (pull request descriptions) ---------- */

// A small GitHub-flavoured Markdown renderer for pull request bodies. It builds DOM nodes and
// never inserts HTML from the text: tags it does not know are dropped, links only go to http(s).
const CALLOUTS = {NOTE: "Note", TIP: "Tip", IMPORTANT: "Important", WARNING: "Warning", CAUTION: "Caution"};

function safeUrl(url) {
  try {
    const parsed = new URL(url, location.href);
    return /^(https?|mailto):$/.test(parsed.protocol) ? parsed.href : null;
  } catch {
    return null;
  }
}

function mdInline(text) {
  const out = [];
  const pattern = /(`+)([\s\S]+?)\1|!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|\*\*([\s\S]+?)\*\*|__([\s\S]+?)__|~~([\s\S]+?)~~|\*([^*\s][^*]*?)\*|(?<![\w])_([^_\s][^_]*?)_(?![\w])|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/;
  let rest = text;
  while (rest) {
    const match = rest.match(pattern);
    if (!match) {
      out.push(rest);
      break;
    }
    if (match.index) out.push(rest.slice(0, match.index));
    const [whole, , code, alt, src, label, href, bold, bold2, strike, em, em2, bare] = match;
    if (code != null) out.push(el("code", null, code.trim()));
    else if (src != null) {
      // Images stay links: a hover card does not load pictures from elsewhere.
      const url = safeUrl(src);
      out.push(url ? external(url, null, alt || "image") : alt);
    } else if (label != null) {
      const url = safeUrl(href);
      if (url) out.push(external(url, null, ...mdInline(label)));
      else out.push(...mdInline(label));
    } else if (bold != null || bold2 != null) {
      const node = el("strong");
      node.append(...mdInline(bold ?? bold2));
      out.push(node);
    } else if (strike != null) {
      const node = el("del");
      node.append(...mdInline(strike));
      out.push(node);
    } else if (em != null || em2 != null) {
      const node = el("em");
      node.append(...mdInline(em ?? em2));
      out.push(node);
    } else if (bare) out.push(external(bare, null, bare));
    rest = rest.slice(match.index + whole.length);
  }
  return out;
}

const MD_LIST = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
const MD_TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function mdCells(line) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, "|"));
}

function mdStartsBlock(line, next) {
  return /^\s*(```|~~~|#{1,6}\s|>)/.test(line) || MD_LIST.test(line) || /^\s*([-*_])(\s*\1){2,}\s*$/.test(line)
    || (line.includes("|") && next != null && MD_TABLE_RULE.test(next) && next.includes("-"));
}

function mdBlocks(lines) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    const fence = line.match(/^\s*(```|~~~)/);
    if (fence) {
      const code = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
      i++;
      const pre = el("pre");
      pre.append(el("code", null, code.join("\n")));
      out.push(pre);
      continue;
    }
    const heading = line.match(/^\s*(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (heading) {
      const node = el("div", `md-h md-h${heading[1].length}`);
      node.append(...mdInline(heading[2]));
      out.push(node);
      i++;
      continue;
    }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      out.push(el("hr"));
      i++;
      continue;
    }
    if (line.includes("|") && MD_TABLE_RULE.test(lines[i + 1] || "") && lines[i + 1].includes("-")) {
      const align = mdCells(lines[i + 1]).map(cell => cell.endsWith(":") ? (cell.startsWith(":") ? "center" : "right") : "");
      const table = el("table");
      const head = el("tr");
      for (const [index, cell] of mdCells(line).entries()) {
        const th = el("th");
        th.append(...mdInline(cell));
        if (align[index]) th.style.textAlign = align[index];
        head.append(th);
      }
      table.append(head);
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        const row = el("tr");
        for (const [index, cell] of mdCells(lines[i]).entries()) {
          const td = el("td");
          td.append(...mdInline(cell));
          if (align[index]) td.style.textAlign = align[index];
          row.append(td);
        }
        table.append(row);
        i++;
      }
      const wrap = el("div", "md-table");
      wrap.append(table);
      out.push(wrap);
      continue;
    }
    if (/^\s*>/.test(line)) {
      const quoted = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) quoted.push(lines[i++].replace(/^\s*>\s?/, ""));
      const callout = quoted[0]?.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$/i);
      const node = el(callout ? "div" : "blockquote", callout ? "md-callout" : null);
      if (callout) {
        const type = callout[1].toUpperCase();
        node.dataset.type = type.toLowerCase();
        node.append(el("div", "md-callout-title", CALLOUTS[type]));
        quoted.shift();
      }
      node.append(...mdBlocks(quoted));
      out.push(node);
      continue;
    }
    const item = line.match(MD_LIST);
    if (item) {
      const indent = item[1].length;
      const list = el(/\d/.test(item[2]) ? "ol" : "ul");
      if (/^\d+/.test(item[2]) && parseInt(item[2], 10) !== 1) list.start = parseInt(item[2], 10);
      while (i < lines.length) {
        const current = lines[i].match(MD_LIST);
        if (!current || current[1].length !== indent) break;
        // The item's own text, then the lines indented under it (nested lists, more text).
        const body = [current[3]];
        i++;
        while (i < lines.length) {
          const next = lines[i];
          if (!next.trim()) {
            const following = lines[i + 1];
            if (following && following.match(/^\s*/)[0].length > indent && following.trim()) { body.push(""); i++; continue; }
            break;
          }
          const nested = next.match(MD_LIST);
          if (nested && nested[1].length <= indent) break;
          if (!nested && next.match(/^\s*/)[0].length <= indent && mdStartsBlock(next, lines[i + 1])) break;
          body.push(next.slice(Math.min(next.match(/^\s*/)[0].length, indent + 2)));
          i++;
        }
        const li = el("li");
        const task = body[0].match(/^\[([ xX])\]\s+(.*)$/);
        if (task) {
          li.classList.add("md-task");
          const box = el("input");
          box.type = "checkbox";
          box.disabled = true;
          box.checked = task[1] !== " ";
          li.append(box, " ");
          body[0] = task[2];
        }
        const [first, ...more] = body;
        li.append(...mdInline(first));
        if (more.some(text => text.trim())) li.append(...mdBlocks(more));
        list.append(li);
      }
      out.push(list);
      continue;
    }
    // A paragraph: lines up to a blank line or the start of another block.
    const text = [line.trim()];
    i++;
    while (i < lines.length && lines[i].trim() && !mdStartsBlock(lines[i], lines[i + 1])) text.push(lines[i++].trim());
    const paragraph = el("p");
    text.forEach((part, index) => {
      // Two trailing spaces or a backslash end a line; otherwise lines join like on GitHub.
      if (index) paragraph.append(/(\s{2}|\\)$/.test(text[index - 1]) ? el("br") : " ");
      paragraph.append(...mdInline(part.replace(/\\$/, "")));
    });
    out.push(paragraph);
  }
  return out;
}

function markdown(text) {
  // The HTML that pull request templates use: <details> and <summary> become a collapsible
  // section, <br> a line break; every other tag is dropped.
  const source = String(text).replace(/\r\n?/g, "\n").replace(/<br\s*\/?>/gi, "  \n");
  const fragment = document.createDocumentFragment();
  const stack = [fragment];
  for (const part of source.split(/(<details[^>]*>|<\/details>|<summary[^>]*>[\s\S]*?<\/summary>)/i)) {
    if (/^<details/i.test(part)) {
      const details = el("details");
      stack.at(-1).append(details);
      stack.push(details);
    } else if (/^<\/details>/i.test(part)) {
      if (stack.length > 1) stack.pop();
    } else if (/^<summary/i.test(part)) {
      const summary = el("summary");
      summary.append(...mdInline(part.replace(/<[^>]+>/g, "").trim()));
      stack.at(-1).append(summary);
    } else if (part.trim()) {
      stack.at(-1).append(...mdBlocks(part.replace(/<\/?[a-z][^>]*>/gi, "").split("\n")));
    }
  }
  return fragment;
}

// What a clicked label used to open, offered in its card: an evaluation or a filtered page.
function labelLink(target) {
  const href = target?.getAttribute?.("href");
  if (!href || !href.startsWith("#")) return null;
  const label = href.startsWith("#eval/") ? "Evaluation" : href.startsWith("#effects/") ? "Its effects" : null;
  return label ? link(href, "tip-action", label) : null;
}

function workerContent(machineId) {
  const worker = workerById(machineId);
  if (!worker) return [el("div", "tip-note", "This worker is not in the builder sessions Circus lists to you.")];
  const platform = workerPlatform(worker.name);
  const title = el("div", "tip-title tip-worker");
  title.append(kindIcon(platform), el("span", null, worker.name));
  const pills = el("div", "tip-pills");
  const status = el("span", "pill", worker.status === "busy" ? `${worker.jobs}/${worker.max_jobs} busy` : worker.status);
  status.dataset.state = worker.status === "offline" ? "skip" : worker.status === "busy" ? "run" : "ok";
  pills.append(status);
  const parts = [title, el("div", "tip-note", PLATFORMS[platform].title), pills, row("system", systemLabel(worker.system))];
  if (worker.max_jobs) parts.push(row("slots", `${worker.jobs} of ${worker.max_jobs} in use`));
  if (worker.load != null) parts.push(row("load", `${worker.load.toFixed(2)}${worker.cpus ? ` / ${worker.cpus} cpu` : ""}`));
  if (worker.mem_total) parts.push(row("memory", `${bytes(worker.mem_used)} / ${bytes(worker.mem_total)}`));
  if (worker.succeeded != null || worker.failed != null) parts.push(row("builds", `${fmt(worker.succeeded)} succeeded · ${fmt(worker.failed)} failed`));
  if (worker.status === "offline" && worker.last_seen) parts.push(row("last seen", ago(worker.last_seen)));
  const actions = el("div", "tip-actions");
  actions.append(link(`#workers/${machineId}`, "tip-action", "Worker"));
  parts.push(actions);
  return parts;
}

// A publish chip's card: its state, message, timing, and the way to its log.
function effectContent(commit, name) {
  const found = effectByKey.get(`${commit}|${name}`);
  if (!found) return [el("div", "tip-note", "This effect is no longer on the board.")];
  const {effect, group} = found;
  const pill = el("span", "pill", EFFECT_LABEL[effect.state] || effect.state);
  pill.dataset.state = EFFECT_STATE[effect.state] || "skip";
  const parts = [el("div", "tip-name", effect.name), pill];
  if (effect.message) parts.push(el("div", "tip-note", effect.message));
  if (effect.after?.length) parts.push(row("after", effect.after.join(", ")));
  if (effect.state === "running" && effect.started_at) parts.push(row("elapsed", human(Date.now() / 1000 - effect.started_at)));
  else if (effect.started_at && effect.finished_at) parts.push(row("duration", human(effect.finished_at - effect.started_at)));
  if (effect.finished_at) parts.push(row("finished", ago(effect.finished_at)));
  else if (effect.started_at) parts.push(row("started", ago(effect.started_at)));
  const slug = webUrl(group.repo_url)?.replace(/^https?:\/\/[^/]+\//, "");
  const page = slug ? `#effects/${slug}` : "#effects";
  const actions = el("div", "tip-actions");
  if (effect.log) actions.append(action("Show log", () => {
    const key = `${commit}/${effect.name}`;
    effectLogs.set(key, {...(effectLogs.get(key) || {text: "", at: 0}), open: true});
    location.hash = page;
    loadEffectLog(key, true);
  }));
  actions.append(link(page, "tip-action", "Publishing runs"));
  parts.push(actions);
  return parts;
}

function infoContent(key, target) {
  const [kind, projectId, name] = key.split("|");
  if (kind === "worker") return workerContent(projectId);
  if (kind === "effect") return effectContent(projectId, name);
  const repo = (view.data?.repos || []).find(entry => entry.id === projectId);
  const jobsets = (view.data?.jobsets || []).filter(entry => entry.project_id === projectId);
  const projectName = repo?.name || jobsets[0]?.project || "repository";
  const actions = el("div", "tip-actions");
  if (kind === "jobset") {
    const jobset = jobsets.find(entry => entry.jobset === name);
    const pills = el("div", "tip-pills");
    pills.append(plainLabel(jobsetInfo(projectId, name)));
    if (jobset?.state) {
      const state = el("span", "pill", jobset.state);
      if (jobset.state === "enabled") state.dataset.state = "ok";
      pills.append(state);
    }
    const parts = [el("div", "tip-name", `${projectName} · jobset`), pills];
    if (!jobset) return [...parts, el("div", "tip-note", "no details for this jobset yet")];
    parts.push(row("builds", jobset.expression || "—"));
    if (jobset.branch) parts.push(row("branch", jobset.branch));
    if (jobset.systems.length) parts.push(row("systems", jobset.systems.join(", ")));
    if (jobset.interval) parts.push(row("checks", `every ${human(jobset.interval)}`));
    if (jobset.trigger) parts.push(row("trigger", jobset.trigger.replaceAll("_", " ")));
    parts.push(row("source", jobset.flake ? "flake" : "legacy expression"));
    actions.append(link(`#repo/${projectId}`, "tip-action", "Evaluations"));
    const own = labelLink(target);
    if (own) actions.prepend(own);
    parts.push(actions);
    return parts;
  }
  const title = el("div", "tip-title tip-repo");
  title.append(repoLogo({name: projectName, url: repo?.url || ""}), el("span", null, projectName));
  const parts = [title];
  const slug = githubSlug(repo?.url || "");
  if (slug || repo?.url) parts.push(el("div", "tip-note", slug || repo.url));
  const runs = repo?.runs || [];
  const last = runs.at(-1);
  if (last) {
    const pill = el("span", "pill", STATE_LABEL[last.result] || last.result);
    pill.dataset.state = last.result;
    const pills = el("div", "tip-pills");
    pills.append(pill, shaLabel(last.commit, repo?.url || ""));
    parts.push(pills, row("last run", `${ago(last.time)}${last.duration != null ? ` · ${human(last.duration)}` : ""}`));
  }
  if (repo?.pass_rate != null) parts.push(row("pass rate", `${repo.pass_rate}% of the last ${runs.filter(run => run.result === "ok" || run.result === "fail").length}`));
  if (repo?.median != null) parts.push(row("median build", human(repo.median)));
  for (const jobset of jobsets) {
    parts.push(row(plainLabel(jobsetInfo(jobset.project_id, jobset.jobset)), [jobset.expression, jobset.systems.join(", ")].filter(Boolean).join(" · ")));
  }
  actions.append(link(`#repo/${projectId}`, "tip-action", "Evaluations"));
  const own = labelLink(target);
  if (own) actions.prepend(own);
  const site = forge(repo?.url || "");
  if (site) actions.append(external(site.base, "tip-action", "Repository ↗"));
  parts.push(actions);
  return parts;
}

// A commit as its short-SHA pill (a link to the forge), inside a hover card without one of its own.
function shaLabel(sha, repoUrl, verified = false) {
  const node = plainLabel(commitLink(sha, repoUrl));
  if (!verified) return node;
  const box = el("span", "tip-where");
  box.append(node, verifiedPill());
  return box;
}

// GitHub's "Verified" badge: the commit is signed and the signature checks out.
function verifiedPill() {
  const pill = el("span", "pill verified", "verified");
  pill.dataset.state = "ok";
  pill.title = "Signed commit: GitHub checked its signature (GPG, SSH or S/MIME) against a key "
    + "registered to the committer's GitHub account, and the commit was not changed after signing.";
  return pill;
}

// Branch and pull request labels as they look on the cards, without hover cards of their own.
function refPill(kind, label, href = null) {
  // The label sits in its own span so a long branch name is cut short instead of wrapping.
  const node = href ? external(href, "ref") : el("span", "ref");
  node.append(el("span", "ref-text", label));
  node.title = label;
  if (kind === "pr") node.dataset.kind = "pr";
  node.prepend(refIcon(kind));
  return node;
}

// A repository in a hover card: a link to its evaluations when Circus knows the project.
function tipRepo(name, projectId, url) {
  const node = projectId ? link(`#repo/${projectId}`, "tip-repo-name tip-repo-link", name) : el("span", "tip-repo-name", name);
  if (projectId) node.title = `Evaluations of ${name}`;
  return withLogo(node, name, url);
}

// A GitHub repository in a hover card: its evaluations here when Circus builds it, else GitHub.
function repoLabel(slug) {
  const url = `https://github.com/${slug}`;
  const repo = view.data?.repos?.find(item => githubSlug(item.url || "") === slug);
  if (repo) return tipRepo(slug, repo.id, url);
  return withLogo(external(url, "tip-repo-name tip-repo-link", slug), slug.split("/").pop(), url);
}

// A label shown inside a hover card keeps its look but gets no hover card of its own.
function plainLabel(node) {
  delete node.dataset.forge;
  delete node.dataset.info;
  return node;
}

function tipKey(target) {
  return target.dataset.build || target.dataset.run || target.dataset.forge || target.dataset.info;
}

function shown(element) {
  return element.isConnected && element.getClientRects().length > 0;
}

function tipElementFor(key) {
  if (view.tipElement && shown(view.tipElement) && tipKey(view.tipElement) === key) return view.tipElement;
  // The same commit or build can appear several times, some of it in hidden views: take a
  // visible copy, preferably the hovered one or the one nearest to where the card was anchored.
  const value = CSS.escape(key);
  const all = [...document.querySelectorAll(`[data-build="${value}"], [data-run="${value}"], [data-forge="${value}"], [data-info="${value}"]`)]
    .filter(shown);
  const hovered = all.find(element => element.matches(":hover"));
  if (hovered || !view.tipAnchor) return hovered || all[0] || null;
  const distance = element => {
    const box = element.getBoundingClientRect();
    return Math.hypot(box.left - view.tipAnchor.left, box.top - view.tipAnchor.top);
  };
  return all.sort((a, b) => distance(a) - distance(b))[0] || null;
}

function tipContent(target) {
  if (target.dataset.forge) return forgeContent(target.dataset.forge, target);
  if (target.dataset.info) return infoContent(target.dataset.info, target);
  if (target.dataset.build) {
    const entry = view.jobs.get(target.dataset.build);
    if (!entry) return null;
    const {job, evaluation} = entry;
    const pill = el("span", "pill", jobLabel(job));
    pill.dataset.state = job.state;
    if (dependencyFailed(job)) pill.dataset.dependency = "true";
    const parts = [el("div", "tip-name", job.name), pill, row("system", job.system ? systemLabel(job.system) : "—")];
    const worker = workerBadge(job, {card: false});
    if (worker.childNodes.length) {
      const where = job.agent && workerName(job.agent) ? link(`#workers/${job.agent}`, "plain tip-worker", ...worker.childNodes) : worker;
      parts.push(row(job.state === "run" ? "building on" : "built on", where));
    }
    if (evaluation.jobset) parts.push(row("jobset", plainLabel(jobsetInfo(evaluation.project_id, evaluation.jobset))));
    if (job.state === "run") parts.push(row("elapsed", human(jobDuration(job))));
    else if (job.started) parts.push(row("duration", human(jobDuration(job))));
    if (job.started) parts.push(row("started", clock(job.started)));
    const where = el("span", "tip-where");
    where.append(plainLabel(commitLink(evaluation.commit, evaluation.repo_url)), " ",
      tipRepo(evaluation.project, evaluation.project_id, evaluation.repo_url));
    parts.push(row("commit", where));
    if (job.warnings) {
      const count = el("button", "tip-warn");
      count.type = "button";
      count.append(warnIcon(), warningText(job.warnings));
      count.title = "Open the log at the first warning";
      count.addEventListener("click", () => showWarnings(job.id));
      parts.push(row("log", count));
    }
    if (job.error) parts.push(el("div", "tip-error", plainText(job.error).slice(0, 400)));
    const actions = el("div", "tip-actions");
    if (job.state !== "queued") {
      actions.append(action(job.state === "run" ? "Tail log" : "Show log", () => tail(job.id)));
      const raw = link(`/builds/${job.id}/log`, "tip-action", job.log === false ? "Cache log" : "Raw log");
      raw.target = "_blank";
      raw.rel = "noopener";
      actions.append(raw);
    }
    if (job.state === "queued" && view.canBump) actions.append(bumpButton("builds", [job.id], "Bump to front", "tip-action"));
    if (view.evalId !== evaluation.id) actions.append(link(`#eval/${evaluation.id}`, "tip-action", "Evaluation"));
    const site = forge(evaluation.repo_url);
    if (site) actions.append(external(site.commit(evaluation.commit), "tip-action", "Commit ↗"));
    if (site && evaluation.pr) actions.append(external(site.pr(evaluation.pr), "tip-action", `PR #${evaluation.pr} ↗`));
    parts.push(actions);
    return parts;
  }
  if (target.dataset.run) {
    const run = view.runs.get(target.dataset.run);
    if (!run) return null;
    const pill = el("span", "pill", STATE_LABEL[run.result] || run.result);
    pill.dataset.state = run.result;
    const actions = el("div", "tip-actions");
    actions.append(link(`#eval/${run.id}`, "tip-action", "Open evaluation"));
    const site = forge(run.repo_url);
    if (site) actions.append(external(site.commit(run.commit), "tip-action", "Commit ↗"));
    const title = el("div", "tip-name tip-where");
    title.append(tipRepo(run.repo, run.repo_id, run.repo_url), shaLabel(run.commit, run.repo_url));
    return [title, pill,
      row("duration", run.duration == null ? "—" : human(run.duration)), row("evaluated", clock(run.time)),
      ...(run.jobsets > 1 ? [row("jobsets", String(run.jobsets))] : []), actions];
  }
  return null;
}

function placeTip(target) {
  if (!shown(target)) return hideTip();
  const parts = tipContent(target);
  if (!parts) return hideTip();
  tip.replaceChildren(...parts);
  if (view.tipPinned) {
    const close = el("button", "tip-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.addEventListener("click", hideTip);
    tip.prepend(close);
  }
  tip.hidden = false;
  tip.classList.toggle("wide", Boolean(target.dataset.forge || target.dataset.info?.startsWith("repo|")));
  const box = target.getBoundingClientRect();
  view.tipAnchor = {left: box.left, top: box.top};
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;
  let left = box.left + box.width / 2 - width / 2;
  left = Math.max(8, Math.min(left, innerWidth - width - 8));
  let top = box.top - height - 6;
  if (top < 60) top = box.bottom + 6;
  // A worker's slots: beside the row of slots, not over the slot rows of the other
  // workers, so the pointer can go on from slot to slot.
  const slots = target.closest(".slots");
  if (slots) {
    const row = slots.getBoundingClientRect();
    left = row.right + 12 + width <= innerWidth - 8 ? row.right + 12 : row.left - 12 - width;
    left = Math.max(8, left);
    top = Math.max(60, Math.min(box.top + box.height / 2 - height / 2, innerHeight - height - 8));
  }
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function pinTip(target) {
  showTip(target);
  view.tipPinned = true;
  tip.classList.add("pinned");
  placeTip(target);
}

function showTip(target) {
  clearTimeout(hideTimer);
  view.tipTarget = tipKey(target);
  view.tipElement = target;
  placeTip(target);
}

function hideTip() {
  clearTimeout(hideTimer);
  clearTimeout(showTimer);
  view.tipPinned = false;
  tip.classList.remove("pinned");
  tip.hidden = true;
  view.tipTarget = null;
  view.tipElement = null;
  view.tipAnchor = null;
  view.tipHover = false;
}

function hideSoon() {
  if (view.tipPinned) return;
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => { if (!view.tipHover) hideTip(); }, 250);
}

function refreshTip() {
  if (!view.tipTarget || (view.tipHover && !view.tipPinned) || (view.tipPinned && tip.contains(document.activeElement))) return;
  const target = tipElementFor(view.tipTarget);
  if (target) {
    view.tipElement = target;
    placeTip(target);
  }
  else hideTip();
}

function tipFor(event) {
  return event.target.closest?.("[data-build], [data-run], [data-forge], [data-info]");
}

// Hovering an evaluation link ("superseded by evaluation …") lights up that evaluation's card.
function setPeek(id) {
  view.peek = id;
  for (const card of document.querySelectorAll(".eval.peek")) card.classList.remove("peek", "pulse");
  if (!id) return;
  for (const section of document.querySelectorAll(`.eval [data-eval="${CSS.escape(id)}"]`)) {
    // Pulse once on hover; a live refresh rebuilding the card keeps it lit without pulsing again.
    section.closest(".eval")?.classList.add("peek", "pulse");
  }
}
document.addEventListener("pointerover", event => {
  const peek = event.target.closest?.("[data-peek]");
  if (peek && view.peek !== peek.dataset.peek) setPeek(peek.dataset.peek);
});
document.addEventListener("pointerout", event => {
  const peek = event.target.closest?.("[data-peek]");
  if (peek && !peek.contains(event.relatedTarget)) setPeek(null);
});

document.addEventListener("pointerover", event => {
  if (event.pointerType === "touch" || view.tipHover || view.tipPinned) return;
  const target = tipFor(event);
  if (!target) return;
  const key = tipKey(target);
  if (!tip.hidden && view.tipTarget === key) {
    clearTimeout(hideTimer);
    return;
  }
  clearTimeout(showTimer);
  showTimer = setTimeout(() => {
    // A live refresh may have replaced the square meanwhile: look it up again.
    const current = target.isConnected ? target : tipElementFor(key);
    if (current?.matches(":hover")) showTip(current);
  }, tip.hidden ? SHOW_DELAY : SWITCH_DELAY);
});
document.addEventListener("pointerout", event => {
  if (view.tipPinned) return;
  const target = tipFor(event);
  if (!target || target.contains(event.relatedTarget)) return;
  clearTimeout(showTimer);
  if (!tip.contains(event.relatedTarget)) hideSoon();
});
document.addEventListener("pointerdown", event => {
  if (tip.contains(event.target)) return;
  clearTimeout(showTimer);
  // A pinned card closes on a click elsewhere; a click on another square re-pins it there.
  if (view.tipPinned && !event.target.closest?.("button.cell, [data-forge], [data-info]")) hideTip();
}, true);

// A click on a commit, branch, pull request, repository or jobset opens its card instead of
// navigating away; the card holds the links. Modified clicks keep the browser's behaviour.
document.addEventListener("click", event => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const target = event.target.closest?.("[data-forge], [data-info]");
  if (!target || tip.contains(target) || target.dataset.tipClick === "follow") return;
  event.preventDefault();
  event.stopPropagation();
  if (view.tipPinned && view.tipTarget === tipKey(target)) hideTip();
  else pinTip(target);
}, true);
tip.addEventListener("pointerenter", () => {
  clearTimeout(hideTimer);
  view.tipHover = true;
});
tip.addEventListener("pointerleave", () => {
  view.tipHover = false;
  hideSoon();
});
document.addEventListener("focusin", event => {
  if (view.refocusing) return;
  if (view.tipPinned && !tip.contains(event.target)) return;
  if (tip.contains(event.target)) {
    clearTimeout(hideTimer);
    view.tipHover = true;
    return;
  }
  const target = tipFor(event);
  if (target) showTip(target);
});
document.addEventListener("focusout", event => {
  if (view.tipPinned || tip.contains(event.relatedTarget)) return;
  if (tipFor(event) || tip.contains(event.target)) {
    view.tipHover = false;
    hideSoon();
  }
});
document.addEventListener("keydown", event => { if (event.key === "Escape") hideTip(); });
addEventListener("scroll", () => {
  if (view.tipPinned) refreshTip();  // a pinned card follows its square
  else if (!view.tipHover) hideTip();
}, {passive: true});

/* ---------- live connection ---------- */

function setLive(state, text) {
  live.dataset.state = state;
  liveText.textContent = text;
}

function accept(data) {
  view.data = data;
  view.signedOut = false;
  delete document.body.dataset.signedOut;
  notice.textContent = "";
  setLive("live", "live");
  render();
}

// Signed out: one sign-in panel instead of skeletons that look like they are still loading.
function signIn() {
  view.signedOut = true;
  document.body.dataset.signedOut = "";
  notice.textContent = "";
  setLive("error", "signed out");
  const panel = el("div", "signin");
  const anchor = link("/login", "signin-button", "Sign in to Circus");
  panel.append(el("p", null, "Sign in to see the builds, workers and publishing runs."), anchor);
  $("#evals").replaceChildren(panel);
  for (const list of ["#worker-list", "#effect-list", "#repo-list"]) $(list).replaceChildren(panel.cloneNode(true));
}

async function poll() {
  try {
    const response = await fetch("/board", {cache: "no-store"});
    if (response.status === 401 || response.status === 403) return signIn();
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    accept(await response.json());
  } catch (error) {
    setLive("error", "offline");
    notice.textContent = `Circus data is unavailable (${error.message}). Retrying…`;
  }
}

function connect() {
  if (!("EventSource" in window)) {
    poll();
    setInterval(() => { if (!document.hidden) poll(); }, 5000);
    return;
  }
  openStream();
}

// The browser retries a dropped stream by itself, but gives up for good when
// a reconnect gets an error status, like the proxy's 502 while the dashboard
// restarts. Then open a new stream, waiting a little longer each time.
let streamRetry = 1000;
function openStream() {
  const stream = new EventSource("/board/stream");
  stream.onmessage = ({data}) => {
    streamRetry = 1000;
    accept(JSON.parse(data));
  };
  stream.addEventListener("failure", ({data}) => {
    if (data === "401" || data === "403") {
      stream.close();
      signIn();
    } else {
      setLive("error", "Circus unavailable");
    }
  });
  stream.onerror = () => {
    setLive("connecting", "reconnecting");
    if (stream.readyState !== EventSource.CLOSED) return;
    setTimeout(openStream, streamRetry);
    streamRetry = Math.min(streamRetry * 2, 15000);
  };
}

setInterval(() => {
  const now = Date.now() / 1000;
  for (const node of document.querySelectorAll("[data-since]")) {
    node.textContent = (node.dataset.prefix || "") + human(now - Number(node.dataset.since)) + (node.dataset.suffix || "");
  }
  if (view.tipTarget && !tip.hidden) refreshTip();
}, 1000);

addEventListener("hashchange", () => {
  readHash();
  if (currentPage() !== document.body.dataset.page) scrollTo({top: 0});
  if (view.jobsFilter) scrollTo({top: 0, behavior: "smooth"});
  if (!location.hash.startsWith("#build/") && !view.keepSelection) {
    view.follow = true;
    view.selected = null;
  }
  view.keepSelection = false;
  hideTip();
  render();
  if (view.evalId) scrollTo({top: 0, behavior: "smooth"});
});

if (matchMedia("(max-width: 760px)").matches) {
  logSection.dataset.open = "false";
  $("#log-toggle").setAttribute("aria-expanded", "false");
}
/* ---------- keyboard ---------- */

// A selector that finds the focused square, job or card again after a re-render.
function focusKey(node) {
  if (!node || node === document.body) return null;
  if (node.matches(".matrix .cell[data-build]")) return `.matrix .cell[data-build="${CSS.escape(node.dataset.build)}"]`;
  if (node.matches(".job-name[data-job]")) return `.job-name[data-job="${CSS.escape(node.dataset.job)}"]`;
  if (node.matches(".eval[data-key]")) return `.eval[data-key="${CSS.escape(node.dataset.key)}"]`;
  return null;
}

function focusCell(from, to) {
  if (!to) return;
  from.tabIndex = -1;
  to.tabIndex = 0;
  to.focus();
  to.scrollIntoView({block: "nearest"});
}

// Arrow keys move between the squares of a card: left and right in order, up and down
// to the nearest square of the row above or below; Home and End to the first and last.
function moveInCard(cell, key) {
  const cells = [...cell.closest(".eval").querySelectorAll(".matrix .cell")];
  const index = cells.indexOf(cell);
  if (key === "ArrowLeft") return cells[index - 1];
  if (key === "ArrowRight") return cells[index + 1];
  if (key === "Home") return cells[0];
  if (key === "End") return cells.at(-1);
  const here = cell.getBoundingClientRect();
  const down = key === "ArrowDown";
  const rows = cells.map(node => ({node, box: node.getBoundingClientRect()}))
    .filter(({box}) => down ? box.top > here.top + 2 : box.top < here.top - 2);
  if (!rows.length) return null;
  const top = down ? Math.min(...rows.map(({box}) => box.top)) : Math.max(...rows.map(({box}) => box.top));
  const centre = here.left + here.width / 2;
  return rows.filter(({box}) => Math.abs(box.top - top) < 2)
    .sort((a, b) => Math.abs(a.box.left + a.box.width / 2 - centre) - Math.abs(b.box.left + b.box.width / 2 - centre))[0]?.node;
}

// j and k step through what the page lists: the evaluation cards, or on an evaluation's
// page and the jobs pages the job rows. Enter opens the card or tails the job's log.
function listItems() {
  if (currentPage() !== "evals") return [];
  const selector = view.evalId || view.jobsFilter ? "#evals .job-row .job-name" : "#evals .eval[data-key]";
  return [...document.querySelectorAll(selector)].filter(node => node.getClientRects().length);
}

function stepList(delta) {
  const items = listItems();
  if (!items.length) return;
  const active = document.activeElement;
  let index = items.findIndex(item => item === active || item.contains(active) || active?.closest?.(".job-row")?.contains(item));
  if (index < 0) {
    // Nothing focused yet: start at the first item on screen.
    const first = items.findIndex(item => item.getBoundingClientRect().bottom > $(".top").offsetHeight);
    index = delta > 0 ? Math.max(0, first) - 1 : Math.max(0, first) + 1;
  }
  const next = items[Math.min(items.length - 1, Math.max(0, index + delta))];
  next.focus({preventScroll: true});
  next.scrollIntoView({block: "nearest", behavior: calm.matches ? "auto" : "smooth"});
}

// f: the first failed build on the page, with its log.
function firstFailure() {
  const failed = document.querySelector("#evals .matrix .cell.s-fail:not(.dim), #evals .job-row .pill[data-state=\"fail\"]");
  const target = failed?.matches(".cell") ? failed : failed?.closest(".job-row")?.querySelector(".job-name");
  if (!target) return toast("No failed build on this page", "info");
  if (target.matches(".cell")) {
    const current = target.closest(".eval")?.querySelector('.matrix .cell[tabindex="0"]');
    if (current) current.tabIndex = -1;
    target.tabIndex = 0;
  }
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "center", behavior: calm.matches ? "auto" : "smooth"});
  tail(target.dataset.build || target.dataset.job);
}

document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
  const target = event.target;
  if (target.matches?.(".matrix .cell") && ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) {
    event.preventDefault();
    focusCell(target, moveInCard(target, event.key));
    return;
  }
  if (target.closest?.("input, textarea, select, [contenteditable], dialog, .scope-menu, .filter-menu")) return;
  if (event.key === "j" || event.key === "k") {
    event.preventDefault();
    stepList(event.key === "j" ? 1 : -1);
  } else if (event.key === "f") {
    event.preventDefault();
    firstFailure();
  }
});

/* ---------- resizable log column ---------- */

{
  const side = $(".side");
  const handle = $(".side-resize");
  const wide = matchMedia("(min-width: 761px)");
  // The evaluations keep their 640px basis next to the log, or the columns would wrap.
  const room = () => $(".layout").clientWidth - 640 - 24;
  const clamp = width => Math.round(Math.min(Math.max(width, 320), room()));
  const apply = width => {
    const fits = wide.matches && room() >= 320;
    handle.hidden = !fits;
    if (width && fits) side.style.flexBasis = `${clamp(width)}px`;
    else side.style.removeProperty("flex-basis");
    requestAnimationFrame(fitLog);
  };
  const save = width => { try { if (width) localStorage.setItem("log-width", String(width)); else localStorage.removeItem("log-width"); } catch { /* private mode */ } };
  const saved = () => { try { return Number(localStorage.getItem("log-width")) || 0; } catch { return 0; } };
  apply(saved());
  // Measure again whenever the columns' space changes (window resize, the page shown).
  new ResizeObserver(() => apply(saved())).observe($(".layout"));
  handle.addEventListener("pointerdown", event => {
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    handle.classList.add("dragging");
    const right = side.getBoundingClientRect().right;
    const move = moved => apply(right - moved.clientX);
    const up = () => {
      handle.classList.remove("dragging");
      handle.removeEventListener("pointermove", move);
      save(Math.round(side.getBoundingClientRect().width));
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up, {once: true});
    handle.addEventListener("pointercancel", up, {once: true});
  });
  handle.addEventListener("dblclick", () => { save(0); apply(0); });
  handle.addEventListener("keydown", event => {
    const step = {ArrowLeft: 32, ArrowRight: -32}[event.key];
    if (!step) return;
    event.preventDefault();
    const width = clamp(side.getBoundingClientRect().width + step);
    apply(width);
    save(width);
  });
}

/* ---------- search palette ---------- */

const paletteDialog = $("#palette");
const paletteInput = $("#palette-input");
const palette = {items: [], active: 0, remote: {query: "", jobs: []}, timer: null};

// The shared labels without links, for places that are buttons themselves (search results).
function badges(...parts) {
  const node = el("small", "badges");
  for (const part of parts) if (part) node.append(part);
  return node;
}

function shaBadge(commit) {
  return commit ? el("code", "sha", commit.slice(0, 7)) : null;
}

function repoBadge(name, url) {
  return name ? withLogo(el("span", "badge-repo", name), name, url) : null;
}

function jobsetBadge(name) {
  if (!name) return null;
  const node = el("span", "jobset-ref has-icon", name);
  node.prepend(refIcon("jobset"));
  return node;
}

function whereBadge(group) {
  if (group.pr) return refPill("pr", `#${group.pr}`);
  return group.branch ? refPill("branch", group.branch) : null;
}

function paletteNote(...parts) {
  const node = el("small");
  node.append(...parts);
  return node;
}

function labelOf(...parts) {
  const node = el("span", "palette-label");
  for (const part of parts) {
    if (part == null || part === "") continue;
    node.append(typeof part === "string" ? part : part);
  }
  return node;
}

function paletteEntries(query) {
  const entries = [];
  const add = (section, mark, label, keywords, run, hint = "") => entries.push({section, mark, label, keywords: keywords.toLowerCase(), run, hint});
  const go = hash => () => { location.hash = hash; };
  const data = view.data;
  for (const [hash, name] of [["#", "Evaluations"], ["#repos", "Repositories"], ["#workers", "Workers"], ["#effects", "Effects"],
    ["#jobs/fail", "Failed jobs"], ["#jobs/run", "Running jobs"], ["#jobs/queued", "Queued jobs"]]) {
    add("Go to", "go", labelOf(name), `go page ${name}`, go(hash));
  }
  if (!data) return entries;
  for (const group of boardGroups()) {
    const subject = subjectOf(group).text;
    const where = group.pr ? `PR #${group.pr}` : group.branch;
    add("Evaluations", `s-${group.counts.fail ? "fail" : group.finished ? "ok" : "run"}`,
      labelOf(repoBadge(group.project, group.repo_url), el("span", "palette-subject", subject),
        badges(shaBadge(group.commit), whereBadge(group), ago(group.time))),
      `eval evaluation ${group.project} ${subject} ${group.commit} ${where || ""} ${group.evaluations.map(row => row.jobset).join(" ")}`,
      go(`#eval/${group.id}`), `${group.counts.ok}/${group.total}`);
  }
  for (const repo of data.repos || []) {
    const last = repo.runs.at(-1);
    add("Repositories", `s-${last?.result || "queued"}`, labelOf(withLogo(el("span", "mono", repo.name), repo.name, repo.url), el("small", null, repo.pass_rate == null ? "" : ` · ${repo.pass_rate}% pass`)),
      `repo repository project ${repo.name}`, go(`#repo/${repo.id}`), "evaluations");
    const site = forge(repo.url);
    if (site) add("Repositories", "go", labelOf("Open", repoBadge(repo.name, repo.url), "on the forge"), `github forge open ${repo.name}`, () => window.open(site.base, "_blank", "noopener"), "↗");
  }
  for (const worker of data.workers) {
    const busy = worker.running?.length ? ` · ${worker.running.map(entry => entry.job.name).join(", ")}` : "";
    add("Workers", worker.jobs ? "s-run" : worker.status === "offline" ? "s-skip" : "s-ok",
      labelOf(el("span", "mono", worker.name), paletteNote(" · ", systemLabel(worker.system), ` · ${worker.jobs ? `${worker.jobs}/${worker.max_jobs} busy` : worker.status}${busy}`)),
      `worker builder ${worker.name} ${worker.system} ${worker.status} ${(worker.running || []).map(entry => entry.job.name).join(" ")}`, go("#workers"));
  }
  if (query.length >= 2) {
    const seen = new Set();
    const jobEntry = (section, entry) => {
      if (seen.has(entry.job.id)) return;
      seen.add(entry.job.id);
      const {job, evaluation} = entry;
      add(section, `s-${job.state}`, labelOf(el("span", "mono", job.name),
        badges(repoBadge(evaluation.project, evaluation.repo_url), shaBadge(evaluation.commit), jobsetBadge(evaluation.jobset), job.system ? systemLabel(job.system) : null)),
        `job build log ${job.name} ${evaluation.project} ${evaluation.commit} ${evaluation.jobset || ""} ${job.system} ${STATE_LABEL[job.state]}`,
        () => openBuild(entry), STATE_LABEL[job.state]);
    };
    for (const [, entry] of view.jobs) jobEntry("Jobs on the board", entry);
    if (palette.remote.query && query.toLowerCase().includes(palette.remote.query.toLowerCase())) {
      for (const entry of palette.remote.jobs) jobEntry("Builds in Circus", entry);
    }
  }
  return entries;
}

function renderPalette() {
  const query = paletteInput.value.trim();
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  const perSection = {};
  const items = [];
  for (const item of paletteEntries(query)) {
    if (!terms.every(term => item.keywords.includes(term))) continue;
    if (!terms.length && item.section !== "Go to" && item.section !== "Evaluations") continue;
    perSection[item.section] = (perSection[item.section] || 0) + 1;
    if (perSection[item.section] > (item.section.startsWith("Jobs") || item.section.startsWith("Builds") ? 25 : 12)) continue;
    items.push(item);
  }
  palette.items = items;
  palette.active = Math.min(palette.active, Math.max(0, items.length - 1));
  const list = $("#palette-list");
  list.replaceChildren();
  if (!items.length) {
    list.append(el("div", "palette-empty", query.length >= 2 ? "Nothing matches yet; searching every build…" : "Type a repository, commit, job, worker or page."));
    holdPaletteHeight();
    return;
  }
  let section = null;
  items.forEach((item, index) => {
    if (item.section !== section) {
      section = item.section;
      list.append(el("div", "palette-section", section));
    }
    const node = el("button", "palette-item");
    node.type = "button";
    node.id = `palette-item-${index}`;
    node.setAttribute("role", "option");
    node.setAttribute("aria-selected", String(index === palette.active));
    const mark = el("span", `mark ${item.mark}`);
    node.append(mark, el("span", "text"), el("span", "hint", item.hint));
    node.querySelector(".text").append(item.label);
    node.addEventListener("click", () => runPalette(index));
    node.addEventListener("mousemove", () => {
      if (palette.active !== index) {
        palette.active = index;
        highlightPalette();
      }
    });
    list.append(node);
  });
  highlightPalette();
  holdPaletteHeight();
}

// Phones: the palette is a bottom sheet sized to its content, so a shorter
// result list would move the sheet's top edge and the search box with it.
// While it is open, the sheet keeps the tallest height it has had.
const phoneScreen = matchMedia("(max-width: 760px)");
function holdPaletteHeight() {
  if (!paletteDialog.open || !phoneScreen.matches) return;
  paletteDialog.style.minHeight = `min(${paletteDialog.offsetHeight}px, 88dvh)`;
}

function highlightPalette() {
  $("#palette-list").querySelectorAll(".palette-item").forEach((node, index) => node.setAttribute("aria-selected", String(index === palette.active)));
  const active = $(`#palette-item-${palette.active}`);
  active?.scrollIntoView({block: "nearest"});
  paletteInput.setAttribute("aria-activedescendant", active ? active.id : "");
}

function runPalette(index) {
  const item = palette.items[index];
  if (!item) return;
  paletteDialog.close();
  item.run();
}

async function searchBuilds(query) {
  try {
    const response = await fetch(`/board/search?q=${encodeURIComponent(query)}`, {cache: "no-store"});
    if (!response.ok) return;
    const data = await response.json();
    if (paletteInput.value.trim() !== query) return;
    palette.remote = {query, jobs: data.jobs};
    for (const entry of data.jobs) if (!view.jobs.has(entry.job.id)) view.jobs.set(entry.job.id, entry);
    renderPalette();
  } catch { /* the remote part is a bonus */ }
}

function openPalette() {
  hideTip();
  palette.active = 0;
  paletteInput.value = "";
  renderPalette();
  if (!paletteDialog.open) paletteDialog.showModal();
  holdPaletteHeight();
  paletteInput.focus();
}

$("#palette-open").addEventListener("click", openPalette);
paletteInput.addEventListener("input", () => {
  palette.active = 0;
  renderPalette();
  clearTimeout(palette.timer);
  const query = paletteInput.value.trim();
  if (query.length >= 2) palette.timer = setTimeout(() => searchBuilds(query), 250);
});
paletteInput.addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); palette.active = Math.min(palette.items.length - 1, palette.active + 1); highlightPalette(); }
  if (event.key === "ArrowUp") { event.preventDefault(); palette.active = Math.max(0, palette.active - 1); highlightPalette(); }
  if (event.key === "Enter") { event.preventDefault(); runPalette(palette.active); }
});
paletteDialog.addEventListener("click", event => { if (event.target === paletteDialog) paletteDialog.close(); });
paletteDialog.addEventListener("close", () => { paletteDialog.style.minHeight = ""; });
document.addEventListener("keydown", event => {
  const typing = event.target.closest?.("input, textarea, select, [contenteditable]");
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    if (paletteDialog.open) paletteDialog.close();
    else openPalette();
  } else if (event.key === "/" && !typing && !paletteDialog.open) {
    event.preventDefault();
    openPalette();
  }
});

// Phones: flick up on the tab bar to open the palette, pull the sheet down to close it.
{
  let start = null;
  const tabs = $(".nav");
  tabs.addEventListener("touchstart", event => {
    const touch = event.touches[0];
    start = event.touches.length === 1 ? {x: touch.clientX, y: touch.clientY} : null;
  }, {passive: true});
  tabs.addEventListener("touchend", event => {
    const touch = event.changedTouches[0];
    if (!start || !touch) return;
    const dx = touch.clientX - start.x;
    const dy = touch.clientY - start.y;
    start = null;
    if (dy < -40 && Math.abs(dy) > 2 * Math.abs(dx)) openPalette();
  }, {passive: true});
  tabs.addEventListener("touchcancel", () => { start = null; }, {passive: true});
}
{
  let start = null;
  let dy = 0;
  paletteDialog.addEventListener("touchstart", event => {
    const list = $("#palette-list");
    start = event.touches.length === 1 && (!list.contains(event.target) || list.scrollTop <= 0) ? event.touches[0].clientY : null;
    dy = 0;
  }, {passive: true});
  paletteDialog.addEventListener("touchmove", event => {
    if (start === null) return;
    dy = event.touches[0].clientY - start;
    paletteDialog.style.transform = dy > 0 ? `translateY(${dy}px)` : "";
  }, {passive: true});
  const finish = () => {
    if (start === null) return;
    start = null;
    paletteDialog.style.transform = "";
    if (dy > 80) paletteDialog.close();
  };
  paletteDialog.addEventListener("touchend", finish, {passive: true});
  paletteDialog.addEventListener("touchcancel", () => { dy = 0; finish(); }, {passive: true});
}

const sortSelect = $("#repo-sort");
// Failing repositories first unless another order was picked once.
try { sortSelect.value = localStorage.getItem("repo-sort") || "failing"; } catch { sortSelect.value = "failing"; }
if (!sortSelect.value) sortSelect.value = "failing";
$("#repo-filter").addEventListener("input", () => { if (view.data) renderRepos(view.data.repos); });
$("#repo-filter").addEventListener("keydown", event => {
  if (event.key === "Escape" && event.target.value) {
    event.stopPropagation();
    event.target.value = "";
    if (view.data) renderRepos(view.data.repos);
  }
});
sortSelect.addEventListener("change", () => {
  try { localStorage.setItem("repo-sort", sortSelect.value); } catch { /* private mode */ }
  if (view.data) renderRepos(view.data.repos);
});

readHash();
renderLoading();
if (view.evalId) loadDetail(view.evalId);
connect();
loadPermissions();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", {scope: "/"}).catch(() => { /* installability is optional */ });
}
