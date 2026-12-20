/* A single listbox for select fields and editable suggestions. The form control
 * owns the value and its validation, including options replaced during a read. */

import { actionButton, placePopup } from "./controls.js";
import { el } from "./dom.js";
import { icon } from "./icons.js";
import { cssScale } from "./scale.js";

const suggestions = new WeakMap();
const directories = new WeakMap();
let active;

// Keep the form's short list small. Expand on demand, including while the
// underlying directory is still refreshing or a one-off value is selected.
export function searchableModels(select, allModels) {
  directories.set(select, allModels);
}

export function suggest(input, values, initial = values) {
  if (!values.length) return;
  input.autocomplete = "off";
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  suggestions.set(input, { values, initial });
}

function open(control, start = "") {
  if (active?.control === control) return;
  active?.close();
  const suggested = suggestions.get(control);
  const directory = directories.get(control);
  const popup = el("div", "popup choice-popup");
  popup.setAttribute("popover", "auto");
  const list = el("div", "choice-list");
  list.id = "field-options";
  list.setAttribute("role", "listbox");
  const label = control.getAttribute("aria-label") || control.labels?.[0]?.firstChild?.textContent || "Choices";
  list.setAttribute("aria-label", label);
  const find = el("input", "choice-filter");
  find.type = "search";
  find.value = start;
  find.placeholder = directory ? "Find any model" : "Filter options";
  find.setAttribute("aria-label", find.placeholder);
  find.setAttribute("role", "combobox");
  find.setAttribute("aria-expanded", "true");
  find.setAttribute("aria-autocomplete", "list");
  const empty = el("p", "sub", "No matching options");
  let showAll = false;
  let scope;
  if (directory) {
    popup.classList.add("model-popup");
    const bar = el("div", "choice-search");
    scope = actionButton("Show all", () => {
      showAll = !(showAll || find.value.trim());
      find.value = "";
      cursor = null;
      render();
    });
    bar.append(find, scope);
    popup.append(bar);
  } else popup.append(find);
  popup.append(list, empty);
  const parent = control.closest("dialog[open]") || document.body;
  parent.append(popup);

  const events = new AbortController();
  const signal = events.signal;
  const observer = new MutationObserver(render);
  const resize = new ResizeObserver(position);
  const visibility = new IntersectionObserver(([entry]) => {
    if (!entry.isIntersecting) close();
  });
  let focus, cursor, rows = [];
  function position() {
    if (!control.isConnected || !control.getClientRects().length || control.disabled) return close();
    popup.style.minWidth = Math.min(control.offsetWidth, document.documentElement.clientWidth - 16) + "px";
    placePopup(control, popup);
  }
  function close() {
    if (active?.control !== control) return;
    active = null;
    events.abort();
    resize.disconnect();
    visibility.disconnect();
    observer.disconnect();
    control.setAttribute("aria-expanded", "false");
    for (const key of ["aria-activedescendant", "aria-controls"]) control.removeAttribute(key);
    popup.remove();
  }

  function highlight(row) {
    cursor?.node.classList.remove("current");
    cursor = row;
    if (cursor) {
      cursor.node.classList.add("current");
      focus.setAttribute("aria-activedescendant", cursor.node.id);
      cursor.node.scrollIntoView({ block: "nearest" });
    } else focus.removeAttribute("aria-activedescendant");
  }

  function choose(row) {
    if (!row || row.disabled) return;
    close();
    control.focus({ preventScroll: true });
    if (control.value === row.value) return;
    if (directory && ![...control.options].some(option => option.value === row.value)) {
      control.add(new Option(row.value, row.value));
    }
    control.value = row.value;
    control.dispatchEvent(new Event("input", { bubbles: true }));
    control.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function render() {
    if (signal.aborted) return;
    const options = suggested
      ? (control.value.trim() ? suggested.values : suggested.initial).map(value => ({ value, label: value }))
      : [...control.options];
    const query = (suggested ? control.value : find.value).trim().toLowerCase();
    if (directory) {
      const expand = showAll || Boolean(query);
      scope.textContent = expand ? "Shortlist" : "Show all";
      empty.textContent = expand ? "No models listed." : "Search or show all to choose a model.";
      const loading = control.getAttribute("aria-busy") === "true";
      if (loading) empty.textContent = "Checking available models…";
      if (expand) {
        const seen = new Set(options.map(option => option.value));
        for (const value of directory()) {
          if (!seen.has(value)) options.push({ value, label: value });
        }
        if (query && !loading && !options.some(option => option.label.toLowerCase().includes(query))) {
          options.push({ value: find.value.trim(), label: find.value.trim(), title: "Use this model ID" });
        }
      }
    }
    const searchable = !suggested && (directory || options.length > 8 || Boolean(find.value));
    find.hidden = !searchable;
    focus = searchable ? find : control;
    focus.setAttribute("aria-controls", list.id);
    const previous = cursor?.value;
    list.replaceChildren();
    rows = [];
    for (const option of options) {
      if (option.hidden || !option.label.toLowerCase().includes(query)) continue;
      const node = el("div", "field-option");
      node.id = "field-option-" + rows.length;
      node.setAttribute("role", "option");
      node.setAttribute("aria-selected", String(option.value === control.value));
      if (option.disabled) node.setAttribute("aria-disabled", "true");
      const text = el("span", null, option.label);
      if (option.title) text.append(el("small", null, option.title));
      node.append(text, icon("check", 16));
      const row = { node, value: option.value, disabled: option.disabled };
      node.addEventListener("click", () => choose(row));
      list.append(node);
      if (!row.disabled) rows.push(row);
    }
    empty.hidden = Boolean(list.childElementCount);
    if (suggested && (!rows.length || rows.length === 1 && rows[0].value === control.value)) return close();
    position();
    if (signal.aborted) return;
    if (!scope || document.activeElement !== scope) focus.focus({ preventScroll: true });
    highlight(suggested ? null : rows.find(row => row.value === (previous ?? control.value)) || rows[0]);
  }

  function keys(event) {
    if (event.isComposing) return;
    const key = event.key;
    if (scope && event.target === scope && (key === "Enter" || key === " ")) return;
    if (key === "Tab") {
      if (scope && (event.shiftKey ? event.target === scope : event.target === find)) {
        event.preventDefault();
        (event.shiftKey ? find : scope).focus({ preventScroll: true });
        return;
      }
      close();
      control.focus({ preventScroll: true });
      return;
    }
    list.classList.remove("pointing");
    if (key === "Escape") {
      close();
      control.focus({ preventScroll: true });
    } else if (key === "Enter" || (key === " " && focus === control && !suggested)) {
      if (!cursor && suggested) return close();
      choose(cursor);
    } else if (key === "ArrowDown" || key === "ArrowUp") {
      const offset = key === "ArrowDown" ? 1 : -1;
      const index = cursor ? rows.indexOf(cursor) : offset > 0 ? -1 : 0;
      highlight(rows[(index + offset + rows.length) % rows.length]);
    } else if (!suggested && focus === control && (key === "Home" || key === "End")) {
      highlight(key === "Home" ? rows[0] : rows.at(-1));
    } else if (key.length === 1 && focus === control && !suggested && !event.ctrlKey && !event.metaKey) {
      highlight(rows.find(row => row.node.textContent.toLowerCase().startsWith(key.toLowerCase())) || cursor);
    } else return;
    event.preventDefault();
    event.stopPropagation();
  }

  active = { control, close };
  popup.addEventListener("beforetoggle", event => {
    if (event.newState === "closed") close();
  });
  list.addEventListener("pointermove", () => list.classList.add("pointing"));
  popup.addEventListener("mousedown", event => {
    if (event.target !== find) event.preventDefault();
  });
  document.addEventListener("focusin", event => {
    if (event.target !== control && !popup.contains(event.target)) close();
  }, { signal });
  window.addEventListener("keydown", keys, { capture: true, signal });
  window.addEventListener("resize", position, { signal });
  window.addEventListener("scalechange", position, { signal });
  document.addEventListener("scroll", event => {
    if (!popup.contains(event.target)) position();
  }, { capture: true, signal });
  if (!suggested) observer.observe(control, { childList: true, subtree: true, attributes: true,
    attributeFilter: ["disabled", "label", "title", "aria-busy"] });
  resize.observe(control);
  visibility.observe(control);
  (suggested ? control : find).addEventListener("input", render, { signal });
  control.setAttribute("aria-expanded", "true");
  popup.showPopover({ source: control });
  render();
}

export function initChoices() {
  const selects = target => target.tagName === "SELECT" && !target.disabled;
  // Light dismiss may close the popover between pointerdown and click.
  let closing;
  document.addEventListener("pointerdown", event => {
    closing = null;
    if (!selects(event.target) || event.button !== 0) return;
    event.preventDefault();
    if (active?.control === event.target) closing = event.target;
    event.target.focus({ preventScroll: true });
  });
  document.addEventListener("mousedown", event => {
    if (selects(event.target)) event.preventDefault();
  });
  document.addEventListener("click", event => {
    if (selects(event.target)) {
      event.preventDefault();
      if (closing === event.target || active?.control === event.target) active?.close();
      else open(event.target);
      closing = null;
    } else if (suggestions.has(event.target)) open(event.target);
  });
  document.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey) return;
    const key = event.key;
    const select = selects(event.target);
    const editing = suggestions.has(event.target);
    if (select && ([" ", "Enter", "F4", "ArrowDown", "ArrowUp", "End", "Home"].includes(key)
        || key.length === 1) || editing && key === "ArrowDown") {
      event.preventDefault();
      open(event.target, select && key.length === 1 && key !== " " ? key : "");
    }
  });
  document.addEventListener("input", event => {
    if (suggestions.has(event.target) && event.isTrusted) open(event.target);
  });
}
