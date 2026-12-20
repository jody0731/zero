"""Playwright E2E and JS unit tests for Z.E.R.O. 7.19 Browser Web UI parity."""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client.connection import Connection, NotRunning, read_token
from components.mcp_servers import listed as mcp_listed
import components.model.servers as servers
from fake_server import FakeServer
import paths as home_paths

HERE = Path(__file__).parent
WEB_UI = Path(__file__).resolve().parents[3] / "apps" / "web_ui"

LAUNCH_SERVER = """
import sys
sys.path.insert(0, sys.argv[1])
from components.model import servers
from paths import Paths
from server.main import run

catalog = servers.catalog()
catalog["openai"] = {**catalog["openai"], "url": sys.argv[2]}
run(Paths())
"""

def test_719_web_summary_revision_and_speaker_attribution(tmp_path):
    """Monotonic summary_revision rejects stale SSE upserts AND stale HTTP snapshots
    (preserving open asks), and speakerOf attributes actors."""
    script = f"""
import assert from "node:assert/strict";
import {{ state }} from {json.dumps((WEB_UI / "dom.js").as_uri())};
import {{ applyListEvent }} from {json.dumps((WEB_UI / "sessions.js").as_uri())};
import {{ speakerOf }} from {json.dumps((WEB_UI / "entries.js").as_uri())};

// SSE initializes row at revision 6 with an open ask.
assert.equal(applyListEvent({{
  sessions: [
    {{
      id: "s1", title: "Fresh Ask", summary_revision: 6, updated_at: 10,
      state: "waiting", ask: {{ id: "ask-1", command: "ls" }},
    }},
  ],
}}, {{ source: "sse" }}), true);
assert.equal(state.sessionMap.get("s1").title, "Fresh Ask");

// Stale incremental upsert with lower summary_revision is ignored.
assert.equal(applyListEvent({{
  upsert: [
    {{ id: "s1", title: "Stale", summary_revision: 5, updated_at: 20, state: "idle", ask: null }},
  ],
}}), false);
assert.equal(state.sessionMap.get("s1").title, "Fresh Ask");
assert.equal(state.sessionMap.get("s1").ask.id, "ask-1");

// Stale HTTP session/list snapshot arriving after SSE revision 6 cannot roll back revision or drop ask!
applyListEvent({{
  sessions: [
    {{ id: "s1", title: "Lagging HTTP", summary_revision: 5, updated_at: 5, state: "idle", ask: null }},
  ],
}}, {{ source: "http" }});
assert.equal(state.sessionMap.get("s1").summary_revision, 6);
assert.equal(state.sessionMap.get("s1").title, "Fresh Ask");
assert.equal(state.sessionMap.get("s1").ask.id, "ask-1");

// Higher summary_revision updates cleanly.
assert.equal(applyListEvent({{
  upsert: [
    {{ id: "s1", title: "Updated", summary_revision: 7, updated_at: 30, state: "done", ask: null }},
  ],
}}), true);
assert.equal(state.sessionMap.get("s1").title, "Updated");

// Speaker attribution handles user, caller, and agent actors cleanly.
assert.deepEqual(
  speakerOf({{ entry: {{ type: "chat/user_message", fields: {{ actor: {{ kind: "user", id: "user", label: "User" }} }} }} }}),
  {{ kind: "user", label: "User" }},
);
assert.deepEqual(
  speakerOf({{ entry: {{ type: "chat/user_message", fields: {{ actor: {{ kind: "caller", id: "one", label: "O.N.E." }} }} }} }}),
  {{ kind: "caller", label: "O.N.E." }},
);
assert.deepEqual(
  speakerOf({{ entry: {{ type: "chat/user_message", fields: {{ actor: {{ kind: "agent", id: "ws1", label: "demo_flow" }} }} }} }}),
  {{ kind: "agent", label: "demo_flow" }},
);
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=tmp_path,
        env=node_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_719_web_p0_regressions_draft_isolation_child_projects_and_mcp_oauth(tmp_path):
    """JS DOM unit regressions for P0 fixes 2, 4, and 5:
    (a) Project A + Project B concurrent unsaved drafts keep isolated queues & project_ids,
    (b) Child session moved to Project B renders as root in B and keeps the group order when waiting,
    (c) Pending MCP OAuth login_id & callback controls survive Check status redraws."""
    script = f"""
