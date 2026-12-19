/* Shared workbench controls. Popovers stay in the top layer, outside scrolling rows. */

import { el, modelFailureView } from "./dom.js";
import { icon } from "./icons.js";
import { cssScale } from "./scale.js";

export function actionButton(text, onClick, cls = null) {
  const button = el("button", cls, text);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

export function inputField(label, type = "text", required = true) {
  const wrap = el("label", null, label);
  const input = el("input");
  input.type = type;
  input.required = required;
  if (type === "password") input.autocomplete = "off";
  wrap.append(input);
  return [wrap, input];
}

export function actionForm(fields, submitLabel, onSubmit, onCancel, notice = "") {
  const form = el("form", "action-form");
  form.autocomplete = "off";
  const save = el("button", "primary", submitLabel);
  save.type = "submit";
  const status = el("p", "error model-status");
  status.setAttribute("role", "alert");
  const buttons = el("div", "model-actions");
  buttons.append(save, actionButton("Cancel", onCancel));
  if (notice) form.append(el("p", "sub", notice));
  form.append(...fields, buttons, status);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    status.replaceChildren();
    try {
      await onSubmit();
    } catch (error) {
      if (error.modelFailure) status.append(modelFailureView(error.modelFailure));
      else status.textContent = error.message;
    } finally {
      save.disabled = false;
    }
  });
  return form;
}

function symbolButton(name, label) {
  const button = el("button", "ghost");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.append(icon(name));
  return button;
}

export function notify(message) {
  const host = [...document.querySelectorAll("dialog[open]")].at(-1) || document.body;
  const note = el("div", "notification");
  note.setAttribute("role", "alert");
  const close = symbolButton("remove", "Dismiss");
  close.addEventListener("click", () => note.remove());
  note.append(el("span", null, message), close);
  const previous = host.querySelector(":scope > .notification");
  previous?.remove();
  host.append(note);
  let timer;
  const dismiss = () => {
    clearTimeout(timer);
    timer = window.setTimeout(() => note.remove(), 10000);
  };
  dismiss();
  note.addEventListener("pointerenter", () => clearTimeout(timer));
  note.addEventListener("pointerleave", dismiss);
  note.addEventListener("focusin", () => clearTimeout(timer));
  note.addEventListener("focusout", dismiss);
}

export function confirmAction(label, question) {
  const dialog = el("dialog", "dialog confirm-dialog");
  dialog.setAttribute("aria-label", label);
  const back = el("button", null, "Cancel");
  const accept = el("button", "primary", label);
  const actions = el("div", "form-actions");
  actions.append(back, accept);
  dialog.append(el("p", null, question), actions);
  document.body.append(dialog);
  return new Promise(resolve => {
    dialog.addEventListener("close", () => {
      dialog.remove();
      resolve(dialog.returnValue === "confirm");
    }, { once: true });
    back.addEventListener("click", () => dialog.close());
    accept.addEventListener("click", () => dialog.close("confirm"));
    dialog.showModal();
    back.focus();
  });
}

export function renameInPlace(container, trigger, label, value, save) {
  const existing = container.querySelector(".name-editor");
  if (existing) {
    existing.querySelector("input").focus();
    return;
  }
  const form = el("form", "name-editor");
  const input = el("input", "rename");
  input.setAttribute("aria-label", label);
  input.value = value;
  input.autocomplete = "off";
  const apply = symbolButton("check", "Save");
  apply.type = "submit";
  const cancel = symbolButton("remove", "Cancel");
  const update = () => { apply.disabled = !input.value.trim(); };
  input.addEventListener("input", update);
  update();
  function finish() {
    const focused = form.contains(document.activeElement);
    form.remove();
    if (focused) trigger.focus({ preventScroll: true });
  }
  cancel.addEventListener("click", finish);
  form.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.isComposing) return;
    event.stopPropagation();
    event.preventDefault();
    if (!input.readOnly) finish();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (apply.disabled) return;
    input.readOnly = apply.disabled = cancel.disabled = true;
    try {
      const name = input.value.trim();
      if (name !== value) await save(name);
      finish();
    } catch (error) {
      input.readOnly = apply.disabled = cancel.disabled = false;
      input.focus();
      notify(error.message);
    }
  });
  form.append(input, apply, cancel);
  container.append(form);
  input.focus();
  input.select();
}

export function placePopup(anchor, popup, end = false) {
  const bounds = anchor.getBoundingClientRect();
  const scale = cssScale();
  const { clientWidth, clientHeight } = document.documentElement;
  const margin = 8;
  const gap = 5;
  const below = clientHeight - bounds.bottom / scale - gap - margin;
  const above = bounds.top / scale - margin - gap;
  // Keep a model search on the same side as its results expand and shrink.
  const modelSearch = popup.classList.contains("model-popup");
  const room = modelSearch && below >= 210 ? below : Math.max(above, below);
  popup.style.maxHeight = room + "px";
  const left = end ? bounds.right / scale - popup.offsetWidth : bounds.left / scale;
  const openAbove = modelSearch ? room > below : below < popup.offsetHeight && above > below;
  if (modelSearch) popup.classList.toggle("above", openAbove);
  const top = openAbove ? bounds.top / scale - popup.offsetHeight - gap : bounds.bottom / scale + gap;
  popup.style.left = Math.max(margin, Math.min(left, clientWidth - popup.offsetWidth - margin)) + "px";
  popup.style.top = Math.max(margin, top) + "px";
}

export function actionMenu(label, items) {
  const group = el("span", "session-actions");
  const trigger = symbolButton("more", label);
  const list = el("div", "popup session-menu");
  list.setAttribute("popover", "auto");
  group.append(trigger, list);
  trigger.popoverTargetElement = list;
  function name(text) {
    trigger.title = text;
    trigger.setAttribute("aria-label", text);
  }
  function render() {
    list.replaceChildren();
    for (const [symbol, title, action] of items(trigger)) {
      const button = el("button", null, title);
      button.type = "button";
      button.prepend(icon(symbol, 16));
      button.addEventListener("click", async () => {
        list.hidePopover();
        trigger.focus({ preventScroll: true });
        try { await action(); }
        catch (error) { notify(error.message); }
      });
      list.append(button);
    }
  }
  let placement;
  list.addEventListener("beforetoggle", event => {
    trigger.setAttribute("aria-expanded", String(event.newState === "open"));
    placement?.abort();
    if (event.newState !== "open") return;
    render();
    placement = new AbortController();
    const { signal } = placement;
    const position = () => placePopup(trigger, list, true);
    window.addEventListener("resize", position, { signal });
    window.addEventListener("scalechange", position, { signal });
    document.addEventListener("scroll", event => {
      // Only scrolling an ancestor of the trigger moves its menu anchor.
      if (event.target.contains(trigger)) list.hidePopover();
    }, { capture: true, signal });
    requestAnimationFrame(() => {
      if (signal.aborted || !list.matches(":popover-open")) return;
      position();
      list.firstElementChild.focus({ preventScroll: true });
    });
  });
  list.addEventListener("focusout", event => {
    if (event.relatedTarget && !group.contains(event.relatedTarget)) list.hidePopover();
  });
  list.addEventListener("keydown", event => {
    const buttons = [...list.children];
    const at = buttons.indexOf(document.activeElement);
    const index = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: -1 }[event.key];
    if (typeof index !== "number") return;
    event.preventDefault();
    buttons[(index + buttons.length) % buttons.length].focus();
  });
  return { group, name };
}
