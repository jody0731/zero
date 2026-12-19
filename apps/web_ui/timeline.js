/* Timeline rendering, block-memoized draft adoption, and clean folds. */

import { actionButton, notify } from "./controls.js";
import { look } from "./api.js";
import { registry } from "./components.js";
import {
  $, GAP_SECONDS, PAGE_RECORDS, RESULT_CHARS, clock, copyText, el, formatBytes,
  modelFailureLines, modelFailureView, rowOf, seconds, state,
} from "./dom.js";
import * as entries from "./entries.js";
import { savedDesign } from "./workschemes.js";
import { createRun } from "./run.js";
import { dotRing, icon } from "./icons.js";
import { bindFold, expanded, setExpanded } from "./layout.js";
import { patchMarkdown } from "./markdown.js";

let hooks = {
  rewindMessage: () => {},
  drawAsk: () => {},
};

let activeAudio = null;
let activeListenButton = null;

function stopActiveAudio() {
  if (activeAudio) {
    try { activeAudio.pause(); } catch { /* ignore */ }
    activeAudio.src = "";
    activeAudio = null;
  }
  if (activeListenButton) {
    activeListenButton.textContent = "Listen";
    activeListenButton.setAttribute("aria-pressed", "false");
    activeListenButton = null;
  }
}

function playAttachmentAudio(attachmentId, session, button = null) {
  stopActiveAudio();
  const params = new URLSearchParams();
  if (session) params.set("session", session);
  const url = `/api/attachments/${encodeURIComponent(attachmentId)}`
    + (params.toString() ? `?${params}` : "");
  const audio = new Audio(url);
  activeAudio = audio;
  activeListenButton = button;
  if (button) {
    button.textContent = "Stop";
    button.setAttribute("aria-pressed", "true");
  }
  const clear = () => {
    if (activeAudio === audio) stopActiveAudio();
  };
  audio.addEventListener("ended", clear);
  audio.addEventListener("error", clear);
  const promise = audio.play();
  if (promise && typeof promise.catch === "function") {
    promise.catch(() => {
      clear();
    });
  }
}

async function toggleListen(turn, button) {
  if (activeListenButton === button && activeAudio) {
    stopActiveAudio();
    return;
  }
  const session = state.open;
  if (!session) return;
  const replyEntryId = turn.lastReplyId || null;
  button.disabled = true;
  button.textContent = "…";
  try {
    const response = await fetch("/api/speech", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session,
        ...(replyEntryId ? { reply_entry_id: replyEntryId } : {}),
      }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || !body.ok || !body.attachment_id) {
      throw new Error(body.error || `HTTP ${response.status}`);
    }
    button.disabled = false;
    playAttachmentAudio(body.attachment_id, session, button);
  } catch (error) {
    button.disabled = false;
    button.textContent = "Listen";
    notify(error.message);
  }
}

export function initTimeline(callbacks) {
  hooks = { ...hooks, ...callbacks };
  $("timeline").addEventListener("scroll", () => {
    if (atEnd()) $("follow").hidden = true;
  });
  $("follow").addEventListener("click", scrollToEnd);
}

export function atEnd() {
  const timeline = $("timeline");
  return timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 2;
}

// Hidden events must not pull a reader back down, or light up Newest.
function followChanges() {
  const timeline = $("timeline");
  const height = timeline.scrollHeight;
  const following = atEnd();
  return () => {
    if (timeline.scrollHeight === height || timeline.hasAttribute("data-finding")) return;
    if (following) scrollToEnd();
    else if (!atEnd()) $("follow").hidden = false;
  };
}

export function scrollToEnd() {
  const timeline = $("timeline");
  timeline.scrollTop = timeline.scrollHeight;
  $("follow").hidden = true;
}

// The outbox is a paint of the composer's in-flight sends. Only the journal
// assigns a sequence number, and its inbox id replaces exactly one preview.
export function showSending(id, text, attachments) {
  const timeline = $("timeline");
  const node = el("div", "entry you sending");
  node.dataset.outgoing = id;
  node.setAttribute("aria-label", "Sending");
  if (text) node.append(el("div", "bubble", text));
  for (const file of attachments) node.append(el("div", "meta", file.name));
  node.append(el("div", "who", "Sending…"));
  timeline.append(node);
  scrollToEnd();
}