import assert from "node:assert/strict";

// Minimal DOM harness for Node module unit verification.
class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.dataset = {{}};
    this.attrs = new Map();
    this.listeners = new Map();
    this.style = {{ setProperty(key, value) {{ this[key] = value; }} }};
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this._value = "";
    this._text = "";
    this._classes = new Set();
    this.id = "";
    this.title = "";
    this.classList = {{
      add: (...cs) => cs.forEach((c) => this._classes.add(c)),
      remove: (...cs) => cs.forEach((c) => this._classes.delete(c)),
      toggle: (c, f) => {{
        const on = f === undefined ? !this._classes.has(c) : Boolean(f);
        if (on) this._classes.add(c); else this._classes.delete(c);
      }},
      contains: (c) => this._classes.has(c),
    }};
  }}
  get className() {{ return [...this._classes].join(" "); }}
  set className(v) {{ this._classes = new Set(String(v || "").split(/\\s+/).filter(Boolean)); }}
  get textContent() {{
    if (this.children.length) return this.children.map((c) => c.textContent).join("");
    return this._text;
  }}
  set textContent(v) {{ this.children = []; this._text = String(v ?? ""); }}
  get value() {{ return this._value; }}
  set value(v) {{ this._value = String(v ?? ""); }}
  get isConnected() {{ return true; }}
  get firstElementChild() {{ return this.children[0] || null; }}
  get lastElementChild() {{ return this.children[this.children.length - 1] || null; }}
  get previousElementSibling() {{
    return this.parentNode?.children[this.parentNode.children.indexOf(this) - 1] ?? null;
  }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.get(k) ?? null; }}
  removeAttribute(k) {{ this.attrs.delete(k); }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }}
  async dispatch(type, event = {{}}) {{
    event.preventDefault ??= () => {{}};
    for (const fn of this.listeners.get(type) || []) await fn(event);
  }}
  click() {{ return this.dispatch("click"); }}
  focus() {{}}
  select() {{}}
  blur() {{}}
  showPopover() {{}}
  hidePopover() {{}}
  matches() {{ return false; }}
  getBoundingClientRect() {{ return {{ right: 200, bottom: 20 }}; }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (typeof n === "string") continue;
      if (n.parentNode) n.remove();
      n.parentNode = this;
      this.children.push(n);
    }}
  }}
  prepend(node) {{ this.insertBefore(node, this.children[0]); }}
  insertBefore(node, ref) {{
    if (node.parentNode) node.remove();
    node.parentNode = this;
    const idx = ref ? this.children.indexOf(ref) : -1;
    if (idx >= 0) this.children.splice(idx, 0, node);
    else this.children.push(node);
  }}
  replaceChildren(...nodes) {{
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }}
  replaceWith(other) {{
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) {{
      if (other.parentNode) other.remove();
      other.parentNode = this.parentNode;
      this.parentNode.children[i] = other;
      this.parentNode = null;
    }}
  }}
  remove() {{
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) this.parentNode.children.splice(i, 1);
    this.parentNode = null;
  }}
  before(node) {{
    if (!this.parentNode) return;
    this.parentNode.insertBefore(node, this);
  }}
  closest() {{ return null; }}
  createTHead() {{ const t = new FakeNode("thead"); this.append(t); return t; }}
  createTBody() {{ const t = new FakeNode("tbody"); this.append(t); return t; }}
  insertRow() {{ const r = new FakeNode("tr"); this.append(r); return r; }}
  insertCell() {{ const c = new FakeNode("td"); this.append(c); return c; }}
  *walk() {{
    yield this;
    for (const c of this.children) yield* c.walk();
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
  querySelectorAll(sel) {{
    const out = [];
    for (const node of this.walk()) {{
      if (node === this) continue;
      if (sel.startsWith(".") && node.classList.contains(sel.slice(1))) out.push(node);
      else if (sel === "button" && node.tagName === "BUTTON") out.push(node);
      else if (sel.startsWith("[data-mcp-pending-login]") && node.dataset.mcpPendingLogin !== undefined) out.push(node);
      else if (sel.startsWith("[data-mcp-callback-input]") && node.dataset.mcpCallbackInput !== undefined) out.push(node);
    }}
    return out;
  }}
}}

