/* ZERO's web UI entrypoint: SSE stream, session lifecycle, layout, and startup.
 *
 * Every request is one protocol message, whole (POST /api/request); one
 * stream (GET /api/events) brings the session list (opening snapshot +
 * incremental upsert/remove diffs) and the open session's timeline Entry
 * events after the last seq the page holds. Every node is built with
 * textContent: nothing a session holds is ever read as HTML.
 */

import { initSpeech, leaveSpeechSession, speechEvent, stopAutoSpeak } from "./auto_speak.js";
import { initChoices, suggest } from "./choices.js";
import { actionButton, actionForm, confirmAction, inputField, notify, renameInPlace } from "./controls.js";
import {
  change, changeDraftModel, clearModelFeatures, inheritedEffortReset, look, modelUtilities, pairBrowser,
  recoverDoor, setWakeHandler, uploadAttachment,
} from "./api.js";
import { drawAsk } from "./ask.js";
import { createHost, loadComponents, registry } from "./components.js";
import { decorate, icon } from "./icons.js";
import * as layout from "./layout.js";
import { cssScale, initScale } from "./scale.js";
import { closeFind, initFind } from "./find.js";
import { terminalPane } from "./terminal.js";
import { PanelHost } from "./panels.js";
import {
  checkDeliveries, deliveryRecorded, historyActions, initComposer, mountComposerPlugins,
  pendingNewDraft, restoreComposerDraft, restoreWithdrawn, rewindMessage, saveComposerDraft,
  stopSession, takeRecoveredDraft, takeRecoveredNewSession, watchComposerSize,
} from "./composer.js";
import {
  acceptModelDirectory, drawDetails, editModelWindow, ensureModelWindow,
  initDetails, nextModelVersion, registerOverview,
} from "./details.js";
import {
  $, PAGE_RECORDS, UTILITY_CAPABILITIES, WIDTHS, actionDialog,
  applyTheme, syncTray, el, diffBlock, failureDetails, formatBytes, modelFailureView, newDraftKey,
  launchOrder, rowOf, segments, sessionTitle, showPanel, state, stateWord, tokens,
} from "./dom.js";
import * as entries from "./entries.js";
import {
  applyListEvent, drawSessions, initSessions, openAddProjectDialog,
  archiveBranch, refreshProjects, setProjects,
} from "./sessions.js";
import { acceptSettings, chooseDefault, initSettings, openSettings } from "./settings.js";
import {
  addRecord, applyDraftDelta, clearDraft, drawDraft, earlierButton, finishProgress,
  initTimeline, scrollToEnd, showProgress, updateRewind,
} from "./timeline.js";
import { initUpdates } from "./updates.js";
import { initWorkschemes, openWorkschemes } from "./workschemes.js";

const panels = new PanelHost(registry, resume);

let checkoutRead = 0;

function acceptCheckout(reply, through) {
  state.git = reply.git_state || null;
  state.gitError = reply.git_state_error || "";
  state.gitThrough = through;
  state.worktree = reply.worktree || null;
}

function acceptSession(reply, through = state.lastSeq, read = checkoutRead) {
  state.runsWith = reply.runs_with || state.newSession;
  state.context = reply.context || null;
  state.usage = reply.session_usage || null;
  if (read === checkoutRead) acceptCheckout(reply, through);
  state.effectivePins = reply.effective_pins || null;
}

async function refreshCheckout() {
  if (!state.open) return;
  const version = state.openVersion;
  const read = ++checkoutRead;
  const through = state.lastSeq;
  const reply = await look("session/read", { session: state.open, limit: 0 });
  if (version !== state.openVersion || read !== checkoutRead) return;
  acceptCheckout(reply, through);
  drawDetails();
}

let disconnectTimer;
let reconnectTimer;
let retryMillis = 250;

function connectionRestored() {
  clearTimeout(disconnectTimer);
  disconnectTimer = null;
  retryMillis = 250;
  $("server-state").textContent = "";
  delete $("server-state").dataset.waking;
}

