/* Model server accounts, sign-in and model tools for Connections. */

const modelKeyState = {
  there: "Key saved",
  missing: "No key saved",
  environment: "From environment",
  "none needed": "No key needed",
};

export function register(host) {
  const { look, change } = host.api;
  const { $, actionButton, actionForm, el, failureDetails, inputField, state } = host.dom;
  const {
    acceptModelDirectory,
    clearModelFeatures = () => {},
    editModelWindow = async () => false,
    nextModelVersion,
  } = host.models;

  function qualifyModel(server, raw) {
    const trimmed = (raw || "").trim();
    const prefix = server.model_prefix ?? `${server.name}/`;
    if (prefix && !trimmed.startsWith(prefix)) return prefix + trimmed;
    return trimmed;
  }

  function accountDisplay(account) {
    return account.agent_name_hint
      ? `${account.account_label} · ${account.agent_name_hint}`
      : account.account_label;
  }

  function oauthActions(server, actions, editor, refresh, inWelcome = false) {
    const isOpen = () => actions.isConnected && (inWelcome || $("settings-dialog").open);
    const { name, account, accounts = [], auth_title: title, auth_flow: flow, pending_login: pending } = server;
    let changing = false;

    function clearAccountModels() {
      clearModelFeatures();
      acceptModelDirectory(name, nextModelVersion(name));
    }

    async function update(work) {
      if (changing || !isOpen()) return;
      changing = true;
      try {
        await work();
      } catch (error) {
        clearAccountModels();
        if (isOpen()) {
          try {
            await refresh("", error.message);
          } catch {
            if (isOpen()) editor.append(failureDetails([error.message]));
          }
        }
      } finally {
        changing = false;
      }
    }

    const start = (options = {}) => update(async () => {
      await change("model/server/login_start", { name, ...options });
      if (isOpen()) await refresh();
    });

    function finished(reply) {
      clearAccountModels();
      return refresh(reply.status === "completed" ? "Signed in."
        : reply.login_error || `${title} sign-in ${reply.status}.`);
    }

    async function poll() {
      if (!isOpen()) return;
      try {
        if (!changing && host.dom.canRefresh()) {
          const listed = await look("model/server/list");
          if (!isOpen()) return;
          const current = listed.servers.find((row) => row.name === name);
          if (!changing && (!current || [
            "account", "accounts", "pending_login",
          ].some((field) => JSON.stringify(current[field]) !== JSON.stringify(server[field])))) {
            if (pending && !current?.pending_login) {
              const reply = await look("model/server/login_status", { name, login_id: pending.login_id })
                .catch(() => null);
              if (isOpen() && !changing) {
                if (reply) await finished(reply);
                else {
                  clearAccountModels();
                  await refresh();
                }
              }
            } else {
              clearAccountModels();
              await refresh();
            }
          }
        }
      } catch {
        // A later poll can recover without discarding an open form.
      }
      if (isOpen()) setTimeout(poll, 700);
    }

    function disconnect(registrationId, forceLocal = false) {
      return update(async () => {
        const reply = await change("model/server/logout", {
          name, registration_id: registrationId, force_local: forceLocal,
        });
        clearAccountModels();
        if (isOpen()) await refresh({
          revoked: "Signed out. Disconnect complete.",
          pending_remote_confirmation: "Disconnect pending remote confirmation.",
          local_only_forced: "Cleared locally. The provider did not confirm revocation.",
        }[reply.revocation]);
      });
    }

    if (pending) {
      const link = el("a", null, flow === "device_code" ? "Open verification page" : `Open ${title} sign-in`);
      link.href = flow === "device_code" ? pending.verification_uri : pending.auth_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      actions.append(link);
      const request = { name, login_id: pending.login_id };
      if (flow === "device_code") {
        actions.append(el("span", null, `Enter code ${pending.user_code} at ${pending.verification_uri}`));
      } else if (pending.supports_manual_callback) {
        const [field, input] = inputField("Paste callback URL", "password");
        const form = el("form", "action-form");
        form.autocomplete = "off";
        const finish = el("button", "primary", "Finish sign-in");
        finish.type = "submit";
        form.append(field, finish);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          const callbackUrl = input.value.trim();
          input.value = "";
          if (!callbackUrl) return;
          update(async () => {
            const reply = await change("model/server/login_complete", { ...request, callback_url: callbackUrl });
            if (isOpen()) await finished(reply);
          });
        });
        editor.append(form);
      }
      actions.append(
        actionButton("Cancel sign-in", () => update(async () => {
          const reply = await change("model/server/login_cancel", request);
          if (isOpen()) await finished(reply);
        })),
        actionButton("Start over", () => start({ replace: true })),
      );
    } else {
      if (!accounts.length || (account && !account.inference_ready && !account.disconnect_pending)) {
        actions.append(actionButton(`Sign in with ${title}`, () => start(
          account ? { registration_id: account.registration_id } : {},
        )));
      }
      if (accounts.length) {
        actions.append(actionButton(`Add ${title} account`, () => start({ new_account: true })));
      }
    }

    if (accounts.length) {
      const list = el("ul", "model-names");
      for (const saved of accounts) {
        const id = saved.registration_id;
        const row = el("li");
        const label = accountDisplay(saved);
        const status = saved.disconnect_pending ? "Disconnect pending"
          : saved.signed_in ? (saved.active ? "Active" : "Signed in") : "Signed out";
        row.append(el("span", null, `${label} · ${status}`));
        const controls = el("div", "model-actions");
        if (saved.disconnect_pending) {
          controls.append(
            actionButton("Retry disconnect", () => disconnect(id)),
            actionButton("Clear locally", () => disconnect(id, true)),
          );
        } else if (saved.active && saved.signed_in) {
          controls.append(actionButton("Sign out", () => disconnect(id)));
        } else if (saved.signed_in) {
          controls.append(actionButton("Use account", () => update(async () => {
            await change("model/server/account/use", { name, registration_id: id });
            clearAccountModels();
            if (isOpen()) await refresh();
          })));
        } else if (!saved.active && !pending) {
          controls.append(actionButton("Sign in", () => start({ registration_id: id })));
        }
        row.append(controls);
        list.append(row);
      }
      editor.before(list);
    }
    // Connections follows sign-ins started on another surface. The welcome
    // button has nothing to watch until a sign-in is actually pending.
    if (pending || !inWelcome) setTimeout(poll, 700);
  }

  function modelKeys(server, editor, refresh, close) {
    const [field, key] = inputField("API key", "password");
    key.dataset.accountSecretInput = "model";
    editor.replaceChildren(actionForm([field], "Save key", async () => {
      const name = server.name;
      const version = nextModelVersion(name);
      const value = key.value;
      key.value = "";
      const reply = await change("model/server/key/set", { name, key: value });
      clearModelFeatures();
      if (!acceptModelDirectory(name, version, reply.directory)) return;
      const saved = `Saved key for ${server.title}.`;
      const directory = reply.directory;
      const message = directory?.error
        ? `Key saved. Couldn’t load ${server.title}’s model list. `
          + "Choose Manage models to retry."
        : saved + (directory && !directory.models.length ? " No models listed." : "");
      await refresh(message, directory?.error);
    }, close ?? (() => editor.replaceChildren())));
    key.focus();
  }

  function removeModelKey(server, editor, refresh) {
    editor.replaceChildren(actionForm([], "Remove saved key", async () => {
      const name = server.name;
      const version = nextModelVersion(name);
      const reply = await change("model/server/key/set", { name, key: null });
      clearModelFeatures();
      if (!acceptModelDirectory(name, version, reply.directory)) return;
      await refresh(`Removed saved key for ${server.title}.`);
    }, () => editor.replaceChildren(), `Remove the saved key for ${server.title}?`));
  }

  async function showModelNames(server, editor, status) {
    const waiting = el("p", "sub", "Requesting the model list…");
    status.textContent = "";
    editor.replaceChildren(waiting);
    const name = server.name;
    const version = nextModelVersion(name);
    try {
      const reply = await look("model/list", { server: name });
      const row = reply.servers.find((item) => item.server === name);
      if (!acceptModelDirectory(name, version, row)) return;
      if (!waiting.isConnected) return;
      if (row?.error && !row.models.length) {
        editor.replaceChildren(el("p", "error", row.error));
        return;
      }
      if (!row) throw new Error("The model server is no longer available.");
      if (row.error) status.textContent = "Showing the last saved list. " + row.error;
      manageModels(server, row, editor);
    } catch (error) {
      if (waiting.isConnected) {
        editor.replaceChildren(el("p", "error", error.message));
      }
    }
  }

  function manageModels(server, row, editor) {
    const { name, model_prefix: prefix } = server;
    const { suggested = [], reasoning = [], error } = row.picker;
    const listed = new Set(row.models);
    const thinkers = new Set(reasoning);
    let saved = row.picker.saved;
    let requested = saved;
    let enabled = new Set(saved ?? suggested);
    let scope = "All";
    let busy = false;
    const selected = state.settingsDraft.get("model") ?? state.settings.find(item => item.name === "model")?.value;
    const current = state.runsWith?.model || host.dom.rowOf(state.open)?.model;
    const manager = el("section", "model-manager");
    const summary = el("div", "model-summary");
    const count = el("strong");
    count.setAttribute("aria-live", "polite");
    const reset = actionButton("Use suggestions", () => save(null));
    reset.title = "Restore the automatic model list for this server";
    summary.append(count, reset);
    const bar = el("div", "model-filters");
    const search = el("input", "model-filter");
    search.type = "search";
    search.placeholder = "Find a model";
    search.setAttribute("aria-label", search.placeholder);
    const list = el("ul", "model-names");
    const empty = el("p", "sub");
    const problem = el("p", "error", error);
    problem.setAttribute("role", "alert");
    const fields = new Map();

    function filter() {
      const query = search.value.trim().toLowerCase();
      let matches = 0;
      for (const [model, field] of fields) {
        const checked = enabled.has(model);
        field.box.checked = checked;
        field.item.hidden = !model.toLowerCase().includes(query)
          || scope === "Enabled" && !checked || scope === "Reasoning" && !thinkers.has(model)
          || !listed.has(model) && !checked;
        if (!field.item.hidden) matches++;
      }
      empty.hidden = Boolean(matches);
      empty.textContent = query ? "No matching models." : scope === "Enabled"
        ? "No models enabled. Choose All to add some." : scope === "Reasoning"
        ? "No reasoning support reported." : "No models listed.";
      const status = busy ? "Saving…" : saved === null ? "Automatic" : "Custom";
      count.textContent = `${enabled.size} enabled · ${status}`;
      reset.disabled = requested === null || Boolean(error);
    }

    function filters() {
      const options = ["All", "Enabled", "Reasoning"].map(label => [label, label]);
      const tabs = host.dom.segments("Filter models", options, scope, value => {
        scope = value;
        filters();
        bar.querySelector('[aria-pressed=true]').focus({ preventScroll: true });
        filter();
        list.scrollTop = 0;
      });
      bar.replaceChildren(search, tabs);
    }

    function save(models) {
      if (error) return;
      requested = models;
      enabled = new Set(requested ?? suggested);
      if (busy) filter();
      else persist();
    }

    // Show each check immediately. While one write is in flight, collect the
    // latest choices for a single follow-up based on its confirmed result.
    async function persist() {
      busy = true;
      manager.setAttribute("aria-busy", "true");
      filter();
      try {
        while (saved !== requested) {
          const models = requested;
          const version = nextModelVersion(name);
          await change("model/picker/set", { server: name, previous: saved, models });
          saved = models;
          acceptModelDirectory(name, version, { ...row, picker: { ...row.picker, saved } });
        }
        problem.textContent = "";
      } catch (failure) {
        requested = saved;
        enabled = new Set(saved ?? suggested);
        problem.textContent = failure.message;
        if (!manager.isConnected) host.dom.notify(failure.message);
      } finally {
        busy = false;
        manager.setAttribute("aria-busy", "false");
        filter();
      }
    }

    // Put the initial choices first, then keep each control in place as it changes.
    const names = [...new Set([...enabled, ...row.models])];
    for (const model of names) {
      const short = model.slice(prefix?.length || 0);
      const item = el("li");
      const field = el("label");
      const box = el("input");
      box.type = "checkbox";
      box.disabled = Boolean(error);
      box.setAttribute("aria-label", short);
      const title = el("span", "model-title", short);
      field.append(box, title);
      if (model === current) field.append(el("small", null, "Current"));
      if (thinkers.has(model)) field.append(el("small", null, "Reasoning"));
      item.append(field);
      if (!listed.has(model)) item.append(el("span", "sub", "Unlisted"));
      else if (model === selected) item.append(el("span", "sub", "Default"));
      else {
        const choose = actionButton("Set default", () => host.models.chooseDefault(model));
        choose.setAttribute("aria-label", "Choose " + short + " as default");
        item.append(choose);
      }
      list.append(item);
      fields.set(model, { item, box });
      box.addEventListener("change", () => {
        const next = new Set(enabled);
        if (box.checked) next.add(model);
        else next.delete(model);
        const focused = document.activeElement === box;
        save([...next]);
        if (focused && item.hidden && manager.isConnected) {
          (list.querySelector("li:not([hidden]) input") || search).focus();
        }
      });
    }
    filters();
    search.addEventListener("input", () => {
      filter();
      list.scrollTop = 0;
    });
    manager.append(summary, el("p", "sub",
      "Changes save immediately. Current and default models stay visible."),
      bar, problem, list, empty);
    editor.replaceChildren(manager);
    filter();
    search.focus({ preventScroll: true });
    manager.scrollIntoView({ block: "nearest" });
  }

  function modelNameInput(server) {
    const [field, model] = inputField("Model name");
    const directory = state.modelDirectories.get(server.name);
    const short = name => name.slice(server.model_prefix?.length || 0);
    const ids = (directory?.models || []).map(short);
    const all = [...new Set([...ids, ...Object.keys(server.models || {})])];
    const picker = directory?.picker ?? server.picker;
    const enabled = picker?.saved ?? picker?.suggested;
    host.dom.suggest(model, all, enabled?.map(short));
    return [field, model];
  }

  function modelTest(server, editor, status) {
    const [field, model] = modelNameInput(server);
    editor.replaceChildren(actionForm([field], "Run test", async () => {
      const reply = await change("model/server/test", {
        name: server.name, model: model.value.trim(),
      });
      status.textContent = `${reply.model} answered the test.`;
      editor.replaceChildren();
    }, () => editor.replaceChildren(), "The provider may charge for the test."));
    model.focus();
  }

  function modelWindowEditor(server, editor, refresh) {
    const [field, model] = modelNameInput(server);
    editor.replaceChildren(actionForm([field], "Edit window", async () => {
      const fullModel = qualifyModel(server, model.value);
      const changed = await editModelWindow(fullModel);
      if (changed) await refresh(`Updated context window for ${fullModel}.`);
      else editor.replaceChildren();
    }, () => editor.replaceChildren()));
    model.focus();
  }

  function featureSummaryView(reply) {
    const box = el("div", "feature-summary");
    const heading = `${reply.model} · ${reply.api || ""}`.trim();
    box.append(el("strong", null, heading));
    if (reply.measured_at) {
      box.append(el("div", "sub", `Measured ${reply.measured_at}`));
    }
    const list = el("ul");
    const words = { true: "yes", false: "unavailable", null: "not measured" };
    for (const [name, value] of Object.entries(reply.features || {})) {
      list.append(el("li", null, `${name}: ${words[String(value)] ?? String(value)}`));
    }
    const effort = reply.thinking_effort;
    if (effort) {
      const shown = [...new Set(["Default", ...(effort.thinking_toggle ? ["Off"] : []),
        ...effort.values])];
      list.append(el("li", null, `Thinking effort · ${shown.join(", ")}`));
    }
    if (reply.tools_error) {
      box.append(el("div", "sub", reply.tools_error));
    }
    box.append(list);
    return box;
  }

  function checkModelFeatures(server, editor, status) {
    const [field, model] = modelNameInput(server);
    editor.replaceChildren(actionForm([field], "Check features", async () => {
      const fullModel = qualifyModel(server, model.value);
      const reply = await change("model/features", { model: fullModel, test: true });
      clearModelFeatures(fullModel);
      status.textContent = `Checked features for ${reply.model}.`;
      editor.replaceChildren(featureSummaryView(reply));
    }, () => editor.replaceChildren(), "The provider may charge for the check."));
    model.focus();
  }

  function connectModel(server, editor, refresh, close) {
    const [modelField, model] = modelNameInput(server);
    const [contextField, tokens] = inputField(
      "Context window in tokens",
      "number",
      false,
    );
    contextField.hidden = true;
    tokens.min = "1";
    const [keyField, key] = inputField("API key", "password", false);
    const fields = [modelField, contextField];
    if (server.key_state === "missing") fields.push(keyField);
    editor.replaceChildren(actionForm(fields, "Test and connect", async () => {
      const values = { name: server.name, model: model.value.trim() };
      if (key.value) values.key = key.value;
      if (contextField.hidden) {
        let hasWindow = false;
        try {
          const probeFields = { name: values.name };
          if (values.key) probeFields.key = values.key;
          const directory = await look("model/server/probe", probeFields);
          const id = values.model.startsWith(values.name + "/")
            ? values.model.slice(values.name.length + 1) : values.model;
          hasWindow = directory.models.some(
            (entry) => hasDirectoryWindow(entry, id),
          );
        } catch {
          // A directory is optional for a test connection.
        }
        const address = { name: values.name, model: values.model };
        if (!hasWindow && (await look("model/window", address)).context_window === null) {
          contextField.hidden = false;
          tokens.required = true;
          tokens.focus();
          return;
        }
      }
      if (tokens.value) values.context_window = Number(tokens.value);
      const reply = await change("model/server/connect", values);
      key.value = "";
      clearModelFeatures();
      if (reply.default) {
        const setting = state.settings.find((row) => row.name === "model");
        if (setting) setting.value = reply.model;
      }
      await refresh(`Connected ${reply.model}.`, "", values.name);
    }, close, "Connecting makes a short test the provider may charge for."));
    model.addEventListener("input", () => {
      contextField.hidden = true;
      tokens.required = false;
      tokens.value = "";
    });
    model.focus();
  }

  function connection(server) {
    if (server.location === "local" && server.setup === "local") return "Listening for models";
    if (server.location === "local" && server.setup === "connected" && !server.user_added) return "Detected";
    if (["lan", "ssh"].includes(server.location)) return server.url;
    if (!server.auth) return modelKeyState[server.key_state] || "—";
    if (server.pending_login) return "Sign-in pending";
    const status = server.account?.signed_in ? accountDisplay(server.account) : "Signed out";
    return server.accounts?.some((account) => account.disconnect_pending)
      ? status + " · Disconnect pending" : status;
  }

  function modelPanel(server, panel, editor, status, refresh, close) {
    if (!server) return remoteServer(host, editor, close, async (reply, name) => {
      await host.models.connected(reply, state.newSession);
      await refresh(`Connected ${reply.model}.`, "", name);
    });
    const actions = el("div", "model-actions");
    panel.append(
      el("p", "sub model-server-url", [server.api_title, server.url].filter(Boolean).join(" · ")),
      el("p", "connection-state", connection(server)),
      actions,
      editor,
    );
    const dismiss = () => editor.replaceChildren();
    if (server.auth) {
      if (!server.pending_login && server.not_ready_reason) {
        actions.append(el("p", "sub", server.not_ready_reason));
      }
      oauthActions(server, actions, editor, refresh);
      if (!server.account?.inference_ready || server.pending_login) {
        (actions.querySelector("a") || actions.querySelector("button"))?.focus();
        return;
      }
    } else {
      const saved = server.has_saved_key ?? server.key_state === "there";
      if (server.needs_key || saved || ["environment", "missing"].includes(server.key_state)) {
        actions.append(actionButton(saved ? "Replace saved key" : "Add API key",
          () => modelKeys(server, editor, refresh, dismiss)));
      }
      if (saved) {
        actions.append(actionButton("Remove saved key", () => removeModelKey(server, editor, refresh)));
      }
      if (server.key_state === "missing") {
        modelKeys(server, editor, refresh, close);
        actions.replaceChildren();
      }
    }

    const tools = el("details", "settings-fold model-tools");
    tools.append(el("summary", "settings-section-title", "Model tools"));
    const options = el("div", "model-options");
    const content = el("div", "model-server-editor");
    const clear = () => content.replaceChildren();
    if (server.key_state !== "missing") {
      const manage = actionButton("Manage models", () => {
        if (editor.querySelector(".model-manager")) return dismiss();
        clear();
        showModelNames(server, editor, status);
      }, "manage-models");
      manage.prepend(host.dom.icon("models", 16));
      actions.prepend(manage);
    }
    const commands = [
      ["new", "Connect a model", () => connectModel(server, content, refresh, clear)],
      ["play", "Test model", () => modelTest(server, content, status)],
      ["check", "Check features", () => checkModelFeatures(server, content, status)],
      ["overview", "Context window", () => modelWindowEditor(server, content, refresh)],
    ];
    if (server.user_added && !server.auth) {
      commands.push(["trash", "Remove server", () => {
        content.replaceChildren(actionForm([], "Remove server", async () => {
          const version = nextModelVersion(server.name);
          await change("model/server/disconnect", { name: server.name });
          clearModelFeatures();
          if (acceptModelDirectory(server.name, version)) {
            await refresh('Removed ' + server.title + '.', "", null);
          }
        }, clear, "Remove " + server.title + "?"));
      }]);
    }
    for (const [glyph, name, run] of commands) {
      const control = actionButton(name, () => {
        if (editor.querySelector(".model-manager")) dismiss();
        run();
      });
      control.prepend(host.dom.icon(glyph, 16));
      options.append(control);
    }
    tools.append(options, content);
    host.layout.bindFold(tools, "model-tools", server.key_state !== "missing");
    panel.append(tools);
  }

  host.account("model", { connection, panel: modelPanel });
  host.models.welcome = listed => welcome(host, listed, oauthActions);

}