const byId = new Map();
for (const id of [
  "session-list", "settings-dialog", "settings-body", "text", "queue", "commands",
  "composer-attachments", "composer", "composer-controls", "draft-status", "stop",
  "send", "details", "timeline", "follow", "ask", "frame", "session-title",
]) {{
  const node = new FakeNode(id === "text" ? "textarea" : id === "settings-dialog" ? "dialog" : "div");
  node.id = id;
  if (id === "settings-dialog") node.open = true;
  byId.set(id, node);
}}

const store = new Map();
const sessionStore = new Map();
globalThis.localStorage = {{
  getItem: (k) => store.get(k) ?? null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
}};
globalThis.sessionStorage = {{
  getItem: (k) => sessionStore.get(k) ?? null,
  setItem: (k, v) => sessionStore.set(k, String(v)),
  removeItem: (k) => sessionStore.delete(k),
}};
globalThis.window = {{
  innerWidth: 1200,
  innerHeight: 800,
  addEventListener: () => {{}},
  dispatchEvent: () => {{}},
  crypto: {{ randomUUID: () => "uuid-" + Math.random().toString(16).slice(2) }},
}};
globalThis.getComputedStyle = () => ({{ paddingTop: "0", paddingBottom: "0", lineHeight: "20" }});
globalThis.alert = (msg) => {{ throw new Error("Unexpected alert: " + msg); }};
globalThis.document = {{
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_, tag) => new FakeNode(tag),
  createTextNode: (t) => {{ const n = new FakeNode("text"); n.textContent = t; return n; }},
  querySelectorAll: () => [],
  body: new FakeNode("body"),
}};

// Mock fetch for both composer send isolation & Accounts MCP OAuth test.
const sentRequests = [];
let releaseA;
const holdA = new Promise((resolve) => {{ releaseA = resolve; }});
let mcpStatusCalls = 0;
let releaseStaleStatus;
const holdStaleStatus = new Promise((resolve) => {{ releaseStaleStatus = resolve; }});
let blockFirstStatus = false;
let releaseDelayedLogout;
const holdDelayedLogout = new Promise((resolve) => {{ releaseDelayedLogout = resolve; }});
let blockLogout = false;
let releaseSave;
const pendingSave = new Promise(resolve => {{ releaseSave = resolve; }});