function connect(after = state.lastSeq) {
  clearTimeout(reconnectTimer);
  if (state.events) state.events.close();
  const query = state.open
    ? `?session=${encodeURIComponent(state.open)}&after=${after}`
    : "";
  const events = new EventSource(`/api/events${query}`);
  state.events = events;
  events.addEventListener("list", (event) => {
    if (state.events !== events) return;
    state.listWatchGen += 1;
    const data = JSON.parse(event.data);
    if (applyListEvent(data, { source: "sse" })) {
      drawSessions();
      drawHead();
      drawAsk();
      drawDetails();
      // What arrives while the page is looked at is seen
      if (!document.hidden) markSeen();
    }
  });
  events.addEventListener("session", (event) => {
    if (state.events === events) sessionEvent(JSON.parse(event.data));
  });
  events.addEventListener("asleep", () => {
    if (state.events !== events) return;
    state.asleep = true;
    syncTray();
    panels.refresh();
    connectionRestored();
  });
  events.onerror = () => {
    if (state.events !== events) return;
    leaveSpeechSession();
    // Own the retry so a terminal EventSource error (including 401) is
    // recoverable. Reopen at the last applied sequence, never at page load.
    events.close();
    syncTray();
    disconnectTimer ??= setTimeout(() => {
      delete $("server-state").dataset.waking;
      $("server-state").textContent = "Connection lost · Reconnecting…";
    }, 1500);
    reconnectTimer = setTimeout(async () => {
      if (state.events !== events) return;
      // During a handoff the coordinator can still own the port. A
      // failed attempt returns to the same bounded retry schedule.
      await recoverDoor().catch(() => {});
      if (state.events === events) connect();
    }, retryMillis);
    retryMillis = Math.min(5000, retryMillis * 2);
  };
  const ready = () => {
    if (state.events !== events) return;
    checkDeliveries(state.open);
    state.asleep = false;
    syncTray();
    panels.refresh();
    connectionRestored();
  };
  events.addEventListener("awake", ready);
  events.onopen = ready;
}

let opening = false;
function needsConnection() {
  return state.asleep || !state.events || state.events.readyState === EventSource.CLOSED;
}

function wake() {
  // Opening owns the cursor until its initial history has painted. A late
  // mark_seen on the previous session can finish while this read is pending.
  // A sleeping but connected stream is signalled by the door. Replacing
  // it would race its history replay and drop the first live events.
  if (!opening && (!state.events || state.events.readyState === EventSource.CLOSED)) connect();
}

function sessionEvent(event) {
  if (event.auto_speak) return speechEvent(event.auto_speak);
  // A session deleted, or one the server doesn't have
  if (event.bye === "deleted" || event.bye === "refused") {
    closeSession();
    return;
  }
  if (event.withdrawn) {
    restoreWithdrawn(state.open, event.withdrawn.map((item) => item.id));
    return;
  }
  if (event.record) {
    if (entries.entryType(event.record) === "sessions/rewind_note" && event.record.seq > state.lastSeq) {
      // Any tab can change the active branch. Retire its cursor and any
      // outstanding history reads without touching this tab's draft.
      openSession(state.open, null, { keepTimeline: true, preserveComposer: true });
      return;
    }
    const inbox = entries.field(event.record, "inbox");
    if (inbox) deliveryRecorded(inbox);
    if (event.record.seq <= state.lastSeq) return;
    if (entries.isTurnStart(event.record)) stopAutoSpeak();
    addRecord(event.record);
    if (entries.entryType(event.record) === "workschemes/ended") drawSessions();
    panels.refresh(event.record);
    return;
  }
  if (event.draft) {
    drawDraft(event.draft);
    return;
  }
  if (event.draft_delta) {
    applyDraftDelta(event.draft_delta);
    return;
  }
  if (event.context !== undefined) {
    state.context = event.context;
    drawDetails();
    return;
  }
  if (event.settled) {
    clearDraft();
    if (state.turn) {
      if (event.settled.ask) showProgress(state.turn, true);
      else finishProgress(state.turn);
    }
    markSeen();
    const session = state.open;
    const version = state.openVersion;
    const through = state.lastSeq;
    const read = ++checkoutRead;
    look("session/read", { session, limit: 0, include_usage: true }).then((reply) => {
      if (state.openVersion !== version) return;
      acceptSession(reply, through, read);
      drawDetails();
    }).catch(() => {});
    if (rowOf(session)?.workscheme) return;
    look("session/user_messages", { session }).then((reply) => {
      if (state.openVersion !== version) return;
      state.rewindPoints = new Set(reply.messages.map((item) => item.seq));
      for (const node of $("timeline").querySelectorAll(".entry.you[data-seq], .entry.external-speaker")) {
        updateRewind(node.querySelector(".who"), Number(node.dataset.seq));
      }
    }).catch(() => {});
  }
}

