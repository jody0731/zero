/* Session controls for Overview and General settings. */

import { stopAutoSpeak } from "./auto_speak.js";
import { bindFold, expanded, setExpanded } from "./layout.js";
import {
  change, changeDraftModel, clearModelFeatures, labelEfforts, look, modelCapabilities,
  modelUtilities,
} from "./api.js";
import * as entries from "./entries.js";
import { decorate, icon } from "./icons.js";
import { actionButton, actionForm, inputField, notify } from "./controls.js";
import {
  $, UTILITY_CAPABILITIES, actionDialog, el, folderName,
  modelFailureView, rowOf, state, tokens, trackSessionUpdate, updateSessionSettings,
} from "./dom.js";
import { searchableModels } from "./choices.js";
import { chooseWorkspace } from "./folders.js";

let hooks = {
  openNew: () => {},
};

export function initDetails(callbacks) {
  hooks = { ...hooks, ...callbacks };
}

export function modelChoices(current, all = false) {
  const active = state.newSession?.model || state.runsWith?.model || rowOf(state.open)?.model;
  const defaults = state.settings.find(setting => setting.name === "model")?.value;
  const pinned = [current, active, state.settingsDraft.get("model"), defaults];
  const models = [];
  for (const { models: listed, picker } of state.modelDirectories.values()) {
    const enabled = all ? null : picker?.saved ?? picker?.suggested;
    if (enabled) {
      const available = new Set(listed);
      for (const name of enabled) {
        if (available.has(name)) models.push(name);
      }
    } else models.push(...listed);
  }
  return [...new Set([...pinned, ...models].filter(Boolean))];
}

export function updateModelPickers() {
  for (const select of document.querySelectorAll("[data-model-picker]")) {
    const current = select.value;
    const unset = select.querySelector('option[value=""]');
    select.replaceChildren(...(unset ? [unset] : []));
    for (const model of modelChoices(current)) {
      const option = el("option", null, model);
      option.value = model;
      select.append(option);
    }
    select.value = current;
  }
}

export function nextModelVersion(name) {
  const version = (state.modelVersions.get(name) || 0) + 1;
  state.modelVersions.set(name, version);
  return version;
}

export function acceptModelDirectory(name, version, row) {
  if (state.modelVersions.get(name) !== version) return false;
  nextModelVersion(name);
  if (row) state.modelDirectories.set(name, row);
  else state.modelDirectories.delete(name);
  updateModelPickers();
  return true;
}

export async function refreshModels(input) {
  input?.setAttribute("aria-busy", "true");
  if (state.modelLookup) return;
  const versions = new Map(state.modelVersions);
  const pending = look("model/list", { cached: true });
  state.modelLookup = pending;
  try {
    const reply = await pending;
    const listed = new Map(reply.servers.map((row) => [row.server, row]));
    const names = new Set([...state.modelDirectories.keys(), ...listed.keys()]);
    for (const name of names) {
      // A key change or explicit directory refresh may have answered first.
      if (versions.get(name) !== state.modelVersions.get(name)) continue;
      if (listed.has(name)) state.modelDirectories.set(name, listed.get(name));
      else state.modelDirectories.delete(name);
    }
    updateModelPickers();
  } catch {
    // Keep the last directory if the local server couldn't be reached.
  } finally {
    if (state.modelLookup === pending) {
      state.modelLookup = null;
      for (const control of document.querySelectorAll("[data-model-picker][aria-busy]")) {
        control.removeAttribute("aria-busy");
      }
    }
  }
}

export function sourceNote() {
  const note = el("div", "source-note sub");
  note.append(el("span", null, "Auto prefers your model’s server. Other connected sources may bill separately."),
    actionButton("Manage sources", () => {
      state.accountOwner = "model";
      return hooks.openSettings("Connections");
    }, "ghost"));
  return note;
}

