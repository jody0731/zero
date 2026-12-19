/* One read per visit. A manual check leaves the last snapshot visible. */

import { look } from "./api.js";
import { el, rowOf, state, UTILITY_CAPABILITIES } from "./dom.js";
import { icon } from "./icons.js";

const labels = { live: "Live", off: "Off", fault: "Fault" };

function context() {
  if (state.newSession) {
    const keys = ["model", "mode", "workspace", "network", ...UTILITY_CAPABILITIES.map(([key]) => key)];
    const draft = {};
    for (const key of keys) {
      const value = state.newSession[key];
      if (value) draft[key] = value;
    }
    return { title: "New session", fields: { draft }, scope: "session" };
  }
  const row = rowOf(state.open);
  if (row && !row.workscheme) {
    return { title: row.title || "Current session", fields: { session: row.id }, scope: "session" };
  }
  return { title: "Defaults", fields: {}, scope: "defaults" };
}

function marker(signal) {
  const node = el("span", "signal", signal === "fault" ? "!" : "");
  node.dataset.signal = signal;
  node.setAttribute("aria-hidden", "true");
  return node;
}

function section(label, rows, jump) {
  const group = el("section", "status-section");
  group.setAttribute("aria-label", label);
  group.append(el("h3", null, label));
  for (const row of rows) {
    const button = el("button", "status-row");
    button.type = "button";
    button.dataset.row = row.id;
    button.setAttribute("aria-label", [row.name, labels[row.state], row.detail].join(" · "));
    button.title = row.name + " · " + row.detail;
    button.append(marker(row.state), el("span", "status-name", row.name),
      el("span", "status-source", row.detail), icon("forward", 16));
    button.addEventListener("click", () => jump(row));
    group.append(button);
  }
  return group;
}

export function renderStatus(body, jump) {
  const { title, fields, scope } = context();
  const header = el("div", "status-header");
  const caption = el("div", "status-context");
  const name = el("span", null, title);
  name.title = title;
  caption.append(name);
  const verify = el("button", "status-verify");
  verify.type = "button";
  verify.title = "Check the connected services without sending a prompt";
  header.append(caption, verify);
  const message = el("div", "status-result");
  message.setAttribute("role", "status");
  const report = el("div", "status-report");
  body.replaceChildren(header, message, report);
  async function load(check) {
    if (verify.disabled) return;
    verify.disabled = true;
    verify.replaceChildren(icon("refresh"), check ? "Checking…" : "Verify");
    message.textContent = "";
    try {
      const reply = await look("server/status", { ...fields, verify: check });
      if (!report.isConnected) return;
      report.replaceChildren(...["Core", "Extensions"].map(label =>
        section(label, reply[label.toLowerCase()], row => jump(row, scope))));
      if (check) {
        message.className = "status-result sub";
        message.textContent = "Checked at " + new Date().toLocaleTimeString();
      }
    } catch (error) {
      message.className = "status-result error";
      message.textContent = error.message;
    } finally {
      verify.replaceChildren(icon("refresh"), "Verify");
      verify.disabled = false;
    }
  }
  verify.addEventListener("click", () => load(true));
  return load(false);
}
