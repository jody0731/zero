/* Designing and launching are full-window activities. Live work stays in the session. */

import { bindFold } from "./layout.js";
import { change } from "./api.js";
import { $, el, rowOf, segments, state } from "./dom.js";
import { fieldsOf } from "./entries.js";
import { chooseWorkspace } from "./folders.js";
import { icon } from "./icons.js";
import { actionButton as button, notify } from "./controls.js";

const scopes = { user: "Global", project: "Project", builtin: "Built-in" };
const briefs = new Map();
const argumentsByVersion = new Map();
let hooks;
let workshop;

export function initWorkschemes(callbacks) {
  hooks = callbacks;
}

export function savedDesign(record) {
  const fields = fieldsOf(record);
  const item = fields.fields?.saved_workscheme;
  if (!item) return;
  const workspace = rowOf(state.open)?.workspace;
  const card = el("div", "saved-design");
  const review = button("Inspect and run", () => {
    openWorkschemes(workspace, "", item).catch(error => notify(error.message));
  });
  card.append(icon("orchestration", 20), el("strong", null, item.name), el("span", "sub", scopes[item.scope]), review);
  return card;
}

function field(label, control) {
  const node = el("label", "workshop-field");
  node.append(el("span", null, label), control);
  return node;
}

function defaults() {
  const row = state.newSession || rowOf(state.open);
  const settings = state.runsWith || row || {};
  return {
    workspace: row?.workspace || state.launch.workspace || state.projects[0]?.root || "",
    mode: "workspace",
    network: settings.network || state.hello.network,
    model: settings.model || state.hello.model,
    effort: settings.thinking_effort,
  };
}

function typedField(name, schema, required) {
  const type = schema.type;
  const lines = type === "array" && schema.items?.type === "string" && !schema.enum;
  let control;
  if (type === "boolean" || Array.isArray(schema.enum)) {
    control = el("select");
    control.append(new Option("Choose…", ""));
    for (const value of schema.enum || [true, false]) {
      const label = typeof value === "boolean" ? (value ? "Yes" : "No") : String(value);
      control.append(new Option(label, JSON.stringify(value)));
    }
  } else if (type === "number" || type === "integer") {
    control = el("input");
    control.type = "number";
    control.step = type === "integer" ? "1" : "any";
    if (schema.minimum != null) control.min = schema.minimum;
    if (schema.maximum != null) control.max = schema.maximum;
  } else {
    control = el("textarea");
    control.rows = 2;
    if (lines) control.placeholder = "One per line";
    else if (type === "array") control.placeholder = '["First", "Second"]';
    else if (type !== "string") control.placeholder = "JSON";
  }
  const plain = type === "string" && !schema.enum;
  control.required = required;
  control.dataset.argument = name;
  if (schema.default !== undefined) {
    control.value = lines && Array.isArray(schema.default) ? schema.default.join("\n")
      : plain ? schema.default : JSON.stringify(schema.default);
  }
  const label = field(schema.title || name.replaceAll("_", " "), control);
  if (!required) label.firstChild.append(el("small", "sub", "Optional"));
  const hint = [schema.description];
  if (lines) hint.push(schema.minItems > 1 ? "At least " + schema.minItems + ", one per line." : "One per line.");
  else if (type === "array") hint.push("Enter a JSON array.");
  else if (type === "object") hint.push("Enter a JSON object.");
  if (hint.some(Boolean)) label.append(el("small", "sub", hint.filter(Boolean).join(" ")));
  return {
    label,
    read() {
      if (control.value === "") return [];
      if (lines) return [[name, control.value.split("\n").filter(value => value.trim())]];
      try {
        return [[name, plain ? control.value : JSON.parse(control.value)]];
      } catch {
        throw new Error("Check the JSON for " + name + ".");
      }
    },
  };
}

function argumentsForm(form, item, key) {
  const schema = item.args_schema || {};
  const fields = Object.entries(schema.properties || {}).map(([key, definition]) =>
    typedField(key, definition || {}, Array.isArray(schema.required) && schema.required.includes(key)));
  const inputs = el("fieldset", "workshop-inputs");
  inputs.append(...fields.map(({ label }) => label));
  const raw = el("textarea");
  raw.rows = 5;
  raw.placeholder = '{}';
  raw.dataset.workschemeArgs = item.name;
  const extra = field(fields.length ? "Additional arguments (JSON)" : "Arguments (JSON)", raw);
  if (fields.length) form.append(inputs);
  if (schema.additionalProperties !== false) {
    const advanced = bindFold(el("details", "settings-fold"), "additional-arguments");
    advanced.append(el("summary", null, fields.length ? "Additional arguments" : "Optional arguments"), extra);
    form.append(advanced);
  }
  const controls = [...form.querySelectorAll("[data-argument]"), raw];
  const values = argumentsByVersion.get(key);
  if (values) controls.forEach((control, index) => { control.value = values[index]; });
  form.addEventListener("input", () => argumentsByVersion.set(key, controls.map(control => control.value)));
  return () => {
    const parameters = Object.fromEntries(fields.flatMap(({ read }) => read()));
    const supplied = raw.value.trim() ? JSON.parse(raw.value) : {};
    if (!supplied || typeof supplied !== "object" || Array.isArray(supplied)) {
      throw new Error("Arguments must be a JSON object.");
    }
    for (const key of Object.keys(supplied)) {
      if (Object.hasOwn(parameters, key)) throw new Error("Supply " + key + " only once.");
    }
    return { ...supplied, ...parameters };
  };
}

