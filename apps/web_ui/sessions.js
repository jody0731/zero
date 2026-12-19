/* Session list state (snapshot + incremental diffs), project grouping, and in-place DOM reconciliation. */

import { expanded, setExpanded } from "./layout.js";
import { change, look } from "./api.js";
import { icon } from "./icons.js";
import { actionMenu, confirmAction, notify, renameInPlace } from "./controls.js";
import { chooseWorkspace } from "./folders.js";
import { registry } from "./components.js";
import { $, actionDialog, copyText, el, folderName, rowOf, sessionTitle, state, stateWord, syncTray } from "./dom.js";

const branchNodes = new Map();
const projectGroupNodes = new Map();
const shortcutNodes = new Map();
let pinnedGroup;
let hooks = {
  openSession: () => {},
  openNew: () => {},
  drawHead: () => {},
  historyActions: () => {},
  refreshProjects: async () => {},
  refreshSessions: async () => {},
};

export function initSessions(callbacks) {
  hooks = { ...hooks, ...callbacks };
  enableReordering($("session-list"));
}

export function setProjects(projects) {
  const list = Array.isArray(projects) ? projects : [];
  state.projects = list;
  state.projectMap = new Map(list.map((proj) => [proj.project_id, proj]));
}

export async function refreshProjects() {
  try {
    const reply = await look("project/list");
    setProjects(reply.projects || []);
  } catch {
    // Keep existing project list if project/list is unavailable.
  }
  drawSessions();
}

function sessionOrder(a, b) {
  if (a.sort_order !== b.sort_order) return a.sort_order > b.sort_order ? -1 : 1;
  return (b.created_at || 0) - (a.created_at || 0);
}

function enableReordering(list) {
  let moving;
  let indicator;
  const row = node => node.closest(".row[data-session], .row[data-shortcut], .project-header[data-project]");
  function clear() {
    if (indicator) delete indicator.dataset.insert;
    indicator = null;
  }

  function destination(event) {
    if (!moving || !moving.isConnected || state.archived) return;
    const target = row(event.target);
    if (!target || target === moving) return;
    const from = moving.dataset;
    const to = target.dataset;
    const project = Boolean(from.project);
    const shortcut = Boolean(from.shortcut);
    if (project !== Boolean(to.project) || shortcut !== Boolean(to.shortcut)) return;
    if (!project) {
      const a = rowOf(from.shortcut || from.session);
      const b = rowOf(to.shortcut || to.session);
      if (!a || !b) return;
      if (shortcut ? !a.pinned || !b.pinned : a.project_id !== b.project_id || a.parent !== b.parent) return;
    }
    const box = target.getBoundingClientRect();
    const position = event.clientY < box.top + box.height / 2 ? "before" : "after";
    return { target, position, project, section: shortcut ? "pinned" : "tree",
      source: from.project || from.shortcut || from.session, anchor: to.project || to.shortcut || to.session };
  }

  list.addEventListener("dragstart", event => {
    const item = row(event.target);
    if (!item || state.archived || item.querySelector("form")) return event.preventDefault();
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("application/x-zero-row", "move");
    moving = item;
  });
  list.addEventListener("dragover", event => {
    const drop = destination(event);
    if (!drop) return clear();
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    if (indicator !== drop.target) clear();
    indicator = drop.target;
    indicator.dataset.insert = drop.position;
  });
  list.addEventListener("dragleave", event => {
    if (!list.contains(event.relatedTarget)) clear();
  });
  list.addEventListener("dragend", () => {
    clear();
    moving = null;
  });
  list.addEventListener("drop", async event => {
    const drop = destination(event);
    clear();
    moving = null;
    if (!drop) return;
    event.preventDefault();
    const { source, anchor, position } = drop;
    try {
      if (drop.project) {
        await change("project/reorder", { project_id: source, anchor, position });
        await refreshProjects();
      } else {
        await change("session/reorder", { session: source, anchor, position, section: drop.section });
      }
    } catch (error) {
      notify(error.message);
    }
  });
}