globalThis.fetch = async (url, init) => {{
  const payload = JSON.parse(init.body);
  sentRequests.push(payload);
  let reply = {{ ok: true }};
  if (payload.message === "model/features") {{
    reply = {{ ok: true, features: {{}}, thinking_effort: {{ status: "verified_values", values: ["default"], exhaustive: false }} }};
  }} else if (payload.message === "session/send") {{
    if (payload.project_id === "proj_a") {{
      await holdA;
      reply = {{ ok: true, session: "sid-a", handled_as: "started" }};
    }} else if (payload.project_id === "proj_b") {{
      reply = {{ ok: true, session: "sid-b", handled_as: "started" }};
    }} else if (payload.project_id === "proj_recover") {{
      reply = {{ ok: true, session: "sid-recovered", handled_as: "started" }};
    }}
  }} else if (payload.message === "session/submit") {{
    reply = {{ ok: true, session: payload.session, handled_as: "started" }};
  }} else if (payload.message === "session/deliveries") {{
    const map = {{}};
    for (const id of payload.ids || []) {{
      // Newly announced MCP caller session does NOT carry draft A's first_send_id.
      map[id] = payload.session === "mcp-caller-new" ? "unknown" : "unknown";
    }}
    reply = {{ ok: true, deliveries: map }};
  }} else if (payload.message === "credentials/status") {{
    reply = {{ ok: true, status: "Credential store: 0 saved." }};
  }} else if (payload.message === "credentials/list") {{
    reply = {{ ok: true, entries: [] }};
  }} else if (payload.message === "model/server/list") {{
    reply = {{ ok: true, servers: [] }};
  }} else if (payload.message === "mcp/list") {{
    reply = {{ ok: true, servers: [{{ name: "oauth_mcp", auth: "oauth", transport: "http", url: "https://mcp.example" }}] }};
  }} else if (payload.message === "mcp/secret/set") {{
    await pendingSave;
  }} else if (payload.message === "mcp/login_start") {{
    reply = {{
      ok: true, login_id: "login-mcp-719", status: "pending",
      auth_url: "https://auth.example/start", supports_manual_callback: true,
    }};
  }} else if (payload.message === "mcp/login_status") {{
    mcpStatusCalls += 1;
    if (blockFirstStatus && payload.login_id === "login-old") {{
      await holdStaleStatus;
      reply = {{ ok: true, login_id: "login-old", status: "failed", login_error: "Old attempt failed" }};
    }} else {{
      reply = {{ ok: true, login_id: payload.login_id || "login-mcp-719", status: "pending" }};
    }}
  }} else if (payload.message === "mcp/login_cancel") {{
    reply = {{ ok: true, login_id: payload.login_id || "login-mcp-719", status: "cancelled" }};
  }} else if (payload.message === "mcp/logout") {{
    if (blockLogout) await holdDelayedLogout;
    reply = {{ ok: true, revocation: "revoked" }};
  }}
  return {{ ok: true, status: 200, json: async () => reply }};
}};

const {{ newDraftKey, state }} = await import({json.dumps((WEB_UI / "dom.js").as_uri())});
const {{ applyListEvent, drawSessions, setProjects }} = await import({json.dumps((WEB_UI / "sessions.js").as_uri())});
const {{
  checkDeliveries, getComposerAttachments, initComposer, restoreComposerDraft,
  send, takeRecoveredDraft,
}} = await import({json.dumps((WEB_UI / "composer.js").as_uri())});
const {{ renderAccountsTab }} = await import({json.dumps((WEB_UI / "accounts.js").as_uri())});

// Verify newDraftKey() produces origin-unique non-sequential IDs.
const keyOne = newDraftKey();
const keyTwo = newDraftKey();
assert.notEqual(keyOne, keyTwo);
assert.notEqual(keyOne, "draft-1");
assert.ok(keyOne.startsWith("draft-"));

// --- (a0) Fix 2b + Fix 3: Persisted draft_key reload recovery & established-session independence ---
// Seed an unrelated ordinary "__new__" draft, an unconfirmed project draft creation,
// AND an undispatched project draft send interrupted before session/send dispatched.
store.set("zero.draft.__new__", "Ordinary new session text");
store.set("zero.draft.draft-proj-recover", "Project recover unsent text");
sessionStore.set("zero.pendingSends", JSON.stringify([
  {{
    id: "create-rec-1",
    session: null,
    isNew: true,
    creationId: "create-rec-1",
    draft_key: "draft-proj-recover",
    project_id: "proj_recover",
    workspace: "/proj-rec",
    known_sessions: ["existing-b"],
    text: "Initial project prompt",
    attachments: [],
    dispatched: true,
    createRequest: {{
      message: "session/send",
      fields: {{ id: "create-rec-1", project_id: "proj_recover", workspace: "/proj-rec", text: "Initial project prompt", source: "web" }},
    }},
  }},
  {{
    id: "undisp-proj-u",
    session: null,
    isNew: true,
    creationId: "undisp-proj-u",
    draft_key: "draft-proj-u",
    project_id: "proj_u",
    workspace: "/proj-u",
    text: "Interrupted before dispatch",
    attachments: [{{ attachment_id: "att-u1", name: "spec.md", size_bytes: 12 }}],
    dispatched: false,
  }},
]));
initComposer({{ openSession: async () => {{}}, drawDetails: () => {{}} }});

