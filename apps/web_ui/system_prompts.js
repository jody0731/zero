/* A local, revision-checked editor. Preview always uses the saved opening. */
import { change, look } from "./api.js";
import { actionButton, confirmAction, notify } from "./controls.js";
import { diffBlock, el, rowOf, segments, state } from "./dom.js";

const sections = [
  ["Files", "SOUL.md & ZERO.md"], ["System", "System"], ["Tools", "Tools"],
  ["Notices", "Notices"], ["Preview", "Live Preview"],
];
const files = { soul: "SOUL.md", user: "User ZERO.md", project: "Project ZERO.md" };
const title = row => row.zone === "Files" ? files[row.block]
  : row.purpose ? row.block + " · first-use template" : row.block.replaceAll("_", " ");

export function editingPrompts() {
  return state.settingsView === "System Prompts" && Boolean(document.querySelector(".prompt-studio[data-editing=true]"));
}

export function canLeavePrompts() {
  if (!editingPrompts()) return true;
  document.querySelector(".prompt-studio textarea")?.focus();
  notify("Save or discard this edit first.");
  return false;
}

function details(label, text) {
  const view = el("details");
  view.append(el("summary", null, label), el("pre", null, text));
  return view;
}

export async function renderPrompts(body) {
  const context = state.open && !state.newSession ? {session: state.open} : {};
  const row = state.newSession || rowOf(state.open);
  if (!context.session && row?.workspace) context.workspace = row.workspace;
  const root = el("div", "prompt-studio");
  const tabs = el("div");
  const page = el("div", "studio-page");
  const status = el("div", "sub");
  status.setAttribute("role", "status");
  root.append(tabs, page, status);
  body.replaceChildren(root);
  const current = version => root.isConnected && version === generation;
  let generation = 0;
  let blocks = [];
  let active;
  let search = "";
  let timer;

  function fail(error) {
    status.className = "error";
    status.textContent = error.message;
  }

  async function load(zone, id) {
    const version = ++generation;
    status.textContent = "Reading System Prompts…";
    try {
      const reply = await look("prompts/list", context);
      if (!current(version)) return;
      blocks = reply.blocks;
      select(zone, id);
    } catch (error) {
      if (current(version)) fail(error);
    }
  }

  async function preview() {
    const version = ++generation;
    page.className = "studio-preview";
    page.replaceChildren();
    status.textContent = "Assembling the opening…";
    try {
      const route = {};
      if (!context.session) {
        for (const key of ["model", "mode", "network"]) if (row?.[key]) route[key] = row[key];
      }
      const {preview: p} = await look("prompts/render", {...context, ...route});
      if (!current(version)) return;
      status.textContent = "";
      page.append(el("h3", null, p.model), el("p", "sub", p.workspace),
        el("p", "sub", "Next opening · " + p.count_method + " · no model request"),
        details("System · ≈ " + p.system_tokens.toLocaleString() + " tokens", p.system),
        details("Tools · ≈ " + p.tool_tokens.toLocaleString() + " tokens", JSON.stringify(p.tools, null, 2)));
      page.querySelector("details").open = true;
    } catch (error) {
      if (current(version)) fail(error);
    }
  }

  function select(zone, id) {
    if (!canLeavePrompts()) return;
    clearTimeout(timer);
    tabs.replaceChildren(segments("System Prompts sections", sections, zone, next => {
      if (canLeavePrompts()) { search = ""; select(next); }
    }));
    if (zone === "Preview") return preview();
    const list = el("div", "studio-list");
    const index = el("nav");
    index.setAttribute("aria-label", zone + " prompts");
    const editor = el("div", "studio-editor");
    page.className = "studio-page";
    page.replaceChildren(list, editor);
    const rows = blocks.filter(block => block.zone === zone);
    const filter = el("input");
    filter.type = "search";
    filter.placeholder = "Find a block";
    filter.setAttribute("aria-label", filter.placeholder);
    filter.value = search;
    filter.oninput = () => { search = filter.value; listRows(); };
    if (zone !== "Files") list.append(filter);
    list.append(index);

    function listRows() {
      index.replaceChildren();
      for (const item of rows) {
        const label = title(item);
        if (!(item.id + " " + label).toLowerCase().includes(search.toLowerCase().trim())) continue;
        const button = actionButton(label, () => choose(item), "ghost");
        button.title = item.path || item.id;
        button.dataset.prompt = item.id;
        button.setAttribute("aria-current", String(item.id === active));
        if (item.problem || item.drift || item.customized) {
          button.append(el("span", "studio-badge", item.problem ? "Check edit"
            : item.drift ? "Shipped text changed" : "Customized"));
        }
        index.append(button);
      }
      if (!index.childElementCount) index.append(el("p", "sub", "No matching blocks."));
    }

    async function choose(item) {
      if (!canLeavePrompts()) return;
      active = item.id;
      listRows();
      index.querySelector('[aria-current="true"]')?.scrollIntoView({block: "nearest"});
      editor.replaceChildren();
      const version = ++generation;
      status.textContent = "Loading…";
      try {
        const reply = await look("prompts/show", {...context, prompt: item.id});
        if (!current(version)) return;
        edit(reply.item, editor, version);
      } catch (error) {
        if (current(version)) fail(error);
      }
    }
    return choose(rows.find(item => item.id === id) || rows.find(item => item.id === "prompt.identity") || rows[0]);
  }

  function edit(item, editor, version) {
    const file = item.zone === "Files";
    const input = el("textarea");
    input.setAttribute("aria-label", "Edit " + item.id);
    input.value = item.source;
    input.spellcheck = false;
    const original = input.value;
    const diff = el("details", "studio-diff");
    const message = el("div", "sub");
    message.setAttribute("role", "status");
    const bar = el("div", "studio-actions");
    const save = actionButton("Save", () => submit("set"), "primary");
    const discard = actionButton("Discard", () => {
      input.value = original;
      changed();
    });
    const reset = actionButton("Reset to default", () => submit("reset"));
    const owner = actionButton("Reset " + item.owner + "…", async () => {
      const count = blocks.filter(row => row.owner === item.owner && row.customized).length;
      if (await confirmAction("Reset owner", "Restore all " + count + " edits in " + item.owner + "?")) {
        if (current(version)) submit("reset", item.owner);
      }
    });
    bar.append(save, discard, reset);
    if (!file && blocks.some(row => row.owner === item.owner && (row.customized || row.problem))) bar.append(owner);
    status.textContent = "";
    editor.append(el("h3", null, file ? title(item) : item.id));
    if (file) editor.append(el("span", "sub", item.path));
    if (item.purpose) editor.append(el("p", "sub", item.purpose));
    if (item.drift) editor.append(el("p", "studio-warning",
      "The shipped text changed since your edit. Compare versions before saving."));
    const chips = el("div", "studio-fields");
    for (const name of item.placeholders) {
      const tag = "{" + name + "}";
      const insert = actionButton(tag, () => {
        input.setRangeText(tag, input.selectionStart, input.selectionEnd, "end");
        input.focus();
        changed();
      });
      insert.title = "Insert " + tag;
      chips.append(insert);
    }
    editor.append(chips, input, message, bar, diff);
    if (!file) editor.append(details("Shipped text", item.default));

    let revision = 0;
    let saving = false;
    function validate(result) {
      const dirty = input.value !== original;
      message.className = result.problem ? "error" : "sub";
      message.textContent = result.problem || (dirty ? (item.purpose ? "Valid template" : "Valid · applies on the next turn")
        : item.customized ? "Customized" : file ? "Saved instructions" : "Shipped default");
      save.disabled = saving || !dirty || Boolean(result.problem);
      diff.hidden = !result.diff;
      diff.replaceChildren();
      if (result.diff) diff.append(el("summary", null, "Changes from default"), diffBlock(result.diff));
    }

    function changed() {
      const check = ++revision;
      clearTimeout(timer);
      const dirty = input.value !== original;
      root.dataset.editing = String(dirty);
      discard.hidden = !dirty;
      reset.disabled = dirty || !item.customized && !item.problem;
      owner.disabled = dirty;
      if (!dirty) return validate(item);
      save.disabled = true;
      message.className = "sub";
      message.textContent = "Checking…";
      diff.hidden = true;
      timer = setTimeout(async () => {
        try {
          const reply = await look("prompts/validate", {...context, prompt: item.id, text: input.value});
          if (current(version) && check === revision) validate(reply.item);
        } catch (error) {
          if (current(version) && check === revision) validate({problem: error.message});
        }
      }, 180);
    }

    async function submit(action, prompt = item.id) {
      if (saving) return;
      saving = true;
      root.dataset.editing = "true";
      input.disabled = true;
      for (const control of editor.querySelectorAll("button")) control.disabled = true;
      try {
        const fields = {...context, prompt, revision: item.revision};
        if (action === "set") fields.text = input.value;
        await change(fields.text === undefined ? "prompts/reset" : "prompts/set", fields);
        if (!current(version)) return;
        root.dataset.editing = "false";
        notify(item.purpose ? "First-use template saved" : "Saved · applies on the next turn");
        await load(item.zone, item.id);
      } catch (error) {
        saving = false;
        for (const control of editor.querySelectorAll("button")) control.disabled = false;
        input.disabled = false;
        root.dataset.editing = String(input.value !== original);
        save.disabled = input.value === original;
        message.className = "error";
        message.textContent = error.message;
      }
    }
    input.oninput = changed;
    input.onkeydown = event => {
      if ((event.ctrlKey || event.metaKey) && event.key === "s") {
        event.preventDefault();
        if (!save.disabled) save.click();
      }
    };
    changed();
  }
  return load("System");
}
