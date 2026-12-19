/* Search the same projection the reader sees, including nested activity.
 * Ranges keep the Markdown nodes, text selection and streaming cursor intact. */

import { $, state } from "./dom.js";
import { icon } from "./icons.js";
import { cssScale } from "./scale.js";
import { atEnd, loadEarlier } from "./timeline.js";

const content = [
  ".bubble", ".meta", ".reply", ".attachment-card-name", ".call", ".reasoning", ".notice",
  ".run-log", ".run-result", ".run-inputs", ".model-failure", ".model-retry", ".turn-replies .error",
].join(",");
const blocks = "p,pre,div,li,th,td,summary,h1,h2,h3,h4,h5,h6,button";
let search;

function matches(timeline, query) {
  const pattern = new RegExp(query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "giu");
  const nodes = document.createTreeWalker(timeline, NodeFilter.SHOW_TEXT);
  const hits = [];
  let current;
  let text = "";
  let parts = [];
  function collect() {
    let index = 0;
    for (const match of text.matchAll(pattern)) {
      while (parts[index].end <= match.index) index++;
      const start = parts[index];
      const stop = match.index + match[0].length;
      while (parts[index].end < stop) index++;
      const end = parts[index];
      hits.push({ from: start.node, offset: match.index - start.begin, to: end.node, stop: stop - end.begin });
    }
  }
  for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
    const parent = node.parentElement;
    if (!node.length || !parent.closest(content)
        || parent.closest(".who, button:not(.step-agent), [aria-hidden=true], textarea, select")) continue;
    const block = parent.closest(blocks);
    if (block !== current) {
      collect();
      current = block;
      parts = [];
      text = "";
    }
    parts.push({ node, begin: text.length, end: text.length + node.length });
    text += node.data;
  }
  collect();
  return hits;
}

function rangeFor(hit) {
  const range = new Range();
  range.setStart(hit.from, hit.offset);
  range.setEnd(hit.to, hit.stop);
  return range;
}

let selected;

function hideHighlights() {
  if (selected) {
    const selection = window.getSelection();
    if (selection?.rangeCount && selection.getRangeAt(0) === selected) selection.removeAllRanges();
    selected = null;
  }
  CSS.highlights?.delete("session-match");
  CSS.highlights?.delete("current-match");
}

function highlight(hits, index) {
  hideHighlights();
  if (!hits.length) return;
  const range = rangeFor(hits[index]);
  if (CSS.highlights) {
    const others = new Highlight();
    // Keep navigation exhaustive while bounding live DOM ranges for short queries.
    const start = Math.max(0, index - 500);
    for (let i = start; i < Math.min(hits.length, start + 1000); i++) {
      if (i !== index) others.add(rangeFor(hits[i]));
    }
    CSS.highlights.set("session-match", others);
    CSS.highlights.set("current-match", new Highlight(range));
  } else {
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    selected = range;
  }
  return range;
}

function setVisible(box, open) {
  if (box.tagName === "DETAILS") {
    box.open = open;
    return;
  }
  box.hidden = !open;
  const toggle = box.matches(".process") ? box.previousElementSibling.querySelector(".turn-progress")
    : box.previousElementSibling;
  toggle.setAttribute("aria-expanded", String(open));
}

function restoreFolds(timeline) {
  for (const box of timeline.querySelectorAll("[data-find-reveal]")) {
    setVisible(box, false);
    delete box.dataset.findReveal;
  }
}

function reveal(range, timeline) {
  let box = range.startContainer.parentElement;
  while (box && box !== timeline) {
    const closed = box.tagName === "DETAILS" && !box.open && !box.firstElementChild.contains(range.startContainer);
    if (closed || box.hidden && box.matches(".process, [data-section] > [id]")) {
      box.dataset.findReveal = "";
      setVisible(box, true);
    }
    box = box.parentElement;
  }
  // Long tool results and tables have their own scroll boxes.
  for (let node = range.startContainer.parentElement; node; node = node.parentElement) {
    if (node.matches("pre, .table") || node === timeline) {
      const outer = node.getBoundingClientRect();
      const inner = range.getBoundingClientRect();
      if (inner.top < outer.top + 16 || inner.bottom > outer.bottom - 16) {
        node.scrollTop += (inner.top - outer.top - Math.max(0, (outer.height - inner.height) / 2)) / cssScale();
      }
      if (inner.left < outer.left || inner.right > outer.right) node.scrollLeft += (inner.left - outer.left) / cssScale() - 12;
    }
    if (node === timeline) break;
  }
}