// Verify Option A1 #2: undispatched project draft persisted (draft_key, project_id, workspace)
// and restores its exact text & attachment without touching "__new__"!
const recoveredU = takeRecoveredDraft("proj_u");
assert.deepEqual(recoveredU, {{
  _draftKey: "draft-proj-u",
  project_id: "proj_u",
  workspace: "/proj-u",
}});
state.open = null;
state.newSession = recoveredU;
restoreComposerDraft();
assert.equal(byId.get("text").value, "Interrupted before dispatch");
assert.deepEqual(getComposerAttachments(null, recoveredU).map((a) => a.attachment_id), ["att-u1"]);
assert.equal(store.get("zero.draft.__new__"), "Ordinary new session text");

// While unconfirmed creation for draft-proj-recover is pending:
// (1) Established session "existing-b" dispatches directly.
state.sessionMap.set("existing-b", {{ id: "existing-b", title: "Existing B", state: "idle", model: "local/m" }});
state.open = "existing-b";
state.newSession = null;
state.runsWith = {{ model: "local/m", thinking_effort: "default" }};
byId.get("text").value = "Direct message to established session B";
await send();
const existingSubmit = sentRequests.find(
  (r) => r.message === "session/submit" && r.session === "existing-b",
);
assert.ok(existingSubmit, "Established session B must dispatch directly despite unrelated pending creation");
assert.equal(existingSubmit.text, "Direct message to established session B");

// (2) Option A1 #1: Brand-new MCP caller session "mcp-caller-new" (ABSENT from known_sessions!)
// verifies first_send_id via session/deliveries ("unknown") and dispatches immediately on its own queue!
state.sessionMap.set("mcp-caller-new", {{
  id: "mcp-caller-new", title: "MCP Caller Live", state: "running", model: "local/m",
  commissioned_by: {{ kind: "caller", id: "one", label: "O.N.E." }},
}});
state.open = "mcp-caller-new";
state.newSession = null;
state.runsWith = {{ model: "local/m", thinking_effort: "default" }};
byId.get("text").value = "Direct message to brand-new MCP caller session";
await send();
const deliveryProbe = sentRequests.find(
  (r) => r.message === "session/deliveries" && r.session === "mcp-caller-new"
    && Array.isArray(r.ids) && r.ids.includes("create-rec-1"),
);
assert.ok(deliveryProbe, "Must positively probe session/deliveries for first_send_id before deferring");
const mcpSubmit = sentRequests.find(
  (r) => r.message === "session/submit" && r.session === "mcp-caller-new",
);
assert.ok(mcpSubmit, "Newly announced MCP caller session must dispatch directly without being swallowed");
assert.equal(mcpSubmit.text, "Direct message to brand-new MCP caller session");

// Now run reload recovery for draft-proj-recover: it migrates ONLY draft-proj-recover, leaving __new__ intact!
await checkDeliveries(null);
assert.equal(store.get("zero.draft.__new__"), "Ordinary new session text", "Unrelated __new__ draft must not be touched");
assert.equal(store.get("zero.draft.sid-recovered"), "Project recover unsent text");
assert.equal(store.get("zero.draft.draft-proj-recover"), undefined);

// Clear recorded requests before testing concurrent Project A -> B sends.
sentRequests.length = 0;

// --- (a) Fix 2: Concurrent project A -> B draft sends stay strictly isolated ---
const draftA = {{ _draftKey: newDraftKey(), workspace: "/proj-a", project_id: "proj_a", model: "local/m" }};
const draftB = {{ _draftKey: newDraftKey(), workspace: "/proj-b", project_id: "proj_b", model: "local/m" }};
state.open = null;
state.newSession = draftA;
state.runsWith = draftA;
byId.get("text").value = "Message for project A";
const sendA = send();

// While A is still awaiting session/send ack, switch to Project B draft and send!
state.open = null;
state.newSession = draftB;
state.runsWith = draftB;
byId.get("text").value = "Message for project B";
const sendB = send();
await sendB;
releaseA();
await sendA;

