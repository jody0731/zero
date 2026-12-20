/* Browse orchestration skills locally. Only the chosen skill enters the chat. */
import { change, look } from "./api.js";
import { actionDialog, el } from "./dom.js";

const origins = { builtin: "Built in", project: "Project", zero: "My skills", user: "Shared skills" };

function field(parent, title, tag, value, name) {
  const label = el("label", "", title);
  const input = el(tag);
  input.name = name;
  input.value = value;
  input.required = true;
  label.append(input);
  parent.append(label);
  return input;
}

export function orchestrationDialog(workspace, start) {
  const dialog = actionDialog("Orchestration");
  dialog.classList.add("orchestration-skills");
  const path = el("div", "sub", workspace);
  const content = el("div");
  const status = el("p", "sub", "Loading orchestration skills…");
  status.setAttribute("role", "status");
  dialog.append(path, content, status);
  let generation = 0;
  let task = "";

  function fail(error) {
    status.className = "error";
    status.textContent = error.message;
  }

  async function browse(name) {
    const version = ++generation;
    status.textContent = "";
    try {
      const reply = await look("skills/orchestration/list", { workspace, name });
      if (!dialog.isConnected || generation !== version) return;
      const rows = reply.skills;
      const row = rows.find(item => item.name === name);
      if (!row && rows.length) return browse(rows[0].name);
      if (!row) throw new Error("No orchestration skills in this folder.");
      const list = el("nav");
      list.setAttribute("aria-label", "Orchestration skills");
      for (const item of rows) {
        const choose = el("button", "ghost", "/" + item.name);
        choose.append(el("span", "sub", origins[item.found_in]));
        choose.setAttribute("aria-pressed", String(item === row));
        choose.onclick = () => browse(item.name);
        list.append(choose);
      }
      const info = el("div", "skill-info");
      const preview = el("details");
      preview.append(el("summary", null, "Instructions"), el("pre", null, row.instructions));
      const edit = el("button", "ghost", "Edit or fork");
      edit.onclick = () => editor(row);
      info.append(el("h3", null, row.description), preview, edit);
      const form = el("form");
      const goal = field(form, "What should the lead agent do?", "textarea", task, "goal");
      goal.rows = 3;
      goal.oninput = () => { task = goal.value; };
      const launch = el("button", "primary", "Start session");
      form.append(launch);
      form.onsubmit = event => {
        event.preventDefault();
        if (!goal.value.trim()) return goal.focus();
        dialog.close();
        start("/" + row.name + " " + goal.value.trim());
      };
      content.replaceChildren(list, info, form);
    } catch (error) {
      if (version === generation) fail(error);
    }
  }

  function editor(row) {
    generation++;
    const form = el("form");
    const name = field(form, "Name · change to fork", "input", row.name, "name");
    const scope = field(form, "Save in", "select", "", "scope");
    scope.append(new Option(origins.zero, "user"), new Option(origins.project, "project"));
    if (row.found_in === "project") scope.value = "project";
    const description = field(form, "Description", "input", row.description, "description");
    const body = field(form, "Instructions", "textarea", row.instructions, "instructions");
    const cancel = el("button", "ghost", "Cancel");
    const save = el("button", "primary", "Save skill");
    cancel.type = "button";
    cancel.onclick = () => browse(row.name);
    form.append(cancel, save);
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled) return;
      save.disabled = cancel.disabled = true;
      try {
        const owned = row.found_in === (scope.value === "project" ? "project" : "zero");
        const result = await change("skills/orchestration/save", {
          workspace, scope: scope.value, name: name.value.trim(),
          description: description.value, instructions: body.value,
          revision: owned && row.name === name.value.trim() ? row.revision : "",
        });
        await browse(result.name);
      } catch (error) {
        fail(error);
      } finally {
        save.disabled = cancel.disabled = false;
      }
    };
    content.replaceChildren(form);
    body.focus();
  }
  browse();
}
