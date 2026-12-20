/* The update journal lives in the installation. UI state lasts for one request. */

import { editingPrompts } from "./system_prompts.js";
import { newId, post } from "./api.js";
import { actionButton, notify } from "./controls.js";
import { $, copyText, el, state } from "./dom.js";
import { icon } from "./icons.js";
import { renderMarkdown } from "./markdown.js";

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
let checking;
let active;
let lastResult;
let view;

async function request(action, fields) {
  const result = await post({ message: "server/update", id: newId(), action, ...fields });
  if (!result.ok) throw new Error(result.error);
  if (result.engine) {
    const rail = $("updates-open");
    const available = result.engine.available || result.shell.available;
    rail.hidden = !available;
    if (available) rail.replaceChildren(icon("refresh", 15), "Update available");
  }
  return result;
}

async function status(check = false) {
  if (check && !checking) {
    checking = request("check").finally(() => { checking = null; });
  }
  if (checking) return checking;
  let result = await request("status");
  // Only follow a check already in flight, for a bounded time. Quiet pages
  // don't poll the server for news or keep its idle timer alive.
  for (const ms of [400, 1200, 3000, 8000, 16000]) {
    if (!result.checking || document.hidden || active) break;
    await pause(ms);
    result = await (checking || request("status"));
  }
  return result;
}

export function initUpdates(openSettings) {
  function open(check = false) {
    openSettings("Updates", null, check).catch(error => notify(error.message));
  }
  $("updates-open").addEventListener("click", () => open());
  window.zeroDesktop?.onUpdates?.(() => open(true));
  if (sessionStorage.getItem("zero.updated") === state.hello.version) {
    sessionStorage.removeItem("zero.updated");
    lastResult = { message: `Engine ${state.hello.version} is running.` };
    open(true);
  } else if (!state.hello.development) {
    status().catch(error => { $("updates-open").title = error.message; });
  }
}

function unsaved() {
  return editingPrompts() || state.hasFileEdits?.() || state.settingsDraft.size || state.settingsSaving || $("text").value
    || [...state.composerDrafts.values()].some(Boolean)
    || [...state.composerAttachments.values()].some(files => files.length);
}

function reload(version) {
  sessionStorage.setItem("zero.updated", version);
  if (window.zeroDesktop) window.zeroDesktop.reload();
  else location.reload();
}

async function applyEngine(engine) {
  const operation_id = newId();
  const limit = Date.now() + 900000;
  let sent;
  try {
    sent = await request("apply", {
      operation_id, expected_generation: engine.current, target_version: engine.latest, digest: engine.digest,
    });
  } catch (error) {
    // The outgoing HTTP process can close after the server accepted the
    // operation, before its reply reaches us. Only query that same receipt.
    if (!(error instanceof TypeError)) throw error;
  }
  let operation = sent?.operation;
  active = "Restarting the engine…";
  view?.progress();
  while (Date.now() < limit) {
    if (operation?.error) throw new Error(operation.error);
    if (operation?.phase === "complete") {
      const note = `Engine ${engine.latest} is running.`;
      if (view?.visible() && !unsaved()) reload(engine.latest);
      return { message: note, reload: engine.latest };
    }
    await pause(1000);
    try {
      const latest = await request("status", { operation_id });
      operation = latest.operation;
      if (!operation) throw new Error("No receipt for this update. Check for updates again.");
    } catch (error) {
      if (error.status === 401) throw error;
      if (!(error instanceof TypeError || error.status >= 500)) throw error;
    }
  }
  throw new Error("The update is still pending. Reopen ZERO to recover the installation.");
}

const finishDrafts = "Finish your drafts before closing Desktop for this update.";

async function applyDesktop() {
  const result = await window.zeroDesktop.updateDesktop();
  if (result.command) return {
    message: "Verified package downloaded. Run this command in a terminal to install it.",
    command: result.command,
  };
  if (result.path) return {
    message: "Verified disk image downloaded. Open it and move ZERO into Applications.", path: result.path,
  };
  // A modal makes every editor inert before the final synchronous draft
  // check, including when Settings was dismissed during the download.
  const guard = el("dialog", "dialog", "Installing ZERO Desktop…");
  guard.addEventListener("cancel", event => event.preventDefault());
  document.body.append(guard);
  try {
    guard.showModal();
    const approved = !unsaved();
    await window.zeroDesktop.finishDesktopUpdate(result.ticket, approved);
    if (!approved) throw new Error(finishDrafts);
  } finally {
    guard.remove();
  }
  return { message: `Desktop ${result.version} is ready. Reopen ZERO to use it.`, installed: true };
}

async function apply(label, run) {
  if (active) return;
  if (state.settingsDraft.size || state.settingsSaving) {
    notify("Apply or discard your settings edits before updating.");
    return;
  }
  lastResult = null;
  active = label;
  view?.progress();
  try {
    lastResult = await run();
  } catch (error) {
    lastResult = { error: error.message };
  } finally {
    active = null;
  }
  if (view?.visible()) view.refresh();
  else notify(lastResult.error || lastResult.message);
}