const createCalls = sentRequests.filter((r) => r.message === "session/send");
const submitCalls = sentRequests.filter((r) => r.message === "session/submit");
assert.equal(createCalls.length, 2, "Project B must issue its own session/send");
assert.equal(submitCalls.length, 0, "Project B must NEVER submit into Project A's session");
const callA = createCalls.find((r) => r.text === "Message for project A");
const callB = createCalls.find((r) => r.text === "Message for project B");
assert.equal(callA.project_id, "proj_a");
assert.equal(callB.project_id, "proj_b");
assert.equal("_draftKey" in callA, false, "_draftKey must not leak onto wire");
assert.equal("_draftKey" in callB, false, "_draftKey must not leak onto wire");

// --- (b) Fix 4: Child explicitly moved to Project B renders as root in B and keeps the group order ---
setProjects([
  {{ project_id: "proj_a", name: "Project A", root: "/proj-a" }},
  {{ project_id: "proj_b", name: "Project B", root: "/proj-b" }},
]);
applyListEvent({{
  sessions: [
    {{ id: "parent-a", title: "Parent A", workspace: "/proj-a", project_id: "proj_a", state: "idle", updated_at: 10, summary_revision: 1 }},
    {{
      id: "child-moved-b", title: "Moved Child", workspace: "/proj-a", parent: "parent-a",
      project_id: "proj_b", state: "waiting", ask: {{ id: "ask-b" }}, updated_at: 20, summary_revision: 2,
    }},
  ],
}}, {{ source: "sse" }});
drawSessions();
const listNode = byId.get("session-list");
assert.equal(listNode.children.length, 2);
// A waiting child remains in its group without moving the whole project.
assert.equal(listNode.children[0].dataset.projectGroup, "proj_a");
assert.equal(listNode.children[1].dataset.projectGroup, "proj_b");
const projBList = listNode.children[1].children[1];
const projAList = listNode.children[0].children[1];
assert.equal(projBList.children.length, 1);
assert.equal(projBList.children[0].dataset.branchSession, "child-moved-b");
assert.equal(projAList.children.length, 1);
assert.equal(projAList.children[0].dataset.branchSession, "parent-a");
// Parent A must NOT nest child-moved-b under its children!
assert.equal(projAList.children[0].querySelectorAll(".session-children").length, 0);

// --- (c) Fix 5: Web UI Accounts retains pending MCP OAuth login_id across Check status redraws ---
state.settingsView = "Connections";
state.accountOwner = "mcp";
state.accountsSelected = "oauth_mcp";
const body = byId.get("settings-body");
await renderAccountsTab(body);
// A write from a previous panel can finish after the next editor is open.
const edit = () => body.querySelectorAll("button").find(b => b.textContent === "Set secret").click();
const field = name => [...body.walk()].find(node => node.dataset[name] === "mcp");
await edit();
field("accountVarInput").value = "EXAMPLE";
field("accountSecretInput").value = "fixture";
const saving = [...body.walk()].find(node => node.tagName === "FORM").dispatch("submit");
assert.equal(sentRequests.at(-1).message, "mcp/secret/set");
await renderAccountsTab(body);
await edit();
const activeInput = field("accountVarInput");
activeInput.value = "NEXT";
releaseSave();
await saving;
assert.equal(field("accountVarInput"), activeInput);
assert.equal(field("accountVarInput").value, "NEXT");
await renderAccountsTab(body);
const signInBtn = body.querySelectorAll("button").find((b) => b.textContent === "Sign in");
assert.ok(signInBtn, "Sign in button missing");
await signInBtn.click();
assert.equal(state.mcpPendingLogins.get("oauth_mcp")?.login_id, "login-mcp-719");
assert.ok(body.querySelector("[data-mcp-pending-login]"), "Pending login panel should render");
assert.ok(body.querySelector("[data-mcp-callback-input]"), "Manual callback input should render");