function shouldAcceptRow(existing, incoming) {
  if (!existing) return true;
  const oldRev = existing.summary_revision;
  const newRev = incoming.summary_revision;
  if (typeof oldRev === "number" && typeof newRev === "number" && newRev < oldRev) {
    return false;
  }
  return true;
}

export function applyListEvent(data, { source = "sse" } = {}) {
  if (!data || typeof data !== "object") return false;
  let changed = false;
  if (Array.isArray(data.sessions)) {
    const incomingIds = new Set();
    const nextMap = new Map();
    for (const row of data.sessions) {
      incomingIds.add(row.id);
      const existing = state.sessionMap.get(row.id);
      if (existing && !shouldAcceptRow(existing, row)) {
        nextMap.set(row.id, existing);
      } else {
        nextMap.set(row.id, row);
        changed = true;
      }
    }
    for (const [id, existing] of state.sessionMap.entries()) {
      if (!incomingIds.has(id)) {
        if (source === "http" && typeof existing.summary_revision === "number" && existing.summary_revision > 0) {
          // Do not let a lagging HTTP snapshot drop a session already announced by SSE.
          nextMap.set(id, existing);
        } else {
          changed = true;
        }
      }
    }
    state.sessionMap.clear();
    for (const [id, row] of nextMap.entries()) state.sessionMap.set(id, row);
  } else if (Array.isArray(data.upsert) || Array.isArray(data.remove)) {
    for (const id of data.remove || []) {
      if (state.sessionMap.delete(id)) changed = true;
    }
    for (const row of data.upsert || []) {
      if (shouldAcceptRow(state.sessionMap.get(row.id), row)) {
        state.sessionMap.set(row.id, row);
        changed = true;
      }
    }
  } else {
    return false;
  }
  if (!changed) return false;
  state.sessions = [...state.sessionMap.values()].sort(sessionOrder);
  syncTray();
  return true;
}

function viaBadges(row) {
  const found = [];
  if (row.workscheme && typeof row.workscheme === "object") {
    found.push("Python run");
  } else if (row.commissioned_by?.kind === "workscheme") {
    const label = row.commissioned_by.label || row.commissioned_by.id || "orchestration";
    found.push(`via ${label}`);
  }
  if (row.commissioned_by?.kind === "caller" && (!row.parent || row.commissioned_by.id !== row.parent)) {
    const label = row.commissioned_by.label || row.commissioned_by.id || "caller";
    found.push(`via ${label}`);
  }
  return found;
}

function badgesText(row, kidCount, shortcut) {
  const badges = [...viaBadges(row)];
  for (const badge of registry.sessionBadges()) {
    const label = badge(row, kidCount);
    if (label) badges.push(label);
  }
  if (kidCount) badges.push(kidCount + (row.workscheme
    ? (kidCount === 1 ? " agent" : " agents") : " linked"));
  if (shortcut) {
    const parent = rowOf(row.parent);
    const project = state.projectMap.get(row.project_id);
    const source = parent ? sessionTitle(parent) : project?.name || folderName(row.workspace);
    return [...badges, source].filter(Boolean).join(" · ");
  }
  const roleTag = row.workscheme || row.commissioned_by?.kind === "workscheme"
    ? ""
    : row.started_by === "zero" ? "subagent" : (row.parent ? "fork" : "");
  const inProject = !state.archived && !$("session-filter")?.value.trim()
    && state.projectMap.get(row.project_id)?.root === row.workspace;
  return [
    ...badges,
    roleTag,
    inProject ? "" : folderName(row.workspace),
  ].filter(Boolean).join(" · ");
}

function reconcileChildren(parent, ordered) {
  const keep = new Set(ordered);
  for (const child of [...parent.children]) {
    if (!keep.has(child)) child.remove();
  }
  ordered.forEach((node, index) => {
    const current = parent.children[index];
    if (current !== node) parent.insertBefore(node, current || null);
  });
}

function markKind(node, row) {
  if (row.workscheme && !node.firstChild) node.append(icon("orchestration", 16));
  if (!row.workscheme && node.firstChild) node.replaceChildren();
  return node;
}

