/* One directory for model and MCP servers, with a separate metadata-only credential index. */

import { bindFold, remember } from "./layout.js";
import { change, look } from "./api.js";
import { registry } from "./components.js";
import { $, el, failureDetails, segments, state } from "./dom.js";
import { icon } from "./icons.js";
import { suggest } from "./choices.js";
import { actionButton, actionForm, inputField } from "./controls.js";

function renderMcpSecretEditor(server, savedParts, editor, refresh, onClose) {
  const [varField, varInput] = inputField("Variable name");
  varInput.dataset.accountVarInput = "mcp";
  const suggested = [...new Set([
    ...(Array.isArray(savedParts) ? savedParts : []),
    ...(Array.isArray(server.env) ? server.env : []),
    ...(Array.isArray(server.headers) ? server.headers : []),
  ])];
  if (suggested.length) {
    suggest(varInput, suggested);
    if (suggested.length === 1) varInput.value = suggested[0];
  }
  const [secretField, secretInput] = inputField("Secret value", "password");
  secretInput.dataset.accountSecretInput = "mcp";
  editor.replaceChildren(actionForm(
    [varField, secretField],
    "Save secret",
    async () => {
      const varName = varInput.value.trim();
      const value = secretInput.value;
      secretInput.value = "";
      if (!varName) throw new Error("Enter a variable name.");
      await change("mcp/secret/set", { name: server.name, var: varName, value });
      await refresh(`Saved secret ${varName} for MCP server ${server.name}.`);
    },
    onClose,
    "Stored write-only in ZERO's credential store; secret values are never displayed.",
  ));
  (varInput.value ? secretInput : varInput).focus();
}

const TERMINAL_LOGIN_STATUSES = new Set(["completed", "failed", "cancelled", "expired"]);

function loginResultMessage(label, reply) {
  const status = reply?.status || "unknown";
  if (status === "completed") return `Signed in to ${label}.`;
  return reply?.login_error || reply?.error || `${label} sign-in ${status}.`;
}

function logoutResultMessage(label, reply) {
  const mapped = {
    revoked: `Signed out of ${label}. Disconnect complete.`,
    pending_remote_confirmation: `Disconnect for ${label} pending remote confirmation.`,
    local_only_forced: `Cleared ${label} locally. The provider did not confirm revocation.`,
  }[reply?.revocation];
  return mapped || `Signed out of ${label}.`;
}