// Click Check status while server still returns status="pending" -> panel & login_id MUST survive!
const checkBtn = body.querySelectorAll("button").find((b) => b.textContent === "Check status");
assert.ok(checkBtn, "Check status button missing");
await checkBtn.click();
assert.equal(mcpStatusCalls, 1);
assert.equal(state.mcpPendingLogins.get("oauth_mcp")?.login_id, "login-mcp-719");
assert.ok(body.querySelector("[data-mcp-pending-login]"), "Pending login panel must survive redraw");
assert.ok(body.querySelector("[data-mcp-callback-input]"), "Callback input must survive redraw");

// Click Cancel sign-in -> clears pending login cleanly.
const cancelBtn = body.querySelectorAll("button").find((b) => b.textContent === "Cancel sign-in");
assert.ok(cancelBtn, "Cancel sign-in button missing");
await cancelBtn.click();
assert.equal(state.mcpPendingLogins.has("oauth_mcp"), false);

// Stale-reply guard: delayed status reply for old attempt "login-old" must NOT clobber replacement "login-new"!
blockFirstStatus = true;
state.mcpPendingLogins.set("oauth_mcp", {{
  login_id: "login-old", status: "pending", auth_url: "https://auth.example/old", supports_manual_callback: true,
}});
await renderAccountsTab(body);
const staleCheckBtn = body.querySelectorAll("button").find((b) => b.textContent === "Check status");
const inFlightOld = staleCheckBtn.click();
// While login-old status is in flight, replace with login-new.
state.mcpPendingLogins.set("oauth_mcp", {{
  login_id: "login-new", status: "pending", auth_url: "https://auth.example/new", supports_manual_callback: true,
}});
releaseStaleStatus();
await inFlightOld;
assert.equal(
  state.mcpPendingLogins.get("oauth_mcp")?.login_id,
  "login-new",
  "Delayed reply for login-old must NOT clobber replacement login-new",
);

