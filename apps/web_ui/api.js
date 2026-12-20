/* HTTP door requests, browser pairing, and model capability lookups. */

import { effortLabel, effortProblem, effortSupport, effortValues, el, state } from "./dom.js";

let wakeHandler = () => {};

export function setWakeHandler(fn) {
  wakeHandler = fn;
}

export function newId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return String(Date.now()) + Math.random().toString(16).slice(2);
}

export async function pairBrowser() {
  const fragment = new URLSearchParams(location.hash.slice(1));
  state.launch = Object.fromEntries(fragment);
  delete state.launch.pair;
  const paired = fragment.get("pair");
  if (paired) {
    localStorage.setItem("zero.browser", paired);
    fragment.delete("pair");
    history.replaceState(null, "", location.pathname
      + (fragment.size ? `#${fragment}` : ""));
  }
  return restoreBrowser();
}

async function restoreBrowser() {
  const key = localStorage.getItem("zero.browser");
  if (!key) return;
  const response = await fetch("/api/browser", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ key }),
  });
  if (!response.ok) {
    throw new Error("This browser is not paired. Run zero web once.");
  }
}

export function recoverDoor() {
  return globalThis.zeroDesktop?.recover ? globalThis.zeroDesktop.recover() : restoreBrowser();
}

// A dropped reply is ambiguous. A mutation gets only its normal one retry,
// with the original request ID, even if Desktop had to restore the door.
export async function post(payload, retryChange = false) {
  try {
    return await request(payload);
  } catch (error) {
    const { status } = error;
    if (status >= 400 && status < 500 && status !== 408 && status !== 429) throw error;
    if (!status && globalThis.zeroDesktop?.recover) await recoverDoor();
    else if (!retryChange) throw error;
    return request(payload);
  }
}

async function request(payload, restored = false) {
  const reply = await fetch("/api/request", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    credentials: "same-origin",
  });
  if (reply.status === 401) {
    if (!restored) {
      try { await recoverDoor(); }
      catch (error) {
        error.status = reply.status;
        throw error;
      }
      return request(payload, true);
    }
    const error = new Error("This browser is not paired. Run zero web once.");
    error.status = 401;
    throw error;
  }
  if (!reply.ok) {
    const body = await reply.json().catch(() => null);
    const error = new Error(body?.error || `HTTP ${reply.status}`);
    error.status = reply.status;
    throw error;
  }
  return reply.json();
}

// A look: its reply, an error thrown for a no
export async function look(message, fields) {
  const reply = await post({ message, ...(fields || {}) });
  if (!reply.ok) throw new Error(reply.error);
  return reply;
}

// A change: its own id, sent again with the same id if the first try
// never came back, so the server runs it once
export async function change(message, fields) {
  const payload = { message, id: newId(), ...(fields || {}) };
  const reply = await post(payload, true);
  wakeHandler();
  // The door can report a socket or startup failure in an HTTP 200 response.
  if (!reply.ok
      && /^(?:ZERO's (?:old )?server |another zero has been starting ZERO's server )/.test(reply.error || "")) {
    throw new Error(reply.error);
  }
  if (!reply.ok) {
    const error = new Error(reply.error);
    error.modelFailure = reply.model_failure;
    error.refused = true;
    throw error;
  }
  return reply;
}

export function clearModelFeatures(model = null) {
  if (!model) {
    state.features.clear();
    state.utilities.clear();
    return;
  }
  for (const key of [...state.features.keys()]) {
    try {
      if (JSON.parse(key)[0] === model) state.features.delete(key);
    } catch {
      // Ignore unexpected keys.
    }
  }
  state.utilities.delete(model);
  state.utilities.delete("");
}

export async function modelUtilities(model = null, fresh = false) {
  const key = model || "";
  const saved = state.utilities.get(key);
  if (!fresh && saved && Date.now() < saved.until) {
    return saved.reply.catch(() => null);
  }
  const reply = look("model/utilities", model ? { model } : {});
  state.utilities.set(key, { until: Date.now() + 15000, reply });
  return fresh ? reply : reply.catch(() => null);
}

