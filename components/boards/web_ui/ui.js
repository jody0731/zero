/* Human orchestration view. Lifecycle edges shape the roster. Only the
 * board service can grant a human the ability to publish a post. */

export function register(host) {
  const { launchOrder, rowOf, sessionTitle, stateWord, state, el, icon } = host.dom;
  const { change, look } = host.api;
  const drafts = new Map();
  let view;
  let revision = 0;
  let watching = false;

  function family() {
    let root = rowOf(state.open);
    if (!root) return [];
    const ancestors = new Set();
    while (root.started_by === "zero" && rowOf(root.parent) && !ancestors.has(root.id)) {
      ancestors.add(root.id);
      root = rowOf(root.parent);
    }
    const branches = new Map();
    const selected = rowOf(state.open);
    for (const row of state.sessions) {
      if (row.started_by !== "zero" || !row.parent) continue;
      if (row.archived && !selected.archived && !ancestors.has(row.id)) continue;
      if (!branches.has(row.parent)) branches.set(row.parent, []);
      branches.get(row.parent).push(row);
    }
    const members = [];
    const seen = new Set();
    const pending = [{ row: root, depth: 0 }];
    while (pending.length) {
      const { row, depth } = pending.pop();
      if (seen.has(row.id)) continue;
      seen.add(row.id);
      members.push({ row, depth });
      const children = (branches.get(row.id) || []).sort(launchOrder);
      for (let i = children.length - 1; i >= 0; i--) {
        pending.push({ row: children[i], depth: depth + 1 });
      }
    }
    return members;
  }

  function button(label, run) {
    const control = el("button", null, label);
    control.type = "button";
    control.addEventListener("click", async () => {
      control.disabled = true;
      try {
        await run();
      } catch (error) {
        if (control.isConnected) control.after(el("p", "error", error.message));
      } finally {
        control.disabled = false;
      }
    });
    return control;
  }

  function profile(row) {
    const box = el("div", "flow-profile");
    const by = row.commissioned_by;
    const via = by && by.kind !== "user" && by.id !== row.parent ? "via " + (by.label || by.id) : "";
    const model = row.workscheme
      ? (row.workscheme.scope === "user" ? "Global" : row.workscheme.scope)
      : row.model;
    box.append(el("div", "sub", [model, via].filter(Boolean).join(" · ")));
    if (row.frame) box.append(el("p", "agent-frame", row.frame));
    if (row.workscheme?.error) box.append(el("p", "error", row.workscheme.error));
    if (row.workscheme?.result != null) {
      box.append(el("pre", "workscheme-result", host.entries.workschemeResult(row.workscheme.result)));
    }
    box.append(el("code", "agent-handle", "@" + row.id));
    const controls = el("div", "agent-controls");
    if (!row.workscheme && !row.ask) {
      controls.append(button(row.state === "running" ? "Steer" : "Message",
        () => host.inspectSession(row.id, { steer: true })));
    }
    if (row.state === "running" || row.state === "waiting") {
      controls.append(button("Stop", () => host.stopSession(row.id)));
    } else if (row.started_by === "zero" || row.workscheme) {
      controls.append(button(row.archived ? "Restore branch" : "Archive branch", () => host.archiveBranch(row)));
    }
    box.append(controls);
    return box;
  }

  function node(row) {
    const id = row.id;
    const item = el("div", "flow-node");
    item.dataset.agent = id;
    const open = button("", () => host.inspectSession(id));
    open.className = "ghost flow-open";
    const marker = el("span", "dot");
    if (row.workscheme) marker.append(icon("orchestration", 16));
    const label = el("strong");
    const kind = row.workscheme ? "Python run" : row.started_by === "zero" ? "Subagent" : "Agent";
    const role = el("span", row.workscheme ? "flow-role flow-python" : "flow-role", kind);
    const status = el("span", "flow-state");
    open.append(marker, label, role, status);
    const info = el("button", "ghost flow-info");
    info.type = "button";
    info.append(icon("info", 15));
    item.append(open, info);
    const key = "profile:" + id;
    let displayed;
    function reveal(visible) {
      info.setAttribute("aria-expanded", String(visible));
      const current = rowOf(id) || row;
      const fields = visible ? [current.state, current.archived, Boolean(current.ask), current.frame,
        current.model, current.workscheme?.status, current.workscheme?.error, current.workscheme?.result] : [];
      if (displayed?.length === fields.length && fields.every((value, i) => displayed[i] === value)) return;
      displayed = fields;
      item.querySelector(".flow-profile")?.remove();
      if (visible) item.append(profile(current));
    }
    info.addEventListener("click", () => {
      const visible = info.getAttribute("aria-expanded") !== "true";
      host.layout.setExpanded(key, visible);
      reveal(visible);
    });
    function update(next) {
      const title = sessionTitle(next);
      if (label.textContent !== title) label.textContent = title;
      open.setAttribute("aria-label", "Open " + title);
      open.title = title + " · " + kind;
      info.title = "Details for " + title;
      info.setAttribute("aria-label", info.title);
      const word = stateWord(next);
      item.dataset.state = word;
      item.classList.toggle("unseen", Boolean(next.unseen));
      status.textContent = next.archived ? "archived" : word === "news" ? "updated" : word;
      open.setAttribute("aria-description", kind + " · " + status.textContent);
      item.setAttribute("aria-current", String(id === state.open));
      const visible = host.layout.expanded(key, false);
      if (visible || info.getAttribute("aria-expanded") !== "false") {
        const focused = item.querySelector(".flow-profile button:focus");
        reveal(visible);
        if (focused && !focused.isConnected) {
          const target = [...item.querySelectorAll(".flow-profile button")]
            .find(button => button.textContent === focused.textContent);
          (target || info).focus({ preventScroll: true });
        }
      }
    }
    return { item, update };
  }

  function drawTree(target, members) {
    const count = members.filter(({ row }) => row.workscheme).length;
    const agents = members.length - count;
    const totals = [agents && agents + (agents === 1 ? " agent" : " agents"),
      count && count + (count === 1 ? " run" : " runs")].filter(Boolean);
    target.totals.textContent = totals.join(" · ");
    const next = new Map();
    const stack = [target.tree];
    const previous = new Map();
    for (const { row, depth } of members) {
      let branch = target.branches.get(row.id);
      if (!branch) {
        const wrapper = el("li");
        const list = el("ol");
        branch = { wrapper, list, ...node(row) };
        wrapper.append(branch.item, list);
      }
      next.set(row.id, branch);
      const parent = stack[depth];
      const before = previous.has(parent) ? previous.get(parent).nextElementSibling : parent.firstElementChild;
      if (branch.wrapper !== before) parent.insertBefore(branch.wrapper, before);
      previous.set(parent, branch.wrapper);
      stack[depth + 1] = branch.list;
      if (branch.row !== row || branch.selected !== (row.id === state.open)
          || branch.item.dataset.state !== stateWord(row)) branch.update(row);
      branch.row = row;
      branch.selected = row.id === state.open;
    }
    for (const [id, branch] of target.branches) {
      if (!next.has(id)) branch.wrapper.remove();
    }
    target.branches = next;
  }

  function author(id) {
    const row = rowOf(id);
    const who = el("strong", null, row ? sessionTitle(row) : id === "user" ? "You" : id);
    if (row?.workscheme) who.prepend(icon("orchestration", 14));
    who.title = row?.workscheme ? "Python run · " + id : id;
    return who;
  }

  function post(item) {
    const article = el("article", "board-post");
    article.dataset.seq = item.seq;
    article.append(el("span", "board-seq", "#" + item.seq), author(item.author));
    const body = el("p");
    for (const part of item.text.split(/(@[\p{L}\p{N}_-]+)/gu)) {
      body.append(part.startsWith("@") && item.mentions.includes(part.slice(1))
        ? el("mark", null, part) : document.createTextNode(part));
    }
    article.append(body);
    return article;
  }

  function publisher(target, board) {
    if (target.editor.dataset.board === (board || "")) return;
    target.editor.dataset.board = board || "";
    target.editor.replaceChildren();
    if (!board) return;
    const input = el("textarea");
    input.rows = 2;
    input.placeholder = "Post to the board · @mention an agent";
    input.setAttribute("aria-label", "Board post");
    input.value = drafts.get(board) || "";
    input.addEventListener("input", () => drafts.set(board, input.value));
    const submit = button("Post", async () => {
      const text = input.value.trim();
      if (!text) return;
      input.disabled = true;
      try {
        await change("board/command", { action: "post", board_id: board, text });
        input.value = "";
        drafts.delete(board);
        if (target === view && board === target.selected) await refresh(target);
      } finally {
        input.disabled = false;
      }
    });
    target.editor.append(input, submit);
  }

  async function refresh(target, before) {
    const version = ++revision;
    const fields = { session: target.id, limit: 40 };
    if (target.selected) fields.board_id = target.selected;
    if (before) fields.before_seq = before;
    try {
      const reply = await look("board/feed", fields);
      if (target !== view || version !== revision || !watching) return;
      const { picker, feed, pages, info } = target;
      const single = reply.boards.length === 1 && reply.boards[0];
      picker.hidden = reply.boards.length < 2;
      target.title.hidden = !single;
      if (single) {
        target.title.textContent = single.name + " · " + single.seq + (single.seq === 1 ? " post" : " posts");
      } else {
        picker.replaceChildren(...reply.boards.map(board => {
          const option = el("option", null, board.name + " · " + board.seq);
          option.value = board.board_id;
          return option;
        }));
        picker.value = reply.board_id || "";
      }
      target.selected = reply.board_id;
      target.before = before;
      pages.replaceChildren();
      if (reply.has_earlier) {
        pages.append(button("Older posts", () => refresh(target, reply.posts[0].seq)));
      }
      if (before) pages.append(button("Latest posts", () => refresh(target)));
      const board = reply.boards.find((item) => item.board_id === reply.board_id);
      // A board can arrive before a member's session, or outlive a rename.
      // Refresh both the member list and the bylines when labels change.
      const membership = board ? JSON.stringify([board.board_id, reply.can_post, board.members.map(id => {
        const row = rowOf(id);
        return [id, row && sessionTitle(row), Boolean(row?.workscheme)];
      })]) : "";
      if (target.membership !== membership) {
        target.membership = membership;
        target.latest = null;
        if (board) {
          const members = host.layout.bindFold(el("details", "board-members"), "members:" + board.board_id);
          const n = board.members.length;
          members.append(el("summary", null, n + (n === 1 ? " member" : " members")
            + (reply.can_post ? "" : " · Read only")));
          for (const id of board.members) {
            const name = author(id);
            if (rowOf(id)) name.append(el("code", null, id));
            members.append(name);
          }
          info.replaceChildren(members);
        } else {
          info.textContent = "Board posts appear here when an agent or a run opens a board.";
        }
      }
      const wasFollowing = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 36;
      const previous = feed.scrollTop;
      const key = [reply.board_id, before, reply.posts.at(-1)?.seq].join(":");
      if (key !== target.latest) {
        target.latest = key;
        feed.replaceChildren(...reply.posts.map(post));
        if (board && !reply.posts.length) feed.append(el("p", "sub", "No posts yet."));
        feed.scrollTop = before ? 0 : wasFollowing ? feed.scrollHeight : previous;
      }
      publisher(target, reply.can_post ? reply.board_id : "");
    } catch (error) {
      if (target !== view || version !== revision) return;
      target.info.textContent = error.message;
      target.title.hidden = true;
      target.picker.hidden = true;
      target.membership = null;
      target.selected = null;
      target.latest = null;
      target.feed.replaceChildren();
      publisher(target, "");
    }
  }

  function setup(id) {
    const root = el("div", "orchestration");
    const roster = el("section", "agent-roster");
    const title = el("h2", null, "Workflow");
    const totals = el("span", "flow-totals");
    title.append(totals);
    const tree = el("ol", "flow-tree");
    tree.setAttribute("aria-label", "Agents and Python runs");
    roster.append(title, tree);
    const board = el("section", "board");
    const picker = el("select");
    picker.setAttribute("aria-label", "Board");
    picker.hidden = true;
    const name = el("h3", "board-title");
    name.hidden = true;
    const info = el("div", "board-caption sub");
    const pages = el("div", "agent-controls");
    const feed = el("div", "board-feed");
    feed.setAttribute("aria-live", "polite");
    const editor = el("div", "board-editor");
    const target = { id, root, totals, tree, branches: new Map(), title: name, picker, info, feed, editor, pages };
    const heading = el("h2", null, "Boards");
    const reload = button("", () => refresh(target));
    reload.setAttribute("aria-label", "Refresh boards");
    reload.append(icon("refresh"));
    heading.append(reload);
    picker.addEventListener("change", () => {
      target.selected = picker.value;
      target.latest = null;
      target.feed.replaceChildren();
      publisher(target, "");
      refresh(target);
    });
    board.append(heading, name, picker, info, pages, feed, editor);
    root.append(roster, board);
    return target;
  }

  function render() {
    const members = family();
    const id = members[0]?.row.id;
    if (!id) {
      view = null;
      return el("p", "panel-empty", "Open a session to see agents, runs and boards.");
    }
    if (view?.id !== id) view = setup(id);
    const current = rowOf(state.open);
    const changed = view.sessions !== state.sessions || view.open !== state.open
      || view.branches.get(current.id)?.item.dataset.state !== stateWord(current);
    if (changed) {
      view.sessions = state.sessions;
      view.open = state.open;
      drawTree(view, members);
    }
    const first = !watching;
    watching = true;
    if (changed || first) refresh(view, view.before);
    return view.root;
  }

  for (const [name, selector] of [["/agents", ".agent-roster"], ["/boards", ".board"]]) {
    host.command(name, () => {
      if (!state.open) throw new Error("Open a session to inspect its orchestration.");
      const section = host.openPanel("orchestration")?.querySelector(selector);
      if (section) {
        section.tabIndex = -1;
        section.focus({ preventScroll: true });
        section.scrollIntoView({ block: "nearest" });
      }
    });
  }

  host.registerPanel({
    id: "orchestration", label: "Orchestration", order: 10, supportsStage: true,
    activity() {
      if (!rowOf(state.open)) return;
      return JSON.stringify(family().map(({ row }) => [
        row.id, row.board_revision, row.workscheme?.status,
        row.id === state.open ? null : row.state,
      ]));
    },
    render,
    suspend() { watching = false; revision++; },
  });
}