function catalogKey(item) {
  return item.scope + "/" + item.name;
}

function displayName(item) {
  if (item.scope !== "builtin") return item.name;
  if (item.name === "best_of_n") return "Best of N";
  return item.name[0].toUpperCase() + item.name.slice(1).replaceAll("_", " ");
}

class Workshop {
  constructor(workspace) {
    this.workspace = workspace;
    this.root = el("dialog", "workshop");
    this.root.id = "orchestration-studio";
    this.root.setAttribute("aria-label", "Orchestration");
    this.root.addEventListener("close", () => {
      this.revision++;
      this.root.remove();
      if (workshop === this) workshop = null;
    });
    this.list = el("nav", "armory");
    this.list.setAttribute("aria-label", "Orchestration library");
    this.detail = el("section", "workshop-detail");
    this.status = el("p", "workshop-status");
    this.status.setAttribute("role", "status");
    this.revision = 0;
    this.submitting = false;

    this.sidebar = el("aside", "workshop-rail");
    const create = button("Create with agent", () => this.design(), "primary");
    create.prepend(icon("new"));
    this.search = el("input");
    this.search.type = "search";
    this.search.placeholder = "Find an orchestration";
    this.search.setAttribute("aria-label", "Find an orchestration");
    this.search.addEventListener("input", () => this.browse());
    this.library = button("Library", () => {
      const open = this.library.getAttribute("aria-expanded") !== "true";
      this.library.setAttribute("aria-expanded", String(open));
      if (open) this.search.focus();
    }, "library-toggle");
    this.list.id = "orchestration-library";
    this.library.setAttribute("aria-controls", this.list.id);
    this.library.setAttribute("aria-expanded", "false");
    this.library.prepend(icon("search", 16));
    this.root.addEventListener("cancel", event => {
      if (this.library.offsetWidth && this.library.getAttribute("aria-expanded") === "true") {
        event.preventDefault();
        this.library.setAttribute("aria-expanded", "false");
        this.library.focus();
      }
    });
    const tip = el("p", "sub library-hint", "For a one-off task, ask your agent to coordinate the work in chat.");
    this.sidebar.append(create, this.library, this.search, this.list, tip);

    const header = el("header", "workshop-head");
    const back = button("Back", () => this.root.close(), "ghost");
    back.prepend(icon("back"));
    header.append(back, el("strong", null, "Orchestration library"));
    this.main = el("div", "workshop-main");
    this.main.append(this.workspaceForm(), this.status, this.detail);
    this.root.append(header, this.sidebar, this.main);
  }