function outcome(result) {
  const container = el("div", result.error ? "error update-result" : "update-result");
  container.setAttribute("role", result.error ? "alert" : "status");
  container.append(el("p", null, result.error || result.message));
  const detail = result.path || result.command;
  if (detail) container.append(el("code", null, detail), actionButton(result.path ? "Copy path" : "Copy command",
    () => copyText(detail).then(() => notify("Copied."), error => notify(error.message))));
  if (result.reload) container.append(actionButton("Reload workbench", () => reload(result.reload)));
  return container;
}

function track(title, data, detail, action) {
  const row = el("section", "update-track");
  const name = el("div");
  name.append(el("h3", null, title), el("p", "sub", detail));
  const status = el("span", "update-version");
  if (data.current) status.append(data.current);
  if (data.available) status.append(el("span", null, " → " + data.latest));
  row.append(name, status);
  if (action) row.append(action);
  return row;
}

function tracks(reply, container) {
  const { engine, shell, installed } = reply;
  const engineAction = engine.available && actionButton("Update & Restart",
    () => apply("Preparing the engine…", () => applyEngine(engine)), "primary");
  container.append(track("Engine", engine, installed ? "Shared by all ZERO apps" : "Development checkout", engineAction));
  let detail = "Not installed";
  let action;
  if (shell.registered && !shell.launchable) {
    detail = shell.present ? "Desktop cannot launch. Reinstall the app." : "Desktop moved or removed. Reopen or reinstall it.";
  } else if (shell.installed) {
    detail = { dmg: "macOS", nsis: "Windows", appimage: "AppImage", deb: "Debian package" }[shell.kind];
    if (shell.available && !lastResult?.installed) {
      if (!window.zeroDesktop) detail = "Open Settings → Updates in Desktop to install";
      else {
        const label = { download: "Download .dmg", package: "Get package", install: "Update Desktop" }[shell.action];
        action = actionButton(label, () => {
          if (shell.action === "install" && unsaved()) {
            notify(finishDrafts);
            return;
          }
          apply("Verifying Desktop…", applyDesktop);
        });
      }
    }
  } else if (!installed) {
    detail = window.zeroDesktop ? "Development checkout" : "Available with ZERO Desktop";
  }
  container.append(track("Desktop", shell, detail, action));
}

export async function renderUpdates(body, saveSetting, check = false) {
  const root = el("div", "updates");
  const visible = () => root.isConnected && !root.closest("dialog:not([open])");
  const refresh = (manual = false) => {
    if (visible()) renderUpdates(body, saveSetting, manual);
  };
  const progress = () => {
    if (visible()) {
      const message = el("p", "sub", active || (check ? "Checking for updates…" : "Reading installation…"));
      message.setAttribute("role", "status");
      root.replaceChildren(message);
    }
  };
  view = { progress, visible, refresh };
  body.replaceChildren(root);
  progress();
  if (active) return;
  const again = actionButton("Check for updates", () => {
    if (lastResult?.error) lastResult = null;
    refresh(true);
  });
  again.prepend(icon("refresh", 15));
  let reply;
  try {
    reply = await status(check && !state.hello.development);
  } catch (error) {
    if (visible()) root.replaceChildren(outcome({ error: error.message }), again);
    return;
  }
  if (!visible() || active) return;
  const { installed, engine, shell } = reply;
  const heading = el("div", "system-summary");
  const available = engine.available || shell.available;
  heading.append(el("h3", null, !installed ? "Development build" : available ? "Update available"
    : reply.check_error ? "Check failed" : reply.checking ? "Checking for updates…"
    : reply.last_checked_at ? "Up to date" : "Installed versions"));
  if (installed) {
    const controls = el("div", "model-actions");
    controls.append(again);
    heading.append(controls);
  }
  root.replaceChildren(heading);
  if (!installed) root.append(el("p", "sub system-caption", "Update checks are available in installed releases."));
  else if (reply.last_checked_at) root.append(el("p", "sub", "Last checked " +
    new Date(reply.last_checked_at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })));
  if (lastResult) root.append(outcome(lastResult));
  if (reply.check_error && reply.check_error !== lastResult?.error) root.append(outcome({ error: reply.check_error }));
  const rows = el("div", "update-tracks");
  tracks(reply, rows);
  root.append(rows);
  const setting = state.settings.find(row => row.name === "auto_check_updates");
  if (setting && installed) {
    const row = el("label", "setting-row", setting.label);
    const toggle = el("input");
    toggle.type = "checkbox";
    toggle.checked = setting.value;
    toggle.addEventListener("change", async () => {
      toggle.disabled = true;
      try {
        await saveSetting(setting.name, toggle.checked);
        if (toggle.checked) refresh();
      } catch (error) {
        toggle.checked = setting.value;
        notify(error.message);
      } finally {
        toggle.disabled = false;
      }
    });
    row.append(toggle);
    root.append(row);
  }
  if (reply.changes) {
    const changes = el("section", "update-notes");
    changes.append(el("h3", "settings-section-title", "What’s new"), renderMarkdown(reply.changes));
    if (reply.truncated) changes.append(el("p", "sub", "More changes in the release changelog."));
    root.append(changes);
  }
}