function hasDirectoryWindow(row, id) {
  return row.id === id && (row.context_window || row.context_reported_on_load);
}

function remoteServer(host, editor, back, connected, makeDefault = false) {
  const { inputField, actionForm, suggest, el } = host.dom;
  const { look, change } = host.api;
  const [addressField, address] = inputField("SSH host or API URL", "url");
  address.placeholder = "ssh://studio  or  http://studio.lan:8080";
  const [keyField, key] = inputField("API key · optional", "password", false);
  const form = actionForm([addressField, keyField], "Find models", async () => {
    const url = address.value.trim();
    const route = { url, key: key.value.trim() };
    const listed = await look("model/server/probe", route);
    if (!form.isConnected || address.value.trim() !== url || key.value.trim() !== route.key) return;
    const [nameField, name] = inputField("Server name");
    name.pattern = "[a-z0-9_\\-]+";
    name.value = new URL(url).hostname.split(".")[0].toLowerCase().replace(/[^a-z0-9_-]/g, "") || "remote";
    const [modelField, model] = inputField("Model");
    const [limitField, limit] = inputField("Context window in tokens", "number", false);
    const models = listed.models;
    suggest(model, models.map(row => row.id));
    model.value = models[0]?.id || "";
    limit.min = "1";
    function windowHint() {
      const row = models.find(item => item.id === model.value.trim());
      limitField.hidden = Boolean(row?.context_window || row?.context_reported_on_load);
      limit.placeholder = "Automatic if reported by the server";
      limit.value = "";
    }
    model.addEventListener("input", windowHint);
    windowHint();
    const pick = actionForm([el("p", "sub model-server-url", listed.url), nameField, modelField, limitField],
      "Test and connect", async () => {
        const values = {
          url: listed.url, key: route.key, name: name.value.trim(), model: model.value.trim(),
          default: makeDefault,
        };
        if (limit.value) values.context_window = Number(limit.value);
        const catalog = await look("model/server/list");
        if (!pick.isConnected) return;
        if (catalog.servers.some(row => row.name === values.name)) {
          throw new Error("That server name is in use. Choose a different one.");
        }
        const reply = await change("model/server/connect", values);
        key.value = route.key = "";
        host.models.clearModelFeatures();
        host.models.acceptModelDirectory(values.name, host.models.nextModelVersion(values.name));
        await connected(reply, values.name);
      }, () => { editor.replaceChildren(form); address.focus(); },
      "A short test request verifies the model before saving. The provider may charge for it.");
    editor.replaceChildren(pick);
    model.focus();
    model.select();
  }, back, "Use a trusted SSH alias with key-based sign-in, or a LAN URL. For a custom model port use ssh://studio/8080.");
  editor.replaceChildren(form);
  address.focus();
}