export function outgoing(id) {
  let node = $("timeline").lastElementChild;
  while (node?.dataset.outgoing) {
    if (node.dataset.outgoing === id) return node;
    node = node.previousElementSibling;
  }
}

function appendEntry(node) {
  const timeline = $("timeline");
  let point = null;
  let last = timeline.lastElementChild;
  while (last?.dataset.outgoing) {
    point = last;
    last = last.previousElementSibling;
  }
  timeline.insertBefore(node, point);
}

export function earlierButton() {
  const button = el("button", "earlier ghost", `Earlier · ${state.earlier}`);
  button.type = "button";
  button.addEventListener("click", () => loadEarlier().catch(error => notify(error.message)));
  return button;
}

export async function loadEarlier(limit = PAGE_RECORDS, active = () => true) {
  const first = state.records.length ? state.records[0].seq : null;
  if (first === null) return;
  const id = state.open;
  const version = state.openVersion;
  const reply = await look("session/read", { session: id, before: first, limit });
  if (version !== state.openVersion || !active() || state.records[0]?.seq !== first) return;
  // Drawn again whole, the earlier ones first
  const records = reply.records.concat(state.records);
  const draft = state.draft;
  const readingActivity = state.turn && !state.turn.process.hidden;
  state.earlier = reply.earlier_count;
  state.records = [];
  state.calls = new Map();
  state.lastTime = null;
  state.lastSeq = 0;
  state.turn = null;
  const timeline = $("timeline");
  const offset = timeline.scrollHeight - timeline.scrollTop;
  timeline.replaceChildren(...timeline.querySelectorAll("[data-outgoing]"));
  if (state.earlier) timeline.prepend(earlierButton());
  for (const record of records) addRecord(record, false);
  if (draft) drawDraft(draft);
  if (state.turn && readingActivity) state.turn.reveal(true);
  hooks.drawAsk();
  timeline.scrollTop = timeline.scrollHeight - offset;
}

export function addRecord(record, live = true) {
  if (record.seq <= state.lastSeq) return;
  const follow = live ? followChanges() : null;
  state.lastSeq = record.seq;
  state.records.push(record);
  const row = rowOf(state.open);
  if (row?.workscheme) {
    let view = $("timeline").querySelector(".run-view");
    if (!view) {
      view = createRun(row, hooks);
      $("timeline").append(view);
    }
    view.record(record);
    return;
  }
  const kind = entries.entryType(record);
  const inbox = entries.field(record, "inbox");
  if (inbox) outgoing(inbox)?.remove();
  if (kind !== "chat/assistant_reply") clearDraft();
  if (kind === "media/speech_cache") return;
  if (entries.UNDRAWN_TYPES.has(kind) || record.audience === "model") return;
  if (entries.isTurnStart(record)) {
    if (state.turn) finishProgress(state.turn);
    state.turnStarted = record.time;
  }
  if (record.time) {
    const at = new Date(record.time).getTime() / 1000;
    if (!state.turn && state.lastTime !== null
        && at - state.lastTime > GAP_SECONDS) {
      appendEntry(el("div", "divider", `${seconds(at - state.lastTime)} later`));
    }
    state.lastTime = at;
  }
  const node = entryFor(record);
  if (node) {
    const input = entries.isTurnInput(record);
    if (entries.isNotice(record) || entries.isReceipt(record)
        || entries.NOTE_TYPES.has(kind) || (node.classList.contains("divider") && !kind.endsWith("_failed"))) {
      // Between turns the session already exposes the resulting state in Overview.
      const turn = entries.isNotice(record) ? turnFor(record) : state.turn;
      if (turn) {
        turn.hasProcess = true;
        node.dataset.seq = record.seq;
        turn.process.append(node);
      }
    } else if (input && !entries.field(record, "steer")) {
      appendEntry(node);
      turnFor(record);
    } else if (kind === "sessions/answer" || input) {
      turnFor(record).replies.append(node);
    } else {
      appendEntry(node);
    }
  }
  follow?.();
}