async function rewindPoints(session) {
  // A tool result can link to a run before the list stream announces it.
  // Resolve its kind before requesting chat history or painting the log.
  if (!rowOf(session)) await refreshSessions();
  if (rowOf(session)?.workscheme) return { messages: [] };
  return look("session/user_messages", { session });
}

async function openSession(id, draft = null, { feedback = "", keepTimeline = false, preserveComposer = false } = {}) {
  closeFind();
  const creating = keepTimeline && state.newSession?.auto_speak === "on";
  leaveSpeechSession();
  const version = (state.openVersion || 0) + 1;
  state.openVersion = version;
  opening = Boolean(id);
  if (state.events) state.events.close();
  state.events = null;
  if (!preserveComposer && (state.open || state.newSession)) saveComposerDraft();
  document.querySelector(".titles .name-editor")?.remove();
  state.open = id;
  state.newSession = draft;
  acceptSession({});
  state.steerNext = false;
  state.rewindPoints = new Set();
  if (!preserveComposer) restoreComposerDraft();
  history.replaceState(null, "", id ? `#session=${encodeURIComponent(id)}`
    : "#view=new");
  state.turn = null;
  state.settingUpdates = new Set();
  state.sessionRead = null;
  state.settingsStatus = feedback;
  state.turnStarted = null;
  state.records = [];
  state.calls = new Map();
  state.lastSeq = 0;
  state.lastTime = null;
  state.draft = null;
  state.seenSent = 0;
  showPanel("session");
  drawSessions();
  drawHead();
  const timeline = $("timeline");
  if (draft) {
    timeline.replaceChildren();
    drawDetails();
    drawAsk();
    connect();
    window.dispatchEvent(new CustomEvent("zero:session-changed"));
    $("text").focus();
    return;
  }
  drawDetails();
  drawAsk();
  if (!keepTimeline) timeline.replaceChildren(el("div", "loading", "…"));
  $("stop").hidden = true;
  state.sessionRead = Promise.all([
    look("session/read", { session: id, limit: PAGE_RECORDS, include_usage: true }),
    rewindPoints(id),
  ]);
  try {
    const [reply, points] = await state.sessionRead;
    if (state.open !== id || state.openVersion !== version) return;
    if (reply.workscheme && !rowOf(id)?.workscheme) throw new Error("Run details unavailable. Reopen the run to retry.");
    state.rewindPoints = new Set(points.messages.map((item) => item.seq));
    state.earlier = reply.earlier_count;
    acceptSession(reply);
    timeline.replaceChildren(...timeline.querySelectorAll("[data-outgoing]"));
    if (state.earlier) timeline.prepend(earlierButton());
    for (const record of reply.records) addRecord(record, false);
    if (rowOf(id)?.workscheme) {
      drawSessions();
      timeline.scrollTop = 0;
      $("follow").hidden = true;
    } else scrollToEnd();
  } catch (error) {
    if (state.openVersion !== version) return;
    timeline.replaceChildren(el("div", "loading", error.message));
  }
  opening = false;
  panels.beginSession();
  drawDetails();
  drawAsk();
  // Include the opening burst if the first reply beat the handoff.
  connect(creating ? 0 : state.lastSeq);
  markSeen();
  window.dispatchEvent(new CustomEvent("zero:session-changed"));
}

function closeSession() {
  leaveSpeechSession();
  closeFind();
  opening = false;
  state.openVersion = (state.openVersion || 0) + 1;
  if (state.open || state.newSession) saveComposerDraft();
  state.open = null;
  state.newSession = null;
  state.records = [];
  acceptSession({});
  state.settingUpdates = new Set();
  state.sessionRead = null;
  document.querySelector(".titles .name-editor")?.remove();
  state.turn = null;
  restoreComposerDraft();
  drawHead();
  $("timeline").replaceChildren();
  showPanel("sessions");
  drawAsk();
  drawDetails();
  connect();
}

