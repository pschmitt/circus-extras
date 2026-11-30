const $ = selector => document.querySelector(selector);
const notice = $("#notice");
const live = $("#live");
const liveText = $("#live-text");
const tip = $("#tip");
const logSection = $("#log");
const logBody = $("#log-body");
const followButton = $("#follow");
const MAX_LOG_LINES = 2000;
const ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const STATE_LABEL = {ok: "succeeded", fail: "failed", run: "running", queued: "queued", skip: "cancelled"};

const view = {
  data: null,
  jobs: new Map(),        // build id -> {job, evaluation}
  runs: new Map(),        // evaluation id -> repo run (history bars)
  repo: null,             // project id filter
  selected: null,         // build id picked by the viewer
  follow: true,
  log: {id: null, state: null, stream: null, lines: 0},
  extra: new Map(),       // builds opened by permalink that are not on the board
  tipTarget: null,
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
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

function clock(epoch) {
  return epoch ? new Date(epoch * 1000).toLocaleString(undefined, {dateStyle: "short", timeStyle: "medium"}) : "—";
}

/* ---------- routing ---------- */

function readHash() {
  const [page, id] = location.hash.slice(1).split("/");
  view.repo = null;
  if ((page === "repo" || page === "project") && ID.test(id || "")) view.repo = id;
  if (page === "build" && ID.test(id || "")) {
    view.selected = id;
    view.follow = false;
  }
}

function setHash(hash) {
  history.replaceState(null, "", hash || location.pathname);
}

/* ---------- board rendering ---------- */

function renderTotals(totals) {
  const finished = totals.total - totals.running - totals.queued;
  const tiles = [
    ["Total builds", fmt(totals.total), "all tracked builds"],
    ["Succeeded", fmt(totals.succeeded), totals.total ? `${Math.round(100 * totals.succeeded / totals.total)}% of all builds` : "", "ok"],
    ["Failed", fmt(totals.failed), totals.total ? `${(100 * totals.failed / totals.total).toFixed(2)}% of all builds` : "", "fail"],
    ["Running", fmt(totals.running), `${totals.workers_online}/${totals.workers_total} workers online`, "run"],
    ["Queued", fmt(totals.queued), "pending now"],
    ["Success rate", totals.success_rate == null ? "—" : `${totals.success_rate}%`, `of ${fmt(finished)} finished`, "ok"],
  ];
  $("#totals").replaceChildren(...tiles.map(([label, value, sub, tone]) => {
    const tile = el("div", "stat");
    if (tone) tile.dataset.tone = tone;
    tile.append(el("span", null, label), el("strong", null, value), el("small", null, sub));
    return tile;
  }));
}

function renderRepos(repos) {
  const chips = [{id: null, name: "All"}, ...repos].map(repo => {
    const chip = el("button", "chip", repo.name);
    chip.type = "button";
    chip.setAttribute("aria-pressed", String(view.repo === repo.id));
    chip.addEventListener("click", () => pickRepo(repo.id));
    return chip;
  });
  $("#chips").replaceChildren(...chips);

  view.runs.clear();
  const rows = repos.map(repo => {
    const row = el("button", "repo");
    row.type = "button";
    row.setAttribute("aria-pressed", String(view.repo === repo.id));
    const last = repo.runs.at(-1);
    row.style.setProperty("--edge", last ? `var(--${last.result === "ok" ? "ok" : last.result === "fail" ? "fail" : last.result === "run" ? "run" : "queued"})` : "var(--queued)");
    const rate = el("span", "repo-rate", repo.pass_rate == null ? "—" : `${repo.pass_rate}%`);
    rate.dataset.tone = repo.pass_rate == null ? "" : repo.pass_rate >= 90 ? "ok" : repo.pass_rate >= 50 ? "warn" : "fail";
    const bars = el("span", "bars");
    const longest = Math.max(1, ...repo.runs.map(run => run.duration || 0));
    for (const run of repo.runs) {
      view.runs.set(run.id, {...run, repo: repo.name});
      const bar = el("span", `bar-run r-${run.result}`);
      bar.dataset.run = run.id;
      bar.style.height = `${run.duration ? Math.max(3, Math.round(run.duration / longest * 22)) : run.result === "run" ? 22 : 3}px`;
      bars.append(bar);
    }
    const meta = el("span", "repo-meta", `${repo.median == null ? "no passing run" : human(repo.median) + " median"} · ${ago(last?.time) || "never"}`);
    row.append(el("span", "repo-name", repo.name), rate, bars, meta);
    row.addEventListener("click", () => pickRepo(view.repo === repo.id ? null : repo.id));
    return row;
  });
  $("#repos").replaceChildren(...(rows.length ? rows : [el("p", "empty", "No repositories.")]));
}

function effectChips(effects) {
  const box = el("span", "effects");
  for (const effect of effects || []) {
    const state = effect.state.toLowerCase();
    const chip = el("span", "effect", `${effect.name} · ${effect.state}`);
    chip.dataset.tone = /success|succeeded|done|published|ok/.test(state) ? "ok" : /fail|error/.test(state) ? "fail" : "";
    box.append(chip);
  }
  return box;
}

function renderEvaluations(evaluations, effects) {
  const shown = evaluations.filter(row => !view.repo || row.project_id === view.repo);
  const repo = view.data.repos.find(row => row.id === view.repo);
  $("#scope").textContent = `· ${repo ? repo.name : view.repo ? "filtered" : "all repositories"}`;
  const target = currentTarget();
  const cards = shown.map(evaluation => {
    const card = el("article", "eval");
    const head = el("div", "eval-head");
    const where = evaluation.pr ? `PR #${evaluation.pr}` : evaluation.branch || evaluation.jobset;
    head.append(
      el("code", "sha", evaluation.commit.slice(0, 7)),
      el("span", "subject", evaluation.subject || evaluation.jobset || "evaluation"),
      el("span", "eval-meta", [evaluation.project, where, ago(evaluation.time)].filter(Boolean).join(" · ")),
    );
    card.append(head);

    if (evaluation.status === "pending" || evaluation.status === "running") {
      const done = evaluation.attrs_total ? ` · ${evaluation.attrs_done || 0}/${evaluation.attrs_total} attributes` : "";
      card.append(el("span", "eval-note", `evaluating${done}`));
    } else if (evaluation.error) {
      const note = el("span", "eval-note", evaluation.error);
      note.dataset.tone = "fail";
      card.append(note);
    }

    if (evaluation.jobs.length) {
      const matrix = el("div", "matrix");
      matrix.setAttribute("role", "group");
      const c = evaluation.counts;
      matrix.setAttribute("aria-label", `${evaluation.commit.slice(0, 7)}: ${c.ok} of ${evaluation.jobs.length} jobs succeeded, ${c.fail} failed, ${c.run} running`);
      for (const job of evaluation.jobs) {
        const cell = el("button", `cell s-${job.state}`);
        cell.type = "button";
        cell.dataset.build = job.id;
        cell.setAttribute("aria-label", `${job.name}, ${STATE_LABEL[job.state]}`);
        if (job.id === target?.id) cell.classList.add("selected");
        matrix.append(cell);
      }
      card.append(matrix);
    }

    const c = evaluation.counts;
    const total = evaluation.jobs.length || 1;
    const foot = el("div", "eval-foot");
    const progress = el("span", "progress");
    for (const [key, count] of [["ok", c.ok], ["fail", c.fail], ["run", c.run]]) {
      const part = el("i", `p-${key}`);
      part.style.width = `${100 * count / total}%`;
      progress.append(part);
    }
    const ok = el("span");
    ok.append(el("strong", null, String(c.ok)), `/${evaluation.jobs.length} ok`);
    const failed = el("span", c.fail ? "failed" : null, `${c.fail} failed`);
    const running = el("span", null, `${c.run} running · ${c.queued} queued`);
    const duration = el("span");
    if (evaluation.finished) duration.textContent = human(evaluation.duration);
    else {
      const first = Math.min(...evaluation.jobs.map(job => job.started || Infinity), Infinity);
      const since = Number.isFinite(first) ? first : evaluation.time;
      duration.dataset.since = String(since);
      duration.dataset.suffix = " elapsed";
      duration.textContent = `${human(Date.now() / 1000 - since)} elapsed`;
    }
    foot.append(progress, ok, failed, running, duration, effectChips(effects[evaluation.commit]));
    card.append(foot);
    return card;
  });
  $("#evals").replaceChildren(...(cards.length ? cards : [el("p", "empty", view.repo ? "No recent evaluations for this repository." : "No evaluations yet.")]));
}

function renderWorkers(workers) {
  const busy = workers.reduce((sum, worker) => sum + worker.jobs, 0);
  const slots = workers.reduce((sum, worker) => sum + worker.max_jobs, 0);
  $("#workers-sum").textContent = `${busy}/${slots} slots`;
  $("#workers").replaceChildren(...(workers.length ? workers.map(worker => {
    const row = el("div", "worker");
    const status = el("span", "worker-status", worker.jobs ? `${worker.jobs}/${worker.max_jobs} busy` : worker.status.toLowerCase());
    status.dataset.busy = String(worker.jobs > 0);
    const pips = el("span", "slots");
    for (let slot = 0; slot < Math.min(worker.max_jobs, 16); slot++) pips.append(el("i", slot < worker.jobs ? "on" : null));
    row.append(el("span", "worker-name", worker.name), status, pips, el("span", "worker-system", worker.system));
    return row;
  }) : [el("p", "empty", "No workers registered.")]));
}

function render() {
  const data = view.data;
  if (!data) return;
  view.jobs.clear();
  for (const evaluation of data.evaluations) {
    for (const job of evaluation.jobs) view.jobs.set(job.id, {job, evaluation});
  }
  renderTotals(data.totals);
  renderRepos(data.repos);
  renderEvaluations(data.evaluations, data.effects || {});
  renderWorkers(data.workers);
  syncLog();
  refreshTip();
}

function pickRepo(id) {
  view.repo = id;
  setHash(id ? `#repo/${id}` : "");
  render();
}

/* ---------- log panel ---------- */

function currentTarget() {
  if (!view.follow && view.selected) {
    return view.jobs.get(view.selected)?.job || view.extra.get(view.selected) || {id: view.selected, name: "loading…", state: "queued"};
  }
  const visible = view.data?.evaluations.filter(row => !view.repo || row.project_id === view.repo) || [];
  for (const evaluation of visible) {
    const running = evaluation.jobs.find(job => job.state === "run");
    if (running) return running;
  }
  for (const evaluation of visible) {
    const finished = evaluation.jobs.filter(job => job.completed).sort((a, b) => b.completed - a.completed)[0];
    if (finished) return finished;
  }
  return null;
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

function lineClass(text) {
  if (/\berror\b|failed|FAILED|panicked/.test(text)) return "l-err";
  if (/\bwarning\b/i.test(text)) return "l-warn";
  if (/test result: ok|succeeded|\bpassed\b/.test(text)) return "l-ok";
  if (/^running phase|^(building|evaluating) /.test(text)) return "l-step";
  if (/^copying path|^substitut|^post-installation|^shrinking|^patching|^checking for references/.test(text)) return "l-dim";
  return null;
}

function appendLines(lines) {
  const atEnd = logBody.scrollTop + logBody.clientHeight >= logBody.scrollHeight - 24;
  const cursor = logBody.querySelector(".cursor");
  const fragment = document.createDocumentFragment();
  for (const text of lines) {
    fragment.append(el("span", lineClass(text), text), "\n");
    view.log.lines++;
  }
  logBody.insertBefore(fragment, cursor);
  while (view.log.lines > MAX_LOG_LINES && logBody.firstChild !== cursor) {
    logBody.firstChild.remove();
    if (logBody.firstChild?.nodeType === Node.TEXT_NODE) logBody.firstChild.remove();
    view.log.lines--;
  }
  if (atEnd) logBody.scrollTop = logBody.scrollHeight;
}

function resetLog(withCursor) {
  view.log.stream?.close();
  view.log.stream = null;
  view.log.lines = 0;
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
        appendLines(["— live log disconnected; select the job again to reconnect —"]);
      }
    };
    return;
  }
  resetLog(false);
  if (job.state === "queued") {
    appendLines([`waiting for a ${job.system || "matching"} worker…`]);
    return;
  }
  const id = job.id;
  try {
    const response = await fetch(`/builds/${id}/log`, {cache: "no-store"});
    if (view.log.id !== id) return;
    const text = response.ok ? await response.text() : "No log available.";
    appendLines(text.replace(/\n$/, "").split("\n").slice(-MAX_LOG_LINES));
    logBody.scrollTop = logBody.scrollHeight;
  } catch {
    if (view.log.id === id) appendLines(["No log available."]);
  }
}

