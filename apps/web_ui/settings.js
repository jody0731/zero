/* Settings dialog: General, component tabs, and Advanced tabs. */

import { bindFold, choice, remember } from "./layout.js";
import { renderUpdates } from "./updates.js";
import { renderAbout, renderHealth } from "./system.js";
import { canLeavePrompts, editingPrompts, renderPrompts } from "./system_prompts.js";
import { renderStatus } from "./status.js";
import { scaleRow } from "./scale.js";
import { notify } from "./controls.js";
import { renderAccountsTab } from "./accounts.js";
import {
  change, labelEfforts, look, modelCapabilities, modelUtilities,
} from "./api.js";
import { registry } from "./components.js";
import { icon } from "./icons.js";
import {
  $, UTILITY_CAPABILITIES, el, getThemePreference, setThemePreference, state,
  getLogoMotion, setLogoMotion, rowOf, segments,
} from "./dom.js";
import {
  drawDetails, ensureModelWindow, fieldInput, populateServiceSelect, sessionControls, sourceNote,
} from "./details.js";

function appearanceChoice(title, names, value, apply) {
  const label = el("label", "setting-row", title);
  const select = el("select");
  select.setAttribute("aria-label", title);
  for (const name of names) {
    const option = el("option", null, name);
    option.value = name.toLowerCase();
    select.append(option);
  }
  select.value = value;
  select.addEventListener("change", () => apply(select.value));
  label.append(select);
  return label;
}

export function acceptSettings(reply) {
  state.settings = reply.settings;
  const mode = state.settings.find((setting) => setting.name === "mode");
  if (mode) updateDefaultMode(mode.value);
}

function updateDefaultMode(value) {
  state.hello.mode = value;
  if (value && state.newSession && !state.newSession.mode) {
    state.newSession.mode = value;
    drawDetails({ draftChanged: true });
  }
}

async function saveSetting(name, value) {
  const reply = await change("setting/set", { name, value });
  const saved = Object.hasOwn(reply.set || {}, name) ? reply.set[name] : value;
  const setting = state.settings.find((row) => row.name === name);
  if (setting) setting.value = saved;
  if (name === "mode") updateDefaultMode(saved);
  if (name === "network") state.hello.network = saved;
}

export async function chooseDefault(model) {
  const setting = state.settings.find(item => item.name === "model");
  if (model === setting.value) state.settingsDraft.delete("model");
  else state.settingsDraft.set("model", model);
  state.settingsErrors.delete("model");
  await openSettings("General", "defaults");
  $("settings-body").querySelector("[data-setting=model]").focus();
}

function showEdits() {
  const dirty = state.settingsDraft.size > 0;
  $("settings-discard").hidden = !dirty;
  const close = $("settings-close");
  close.textContent = dirty ? "Apply changes" : "Back";
  close.classList.toggle("primary", dirty);
}

function filterGroups(body) {
  const filter = el("input", "settings-filter");
  filter.type = "search";
  filter.placeholder = "Find an advanced setting";
  filter.setAttribute("aria-label", filter.placeholder);
  const empty = el("p", "sub", "No matching settings.");
  empty.hidden = true;
  filter.addEventListener("input", () => {
    const term = filter.value.trim().toLowerCase();
    let any = false;
    for (const group of body.querySelectorAll(".settings-group")) {
      const heading = group.getAttribute("aria-label").toLowerCase();
      let found = false;
      for (const row of group.querySelectorAll(".setting-row")) {
        row.hidden = !heading.includes(term) && !row.dataset.search.includes(term);
        found ||= !row.hidden;
      }
      group.hidden = !found;
      any ||= found;
    }
    empty.hidden = any;
  });
  body.append(filter, empty);
}

export function initSettings() {
  window.addEventListener("beforeunload", event => {
    if (editingPrompts()) event.preventDefault();
  });
  $("settings-open").addEventListener("click", () => {
    openSettings().catch((error) => notify(error.message));
  });
  $("settings-close").addEventListener("click", leaveSettings);
  $("settings-discard").addEventListener("click", () => {
    if (!canLeavePrompts()) return;
    state.settingsDraft.clear();
    state.settingsErrors.clear();
    openSettings(state.settingsView).catch((error) => notify(error.message));
  });
  $("settings-dialog").addEventListener("close", () => {
    if ($("settings-dialog").open) return;
    // Detach pending sign-in polls and clear unsent secrets on close.
    $("settings-body").replaceChildren();
    state.accountsSelected = null;
    state.accountsPanelVersion++;
  });
  $("settings-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    if (state.settingsDraft.size) $("settings-close").focus();
    else leaveSettings();
  });
}

