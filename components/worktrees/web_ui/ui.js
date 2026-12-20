/* Checkout, recorded file actions and Git comparisons. Authority and the
 * bytes to stage live on the server. Only unsaved editor drafts live here. */

// Textareas normalize all line breaks to LF. Retain the checkout's actual
// separators, including a mixed file's unchanged prefix and suffix.
function restoreLineBreaks(original, edited) {
  const separators = original.match(/\r\n?|\n/g);
  if (!separators) return edited;
  const lines = edited.split("\n");
  const shift = separators.length - (lines.length - 1);
  let suffix = lines.length;
  if (shift) {
    const previous = original.split(/\r\n?|\n/);
    while (suffix > 0 && suffix + shift > 0 && lines[suffix - 1] === previous[suffix + shift - 1]) {
      suffix--;
    }
  }
  return lines.map((line, index) => {
    if (index === lines.length - 1) return line;
    const source = index >= suffix ? index + shift : index;
    return line + (separators[source] ?? separators[0]);
  }).join("");
}

export function register(host) {
  const { look, change } = host.api;
  const { state, rowOf, el, icon, diffBlock, formatBytes } = host.dom;
  const entries = host.entries;
  const drafts = new Map();
  state.hasFileEdits = () => drafts.size > 0;
  let pane;

  function button(label, run, glyph = null) {
    const control = el("button", "file-button", label);
    control.type = "button";
    if (glyph) control.prepend(icon(glyph, 15));
    control.addEventListener("click", () => run(control));
    return control;
  }

  function select(label, choices, value, choose) {
    const input = el("select");
    input.setAttribute("aria-label", label);
    for (const [id, title] of choices) {
      const option = el("option", null, title);
      option.value = String(id);
      input.append(option);
    }
    input.value = String(value);
    input.addEventListener("change", () => choose(input.value));
    return input;
  }

  function feedback(target, text, failed = false) {
    target.notice.textContent = text;
    target.notice.className = failed ? "error" : "sub";
  }

  function dispatch(target, fields) {
    return { session: target.session, directory: target.directory, ...fields };
  }

  async function load(target, request, draw) {
    const version = ++target.version;
    feedback(target, "Loading…");
    try {
      const reply = await request();
      if (pane !== target || target.version !== version) return;
      feedback(target, "");
      draw(reply);
    } catch (error) {
      if (pane === target && target.version === version) feedback(target, error.message, true);
    }
  }

  function section(target, name) {
    target.version++;
    target.section = name;
    for (const tab of target.tabs.children) {
      tab.setAttribute("aria-pressed", String(tab.dataset.view === name));
    }
    target.nav.replaceChildren();
    target.content.replaceChildren();
    feedback(target, "");
  }

  function editor(target, file) {
    const header = el("div", "file-caption");
    const name = el("code", null, file.path);
    const info = el("span", "sub", formatBytes(file.size_bytes));
    header.append(name, info);
    const box = target.content;
    box.replaceChildren(header);
    if (file.data) {
      const image = el("img", "workspace-image");
      image.alt = file.path;
      image.src = "data:" + file.media_type + ";base64," + file.data;
      box.append(image);
      return;
    }
    if (file.text === undefined) {
      box.append(el("p", "sub", "Binary file · " + file.media_type));
      return;
    }
    const key = JSON.stringify([target.session, target.directory, file.path]);
    const pending = drafts.get(key);
    const text = el("textarea", "file-editor");
    text.spellcheck = false;
    text.autocapitalize = "off";
    text.wrap = "off";
    text.setAttribute("aria-label", "Edit " + file.path);
    text.value = pending?.value ?? file.text;
    const base = file.text.replace(/\r\n?/g, "\n");
    const stale = pending && pending.revision !== file.revision;
    const reload = button("Reload", async () => {
      if (drafts.has(key) && !await host.dom.confirmAction(
        "Discard edits", "Discard the unsaved edits to " + file.path + "?",
      )) return;
      drafts.delete(key);
      read(target, file.path);
    });
    const save = button("Save", async () => {
      if (save.disabled) return;
      const draft = drafts.get(key);
      if (!draft) return;
      save.disabled = text.readOnly = reload.disabled = true;
      const content = restoreLineBreaks(file.text, draft.value);
      try {
        const result = await change("workspace/save", dispatch(target, {
          path: file.path, revision: file.revision, text: content,
        }));
        if (drafts.get(key) === draft) drafts.delete(key);
        if (pane === target && box.contains(text)) {
          editor(target, { ...file, revision: result.revision, size_bytes: result.size_bytes, text: content });
          feedback(target, "Saved " + file.path);
        }
        if (state.open === target.session) host.refreshCheckout().catch(() => {});
      } catch (error) {
        if (pane === target && box.contains(text)) {
          feedback(target, error.message, true);
          save.disabled = text.readOnly = reload.disabled = false;
        }
      }
    });
    save.classList.add("primary");
    save.disabled = stale || text.value === base;
    if (stale) feedback(target, "This draft has a different revision on disk. Copy it before reloading.", true);
    text.addEventListener("input", () => {
      save.disabled = stale || text.value === base;
      if (text.value === base) drafts.delete(key);
      else drafts.set(key, { revision: pending?.revision ?? file.revision, value: text.value });
      if (!stale) feedback(target, save.disabled ? "" : "Unsaved edits");
    });
    text.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        save.click();
      }
    });
    header.append(reload, save);
    box.append(text);
  }

  function read(target, path) {
    load(target, () => look("workspace/read", dispatch(target, { path })),
      ({ file }) => editor(target, file));
  }

  function tree(target, path = "", after = "") {
    if (!after) section(target, "workspace");
    load(target, () => look("workspace/tree", dispatch(target, { path, after })), (reply) => {
      const parts = path ? path.split("/") : [];
      const crumbs = el("div", "file-crumbs");
      crumbs.append(button("Root", () => tree(target), "files"));
      parts.forEach((name, index) => {
        const folder = parts.slice(0, index + 1).join("/");
        crumbs.append(el("span", "sub", "/"), button(name, () => tree(target, folder)));
      });
      const list = el("div", "file-list");
      if (!reply.entries.length) list.append(el("p", "sub", "Empty folder"));
      if (after) list.append(button("First page", () => tree(target, path)));
      for (const item of reply.entries) {
        const full = path ? path + "/" + item.name : item.name;
        const open = button(item.name, () => {
          if (item.directory) tree(target, full);
          else read(target, full);
        }, item.directory ? "files" : "file");
        open.title = full;
        open.dataset.path = full;
        if (!item.directory) open.append(el("span", "sub", formatBytes(item.size_bytes)));
        list.append(open);
      }
      if (reply.next_after) list.append(button("Next page", () => tree(target, path, reply.next_after)));
      target.nav.replaceChildren(crumbs, list);
      if (!target.content.childElementCount) {
        const guide = el("div", "file-guide");
        guide.append(icon("files", 28), el("p", null, "Choose a file to preview or edit."));
        target.content.append(guide);
      }
    });
  }

  function fileArguments(raw) {
    try { return typeof raw === "string" ? JSON.parse(raw) : raw; }
    catch { return null; }
  }

  function recordedEdits(target, end) {
    const calls = new Map();
    const result = el("div", "turn-edits");
    let within = false;
    for (const record of state.records) {
      if (record.seq === end) break;
      if (entries.entryType(record) === "sessions/turn_end") {
        result.replaceChildren();
        calls.clear();
        within = false;
      }
      if (entries.isTurnStart(record)) within = true;
      if (!within) continue;
      for (const call of entries.toolCalls(record)) {
        if (["edit_file", "write_file"].includes(entries.callName(call))) {
          calls.set(entries.callId(call), call);
        }
      }
      if (entries.entryType(record) !== "tools/result") continue;
      const call = calls.get(entries.toolCallId(record));
      if (!call) continue;
      const args = fileArguments(entries.callArguments(call));
      if (!args?.path) continue;
      const details = host.layout.bindFold(el("details"), `edit:${target.session}:${record.seq}`);
      details.append(el("summary", null, entries.callName(call) + " · " + args.path));
      const output = entries.field(record, "result", "");
      details.append(el("p", "sub", output || "See the process timeline for this result."));
      if (typeof args.old_string === "string" && typeof args.new_string === "string") {
        const removed = args.old_string.split("\n").map((line) => "-" + line);
        const added = args.new_string.split("\n").map((line) => "+" + line);
        details.append(diffBlock([...removed, ...added].join("\n")));
      } else if (typeof args.content === "string") {
        details.append(el("pre", null, args.content));
      }
      result.append(details);
    }
    if (result.children.length) {
      result.prepend(el("h3", null, "Recorded file actions"));
      target.content.append(result);
    }
  }

  function comparison(target, view = "unstaged", turn, path, after = "") {
    const historic = ["turn", "since_turn"].includes(view);
    const turns = state.records.filter((row) => entries.entryType(row) === "sessions/turn_end"
      && entries.field(row, "git_state")?.head_sha).reverse();
    if (view === "turn" && !turns.some((row) => entries.field(row, "git_state").start_head_sha)) {
      view = "since_turn";
    }
    const choices = [["unstaged", "Working changes"], ["staged", "Staged changes"]];
    if (state.worktree) choices.push(["branch", "From worktree base"]);
    if (turns.length) choices.push(["since_turn", "Since turn"]);
    if (turns.some((row) => entries.field(row, "git_state").start_head_sha)) choices.push(["turn", "During turn"]);
    section(target, "changes");
    const nav = target.nav;
    const box = target.content;
    const bar = el("div", "file-crumbs");
    bar.append(select("Compare changes", choices, view, (next) => comparison(target, next)));
    if (historic) {
      const list = turns.filter((row) => view !== "turn" || entries.field(row, "git_state").start_head_sha);
      turn = turn || list[0]?.seq;
      bar.append(select("Recorded turn", list.map((row) => [
        row.seq, "#" + row.seq + " · " + new Date(row.time).toLocaleString(),
      ]), turn, (seq) => comparison(target, view, Number(seq))));
    }
    const refresh = button("", () => comparison(target, view, turn), "refresh");
    refresh.setAttribute("aria-label", "Refresh changes");
    bar.append(refresh);
    nav.append(bar);
    const args = { view, after };
    if (path) args.path = path;
    if (historic) args.turn_seq = turn;
    load(target, () => look("workspace/diff", dispatch(target, args)), ({ diff }) => {
      const list = el("div", "file-list");
      if (diff.revisions.length) {
        list.append(el("div", "sub revisions", diff.revisions.map((id) => id.slice(0, 10)).join(" → ")));
      }
      if (after) list.append(button("First page", () => comparison(target, view, turn)));
      for (const name of diff.files) {
        const open = button(name, () => comparison(target, view, turn, name, after), "diff");
        open.setAttribute("aria-pressed", String(name === diff.path));
        list.append(open);
      }
      if (diff.next_after) list.append(button("Next page", () =>
        comparison(target, view, turn, undefined, diff.next_after)));
      nav.append(list);
      if (view === "turn") {
        recordedEdits(target, turn);
        box.append(el("h3", null, "Committed changes"));
      }
      if (!diff.files.length) {
        box.append(el("p", "sub", "No changes in this comparison."));
        return;
      }
      const caption = el("div", "file-caption");
      caption.append(el("code", null, diff.path));
      box.append(caption, el("pre", "patch-header", diff.header));
      diff.hunks.forEach((chunk, index) => {
        const block = el("div", "hunk");
        const action = el("div", "file-caption");
        action.append(el("strong", null, "Hunk " + (index + 1)));
        if (diff.can_stage) {
          const stage = button(view === "staged" ? "Unstage hunk" : "Stage hunk", async () => {
            const controls = box.querySelectorAll("button");
            for (const node of controls) node.disabled = true;
            const version = target.version;
            try {
              await change("workspace/stage", dispatch(target, {
                path: diff.path, revision: diff.revision, view, hunk: index,
              }));
              if (pane === target && version === target.version) comparison(target, view);
              if (state.open === target.session) host.refreshCheckout().catch(() => {});
            } catch (error) {
              if (pane === target && version === target.version) feedback(target, error.message, true);
              for (const node of controls) node.disabled = false;
            }
          });
          action.append(stage);
        }
        block.append(action, diffBlock(chunk));
        box.append(block);
      });
    });
  }

  function artifacts(target, selected) {
    section(target, "artifacts");
    const items = entries.deliverables(state.records);
    const list = el("div", "file-list");
    target.nav.append(list);
    if (!items.length) {
      target.content.append(el("p", "sub", "Files delivered in this session appear here."));
      return;
    }
    const chosen = selected || items.at(-1);
    for (const item of items) {
      const open = button(item.name, () => artifacts(target, item), "file");
      open.setAttribute("aria-pressed", String((item.attachment_id || item.path)
        === (chosen.attachment_id || chosen.path)));
      list.append(open);
    }
    const card = host.registry.getEntry(entries.ATTACHMENT_TYPE)?.(chosen, {
      session: target.session, preview: true,
    });
    if (card) target.content.append(card);
    if (chosen.path) {
      const root = target.directory.replaceAll("\\", "/").replace(/\/?$/, "/");
      const path = chosen.path.replaceAll("\\", "/");
      const relative = path.startsWith(root) ? path.slice(root.length) : path;
      if (!/^([A-Za-z]:|\/)/.test(relative) && !relative.split("/").includes("..")) {
        target.content.append(button("Open workspace file", () => read(target, relative), "files"));
      }
    }
  }

  function setup(session, directory) {
    const root = el("div", "file-pane");
    const tabs = el("div", "file-tabs");
    const nav = el("div", "file-nav");
    const content = el("div", "file-content");
    const notice = el("div");
    notice.setAttribute("role", "status");
    const columns = el("div", "file-columns");
    columns.append(nav, content);
    root.append(tabs, notice, columns);
    const target = { root, tabs, nav, content, notice, session, directory, version: 0 };
    for (const [id, label, show] of [
      ["workspace", "Workspace", tree], ["changes", "Changes", comparison],
      ["artifacts", "Artifacts", artifacts],
    ]) {
      const tab = button(label, () => {
        host.layout.remember("files", id);
        show(target);
      });
      tab.dataset.view = id;
      tabs.append(tab);
    }
    root.showArtifact = (item) => artifacts(target, item);
    root.showChanges = () => comparison(target);
    return target;
  }

  function render() {
    const session = state.open;
    const directory = rowOf(session)?.workspace;
    if (!session || !directory) {
      pane = null;
      return el("div", "panel-empty", "Open a session to inspect its workspace and files.");
    }
    if (!pane || pane.session !== session || pane.directory !== directory) {
      pane = setup(session, directory);
      const sections = { workspace: tree, changes: comparison, artifacts };
      sections[host.layout.choice("files", Object.keys(sections))](pane);
    }
    return pane.root;
  }

  if (typeof window !== "undefined") {
    window.addEventListener("beforeunload", (event) => {
      if (drafts.size) event.preventDefault();
    });
  }
  let version;
  let revision = 0;
  let checkout;
  const writes = new Map();
  let through = 0;

  function independentChange(next) {
    if (checkout === undefined) return false;
    if (checkout?.head_sha !== next?.head_sha) return true;
    if (!writes.size) return checkout?.change_revision !== next?.change_revision;
    // Compare with the state immediately after the observed writes. A later
    // restore can bring the checkout all the way back to its initial state.
    const expected = new Map(Object.entries(checkout?.path_revisions ?? {}));
    for (const [path, stamp] of writes) {
      if (stamp === "clean") expected.delete(path);
      else expected.set(path, stamp);
    }
    const actual = Object.entries(next?.path_revisions ?? {});
    return actual.length !== expected.size || actual.some(([path, stamp]) => expected.get(path) !== stamp);
  }

  // Count writes immediately. Only their own paths are already accounted
  // for when a later checkout read covers several results together.
  function activity(record) {
    if (version !== state.openVersion) {
      version = state.openVersion;
      checkout = undefined;
      writes.clear();
      through = 0;
    }
    const covered = state.gitThrough == null || state.gitThrough >= through;
    if (!state.gitError && checkout !== state.git && covered) {
      if (independentChange(state.git)) revision++;
      checkout = state.git;
      writes.clear();
    }
    if (record && entries.entryType(record) === "tools/result") {
      const fields = entries.fieldsOf(record);
      if (fields.ran !== false && !fields.closed && !fields.failed && !fields.denied && !fields.bad_call) {
        if (["edit_file", "write_file"].includes(fields.tool)) {
          const write = entries.childrenOf(record).find(item => item.type === "worktrees/file_revision");
          if (write) writes.set(write.fields.path, write.fields.revision);
          through = record.seq;
          revision++;
        } else {
          if (fields.tool === "run_command") through = record.seq;
          if (entries.deliverables([record]).length) revision++;
        }
      }
    }
    return revision;
  }

  host.registerPanel({
    id: "files", label: "Files & Diff", order: 30, supportsStage: true,
    activity,
    render,
  });
}