function syncLog() {
  if (!view.follow && view.selected && !view.jobs.has(view.selected)) loadExtra(view.selected);
  const job = currentTarget();
  followButton.setAttribute("aria-pressed", String(view.follow));
  followButton.textContent = view.follow ? "following" : "follow running";
  const dot = $("#log-dot");
  if (!job) {
    $("#log-job").textContent = "no build selected";
    $("#log-meta").textContent = "";
    dot.dataset.state = "";
    return;
  }
  const owner = view.jobs.get(job.id)?.evaluation;
  $("#log-job").textContent = job.name;
  const duration = job.started ? human(jobDuration(job)) : "";
  $("#log-meta").textContent = [owner?.commit.slice(0, 7), owner?.project, STATE_LABEL[job.state], duration].filter(Boolean).join(" · ");
  dot.dataset.state = job.state;
  // A running job that finished keeps its streamed log; anything else reloads.
  const finishedStream = view.log.id === job.id && view.log.state === "run" && job.state !== "run";
  if (view.log.id !== job.id || (view.log.state !== job.state && !finishedStream)) openLog(job);
  else if (finishedStream) view.log.state = job.state;
}

followButton.addEventListener("click", () => {
  if (view.follow) {
    view.selected = currentTarget()?.id || null;
    view.follow = false;
    if (view.selected) setHash(`#build/${view.selected}`);
  } else {
    view.follow = true;
    view.selected = null;
    setHash(view.repo ? `#repo/${view.repo}` : "");
  }
  render();
});