function sessionFind() {
  const timeline = $("timeline");
  const bar = $("session-find");
  const input = $("find-text");
  const count = $("find-count");
  const focus = document.activeElement;
  const version = state.openVersion;
  const seqAtOpen = state.lastSeq;
  const hadFollow = !$("follow").hidden;
  const active = () => search === instance && version === state.openVersion;
  let index = 0;
  let hits = [];
  let loading;
  let timer;
  const observer = new MutationObserver(() => {
    if (timer || !input.value || loading) return;
    timer = setTimeout(() => {
      timer = null;
      refresh(false);
    }, 120);
  });

  function show(label) {
    count.textContent = label ?? (hits.length ? `${index + 1} of ${hits.length}` : "No matches");
    $("find-previous").disabled = $("find-next").disabled = !hits.length;
  }

  function visit() {
    restoreFolds(timeline);
    const range = highlight(hits, index);
    if (range) reveal(range, timeline);
    show();
  }

  async function refresh(navigate = true) {
    if (!active()) return;
    if (!input.value) {
      hits = [];
      restoreFolds(timeline);
      hideHighlights();
      show("");
      return;
    }
    if (loading) return;
    if (state.earlier || !state.records.length) {
      hits = [];
      show("Searching…");
      try {
        loading = (async () => {
          await state.sessionRead;
          // A manual page can win the race and move the cursor while this
          // read is in flight. Search until the current cursor is exhausted.
          while (active() && state.earlier) {
            const first = state.records[0]?.seq;
            await loadEarlier(null, active);
            if (active() && state.earlier && state.records[0]?.seq === first) {
              throw new Error("Earlier messages could not be loaded.");
            }
          }
        })();
        await loading;
      } catch (error) {
        if (active()) show(error.message);
        return;
      } finally {
        loading = null;
      }
      if (!active() || !input.value) return;
    }
    const prior = hits[index];
    hits = matches(timeline, input.value);
    if (navigate) {
      index = 0;
      visit();
    } else {
      // Streaming may add a match. Keep the one being read in place.
      const same = prior ? hits.findIndex(hit => hit.from === prior.from && hit.offset === prior.offset) : -1;
      index = same < 0 ? Math.max(0, Math.min(index, hits.length - 1)) : same;
      highlight(hits, index);
      show();
    }
  }

  const instance = {
    next(direction) {
      if (!hits.length) return;
      index = (index + hits.length + direction) % hits.length;
      visit();
    },
    close(restoreFocus) {
      clearTimeout(timer);
      observer.disconnect();
      restoreFolds(timeline);
      hideHighlights();
      delete timeline.dataset.finding;
      if ((hadFollow || seqAtOpen !== state.lastSeq) && !timeline.querySelector(".run-view") && !atEnd()) {
        $("follow").hidden = false;
      }
      $("find-open").setAttribute("aria-expanded", "false");
      bar.hidden = true;
      input.value = "";
      if (restoreFocus && focus?.isConnected) focus.focus({ preventScroll: true });
    },
    refresh,
  };
  timeline.dataset.finding = "";
  $("follow").hidden = true;
  $("find-open").setAttribute("aria-expanded", "true");
  bar.hidden = false;
  show("");
  observer.observe(timeline, { subtree: true, childList: true, characterData: true });
  return instance;
}

export function closeFind(restoreFocus = false) {
  search?.close(restoreFocus);
  search = null;
}

export function initFind() {
  const input = $("find-text");
  const trigger = $("find-open");
  function open() {
    search ??= sessionFind();
    input.focus();
    input.select();
  }
  trigger.title = "Find in session · Ctrl/⌘ F";
  trigger.append(icon("search", 16));
  trigger.addEventListener("click", () => search ? closeFind(true) : open());
  input.before(icon("search", 16));
  input.addEventListener("input", () => search?.refresh());
  $("find-previous").append(icon("down", 16));
  $("find-previous").addEventListener("click", () => search?.next(-1));
  $("find-next").append(icon("down", 16));
  $("find-next").addEventListener("click", () => search?.next(1));
  $("find-close").append(icon("remove", 16));
  $("find-close").addEventListener("click", () => closeFind(true));
  document.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing || !state.open || !$("session").getClientRects().length
        || document.querySelector("dialog[open], :popover-open")
        || event.target.closest(".native-terminal, .file-editor, [contenteditable=true], .name-editor")) return;
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === "f") {
      event.preventDefault();
      open();
    } else if (search && event.key === "Escape") {
      event.preventDefault();
      closeFind(true);
    } else if (search && event.target === input && event.key === "Enter") {
      event.preventDefault();
      search.next(event.shiftKey ? -1 : 1);
    }
  });
}
