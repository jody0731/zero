/* Shared DOM utilities, formatting helpers, theme state, and shared page state. */

import { bindFold, choice, remember } from "./layout.js";
import { entryType, field } from "./entries.js";
import { dotRing } from "./icons.js";

export const $ = (id) => document.getElementById(id);

export async function copyText(text) {
  if (window.zeroDesktop) return window.zeroDesktop.copyText(text);
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // A paired browser may lack the asynchronous clipboard permission.
    const active = document.activeElement;
    const selection = window.getSelection();
    const ranges = Array.from({ length: selection.rangeCount }, (_, i) => selection.getRangeAt(i));
    const field = el("textarea", "copy-buffer");
    field.value = text;
    (document.querySelector("dialog[open]") || document.body).append(field);
    try {
      field.select();
      if (!document.execCommand?.("copy")) throw new Error("Allow clipboard access and try again.");
    } finally {
      field.remove();
      active?.focus({ preventScroll: true });
      selection.removeAllRanges();
      for (const range of ranges) selection.addRange(range);
    }
  }
}

export const GAP_SECONDS = 10 * 60;
export const PAGE_RECORDS = 150;
export const RESULT_CHARS = 20000;
export const WIDTHS = { left: [264, 200, 460], right: [374, 310, 920] };

export const state = {
  hello: null,
  steerNext: false,
  projects: [],
  projectMap: new Map(),
  sessions: [],
  sessionMap: new Map(),
  listWatchGen: 0,
  mcpPendingLogins: new Map(),
  mcpAuthOps: new Map(),
  open: null,
  newSession: null,
  records: [],
  earlier: 0,
  runsWith: null,
  context: null,
  git: null,
  gitThrough: null,
  worktree: null,
  gitError: "",
  effectivePins: null,
  events: null,
  asleep: false,
  calls: new Map(),
  lastSeq: 0,
  lastTime: null,
  draft: null,
  seenSent: 0,
  turn: null,
  archived: false,
  stoppingJobs: new Set(),
  settings: [],
  commandIndex: 0,
  launch: {},
  settingsDraft: new Map(),
  settingsErrors: new Map(),
  settingsSaving: false,
  settingsView: "General",
  modelLookup: null,
  generalScope: choice("general", ["session", "defaults"]),
  accountOwner: choice("connections", ["model", "mcp", "clients", "all"]),
  modelDirectories: new Map(),
  modelVersions: new Map(),
  accountsPanelVersion: 0,
  accountsSelected: null,
  rewindPoints: new Set(),
  composerDrafts: new Map(),
  submissions: new Map(),
  jobs: new Map(),
  settingUpdates: new Set(),
  settingsStatus: "",
  sessionRead: null,
  features: new Map(),
  utilities: new Map(),
  composerAttachments: new Map(),
  turnStarted: null,
  openVersion: 0,
  firstSend: null,
};

export const UTILITY_CAPABILITIES = [
  ["search_service", "Search"],
  ["stt_service", "Speech to text"],
  ["tts_service", "Text to speech"],
  ["image_service", "Images"],
  ["video_service", "Video"],
];

export function newDraftKey() {
  const unique = globalThis.crypto?.randomUUID?.()
    || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return `draft-${unique}`;
}

export function draftKey(session = state.open, draft = null) {
  if (session) return session;
  const target = draft || state.newSession;
  return target?._draftKey || "__new__";
}