function buildToggle(id, titleText, dot) {
  const toggle = el("button", "tree-toggle");
  toggle.type = "button";
  toggle.dataset.treeToggle = id;
  toggle.append(dot);
  syncToggle(toggle, id, titleText);
  toggle.addEventListener("click", () => {
    const next = !expanded("family:" + id);
    setExpanded("family:" + id, next);
    const label = rowOf(id)?.title || id;
    branchNodes.get(id).nested.hidden = !next;
    syncToggle(toggle, id, label);
  });
  return toggle;
}

function syncToggle(toggle, id, titleText) {
  const open = expanded("family:" + id);
  const expStr = String(open);
  if (toggle.getAttribute("aria-expanded") !== expStr) {
    toggle.setAttribute("aria-expanded", expStr);
  }
  const label = `${open ? "Collapse" : "Expand"} ${titleText || id}`;
  toggle.title = label;
  if (toggle.getAttribute("aria-label") !== label) {
    toggle.setAttribute("aria-label", label);
  }
}

export function openAddProjectDialog() {
  const dialog = actionDialog("Add project");
  const form = el("form");
  form.autocomplete = "off";
  const rootLabel = el("label", null, "Project folder");
  const rootInput = el("input");
  rootInput.type = "text";
  rootInput.required = true;
  rootInput.placeholder = "Choose a folder or paste its path";
  rootInput.setAttribute("aria-label", "Project folder");
  const path = el("div", "project-path");
  const browse = el("button", null, "Browse…");
  browse.type = "button";
  browse.addEventListener("click", () => chooseWorkspace(
    rootInput.value.trim() || state.newSession?.workspace || rowOf(state.open)?.workspace,
    folder => { rootInput.value = folder; },
  ));
  path.append(rootInput, browse);
  rootLabel.htmlFor = rootInput.id = "project-folder";

  const nameLabel = el("label", null, "Project name (optional)");
  const nameInput = el("input");
  nameInput.type = "text";
  nameInput.placeholder = "Defaults to folder name";
  nameInput.setAttribute("aria-label", "Project name");
  nameLabel.append(nameInput);

  const errorEl = el("p", "error");
  errorEl.hidden = true;
  const submit = el("button", "primary", "Add project");
  submit.type = "submit";
  form.append(el("p", "sub", "Group sessions by project and start each one in the same folder."),
    rootLabel, path, nameLabel, errorEl, submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const root = rootInput.value.trim();
    const name = nameInput.value.trim();
    if (!root) return;
    submit.disabled = true;
    errorEl.hidden = true;
    try {
      await change("project/add", { root, ...(name ? { name } : {}) });
      dialog.close();
      await hooks.refreshProjects();
      await hooks.refreshSessions();
    } catch (error) {
      errorEl.textContent = error.message;
      errorEl.hidden = false;
      submit.disabled = false;
    }
  });
  dialog.append(form);
  rootInput.focus();
}

function openMoveProjectDialog(row) {
  const dialog = actionDialog("Move session to project");
  const form = el("form");
  const label = el("label", null, "Project");
  const select = el("select");
  select.setAttribute("aria-label", "Target project");
  const unassigned = el("option", null, "Unassigned");
  unassigned.value = "";
  select.append(unassigned);
  for (const proj of state.projects) {
    const opt = el("option", null, `${proj.name} (${proj.root})`);
    opt.value = proj.project_id;
    select.append(opt);
  }
  select.value = row.project_id || "";
  label.append(select);
  const errorEl = el("p", "error");
  errorEl.hidden = true;
  const submit = el("button", "primary", "Move");
  submit.type = "submit";
  form.append(label, errorEl, submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    errorEl.hidden = true;
    try {
      const projectId = select.value || null;
      await change("session/project_set", { session: row.id, project_id: projectId });
      dialog.close();
      await hooks.refreshProjects();
      await hooks.refreshSessions();
    } catch (error) {
      errorEl.textContent = error.message;
      errorEl.hidden = false;
      submit.disabled = false;
    }
  });
  dialog.append(form);
  select.focus();
}