$("#log-toggle").addEventListener("click", () => {
  if (!matchMedia("(max-width: 760px)").matches) return;
  const open = logSection.dataset.open !== "true";
  logSection.dataset.open = String(open);
  $("#log-toggle").setAttribute("aria-expanded", String(open));
});

$("#evals").addEventListener("click", event => {
  const cell = event.target.closest("button.cell");
  if (!cell) return;
  view.selected = cell.dataset.build;
  view.follow = false;
  setHash(`#build/${view.selected}`);
  logSection.dataset.open = "true";
  $("#log-toggle").setAttribute("aria-expanded", "true");
  render();
});

/* ---------- hover popover ---------- */

function row(label, value) {
  const line = el("div", "tip-row");
  line.append(el("span", null, label), el("b", null, value));
  return line;
}

function tipContent(target) {
  if (target.dataset.build) {
    const entry = view.jobs.get(target.dataset.build);
    if (!entry) return null;
    const {job, evaluation} = entry;
    const pill = el("span", "pill", STATE_LABEL[job.state]);
    pill.dataset.state = job.state;
    const parts = [el("div", "tip-name", job.name), pill, row("system", job.system || "—")];
    if (job.state === "run") parts.push(row("elapsed", human(jobDuration(job))));
    else if (job.started) parts.push(row("duration", human(jobDuration(job))));
    if (job.started) parts.push(row("started", clock(job.started)));
    parts.push(row("commit", `${evaluation.commit.slice(0, 7)} · ${evaluation.project}`));
    if (job.error) parts.push(el("div", "tip-error", job.error));
    parts.push(el("div", "tip-hint", "click to tail the log"));
    return parts;
  }
  if (target.dataset.run) {
    const run = view.runs.get(target.dataset.run);
    if (!run) return null;
    const pill = el("span", "pill", STATE_LABEL[run.result] || run.result);
    pill.dataset.state = run.result;
    return [el("div", "tip-name", `${run.repo} · ${run.commit.slice(0, 7)}`), pill,
      row("duration", run.duration == null ? "—" : human(run.duration)), row("evaluated", clock(run.time))];
  }
  return null;
}

