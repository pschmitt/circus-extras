const notice = document.querySelector("#notice");
const summary = document.querySelector("#summary");
const view = document.querySelector("#view");
let logStream;
let navigation = 0;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function get(path, kind = "json") {
  const response = await fetch(path, { cache: "no-store" });
  if (!response.ok) throw Object.assign(new Error(`Circus returned HTTP ${response.status}`), {status: response.status});
  return response[kind]();
}

function link(text, href) {
  const node = element("a", text);
  node.href = href;
  return node;
}

function state(value, label = value) {
  const node = element("span", label, "state");
  node.dataset.state = value.toLowerCase().replaceAll(" ", "_");
  return node;
}

function row(...cells) {
  const node = element("div", null, "row");
  node.append(...cells);
  return node;
}

function rows(items) {
  const list = element("div", null, "rows");
  list.append(...items);
  return list;
}

function showBuild(build, title = build.job_name) {
  const name = element("span");
  name.append(link(title, `#build/${build.id}`));
  if (build.project_name) name.append(element("small", build.project_name));
  return row(
    name,
    state(build.status || "unknown", build.status_text || build.status),
    element("small", build.system || "—"),
  );
}

function renderMetrics(data) {
  summary.replaceChildren();
  const values = [
    ["Pending", data.pending_builds],
    ["Running", data.running_builds],
    ["Completed", data.completed_builds],
    ["Workers online", data.worker_online],
  ];
  for (const [label, total] of values) {
    const metric = element("div", null, "metric");
    metric.append(element("strong", total), element("span", label));
    summary.append(metric);
  }
}

async function displayBuild(id, request) {
  if (!/^[0-9a-f-]{36}$/.test(id)) throw new Error("Invalid build ID");
  const [build, dependencies] = await Promise.all([
    get(`/builds/${id}`), get(`/builds/${id}/dependencies`),
  ]);
  if (request !== navigation) return;
  summary.replaceChildren();
  const log = element("pre");
  log.tabIndex = 0;
  view.replaceChildren(link("All builds", "#builds"), element("h2", build.job_name),
    state(build.status), element("h2", "Build log"), log);
  if (dependencies.length) {
    view.append(element("h2", "Dependencies"), rows(dependencies.map(build => showBuild(build))));
  }
  if (build.status !== "running") {
    log.textContent = await get(`/builds/${id}/log`, "text").catch(() => "No log available.");
    log.scrollTop = log.scrollHeight;
    return;
  }
  logStream = new EventSource(`/builds/${id}/log/stream`);
  logStream.onmessage = ({data}) => {
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 16;
    log.append(document.createTextNode(data + "\n"));
    if (atEnd) log.scrollTop = log.scrollHeight;
  };
  logStream.addEventListener("done", () => display());
  logStream.onerror = () => {
    logStream?.close();
    notice.textContent = "The live log disconnected. Reload the build to reconnect.";
  };
}

async function display() {
  const request = ++navigation;
  logStream?.close();
  logStream = null;
  const [page = "builds", id] = (location.hash.slice(1) || "builds").split("/");
  for (const tab of document.querySelectorAll("nav a")) {
    if (tab.hash === `#${page}`) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  try {
    if (page === "build") {
      await displayBuild(id, request);
    } else if (page === "project") {
      if (!/^[0-9a-f-]{36}$/.test(id)) throw new Error("Invalid project ID");
      const builds = await get(`/projects/${id}/builds`);
      if (request !== navigation) return;
      summary.replaceChildren();
      view.replaceChildren(link("All projects", "#projects"), element("h2", "Recent project builds"),
        builds.length ? rows(builds.map(build => showBuild(build))) : element("p", "No builds."));
    } else if (page === "effects") {
      const effects = await get("/effects");
      if (request !== navigation) return;
      summary.replaceChildren();
      const blocks = effects.map(snapshot => {
        const block = element("section");
        block.append(element("h2", snapshot.commit.slice(0, 12)), rows(snapshot.effects.map(effect =>
          row(element("span", effect.name), state(effect.state), element("span")))));
        return block;
      });
      view.replaceChildren(element("h2", "Publishing effects"),
        ...(blocks.length ? blocks : [element("p", "No effect results.")]));
    } else {
      const data = await get("/operator/overview");
      if (request !== navigation) return;
      renderMetrics(data);
      let items;
      let title;
      if (page === "workers") {
        title = "Workers";
        items = data.workers.map(worker => row(
          element("span", worker.name),
          state(worker.status_text),
          element("small", `${worker.current_jobs} / ${worker.max_jobs} jobs`),
        ));
      } else if (page === "projects") {
        title = "Projects";
        items = data.projects.map(project => row(
          link(project.name, `#project/${project.id}`),
          state(project.last_eval_status),
          element("small", `${project.queued_jobs} queued`),
        ));
      } else {
        title = "Recent builds";
        items = data.recent_builds.map(build => showBuild(build));
      }
      view.replaceChildren(element("h2", title), items.length ? rows(items) : element("p", "No entries."));
    }
    if (request === navigation) notice.textContent = "";
  } catch (error) {
    if (request !== navigation) return;
    if (error.status === 401) notice.replaceChildren(link("Sign in to Circus", "/login"));
    else notice.textContent = error.message;
  }
}

window.addEventListener("hashchange", display);
display();
window.setInterval(() => {
  if (!document.hidden && !location.hash.startsWith("#build/")) display();
}, 15_000);