export function archiveBranch(row) {
  return change(row.archived ? "session/unarchive" : "session/archive", { session: row.id, branch: true });
}

export function archiveSession(row) {
  if (!row) throw new Error("This session is no longer available.");
  if (row.workscheme) return archiveBranch(row);
  return change(row.archived ? "session/unarchive" : "session/archive", { session: row.id });
}

function revealOriginal(id) {
  const entry = branchNodes.get(id);
  if (!entry) return;
  const group = entry.branch.closest("[data-project-group]");
  if (group) setExpanded("project:" + group.dataset.projectGroup, true);
  for (let parent = entry.branch.parentElement; parent; parent = parent.parentElement) {
    if (parent.dataset.treeParent) setExpanded("family:" + parent.dataset.treeParent, true);
  }
  drawSessions();
  entry.item.scrollIntoView({ block: "nearest" });
  entry.item.focus({ preventScroll: true });
}

function sessionActions(item, initial) {
  const id = initial.id;
  const current = () => rowOf(id) || initial;
  const menu = actionMenu("Actions for " + (initial.title || id), trigger => {
    const row = current();
    return [
      ...(row.archived ? [] : [["pin", row.pinned ? "Unpin" : "Pin", async () => {
        await change("session/pin", { session: id, pinned: !row.pinned });
        if (!row.pinned) {
          setExpanded("pinned", true);
          drawSessions();
        }
      }]]),
      ...(item.dataset.shortcut ? [["branch", "Show in sidebar", () => revealOriginal(id)]] : []),
      ["edit", "Rename", () => renameInPlace(item, trigger, "Session name", row.title || "", async title => {
        await change("session/rename", { session: id, title });
        current().title = title;
        hooks.drawHead();
        drawSessions();
      })],
      ...(state.projects.length || row.project_id
        ? [["folder", "Move to project…", () => openMoveProjectDialog(current())]] : []),
      ...(row.workscheme ? [
        ["archive", row.archived ? "Restore branch" : "Archive branch", () => archiveBranch(current())],
      ] : [
        ["history", "History…", () => hooks.historyActions(id)],
        ["branch", "Fork", async () => {
          const reply = await change("session/fork", { session: id, source: "web" });
          await hooks.openSession(reply.session.id);
        }],
        ["archive", row.archived ? "Restore" : "Archive", () => archiveSession(current())],
      ]),
      ["link", "Copy link", async () => {
        await copyText(location.origin + "/#session=" + encodeURIComponent(id));
        notify("Session link copied");
      }],
      ["trash", "Delete", async () => {
        if (await confirmAction("Move to trash", "Move this session to the trash?")) {
          await change("session/delete", { session: id });
        }
      }],
    ];
  });
  return menu;
}

function syncRowAttributes(item, row) {
  const word = stateWord(row);
  item.dataset.state = word;
  item.setAttribute("aria-description", [
    row.pinned && "Pinned", row.workscheme && "Python run", word !== "news" && word, row.unseen && "Updated",
  ].filter(Boolean).join(" · "));
  item.classList.toggle("pinned", Boolean(row.pinned));
  item.draggable = !row.archived;
  item.classList.toggle("python-run", Boolean(row.workscheme));
  item.classList.toggle("unseen", Boolean(row.unseen));
  if (row.commissioned_by?.kind === "caller") {
    item.dataset.viaCaller = row.commissioned_by.label || row.commissioned_by.id || "caller";
  } else {
    delete item.dataset.viaCaller;
  }
  if (row.workscheme?.name) {
    item.dataset.viaWorkscheme = row.workscheme.name;
  } else if (row.commissioned_by?.kind === "workscheme") {
    item.dataset.viaWorkscheme = row.commissioned_by.label || row.commissioned_by.id || "orchestration";
  } else {
    delete item.dataset.viaWorkscheme;
  }
}