export function segments(label, choices, selected, choose) {
  const bar = el("div", "segments");
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", label);
  for (const [key, text] of choices) {
    const button = el("button", null, text);
    button.type = "button";
    button.setAttribute("aria-pressed", String(key === selected));
    button.addEventListener("click", () => {
      if (selected !== key) choose(key);
    });
    bar.append(button);
  }
  return bar;
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10 * 1024 ? 1 : 0)} KB`;
  if (n < 1024 * 1024 * 1024) {
    return `${(n / (1024 * 1024)).toFixed(n < 10 * 1024 * 1024 ? 1 : 0)} MB`;
  }
  return `${(n / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

try {
  state.submissions = new Map(JSON.parse(
    sessionStorage.getItem("zero.submissions") || "[]",
  ));
} catch {
  // This tab can still track submissions in memory.
}

export function rowOf(id) {
  if (!id) return null;
  return state.sessionMap.get(id) || null;
}

export function queueDuringTurn(row) {
  if (row?.ask || row?.state === "waiting") return true;
  return !state.steerNext && Boolean(state.settings.find(item => item.name === "queue_messages")?.value);
}

export function trackSessionUpdate(updates, pending) {
  updates.add(pending);
  const done = () => updates.delete(pending);
  pending.then(done, done);
  return pending;
}

export function updateSessionSettings(session, settings) {
  const row = rowOf(session);
  if (row) Object.assign(row, settings);
  if (state.open === session) {
    state.runsWith = { ...state.runsWith, ...settings };
  }
}

export function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export function diffBlock(text) {
  const block = el("pre", "diff-block");
  // Group adjacent lines, preserving exact text even for a missing final LF.
  const lines = text.split(/(?<=\n)/, 6001);
  if (lines.length > 6000) {
    block.textContent = text;
    return block;
  }
  let kind;
  let group = [];
  for (const line of lines) {
    const next = line.startsWith("@@") ? "location"
      : line.startsWith("+") ? "addition" : line.startsWith("-") ? "deletion" : "";
    if (next !== kind && group.length) {
      block.append(el("span", kind, group.join("")));
      group = [];
    }
    kind = next;
    group.push(line);
  }
  if (group.length) block.append(el("span", kind, group.join("")));
  return block;
}

export function folderName(path) {
  if (!path || path === "/") return "/";
  const parts = path.replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || path;
}

export function seconds(value) {
  if (value === null || value === undefined) return "";
  const s = Number(value);
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}

export function clock(iso) {
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return "";
  return when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function tokens(count) {
  const n = Number(count) || 0;
  return n >= 1000 ? `${Math.round(n / 1000)}k` : String(n);
}

export function launchOrder(a, b) {
  return a.created_at - b.created_at || a.id.localeCompare(b.id);
}

export function sessionTitle(row) {
  if (row.workscheme && row.title === "Orchestration · " + row.workscheme.name) {
    if (row.workscheme.scope === "inline") return ["Inline run", clock(row.created_at * 1000)].filter(Boolean).join(" · ");
    return row.workscheme.name;
  }
  return row.title || row.workscheme?.name || "(untitled)";
}

export function stateWord(row) {
  // The terminal record can arrive ahead of the next session-list summary.
  if (row.workscheme && row.id === state.open) {
    const last = state.records.at(-1);
    if (entryType(last) === "workschemes/ended") return field(last, "outcome");
  }
  if (row.state === "stopping" || row.workscheme?.status === "stopping") return "stopping";
  if (row.ask || row.state === "waiting") return "waiting";
  if (row.workscheme?.status) return row.workscheme.status;
  if (["failed", "running", "queued"].includes(row.state)) return row.state;
  return row.unseen ? "news" : "idle";
}

export function effortLabel(value, reply) {
  if (value === "default") return "Default";
  if (value === "off" && reply?.thinking_effort?.thinking_toggle) return "Off";
  return value;
}

export function effortValues(reply) {
  const capability = reply?.thinking_effort;
  return [...new Set(["default", ...(capability?.thinking_toggle ? ["off"] : []),
    ...(capability?.values || [])])];
}

export function effortSupport(reply, value) {
  const capability = reply?.thinking_effort;
  if (value === "default") return capability?.default_supported !== false;
  if (effortValues(reply).includes(value)) return true;
  if (capability?.exhaustive || capability?.evidence?.[value] === false) return false;
  return null;
}

export function effortProblem(reply, value, showUnknown = false) {
  if (reply?.tools_error) return reply.tools_error;
  const available = effortSupport(reply, value);
  if (available === false) {
    return `${effortLabel(value, reply)} is unavailable on this route. `
      + "Choose a supported thinking effort.";
  }
  if (available === null && showUnknown) {
    return `${value} is unverified on this route.`;
  }
  return "";
}

export function showPanel(name) {
  const frame = $("frame");
  frame.classList.remove("show-sessions", "show-session", "show-details");
  frame.classList.add(`show-${name}`);
}

export function actionDialog(title) {
  const dialog = el("dialog", "dialog");
  const header = el("header", "dialog-head");
  dialog.setAttribute("aria-label", title);
  const close = el("button", "ghost", "Back");
  close.addEventListener("click", () => dialog.close());
  header.append(el("h2", null, title), close);
  dialog.append(header);
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}

export function failureDetails(lines) {
  const details = el("details", "model-failure-details");
  details.append(el("summary", null, "Details"));
  for (const line of lines) details.append(el("div", null, line));
  return details;
}

export function modelFailureLines(failure) {
  const operations = {
    generate_reply: "Generate reply",
    test_model: "Test model",
    compact_context: "Compact context",
  };
  return [
    operations[failure.operation] || failure.operation,
    failure.http_status == null ? null : `HTTP ${failure.http_status}`,
    failure.provider_code,
    failure.provider_message,
    failure.observation,
    failure.reset_hint,
  ].filter(Boolean);
}

export function modelFailureView(failure, seq) {
  const node = el("div", "model-failure");
  const title = failure.server_title || failure.server;
  node.append(el("strong", null, `Model request failed · ${title}`));
  if (failure.next_action === "fallback") {
    node.append(el("div", "sub", `Using fallback · ${failure.fallback}`));
  }
  const details = failureDetails(modelFailureLines(failure));
  if (seq != null) bindFold(details, `failure:${state.open}:${seq}`);
  node.append(details);
  return node;
}

let themePreference = choice("theme", ["system", "dark", "light"]);
const darkScheme = typeof matchMedia === "function"
  ? matchMedia("(prefers-color-scheme: dark)") : null;

const reducedMotion = typeof matchMedia === "function"
  ? matchMedia("(prefers-reduced-motion: reduce)") : null;
let logoMotion = choice("logoMotion", ["on", "system", "off"]);
let trayActive = false;

export function syncTray() {
  if (!globalThis.window?.zeroDesktop?.activity) return;
  const animate = logoMotion === "on" || (logoMotion === "system" && !reducedMotion?.matches);
  const active = animate && !state.asleep && state.events?.readyState !== 2
    && state.sessions.some(row => stateWord(row) === "running");
  if (active === trayActive) return;
  trayActive = active;
  window.zeroDesktop.activity(active);
}

reducedMotion?.addEventListener("change", syncTray);

export function getLogoMotion() {
  return logoMotion;
}

export function setLogoMotion(value) {
  logoMotion = value;
  remember("logoMotion", value);
  document.documentElement.dataset.logoMotion = value;
  syncTray();
}

export function getThemePreference() {
  return themePreference;
}

export function setThemePreference(value) {
  themePreference = value;
  remember("theme", value);
  applyTheme();
}

export function applyTheme() {
  if (!darkScheme) return;
  const dark = themePreference === "dark"
    || (themePreference === "system" && darkScheme.matches);
  const theme = dark ? "dark" : "light";
  const root = document.documentElement;
  const switching = root.dataset.theme && root.dataset.theme !== theme;
  root.dataset.theme = theme;
  root.dataset.logoMotion = logoMotion;
  if (switching) {
    // Switch text and control backgrounds together. A hover transition
    // between palettes can leave white labels on white buttons.
    for (const effect of document.getAnimations()) {
      if (effect instanceof CSSTransition && effect.transitionProperty.endsWith("color")) effect.finish();
    }
  }
  for (const mark of document.querySelectorAll(".brand, .start-mark")) {
    if (!mark.querySelector(".dot-ring")) mark.append(dotRing(mark.classList.contains("brand")));
  }
  const img = document.querySelector(".brand img");
  if (img) img.src = `/ui/wordmark-${theme}-grid.svg`;
  document.querySelectorAll('link[rel="icon"]').forEach((icon) => {
    icon.removeAttribute("media");
    icon.href = `/ui/favicon-${theme}-still.svg`;
  });
}

darkScheme?.addEventListener("change", applyTheme);