export function populateServiceSelect(select, settingName, currentValue, reply) {
  const effective = currentValue || "auto";
  const cap = reply?.capabilities?.[settingName] || null;
  const seen = new Set();
  select.replaceChildren();
  const addOption = (value, label, disabled = false) => {
    if (seen.has(value)) return;
    seen.add(value);
    const option = el("option", null, label);
    option.value = value;
    option.disabled = disabled;
    select.append(option);
  };
  let currentLabel = "Auto";
  if (cap) {
    if (cap.auto_service) {
      const match = (cap.services || []).find(
        (svc) => svc.name === cap.auto_service,
      );
      currentLabel = `Auto (${match?.title || cap.auto_service})`;
    } else {
      currentLabel = "Auto (unavailable)";
    }
  }
  addOption("auto", currentLabel);
  for (const svc of cap?.services || []) {
    const title = svc.title || svc.name;
    const label = svc.available ? title : `${title} (unavailable)`;
    addOption(svc.name, label, !svc.available && svc.name !== effective);
  }
  addOption("off", "Off");
  if (!seen.has(effective)) {
    addOption(effective, cap ? `${effective} (unavailable)` : effective);
  }
  select.value = effective;
}

export function fieldInput(setting, value) {
  let input;
  if (setting.kind === "boolean") {
    input = el("input");
    input.type = "checkbox";
    input.checked = Boolean(value);
  } else if (setting.kind === "service") {
    input = el("select");
    input.dataset.servicePicker = setting.name;
    populateServiceSelect(input, setting.name, value || "auto", null);
  } else if (setting.kind === "effort") {
    input = el("select");
    labelEfforts(input, null, el("span"), value || (setting.unset_means ? "" : "default"), {
      unsetMeans: setting.unset_means || null,
    });
  } else if (["choice", "mode", "model"].includes(setting.kind)) {
    input = el("select");
    const rows = setting.kind === "mode" ? state.hello?.modes
      : setting.name === "network" ? state.hello?.networks : null;
    const choices = rows?.length
      ? rows.map((row) => row.name)
      : setting.kind === "model"
        ? modelChoices(value)
        : setting.choices;
    const chooseMode = setting.kind === "mode" && !value;
    if (chooseMode || setting.unset_means) {
      const unset = el("option", null, chooseMode ? "Choose mode" : setting.unset_means);
      unset.value = "";
      unset.disabled = chooseMode;
      unset.selected = chooseMode;
      input.append(unset);
    }
    for (const choice of choices || []) {
      const option = el("option", null, choice);
      option.value = choice;
      const about = rows?.find((row) => row.name === choice)?.about;
      if (about) option.title = about;
      input.append(option);
    }
  } else {
    input = el("input");
    if (["int", "number"].includes(setting.kind)) {
      input.type = "number";
      input.step = setting.kind === "int" ? "1" : "any";
      input.min = setting.minimum;
      if (setting.maximum !== null) input.max = setting.maximum;
    }
    if (setting.kind === "string" && setting.unset_means) {
      input.placeholder = setting.unset_means;
    }
  }
  if (!["boolean", "service", "effort"].includes(setting.kind)) {
    input.value = value === null || value === undefined ? "" : value;
  }
  input.setAttribute("aria-label", setting.label);
  if (setting.kind === "model") {
    input.dataset.modelPicker = "true";
    searchableModels(input, () => modelChoices(input.value, true));
    input.addEventListener("focus", () => refreshModels(input));
    input.addEventListener("pointerdown", () => refreshModels(input));
  }
  return input;
}

function formatTokenCount(count) {
  return Number(count).toLocaleString("en-US");
}

export function formatWindowSummary(info) {
  if (!info || info.context_window === null || info.context_window === undefined) {
    return "Unknown";
  }
  const count = formatTokenCount(info.context_window);
  if (info.source === "saved") return `${count} · custom`;
  if (info.source === "endpoint" || info.source === "catalog") {
    return `${count} · automatic`;
  }
  return count;
}