function sessionRow(row, kidCount, shortcut = false) {
  const item = el("div", "row" + (row.id === state.open ? " open" : ""));
  item.tabIndex = 0;
  item.title = `${row.title || "Untitled"} · ${row.workspace || ""}`;
  if (shortcut) item.dataset.shortcut = row.id;
  else item.dataset.session = row.id;
  syncRowAttributes(item, row);
  if (row.id === state.open) item.setAttribute("aria-current", "true");
  const dot = markKind(el("span", "dot"), row);
  const title = el("span", "title", sessionTitle(row));
  const word = stateWord(row);
  const status = el("span", `state ${word}`,
    ["idle", "news", "completed"].includes(word) ? "" : word);
  const where = el("span", "where", badgesText(row, kidCount, shortcut));
  where.title = [where.textContent, row.workspace].filter(Boolean).join("\n");
  const signals = el("span", "session-signals");
  signals.append(status);
  if (!shortcut) signals.append(icon("pin", 13));
  item.append(dot, title, signals, where);
  const actions = sessionActions(item, row);
  item.append(actions.group);
  item.addEventListener("click", (event) => {
    if (!event.target.closest("button, form, .session-actions")) hooks.openSession(row.id);
  });
  item.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target === item) hooks.openSession(row.id);
  });
  return { item, dot, title, status, where, actions };
}

function updateRowParts(entry, row, kidCount) {
  const { item, dot, title, status, where, actions } = entry;
  const isOpen = row.id === state.open;
  item.classList.toggle("open", isOpen);
  if (isOpen) item.setAttribute("aria-current", "true");
  else item.removeAttribute("aria-current");
  syncRowAttributes(item, row);
  markKind(dot, row);
  const nextTitleAttr = `${row.title || "Untitled"} · ${row.workspace || ""}`;
  if (item.title !== nextTitleAttr) item.title = nextTitleAttr;
  const titleText = sessionTitle(row);
  if (title.textContent !== titleText) title.textContent = titleText;
  const word = stateWord(row);
  const statusClass = `state ${word}`;
  if (status.className !== statusClass) status.className = statusClass;
  const statusText = ["idle", "news", "completed"].includes(word) ? "" : word;
  if (status.textContent !== statusText) status.textContent = statusText;
  const whereText = badgesText(row, kidCount, item.dataset.shortcut);
  if (where.textContent !== whereText) where.textContent = whereText;
  const tooltip = [whereText, row.workspace].filter(Boolean).join("\n");
  if (where.title !== tooltip) where.title = tooltip;
  actions.name("Actions for " + (row.title || row.id));
}

function reconcileBranch(row, children, seen) {
  if (seen.has(row.id)) return null;
  seen.add(row.id);
  const kids = children.get(row.id) || [];
  let entry = branchNodes.get(row.id);
  if (!entry) {
    const branch = el("li", "session-branch");
    branch.dataset.branchSession = row.id;
    const parts = sessionRow(row, kids.length);
    branch.append(parts.item);
    entry = { branch, ...parts, toggle: null, nested: null };
    branchNodes.set(row.id, entry);
  } else {
    updateRowParts(entry, row, kids.length);
  }

  if (kids.length) {
    if (!entry.toggle) {
      entry.toggle = buildToggle(row.id, row.title, entry.dot);
      entry.item.prepend(entry.toggle);
    } else {
      syncToggle(entry.toggle, row.id, row.title);
    }
    if (!entry.nested) {
      entry.nested = el("ul", "session-children");
      entry.nested.dataset.treeParent = row.id;
      entry.branch.append(entry.nested);
    }
    entry.nested.hidden = !expanded("family:" + row.id);
    const childNodes = [];
    for (const kid of kids) {
      const node = reconcileBranch(kid, children, seen);
      if (node) childNodes.push(node);
    }
    reconcileChildren(entry.nested, childNodes);
  } else {
    if (entry.toggle) {
      entry.toggle.replaceWith(entry.dot);
      entry.toggle = null;
    }
    if (entry.nested) {
      entry.nested.remove();
      entry.nested = null;
    }
  }
  return entry.branch;
}

