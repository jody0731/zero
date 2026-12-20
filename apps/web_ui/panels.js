/* Components own their views. Changing the available space moves no DOM and
 * keeps the active file, job selection, terminal and focus intact. */

import { $, el, showPanel, state } from "./dom.js";
import { choice, remember } from "./layout.js";
import { icon } from "./icons.js";

export class PanelHost {
  constructor(registry, resume) {
    this.resume = resume;
    this.registry = registry;
    this.tabs = new Map();
    this.current = null;
    this.active = null;
    this.mode = "drawer";
    this.hidden = false;
    this.collapsed = false;
  }

  get compact() {
    return document.documentElement.clientWidth < 960;
  }

  mount() {
    for (const panel of this.registry.panels()) {
      const button = el("button", "panel-tab");
      button.id = "tab-" + panel.id;
      button.type = "button";
      button.title = panel.label;
      button.setAttribute("role", "tab");
      button.setAttribute("aria-label", panel.label);
      button.setAttribute("aria-controls", "panel-" + panel.id);
      const badge = el("span", "tab-badge");
      badge.hidden = true;
      button.append(icon(panel.icon || panel.id, 18), el("span", "tab-label", panel.label), badge);
      const view = el("div", "panel-view");
      view.id = "panel-" + panel.id;
      view.hidden = true;
      view.setAttribute("role", "tabpanel");
      view.setAttribute("aria-labelledby", button.id);
      this.tabs.set(panel.id, { panel, view, button, badge });
      button.addEventListener("click", () => this.open(panel.id));
      $("panel-tabs").append(button);
      $("panel-views").append(view);
    }
    $("details-toggle").addEventListener("click", () => {
      if (this.expanded()) this.collapse();
      else this.open(this.current);
    });
    $("stage-toggle").addEventListener("click", () => this.toggleStage());
    let compact = this.compact;
    const viewport = new ResizeObserver(() => {
      if (compact === this.compact) return;
      compact = this.compact;
      if (this.mode === "stage") showPanel("details");
      else if (!this.compact) this.collapsed = this.savedMode() === "collapsed";
      else if ($("frame").classList.contains("show-details")) showPanel("session");
      this.refresh();
    });
    viewport.observe(document.documentElement);
    $("panel-tabs").addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const choices = this.choices();
      const index = choices.indexOf(this.current);
      const next = event.key === "Home" ? choices[0] : event.key === "End" ? choices.at(-1)
        : choices[(index + (event.key === "ArrowLeft" ? -1 : 1) + choices.length) % choices.length];
      this.open(next);
      this.tabs.get(next)?.button.focus();
    });
    document.addEventListener("keydown", (event) => {
      if (event.defaultPrevented || document.querySelector("dialog[open], :popover-open")) return;
      if (event.key === "Escape" && this.mode === "stage" && !event.target.closest(".native-terminal")) {
        event.preventDefault();
        this.setMode("drawer");
      } else if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key === "Enter") {
        event.preventDefault();
        this.toggleStage();
      }
    }, true);
    document.addEventListener("visibilitychange", () => this.refresh());
    window.addEventListener("workbench-hide", () => { this.hidden = true; this.refresh(); });
    window.addEventListener("workbench-show", () => { this.hidden = false; this.refresh(); });
    this.refresh();
  }

  choices() {
    return [...this.tabs.keys()].filter((id) => !this.tabs.get(id).button.hidden);
  }

  layoutKey() {
    return this.compact ? "compactDrawer" : "drawer";
  }

  savedMode() {
    return choice(this.layoutKey(), this.compact
      ? ["collapsed", "drawer", "stage"] : ["drawer", "collapsed", "stage"]);
  }

  restore() {
    const mode = this.savedMode();
    this.collapsed = mode === "collapsed";
    this.mode = mode === "stage" ? "stage" : "drawer";
    this.current = choice("panel", this.choices());
    if (this.compact && !this.collapsed) showPanel("details");
    this.refresh();
  }

  open(id, options = {}) {
    if (!this.tabs.has(id)) return;
    this.resume();
    this.current = id;
    remember("panel", id);
    this.collapsed = false;
    if (this.compact || options.stage) showPanel("details");
    return this.setMode(options.stage ? "stage" : this.mode);
  }

  setMode(mode) {
    this.mode = mode;
    const view = this.refresh();
    remember(this.layoutKey(), this.expanded() ? this.mode : "collapsed");
    return view;
  }

  toggleStage() {
    if (this.mode === "stage") return this.setMode("drawer");
    this.open(this.current, { stage: true });
    if (this.mode === "stage" && !$("details").contains(document.activeElement)) {
      $("stage-toggle").focus();
    }
  }

  expanded() {
    return !this.collapsed && (!this.compact || $("frame").classList.contains("show-details"));
  }

  collapse() {
    this.collapsed = true;
    showPanel("session");
    this.setMode("drawer");
    $("details-toggle").focus();
  }

  // The initial read, including any paged history, is a baseline. A tab
  // stays unread even if two live changes restore the original value.
  beginSession() {
    this.version = state.openVersion;
    for (const tab of this.tabs.values()) {
      tab.snapshot = tab.panel.activity?.();
      tab.unread = false;
    }
  }

  signal(tab, viewed, record) {
    const { panel, button, badge } = tab;
    if (panel.activity && state.open && this.version === state.openVersion) {
      const next = panel.activity(record);
      if (next !== undefined) {
        if (tab.snapshot !== undefined && next !== tab.snapshot) tab.unread = true;
        tab.snapshot = next;
      }
      if (viewed) tab.unread = false;
    } else {
      tab.unread = false;
    }
    const live = panel.badge?.();
    const description = tab.unread ? "New activity" : live;
    badge.hidden = !description;
    badge.textContent = live || "";
    button.title = panel.label + (description ? " · " + description : "");
    button.setAttribute("aria-description", description || "");
  }

  refresh(record) {
    if (!this.tabs.size) return;
    const frame = $("frame");
    for (const { panel, button } of this.tabs.values()) {
      button.hidden = Boolean(panel.available && !panel.available(state));
    }
    if (!this.current || this.tabs.get(this.current).button.hidden) this.current = this.choices()[0];
    const target = this.tabs.get(this.current);
    if (!target) return;
    const { panel, view } = target;
    const expanded = this.expanded();
    frame.classList.toggle("no-details", !expanded);
    const drawer = $("details-toggle");
    if (drawer.getAttribute("aria-expanded") !== String(expanded)) {
      drawer.title = expanded ? "Collapse side panel" : "Expand side panel";
      drawer.setAttribute("aria-label", drawer.title);
      drawer.setAttribute("aria-expanded", String(expanded));
      drawer.replaceChildren(icon(expanded ? "collapse" : "open", 19));
    }
    if (!panel.supportsStage || !expanded) this.mode = "drawer";
    const stage = this.mode === "stage";
    frame.classList.toggle("in-stage", stage);
    const toggle = $("stage-toggle");
    const title = stage ? "Return to side panel" : "Expand to full window";
    toggle.hidden = !panel.supportsStage;
    toggle.title = title + " (Ctrl/⌘ Shift Enter)";
    toggle.setAttribute("aria-label", title);
    if (toggle.dataset.mode !== this.mode) {
      toggle.replaceChildren(icon(stage ? "shrink" : "expand", 18));
      toggle.dataset.mode = this.mode;
    }
    const visible = expanded && !this.hidden && !document.hidden;
    for (const tab of this.tabs.values()) {
      const active = target === tab;
      this.signal(tab, active && visible, record);
      tab.view.hidden = !active;
      tab.button.tabIndex = active ? 0 : -1;
      tab.button.setAttribute("aria-selected", String(active));
    }
    const render = visible && !state.asleep;
    if (!render || this.active !== panel) this.active?.suspend?.();
    this.active = render ? panel : null;
    if (!render) return;
    const node = panel.render(state, this.mode);
    if (node && view.firstChild !== node) view.replaceChildren(node);
    return node;
  }
}