export async function editModelWindow(model, opts = {}) {
  if (!model) return false;
  const required = Boolean(opts.required);
  const found = opts.found || await look("model/window", { model });
  return new Promise((resolve, reject) => {
    const dialog = actionDialog("Context window");
    let changed = false;
    const [field, input] = inputField("Context window in tokens", "number");
    input.min = "1";
    input.step = "1";
    if (found.context_window !== null && found.context_window !== undefined) {
      input.value = String(found.context_window);
    }
    const intro = required
      ? `Enter the window configured for ${model}.`
      : model;
    dialog.append(el("p", "window-dialog-info", intro));
    if (found.automatic_window !== null && found.automatic_window !== undefined) {
      dialog.append(el(
        "p",
        "sub window-dialog-info",
        `Automatic: ${formatTokenCount(found.automatic_window)} tokens`,
      ));
    } else if (!required && (found.context_window === null
        || found.context_window === undefined)) {
      dialog.append(el(
        "p", "sub window-dialog-info", "No automatic window reported.",
      ));
    }
    const form = actionForm([field], "Save", async () => {
      const value = Number(input.value);
      if (!Number.isInteger(value) || value < 1) {
        throw new Error("Enter a positive whole number of tokens.");
      }
      await change("model/window/set", {
        model, url: found.url, context_window: value,
      });
      clearModelFeatures(model);
      changed = true;
      dialog.close();
    }, () => dialog.close());
    if (found.source === "saved" && found.automatic_window !== null
        && found.automatic_window !== undefined) {
      const actions = form.querySelector(".model-actions");
      const status = form.querySelector(".model-status");
      const reset = actionButton("Reset to automatic", async () => {
        if (reset.disabled) return;
        reset.disabled = true;
        status.replaceChildren();
        try {
          await change("model/window/set", {
            model, url: found.url, context_window: null,
          });
          clearModelFeatures(model);
          changed = true;
          dialog.close();
        } catch (error) {
          if (error.modelFailure) {
            status.append(modelFailureView(error.modelFailure));
          } else {
            status.textContent = error.message;
          }
        } finally {
          reset.disabled = false;
        }
      });
      actions.insertBefore(reset, actions.lastElementChild);
    }
    dialog.append(form);
    dialog.addEventListener("close", () => {
      if (changed) {
        resolve(true);
        return;
      }
      if (required) {
        reject(new Error(
          "The model needs its context window before it can be used.",
        ));
        return;
      }
      resolve(false);
    });
    input.focus();
    if (input.value) input.select();
  });
}

export async function ensureModelWindow(model) {
  if (!model) return;
  const found = await look("model/window", { model });
  if (found.context_window !== null) return;
  await editModelWindow(model, { required: true, found });
}

function workspaceControl(value, chosen) {
  const wrapper = el("div", "workspace-control");
  wrapper.append(el("span", "field-label", "Folder"));
  const line = el("div", "workspace-line");
  const path = el("span", "workspace-path", value || "Home");
  path.title = value || "Home";
  const button = el("button", "ghost", "Choose…");
  button.type = "button";
  button.setAttribute("aria-label", "Choose workspace");
  button.addEventListener("click", () => chooseWorkspace(value, async (folder) => {
    await chosen(folder, button);
    value = folder;
    path.textContent = folder;
    path.title = folder;
  }));
  line.append(path, button);
  wrapper.append(line);
  return wrapper;
}

function showPending(line, row) {
  if (!line) return;
  const pending = [];
  for (const name of row.pending || []) {
    const section = line.parentElement;
    const label = name === "workspace" && section.classList.contains("agent-settings")
      ? "Workspace" : section.querySelector('[data-session-setting="' + name + '"]')?.getAttribute("aria-label");
    if (label) pending.push(label);
  }
  line.hidden = !pending.length;
  line.textContent = pending.length ? `Next turn: ${pending.join(", ")}` : "";
}