function sidebarGroup(key, label, symbol) {
  const pinned = key === "pinned";
  const group = el("li", pinned ? "pin-group" : "project-group");
  const header = el("div", pinned ? "pin-header" : "project-header");
  const toggle = el("button", "ghost project-toggle");
  toggle.type = "button";
  const nameEl = el("span", "project-name", label);
  const count = el("span", "project-count");
  toggle.append(icon(symbol, 16), nameEl, count);
  const list = el("ul", "project-sessions");
  header.append(toggle);
  group.append(header, list);
  function sync() {
    list.hidden = !expanded(key);
    toggle.setAttribute("aria-expanded", String(!list.hidden));
    toggle.setAttribute("aria-label", (list.hidden ? "Expand " : "Collapse ") + nameEl.textContent);
  }
  toggle.addEventListener("click", () => {
    setExpanded(key, list.hidden);
    sync();
  });
  return { group, header, toggle, nameEl, count, list, sync };
}

function reconcilePins(pins) {
  const keep = new Set(pins.map(row => row.id));
  for (const id of shortcutNodes.keys()) {
    if (!keep.has(id)) shortcutNodes.delete(id);
  }
  if (!pins.length) {
    pinnedGroup = null;
    return null;
  }
  pinnedGroup ??= sidebarGroup("pinned", "Pinned", "pin");
  pinnedGroup.sync();
  pinnedGroup.count.textContent = pins.length;
  const shortcuts = pins.map(row => {
    let entry = shortcutNodes.get(row.id);
    if (entry) {
      updateRowParts(entry, row, 0);
    } else {
      entry = sessionRow(row, 0, true);
      entry.branch = el("li", "session-branch");
      entry.branch.append(entry.item);
      shortcutNodes.set(row.id, entry);
    }
    return entry.branch;
  });
  reconcileChildren(pinnedGroup.list, shortcuts);
  return pinnedGroup.group;
}

function reconcileProjectGroup(key, project, groupTops, children, seen) {
  let entry = projectGroupNodes.get(key);
  const label = project ? project.name : "Unassigned";
  if (!entry) {
    entry = sidebarGroup("project:" + key, label, project ? "folder" : "chat");
    entry.group.dataset.projectGroup = key;
    const { header } = entry;
    if (project) {
      header.dataset.project = key;
      header.draggable = true;
      const add = el("button", "ghost project-new-session");
      add.type = "button";
      add.append(icon("new", 17));
      add.addEventListener("click", () => hooks.openNew({ project: entry.project }));
      entry.add = add;
      entry.actions = actionMenu("Project actions", trigger => [
        ["edit", "Rename", () => renameInPlace(header, trigger, "Project name", entry.project.name, async name => {
          await change("project/rename", { project_id: key, name });
          await hooks.refreshProjects();
        })],
        ["remove", "Remove project", async () => {
          if (!await confirmAction("Remove project",
            "Remove “" + entry.project.name + "” and its project permissions? "
            + "Sessions move to Unassigned. Files stay in place.")) return;
          await change("project/remove", { project_id: key });
          await hooks.refreshProjects();
          await hooks.refreshSessions();
        }],
      ]);
      header.append(add, entry.actions.group);
    }
    projectGroupNodes.set(key, entry);
  }
  entry.project = project;
  entry.count.textContent = groupTops.length;
  if (entry.nameEl.textContent !== label) entry.nameEl.textContent = label;
  entry.header.title = project ? project.name + " · " + project.root : "Unassigned sessions";
  if (entry.add) {
    entry.add.title = "New session in " + label;
    entry.add.setAttribute("aria-label", entry.add.title);
    entry.actions.name("Project actions for " + label);
  }
  entry.sync();

  const branchEls = [];
  for (const row of groupTops) {
    const branch = reconcileBranch(row, children, seen);
    if (branch) branchEls.push(branch);
  }
  reconcileChildren(entry.list, branchEls);
  return entry.group;
}