async function jumpToSetting(row, scope) {
  try {
    const tab = { general: "General", health: "System Health", advanced: "Advanced",
      pairing: "Connections", mcp: "Connections" }[row.page];
    if (tab === "Connections") {
      state.accountOwner = row.page === "mcp" ? "mcp" : "clients";
      await openSettings(tab, null, false, row.target || row.id);
      return;
    }
    await openSettings(tab, scope);
    if (state.settingsView !== tab || !$("settings-dialog").open) return;
    const body = $("settings-body");
    let control;
    if (tab === "General") {
      const field = scope === "session" ? "data-session-setting" : "data-setting";
      control = body.querySelector(`[${field}="${row.target}"]`);
    } else if (tab === "System Health") {
      control = body.querySelector(`[data-area="${row.target}"] summary`);
    } else {
      control = body.querySelector("[data-computer-access] summary");
    }
    if (!control) return;
    const fold = control.closest("details");
    if (fold) fold.open = true;
    control.focus({ preventScroll: true });
    if (fold && tab === "General") fold.scrollIntoView({ block: "start" });
    control.scrollIntoView({ block: "nearest" });
  } catch (error) {
    notify(error.message);
  }
}

function localDetails(body, name, load) {
  const fold = el("details", "settings-fold");
  fold.append(el("summary", null, name));
  const text = el("div", "health-detail");
  fold.append(text);
  fold.addEventListener("toggle", async () => {
    if (!fold.open) return;
    text.textContent = "Checking…";
    try { text.textContent = await load(); }
    catch (error) { text.textContent = error.message; }
  });
  body.append(fold);
  return fold;
}

function advancedDetails(body) {
  const computer = localDetails(body, "Computer access", async () => {
    const { backends } = await look("computer/status");
    return [["Browser", backends.browser], ["Virtual desktop", backends.virtual.join(", ")],
      ["Screen capture", backends.live_capture], ["Input", backends.live_input]]
      .map(([key, value]) => key + " · " + (value || "Unavailable")).join("\n");
  });
  computer.dataset.computerAccess = "true";
  localDetails(body, "Skill catalog", async () => {
    const fields = state.newSession ? { workspace: state.newSession.workspace } : { session: state.open };
    const { skills, notes } = await look("skills/list", fields);
    return [skills.length + " installed", ...notes].join("\n");
  });
}