  workspaceForm() {
    const form = el("form", "workshop-location");
    const input = el("input");
    input.id = "workscheme-workspace";
    input.value = this.workspace;
    input.placeholder = "Workspace folder";
    input.setAttribute("aria-label", "Workspace");
    input.addEventListener("input", () => {
      this.detail.inert = input.value.trim() !== this.workspace;
      this.status.textContent = this.detail.inert ? "Refresh to use this folder." : "";
    });
    const refresh = el("button", null, "Refresh");
    refresh.type = "submit";
    this.input = input;
    if (state.projects.length) {
      const projects = el("select");
      projects.setAttribute("aria-label", "Project workspace");
      projects.append(new Option("Choose project", ""));
      for (const project of state.projects) projects.append(new Option(project.name, project.root));
      const markProject = () => {
        projects.value = state.projects.find(project => project.root === input.value.trim())?.root || "";
      };
      markProject();
      input.addEventListener("input", markProject);
      form.addEventListener("submit", markProject);
      projects.addEventListener("change", () => {
        if (!projects.value) {
          markProject();
          input.focus();
          input.select();
          return;
        }
        input.value = projects.value;
        form.requestSubmit();
      });
      form.append(projects);
    }
    const browse = button("Browse…", () => chooseWorkspace(input.value.trim(), folder => {
      input.value = folder;
      form.requestSubmit();
    }));
    form.append(input, browse, refresh);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const next = input.value.trim();
      this.workspace = next;
      this.detail.inert = false;
      this.load(this.selected);
    });
    return form;
  }

  location() {
    return this.workspace ? { workspace: this.workspace } : {};
  }

  async load(selected = null) {
    const revision = ++this.revision;
    this.status.textContent = "Loading orchestrations…";
    this.detail.inert = true;
    this.sidebar.inert = true;
    try {
      // Explicit scope preserves access to a built-in shadowed by a local file.
      const groups = await Promise.all(Object.keys(scopes).filter(scope =>
        scope !== "project" || this.workspace).map(scope =>
        change("workscheme/catalog", { action: "list", scope, ...this.location() })));
      if (revision !== this.revision) return;
      this.items = groups.flatMap(group => group.workschemes);
      this.status.textContent = "";
      this.browse(selected);
    } catch (error) {
      if (revision !== this.revision) return;
      this.items = [];
      this.list.replaceChildren();
      this.detail.replaceChildren();
      this.status.textContent = error.message;
    } finally {
      if (revision === this.revision) {
        this.sidebar.inert = false;
        this.detail.inert = this.input.value.trim() !== this.workspace;
      }
    }
  }

  browse(key) {
    this.list.replaceChildren();
    const query = this.search.value.trim().toLowerCase();
    const matches = (this.items || []).filter(item =>
      item.name.toLowerCase().includes(query) || displayName(item).toLowerCase().includes(query));
    for (const [scope, label] of Object.entries(scopes)) {
      const group = matches.filter(item => item.scope === scope);
      if (!group.length) continue;
      this.list.append(el("h3", null, label));
      for (const item of group) {
        const pick = button(displayName(item), () => this.inspect(item));
        pick.title = item.description || item.name;
        pick.prepend(icon("orchestration", 16));
        pick.dataset.workscheme = item.name;
        pick.dataset.workschemeScope = scope;
        pick.dataset.workschemeTrusted = String(item.trusted);
        pick.dataset.key = catalogKey(item);
        this.list.append(pick);
      }
    }
    if (!matches.length) this.list.append(el("p", "sub", "No matches"));
    if (key !== undefined) {
      const target = matches.find(item => catalogKey(item) === key);
      const first = target || matches.find(item => item.scope !== "project") || matches[0];
      if (first) this.inspect(first);
      else this.detail.replaceChildren(el("p", "sub", "Choose a different search or create an orchestration."));
    } else this.highlight();
  }

  highlight() {
    for (const pick of this.list.querySelectorAll("button")) {
      pick.setAttribute("aria-current", String(pick.dataset.key === this.selected));
    }
  }

  render() {
    const route = this.detail.querySelector(".design-route");
    if (route) {
      const { model, mode, network } = defaults();
      route.textContent = [model, mode, network && "network " + network].filter(Boolean).join(" · ");
    }
  }

  showForm(form) {
    this.main.scrollTop = 0;
    this.detail.replaceChildren(form);
    if (this.library.getAttribute("aria-expanded") === "true") {
      this.library.setAttribute("aria-expanded", "false");
      if (this.library.offsetWidth) this.library.focus();
    }
  }

  design(example = null) {
    this.selected = null;
    this.highlight();
    const form = el("form", "workshop-design");
    const brief = el("textarea");
    const key = JSON.stringify([this.workspace, example ? catalogKey(example) : "new"]);
    brief.value = briefs.get(key) || "";
    brief.addEventListener("input", () => {
      if (brief.value) briefs.set(key, brief.value);
      else briefs.delete(key);
    });
    brief.rows = 5;
    brief.required = true;
    brief.setAttribute("aria-label", "Design brief");
    brief.placeholder = "Review each change with two independent readers, then ask me about disagreements…";
    const folder = this.workspace;
    const send = el("button", "primary", "Start design session");
    send.type = "submit";
    const actions = el("div", "workshop-actions");
    if (example) actions.append(button("Cancel", () => this.inspect(example)));
    actions.append(send);
    const route = el("p", "sub design-route");
    const destination = el("div", "design-destination");
    const facts = el("p", "sub");
    let scope = "user";
    function choose(next) {
      scope = next;
      const choices = segments("Save to", [["user", "Global library"], ["project", "This project"]], scope,
        value => { choose(value); destination.querySelector("[aria-pressed=true]").focus(); });
      destination.replaceChildren(el("span", null, "Save to"), choices);
      facts.textContent = scope === "user"
        ? "Available in every workspace. Your project files stay untouched."
        : "Creates a Python file in .zero/workschemes/ in this folder. Each version needs trust before running.";
    }
    choose(scope);
    form.append(el("div", "workshop-emblem"), el("h2", null,
      example ? "Adapt " + displayName(example) : "What should your agents do together?"),
      el("p", null, "Design a reusable workflow in a separate chat. You review the Python source before saving."),
      brief, destination, facts, actions, route);
    form.firstChild.append(icon("orchestration", 26));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!folder || /^(?:[a-z]:)?[\\/]$/i.test(folder)) {
        this.status.textContent = "Choose a workspace folder below the filesystem root.";
        this.input.focus();
        return;
      }
      const text = brief.value;
      this.submit("workscheme/design", {
        ...defaults(), workspace: folder, source: "web", text: text.trim(), save_scope: scope,
        ...(example ? { name: example.name, scope: example.scope } : {}),
      }, send, () => {
        if (briefs.get(key) === text) briefs.delete(key);
      });
    });
    this.showForm(form);
    this.render();
  }

  inspect(item) {
    this.selected = catalogKey(item);
    this.highlight();
    const location = this.location();
    const target = { name: item.name, scope: item.scope, ...location };
    const form = el("form", "workshop-run");
    const version = el("p", "sub", scopes[item.scope] + " · " +
      (item.trusted ? "Trusted" : "Approval required") + " · " + item.sha256.slice(0, 12));
    version.title = item.path + "\nSHA-256 " + item.sha256;
    const actions = el("div", "workshop-actions");
    const inspect = button("Inspect code", async () => {
      if (code.childElementCount) {
        code.hidden = !code.hidden;
      } else {
        inspect.disabled = true;
        try {
          const { workscheme } = await change("workscheme/catalog", { action: "read", ...target });
          if (item.sha256 !== workscheme.sha256) throw new Error("Version changed. Refresh to inspect it.");
          const source = el("pre", null, workscheme.source);
          source.tabIndex = 0;
          code.append(el("p", "sub", item.path), source);
          code.hidden = false;
        } catch (error) {
          if (form.isConnected) this.status.textContent = error.message;
        } finally { inspect.disabled = false; }
      }
      inspect.textContent = code.hidden ? "Inspect code" : "Hide code";
      inspect.setAttribute("aria-expanded", String(!code.hidden));
    });
    const code = el("div", "workshop-code");
    code.hidden = true;
    actions.append(inspect, button("Adapt with agent", () => this.design(item)));
    form.append(version, el("h2", null, displayName(item)), el("p", null, item.description), actions, code);
    const key = JSON.stringify([this.workspace, this.selected, item.sha256]);
    const parse = argumentsForm(form, item, key);
    const run = el("button", "primary", item.trusted ? "Run" : "Review and run");
    run.type = "submit";
    form.append(run);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      try {
        const draft = argumentsByVersion.get(key);
        this.submit("workscheme/run", {
          ...target, expected_sha256: item.sha256, args: parse(), wait_seconds: 0,
        }, run, () => {
          if (argumentsByVersion.get(key) === draft) argumentsByVersion.delete(key);
        });
      } catch (error) {
        this.status.textContent = error.message;
      }
    });
    this.showForm(form);
  }

  async submit(message, fields, control, clearDraft) {
    if (this.submitting) return;
    this.submitting = control.disabled = true;
    this.main.inert = true;
    this.sidebar.inert = true;
    this.status.textContent = "";
    try {
      const result = await change(message, fields);
      const id = result.session || result.receipt.agent_id;
      clearDraft();
      await hooks.refreshSessions();
      if (workshop !== this || !this.root.open) return;
      this.root.close();
      hooks.panels.setMode("drawer");
      hooks.panels.open(message === "workscheme/design" ? "overview" : "orchestration");
      await hooks.openSession(id);
      if (state.open === id && message === "workscheme/design") $("text").focus();
    } catch (error) {
      if (this.root.open) this.status.textContent = error.message;
      else notify(error.message);
    } finally {
      this.submitting = control.disabled = false;
      this.main.inert = false;
      this.sidebar.inert = false;
    }
  }
}

export async function openWorkschemes(initialWorkspace = null, filterName = "", saved = null) {
  if (workshop?.root.open) return;
  const studio = workshop = new Workshop(initialWorkspace ?? defaults().workspace);
  studio.search.value = filterName;
  document.body.append(studio.root);
  studio.root.showModal();
  await studio.load(saved ? catalogKey(saved) : null);
  if (saved && studio.items) {
    const current = studio.items.find(item => catalogKey(item) === catalogKey(saved));
    if (!current) studio.status.textContent = "This design is no longer in the library.";
    else if (current.sha256 !== saved.sha256) {
      studio.status.textContent = "The saved version has changed. You’re viewing the current file.";
    }
  }
}
