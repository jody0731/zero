/* Local details and the explicitly shareable doctor bundle are separate. */

import { look } from "./api.js";
import { actionButton, notify } from "./controls.js";
import { copyText, el, rowOf, state } from "./dom.js";
import { dotRing, icon } from "./icons.js";

const running = new Map();

function check(workspace) {
  if (!running.has(workspace)) {
    running.set(workspace, look("server/health", { workspace }).finally(() => running.delete(workspace)));
  }
  return running.get(workspace);
}

export async function renderHealth(body) {
  const waiting = el("p", "sub", "Checking this computer…");
  waiting.setAttribute("role", "status");
  body.replaceChildren(waiting);
  const workspace = (state.newSession || rowOf(state.open))?.workspace;
  let report;
  try {
    report = await check(workspace);
  } catch (error) {
    if (waiting.isConnected) body.replaceChildren(el("p", "error", error.message),
      actionButton("Check again", () => renderHealth(body)));
    return;
  }
  if (!waiting.isConnected) return;
  const heading = el("div", "system-summary");
  const blocked = report.checks.filter(check => check.status === "blocked").length;
  const note = report.checks.filter(check => check.status === "note").length;
  heading.append(el("h3", null, blocked ? "Action needed" : "Ready to run"),
    el("span", "sub", [blocked ? `${blocked} blocked` : "", note ? `${note} notes` : "",
      `${report.checks.length - blocked - note} passed`].filter(Boolean).join(" · ")));
  const controls = el("div", "model-actions");
  const copy = actionButton("Copy Diagnostics", async () => {
    try {
      await copyText(report.diagnostics);
      notify("Diagnostics copied.");
    } catch (error) {
      notify(error.message);
    }
  });
  copy.prepend(icon("copy", 15));
  controls.append(copy, actionButton("Check again", () => renderHealth(body), "ghost"));
  heading.append(controls);
  body.replaceChildren(heading, el("p", "sub system-caption",
    "Copy includes check IDs, results and basic runtime measurements. Local details stay on this screen."));
  for (const [status, title] of [["blocked", "Blocked"], ["note", "Notes"], ["ok", "Passed"]]) {
    const checks = report.checks.filter(check => check.status === status);
    if (!checks.length) continue;
    const section = el("section", "health-list");
    section.dataset.status = status;
    section.append(el("h3", "settings-section-title", title));
    for (const check of checks) {
      const details = el("details");
      details.dataset.area = check.capability_id;
      details.open = status === "blocked";
      details.append(el("summary", null, check.title), el("div", "health-detail", check.detail));
      if (check.remedy) details.append(el("p", null, check.remedy));
      section.append(details);
    }
    body.append(section);
  }
}

export async function renderAbout(body) {
  const waiting = el("p", "sub", "Reading installation…");
  body.replaceChildren(waiting);
  let about, shell;
  try {
    [about, shell] = await Promise.all([look("server/about"), window.zeroDesktop?.version()]);
  } catch (error) {
    if (waiting.isConnected) waiting.textContent = error.message;
    return;
  }
  if (!waiting.isConnected) return;
  const header = el("div", "system-summary");
  const mark = el("div", "start-mark");
  mark.append(dotRing());
  header.append(mark, el("h3", null, `ZERO ${about.version}`));
  const list = el("dl", "system-paths");
  const add = (label, value) => list.append(el("dt", null, label), el("dd", null, value));
  if (shell) add("Desktop shell", shell);
  add("Engine", `${about.version} · ${about.build}`);
  add("Engine folder", about.engine);
  add("ZERO home", about.home);
  const tracks = [about.owners.cli && "Command line", about.owners.desktop && "Desktop"].filter(Boolean);
  add("Installed tracks", about.development ? "Development checkout" : tracks.join(" · ") || "Standalone");
  body.replaceChildren(header, list);
  if (shell && !about.development && !about.owners.cli) {
    const label = "Install zero command in PATH";
    const install = actionButton(label, async () => {
      install.disabled = true;
      install.textContent = "Installing command…";
      problem.replaceChildren();
      try {
        const { command } = await window.zeroDesktop.installCommand();
        notify(`Installed ${command}. Open a new terminal to use it.`);
        if (body.contains(list)) await renderAbout(body);
      } catch (error) {
        problem.textContent = error.message;
      } finally {
        install.disabled = false;
        install.textContent = label;
      }
    });
    const problem = el("p", "error model-status");
    problem.setAttribute("role", "alert");
    body.append(install, problem);
  }
  for (const [title, text] of [["License", about.license], ["Third-party notices", about.notices]]) {
    const item = el("details", "system-license");
    item.append(el("summary", null, title), el("pre", null, text));
    body.append(item);
  }
}
