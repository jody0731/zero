/* Composer, unsent drafts, submission tracking, slash commands, and rewind. */

import { stopAutoSpeak } from "./auto_speak.js";
import { confirmAction, notify } from "./controls.js";
import { change, changeDraftModel, knownCapabilities, look, newId } from "./api.js";
import { registry } from "./components.js";
import {
  $, UTILITY_CAPABILITIES, actionDialog, copyText, draftKey, effortProblem, el,
  formatBytes, queueDuringTurn, rowOf, state, updateSessionSettings,
} from "./dom.js";
import { archiveSession } from "./sessions.js";
import { lastAssistantText, outgoing, showSending } from "./timeline.js";

// One in flight and 32 waiting, as on the terminal's normal lane.
const PENDING_SENDS_MAX = 33;
const PENDING_SENDS_STORAGE = "zero.pendingSends";
const SHUTDOWN_REFUSALS = new Set([
  "the server is shutting down",
  "the server is shutting down; send it again once it's back",
]);
const composerWarnings = new Map();
const restoredDrafts = new Set();
const draftRevisions = new Map();

function edited(key) {
  draftRevisions.set(key, (draftRevisions.get(key) || 0) + 1);
}
const sendQueues = new Map();
const createdSessions = new WeakMap();
const draftFirstSends = new WeakMap();
const pendingSends = new Map();
const unconfirmedSends = new Set();
const retrying = new Set();
const unconfirmedCreations = new Map();
const unsavedDraftRestores = new Map();
const recoveredDrafts = new Map();
const skillCatalogs = new Map();
const skillRequests = new Set();
let commandsDismissed = false;
let creationRecovery = null;
let creationRecoveryRetry = false;
let recoveredNewSession = null;

let hooks = {
  openSession: () => {},
  openNew: () => {},
  openSettings: () => {},
  drawDetails: () => {},
  drawHead: () => {},
  ensureModelWindow: () => {},
};

export function getComposerAttachments(session = state.open, draft = null) {
  const key = draftKey(session, draft);
  return state.composerAttachments.get(key) ?? readComposerAttachments(key);
}

function readComposerAttachments(sessionOrKey, draft = null) {
  const key = typeof sessionOrKey === "string" ? sessionOrKey : draftKey(sessionOrKey, draft);
  try {
    const stored = localStorage.getItem(`zero.draftAttachments.${key}`);
    const items = JSON.parse(stored || "[]");
    return Array.isArray(items) ? items.filter((item) => item?.attachment_id) : [];
  } catch {
    return [];
  }
}

function writeComposerAttachments(sessionOrKey, items, draft = null) {
  const key = typeof sessionOrKey === "string" ? sessionOrKey : draftKey(sessionOrKey, draft);
  const storageKey = `zero.draftAttachments.${key}`;
  try {
    if (items.length) localStorage.setItem(storageKey, JSON.stringify(items));
    else localStorage.removeItem(storageKey);
    return true;
  } catch {
    return false;
  }
}

export function setComposerAttachments(session, items, draft = null) {
  const key = draftKey(session, draft);
  const clean = Array.isArray(items) ? items.filter((item) => item?.attachment_id) : [];
  edited(key);
  state.composerAttachments.set(key, clean);
  const saved = writeComposerAttachments(key, clean);
  if (key === draftKey(state.open)) renderComposerAttachments();
  return saved;
}

function attachmentKey(owner) {
  if (owner && typeof owner === "object") {
    return createdSessions.get(owner) || draftKey(null, owner);
  }
  return draftKey(owner);
}

export function addComposerAttachment(owner, item) {
  if (!item?.attachment_id) return;
  const key = attachmentKey(owner);
  const current = getComposerAttachments(key);
  if (current.some((each) => each.attachment_id === item.attachment_id)) return;
  setComposerAttachments(key, [...current, item]);
}

export function removeComposerAttachment(key, id) {
  removeComposerAttachments(attachmentKey(key), [id]);
}

export function removeComposerAttachments(key, attachmentIds) {
  if (!attachmentIds.length) return;
  const removed = new Set(attachmentIds);
  setComposerAttachments(key, getComposerAttachments(key)
    .filter((item) => !removed.has(item.attachment_id)));
}

function mergeAttachments(...groups) {
  const items = new Map();
  for (const group of groups) {
    for (const item of group) {
      if (item?.attachment_id && !items.has(item.attachment_id)) {
        items.set(item.attachment_id, item);
      }
    }
  }
  return [...items.values()];
}

function addComposerWarning(owner, node) {
  const key = attachmentKey(owner);
  const list = composerWarnings.get(key) || [];
  list.push(node);
  composerWarnings.set(key, list);
  if (key === draftKey(state.open)) renderComposerAttachments();
}

function removeComposerWarning(owner, node) {
  const key = attachmentKey(owner);
  const list = (composerWarnings.get(key) || []).filter((each) => each !== node);
  if (list.length) composerWarnings.set(key, list);
  else composerWarnings.delete(key);
  if (key === draftKey(state.open)) renderComposerAttachments();
}