export async function openSettings(view, scope, checkUpdates = false, account = null) {
  if (!canLeavePrompts()) return;
  const tabNames = ["General", "Status", ...registry.settingsTabs(), "Connections", "System Prompts", "Advanced", "System Health", "Updates", "About ZERO"];
  view ??= choice("settings", tabNames);
  const dialog = $("settings-dialog");
  if (view === "Status" && dialog.open && state.settingsDraft.size) {
    notify("Apply or discard the edits before checking saved settings.");
    return;
  }
  const fromStatus = dialog.open && state.settingsView === "Status";
  const body = $("settings-body");
  // Start the passive read before focus and scroll position force a layout.
  const status = view === "Status" ? renderStatus(body, jumpToSetting) : null;
  if (!dialog.open) {
    state.settingsDraft.clear();
    state.settingsErrors.clear();
    state.generalScope = choice("general", ["session", "defaults"]);
    if (view !== "Status") acceptSettings(await look("setting/list"));
    dialog.showModal();
  }
  if (scope) state.generalScope = scope;
  state.settingsView = view;
  $("settings-current").textContent = view;
  showEdits();
  const { development, version, build } = state.hello;
  const info = $("build-info");
  if (development) info.replaceChildren("Development build ", el("code", null, build));
  else info.textContent = "ZERO " + version;
  const tabs = $("settings-tabs");
  tabs.replaceChildren();
  const symbols = { General: "settings", Status: "status", Connections: "accounts", Advanced: "advanced",
    "System Prompts": "edit", Updates: "refresh", "System Health": "health", "About ZERO": "info" };
  for (const name of [...new Set(tabNames)]) {
    const button = el("button");
    button.append(icon(symbols[name]), el("span", null, name));
    button.setAttribute("aria-current", String(name === view));
    button.type = "button";
    button.addEventListener("click", () => {
      if (!canLeavePrompts()) return;
      remember("settings", name);
      openSettings(name).catch((error) => {
        if (state.settingsView === name && dialog.open) {
          $("settings-body").textContent = error.message;
        }
      });
      tabs.querySelector("[aria-current=true]").focus({ preventScroll: true });
    });
    tabs.append(button);
  }
  body.scrollTop = 0;
  if (status) return status;
  const loading = el("p", "sub settings-intro", "Loading…");
  body.replaceChildren(loading);
  if (fromStatus && ["General", "Advanced", "Updates"].includes(view)) {
    // A different client may have edited the defaults since the last visit.
    const current = await look("setting/list");
    if (!loading.isConnected || !dialog.open) return;
    acceptSettings(current);
  }
  if (view === "Connections") {
    state.accountsSelected = account;
    return renderAccountsTab(body);
  }
  if (view === "System Prompts") return renderPrompts(body);
  if (view === "System Health") return renderHealth(body);
  if (view === "Updates") return renderUpdates(body, saveSetting, checkUpdates);
  if (view === "About ZERO") return renderAbout(body);
  const customTab = registry.getSettingsTab(view);
  if (customTab) return customTab(body);
  if (view === "Advanced") {
    body.replaceChildren();
    filterGroups(body);
    advancedDetails(body);
  }
  if (view === "General") {
    body.replaceChildren(el("h3", "settings-section-title", "Appearance"));
    const row = state.newSession || rowOf(state.open);
    const session = row;
    body.append(
      appearanceChoice("Theme", ["System", "Light", "Dark"], getThemePreference(), setThemePreference),
      appearanceChoice("Logo animation", ["On", "System", "Off"], getLogoMotion(), setLogoMotion),
      scaleRow(),
    );
    if (session) {
      body.append(segments("Apply settings to", [
        ["session", "Current session"], ["defaults", "Defaults"],
      ], state.generalScope, next => {
        remember("general", next);
        openSettings("General", next);
        body.querySelector(".segments [aria-pressed=true]").focus({ preventScroll: true });
      }));
    }
    if (session && state.generalScope === "session") {
      const name = session.title || "New session";
      const context = el("p", "sub settings-context", "Applies to " + name);
      context.title = name;
      body.append(context);
      body.append(sessionControls(session, { secondary: true }));
      return;
    }
    body.append(el("p", "sub settings-context", "Saved preferences for new sessions and sending messages."));
  }
  const groups = new Map();
  const inputs = new Map();
  const notes = new Map();
  for (const setting of state.settings.filter((each) => each.shown && each.group !== "Updates"
    && (view === "General" ? each.group === "Default" : each.group !== "Default"))) {
    let container = body;
    if (view === "General") {
      const group = setting.name === "queue_messages" ? "Messages"
        : setting.name.startsWith("subagent") ? "Subagents"
        : setting.name.endsWith("_service") || setting.name === "auto_speak" ? "Services & media"
        : "New sessions";
      if (!groups.has(group)) {
        const fold = group === "Subagents" || group === "Services & media";
        const box = el(fold ? "details" : "section", fold ? "settings-fold" : "settings-group");
        if (fold) bindFold(box, "defaults:" + group);
        box.append(el(fold ? "summary" : "h3", "settings-section-title", group));
        if (group === "Services & media") box.append(sourceNote());
        if (group === "Messages") body.insertBefore(box, groups.get("New sessions") || null);
        else body.append(box);
        groups.set(group, box);
      }
      container = groups.get(group);
    } else {
      container = groups.get(setting.group);
      if (!container) {
        container = el("section", "settings-group");
        container.setAttribute("aria-label", setting.group);
        container.append(el("h3", "settings-section-title", setting.group));
        groups.set(setting.group, container);
        body.append(container);
      }
    }
    const form = el("div", "setting-row");
    form.dataset.search = (setting.name + " " + setting.label).toLowerCase();
    const label = el("label", null, setting.label);
    const value = state.settingsDraft.has(setting.name)
      ? state.settingsDraft.get(setting.name) : setting.value;
    const input = fieldInput(setting, value);
    input.dataset.setting = setting.name;
    inputs.set(setting.name, input);
    label.append(input);
    const status = el("span", "error setting-error",
      state.settingsErrors.get(setting.name) || "");
    status.hidden = !status.textContent;
    form.append(label);
    if (setting.name === "queue_messages") {
      form.append(el("p", "sub setting-note", "Wait for the current answer before sending the next message. "
        + "When off, a message steers the running turn."));
    }
    if (setting.name === "thinking_effort") {
      const note = el("div", "sub setting-note");
      note.setAttribute("aria-live", "polite");
      notes.set(setting.name, note);
      form.append(note);
    }
    form.append(status);
    const onEdit = () => {
      const next = input.type === "checkbox" ? input.checked : input.value;
      if (String(next) === String(setting.value ?? "")) state.settingsDraft.delete(setting.name);
      else state.settingsDraft.set(setting.name, next);
      showEdits();
      state.settingsErrors.delete(setting.name);
      status.hidden = true;
    };
    input.addEventListener("input", onEdit);
    if (input.tagName === "SELECT" || input.type === "checkbox") {
      input.addEventListener("change", onEdit);
    }
    container.append(form);
  }
  const wireUtilities = () => {
    const pickers = UTILITY_CAPABILITIES
      .map(([name]) => [name, inputs.get(name)])
      .filter(([, input]) => Boolean(input));
    if (!pickers.length) return;
    const resolveModel = () => {
      const control = inputs.get("model");
      const raw = control
        ? control.value
        : (state.settingsDraft.has("model")
          ? state.settingsDraft.get("model")
          : state.settings.find((each) => each.name === "model")?.value);
      return (raw || "").trim();
    };
    let version = 0;
    const updateUtilities = async () => {
      const model = resolveModel();
      const current = ++version;
      const reply = await modelUtilities(model || null, true);
      if (current !== version || model !== resolveModel()) return;
      for (const [name, select] of pickers) {
        if (!select.isConnected) continue;
        populateServiceSelect(select, name, select.value, reply);
      }
    };
    const modelInput = inputs.get("model");
    if (modelInput) {
      modelInput.addEventListener("input", updateUtilities);
      modelInput.addEventListener("change", updateUtilities);
    }
    updateUtilities();
  };
  const wireEfforts = () => {
    const effortInput = inputs.get("thinking_effort");
    const note = notes.get("thinking_effort");
    if (!effortInput || !note) return;
    const resolveModel = () => {
      const raw = inputs.get("model")?.value ?? state.settingsDraft.get("model")
        ?? state.settings.find((each) => each.name === "model")?.value;
      return (raw || "").trim();
    };
    let version = 0;
    const updateEfforts = async () => {
      const model = resolveModel();
      const current = ++version;
      if (!model) {
        labelEfforts(effortInput, null, note);
        return;
      }
      const reply = await modelCapabilities(model, true);
      if (current !== version || !effortInput.isConnected
          || model !== resolveModel()) {
        return;
      }
      labelEfforts(effortInput, reply, note);
    };
    const modelInput = inputs.get("model");
    if (modelInput) {
      modelInput.addEventListener("input", updateEfforts);
      modelInput.addEventListener("change", updateEfforts);
    }
    effortInput.addEventListener("input", updateEfforts);
    effortInput.addEventListener("change", updateEfforts);
    updateEfforts();
  };
  if (view === "General") {
    wireEfforts();
    wireUtilities();
  }
}

