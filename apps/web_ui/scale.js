/* Scaling belongs to this display, alongside panel widths and theme. */
import { $, el } from "./dom.js";
import { choice, remember } from "./layout.js";

const steps = [70, 80, 90, 100, 110, 125, 140, 150, 175, 200];
const desktop = globalThis.window?.zeroDesktop;
const saved = () => Number(choice("scale", steps.map(String), "100"));
let percent = saved();

// Native zoom already reports positions and viewport sizes in layout pixels.
export function cssScale() {
  return desktop ? 1 : percent / 100;
}

function refresh(group) {
  if (!group) return;
  const [smaller, reset, larger] = group.children;
  smaller.disabled = percent === steps[0];
  larger.disabled = percent === steps.at(-1);
  reset.textContent = percent + "%";
  reset.setAttribute("aria-label", percent + "% · Reset scale");
}

function apply(value) {
  percent = value;
  if (desktop) desktop.setScale(percent / 100);
  else document.documentElement.style.setProperty("--scale", String(cssScale()));
  refresh($("scale-controls"));
  window.dispatchEvent(new Event("scalechange"));
}

let hideIndicator;

function indicate() {
  const parent = [...document.querySelectorAll("dialog[open]")].at(-1) || document.body;
  const indicator = document.querySelector(".scale-indicator") || el("output", "scale-indicator");
  if (indicator.parentElement !== parent) parent.append(indicator);
  indicator.textContent = "Scale " + percent + "%";
  clearTimeout(hideIndicator);
  hideIndicator = setTimeout(() => indicator.remove(), 1200);
}

function adjust(direction) {
  const next = direction === 0 ? 100 : steps[steps.indexOf(percent) + direction];
  if (next && next !== percent) {
    remember("scale", String(next));
    apply(next);
  }
}

export function initScale() {
  apply(percent);
  document.addEventListener("keydown", event => {
    if (event.isComposing || event.altKey || !(event.ctrlKey || event.metaKey)) return;
    const key = event.key;
    const direction = key === "+" || key === "=" ? 1
      : key === "-" || key === "_" ? -1 : key === "0" ? 0 : null;
    if (direction === null) return;
    event.preventDefault();
    event.stopPropagation();
    adjust(direction);
    if (!$("scale-controls")?.getClientRects().length) indicate();
  }, true);
  if (!desktop) window.addEventListener("storage", event => {
    if (event.key === "zero.scale" || event.key === null) apply(saved());
  });
}

export function scaleRow() {
  const row = el("div", "setting-row scale-row");
  const group = el("div", "scale-controls");
  group.id = "scale-controls";
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", "Scale");
  const modifier = navigator.platform.includes("Mac") ? "⌘" : "Ctrl";
  for (const [step, key, label] of [[-1, "−", "Zoom out"], [0, "0", "Reset scale"], [1, "+", "Zoom in"]]) {
    const button = el("button", null, key);
    button.type = "button";
    button.title = label + " · " + modifier + " " + key;
    button.setAttribute("aria-label", label);
    if (step === 0) button.setAttribute("aria-live", "polite");
    button.addEventListener("click", () => adjust(step));
    group.append(button);
  }
  refresh(group);
  row.append(el("span", null, "Scale"), group);
  return row;
}