// The empty conversation is the card. Opening Connections, picking a project
// and composing a draft all remain possible during first use.
function welcome(host, initial, oauthActions) {
  if (!["no_usable_route", "routes_without_default"].includes(initial.readiness)) return;
  const { $, el, icon, actionButton, actionForm, inputField, suggest } = host.dom;
  const { look, change } = host.api;
  const draft = host.dom.state.newSession;
  const card = el("section", "welcome");
  card.id = "welcome";
  card.setAttribute("aria-label", "Welcome to ZERO");
  document.querySelector(".start-here").append(card);
  const body = el("div", "welcome-options");
  const status = el("div", "sub");
  status.setAttribute("role", "status");
  let listed = initial;
  let version = 0;

  function display(title, message = "", ...items) {
    version++;
    status.textContent = message;
    body.replaceChildren(...items);
    card.replaceChildren(el("h2", null, title), status, body);
  }

  function choice(label, glyph, pick) {
    const button = actionButton(label, pick);
    button.prepend(icon(glyph));
    return button;
  }

  async function finishDetection(current) {
    for (const ms of [120, 300, 500, 800]) {
      await new Promise(done => setTimeout(done, ms));
      if (!card.isConnected || current !== version) return;
      const result = await look("model/server/list");
      if (!card.isConnected || current !== version) return;
      if (result.readiness === "ready" && result.default) {
        card.remove();
        host.dom.state.hello.model = result.default;
        await host.models.connected({ model: result.default }, draft);
        return;
      }
      listed = result;
      if (!listed.discovering) return home();
    }
  }

  function home() {
    const routes = kind => listed.servers.filter(row => row.setup === kind);
    const available = routes("connected");
    display("Welcome to ZERO", available.length
      ? "Choose a connection to set your first model." : "Connect a model to start chatting.");
    if (listed.discovering) finishDetection(version).catch(() => {});
    for (const server of available) {
      body.append(choice(server.title, "check", () => discover(server)));
    }
    for (const server of routes("sign_in")) {
      const actions = el("div", "model-actions");
      const editor = el("div");
      body.append(actions, editor);
      oauthActions(server, actions, editor, async (message, error) => {
        const current = version;
        const fresh = await look("model/server/list");
        if (current !== version || !card.isConnected) return;
        listed = fresh;
        const row = fresh.servers.find(item => item.name === server.name);
        if (row?.setup === "connected") return discover(row);
        home();
        if (error || message) status.textContent = error || message;
      }, true);
      if (actions.firstElementChild?.tagName === "BUTTON") actions.firstElementChild.prepend(icon("accounts"));
    }
    const keys = routes("api_key");
    if (keys.length) body.append(choice("Paste an API key", "key", () => paste(keys)));
    body.append(choice("Remote server · SSH or LAN", "link", () => {
      const editor = el("div", "model-server-editor");
      display("Remote server", "", editor);
      remoteServer(host, editor, home, async reply => {
        card.remove();
        await host.models.connected(reply, draft);
      }, true);
    }));
    const local = routes("local");
    if (local.length) {
      body.append(el("p", "sub", `Detected automatically when running · ${local.map(row => row.title).join(" · ")}`));
    }
    const more = el("div", "welcome-more");
    more.append(actionButton("More connections", () => host.openSettings("Connections")
      .catch(error => { status.textContent = error.message; }), "ghost"),
      actionButton("Later", () => { card.remove(); $("text").focus(); }, "ghost"));
    body.append(more);
  }

  function paste(keys) {
    const server = el("select");
    const field = el("label", null, "Model server");
    field.append(server);
    for (const row of keys) server.add(new Option(row.title, row.name));
    const [keyField, key] = inputField("API key", "password");
    const update = () => {
      key.value = "";
      status.textContent = keys[server.selectedIndex].url;
    };
    server.addEventListener("change", update);
    const form = actionForm([field, keyField], "Find models", () => {
      const chosen = keys[server.selectedIndex];
      return discover(chosen, key.value.trim());
    }, home);
    display("Connect with a key", "", form);
    update();
    key.focus();
  }

  async function discover(server, key) {
    const route = { name: server.name };
    if (key != null) {
      if (!key) throw new Error("Enter the API key.");
      Object.assign(route, { key, url: server.url });
    }
    display(server.title, "Looking for available models…", actionButton("Back", home, "ghost"));
    const current = version;
    let options = [], warning;
    try {
      const reply = await look("model/server/probe", route);
      options = reply.models;
      if (key) route.url = reply.url;
    } catch (error) {
      warning = error.message;
    }
    if (current !== version || !card.isConnected) return;
    const [modelField, model] = inputField("Model");
    const [contextField, context] = inputField("Context window in tokens", "number", false);
    context.min = "1";
    const reset = () => {
      contextField.hidden = true;
      context.required = false;
      context.value = "";
    };
    reset();
    model.addEventListener("input", reset);
    const shortlist = options.filter(row => row.in_picker);
    suggest(model, options.map(row => row.id), (shortlist.length ? shortlist : options).map(row => row.id));
    model.value = options.find(row => row.recommended)?.id || "";
    model.placeholder = "Choose or enter a model ID";
    const form = actionForm([modelField, contextField], "Test and start", async () => {
      const id = model.value.trim();
      const values = { ...route, model: id, default: true };
      if (contextField.hidden && !options.some(row => hasDirectoryWindow(row, id))) {
        const found = await look("model/window", { name: server.name, model: id });
        if (!form.isConnected || id !== model.value.trim()) return;
        if (found.context_window == null) {
          contextField.hidden = false;
          context.required = true;
          context.focus();
          return;
        }
      }
      if (context.value) values.context_window = Number(context.value);
      for (const field of form.elements) field.disabled = true;
      let connected;
      try {
        connected = await change("model/server/connect", values);
      } finally {
        for (const field of form.elements) field.disabled = false;
      }
      host.models.clearModelFeatures();
      host.models.acceptModelDirectory(server.name, host.models.nextModelVersion(server.name));
      card.remove();
      await host.models.connected(connected, draft);
    }, home, "A short test request may incur a charge. Success saves this as your default.");
    display(server.title, warning || (options.length ? "" : "No models were listed. You can enter an ID."), form);
    model.focus();
    model.select();
  }

  home();
}