export function sessionControls(row, { secondary = false } = {}) {
  const section = el("section", secondary ? "session-options" : "agent-settings");
  if (!secondary) {
    const title = el("h2", null, "Session");
    const settings = el("button", "ghost session-more");
    settings.type = "button";
    settings.title = "Session settings";
    settings.setAttribute("aria-label", "Open settings");
    settings.append(icon("settings", 16));
    settings.addEventListener("click", () => hooks.openSettings());
    title.append(settings);
    section.append(title);
  }
  const form = el("div", secondary ? "live-settings" : "session-settings");
  const runs = state.runsWith || {};
  const inputs = {};
  const status = el("div", "sub save-status", secondary ? "" : state.settingsStatus);
  const thinkingNote = el("div", "sub");
  thinkingNote.setAttribute("aria-live", "polite");
  status.setAttribute("aria-live", "polite");
  const sayStatus = (message) => {
    if (!secondary && (row.id === state.open || row === state.newSession)) {
      state.settingsStatus = message;
    }
    status.textContent = message;
  };
  const selectedModel = () => (inputs.model?.value ?? runs.model ?? row.model ?? "").trim();
  let capabilityVersion = 0;
  let subagentCapabilityVersion = 0;
  let utilityVersion = 0;
  const capabilities = async () => {
    const model = selectedModel();
    const version = ++capabilityVersion;
    const reply = await modelCapabilities(model, true);
    if (version === capabilityVersion && model === selectedModel()) {
      labelEfforts(inputs.thinking_effort, reply, thinkingNote,
        runs.thinking_effort || "default");
    }
  };
  const subagentCapabilities = async () => {
    if (!inputs.subagent_effort) return;
    const effectiveModel = () => (
      inputs.subagent_model?.value.trim() || selectedModel()
    );
    const model = effectiveModel();
    const version = ++subagentCapabilityVersion;
    const reply = await modelCapabilities(model, true);
    if (version === subagentCapabilityVersion && model === effectiveModel()) {
      const currentVal = inputs.subagent_effort.value || "";
      labelEfforts(inputs.subagent_effort, reply, el("span"), currentVal, {
        unsetMeans: "inherit session effort",
      });
    }
  };
  const refreshUtilities = async () => {
    const model = selectedModel();
    const version = ++utilityVersion;
    const reply = await modelUtilities(model || null);
    if (version !== utilityVersion || model !== selectedModel()) {
      return;
    }
    for (const [name] of UTILITY_CAPABILITIES) {
      if (inputs[name]) {
        populateServiceSelect(inputs[name], name, inputs[name].value, reply);
      }
    }
  };
  function updateDependentFields(name) {
    if (name === "model" || name === "thinking_effort") {
      // A route change can reset effort before its capability read returns.
      if (inputs.thinking_effort) {
        inputs.thinking_effort.value = runs.thinking_effort || "default";
        capabilities();
      }
      if (name === "model" && secondary) {
        refreshUtilities();
        subagentCapabilities();
      }
    }
    if (name === "subagent_model" || name === "subagent_effort") subagentCapabilities();
  }

  function currentValue(name, fallback = null) {
    // An explicit null follows the session route even if the saved default is pinned.
    if (runs[name] !== undefined) return runs[name];
    if (row[name] !== undefined) return row[name];
    return state.effectivePins?.[name] ?? state.settings.find(item => item.name === name)?.value ?? fallback;
  }

  const update = async (name, value, control) => {
    const draft = row === state.newSession;
    const previous = currentValue(name, name === "subagents" ? true : null);
    if (name === "auto_speak" && value === "off") stopAutoSpeak();
    control.disabled = true;
    sayStatus("Updating…");
    try {
      if (name === "model") await ensureModelWindow(value);
      if (draft) {
        if (row !== state.newSession) return;
        let feedback = "Updated";
        if (name === "model") {
          feedback = await changeDraftModel(row, value) || feedback;
          if (row !== state.newSession) return;
        } else {
          row[name] = value;
          if (name === "thinking_effort") row._explicitEffort = true;
        }
        sayStatus(feedback);
      } else {
        const reply = await change("session/set", { session: row.id, [name]: value });
        updateSessionSettings(row.id, reply.set);
        Object.assign(runs, reply.set);
        if (state.open === row.id) {
          if (reply.effective_pins) state.effectivePins = reply.effective_pins;
          if (name === "workspace") hooks.refreshCheckout?.().catch((error) => sayStatus(error.message));
        }
        sayStatus(reply.feedback?.join(" ") || (reply.next_turn ? "Applies next turn" : "Updated"));
      }
      if (name === "auto_speak" && (draft ? row === state.newSession : state.open === row.id)) {
        for (const peer of document.querySelectorAll('[data-session-setting="auto_speak"]')) {
          if (peer.type === "checkbox") peer.checked = value === "on";
          else peer.value = value;
        }
      }
      updateDependentFields(name);
      if (name === "model" || name === "stt_service") {
        window.dispatchEvent(new CustomEvent("zero:session-changed"));
      }
    } catch (error) {
      if (control.type === "checkbox") control.checked = name === "auto_speak" ? previous === "on" : Boolean(previous);
      else if (control.tagName === "SELECT" || control.type === "number") control.value = previous ?? "";
      sayStatus(error.message);
      if (secondary && (!$("settings-dialog").open || !control.isConnected)) {
        notify(control.getAttribute("aria-label") + " update failed. " + error.message);
      }
      updateDependentFields(name);
      throw error;
    } finally {
      control.disabled = false;
    }
  };
  const updates = state.settingUpdates;
  const apply = (name, value, control) => trackSessionUpdate(updates, update(name, value, control));
  function group(label, open = false) {
    const details = bindFold(el("details", "settings-fold"), "session:" + label, open);
    details.append(el("summary", null, label));
    if (label === "Services & media") details.append(sourceNote());
    return details;
  }
  const fields = secondary ? [
    [form, [
      ["model", "Session model", selectedModel()],
      ["network", "Session network", runs.network || row.network || state.hello.network],
    ]],
    [group("Services & media"), [
      ...UTILITY_CAPABILITIES.map(([name, label]) => [
        name, label, runs[name] || row[name] || "auto",
      ]),
      ["auto_speak", "Auto-speak", runs.auto_speak || row.auto_speak || "off"],
    ]],
    [group("Subagents", true), [
      ["subagents", "Allow subagents", currentValue("subagents", true)],
      ["subagent_model", "Subagent model", currentValue("subagent_model")],
      ["subagent_effort", "Subagent effort", currentValue("subagent_effort")],
    ]],
  ] : [[form, [
    ["model", "Model", row.model],
    ["thinking_effort", "Thinking effort", runs.thinking_effort],
    ["mode", "Mode", row.mode],
  ]]];
  for (const [container, controls] of fields) {
    if (container !== form) form.append(container);
    for (const [name, label, value] of controls) {
      const isUtility = UTILITY_CAPABILITIES.some(([cap]) => cap === name);
      const setting = state.settings.find((each) => each.name === name)
        || {
          name,
          kind: isUtility ? "service"
            : name === "subagents" ? "boolean"
              : name === "subagent_model" ? "model"
                : (name === "thinking_effort" || name === "subagent_effort") ? "effort"
                  : name === "auto_speak" || name === "network" ? "choice" : name,
          choices: name === "auto_speak" ? ["off", "on"] : value ? [value] : [],
          unset_means: name === "subagent_model" ? "session model"
            : name === "subagent_effort" ? "inherit session effort" : null,
          empty_means_none: name === "subagent_model" || name === "subagent_effort",
          label,
        };
      const input = fieldInput({ ...setting, label }, value);
      input.dataset.sessionSetting = name;
      const wrapper = el("label", secondary ? "setting-row" : null, label);
      wrapper.append(input);
      container.append(wrapper);
      inputs[name] = input;
      input.addEventListener("change", () => {
        const clearEmpty = setting.empty_means_none
          || name === "subagent_model"
          || name === "subagent_effort";
        const nextValue = input.type === "checkbox"
          ? input.checked
          : (clearEmpty && input.value === "" ? null : input.value);
        if (name === "subagent_model") subagentCapabilities();
        apply(name, nextValue, input).catch(() => {});
      });
    }
  }
  if (secondary) {
    const limits = group("Limits & context");
    for (const [name, label] of [
      ["budget_weighted_tokens", "Weighted token limit"], ["timeout_seconds", "Turn limit (seconds)"],
    ]) {
      const input = fieldInput({
        name, label, kind: name === "timeout_seconds" ? "number" : "int",
        minimum: name === "timeout_seconds" ? "0" : "1", maximum: null,
      }, state.effectivePins?.[name] ?? runs[name] ?? row[name]);
      input.dataset.sessionSetting = name;
      input.placeholder = "Uncapped";
      input.addEventListener("change", () => {
        if (!input.reportValidity()) return;
        const value = input.value === "" ? null : Number(input.value);
        apply(name, value, input).catch(() => {});
      });
      const wrapper = el("label", "setting-row limit", label);
      wrapper.append(input);
      limits.append(wrapper);
    }
    limits.append(contextControl(selectedModel(), sayStatus));
    form.append(limits);
    subagentCapabilities();
    refreshUtilities();
  } else {
    form.append(thinkingNote, workspaceControl(row.workspace, async (folder, button) => {
      await apply("workspace", folder, button);
    }));
    const speak = el("label", "auto-speak", "Auto-speak");
    const input = el("input");
    input.type = "checkbox";
    input.setAttribute("role", "switch");
    input.dataset.sessionSetting = "auto_speak";
    input.checked = currentValue("auto_speak", "off") === "on";
    input.addEventListener("change", () => {
      apply("auto_speak", input.checked ? "on" : "off", input).catch(() => {});
    });
    speak.append(input);
    form.append(speak);
    capabilities();
  }
  form.append(status);
  section.append(form);
  const pending = el("p", "sub pending-settings");
  section.append(pending);
  showPending(pending, row);
  return section;
}