function placeTip(target) {
  const parts = tipContent(target);
  if (!parts) return hideTip();
  tip.replaceChildren(...parts);
  tip.hidden = false;
  const box = target.getBoundingClientRect();
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;
  let left = box.left + box.width / 2 - width / 2;
  left = Math.max(8, Math.min(left, innerWidth - width - 8));
  let top = box.top - height - 8;
  if (top < 60) top = box.bottom + 8;
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function hideTip() {
  tip.hidden = true;
  view.tipTarget = null;
}

function refreshTip() {
  if (!view.tipTarget) return;
  const key = view.tipTarget;
  const target = document.querySelector(`[data-build="${key}"], [data-run="${key}"]`);
  if (target) placeTip(target);
  else hideTip();
}

function tipFor(event) {
  return event.target.closest?.("[data-build], [data-run]");
}

document.addEventListener("pointerover", event => {
  if (event.pointerType === "touch") return;
  const target = tipFor(event);
  if (!target) return;
  view.tipTarget = target.dataset.build || target.dataset.run;
  placeTip(target);
});
document.addEventListener("pointerout", event => {
  const target = tipFor(event);
  if (target && !target.contains(event.relatedTarget)) hideTip();
});
document.addEventListener("focusin", event => {
  const target = tipFor(event);
  if (!target) return;
  view.tipTarget = target.dataset.build || target.dataset.run;
  placeTip(target);
});
document.addEventListener("focusout", event => { if (tipFor(event)) hideTip(); });
document.addEventListener("keydown", event => { if (event.key === "Escape") hideTip(); });
addEventListener("scroll", hideTip, {passive: true});

/* ---------- live connection ---------- */

function setLive(state, text) {
  live.dataset.state = state;
  liveText.textContent = text;
}

function accept(data) {
  view.data = data;
  notice.textContent = "";
  setLive("live", "live");
  render();
}

function signIn() {
  const link = el("a", null, "Sign in to Circus");
  link.href = "/login";
  notice.replaceChildren(link, " to see the builds.");
  setLive("error", "signed out");
}

let polling = null;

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
    polling = setInterval(() => { if (!document.hidden) poll(); }, 5000);
    return;
  }
  const stream = new EventSource("/board/stream");
  stream.onmessage = ({data}) => accept(JSON.parse(data));
  stream.addEventListener("failure", ({data}) => {
    if (data === "401" || data === "403") {
      stream.close();
      signIn();
    } else {
      setLive("error", "Circus unavailable");
    }
  });
  stream.onerror = () => setLive("connecting", "reconnecting");
}

setInterval(() => {
  const now = Date.now() / 1000;
  for (const node of document.querySelectorAll("[data-since]")) {
    node.textContent = human(now - Number(node.dataset.since)) + (node.dataset.suffix || "");
  }
  if (view.tipTarget && !tip.hidden) refreshTip();
  if (view.data) {
    const job = currentTarget();
    if (job?.state === "run") {
      const owner = view.jobs.get(job.id)?.evaluation;
      $("#log-meta").textContent = [owner?.commit.slice(0, 7), owner?.project, "running", human(jobDuration(job))].filter(Boolean).join(" · ");
    }
  }
}, 1000);

addEventListener("hashchange", () => {
  readHash();
  if (!location.hash.startsWith("#build/")) {
    view.follow = true;
    view.selected = null;
  }
  render();
});

if (matchMedia("(max-width: 760px)").matches) {
  logSection.dataset.open = "false";
  $("#log-toggle").setAttribute("aria-expanded", "false");
}
readHash();
connect();