function who(name, record, more, speakerKind = null) {
  const line = el("div", "who");
  if (name) {
    const tag = el("b", "speaker-tag", name);
    if (speakerKind) tag.dataset.speakerKind = speakerKind;
    line.append(tag);
  }
  const time = record && record.time ? clock(record.time) : "";
  const rest = [time, more].filter(Boolean).join(" · ");
  if (rest) line.append(document.createTextNode(name ? " · " + rest : rest));
  return line;
}

function entryFor(record) {
  const kind = entries.entryType(record);
  const custom = registry.getEntry(kind);
  if (custom) return custom(record, { el, state, entries, who });
  if (entries.isTurnInput(record)) return userEntry(record);
  if (entries.NOTE_TYPES.has(kind)) {
    return entries.modelFailure(record)
      ? modelFailureEntry(record) : noteEntry(record);
  }
  switch (kind) {
    case "chat/assistant_reply": return assistantEntry(record);
    case "tools/result": return toolEntry(record);
    case "sessions/ask": return askEntry(record);
    case "sessions/answer": return answerEntry(record);
    case "workschemes/ended":
    case "sessions/turn_end": return turnEnd(record);
    case "sessions/retry": return modelFailureEntry(record);
    case "sessions/rewind_note": return el("div", "divider", "Rewound");
    case "sessions/switch_note": return el("div", "divider", switchText(record));
    default: return null;
  }
}

function switchText(record) {
  const to = entries.field(record, "to") || {};
  const parts = Object.keys(to).map((name) => `${name} ${to[name]}`);
  return parts.length ? parts.join(" · ") : "Switched";
}

function renderAttachmentFallback(item) {
  const id = item?.attachment_id || "";
  const path = item?.path || "";
  if (!id && !path) return null;
  const card = el("div", "attachment-card");
  if (id) card.dataset.attachmentId = id;
  else card.dataset.attachmentPath = path;
  const info = el("div", "attachment-card-info");
  info.append(el("span", "attachment-card-name", item.name || "file"));
  if (!id) {
    const mediaType = String(item.media_type || "").split(";")[0].trim().toLowerCase();
    const sizeText = item.size_bytes ? formatBytes(item.size_bytes) : "";
    const meta = [mediaType, sizeText, path].filter(Boolean).join(" · ");
    if (meta) info.append(el("span", "attachment-card-meta", meta));
    card.append(info);
    return card;
  }
  card.append(info);
  const params = new URLSearchParams({ download: "1" });
  if (state.open) params.set("session", state.open);
  const link = el("a", "attachment-download", "Download");
  link.href = `/api/attachments/${encodeURIComponent(id)}?${params}`;
  link.download = item.name || "file";
  card.append(link);
  return card;
}

function renderAttachments(record) {
  const items = entries.attachmentsOf(record);
  if (!items.length) return null;
  const wrap = el("div", "entry-attachments");
  const renderer = registry.getEntry(entries.ATTACHMENT_TYPE);
  for (const item of items) {
    const node = renderer
      ? renderer(item, { el, state, entries, session: state.open })
      : renderAttachmentFallback(item);
    if (node) wrap.append(node);
  }
  return wrap.children.length ? wrap : null;
}

function renderSearchSuggestions(record) {
  const suggestions = entries.searchSuggestions(record);
  if (!suggestions) return null;
  const wrap = el("div", "search-suggestions-wrap");
  if (suggestions.html) {
    const iframe = el("iframe", "search-suggestions");
    iframe.setAttribute("sandbox", "allow-popups allow-popups-to-escape-sandbox");
    iframe.setAttribute("title", "Search suggestions");
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.srcdoc = suggestions.html;
    wrap.append(iframe);
  } else if (suggestions.queries.length) {
    const list = el("div", "search-queries");
    for (const query of suggestions.queries) {
      list.append(el("span", "search-query", query));
    }
    wrap.append(list);
  }
  return wrap.children.length ? wrap : null;
}

