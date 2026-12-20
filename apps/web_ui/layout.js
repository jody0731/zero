/* The browser keeps local preferences by origin. The native host retains only
 * these preferences when its private browser session ends. */

const desktop = globalThis.window?.zeroDesktop;
const saved = new Map(Object.entries(await desktop?.readLayout() || {}));

function read(key) {
  if (!desktop && !saved.has(key)) {
    try { return localStorage.getItem("zero." + key); } catch {}
  }
  return saved.get(key);
}

export function remember(key, value) {
  if (read(key) === value) return;
  if (desktop) {
    saved.set(key, value);
    desktop.saveLayout(key, value);
    return;
  }
  try { localStorage.setItem("zero." + key, value); }
  catch { saved.set(key, value); }
}

export function choice(key, choices, fallback = choices[0]) {
  const value = read(key);
  return choices.includes(value) ? value : fallback;
}

export function width(name) {
  return Number(read("width." + name)) || null;
}

// Store only deliberate changes. Long-running sessions can contain thousands
// of calls, so bound the number of individual folds retained.
const foldLimit = 800;
function loadFolds() {
  try {
    const entries = JSON.parse(read("folds"));
    if (Array.isArray(entries)) return new Map(entries.slice(-foldLimit).filter(pair =>
      Array.isArray(pair) && typeof pair[0] === "string" && typeof pair[1] === "boolean"));
  } catch {}
  return new Map();
}

let folds = loadFolds();
globalThis.window?.addEventListener?.("storage", event => {
  if (event.key === "zero.folds" || event.key === null) folds = loadFolds();
});

export function expanded(key, initial = true) {
  return folds.get(key) ?? initial;
}

export function setExpanded(key, open) {
  if (folds.get(key) === open) return;
  folds.delete(key);
  folds.set(key, open);
  if (folds.size > foldLimit) folds.delete(folds.keys().next().value);
  remember("folds", JSON.stringify([...folds]));
}

const bindings = new WeakMap();

export function bindFold(box, key, initial = false) {
  box.open = expanded(key, initial);
  bindings.set(box, { key, open: box.open });
  return box;
}

export function watchFolds() {
  // A details toggle event runs in a later task, sometimes after navigation or
  // tab close. Collect open changes together before the next interaction.
  new MutationObserver(changes => {
    for (const { target } of changes) {
      const saved = bindings.get(target);
      if (!saved) continue;
      if (!target.open) delete target.dataset.findReveal;
      if (target.hasAttribute("data-find-reveal") || saved.open === target.open) continue;
      saved.open = target.open;
      setExpanded(saved.key, saved.open);
    }
  }).observe(document.body, { subtree: true, attributeFilter: ["open"] });
}