function renderMcpOAuthPanel(server, actions, editor, refresh, isOpen) {
  const name = server.name;

  const drawPending = (started) => {
    editor.replaceChildren();
    const wrap = el("div", "account-oauth-pending");
    wrap.dataset.mcpPendingLogin = started.login_id || "";
    if (started.auth_url) {
      const link = el("a", null, `Open ${name} sign-in`);
      link.href = started.auth_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      wrap.append(link);
    } else if (started.verification_uri) {
      wrap.append(el("p", "sub",
        `Enter code ${started.user_code || ""} at ${started.verification_uri}`));
    }
    if (started.supports_manual_callback && started.login_id) {
      const [cbField, cbInput] = inputField("Paste callback URL", "password");
      cbInput.dataset.mcpCallbackInput = name;
      wrap.append(actionForm([cbField], "Finish sign-in", async () => {
        const expectedId = started.login_id;
        const callbackUrl = cbInput.value.trim();
        cbInput.value = "";
        if (!callbackUrl) return;
        const reply = await change("mcp/login_complete", {
          name, login_id: expectedId, callback_url: callbackUrl,
        });
        // Ignore stale reply if a newer login attempt replaced expectedId.
        if (state.mcpPendingLogins.get(name)?.login_id !== expectedId) return;
        if (TERMINAL_LOGIN_STATUSES.has(reply.status)) {
          state.mcpPendingLogins.delete(name);
        } else {
          state.mcpPendingLogins.set(name, { ...started, ...reply });
        }
        if (isOpen()) await refresh(loginResultMessage(name, reply));
      }, () => editor.replaceChildren()));
    }
    const row = el("div", "model-actions");
    if (started.login_id) {
      row.append(
        actionButton("Check status", async () => {
          const expectedId = started.login_id;
          try {
            const reply = await look("mcp/login_status", { name, login_id: expectedId });
            if (state.mcpPendingLogins.get(name)?.login_id !== expectedId) return;
            if (TERMINAL_LOGIN_STATUSES.has(reply.status)) {
              state.mcpPendingLogins.delete(name);
            } else {
              // Keep pending login_id, auth URL, and callback controls across redraws.
              state.mcpPendingLogins.set(name, { ...started, ...reply });
            }
            if (isOpen()) await refresh(loginResultMessage(name, reply));
          } catch (error) {
            if (state.mcpPendingLogins.get(name)?.login_id !== expectedId) return;
            if (isOpen()) await refresh("", error.message);
          }
        }),
        actionButton("Cancel sign-in", async () => {
          const expectedId = started.login_id;
          try {
            const reply = await change("mcp/login_cancel", { name, login_id: expectedId });
            if (state.mcpPendingLogins.get(name)?.login_id !== expectedId) return;
            state.mcpPendingLogins.delete(name);
            if (isOpen()) await refresh(loginResultMessage(name, reply));
          } catch (error) {
            if (state.mcpPendingLogins.get(name)?.login_id !== expectedId) return;
            if (isOpen()) await refresh("", error.message);
          }
        }),
      );
    }
    wrap.append(row);
    editor.append(wrap);
  };

  const getAuthOp = () => state.mcpAuthOps.get(name) || { seq: 0, inFlight: false };
  const beginAuthOp = () => {
    const next = { seq: getAuthOp().seq + 1, inFlight: true };
    state.mcpAuthOps.set(name, next);
    return next.seq;
  };
  const endAuthOp = (seq) => {
    const cur = state.mcpAuthOps.get(name);
    if (cur && cur.seq === seq) state.mcpAuthOps.set(name, { seq, inFlight: false });
  };

  const busy = getAuthOp().inFlight;
  const signInBtn = actionButton("Sign in", async () => {
    if (getAuthOp().inFlight) return;
    const seq = beginAuthOp();
    signInBtn.disabled = true;
    signOutBtn.disabled = true;
    try {
      const started = await change("mcp/login_start", { name });
      if (getAuthOp().seq !== seq) return;
      if (TERMINAL_LOGIN_STATUSES.has(started.status)) {
        state.mcpPendingLogins.delete(name);
      } else {
        state.mcpPendingLogins.set(name, started);
      }
      endAuthOp(seq);
      if (isOpen()) await refresh(`Started sign-in for ${name}.`);
    } catch (error) {
      endAuthOp(seq);
      if (getAuthOp().seq !== seq) return;
      if (isOpen()) await refresh("", error.message);
    }
  });
  const signOutBtn = actionButton("Sign out", async () => {
    if (getAuthOp().inFlight) return;
    const seq = beginAuthOp();
    signInBtn.disabled = true;
    signOutBtn.disabled = true;
    try {
      const reply = await change("mcp/logout", { name });
      // Guard against a delayed logout response whose generation was superseded.
      if (getAuthOp().seq !== seq) return;
      state.mcpPendingLogins.delete(name);
      endAuthOp(seq);
      if (isOpen()) await refresh(logoutResultMessage(name, reply));
    } catch (error) {
      endAuthOp(seq);
      if (getAuthOp().seq !== seq) return;
      if (isOpen()) await refresh("", error.message);
    }
  });
  signInBtn.disabled = busy;
  signOutBtn.disabled = busy;
  actions.append(signInBtn, signOutBtn);
  const activeLogin = state.mcpPendingLogins.get(name);
  if (activeLogin) drawPending(activeLogin);
}