function buildGroupTree(groupRows) {
  const ids = new Set(groupRows.map((row) => row.id));
  const children = new Map();
  for (const row of groupRows) {
    if (row.parent && ids.has(row.parent) && row.parent !== row.id) {
      if (!children.has(row.parent)) children.set(row.parent, []);
      children.get(row.parent).push(row);
    }
  }
  for (const kids of children.values()) kids.sort(sessionOrder);
  const tops = groupRows.filter((row) => !row.parent || !ids.has(row.parent) || row.parent === row.id);
  tops.sort(sessionOrder);
  return { tops, children };
}

export function drawSessions() {
  const list = $("session-list");
  const filter = $("session-filter");
  const query = filter?.value.trim().toLowerCase() || "";
  if (filter) {
    filter.hidden = !query && !state.archived && !state.sessions.length;
    filter.placeholder = state.archived ? "Find archived sessions" : "Find sessions";
  }
  const rows = state.sessions
    .filter((row) => Boolean(row.archived) === state.archived)
    .filter(row => !query || [row.title, row.id, row.workspace, row.commissioned_by?.label,
      state.projectMap.get(row.project_id)?.name].some(value => value?.toLowerCase().includes(query)))
    .sort(sessionOrder);

  // Search and archive each show a session only once. Pins never own a branch.
  const grouped = !query && !state.archived;
  const pins = reconcilePins(grouped ? rows.filter(row => row.pinned).sort((a, b) =>
    a.pin_order === b.pin_order ? (b.created_at || 0) - (a.created_at || 0)
      : a.pin_order > b.pin_order ? -1 : 1) : []);
  const seen = new Set();
  const useGroups = grouped && (
    pins || state.projects.length > 0 || rows.some((row) => Boolean(row.project_id))
  );

  if (!useGroups) {
    for (const [key, entry] of [...projectGroupNodes.entries()]) {
      entry.group.remove();
      projectGroupNodes.delete(key);
    }
    // Search also reaches children of collapsed projects and agents.
    const { tops, children } = query ? { tops: rows, children: new Map() } : buildGroupTree(rows);
    const topNodes = [];
    for (const row of tops) {
      const branch = reconcileBranch(row, children, seen);
      if (branch) topNodes.push(branch);
    }
    for (const [id, entry] of [...branchNodes.entries()]) {
      if (!seen.has(id)) {
        entry.branch.remove();
        branchNodes.delete(id);
      }
    }
    if (!topNodes.length) {
      const empty = query ? "No matching sessions" : state.archived
        ? "Archived sessions will appear here." : "Your first conversation will appear here.";
      list.replaceChildren(el("li", "rail-empty", empty));
      return;
    }
    reconcileChildren(list, topNodes);
    return;
  }

  // Group every row by its own project_id first; nest parent -> child only within the same project group.
  const byProject = new Map();
  for (const proj of state.projects) {
    byProject.set(proj.project_id, []);
  }
  const unassignedRows = [];
  for (const row of rows) {
    const pid = row.project_id;
    if (pid && byProject.has(pid)) byProject.get(pid).push(row);
    else unassignedRows.push(row);
  }

  const groupSpecs = state.projects.map((proj) => {
    const { tops, children } = buildGroupTree(byProject.get(proj.project_id) || []);
    return {
      key: proj.project_id,
      project: proj,
      tops,
      children,
    };
  });
  if (unassignedRows.length || !groupSpecs.length) {
    const { tops, children } = buildGroupTree(unassignedRows);
    groupSpecs.push({
      key: "__unassigned__",
      project: null,
      tops,
      children,
    });
  }

  const seenGroups = new Set();
  const groupEls = pins ? [pins] : [];
  for (const spec of groupSpecs) {
    seenGroups.add(spec.key);
    groupEls.push(reconcileProjectGroup(
      spec.key, spec.project, spec.tops, spec.children, seen,
    ));
  }
  for (const [key, entry] of [...projectGroupNodes.entries()]) {
    if (!seenGroups.has(key)) {
      entry.group.remove();
      projectGroupNodes.delete(key);
    }
  }
  for (const [id, entry] of [...branchNodes.entries()]) {
    if (!seen.has(id)) {
      entry.branch.remove();
      branchNodes.delete(id);
    }
  }
  reconcileChildren(list, groupEls);
}