function drawHead() {
  const row = state.newSession || rowOf(state.open);
  $("session-title").textContent = row?.workscheme ? sessionTitle(row) : row?.title || row?.id || state.open || "";
  $("session-title").disabled = !row;
  $("find-open").hidden = !state.open;
  $("start-actions").hidden = !state.newSession || Boolean(state.sessions.length);
  const welcome = $("welcome");
  if (welcome && (!state.newSession || state.newSession.model)) welcome.remove();
  $("start-draft").hidden = Boolean(row || state.open);
  $("start-guide").hidden = !$("start-draft").hidden;
  if (row?.workscheme) $("timeline").querySelector(".run-view")?.refresh(row);
  const status = $("session-status");
  const current = row && !state.newSession ? stateWord(row) : "";
  status.dataset.state = current;
  status.textContent = current === "news" ? "Updated" : current;
}

async function markSeen() {
  const row = rowOf(state.open);
  if (!row || !state.lastSeq || state.lastSeq <= state.seenSent) return;
  if (!row.unseen) return;
  state.seenSent = state.lastSeq;
  try {
    await change("session/mark_seen", { session: state.open, seq: state.lastSeq });
  } catch {
    state.seenSent = 0;
  }
}

async function refreshSessions() {
  const genBefore = state.listWatchGen;
  try {
    const listed = await look("session/list", { archived: null });
    // Drop HTTP snapshots overtaken by any SSE list event while in flight.
    if (state.listWatchGen !== genBefore) return;
    if (applyListEvent(listed, { source: "http" })) {
      drawSessions();
      drawHead();
      drawAsk();
      drawDetails();
    }
  } catch {
    // Keep cached sessions when list refresh fails.
  }
}

function jumpToWaiting(event) {
  if (event.key !== "ArrowDown" || !event.altKey || event.shiftKey || event.ctrlKey || event.metaKey
      || event.defaultPrevented || event.isComposing || document.querySelector("dialog[open], :popover-open")
      || event.target.closest(".native-terminal, .file-editor, [contenteditable=true], .name-editor, select")) return;
  event.preventDefault();
  // Like the TUI, choose the oldest open question first and then unread replies.
  // This order is for navigation only. It never changes the rail.
  const other = state.sessions.filter(row => !row.archived && row.id !== state.open);
  const target = other.filter(row => row.ask).sort((a, b) => a.ask.created_at - b.ask.created_at)[0]
    || other.filter(row => row.unseen).sort((a, b) => a.updated_at - b.updated_at)[0];
  if (!target) return notify("Nothing else needs you.");
  if (state.archived || $("session-filter").value) showArchive(false);
  openSession(target.id);
}

function showArchive(archived) {
  $("session-filter").value = "";
  state.archived = archived;
  $("rail-heading").textContent = archived ? "Archive" : "Projects & sessions";
  const button = $("archived");
  button.textContent = archived ? "Active sessions" : "Archived";
  button.setAttribute("aria-label", button.textContent);
  decorate(button, "history");
  drawSessions();
}

async function openNew(options = {}) {
  const project = options?.project || null;
  const recoveredDraft = options?.recoveredDraft
    || (project ? takeRecoveredDraft(project.project_id) : null);
  const defaults = Object.fromEntries(state.settings.map((s) => [s.name, s.value]));
  const { workspace, mode, network, model, thinking_effort } = state.launch;
  const version = state.openVersion;
  const explicitEffort = Boolean(thinking_effort);
  const effort = thinking_effort || defaults.thinking_effort || undefined;
  const effectiveModel = model || defaults.model || state.hello?.model;
  const feedback = explicitEffort ? "" : await inheritedEffortReset(effectiveModel, effort);
  if (state.openVersion !== version) return;
  if (project) layout.setExpanded("project:" + project.project_id, true);
  if (state.archived || $("session-filter").value) showArchive(false);
  const pending = pendingNewDraft(project?.project_id ?? recoveredDraft?.project_id ?? null);
  if (pending && !project && !recoveredDraft && (!options.folder || pending.workspace === options.folder)) {
    if (state.newSession !== pending) return openSession(null, pending);
    showPanel("session");
    panels.refresh();
    $("text").focus();
    return;
  }
  state.firstSend = null;
  const utilities = Object.fromEntries(UTILITY_CAPABILITIES.map(([name]) => [
    name, state.launch[name] || defaults[name] || "auto",
  ]));
  const effectiveProjectId = project?.project_id ?? recoveredDraft?.project_id ?? null;
  const draft = {
    _draftKey: recoveredDraft?._draftKey || (project ? newDraftKey() :
      options.folder ? "folder:" + options.folder : "__new__"),
    _explicitModel: Boolean(model),
    _explicitEffort: explicitEffort,
    title: "New session",
    workspace: project?.root || recoveredDraft?.workspace || workspace || state.hello?.default_workspace,
    mode: mode || defaults.mode || state.hello?.mode,
    network: network || defaults.network || state.hello?.network || "on",
    model: effectiveModel,
    thinking_effort: feedback ? "default" : effort,
    auto_speak: state.launch.auto_speak || defaults.auto_speak || "off",
    ...utilities,
  };
  if (effectiveProjectId) {
    draft.project_id = effectiveProjectId;
  }
  return openSession(null, draft, { feedback });
}