export async function uploadAttachment(file, opts = {}, restored = false) {
  const params = new URLSearchParams();
  if (file.name) params.set("name", file.name);
  if (file.type) params.set("media_type", file.type);
  if (opts.allowOverLimit) params.set("allow_over_limit", "1");
  const reply = await fetch(`/api/attachments?${params}`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": file.type || "application/octet-stream" },
    body: file,
  });
  if (reply.status === 401) {
    if (!restored) {
      await recoverDoor();
      return uploadAttachment(file, opts, true);
    }
    const error = new Error("This browser is not paired. Run zero web once.");
    error.status = 401;
    throw error;
  }
  let body = {};
  try { body = await reply.json(); } catch { /* Non-JSON error body. */ }
  if (!reply.ok || !body.ok) {
    const error = new Error(body.error || `HTTP ${reply.status}`);
    error.status = reply.status;
    error.overLimit = Boolean(body.over_limit || reply.status === 413);
    throw error;
  }
  return body.attachment;
}

// A saved explicit effort needs its first validation. Subsequent sends
// use the last result while the picker refreshes its evidence.
export function knownCapabilities(model, tools, explicitEffort) {
  const entry = state.features.get(JSON.stringify([model, tools]));
  if (!entry || Date.now() >= entry.until) void modelCapabilities(model, tools);
  if (!entry?.result && explicitEffort) return modelCapabilities(model, tools);
  return entry?.result;
}

export async function modelCapabilities(model, tools, fresh = false) {
  if (!model) return null;
  const key = JSON.stringify([model, tools]);
  const saved = state.features.get(key);
  if (!fresh && saved && Date.now() < saved.until) {
    return saved.reply.catch(() => null);
  }
  const reply = change("model/features", { model, tools });
  const pending = { until: Date.now() + 15000, reply, result: saved?.result };
  state.features.set(key, pending);
  const forget = () => {
    if (state.features.get(key) === pending) state.features.delete(key);
  };
  // An account can change from another app between picker reads.
  reply.then((result) => {
    if (result.registration_id) forget();
    else pending.result = result;
  }, forget);
  return fresh ? reply : reply.catch(() => null);
}

export async function inheritedEffortReset(model, effort) {
  if (!model || !effort || effort === "default") return "";
  const reply = await modelCapabilities(model, true);
  if (effortSupport(reply, effort) === false && !effortProblem(reply, "default")) {
    return `Thinking effort reset from ${effort} to Default for ${model}.`;
  }
  return "";
}

export async function changeDraftModel(draft, model) {
  const previous = draft.model;
  const effort = draft.thinking_effort;
  const feedback = model !== previous && !draft._explicitEffort
    ? await inheritedEffortReset(model, effort) : "";
  if (state.newSession !== draft || draft.model !== previous) return "";
  draft.model = model;
  draft._explicitModel = true;
  if (feedback && !draft._explicitEffort && draft.thinking_effort === effort) {
    draft.thinking_effort = "default";
    return feedback;
  }
  return "";
}

export function labelEfforts(input, reply, note, selected = input.value || "default", opts = {}) {
  const unsetMeans = opts.unsetMeans || null;
  const effectiveSelected = (selected === null || selected === undefined || selected === "")
    ? (unsetMeans ? "" : "default")
    : selected;
  const choices = [
    ...(unsetMeans ? [""] : []),
    ...new Set([...effortValues(reply), ...(effectiveSelected ? [effectiveSelected] : [])]),
  ];
  input.replaceChildren(...choices.map((value) => {
    if (value === "") {
      const option = el("option", null, unsetMeans);
      option.value = "";
      return option;
    }
    const supported = effortSupport(reply, value);
    const suffix = supported === false ? " (unavailable)"
      : supported === null ? " (unverified)" : "";
    const option = el("option", null, effortLabel(value, reply) + suffix);
    option.value = value;
    option.disabled = supported === false;
    return option;
  }));
  input.value = effectiveSelected;
  const hidden = !unsetMeans && effectiveSelected === "default"
    && reply?.thinking_effort?.status === "verified_none"
    && !reply.thinking_effort.thinking_toggle;
  const wrapper = input.closest(".setting-row") || input.closest("label");
  if (wrapper) wrapper.hidden = hidden;
  note.hidden = hidden;
  note.textContent = effectiveSelected ? effortProblem(reply, effectiveSelected, true) : "";
}