export function userEntry(record) {
  const fields = entries.fieldsOf(record);
  const text = entries.messageText(record);
  const attachmentsNode = renderAttachments(record);
  const event = entries.interaction(record);
  const speaker = entries.speakerOf(record);
  const node = el("div", speaker.kind === "user" ? "entry you" : "entry external-speaker");
  node.dataset.seq = record.seq;
  if (entries.isNotice(record)) {
    node.className = "entry notice";
    const name = record.notice_source || "Background notice";
    node.append(who(event?.sender_session ? record.sender_name : name, record, "", "notice"));
    if (text) node.append(el("div", "bubble", text));
    if (attachmentsNode) node.append(attachmentsNode);
    for (const action of registry.toolActions()) {
      const control = action(record, node);
      if (control) node.append(control);
    }
    return node;
  }
  const isCont = entries.isContinue(record);
  const more = event?.action === "queue" ? "queued"
    : fields.steer ? "steer" : (isCont ? "go on" : "");
  const byline = who(speaker.kind === "user" ? "" : speaker.label, record, more, speaker.kind);
  if (entries.entryType(record) === "sessions/answer" && fields.question_text) {
    node.append(el("div", "meta", fields.question_text));
  }
  if (speaker.kind !== "user") node.append(byline);
  if (text || !attachmentsNode) node.append(el("div", "bubble", text || (isCont ? "Continue" : fields.choice)));
  if (speaker.kind === "user") {
    node.setAttribute("aria-label", "You");
    node.dataset.speakerKind = "user";
    if (text) byline.append(copyButton("Copy", () => text));
  }
  if (attachmentsNode) node.append(attachmentsNode);
  updateRewind(byline, record.seq);
  if (speaker.kind === "user") node.append(byline);
  return node;
}

export function updateRewind(byline, seq) {
  const old = byline.querySelector(".rewind");
  if (!state.rewindPoints.has(seq)) {
    old?.remove();
  } else if (!old) {
    const session = state.open;
    const button = el("button", "message-action rewind", "Rewind and edit");
    button.type = "button";
    button.addEventListener("click", () => hooks.rewindMessage(session, seq));
    byline.append(button);
  }
}

function copyButton(label, content) {
  const button = el("button", "message-action", label);
  button.type = "button";
  button.addEventListener("click", async () => {
    try {
      await copyText(content());
      button.textContent = "Copied";
      setTimeout(() => { button.textContent = label; }, 1800);
    } catch (error) { notify(error.message); }
  });
  return button;
}

function turnFor(record) {
  if (state.turn) return state.turn;
  const node = el("article", "entry zero turn");
  const line = who("ZERO", { time: state.turnStarted || record?.time }, "", "zero");
  const progress = el("button", "turn-progress active");
  const summary = el("span", "activity-title", "Activity");
  const metrics = el("span", "activity-metrics");
  const process = el("div", "process");
  const liveStep = el("div", "process-step live-step", "Waiting for a response");
  const seq = record?.seq ?? state.lastSeq + 1;
  process.id = "activity-" + seq;
  process.append(liveStep);
  progress.type = "button";
  progress.setAttribute("aria-controls", process.id);
  progress.append(summary, metrics, dotRing());
  line.append(progress);
  const replies = el("div", "turn-replies");
  const actions = el("div", "turn-actions");
  const texts = [];
  const copy = copyButton("Copy response", () => texts.join("\n\n"));
  copy.hidden = true;
  const listen = el("button", "message-action listen-button", "Listen");
  listen.type = "button";
  listen.hidden = true;
  listen.setAttribute("aria-pressed", "false");
  actions.append(copy, listen);
  node.append(line, process, replies, actions);
  appendEntry(node);
  const turn = {
    node, progress, process, summary, replies, copy, listen, texts, liveStep,
    lastReplyId: null,
    metrics, hasProcess: false, key: `activity:${state.open}:${seq}`,
    reveal(open) {
      process.hidden = !open;
      progress.setAttribute("aria-expanded", String(open));
    },
  };
  turn.reveal(expanded(turn.key, false));
  progress.addEventListener("click", () => {
    delete process.dataset.findReveal;
    turn.reveal(process.hidden);
    setExpanded(turn.key, !process.hidden);
  });
  state.turn = turn;
  hooks.drawAsk();
  listen.addEventListener("click", () => toggleListen(turn, listen));
  return turn;
}