function contextControl(model, report) {
  const control = el("div", "setting-row context-window-control");
  const value = el("span", "context-window-value", model ? "…" : "—");
  const edit = el("button", "ghost", "Edit");
  edit.type = "button";
  edit.disabled = !model;
  edit.setAttribute("aria-label", "Edit context window");
  const line = el("div", "workspace-line");
  line.append(value, edit);
  control.append(el("span", "field-label", "Context window"), line);
  const refresh = async () => {
    const info = await look("model/window", { model });
    value.textContent = formatWindowSummary(info);
  };
  edit.addEventListener("click", async () => {
    try {
      if (await editModelWindow(model)) {
        await refresh();
        drawDetails({ draftChanged: true });
      }
    } catch (error) {
      report(error.message);
    }
  });
  if (model) refresh().catch(() => { value.textContent = "Unknown"; });
  return control;
}

export function drawUsage() {
  $("usage").hidden = !state.open || Boolean(rowOf(state.open)?.workscheme);
  const context = state.context || {};
  const cache = context.cached_share;
  $("usage").textContent = `Context ${tokens(context.tokens)}`
    + (context.line ? ` / ${tokens(context.line)}` : "")
    + ` · Cache ${cache === null || cache === undefined
      ? "—" : `${Math.round(cache * 100)}%`}`
    + (state.usage ? ` · ${state.usage.summary}` : "");
  $("usage").title = "Context, cache share, and session usage";
  const line = context.line;
  if (line && context.tokens) {
    const meter = el("div", "meter");
    const fill = el("i");
    fill.style.width = `${Math.min(100, 100 * context.tokens / line)}%`;
    meter.append(fill);
    $("usage").append(meter);
  }
}

