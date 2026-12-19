/* The task list is a projection of job/list and job/read. A PTY belongs to its
 * checkout even when the user switches tabs or opens a different session. */

export function register(host) {
  const { look, change } = host.api;
  const { el, rowOf, state, formatBytes } = host.dom;
  const { jobs, stoppingJobs } = state;
  let current;
  let timer;
  let loading = null;
  let watching = false;
  let selectedJob = null;

  function button(label, handler) {
    const control = el("button", null, label);
    control.type = "button";
    control.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      handler(control);
    });
    return control;
  }

  async function stop(job, control) {
    if (stoppingJobs.has(job.id)) return;
    stoppingJobs.add(job.id);
    control.disabled = true;
    control.textContent = "Stopping…";
    try {
      await change("job/stop", { job: job.id });
    } catch (error) {
      stoppingJobs.delete(job.id);
      host.dom.notify(error.message);
    } finally {
      control.blur();
      if (current?.session === job.session) refresh(true);
    }
  }

  function details(name, key, opened = false) {
    return host.layout.bindFold(el("details", name), "jobs:" + key, opened);
  }

  function elapsed(job) {
    if (!job.started_at) return "";
    const seconds = Math.max(0, Math.floor((job.ended_at || Date.now() / 1000) - job.started_at));
    return Math.floor(seconds / 60) + "m " + String(seconds % 60).padStart(2, "0") + "s";
  }

  async function output(item, job, all = false) {
    if (!item.open || item.reading || item.done) return;
    item.reading = true;
    const pre = item.querySelector("pre");
    try {
      const args = all ? { job: job.id } : { job: job.id, tail_bytes: 65536 };
      const reply = await look("job/read", args);
      if (!item.isConnected) return;
      if (reply.job.state !== job.state) {
        refresh(true);
        return;
      }
      const follow = pre.scrollHeight - pre.clientHeight - pre.scrollTop < 14;
      const note = reply.omitted_bytes
        ? formatBytes(reply.omitted_bytes) + " before this view\n" : "";
      const text = note + (reply.output || "No output yet");
      if (pre.textContent !== text) pre.textContent = text;
      if (follow) pre.scrollTop = pre.scrollHeight;
      const full = item.querySelector(".read-all");
      full.hidden = !reply.omitted_bytes || all || job.state === "running";
      item.done = job.state !== "running";
    } catch (error) {
      pre.textContent = error.message;
    } finally {
      item.reading = false;
    }
  }

  function jobView(job) {
    const item = details("job", job.session + ":job:" + job.id);
    item.dataset.job = job.id;
    const clock = el("time", null, elapsed(job));
    const info = el("div", "job-clock sub");
    info.append(el("span", null, job.id));
    const title = el("summary");
    title.title = job.command;
    item.dataset.state = job.state;
    title.append(el("code", null, job.command));
    if (job.state === "running") {
      clock.className = "job-status";
      title.append(clock);
      const control = button("Stop", (node) => stop(job, node));
      if (stoppingJobs.has(job.id)) {
        control.disabled = true;
        control.textContent = "Stopping…";
      }
      title.append(control);
    } else {
      const status = el("span", "job-status", job.stopped_by === "user" ? "Stopped by you"
        : job.stopped_by === "model" ? "Stopped by agent"
          : job.exit_code != null ? "Exit " + job.exit_code : job.state);
      status.title = job.state_text;
      title.append(status);
      info.append(clock);
      if (job.stopped_by && job.exit_code != null) info.append(el("span", null, "Exit " + job.exit_code));
    }
    const full = button("Read retained output", () => {
      item.done = false;
      output(item, job, true);
    });
    full.hidden = true;
    full.className = "read-all";
    item.append(title, info, el("pre"), full);
    item.addEventListener("toggle", () => output(item, job));
    return item;
  }

  function draw(panel, rows) {
    const section = panel.list;
    const running = rows.filter((job) => job.state === "running");
    panel.running = running.length;
    jobs.clear();
    for (const job of rows) {
      jobs.set(job.id, job);
      if (job.state !== "running") stoppingJobs.delete(job.id);
    }
    const heading = el("h2", null, "Background jobs");
    if (running.length > 1) heading.append(button("Stop all", (control) => {
      for (const job of running) stop(job, control);
    }));
    section.replaceChildren(heading);
    if (!rows.length) {
      const empty = el("div", "jobs-empty");
      empty.append(host.dom.icon("tasks", 26), el("strong", null, "No background jobs"),
        el("p", "sub", "Commands running in the background appear here with their output."));
      section.append(empty);
      return;
    }
    for (const [name, group] of [
      ["Running", running], ["Finished", rows.filter((job) => job.state !== "running")],
    ]) {
      if (!group.length) continue;
      const list = details("job-group", panel.session + ":" + name, name === "Running");
      list.dataset.group = name;
      list.append(el("summary", null, name + " · " + group.length));
      for (const job of group) list.append(jobView(job));
      section.append(list);
    }
    reveal();
  }

  function reveal() {
    if (!selectedJob || !current) return;
    const view = Array.from(current.list.querySelectorAll("[data-job]"))
      .find((item) => item.dataset.job === selectedJob);
    if (!view) return;
    view.closest(".job-group").open = true;
    view.open = true;
    selectedJob = null;
    view.scrollIntoView({ block: "nearest" });
  }

  function tick() {
    if (!watching || !current?.running || current.session !== state.open) return;
    for (const item of current.list.querySelectorAll(".job")) {
      const job = jobs.get(item.dataset.job);
      if (job?.state !== "running") continue;
      const clock = item.querySelector("time");
      const value = elapsed(job);
      if (clock.textContent !== value) clock.textContent = value;
      if (item.open && item.closest(".job-group").open) output(item, job);
    }
    timer = setTimeout(tick, 700);
  }

  async function refresh(force = false) {
    const panel = current;
    if (!watching || !panel?.session) return;
    if (loading === panel) {
      panel.reload ||= force;
      return;
    }
    loading = panel;
    try {
      const { jobs: rows } = await look("job/list", { session: panel.session });
      if (current !== panel || !watching) return;
      draw(panel, rows);
      clearTimeout(timer);
      tick();
    } catch (error) {
      if (current === panel) panel.list.replaceChildren(el("div", "error", error.message));
    } finally {
      if (loading === panel) loading = null;
      if (panel.reload && current === panel) {
        panel.reload = false;
        refresh();
      }
    }
  }

  function render() {
    const session = state.open;
    const directory = rowOf(session)?.workspace || state.runsWith?.workspace;
    const key = JSON.stringify([session, directory]);
    const fresh = current?.key !== key;
    if (fresh) {
      const root = el("div", "task-pane");
      const list = el("section");
      list.id = "background-jobs";
      current = { key, root, list, session };
      clearTimeout(timer);
      if (!session) {
        root.append(el("p", "panel-empty", "Open a session to follow its background jobs."));
      } else {
        if (directory) root.append(host.terminalPane(session, directory));
        root.append(list);
      }
    }
    const count = rowOf(session)?.jobs || 0;
    const reload = fresh || !watching || current.jobs !== count;
    current.jobs = count;
    watching = true;
    if (reload) refresh(true);
    else if (selectedJob) {
      reveal();
      if (selectedJob) refresh(true);
    }
    return current.root;
  }

  host.sessionBadge((row) => row.jobs ? row.jobs + (row.jobs > 1 ? " jobs" : " job") : null);

  host.registerPanel({
    id: "tasks", label: "Tasks", order: 20, supportsStage: true,
    activity() {
      const row = rowOf(state.open);
      if (row) return [row.jobs || 0, row.finished_jobs || 0].join(":");
    },
    render,
    suspend() {
      watching = false;
      clearTimeout(timer);
    },
  });

  host.toolAction((record) => {
    const fields = host.entries.fieldsOf(record);
    const id = fields.fields?.job_id || fields.reference;
    return id ? button("Show job", () => {
      selectedJob = id;
      host.openPanel("tasks");
    }) : null;
  });

  host.command("/jobs", () => {
    if (state.newSession) throw new Error("Send the first message to use this session command.");
    host.openPanel("tasks");
  });
}