function assistantEntry(record) {
  const fields = entries.fieldsOf(record);
  const reasoning = entries.assistantReasoning(record);
  const calls = entries.toolCalls(record);
  const content = entries.assistantText(record);
  const turn = turnFor(record);
  turn.liveStep.remove();
  finishRetry(turn, fields);
  if (reasoning || calls.length) {
    turn.hasProcess = true;
    const node = el("div", "process-step");
    node.dataset.seq = record.seq;
    turn.process.append(node);
    if (reasoning) {
      node.append(patchMarkdown(el("div", "reasoning"), reasoning));
    }
    for (const call of calls) {
      node.append(workEntry(
        entries.callId(call), entries.callName(call), entries.callArguments(call),
      ));
    }
  }
  const replyFields = fields.reply;
  const text = content || [
    replyFields?.answer, replyFields?.why, replyFields?.next?.user,
    replyFields?.next?.zero,
  ].filter((value) => value?.trim()).join("\n\n");
  const draftNode = $("draft");
  if (text.trim()) {
    let replyNode;
    if (draftNode && draftNode.parentNode === turn.replies) {
      // Adopt #draft in place without reparenting so text selection survives.
      draftNode.removeAttribute("id");
      draftNode.classList.remove("draft");
      draftNode.hidden = false;
      state.draft = null;
      replyNode = draftNode;
    } else {
      clearDraft();
      replyNode = el("div", "public-reply");
      turn.replies.append(replyNode);
    }
    drawPublicReply(replyNode, replyFields, text, record.seq);
    turn.texts.push(text);
    const replyId = entries.entryOf(record).id || null;
    if (replyId) {
      turn.lastReplyId = replyId;
      turn.listen.dataset.replyId = replyId;
    }
    turn.copy.hidden = false;
    turn.listen.hidden = false;
  } else {
    clearDraft();
  }
  const attachmentsNode = renderAttachments(record);
  if (attachmentsNode) turn.replies.append(attachmentsNode);
  showProgress(turn);
  return null;
}

function workEntry(call, name, args) {
  const fold = bindFold(el("details", "call"), `call:${state.open}:${call}`);
  fold.dataset.call = call;
  const line = el("summary");
  line.append(el("strong", null, name || "Tool call"), el("span", "body", "In progress"));
  fold.append(line);
  if (args && args !== "{}") fold.append(el("pre", null, args));
  state.calls.set(call, fold);
  return fold;
}

function toolEntry(record) {
  const fields = entries.fieldsOf(record);
  const call = entries.toolCallId(record);
  let fold = state.calls.get(call);
  if (!fold) {
    // The history window can start between a call and its result.
    fold = workEntry(call, fields.tool, fields.arguments);
    const step = el("div", "process-step");
    step.dataset.seq = record.seq;
    step.append(fold);
    const turn = turnFor(record);
    turn.hasProcess = true;
    turn.liveStep.remove();
    showProgress(turn);
    turn.process.append(step);
  }
  fold.querySelector(".body").textContent = fields.closed === "unknown" ? "Outcome unknown"
    : fields.closed === "not_started" ? "Not run"
    : fields.denied ? "Declined"
    : fields.ran === false || fields.failed || fields.bad_call ? "Failed" : "Finished";
  const result = fields.result || "";
  if (result) {
    const output = result.length > RESULT_CHARS
      ? result.slice(0, RESULT_CHARS) + `\n… +${result.length - RESULT_CHARS}`
      : result;
    fold.append(el("pre", null, output));
  }
  if (fields.saved_path) fold.append(el("div", "saved", fields.saved_path));
  const attachmentsNode = renderAttachments(record);
  if (attachmentsNode) {
    const items = entries.attachmentsOf(record);
    if (entries.isDeliverable(record, items)) {
      attachmentsNode.dataset.tool = fields.tool || "deliverable";
      turnFor(record).replies.append(attachmentsNode);
    } else {
      fold.append(attachmentsNode);
    }
  }
  const run = fields.fields?.run_id;
  if (fields.tool === "run_workscheme" && run) {
    const link = actionButton("Open Python run", () => hooks.openSession(run), "run-link");
    link.prepend(icon("orchestration"));
    turnFor(record).replies.append(link);
  }
  const design = savedDesign(record);
  if (design) turnFor(record).replies.append(design);
  const suggestionsNode = renderSearchSuggestions(record);
  if (suggestionsNode) {
    suggestionsNode.dataset.tool = fields.tool || "web_search";
    turnFor(record).replies.append(suggestionsNode);
  }
  for (const action of registry.toolActions()) {
    const node = action(record, fold);
    if (node) fold.append(node);
  }
  return null;
}