export function registerOverview(host) {
  const root = el("div", "overview");
  initDetails({ root });
  host.registerPanel({
    id: "overview", label: "Overview", supportsStage: true, order: 0,
    render: () => root,
  });
}

function goal(row) {
  const section = el("section", "goal");
  const prompt = state.records.findLast((record) =>
    entries.entryType(record) === "chat/user_message" && !entries.field(record, "steer"));
  const text = row.workscheme?.name || row.frame || entries.messageText(prompt);
  section.append(el("h2", null, row.workscheme ? "Python run" : row.frame ? "Agent frame" : "Active goal"),
    el("p", "goal-text", text || (state.newSession ? "Set a goal in your first message." : row.title)));
  if (text?.length > 100 || text?.includes("\n")) {
    section.classList.add("foldable");
    const key = "goal:" + (row.id || "new");
    const expand = el("button", "ghost");
    function show(open) {
      section.classList.toggle("expanded", open);
      expand.setAttribute("aria-expanded", String(open));
      expand.textContent = open ? "Show less" : "Show more";
    }
    show(expanded(key, false));
    expand.addEventListener("click", () => {
      const open = !section.classList.contains("expanded");
      show(open);
      setExpanded(key, open);
    });
    section.append(expand);
  }
  const line = el("div", "branch");
  if (state.git) {
    const current = state.git;
    const branch = current.branch || current.head_sha?.slice(0, 9) || "Detached";
    const count = current.changed_files?.length || 0;
    const files = el("button", "ghost", count ? count + " changed" : "Clean");
    files.addEventListener("click", () => hooks.panels.open("files")?.showChanges?.());
    line.append(icon("branch", 15), el("strong", null, branch), files);
  } else if (state.gitError) {
    line.append(el("span", "error", state.gitError));
  } else if (row.workspace) {
    line.append(icon("files", 15), el("strong", null, folderName(row.workspace)));
  }
  if (state.worktree) line.append(el("span", "tag", state.worktree.cleaned ? "Cleaned" : "Worktree"));
  line.title = row.workspace || "";
  section.append(line);
  return section;
}