// Option A1 #3: Serialize login_start and logout across redraws; delayed logout cannot erase newer login_id!
blockLogout = true;
await renderAccountsTab(body);
const signOutBtn = body.querySelectorAll("button").find((b) => b.textContent === "Sign out");
assert.ok(signOutBtn, "Sign out button missing");
const delayedLogout = signOutBtn.click();
// While logout is in flight, redraw must keep Sign in / Sign out disabled!
await renderAccountsTab(body);
const redrawnSignIn = body.querySelectorAll("button").find((b) => b.textContent === "Sign in");
const redrawnSignOut = body.querySelectorAll("button").find((b) => b.textContent === "Sign out");
assert.equal(redrawnSignIn.disabled, true, "Sign in must stay disabled while logout is in flight");
assert.equal(redrawnSignOut.disabled, true, "Sign out must stay disabled while logout is in flight");
// Supersede the logout generation with a newer login_start and store its active login_id.
const prevSeq = state.mcpAuthOps.get("oauth_mcp").seq;
state.mcpAuthOps.set("oauth_mcp", {{ seq: prevSeq + 1, inFlight: false }});
state.mcpPendingLogins.set("oauth_mcp", {{
  login_id: "login-after-logout", status: "pending", auth_url: "https://auth.example/newer",
}});
releaseDelayedLogout();
await delayedLogout;
assert.equal(
  state.mcpPendingLogins.get("oauth_mcp")?.login_id,
  "login-after-logout",
  "Delayed logout reply whose generation was superseded must NEVER delete newer login_id",
);
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=tmp_path,
        env=node_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_719_web_ui_parity_e2e(paths, tmp_path, monkeypatch):
    """Real Chromium E2E covering Projects (+), live mid-turn human input into an
    actively running stdio MCP caller session, unified Accounts (Model + MCP),
    and caller management."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)

    project_dir = tmp_path / "alpha_repo"
    project_dir.mkdir()

    temp_project_dir = tmp_path / "temp_repo"
    temp_project_dir.mkdir()

    unassigned_dir = tmp_path / "unassigned_dir"
    unassigned_dir.mkdir()

    barrier_entered = tmp_path / "barrier_entered"
    barrier_release = tmp_path / "barrier_release"
    barrier_status = {"entered": False, "released": False}
    barrier_lock = threading.Lock()

    def hold_caller_first_turn(handler, body):
        raw = json.dumps(body)
        if "Caller active turn for 7.19" in raw:
            with barrier_lock:
                first_time = not barrier_status["entered"]
                if first_time:
                    barrier_status["entered"] = True
            if first_time:
                barrier_entered.write_text("entered\n", encoding="utf-8")
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    if barrier_release.exists():
                        with barrier_lock:
                            barrier_status["released"] = True
                        break
                    time.sleep(0.02)
        return False

    # Pre-list one MCP server referencing ${DEMO_MCP_SECRET} so Accounts can manage it.
    mcp_listed.add(
        mcp_listed.Entry(
            name="demo_mcp",
            command=sys.executable,
            args=("-c", "pass"),
            env={"DEMO_MCP_SECRET": "${DEMO_MCP_SECRET}"},
            outside_sandbox=True,
        ),
        home_paths.mcp_servers_file(),
    )

    with (
        FakeServer(
            models=["demo-model"],
            reply="Fake reply from server",
            windows={"demo-model": 200000},
            answer_model=hold_caller_first_turn,
        ) as local_model,
        FakeServer(
            models=["prism-standard"],
            reply="OpenAI fake reply",
            key="fixture-719-model-secret-never-shown",
        ) as openai_model,
    ):
        home_paths.models_file().write_text(
            '[openai]\napi = "chat_completions"\n'
            f'[local]\nurl = "{local_model.url}"\n'
            '[local.models."demo-model"]\ncontext_window = 200000\n',
            encoding="utf-8",
        )
        home_paths.config_file().write_text(
            'model = "local/demo-model"\nmode = "workspace"\nnetwork = "on"\n',
            encoding="utf-8",
        )

        command = [
            sys.executable, "-c", LAUNCH_SERVER,
            str(HERE.parents[2]), openai_model.url,
        ]
        server = subprocess.Popen(
            command,
            cwd=tmp_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            connection = Connection(paths)
            deadline = time.monotonic() + 20
            while True:
                try:
                    connection.hello()
                    break
                except NotRunning:
                    assert server.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)

            # Prime model directories so pickers and feature checks see local/demo-model.
            connection.models()

            # Seed one unassigned session before opening the browser.
            seeded = connection.send(
                "Unassigned seed session",
                workspace=str(unassigned_dir),
                model="local/demo-model",
                mode="workspace",
            )
            assert seeded.get("ok"), seeded

            door = Door(paths, 0, ensure=lambda: None)
            door_thread = threading.Thread(target=door.serve, daemon=True)
            door_thread.start()
            try:
                app_token = read_token(paths.app_token)
                code = sign_in_code(app_token)
                web_url = f"http://zero.localhost:{door.port}/?{urlencode({'sign_in': code})}"

                run_env = {
                    **node_env(),
                    "ZERO_WEB_URL": web_url,
                    "ZERO_PROJECT_DIR": str(project_dir),
                    "ZERO_TEMP_PROJECT_DIR": str(temp_project_dir),
                    "ZERO_MCP_COMMAND": json.dumps([
                        sys.executable, str(HERE.parents[2] / "apps/cli/main.py"), "mcp", "serve",
                    ]),
                    "ZERO_BARRIER_ENTERED": str(barrier_entered),
                    "ZERO_BARRIER_RELEASE": str(barrier_release),
                }
                result = subprocess.run(
                    ["node", str(HERE / "browser_719_parity.mjs")],
                    cwd=tmp_path,
                    env=run_env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                assert result.returncode == 0, (
                    f"Playwright 7.19 parity failed ({result.returncode}):\n"
                    f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
                )
                assert barrier_status["entered"] is True, "Caller turn barrier was never entered"
                assert barrier_status["released"] is True, "Caller turn barrier timed out instead of explicit release"
            finally:
                barrier_release.write_text("cleanup\n", encoding="utf-8")
                door.stop()
                door_thread.join(10)
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