function askEntry(record) {
  const turn = turnFor(record);
  turn.hasProcess = true;
  showProgress(turn, true);
  return null;
}

function answerEntry(record) {
  const fields = entries.fieldsOf(record);
  const turn = turnFor(record);
  showProgress(turn, false);
  if (!entries.isReceipt(record)) return userEntry(record);
  const node = el("div", "receipt");
  const event = entries.interaction(record);
  const action = { approve: "approved", decline: "declined" }[event?.action]
    || (fields.yes === true ? "approved" : fields.yes === false ? "declined" : "answered");
  const target = event?.target?.ask || entries.askId(record);
  const speaker = entries.speakerOf(record);
  node.append(who(speaker.label, record,
    [action, target].filter(Boolean).join(" · "), speaker.kind));
  if (fields.question_text) {
    node.append(el("div", "meta", fields.question_text));
  }
  const words = fields.text || fields.choice || (fields.yes ? "yes" : "no");
  node.append(el("div", "bubble", words));
  return node;
}

function turnEnd(record) {
  const fields = entries.fieldsOf(record);
  for (const child of entries.childrenOf(record)) {
    if (child.type === "tools/result" && child.origin === "tool") {
      toolEntry({ ...record, entry: child });
    }
  }
  const failure = entries.modelFailure(record);
  const failed = ["failed", "quota_exhausted"].includes(fields.outcome) || fields.error;
  const turn = turnFor(record);
  if (failure) {
    turn.hasProcess = true;
    turn.replies.append(modelFailureView(failure, record.seq));
  }
  if (!turn.texts.length && fields.answer) {
    const reply = el("div", "public-reply");
    drawPublicReply(reply, fields.reply, fields.answer, record.seq);
    turn.replies.append(reply);
    turn.texts.push(fields.answer);
    turn.copy.hidden = false;
    turn.listen.hidden = false;
  }
  const error = fields.error || fields.detail;
  if (!failure && error) turn.replies.append(el("div", failed ? "error" : "sub", error));
  finishProgress(turn, {
    seq: record.seq, outcome: failure ? "stopped" : fields.outcome, failed,
    duration: fields.seconds ?? fields.elapsed_seconds,
  });
  return null;
}

// A retry belongs to one model call. Only that call's answer proves recovery.
function retryEntry(turn, record, failure) {
  const { step, retry } = entries.fieldsOf(record);
  const server = failure.server;
  const title = failure.server_title || server;
  const prior = turn.retry;
  if (!prior || prior.step !== step || prior.server !== server || retry !== prior.attempt + 1) {
    finishRetry(turn);
    const details = el("details", "model-retry");
    const label = el("summary");
    details.append(label);
    bindFold(details, `failure:${state.open}:${record.seq}`);
    turn.retry = { step, server, title, details, label };
    turn.replies.append(details);
  }
  const { details, label } = turn.retry;
  turn.retry.attempt = retry;
  label.textContent = `Retrying ${title}…` + (retry > 1 ? ` · ${retry}` : "");
  details.append(el("div", null, modelFailureLines(failure).join("\n")));
}

