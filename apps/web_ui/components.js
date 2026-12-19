/* Component web UI host registry and dynamic module/stylesheet loader. */

export const SLOTS = [
  "ask",
  "entry",
  "toolAction",
  "panel",
  "settings",
  "account",
  "sessionBadge",
  "command",
  "composer",
];

export function createRegistry() {
  const asks = new Map();
  const entries = new Map();
  const toolActions = [];
  const panels = new Map();
  const settingsTabs = new Map();
  const accounts = new Map();
  const sessionBadges = [];
  const commands = new Map();
  const composers = [];

  return {
    registerAsk(kind, render) {
      asks.set(kind, render);
    },
    registerEntry(type, render) {
      entries.set(type, render);
    },
    registerToolAction(fn) {
      toolActions.push(fn);
    },
    registerPanel(panel) {
      if (!panel || !/^[a-z][a-z0-9-]*$/.test(panel.id || "") || !panel.label
          || typeof panel.render !== "function" || typeof panel.supportsStage !== "boolean") {
        throw new TypeError("A panel needs an id, label, render function and stage availability.");
      }
      if (panels.has(panel.id)) throw new Error("Duplicate panel " + panel.id);
      panels.set(panel.id, panel);
    },
    registerSettings(tabName, render) {
      settingsTabs.set(tabName, render);
    },
    registerAccount(owner, provider) {
      accounts.set(owner, provider);
    },
    getAccount(owner) {
      return accounts.get(owner);
    },
    registerSessionBadge(fn) {
      sessionBadges.push(fn);
    },
    registerCommand(name, handler) {
      commands.set(name, handler);
    },
    registerComposer(fn) {
      composers.push(fn);
    },
    getAsk(kind) {
      return asks.get(kind) || null;
    },
    getEntry(type) {
      return entries.get(type) || null;
    },
    toolActions() {
      return [...toolActions];
    },
    panels() {
      return [...panels.values()].sort((a, b) => (a.order ?? 100) - (b.order ?? 100));
    },
    settingsTabs() {
      return [...settingsTabs.keys()];
    },
    getSettingsTab(name) {
      return settingsTabs.get(name) || null;
    },
    sessionBadges() {
      return [...sessionBadges];
    },
    getCommand(name) {
      return commands.get(name) || null;
    },
    composers() {
      return [...composers];
    },
    reset() {
      asks.clear();
      entries.clear();
      toolActions.length = 0;
      panels.clear();
      settingsTabs.clear();
      sessionBadges.length = 0;
      commands.clear();
      composers.length = 0;
    },
  };
}

export const registry = createRegistry();

export function createHost(base = {}, targetRegistry = registry) {
  return {
    ...base,
    registry: targetRegistry,
    ask: (kind, render) => targetRegistry.registerAsk(kind, render),
    entry: (type, render) => targetRegistry.registerEntry(type, render),
    toolAction: (fn) => targetRegistry.registerToolAction(fn),
    registerPanel: (panel) => targetRegistry.registerPanel(panel),
    settings: (tabName, render) => targetRegistry.registerSettings(tabName, render),
    account: (owner, provider) => targetRegistry.registerAccount(owner, provider),
    sessionBadge: (fn) => targetRegistry.registerSessionBadge(fn),
    command: (name, handler) => targetRegistry.registerCommand(name, handler),
    composer: (fn) => targetRegistry.registerComposer(fn),
  };
}

function defaultAttachStyle(href) {
  if (typeof document === "undefined" || !document.head) return;
  const existing = document.head.querySelector(`link[rel="stylesheet"][href="${href}"]`);
  if (existing) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = href;
  document.head.append(link);
}

export async function loadComponents(host, opts = {}) {
  const fetchFn = opts.fetch || globalThis.fetch;
  const importModule = opts.importModule || ((url) => import(url));
  const attachStyle = opts.attachStyle || defaultAttachStyle;
  const manifestUrl = opts.url || "/ui/components.json";
  const loaded = [];
  const failed = [];
  if (!fetchFn) return { loaded, failed };
  let items = [];
  try {
    const response = await fetchFn(manifestUrl, {
      headers: { Accept: "application/json" },
    });
    if (!response || !response.ok) return { loaded, failed };
    const data = await response.json();
    items = Array.isArray(data) ? data : [];
  } catch (error) {
    failed.push({ name: "manifest", error: String(error?.message || error) });
    return { loaded, failed };
  }
  // Fetch modules together, then register in manifest order even if one fails.
  const modules = await Promise.allSettled(items.map(async item => {
    if (item.style) attachStyle(item.style);
    return item.module ? importModule(item.module) : null;
  }));
  for (const [index, result] of modules.entries()) {
    const name = items[index]?.name || "unknown";
    try {
      if (result.status === "rejected") throw result.reason;
      if (typeof result.value?.register === "function") await result.value.register(host);
      loaded.push(name);
    } catch (error) {
      failed.push({ name, error: String(error?.message || error) });
    }
  }
  return { loaded, failed };
}