function setWidth(name, value, save = true) {
  const [, low, high] = WIDTHS[name];
  const width = Math.round(Math.max(low, Math.min(high, value)));
  document.querySelector(`.handle[data-handle="${name}"]`).setAttribute("aria-valuenow", width);
  document.documentElement.style.setProperty(`--${name}`, `${width}px`);
  if (save) layout.remember("width." + name, String(width));
}

let resuming = false;

async function resume(event) {
  // A second launch also validates the cookie of an otherwise healthy tab.
  // The OS can finish restoring a minimized window after the IPC arrives.
  if (!state.hello || resuming) return;
  if (event?.type !== "workbench-summon" && (document.hidden || !needsConnection())) return;
  // Start on the first sign of intent. The composer stays editable throughout.
  resuming = true;
  const status = $("server-state");
  const pending = setTimeout(() => {
    if (state.asleep && !status.textContent) {
      status.dataset.waking = "true";
      status.textContent = "Waking ZERO…";
    }
  }, 200);
  try {
    await look("server/hello");
    if (!document.hidden) wake();
  } catch (error) {
    delete status.dataset.waking;
    status.textContent = error.message;
  } finally {
    clearTimeout(pending);
    if (status.dataset.waking) connectionRestored();
    resuming = false;
  }
}

function showSessions() {
  if (panels.compact) panels.collapse();
  showPanel("sessions");
  panels.refresh();
  const current = [...$("session-list").querySelectorAll('.row[aria-current=true]')]
    .find(row => !row.closest("[hidden]"));
  (current || $("new-session")).focus();
}

function bindEvents() {
  // The document holds a passive door lease even in a background tab
  // or a hidden tray window. The engine can still sleep independently.
  window.addEventListener("focus", resume);
  window.addEventListener("workbench-show", resume);
  window.addEventListener("workbench-summon", resume);
  document.addEventListener("visibilitychange", resume);
  for (const event of ["pointerdown", "keydown", "wheel"]) {
    document.addEventListener(event, () => {
      if (state.asleep) resume();
    }, { capture: true, passive: true });
  }

  $("session-title").addEventListener("click", () => {
    const draft = state.newSession;
    const id = state.open;
    const button = $("session-title");
    renameInPlace(button.parentElement, button, "Session name", button.textContent, async title => {
      if (draft) draft.title = title;
      else {
        await change("session/rename", { session: id, title });
        const row = rowOf(id);
        if (row) row.title = title;
      }
      drawHead();
      drawSessions();
    });
  });

  $("new-session").addEventListener("click", () => openNew());
  $("add-project")?.addEventListener("click", openAddProjectDialog);
  $("orchestration-open")?.addEventListener("click", () => {
    openWorkschemes().catch((error) => notify(error.message));
  });
  decorate($("back"), "back").addEventListener("click", showSessions);
  for (const [id, name] of [
    ["settings-open", "settings"], ["archived", "history"], ["orchestration-open", "orchestration"],
    ["new-session", "chat"], ["add-project", "new"],
  ]) decorate($(id), name);
  if (window.zeroDesktop) {
    window.zeroDesktop.onContext(async (text) => {
      if (document.querySelector("dialog[open]")) return;
      if (!state.open && !state.newSession) await openNew();
      const input = $("text");
      if (input.disabled || $("composer").hidden) return;
      showPanel("session");
      panels.setMode("drawer");
      input.setRangeText(text, input.selectionStart, input.selectionEnd, "end");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.focus();
    });
    window.zeroDesktop.shortcuts().then((keys) => {
      $("sessions").querySelector(".brand").title = [
        keys.summon && "Show ZERO · Ctrl/⌘ Shift Space",
        keys.context && "Bring clipboard to draft · Ctrl/⌘ Shift Alt/⌥ Space",
      ].filter(Boolean).join("\n");
    });
  }

  for (const handle of document.querySelectorAll(".handle")) {
    const name = handle.dataset.handle;
    const [width, low, high] = WIDTHS[name];
    handle.setAttribute("aria-valuemin", low);
    handle.setAttribute("aria-valuemax", high);
    setWidth(name, layout.width(name) || width, false);
    handle.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const grow = (event.key === "ArrowRight") === (name === "left");
      const next = Number(handle.getAttribute("aria-valuenow")) + (grow ? 16 : -16);
      setWidth(name, event.key === "Home" ? low : event.key === "End" ? high : next);
    });
    handle.addEventListener("dblclick", () => setWidth(name, WIDTHS[name][0]));
    handle.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      handle.setPointerCapture(event.pointerId);
      const move = (moved) => setWidth(
        name,
        (name === "left" ? moved.clientX : window.innerWidth - moved.clientX) / cssScale(),
      );
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("lostpointercapture", up);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("lostpointercapture", up);
    });
  }

  $("start-draft").addEventListener("click", () => openNew());
  $("start-model").addEventListener("click", () => {
    state.accountOwner = "model";
    openSettings("Connections").catch(error => notify(error.message));
  });
  $("start-project").addEventListener("click", openAddProjectDialog);
  decorate($("start-model"), "models");
  decorate($("start-project"), "files");
  $("session-filter").before(icon("search", 16));
  $("session-filter").addEventListener("input", drawSessions);
  $("archived").addEventListener("click", () => showArchive(!state.archived));
  document.addEventListener("keydown", jumpToWaiting);
}