function finishRetry(turn, answer) {
  if (!turn.retry) return;
  const { step, server, title, attempt, label, details } = turn.retry;
  turn.retry = null;
  const recovered = answer && answer.step === step && answer.retries === attempt
    && (!answer.fallback || answer.fallback.split("/")[0] === server);
  label.textContent = (recovered ? "Recovered · " : "") + title
    + ` · ${attempt} ${attempt === 1 ? "retry" : "retries"}`;
  turn.process.append(details);
}

function modelFailureEntry(record) {
  const failure = entries.modelFailure(record);
  if (failure) {
    const turn = turnFor(record);
    turn.hasProcess = true;
    if (failure.next_action === "retry") {
      retryEntry(turn, record, failure);
    } else {
      finishRetry(turn);
      turn.replies.append(modelFailureView(failure, record.seq));
    }
  }
  return null;
}

function activityMetrics(turn, duration) {
  const count = state.calls.size;
  const elapsed = duration == null ? "" : duration < .1 ? "< 0.1 s" : seconds(duration);
  const text = [count ? count + (count === 1 ? " call" : " calls") : "", elapsed].filter(Boolean).join(" · ");
  if (turn.metrics.textContent !== text) turn.metrics.textContent = text;
}

export function showProgress(turn, waiting = turn.progress.classList.contains("waiting")) {
  turn.progress.classList.toggle("waiting", waiting);
  const label = waiting ? "Waiting for you" : "Activity";
  if (turn.summary.textContent !== label) turn.summary.textContent = label;
  activityMetrics(turn);
}

export function finishProgress(turn, { outcome, seq, duration, failed } = {}) {
  turn.liveStep.remove();
  finishRetry(turn);
  turn.progress.querySelector(".dot-ring")?.remove();
  for (const fold of state.calls.values()) {
    const status = fold.querySelector(".body");
    if (status.textContent === "In progress") status.textContent = "No result recorded";
  }
  const normal = !outcome || ["answered", "completed", "done"].includes(outcome);
  if (normal && !turn.hasProcess && !failed) {
    turn.progress.remove();
    turn.process.remove();
  } else {
    // End sequence is stable even when a page starts partway through a turn.
    if (seq) {
      turn.key = `activity:${state.open}:end:${seq}`;
      turn.reveal(expanded(turn.key, !turn.process.hidden));
    }
    turn.progress.classList.remove("active", "waiting");
    if (failed) turn.progress.classList.add("failed");
    turn.summary.textContent = normal ? "Activity" : outcome.replaceAll("_", " ");
    activityMetrics(turn, duration);
    if (!turn.process.firstElementChild) {
      turn.progress.disabled = true;
      turn.progress.removeAttribute("aria-controls");
      turn.progress.removeAttribute("aria-expanded");
      turn.process.remove();
    }
  }
  state.turn = null;
  state.calls.clear();
  hooks.drawAsk();
}

function noteEntry(record) {
  const fields = entries.fieldsOf(record);
  const kind = fields.kind || "note";
  const name = kind.startsWith("job") ? "Job"
    : kind.startsWith("subagent") ? "Subagent" : "ZERO";
  const node = el("div", "entry");
  node.append(who(name, record, kind.replace(/_/g, " ")));
  node.append(el("div", "notice", fields.text || ""));
  return node;
}

function characterCount(text) {
  // The server counts Unicode characters. String.length counts UTF-16 units.
  let count = 0;
  for (const character of text) count += 1;
  return count;
}

export function applyDraftDelta({ step, offset, delta, reasoning, reasoning_delta: summary, calls }) {
  const current = state.draft;
  const length = current?.textLength ?? 0;
  if (!Number.isInteger(step) || (current && current.step !== step)
      || offset !== length || typeof delta !== "string") return;
  if (summary && (current?.reasoning ?? 0) + characterCount(summary) !== reasoning) return;
  drawDraft({
    ...current, step, text: (current?.text ?? "") + delta, reasoning, calls,
    reasoning_text: (current?.reasoning_text ?? "") + (summary ?? ""),
  }, length + characterCount(delta));
}