async function credentialEntries(isOpen) {
  const rows = [];
  while (isOpen()) {
    const page = await look("credentials/list", { offset: rows.length, limit: 50 });
    rows.push(...page.entries);
    if (!page.has_more || !page.entries.length) break;
  }
  return rows;
}

function summary(entry) {
  if (entry.account_label) return entry.account_label;
  if (entry.parts?.length) return entry.parts.join(", ");
  return entry.label || entry.kind;
}

function connectionStart(symbol, title, message) {
  const start = el("div", "connection-start");
  start.append(icon(symbol, 24), el("h3", null, title), el("p", "sub", message));
  return start;
}

function mcpSetup(refresh) {
  const start = connectionStart("link", "Connect external tools",
    "Ask ZERO to add an MCP server with its URL or launch command. Then sign in or set its secrets here.");
  const guide = bindFold(el("details", "settings-fold"), "terminal-setup");
  const command = state.hello?.development ? "agents/zero/scripts/zero-dev" : "zero";
  guide.append(el("summary", null, "Terminal setup"));
  if (state.hello?.development) guide.append(el("p", "sub", "Run from the repository root."));
  for (const [label, args] of [
    ["Remote server", "mcp add NAME --url URL"],
    ["Local server", "mcp add NAME -- COMMAND"],
  ]) {
    // Wrap between the launcher and arguments without splitting a flag or changing copied text.
    const line = el("code");
    line.append(el("span", null, command), " ", el("span", null, args));
    guide.append(el("span", "sub", label), line);
  }
  start.append(guide, actionButton("Refresh servers", () => refresh()));
  return start;
}

function credentialList(body, credentials, open) {
  const section = el("section", "accounts-section");
  section.dataset.accountsOwner = "all";
  if (credentials && !credentials.length) {
    const start = connectionStart("key", "No saved credentials yet",
      "Connect a model or sign in to a server to see your saved accounts here.");
    start.append(actionButton("Connect a model", () => open("model"), "primary"));
    section.append(start);
  } else {
    section.append(el("h3", "settings-section-title", "Saved credentials"));
    if (!credentials) section.append(el("p", "sub", "Credential list unavailable."));
  }
  for (const entry of credentials || []) {
    const linked = ["model", "mcp"].includes(entry.owner) && entry.target;
    const row = linked
      ? actionButton(null, () => open(entry.owner, entry.target), "credential-row")
      : el("div", "credential-row");
    row.dataset.credentialRef = entry.ref_id || "";
    const title = el("span", "connection-info");
    const kind = { api_key: "API key", oauth: "OAuth", service_secret: "Service secret" }[entry.kind]
      || entry.kind;
    const owner = entry.owner === "mcp" ? "MCP" : entry.owner === "model" ? "Model" : entry.owner;
    const detail = summary(entry);
    title.append(el("strong", null, entry.target),
      el("span", "sub", [owner, kind, detail !== entry.kind && detail].filter(Boolean).join(" · ")));
    row.append(icon("key"), title);
    if (linked) row.append(icon("chevron", 15));
    section.append(row);
  }
  body.append(section);
}

function mcpPanel(server, panel, editor, saved, refresh, isOpen) {
  const actions = el("div", "model-actions");
  panel.append(
    el("p", "sub model-server-url", [server.transport, server.url || server.command].filter(Boolean).join(" · ")),
    el("p", "connection-state", saved.map(summary).join(" · ") || server.state || "None saved"),
    actions,
    editor,
  );
  if (server.auth === "oauth") renderMcpOAuthPanel(server, actions, editor, refresh, isOpen);
  actions.append(actionButton("Set secret", () => {
    const parts = saved.flatMap((entry) => entry.parts || []);
    renderMcpSecretEditor(server, parts, editor, refresh, () => editor.replaceChildren());
  }));
}

const sections = [["model", "Models"], ["mcp", "MCP servers"], ["clients", "Clients"], ["all", "Credentials"]];