async function start() {
  setWakeHandler(wake);
  initSpeech();
  initScale();
  layout.watchFolds();
  initSessions({
    openSession, openNew, drawHead, historyActions, refreshProjects, refreshSessions,
  });
  initFind();
  initTimeline({ rewindMessage, drawAsk, openSession, stopSession, archiveBranch });
  initWorkschemes({ openSession, refreshSessions, panels });
  initComposer({
    openSession, openNew, showSessions, openAddProjectDialog, openSettings, openWorkschemes, drawDetails, drawHead,
    ensureModelWindow, openPanel: (id) => panels.open(id),
  });
  initDetails({ openNew, openSettings, panels, refreshCheckout });
  initSettings();
  $("settings-dialog").addEventListener("close", drawAsk);
  initChoices();
  bindEvents();
  applyTheme();

  const host = createHost({
    api: { change, look, modelUtilities, uploadAttachment },
    dom: {
      $, el, launchOrder, rowOf, sessionTitle, stateWord, showPanel, state, actionDialog, confirmAction, notify, tokens, icon, decorate, diffBlock,
      canRefresh: () => !panels.hidden && !document.hidden && !state.asleep,
      actionButton, actionForm, failureDetails, formatBytes, inputField, modelFailureView, segments, suggest,
    },
    entries, layout, terminalPane,
    models: {
      acceptModelDirectory, chooseDefault, clearModelFeatures, editModelWindow,
      nextModelVersion,
      async connected(reply, draft) {
        if (reply.default) {
          const setting = state.settings.find(row => row.name === "model");
          if (setting) setting.value = reply.model;
          state.hello.model = reply.model;
        }
        if (draft && draft === state.newSession && !draft._explicitModel && !draft.model) {
          const feedback = await changeDraftModel(draft, reply.model);
          if (feedback) notify(feedback);
          drawDetails({ draftChanged: true });
        }
        if (draft && state.newSession === draft) $("text").focus();
      },
    },
    openSession,
    openNew,
    openSettings,
    refreshCheckout,
    openPanel: (id, options) => panels.open(id, options),
    async inspectSession(id, { steer = false } = {}) {
      panels.setMode("drawer");
      if (state.open !== id) await openSession(id);
      if (state.open !== id) return;
      showPanel("session");
      panels.refresh();
      if (steer) {
        state.steerNext = true;
        drawAsk();
        $("text").focus();
      }
    },
    stopSession, archiveBranch,
    refreshPanels: () => panels.refresh(),
    drawDetails,
    drawAsk,
    drawSessions,
  });
  registerOverview(host);
  const components = await loadComponents(host);
  if (components.failed.length) {
    console.error("Could not load components", components.failed);
    $("server-state").before(el("div", "error",
      "Unavailable: " + components.failed.map((item) => item.name).join(", ")));
  }
  panels.mount();
  mountComposerPlugins();

  showPanel("sessions");
  drawDetails();
  drawAsk();
  let listed;
  try {
    await pairBrowser();
    state.hello = await look("server/hello");
    const [settings, directory, projectsReply] = await Promise.all([
      look("setting/list").catch(() => ({ settings: [] })),
      look("model/server/list").catch(() => ({ servers: [] })),
      look("project/list").catch(() => ({ projects: [] })),
    ]);
    acceptSettings(settings);
    listed = directory;
    if (!state.hello.model && listed.default) state.hello.model = listed.default;
    for (const server of listed.servers) {
      if (server.key_state === "missing") continue;
      const prefix = server.model_prefix ?? `${server.name}/`;
      const known = Object.keys(server.models || {}).map(model => prefix + model);
      const models = server.picker?.saved ?? known;
      state.modelDirectories.set(server.name, { models, picker: server.picker });
    }
    setProjects(projectsReply.projects || []);
  } catch (error) {
    $("server-state").textContent = error.message;
    return;
  }
  checkDeliveries(null);
  await openLaunch(state.launch, true);
  panels.restore();
  if (state.newSession && !state.newSession.model) host.models.welcome?.(listed);
  for (const id of ["new-session", "add-project", "orchestration-open", "archived", "settings-open"]) {
    $(id).disabled = false;
  }
  watchComposerSize();
  initUpdates(openSettings);
  window.zeroDesktop?.onLaunch((launch) => {
    if (launch) openLaunch(launch).catch((error) => notify(error.message));
    else resume();
  });
}