export function drawDraft(draft, textLength = characterCount(draft.text ?? "")) {
  state.draft = { ...draft, textLength };
  const text = draft.reply && !draft.reply.answer?.trim() ? "" : draft.text;
  let node = $("draft");
  const follow = text || node || !state.turn?.process.hidden ? followChanges() : null;
  const turn = turnFor({});
  if (draft.reasoning_text) {
    if (!turn.liveSummary) {
      turn.liveStep.replaceChildren();
      turn.liveStep.classList.add("reasoning");
    }
    if (turn.liveSummary !== draft.reasoning_text) {
      patchMarkdown(turn.liveStep, draft.reasoning_text);
      turn.liveSummary = draft.reasoning_text;
    }
  } else {
    const step = draft.calls?.length ? "Preparing a tool call"
      : text ? "Writing the response" : "Waiting for a response";
    if (turn.liveSummary || turn.liveStep.textContent !== step) {
      turn.liveSummary = "";
      turn.liveStep.classList.remove("reasoning");
      turn.liveStep.textContent = step;
    }
  }
  if (!turn.liveStep.parentNode) turn.process.append(turn.liveStep);
  if (text) {
    if (!node) {
      node = el("div", "public-reply draft");
      node.id = "draft";
      turn.replies.append(node);
    }
    drawPublicReply(node, draft.reply, text, state.lastSeq + 1);
  } else {
    node?.remove();
  }
  follow?.();
}

function drawPublicReply(node, reply, fallback, seq) {
  // A saved reply from an older release can have only Why or Next. Its
  // plain projection remains readable. In a draft, wait for Answer.
  if (!reply?.answer?.trim()) reply = null;
  const answer = reply ? reply.answer : fallback;
  const parts = [
    ["answer", [answer]], ["why", [reply?.why]],
    ["next", [reply?.next?.user, reply?.next?.zero]],
  ];
  for (const [name, fields] of parts) {
    const values = fields.filter((value) => value?.trim());
    let section = node.querySelector(`[data-section="${name}"]`);
    if (!values.length) {
      section?.remove();
      continue;
    }
    if (!section) {
      section = el("div");
      section.dataset.section = name;
      const body = el("div");
      if (name !== "answer") {
        const label = name === "why" ? "Why" : "Next";
        const key = `zero.reply.${state.open}.${seq}.${name}`;
        body.id = key;
        const button = el("button", "reply-label", label);
        button.type = "button";
        button.setAttribute("aria-controls", key);
        body.hidden = !expanded(key);
        button.setAttribute("aria-expanded", String(!body.hidden));
        button.addEventListener("click", () => {
          delete body.dataset.findReveal;
          body.hidden = !body.hidden;
          button.setAttribute("aria-expanded", String(!body.hidden));
          setExpanded(key, !body.hidden);
        });
        section.append(button);
      }
      section.append(body);
    }
    if (section.parentNode !== node) {
      const later = name === "answer" ? node.firstElementChild
        : name === "why" ? node.querySelector('[data-section="next"]') : null;
      node.insertBefore(section, later);
    }
    const body = section.lastElementChild;
    values.forEach((value, index) => {
      let wrap = body.children[index];
      if (!wrap || !wrap.classList.contains("reply")) {
        wrap = el("div", "reply");
        if (body.children[index]) body.children[index].replaceWith(wrap);
        else body.append(wrap);
      }
      if (wrap.sourceText === value) return;
      patchMarkdown(wrap, value);
      wrap.sourceText = value;
    });
    while (body.children.length > values.length) body.lastElementChild.remove();
  }
}

export function clearDraft() {
  state.draft = null;
  const old = $("draft");
  if (old) old.remove();
}

export function lastAssistantText(records) {
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const record = records[i];
    if (entries.entryType(record) === "chat/assistant_reply") {
      const text = entries.assistantText(record);
      if (text) return text;
    }
  }
  return "";
}
