// Native choices for the Electron runtime.
"use strict";

const fs = require("node:fs");
const crypto = require("node:crypto");
const os = require("node:os");
const path = require("node:path");

const windows = process.platform === "win32";
const mac = process.platform === "darwin";
const platformKey = [process.platform, process.arch, process.versions.modules].join("/");

// Resolve links in the existing prefix, including when neither leaf exists.
function canonical(file) {
  const tail = [];
  let dir = path.resolve(file);
  while (!fs.existsSync(dir)) {
    const parent = path.dirname(dir);
    if (dir === parent) throw new Error("Desktop storage is unavailable.");
    tail.unshift(path.basename(dir));
    dir = parent;
  }
  const resolved = path.join(fs.realpathSync.native(dir), ...tail);
  return windows || mac ? resolved.toLowerCase() : resolved;
}

function disjoint(left, right) {
  const a = canonical(left);
  const b = canonical(right);
  return a !== b && !a.startsWith(b + path.sep) && !b.startsWith(a + path.sep);
}

function absolute(file) {
  if (file === "~") return os.homedir();
  if (file.startsWith("~/") || (windows && file.startsWith("~\\"))) {
    return path.resolve(os.homedir() + file.slice(1));
  }
  return path.resolve(file);
}

function instanceHome() {
  return absolute(process.env.ZERO_HOME || path.join(os.homedir(), ".zero"));
}

function cache(home = instanceHome()) {
  const root = absolute(process.env.XDG_CACHE_HOME || (windows && process.env.LOCALAPPDATA)
    || path.join(os.homedir(), mac ? "Library/Caches" : ".cache"));
  for (const parent of [root, path.join(os.homedir(), mac ? "Library/Caches" : ".cache"),
                         path.dirname(home)]) {
    const candidate = path.resolve(parent, "zero", "desktop");
    if (disjoint(candidate, home)) return candidate;
  }
  throw new Error("Choose a desktop cache outside ZERO_HOME.");
}

function engineBridge(resources) {
  const root = path.join(resources, "engine");
  const python = path.join(root, "python", windows ? "python.exe" : "bin/python3");
  return [python, "-I", "-B", "-X", "utf8", path.join(root, "zero/apps/http_door/desktop.py")];
}

function bootstrap(app) {
  // Match the installer shortcut so Windows groups a pinned app and
  // its running window under the same native icon.
  if (windows && app.isPackaged) app.setAppUserModelId("local.zero.workbench");
  const start = !app.isPackaged && process.env.ZERO_DESKTOP_START;
  delete process.env.ZERO_DESKTOP_START;
  const options = start ? JSON.parse(start) : {};
  const home = options.home ? absolute(options.home) : instanceHome();
  // Give the engine exactly the same instance path as the singleton lock.
  process.env.ZERO_HOME = home;
  const shell = app.isPackaged && {
    kind: windows ? "nsis" : mac ? "dmg" : process.env.APPIMAGE ? "appimage" : "deb",
    path: (process.platform === "linux" && process.env.APPIMAGE) || process.execPath,
    version: app.getVersion(),
    // The signed-shell updater is a macOS distribution option.
    signed: mac && Boolean(JSON.parse(fs.readFileSync(path.join(app.getAppPath(), "package.json"), "utf8")).signed),
  };
  if (shell && process.env.ZERO_DESKTOP_INTENT) {
    options.launch = JSON.parse(process.env.ZERO_DESKTOP_INTENT);
  }
  delete process.env.ZERO_DESKTOP_INTENT;
  // Chromium needs its singleton lock before app ready. Keep it out of the
  // unadmitted home so the engine alone can stamp a virgin installation.
  const id = crypto.createHash("sha256").update(windows ? home.toLowerCase() : home).digest("hex");
  const storage = path.join(cache(home), "sessions", id);
  if (!disjoint(storage, home)) throw new Error("The desktop profile overlaps ZERO_HOME.");
  fs.mkdirSync(storage, { recursive: true, mode: 0o700 });
  app.setPath("userData", storage);
  app.setPath("sessionData", storage);
  return { launch: {}, ...options, bridge: options.bridge || engineBridge(process.resourcesPath), shell };
}

function geometry(stored, screen) {
  const defaults = { width: 1480, height: 960 };
  if (!stored) return defaults;
  try {
    const { x, y, width, height } = JSON.parse(stored);
    if (![x, y, width, height].every(Number.isInteger)) return defaults;
    const area = screen.getDisplayMatching({ x, y, width, height }).workArea;
    const w = Math.max(560, Math.min(width, area.width));
    const h = Math.max(460, Math.min(height, area.height));
    return {
      x: Math.max(area.x, Math.min(x, area.x + area.width - w)),
      y: Math.max(area.y, Math.min(y, area.y + area.height - h)),
      width: w, height: h,
    };
  } catch {
    return defaults;
  }
}

function shortcuts(app) {
  // Keep the paired origin intact without asking the Windows DNS resolver.
  app.commandLine.appendSwitch("host-resolver-rules", "MAP zero.localhost 127.0.0.1");
  if (process.platform === "linux") {
    app.commandLine.appendSwitch("enable-features", "GlobalShortcutsPortal");
  }
}

// Keep the web partition ephemeral, including its cookies, pairing and drafts.
// A returning installation can use its appearance from the first paint.
// Reading a preference must never create anything in an unadmitted home.
function savedLayout(profile) {
  const file = path.join(profile, "layout.json");
  try {
    if (!fs.lstatSync(profile).isDirectory()) return new Map();
    const info = fs.lstatSync(file);
    if (!info.isFile() || info.size > 1024 * 1024) return new Map();
    const stored = JSON.parse(fs.readFileSync(file, "utf8"));
    return new Map(Object.entries(stored).filter(([, value]) => typeof value === "string"));
  } catch {
    return new Map();
  }
}

function appearance() {
  const values = savedLayout(path.join(process.env.ZERO_HOME, "desktop"));
  const theme = values.get("theme");
  const motion = values.get("logoMotion");
  return {
    theme: ["dark", "light"].includes(theme) ? theme : "system",
    motion: ["off", "system"].includes(motion) ? motion : "on",
  };
}

function layout(profile, app) {
  const file = path.join(profile, "layout.json");
  const values = savedLayout(profile);
  let timer;
  const read = () => Object.fromEntries(values);
  function flush() {
    if (!timer) return;
    clearTimeout(timer);
    timer = null;
    const next = file + "." + crypto.randomUUID();
    try {
      fs.writeFileSync(next, JSON.stringify(read()), { mode: 0o600, flag: "wx" });
      fs.renameSync(next, file);
    } catch (error) {
      console.warn("Layout could not be saved", error.message);
    }
  }
  app.on("will-quit", flush);
  return {
    read,
    save(key, value) {
      if (typeof key !== "string" || typeof value !== "string" || key.length > 48
          || value.length > (key === "folds" ? 196608 : 128)
          || (values.size >= 32 && !values.has(key))) return;
      values.set(key, value);
      timer ||= setTimeout(flush, 250);
    },
  };
}

module.exports = { mac, platformKey, cache, shortcuts, layout, appearance, bootstrap, engineBridge, geometry };