function renderClients(body, rows, selected) {
  body.append(el("h3", "settings-section-title", "Connected clients"),
    el("p", "sub", "Paired windows and external callers appear here while connected."));
  const list = el("section", "accounts-section");
  body.append(list);
  let current;
  for (const row of rows.filter(item => item.page === "pairing")) {
    const item = el("div", "active-client");
    item.append(icon(row.id.startsWith("pair-") ? "desktop" : "link"),
      el("strong", null, row.name), el("span", "sub", row.detail));
    item.tabIndex = -1;
    list.append(item);
    if (row.id === selected) current = item;
  }
  if (current) current.focus();
  else if (selected) body.append(el("p", "sub", "This client has disconnected."));
  else if (!list.childElementCount) body.append(el("p", "sub", "No clients connected."));
}

export async function renderAccountsTab(body, notice = "", errorText = "", fromCredentials = false) {
  const version = ++state.accountsPanelVersion;
  const owner = state.accountOwner;
  const models = owner === "model" ? registry.getAccount(owner) : null;
  const isOpen = () => version === state.accountsPanelVersion
    && state.settingsView === "Connections" && $("settings-dialog").open;
  const issues = errorText ? [errorText] : [];
  const read = async (name, work) => {
    try { return await work(); }
    catch (error) {
      issues.push(name + " · " + error.message);
      return null;
    }
  };
  const [reply, credentials, store] = await Promise.all([
    owner === "model" ? read("Model servers", () => look("model/server/list"))
      : owner === "mcp" ? read("MCP servers", () => look("mcp/list"))
        : owner === "clients" ? read("Clients", () => look("server/status")) : null,
    owner === "all" || owner === "mcp" ? read("Saved credentials", () => credentialEntries(isOpen)) : null,
    owner === "all" ? read("Credential store", () => look("credentials/status")) : null,
  ]);
  if (!isOpen()) return;
  const servers = reply?.servers || [];
  if (reply?.readiness === "default_needs_repair") issues.push(reply.not_ready_reason);
  if (reply?.readiness === "temporarily_unverified") {
    issues.push("The last connection check was unavailable. Your settings are unchanged.");
  }
  if (owner === "mcp" && reply?.notes?.length) issues.push(...reply.notes);
  const saved = name => (credentials || []).filter(item => item.owner === "mcp" && item.target === name);

  // A slow save or sign-in must not reopen a panel the user left.
  const refresh = (message = "", error = "", name = state.accountsSelected) => {
    if (!isOpen()) return;
    state.accountsSelected = name;
    return renderAccountsTab(body, message, error, fromCredentials && Boolean(name));
  };

  async function openSection(next, target = null) {
    if (!isOpen()) return;
    state.accountOwner = next;
    remember("connections", next);
    state.accountsSelected = target;
    const section = await renderAccountsTab(body, "", "", Boolean(target));
    if (section && !target) {
      section.querySelector(".segments [aria-pressed=true]")?.focus({ preventScroll: true });
    }
  }

  function display(name) {
    state.accountsSelected = name;
    const selection = servers.find(server => server.name === name);
    const adding = owner === "model" && name === "";
    const status = el("div", "sub model-status", notice);
    status.setAttribute("role", "status");
    if (issues.length) status.append(failureDetails(issues));
    body.scrollTop = 0;
    body.replaceChildren();
    if (selection || adding) {
      const previous = fromCredentials ? "Credentials" : owner === "model" ? "Model servers" : "MCP servers";
      const back = actionButton(previous, () => openSection(fromCredentials ? "all" : owner),
        "quiet connection-back");
      back.prepend(icon("back"));
      const panel = el("section", "model-server-panel");
      panel.dataset.accountEditor = owner + ":" + name;
      panel.append(el("h3", null, adding ? "Remote server" : selection.title || name), status);
      const editor = el("div", "model-server-editor");
      body.append(back, panel);
      back.focus({ preventScroll: true });
      if (adding) panel.append(editor);
      if (models) models.panel(selection, panel, editor, status, refresh, () => back.click());
      else mcpPanel(selection, panel, editor, saved(name), refresh, isOpen);
      return;
    }
    state.accountsSelected = null;
    const bar = segments("Connection type", sections, owner, openSection);
    body.append(bar, status);
    if (owner === "clients") {
      if (reply) renderClients(body, reply.extensions, name);
      return;
    }
    if (owner === "all") {
      if (store?.status) body.append(el("p", "sub accounts-store-status", store.status));
      credentialList(body, credentials, openSection);
      return;
    }
    if (!reply || (owner === "mcp" ? !credentials : !models)) {
      body.append(el("p", "sub", owner === "mcp" ? "MCP credentials unavailable." : "Model accounts unavailable."));
      return;
    }

    if (fromCredentials && name) {
      fromCredentials = false;
      status.prepend("This credential has no matching server in the list.");
    }
    if (!models && !servers.length) {
      const section = el("section", "accounts-section");
      section.dataset.accountsOwner = "mcp";
      section.append(mcpSetup(refresh));
      body.append(section);
      return;
    }

    const head = el("div", "connection-heading");
    head.append(el("h3", "settings-section-title", models ? "Model servers" : "MCP servers"));
    if (models) {
      const add = actionButton("Remote server", () => display(""));
      add.title = "Add a model server over SSH, LAN or an API URL";
      add.prepend(icon("new", 15));
      head.append(add);
    }
    const list = el("section", "accounts-section");
    list.dataset.accountsOwner = owner;
    body.append(head, list);
    const rows = servers.map(server => {
      const title = server.title || server.name;
      const entries = saved(server.name);
      const ready = models
        ? server.setup === "connected"
        : entries.length > 0;
      const row = actionButton(null, () => {
        // Re-read sign-in state before offering OAuth actions.
        if (server.auth) refresh("", "", server.name);
        else display(server.name);
      }, "connection-row");
      row.dataset.server = server.name;
      const detail = models ? models.connection(server)
        : entries.map(summary).join(" · ") || server.state || "None saved";
      const missing = models && server.key_state === "missing" && !server.auth;
      const label = missing ? "Add API key" : models ? "Manage model account" : "Manage MCP account";
      row.setAttribute("aria-label", label + " for " + title);
      const meta = models ? ({ ssh: "SSH", lan: "LAN", local: "Local" }[server.location]
        || (server.auth ? server.auth_title || "OAuth" : "API key"))
        : server.auth === "oauth" ? "OAuth" : "Secret / env";
      const mark = el("span", "connection-mark", title.slice(0, 1).toUpperCase());
      const info = el("span", "connection-info");
      info.append(el("strong", null, title), el("span", "sub", detail));
      row.classList.toggle("has-account", ready);
      row.append(mark, info, el("span", "connection-kind", server.key_state === "none needed" ? "" : meta), icon("chevron", 15));
      return { row, ready, title };
    });
    const empty = el("p", "sub", rows.length ? "No matching servers." : "No servers listed.");
    if (rows.length > 6) {
      const search = el("input", "connection-filter");
      search.type = "search";
      search.placeholder = "Find a server";
      search.setAttribute("aria-label", search.placeholder);
      search.addEventListener("input", () => {
        const query = search.value.trim().toLowerCase();
        for (const { row, title } of rows) {
          row.hidden = !(title + " " + row.dataset.server).toLowerCase().includes(query);
        }
        empty.hidden = rows.some(({ row }) => !row.hidden);
      });
      head.after(search);
    }
    rows.sort((a, b) => b.ready - a.ready);
    for (const { row } of rows) list.append(row);
    empty.hidden = rows.length > 0;
    list.append(empty);
  }

  display(state.accountsSelected);
  return body;
}