let launchVersion = 0;

async function openLaunch(launch, initial = false) {
  const version = ++launchVersion;
  const selected = launch.session;
  const folder = launch.view === "folder";
  const listed = await look("session/list", { archived: null });
  if (launchVersion !== version) return;
  state.launch = launch;
  if (!initial) panels.setMode("drawer");
  applyListEvent(listed);
  drawSessions();
  let target = selected;
  if (!target && state.launch.view !== "new"
      && state.launch.view !== "sessions") {
    const workspace = state.launch.workspace;
    const rows = listed.sessions.filter((row) => !row.archived
      && (!workspace || (!folder && workspace === state.hello?.default_workspace) || row.workspace === workspace));
    rows.sort((a, b) => b.updated_at - a.updated_at);
    target = rows[0] && rows[0].id;
  }
  if (target) {
    const matches = listed.sessions.filter((row) => row.id.startsWith(target));
    if (matches.length === 1) target = matches[0].id;
    const fields = Object.fromEntries(["model", "mode", "network", "thinking_effort"]
      .filter((name) => state.launch[name])
      .map((name) => [name, state.launch[name]]));
    const updated = Object.keys(fields).length
      ? await change("session/set", { session: target, ...fields }) : null;
    if (launchVersion !== version) return;
    if (updated?.set) {
      const row = rowOf(target);
      if (row) Object.assign(row, updated.set);
    }
    await openSession(target, null, { feedback: updated?.feedback?.join(" ") });
  } else if (initial) {
    connect();
    drawDetails();
  } else if (launch.view === "sessions") {
    closeSession();
    history.replaceState(null, "", "#view=sessions");
  }
  if (folder && !target) {
    const project = state.projects.find(item => item.root === launch.workspace);
    await openNew({ project, folder: launch.workspace });
    return;
  }
  if (!initial) {
    if (!target && launch.view !== "sessions") await openNew();
    return;
  }
  const recovered = takeRecoveredNewSession();
  const recoveredDraft = !selected && state.launch.view !== "sessions"
    ? takeRecoveredDraft() : null;
  if (!state.open && recovered && !selected && state.launch.view !== "sessions") {
    await openSession(recovered);
  } else if (recoveredDraft && !selected) {
    await openNew({ recoveredDraft });
  } else if (!state.open && !target && state.launch.view !== "sessions") {
    await openNew();
  }
}

const startup = start();

// A session link in an already paired tab can change only the fragment.
// Keep the requested target even if startup replaces the address meanwhile.
window.addEventListener("hashchange", async ({ newURL }) => {
  const session = new URLSearchParams(new URL(newURL).hash.slice(1)).get("session");
  await startup;
  if (!session || session === state.open) {
    // Back can supersede a pending lookup without changing the visible session.
    ++launchVersion;
  } else if (state.hello) {
    openLaunch({ session }).catch(error => notify(error.message));
  }
});