export async function leaveSettings() {
  if (state.settingsSaving || !canLeavePrompts()) return;
  state.settingsSaving = true;
  const back = $("settings-close");
  back.disabled = true;
  back.textContent = "Updating…";
  const controls = [...$("settings-dialog").querySelectorAll(
    "input, select, button",
  )].filter((control) => !control.disabled);
  for (const control of controls) control.disabled = true;
  try {
    for (const [name, raw] of state.settingsDraft) {
      const setting = state.settings.find((each) => each.name === name);
      try {
        let value = raw;
        if (setting.kind === "boolean") {
          if (typeof raw === "boolean") value = raw;
          else if (raw === "true") value = true;
          else if (raw === "false") value = false;
          else throw new Error("Choose true or false");
        } else if (raw === "" && setting.unset_means) value = null;
        else if (["int", "number"].includes(setting.kind)) {
          if (raw === "" || !Number.isFinite(Number(raw))) {
            throw new Error("Enter a number");
          }
          value = Number(raw);
        }
        if (setting.kind === "model") await ensureModelWindow(value);
        await saveSetting(name, value);
        state.settingsDraft.delete(name);
        state.settingsErrors.delete(name);
      } catch (error) {
        state.settingsErrors.set(name, error.message);
        await openSettings(setting.group === "Default" ? "General" : "Advanced", "defaults");
        const input = $("settings-body").querySelector('[data-setting="' + name + '"]');
        const fold = input?.closest("details");
        if (fold) fold.open = true;
        input?.focus();
        return;
      }
    }
    $("settings-dialog").close();
    drawDetails();
  } finally {
    state.settingsSaving = false;
    for (const control of controls) control.disabled = false;
    back.disabled = false;
    showEdits();
  }
}