export function renderComposerAttachments() {
  const tray = $("composer-attachments");
  if (!tray) return;
  if (!state.open && !state.newSession) {
    tray.replaceChildren();
    tray.hidden = true;
    return;
  }
  const key = draftKey(state.open);
  const items = getComposerAttachments(key);
  const warnings = composerWarnings.get(key) || [];
  tray.replaceChildren();
  for (const item of items) {
    const chip = el("span", "attachment-chip");
    chip.dataset.attachmentId = item.attachment_id;
    chip.append(el("span", "attachment-chip-name", item.name || item.attachment_id));
    if (typeof item.size_bytes === "number" && item.size_bytes > 0) {
      chip.append(el("span", "attachment-chip-size", formatBytes(item.size_bytes)));
    }
    const remove = el("button", "attachment-chip-remove", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remove ${item.name || "attachment"}`);
    remove.addEventListener("click", () => {
      removeComposerAttachment(key, item.attachment_id);
    });
    chip.append(remove);
    tray.append(chip);
  }
  for (const warn of warnings) tray.append(warn);
  for (const id of unconfirmedSends) {
    const pending = pendingSends.get(id);
    if (pending?.session !== state.open || !pending.submitFields) continue;
    const retry = el("button", "attachment-chip", "Retry delivery · " + (pending.text.trim().slice(0, 32) || "Attachment"));
    retry.type = "button";
    retry.disabled = retrying.has(id);
    retry.title = "Delivery unconfirmed. Retry this same message once.";
    retry.addEventListener("click", () => retrySubmission(id));
    tray.append(retry);
  }
  tray.hidden = !tray.children.length;
}

export async function hydrateComposerAttachments(session, ids, { stagedOnly = false } = {}) {
  if (!Array.isArray(ids) || !ids.length) return;
  const loaded = await Promise.all(ids.map(async (id) => {
    if (typeof id === "object" && id?.attachment_id) return id;
    try {
      const reply = await look("attachment/get", {
        attachment_id: id, ...(session ? { session } : {}),
      });
      return reply.attachment || { attachment_id: id, name: id, size_bytes: 0 };
    } catch {
      return { attachment_id: id, name: id, size_bytes: 0 };
    }
  }));
  const staged = getComposerAttachments(session);
  setComposerAttachments(session, stagedOnly
    ? staged.map((item) => loaded.find((each) => each.attachment_id === item.attachment_id) || item)
    : mergeAttachments(staged, loaded));
}

const inputCommitters = new Set();
let committing = null;

export function mountComposerPlugins() {
  const form = $("composer");
  const textarea = $("text");
  const controls = $("composer-controls");
  const tray = $("composer-attachments");
  if (!form || !textarea || !controls) return;
  const ctx = {
    form,
    textarea,
    controls,
    tray,
    beforeSend: callback => inputCommitters.add(callback),
    currentDraftKey: () => state.newSession || draftKey(state.open),
    readDraft: readComposerDraft,
    writeDraft: writeComposerDraft,
    getAttachments: (session = state.open) => getComposerAttachments(session),
    addAttachment: addComposerAttachment,
    removeAttachment: removeComposerAttachment,
    addWarning: addComposerWarning,
    removeWarning: removeComposerWarning,
    renderAttachments: renderComposerAttachments,
  };
  for (const mount of registry.composers()) mount(ctx);
  renderComposerAttachments();
}

export function initComposer(callbacks) {
  hooks = { ...hooks, ...callbacks };
  restorePendingSends();
  $("text").addEventListener("input", () => {
    restoredDrafts.delete(draftKey(state.open));
    saveComposerDraft();
    sizeComposer();
    commandsDismissed = false;
    const text = $("text").value;
    if (text.startsWith("/") && (text === "/" || !skillCatalogs.has(skillLocation()?.key))) {
      refreshSkillCompletions();
    }
    drawCommands();
  });
  $("composer").addEventListener("submit", send);
  $("text").addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (!$("commands").hidden) {
      const choices = $("commands").querySelectorAll("button");
      if (["ArrowDown", "ArrowUp"].includes(event.key)) {
        event.preventDefault();
        choices[state.commandIndex].setAttribute("aria-selected", "false");
        state.commandIndex = (state.commandIndex
          + (event.key === "ArrowDown" ? 1 : choices.length - 1)) % choices.length;
        highlightCommand(choices[state.commandIndex]);
        return;
      }
      if (event.key === "Escape") {
        commandsDismissed = true;
        hideCommands();
        return;
      }
      const choice = choices[state.commandIndex];
      if (event.key === "Enter" && !event.shiftKey && choice && choice.dataset.skill !== $("text").value) {
        event.preventDefault();
        choice.click();
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey) {
      send(event);
    }
  });
  $("stop").addEventListener("click", async () => {
    const button = $("stop");
    const session = state.open;
    if (button.disabled || !session) return;
    button.disabled = true;
    try {
      await stopSession(session);
    } catch (error) {
      notify(error.message);
    } finally {
      button.disabled = false;
    }
  });
}

export async function stopSession(session) {
  const receipt = await change("session/stop", { session, source: "web" });
  restoreWithdrawn(session, (receipt.withdrawn || []).map((item) => item.id));
}

function saveSubmissions() {
  try {
    const pending = JSON.stringify([...state.submissions]);
    sessionStorage.setItem("zero.submissions", pending);
  } catch {
    // Keep tracking in memory when this tab cannot use session storage.
  }
}

function savePendingSends(replaced) {
  try {
    const pending = replaced
      ? [...pendingSends].filter(([id]) => !replaced.has(id)).map(([, message]) => message)
      : [...pendingSends.values()];
    if (pending.length) sessionStorage.setItem(PENDING_SENDS_STORAGE, JSON.stringify(pending));
    else sessionStorage.removeItem(PENDING_SENDS_STORAGE);
    return true;
  } catch {
    return false;
  }
}

function rememberCreation(id, draft, knownSessions = null) {
  const entry = pendingSends.get(id);
  const { id: wireId, text, attachments, source, ...settings } = entry.createRequest.fields;
  const creationId = entry.creationId ?? id;
  const key = entry.draft_key || draftKey(null, draft ?? settings);
  const targetDraft = draft ?? { ...settings, _draftKey: key };
  const prior = knownSessions ?? entry.known_sessions ?? state.sessionMap.keys();
  const creation = {
    id, creationId, draft: targetDraft, draftKey: key,
    knownSessions: new Set(prior),
    deferredIds: new Set(),
  };
  unconfirmedCreations.set(creationId, creation);
  return creation;
}

function pendingCreation(key = null) {
  const list = [...unconfirmedCreations.values()];
  if (key === null) return list.at(-1);
  return list.filter((item) => item.draftKey === key).at(-1);
}

function pendingCreationForSession(session) {
  return [...unconfirmedCreations.values()]
    .filter((item) => !item.knownSessions?.has(session))
    .at(-1) || null;
}

function restorePendingSends() {
  let pending;
  try {
    pending = JSON.parse(sessionStorage.getItem(PENDING_SENDS_STORAGE) || "[]");
  } catch {
    return;
  }
  if (!Array.isArray(pending) || !pending.length) return;
  for (const entry of pending) {
    if (!entry?.id || typeof entry.id !== "string" || typeof entry.text !== "string"
        || !Array.isArray(entry.attachments)) {
      continue;
    }
    pendingSends.set(entry.id, entry);
    const request = entry.createRequest;
    if (entry.isNew && entry.dispatched && !entry.session && request?.fields?.id === entry.id
        && ["session/send", "session/send_with_attachments"].includes(request.message)) {
      rememberCreation(entry.id);
    }
  }
  const restoreIds = new Set();
  for (const [id, message] of pendingSends) {
    const byCreationId = message.creationId ? unconfirmedCreations.get(message.creationId) : undefined;
    const creation = byCreationId
      ?? (message.session
        ? pendingCreationForSession(message.session)
        : pendingCreation(message.draft_key || "__new__"));
    if (message.dispatched && message.session) {
      unconfirmedSends.add(id);
    } else if (!message.dispatched && creation && creation.id !== id) {
      creation.deferredIds.add(id);
    } else if (creation?.id !== id) {
      restoreIds.add(id);
    }
  }
  restorePendingDrafts(restoreIds);
  savePendingSends();
}

function restorePendingDrafts(restoreIds, session = null) {
  const drafts = new Map();
  for (const [id, message] of pendingSends) {
    if (!restoreIds.has(id)) continue;
    const target = message.session ?? session;
    const targetDraftKey = target ? null : (message.draft_key || "__new__");
    const bucketKey = target ? `s:${target}` : `d:${targetDraftKey}`;
    let bucket = drafts.get(bucketKey);
    if (!bucket) {
      bucket = {
        session: target,
        draft: target ? null : {
          _draftKey: targetDraftKey,
          ...(message.project_id ? { project_id: message.project_id } : {}),
          ...(message.workspace ? { workspace: message.workspace } : {}),
        },
        ids: [],
      };
      drafts.set(bucketKey, bucket);
    }
    bucket.ids.push(id);
  }
  for (const bucket of drafts.values()) {
    if (!bucket.session && bucket.draft?._draftKey && bucket.draft._draftKey !== "__new__") {
      recoveredDrafts.set(bucket.draft._draftKey, { ...bucket.draft });
    }
    restoreMessages(bucket.session, bucket.ids, undefined, bucket.draft);
  }
}

export function takeRecoveredDraft(projectId = undefined) {
  if (projectId === undefined) {
    const entries = [...recoveredDrafts.entries()];
    if (!entries.length) return null;
    const [key, draft] = entries.at(-1);
    recoveredDrafts.delete(key);
    return draft;
  }
  for (const [key, draft] of recoveredDrafts.entries()) {
    if ((draft.project_id ?? null) === projectId) {
      recoveredDrafts.delete(key);
      return draft;
    }
  }
  return null;
}

export function deliveryRecorded(id) {
  if (state.submissions.delete(id)) saveSubmissions();
  // The journal may arrive before either HTTP attempt returns.
  const pending = pendingSends.get(id);
  if (unconfirmedSends.delete(id) || (pending?.session && pending.dispatched)) {
    pendingSends.delete(id);
    savePendingSends();
    if (pending?.session === state.open) renderComposerAttachments();
  }
}

async function retrySubmission(id) {
  if (!unconfirmedSends.has(id) || retrying.has(id)) return;
  const pending = pendingSends.get(id);
  const { session, submitFields } = pending;
  if (session !== state.open || submitFields.session !== session || submitFields.id !== id) return;
  retrying.add(id);
  stopAutoSpeak();
  renderComposerAttachments();
  try {
    const message = submitFields.attachments ? "session/submit_with_attachments" : "session/submit";
    const receipt = await change(message, submitFields);
    if (!unconfirmedSends.delete(id)) return;
    pendingSends.delete(id);
    const tracked = trackSubmission(id, session, receipt, pending);
    savePendingSends();
    if (tracked) await checkSessionDeliveries(session);
  } catch (error) {
    if (!unconfirmedSends.has(id)) return;
    if (isDefiniteRefusal(error)) restoreWithdrawn(session, [id]);
    else await checkSessionDeliveries(session);
    if (pendingSends.has(id) || restoredDrafts.has(session)) notify(error.message);
  } finally {
    retrying.delete(id);
    if (session === state.open) renderComposerAttachments();
  }
}

export function restoreWithdrawn(session, ids) {
  const withdrawn = [];
  const attachmentIds = [];
  for (const id of ids) {
    const message = state.submissions.get(id)
      || (unconfirmedSends.has(id) && pendingSends.get(id));
    if (message?.session !== session) continue;
    const attachments = (Array.isArray(message.attachments) ? message.attachments : []).map((item) => {
      if (typeof item !== "string") return item;
      attachmentIds.push(item);
      return { attachment_id: item, name: item };
    });
    pendingSends.set(id, { id, session, text: message.text, attachments });
    withdrawn.push(id);
    state.submissions.delete(id);
    unconfirmedSends.delete(id);
  }
  if (!withdrawn.length) return;
  restoreMessages(session, withdrawn);
  savePendingSends();
  saveSubmissions();
  if (attachmentIds.length) hydrateComposerAttachments(session, attachmentIds, { stagedOnly: true });
}

function restoreMessages(session, ids, restored, draft = null) {
  if (!ids.length) return restored;
  const key = draftKey(session, draft);
  const messages = ids.map((id) => {
    const message = pendingSends.get(id);
    outgoing(message.id)?.remove();
    message.session = session;
    message.dispatched = false;
    delete message.createRequest;
    return message;
  });
  const active = session
    ? state.open === session
    : (state.open === null && Boolean(state.newSession) && (!draft || state.newSession === draft));
  const draftText = active ? $("text").value : readComposerDraft(session, draft);
  const prefix = restored?.text || "";
  const keepsPrefix = prefix && (draftText === prefix || draftText.startsWith(prefix + "\n\n"));
  const remaining = keepsPrefix ? draftText.slice(prefix.length + 2) : draftText;
  const text = [keepsPrefix ? prefix : "", ...messages.map((item) => item.text)]
    .filter(Boolean).join("\n\n");
  const nextDraft = [text, remaining].filter(Boolean).join("\n\n");

  const staged = getComposerAttachments(session, draft);
  const attachments = mergeAttachments(
    staged.filter((item) => restored?.attachmentIds.has(item.attachment_id)),
    ...messages.map((item) => item.attachments),
  );
  const attachmentsSaved = setComposerAttachments(session, mergeAttachments(attachments, staged), draft);
  // Persist the chips first. If either write fails, the journal can restore the pair on reload.
  if (attachmentsSaved && writeComposerDraft(session, nextDraft, draft)) {
    for (const id of ids) pendingSends.delete(id);
  } else {
    state.composerDrafts.set(key, nextDraft);
    const unsaved = unsavedDraftRestores.get(key) || new Set();
    for (const id of ids) unsaved.add(id);
    unsavedDraftRestores.set(key, unsaved);
  }
  restoredDrafts.add(key);
  if (active) restoreComposerDraft();
  return { text, attachmentIds: new Set(attachments.map((item) => item.attachment_id)) };
}

function trackSubmission(id, session, { handled_as }, { text, attachments }) {
  if (!["steered", "queued"].includes(handled_as)) return false;
  state.submissions.set(id, { session, text, attachments });
  saveSubmissions();
  return true;
}

function isDefiniteRefusal({ status, refused, message }) {
  if (SHUTDOWN_REFUSALS.has(message)
      || status === 401 || status === 408 || status === 429 || status >= 500) return false;
  return (status >= 400 && status < 500) || refused === true;
}

function hasDeferredFor(session) {
  return [...unconfirmedCreations.values()].some(({ deferredIds }) =>
    [...deferredIds].some((id) => pendingSends.get(id)?.session === session));
}

async function recoverCreations() {
  for (const creation of unconfirmedCreations.values()) {
    const first = pendingSends.get(creation.id);
    const { message, fields } = first.createRequest;
    let reply;
    try {
      reply = await change(message, fields);
      if (!reply.session) return;
    } catch (error) {
      if (!isDefiniteRefusal(error)) return;
    }
    const session = reply?.session ?? null;
    const ownsDraft = Boolean(session) && creation === pendingCreation(creation.draftKey);
    const draftIsOpen = state.newSession === creation.draft
      || (state.open === null && Boolean(state.newSession)
        && draftKey(null, state.newSession) === creation.draftKey);
    let movedDraftId;
    let tracked = false;
    if (session) {
      tracked = trackSubmission(fields.id, session, reply, first);
      pendingSends.delete(creation.id);
      if (ownsDraft) {
        const text = draftIsOpen ? $("text").value : readComposerDraft(null, creation.draft);
        const attachments = getComposerAttachments(null, creation.draft);
        if (text || attachments.length) {
          // Keep the draft in the journal too if the destination cannot be saved yet.
          movedDraftId = newId();
          pendingSends.set(movedDraftId, {
            id: movedDraftId, session, draft_key: creation.draftKey,
            text, attachments, dispatched: false,
          });
          creation.deferredIds.add(movedDraftId);
        }
      }
    } else {
      creation.deferredIds.add(creation.id);
    }
    restorePendingDrafts(creation.deferredIds, session);
    unconfirmedCreations.delete(creation.creationId);
    const saved = savePendingSends();
    if (ownsDraft && (saved || !pendingSends.has(movedDraftId))) {
      finishNewComposer(creation.draft, session);
      if (draftIsOpen) {
        try { await hooks.openSession(session, null, { keepTimeline: true }); }
        catch (error) { notify(error.message); }
      } else if (state.open === session) {
        renderComposerAttachments();
      } else if (!state.open && !state.newSession) {
        recoveredNewSession = session;
      }
    }
    await checkUnblockedDeliveries(tracked ? session : null);
  }
}

function scheduleCreationRecovery() {
  if (!unconfirmedCreations.size) return null;
  if (creationRecovery) {
    creationRecoveryRetry = true;
    return creationRecovery;
  }
  creationRecovery = (async () => {
    do {
      creationRecoveryRetry = false;
      await recoverCreations();
    } while (creationRecoveryRetry && unconfirmedCreations.size);
  })().finally(() => { creationRecovery = null; });
  return creationRecovery;
}

export async function checkDeliveries(session) {
  await scheduleCreationRecovery();
  await checkUnblockedDeliveries(session);
}

function checkUnblockedDeliveries(session) {
  const sessions = new Set([...unconfirmedSends].map((id) => pendingSends.get(id).session));
  if (session) sessions.add(session);
  return Promise.all([...sessions].filter((id) => !hasDeferredFor(id)).map(checkSessionDeliveries));
}

async function checkSessionDeliveries(session) {
  const unconfirmed = [...unconfirmedSends].map((id) => [id, pendingSends.get(id)]);
  const ids = [...new Set([...state.submissions, ...unconfirmed]
    .filter(([, message]) => message.session === session).map(([id]) => id))];
  if (!ids.length) return;
  const statuses = new Map();
  try {
    for (let i = 0; i < ids.length; i += 100) {
      const batch = ids.slice(i, i + 100);
      const reply = await look("session/deliveries", { session, ids: batch });
      for (const id of batch) statuses.set(id, reply.deliveries?.[id] || "unknown");
    }
    const withdrawn = [];
    for (const [id, status] of statuses) {
      const needsReceipt = unconfirmedSends.has(id);
      // An empty lookup can race with admission. Only positive evidence
      // changes the journal or returns content to the editable draft.
      if (status === "withdrawn") {
        withdrawn.push(id);
      } else if (["delivered", "done"].includes(status)) {
        state.submissions.delete(id);
        if (unconfirmedSends.delete(id)) pendingSends.delete(id);
      } else if (needsReceipt && ["queued", "steered"].includes(status)) {
        const { text, attachments } = pendingSends.get(id);
        state.submissions.set(id, { session, text, attachments });
        pendingSends.delete(id);
        unconfirmedSends.delete(id);
      }
    }
    restoreWithdrawn(session, withdrawn);
    saveSubmissions();
    savePendingSends();
  } catch {
    // Outstanding messages are checked again on reconnect.
  } finally {
    if (session === state.open && unconfirmed.length) renderComposerAttachments();
  }
}

// Unsent text belongs to this browser and session, never to the server.
export function readComposerDraft(session, draft = null) {
  const key = draftKey(session, draft);
  if (state.composerDrafts.has(key)) return state.composerDrafts.get(key);
  try { return localStorage.getItem(`zero.draft.${key}`) || ""; }
  catch { return ""; }
}

export function writeComposerDraft(session, text, draft = null) {
  const keyName = draftKey(session, draft);
  if (readComposerDraft(session, draft) !== text) edited(keyName);
  state.composerDrafts.set(keyName, text);
  const restoring = unsavedDraftRestores.has(keyName);
  if (restoring && !writeComposerAttachments(keyName, getComposerAttachments(session, draft))) return false;
  try {
    const key = `zero.draft.${keyName}`;
    if (text) localStorage.setItem(key, text);
    else localStorage.removeItem(key);
  } catch { return false; }
  if (restoring) {
    forgetRestoredSends(keyName);
    savePendingSends();
  }
  return true;
}

function forgetRestoredSends(key) {
  for (const id of unsavedDraftRestores.get(key) || []) pendingSends.delete(id);
  unsavedDraftRestores.delete(key);
}

export function saveComposerDraft() {
  const text = $("text").value;
  const saved = writeComposerDraft(state.open, text);
  $("draft-status").textContent = restoredDrafts.has(draftKey(state.open))
    ? "Draft restored" : !text || saved ? "" : "Draft kept in this tab only";
}

export function restoreComposerDraft() {
  $("text").value = readComposerDraft(state.open);
  if (restoredDrafts.has(draftKey(state.open))) $("draft-status").textContent = "Draft restored";
  else saveComposerDraft();
  renderComposerAttachments();
  commandsDismissed = false;
  hideCommands();
  sizeComposer();
  refreshSkillCompletions();
}

export async function rewindMessage(session, seq) {
  const viewing = state.open;
  const revision = draftRevisions.get(session);
  const draft = readComposerDraft(session);
  const staged = getComposerAttachments(session);
  const warning = "Return to before this message? Later conversation is left "
    + "behind. Files and memory stay unchanged."
    + (draft || staged.length ? " This replaces your unsent draft." : "");
  if (!await confirmAction("Rewind and edit", warning)) return false;
  const timeline = $("timeline");
  const target = session === viewing && state.open === viewing
    ? timeline.querySelector(`.entry.you[data-seq="${Number(seq)}"]`) : null;
  const position = timeline.scrollTop;
  if (target) {
    target.classList.add("rewinding");
    target.setAttribute("aria-busy", "true");
    timeline.scrollTop = timeline.scrollHeight;
  }
  try {
    const result = await change("session/rewind", { session, seq });
    if (draftRevisions.get(session) === revision) {
      // Install text and chips in one turn. Metadata can only hydrate chips
      // that are still present when the request returns.
      const files = result.attachments || [];
      writeComposerDraft(session, result.text || "");
      setComposerAttachments(session, files.map(file => typeof file === "string"
        ? { attachment_id: file, name: file } : file));
      if (state.open === session) restoreComposerDraft();
      if (files.length) hydrateComposerAttachments(session, files, { stagedOnly: true });
    } else {
      notify("Rewound. Your newer draft was kept.");
    }
    if (state.open === viewing) {
      await hooks.openSession(session, null, { keepTimeline: Boolean(target), preserveComposer: viewing === session });
      if (state.open === session) $("text").focus();
    }
    return true;
  } catch (error) {
    if (target?.isConnected) {
      target.classList.remove("rewinding");
      target.removeAttribute("aria-busy");
      timeline.scrollTop = position;
    }
    notify(error.message);
    return false;
  }
}

export function watchComposerSize() {
  // Visibility and drawer width can change without a window resize.
  let width;
  new ResizeObserver(([entry]) => {
    if (width === entry.contentRect.width) return;
    width = entry.contentRect.width;
    if (width) sizeComposer();
  }).observe($("composer"));
}

function sizeComposer() {
  const input = $("text");
  if (!input.clientWidth) {
    input.style.height = "";
    return;
  }
  const style = getComputedStyle(input);
  const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
  const limit = parseFloat(style.lineHeight) * 10 + padding;
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, limit)}px`;
  input.style.overflowY = input.scrollHeight > limit ? "auto" : "hidden";
}

export function browserCommands() {
  const descriptions = {
    "/fork": "fork this session into a new one",
    "/project": "show projects or add one with /project add",
    "/system-prompts": "inspect, edit and preview System Prompts",
    "/settings": "new-session defaults, model servers and advanced settings",
    "/help": "browser commands; Enter sends, Shift+Enter adds a line",
  };
  return Object.entries(state.hello?.commands || {})
    .filter(([name]) => name !== "/quit" && name !== "/skill")
    .map(([name, about]) => [name, descriptions[name] || about]);
}

function skillLocation() {
  const session = state.open || undefined;
  const draft = state.newSession;
  if (!session && !draft) return null;
  const workspace = draft?.workspace;
  const key = JSON.stringify([session, workspace ?? rowOf(session)?.workspace]);
  return { key, fields: { session, workspace } };
}

function refreshSkillCompletions() {
  const location = skillLocation();
  if (!location || skillRequests.has(location.key)) return;
  const { key, fields } = location;
  skillRequests.add(key);
  look("skills/list", fields).then(
    ({ skills }) => skillCatalogs.set(key, skills),
    () => skillCatalogs.set(key, []),
  ).finally(() => {
    skillRequests.delete(key);
    if (key === skillLocation()?.key && !commandsDismissed) drawCommands(false);
  });
}

function hideCommands() {
  $("commands").hidden = true;
  $("text").removeAttribute("aria-activedescendant");
}

function highlightCommand(choice) {
  choice.setAttribute("aria-selected", "true");
  $("text").setAttribute("aria-activedescendant", choice.id);
  choice.scrollIntoView({ block: "nearest", inline: "nearest" });
}

export function drawCommands(reset = true) {
  const list = $("commands");
  const text = $("text").value;
  list.replaceChildren();
  if (commandsDismissed || !/^\/(?:[^\s]*|skill [^\s]*)$/.test(text)) {
    hideCommands();
    return;
  }
  const rows = browserCommands();
  for (const skill of skillCatalogs.get(skillLocation()?.key) || []) {
    const direct = "/" + skill.name;
    if (direct !== "/skill" && !skill.collides_with_command) {
      rows.push([direct, skill.description, true]);
    }
    rows.push(["/skill " + skill.name, skill.description, true]);
  }
  const matches = rows.filter(([name]) => name.startsWith(text));
  matches.sort(([left], [right]) => Number(right === text) - Number(left === text));
  state.commandIndex = reset ? 0 : Math.max(0, Math.min(state.commandIndex, matches.length - 1));
  if (!matches.length) return hideCommands();
  list.hidden = false;
  for (const [index, [name, about, skill]] of matches.entries()) {
    const button = el("button");
    button.append(el("strong", null, name), el("span", null, about));
    button.id = "command-" + index;
    button.type = "button";
    button.tabIndex = -1;
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", "false");
    if (skill) button.dataset.skill = name;
    button.addEventListener("click", () => {
      $("text").value = `${name} `;
      saveComposerDraft();
      commandsDismissed = true;
      hideCommands();
      $("text").focus();
    });
    list.append(button);
  }
  highlightCommand(list.children[state.commandIndex]);
}

export async function runCommand(text) {
  const [name] = text.split(/\s+/);
  if (name === "/quit") {
    notify("Close the browser tab to leave. ZERO keeps working.");
    return true;
  }
  const customCommand = registry.getCommand(name);
  if (!customCommand && !browserCommands().some(([command]) => command === name)) {
    return false;
  }
  const entered = $("text").value;
  const value = text.slice(name.length).trim();
  const session = state.open;
  const draft = state.newSession;
  try {
    if (customCommand) {
      const handled = await customCommand({ name, value, session, text });
      if (handled === false) return false;
    } else {
    if (state.newSession && !["/new", "/sessions", "/project", "/settings", "/system-prompts", "/accounts",
      "/orchestration", "/update", "/help", "/rename", "/mode", "/network", "/model", "/cd"].includes(name)) {
      throw new Error("Send the first message to use this session command.");
    }
    switch (name) {
      case "/new": await hooks.openNew(); break;
      case "/sessions": hooks.showSessions(); break;
      case "/project":
        hooks.showSessions();
        if (value === "add" || !state.projects.length) hooks.openAddProjectDialog();
        else $("add-project").focus();
        break;
      case "/system-prompts": await hooks.openSettings("System Prompts"); break;
      case "/settings": await hooks.openSettings(); break;
      case "/accounts": await hooks.openSettings("Connections"); break;
      case "/update": await hooks.openSettings("Updates", null, true); break;
      case "/orchestration": hooks.openOrchestration(); break;
      case "/help": {
        const help = actionDialog("Commands");
        const list = el("dl", "help-commands");
        for (const [command, about] of browserCommands()) {
          list.append(el("dt", null, command), el("dd", null, about));
        }
        help.append(list);
        break;
      }
      case "/mode": case "/network": case "/model": case "/cd": {
        const setting = name === "/cd" ? "workspace" : name.slice(1);
        if (!value) {
          if (setting === "network") {
            await hooks.openSettings("General", "session");
            $("settings-body").querySelector('[data-session-setting="network"]')?.focus();
          } else {
            hooks.openPanel("overview");
            $("details").querySelector(`[data-session-setting="${setting}"]`)?.focus();
          }
          break;
        }
        if (name === "/model") await hooks.ensureModelWindow(value);
        if (draft) {
          if (state.newSession !== draft) return true;
          if (name === "/model") {
            const feedback = await changeDraftModel(draft, value);
            if (state.newSession !== draft) return true;
            state.settingsStatus = feedback;
          } else {
            draft[setting] = value;
          }
          if (setting === "workspace") refreshSkillCompletions();
          hooks.drawDetails({ draftChanged: true });
          break;
        }
        const reply = await change("session/set", { session, [setting]: value });
        updateSessionSettings(session, reply.set);
        if (setting === "workspace") refreshSkillCompletions();
        hooks.drawDetails();
        break;
      }
      case "/rename":
        if (!value) throw new Error("Use /rename followed by a name");
        if (state.newSession) { state.newSession.title = value; hooks.drawHead(); }
        else await change("session/rename", { session, title: value });
        break;
      case "/archive":
        await archiveSession(rowOf(session));
        break;
      case "/delete":
        if (await confirmAction("Move to trash", "Move this session to the trash?")) {
          await change("session/delete", { session });
        }
        break;
      case "/fork": {
        const reply = await change("session/fork", { session, source: "web" });
        if (Array.isArray(reply.attachments) && reply.attachments.length) {
          await hydrateComposerAttachments(reply.session.id, reply.attachments);
        }
        await hooks.openSession(reply.session.id);
        break;
      }
      case "/continue":
        await change("session/continue", { session, source: "web" });
        break;
      case "/copy": {
        const last = lastAssistantText(state.records);
        if (last) await copyText(last);
        break;
      }
      case "/rewind": await historyActions(session); return true;
      default: throw new Error("Unknown command");
    }
    }
    if (readComposerDraft(session) === entered) writeComposerDraft(session, "");
    if (state.open === session && $("text").value === entered) {
      $("text").value = "";
      saveComposerDraft();
      sizeComposer();
      hideCommands();
    }
  } catch (error) {
    notify(error.message);
  }
  return true;
}

export async function historyActions(session) {
  const reply = await look("session/user_messages", { session });
  const dialog = actionDialog("Conversation history");
  dialog.append(el("p", "sub", "Rewind leaves files and memory unchanged."));
  for (const message of reply.messages) {
    const section = el("section");
    section.append(el("p", null, message.text));
    const button = el("button", null, "Rewind and edit");
    button.addEventListener("click", async () => {
      if (await rewindMessage(session, message.seq)) dialog.close();
    });
    section.append(button);
    dialog.append(section);
  }
}

export function pendingNewDraft(projectId = null) {
  for (const queue of sendQueues.values()) {
    if (!queue.session && queue.draft && (queue.draft.project_id ?? null) === projectId) {
      return queue.draft;
    }
  }
  for (const creation of [...unconfirmedCreations.values()].reverse()) {
    if (creation.draft && (creation.draft.project_id ?? null) === projectId) {
      return creation.draft;
    }
  }
  return undefined;
}

export function takeRecoveredNewSession() {
  const session = recoveredNewSession;
  recoveredNewSession = null;
  return session;
}

export function send(event) {
  stopAutoSpeak();
  event?.preventDefault();
  if (committing) return committing;
  const pending = [...inputCommitters].map(finish => finish()).filter(Boolean);
  if (!pending.length) return submitComposer();
  const view = state.openVersion;
  committing = Promise.all(pending).then(results => {
    committing = null;
    if (view === state.openVersion && results.every(Boolean)) return submitComposer();
  }, error => {
    committing = null;
    notify(error.message);
  });
  return committing;
}

function submitComposer() {
  const original = $("text").value;
  let text = original.trim();
  const { open: session, newSession: draft, openVersion: view } = state;
  const staged = getComposerAttachments(session);
  if ((!text && !staged.length) || (!session && !draft)) return;
  restoredDrafts.delete(draftKey(session));
  $("draft-status").textContent = "";

  const [name] = text.split(/\s+/);
  const command = name === "/quit" || registry.getCommand(name)
    || browserCommands().some(([command]) => command === name);
  const row = rowOf(session);
  const submission = {
    id: newId(), session, draft, text, original, attachments: staged,
    attachmentIds: staged.map((item) => item.attachment_id), view,
    queued: queueDuringTurn(row),
    sessionRead: state.sessionRead, settingUpdates: state.settingUpdates,
    runs: state.runsWith,
  };
  if (name === "/init") {
    const extra = text.slice(name.length).trim();
    submission.text = [state.hello.init_request, extra].filter(Boolean).join("\n\n");
  } else if (command) {
    return runCommand(text).then((handled) => {
      if (!handled && state.openVersion === view && $("text").value === original) {
        return queueSend(submission);
      }
    });
  }
  return queueSend(submission);
}

async function sessionOwnsFirstSend(session, firstSendId) {
  if (!session || !firstSendId) return false;
  try {
    const reply = await look("session/deliveries", { session, ids: [firstSendId] });
    const status = reply?.deliveries?.[firstSendId];
    return Boolean(status && status !== "unknown");
  } catch {
    return false;
  }
}

function queueSend(submission) {
  const { session, draft, attachmentIds } = submission;
  const key = draftKey(session, draft);
  let queue = sendQueues.get(key);
  // For unsaved drafts, match unconfirmed creation on the same draft key.
  // For sessions announced in state.sessionMap, positively verify first_send_id
  // via session/deliveries inside sendInOrder before ever deferring.
  const immediateCreation = session
    ? (state.sessionMap.has(session) ? null : pendingCreationForSession(session))
    : pendingCreation(key);
  const deferredCount = immediateCreation
    ? [...immediateCreation.deferredIds].filter((id) => pendingSends.get(id).session === session).length
      + (session ? 0 : 1)
    : 0;
  if ((queue?.pending.length ?? 0) + deferredCount >= PENDING_SENDS_MAX) {
    $("draft-status").textContent = "Send queue full. Draft kept.";
    return queue?.done;
  }
  const activeCreation = session
    ? [...sendQueues.values()].find((q) => !q.session && q.creationSettled
      && !q.knownSessions?.has(session))
    : null;
  const { id, original: text, attachments } = submission;
  const creationId = immediateCreation?.creationId
    ?? (session ? activeCreation?.pending?.[0]?.id : queue?.pending[0]?.id ?? id);
  pendingSends.set(id, {
    id, session, isNew: !session, creationId,
    ...(session ? {} : {
      draft_key: key,
      ...(draft?.project_id ? { project_id: draft.project_id } : {}),
      ...(draft?.workspace ? { workspace: draft.workspace } : {}),
      known_sessions: [...state.sessionMap.keys()],
    }),
    ...(activeCreation ? { waitingForCreation: true } : {}),
    text, attachments, dispatched: false,
  });
  if (!savePendingSends(unsavedDraftRestores.get(key))) {
    pendingSends.delete(id);
    $("draft-status").textContent = "Could not save this send. Draft kept.";
    return;
  }
  forgetRestoredSends(key);
  $("text").value = "";
  writeComposerDraft(session, "", draft);
  state.steerNext = false;
  hideCommands();
  sizeComposer();
  removeComposerAttachments(key, attachmentIds);
  showSending(id, submission.text, attachments);

  if (immediateCreation) {
    immediateCreation.deferredIds.add(id);
    $("draft-status").textContent = "First send awaiting confirmation.";
    scheduleCreationRecovery();
    return;
  }
  if (!queue) {
    queue = { session, draft, draftKey: key, pending: [], restored: null, running: false };
    if (session) {
      queue.waitingForCreation = activeCreation?.creationSettled;
      queue.waitingCreationQueue = activeCreation;
    } else {
      queue.knownSessions = new Set(state.sessionMap.keys());
      queue.creationSettled = new Promise((resolve) => { queue.settleCreation = resolve; });
    }
    sendQueues.set(key, queue);
  }
  queue.restored = null;
  queue.pending.push(submission);
  if (!queue.running) {
    queue.running = true;
    queue.done = sendInOrder(queue);
  }
  return queue.done;
}

async function checkSend(session, submission) {
  const active = () => session ? state.open === session : state.newSession === submission.draft;
  const read = active() ? state.sessionRead : submission.sessionRead;
  const updates = active() ? state.settingUpdates : submission.settingUpdates;
  const [history] = (await read) || [];
  while (updates.size) await Promise.all(updates);
  const runsWith = () => (active() && state.runsWith)
    || history?.runs_with || submission.runs || rowOf(session);
  const runs = runsWith();
  if (!runs) throw new Error("Session settings are still loading.");
  const row = rowOf(session);
  if (row?.ask || ["running", "waiting"].includes(row?.state)) return;

  const { model, thinking_effort: effort } = runs;
  const support = await knownCapabilities(model || row?.model, true, effort && effort !== "default");
  const current = runsWith();
  if (updates.size || current?.model !== model || current?.thinking_effort !== effort) {
    throw new Error("Session settings changed. Your message is in the composer.");
  }
  const problem = effortProblem(support, effort || "default");
  if (problem) {
    if (state.openVersion === submission.view || active()) await hooks.drawDetails();
    throw new Error(problem);
  }
}

async function deliverSend(session, { id, draft, text, attachmentIds, queued }) {
  const { _draftKey, _explicitModel, _explicitEffort, ...cleanDraft } = draft || {};
  // Only an actual selection pins the route. Inherited defaults retain server fallback.
  if (!_explicitModel) delete cleanDraft.model;
  if (!_explicitEffort && !_explicitModel) delete cleanDraft.thinking_effort;
  const fields = session
    ? { id, session, text, source: "web", when_busy: queued ? "queue" : "steer" }
    : { ...cleanDraft, text, source: "web" };
  if (attachmentIds.length) fields.attachments = attachmentIds;
  if (!session) {
    for (const [capability] of UTILITY_CAPABILITIES) {
      if (!fields[capability]) delete fields[capability];
    }
    const content = JSON.stringify(fields);
    const savedFirst = draft ? draftFirstSends.get(draft) : state.firstSend;
    if (savedFirst?.content !== content) {
      const nextFirst = { content, id };
      if (draft) draftFirstSends.set(draft, nextFirst);
      state.firstSend = nextFirst;
    }
    fields.id = (draft ? draftFirstSends.get(draft) : state.firstSend).id;
  }
  const message = session
    ? (attachmentIds.length ? "session/submit_with_attachments" : "session/submit")
    : (attachmentIds.length ? "session/send_with_attachments" : "session/send");
  const pending = pendingSends.get(id);
  const preview = outgoing(id);
  if (preview) preview.dataset.outgoing = fields.id;
  pending.id = fields.id;
  pending.dispatched = true;
  if (session) pending.submitFields = fields;
  else pending.createRequest = { message, fields };
  if (!savePendingSends()) {
    if (preview) preview.dataset.outgoing = id;
    pending.id = id;
    pending.dispatched = false;
    delete pending.createRequest;
    throw new Error("Could not save this send. Draft kept.");
  }
  const reply = await change(message, fields);
  if (!session && !reply.session) throw new Error("ZERO did not return the new session.");
  if (preview?.isConnected) {
    const label = reply.handled_as === "queued" ? "Queued" : "Sent";
    preview.setAttribute("aria-label", label);
    preview.querySelector(".who").textContent = label;
  }
  return reply;
}

function finishNewComposer(draft, session) {
  const newKey = draftKey(null, draft);
  const warnings = composerWarnings.get(newKey);
  if (warnings) {
    composerWarnings.set(session, [...warnings, ...(composerWarnings.get(session) || [])]);
    composerWarnings.delete(newKey);
  }
  writeComposerDraft(null, "", draft);
  setComposerAttachments(null, [], draft);
  if (state.newSession === draft) {
    $("text").value = "";
    $("draft-status").textContent = "";
    sizeComposer();
  }
  createdSessions.set(draft, session);
  if (draft) draftFirstSends.delete(draft);
  state.firstSend = null;
}

function adoptComposer(queue, session) {
  const newKey = draftKey(null, queue.draft);
  const draftIsOpen = state.newSession === queue.draft;
  const sessionIsOpen = state.open === session;
  const text = draftIsOpen ? $("text").value : readComposerDraft(null, queue.draft);
  const current = sessionIsOpen ? $("text").value : readComposerDraft(session);
  writeComposerDraft(session, [text, current].filter(Boolean).join("\n\n"));
  setComposerAttachments(session, mergeAttachments(
    getComposerAttachments(null, queue.draft), getComposerAttachments(session),
  ));
  finishNewComposer(queue.draft, session);
  queue.session = session;
  const previous = sendQueues.get(session);
  const previousWasWaiting = previous?.waitingForCreation === queue.creationSettled;
  for (const item of queue.pending) pendingSends.get(item.id).session = session;
  if (previousWasWaiting) {
    // The list can reveal this session before its first send returns.
    const captureOrder = new Map([...pendingSends.keys()].map((id, index) => [id, index]));
    queue.pending.push(...previous.pending.splice(0));
    queue.pending.sort((a, b) => captureOrder.get(a.id) - captureOrder.get(b.id));
  }
  sendQueues.delete(newKey);
  sendQueues.set(session, queue);
  queue.settleCreation();
  if (sessionIsOpen) restoreComposerDraft();
  return previousWasWaiting ? null : previous?.done;
}

function deferCreationSends(queue, id) {
  const creation = rememberCreation(id, queue.draft, queue.knownSessions);
  for (const waiting of sendQueues.values()) {
    if (waiting !== queue && waiting.waitingForCreation !== queue.creationSettled) continue;
    for (const submission of waiting.pending.splice(0)) {
      if (submission.id === id) continue;
      pendingSends.get(submission.id).creationId = creation.creationId;
      creation.deferredIds.add(submission.id);
    }
  }
  savePendingSends();
  queue.settleCreation();
}

async function sendInOrder(queue) {
  try {
    if (queue.session && state.sessionMap.has(queue.session)) {
      const candidate = pendingCreationForSession(queue.session);
      if (candidate) {
        const owns = await sessionOwnsFirstSend(queue.session, candidate.id);
        if (owns) {
          for (const submission of queue.pending.splice(0)) {
            const entry = pendingSends.get(submission.id);
            if (entry) entry.creationId = candidate.creationId;
            candidate.deferredIds.add(submission.id);
          }
          savePendingSends();
          $("draft-status").textContent = "First send awaiting confirmation.";
          scheduleCreationRecovery();
          return;
        }
        candidate.knownSessions.add(queue.session);
      }
    }
    if (queue.waitingForCreation) {
      const active = queue.waitingCreationQueue;
      let shouldWait = true;
      if (queue.session && active && state.sessionMap.has(queue.session)) {
        const firstId = active.pending?.[0]?.id;
        if (firstId && !(await sessionOwnsFirstSend(queue.session, firstId))) {
          active.knownSessions?.add(queue.session);
          shouldWait = false;
        }
      }
      if (shouldWait) await queue.waitingForCreation;
      queue.waitingForCreation = null;
      queue.waitingCreationQueue = null;
    }
    while (queue.pending.length) {
      const [submission] = queue.pending;
      const { session } = queue;
      let receipt;
      try {
        await checkSend(session, submission);
        receipt = await deliverSend(session, submission);
      } catch (error) {
        const pending = pendingSends.get(submission.id);
        if (session && !pending) {
          queue.pending.shift();
          continue;
        }
        if (session && pending.dispatched && !isDefiniteRefusal(error)) {
          queue.pending.shift();
          unconfirmedSends.add(submission.id);
          await checkSessionDeliveries(session);
          if (unconfirmedSends.has(submission.id)) {
            notify("Waiting for delivery confirmation. Your message is saved in this tab.");
          } else if (restoredDrafts.has(session)) {
            notify(error.message);
          }
          continue;
        }
        if (!session && pending?.dispatched && pending.createRequest && !isDefiniteRefusal(error)) {
          deferCreationSends(queue, submission.id);
          scheduleCreationRecovery();
          notify(error.message);
          return;
        }
        // A failed creation leaves its followers with no session to send to.
        const failed = queue.pending.splice(0, session ? 1 : queue.pending.length);
        queue.restored = restoreMessages(
          session, failed.map(({ id }) => id), queue.restored, queue.draft,
        );
        savePendingSends();
        if (!session) queue.settleCreation();
        notify(error.message);
        continue;
      }
      const draftIsOpen = !session && state.newSession === queue.draft;
      const previous = !session && adoptComposer(queue, receipt.session);
      const pending = pendingSends.get(submission.id);
      const tracked = pending && trackSubmission(pending.id, queue.session, receipt, pending);
      pendingSends.delete(submission.id);
      savePendingSends();
      queue.pending.shift();
      // A stop or delivery may have preceded the acknowledgement.
      if (tracked) checkDeliveries(queue.session);
      if (draftIsOpen) {
        try { await hooks.openSession(receipt.session, null, { keepTimeline: true }); }
        catch (error) { notify(error.message); }
      }
      if (previous) await previous;
    }
  } finally {
    queue.running = false;
    const key = queue.session ? draftKey(queue.session) : (queue.draftKey || draftKey(null, queue.draft));
    if (sendQueues.get(key) === queue) sendQueues.delete(key);
    queue.settleCreation?.();
  }
}