function deliverables() {
  const items = entries.deliverables(state.records);
  if (!items.length) return null;
  const section = el("section", "pinned-files");
  section.append(el("h2", null, "Deliverables"));
  for (const item of items) {
    const button = decorate(el("button", "ghost", item.name), "file");
    button.addEventListener("click", () => hooks.panels.open("files")?.showArtifact?.(item));
    section.append(button);
  }
  return section;
}

export function drawDetails({ draftChanged = false } = {}) {
  const panel = hooks.root;
  const draft = state.newSession;
  const row = draft || rowOf(state.open);
  drawUsage();
  hooks.panels?.refresh();
  if (draft && !draftChanged && panel.draftRow === draft) return;
  panel.draftRow = draft;
  if (row && !draft) showPending($("settings-body")?.querySelector(".pending-settings"), row);
  const editing = state.settingUpdates.size || panel.contains(document.activeElement)
    || panel.querySelector("select[aria-expanded=true]");
  if (!draft && row && editing && panel.session === state.open) {
    showPending(panel.querySelector(".pending-settings"), row);
    return;
  }
  panel.session = state.open;
  panel.replaceChildren();
  if (!row || !state.runsWith) {
    if (state.open || !state.hello) return;
    $("timeline").replaceChildren();
    panel.append(el("p", "panel-empty", "Open a session to see its goal, settings and deliverables."));
    return;
  }
  if (hooks.panels) {
    panel.append(goal(row));
    const files = deliverables();
    if (files) panel.append(files);
  }
  if (!row.workscheme) panel.append(sessionControls(row));
}
