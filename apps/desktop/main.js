// Native lifecycle only. Both hosts load the same signed page from ZERO's HTTP door.
"use strict";

performance.mark("zero-main");
const { app, BrowserWindow, Menu, Tray, clipboard, dialog, globalShortcut,
  ipcMain, nativeImage, nativeTheme, screen, shell } = require("electron");
const { execFile } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const host = require("../../operating_system/workbench.js");
const preparing = require("./preparing.js");

app.enableSandbox();
app.setName("ZERO");
let config;
try {
  config = host.bootstrap(app);
} catch (error) {
  dialog.showErrorBox("ZERO could not open its home", error.message);
  app.exit(1);
  throw error;
}
host.shortcuts(app);

let window;
let tray;
let origin;
let quitting = false;
let opening;
let preferences;
let desktopUpdate;
const shortcuts = {};
const summon = "CommandOrControl+Shift+Space";
const withContext = "CommandOrControl+Shift+Alt+Space";

function reportStartup(step) {
  const update = preparing.progress(step);
  if (!update || quitting || window.isDestroyed()) return;
  performance.mark("zero-preparing-" + step);
  window.webContents.send("workbench:preparing", update);
}

function request(message, admission) {
  // No links in argv or logs. Re-enter the ordinary local client after an idle exit.
  return new Promise((resolve, reject) => {
    const [binary, ...args] = config.bridge;
    if (admission) args.push(admission);
    const child = execFile(binary, args, {
      timeout: admission ? 180000 : message.action === "update_desktop" ? 900000 : 60000,
      maxBuffer: 131072, encoding: "utf8", windowsHide: true,
    }, (error, output) => {
      if (error) return reject(new Error("The local ZERO client could not start."));
      try {
        const result = JSON.parse(output);
        if (result.error) reject(new Error(result.error));
        else resolve(result);
      } catch {
        reject(new Error("The local ZERO client returned an incomplete reply."));
      }
    });
    if (admission) {
      require("node:readline").createInterface({ input: child.stderr }).on("line", line => {
        const match = /^ZERO\/prepare ([a-z]+)$/.exec(line);
        if (match) reportStartup(match[1]);
      });
    }
    child.stdin.on("error", reject);
    child.stdin.end(JSON.stringify(message));
  });
}

function artwork(file) {
  return fs.readFileSync(path.join(__dirname, "../web_ui", file), "utf8");
}

// The still tile is the same artwork as the pinned shortcut. Only
// the notification area advances, and only while there is live work.
const frames = [];
let sheet;
let chase;

function icon(step = 0) {
  if (!frames[step]) {
    sheet ||= nativeImage.createFromPath(path.join(__dirname, "tray.png"));
    const image = nativeImage.createEmpty();
    let y = 0;
    for (const side of [16, 32, 48, 64]) {
      const part = sheet.crop({ x: step * side, y, width: side, height: side });
      image.addRepresentation({ scaleFactor: side / 16, buffer: part.toPNG() });
      y += side;
    }
    frames[step] = image;
  }
  return frames[step];
}

function showActivity(running) {
  if (!tray || running === Boolean(chase)) return;
  if (!running) {
    clearInterval(chase);
    chase = null;
    tray.setImage(icon());
    return;
  }
  let step = 0;
  chase = setInterval(() => {
    step = (step + 1) % 16;
    tray.setImage(icon(step));
  }, 100).unref();
}

function page(url) {
  const target = new URL(url);
  return target.origin === origin && target.pathname === "/";
}

function trusted(event) {
  const contents = window?.webContents;
  return contents && event.sender === contents && event.senderFrame === contents.mainFrame
    && page(event.senderFrame.url);
}

async function paste() {
  const contents = window.webContents;
  const address = contents.getURL();
  let text;
  try {
    text = await clipboard.readText();
  } catch {
    if (!contents.isDestroyed()) await dialog.showMessageBox(window, { message: "Clipboard unavailable." });
    return;
  }
  if (!text || contents.isDestroyed() || contents.getURL() !== address || !page(address)) return;
  if (text.length <= 256000) contents.send("workbench:context", text);
  else await dialog.showMessageBox(window, { message: "Clipboard text exceeds 256,000 characters." });
}

function createWindow(dark = nativeTheme.shouldUseDarkColors) {
  const win = new BrowserWindow({
    show: false, ...host.geometry(preferences?.read().bounds, screen), minWidth: 560, minHeight: 460,
    title: preferences ? "ZERO" : "Preparing ZERO…",
    backgroundColor: dark ? "#20201f" : "#f6f5f1",
    icon: preferences && !host.mac ? icon() : undefined, autoHideMenuBar: true,
    webPreferences: {
      sandbox: true, contextIsolation: true, nodeIntegration: false, webSecurity: true,
      preload: config.preload || path.join(__dirname, "preload.js"), partition: "zero-workbench", spellcheck: false,
    },
  });
  if (!preferences) performance.mark("zero-window-created");
  return win;
}

function bindWorkbench(win) {
  const storeBounds = () => {
    if (preferences && !win.isMinimized() && !win.isMaximized() && !win.isFullScreen()) {
      preferences.save("bounds", JSON.stringify(win.getNormalBounds()));
    }
  };
  win.on("move", storeBounds);
  win.on("resize", storeBounds);
  win.on("close", storeBounds);
  const contents = win.webContents;
  contents.on("render-process-gone", () => showActivity(false));
  contents.on("did-start-navigation", (_event, _url, inPage, mainFrame) => {
    if (mainFrame && !inPage) showActivity(false);
  });
  contents.session.setPermissionRequestHandler((sender, permission, done, details) => {
    done(sender === contents && page(sender.getURL()) && permission === "media"
      && details.mediaTypes?.length === 1 && details.mediaTypes[0] === "audio");
  });
  contents.on("before-input-event", (event, key) => {
    if (preferences && key.type === "keyDown" && !key.isAutoRepeat && !key.alt && !key.shift
        && (host.mac ? key.meta : key.control) && key.key.toLowerCase() === "o") {
      event.preventDefault();
      chooseFolder();
    }
  });
  contents.on("will-navigate", (event) => event.preventDefault());
  contents.on("will-redirect", (event, url) => {
    if (!page(url)) event.preventDefault();
  });
  contents.setWindowOpenHandler(({ url }) => {
    const target = new URL(url);
    if (["https:", "http:"].includes(target.protocol) && target.origin !== origin) {
      shell.openExternal(target.href).catch(() => {});
    }
    return { action: "deny" };
  });
  contents.on("will-attach-webview", (event) => event.preventDefault());
  contents.on("will-prevent-unload", (event) => {
    const discard = dialog.showMessageBoxSync(win, {
      type: "question", message: "Discard your unsaved file edits?",
      buttons: ["Keep editing", "Discard"], defaultId: 0, cancelId: 0,
    });
    if (discard === 1) event.preventDefault();
    else {
      quitting = false;
      win.show();
    }
  });
  win.on("close", (event) => {
    if (quitting) return;
    if (!preferences) return app.quit();
    event.preventDefault();
    win.hide();
  });
  win.on("hide", () => contents.send("workbench:visibility", false));
  win.on("show", () => contents.send("workbench:visibility", true));
}

function present(win) {
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

async function open(launch, context, firstUrl) {
  // Reveal an existing document immediately. Its ordinary resume and
  // pairing handlers already recover from a retired server or HTTP door.
  if (origin && window && !window.isDestroyed() && !window.webContents.isCrashed()
      && page(window.webContents.getURL())) {
    present(window);
    if (!launch) {
      window.webContents.send("workbench:summon");
      if (context) await paste();
      return;
    }
  }
  const url = firstUrl || (await request({ action: "open", launch: launch || {} })).url;
  const target = new URL(url);
  if (target.protocol !== "http:" || target.hostname !== "zero.localhost" || target.pathname !== "/") {
    throw new Error("Unexpected desktop address.");
  }
  const fresh = !window || window.isDestroyed();
  if (fresh) {
    window = createWindow();
    bindWorkbench(window);
  }
  const contents = window.webContents;
  if (fresh || origin !== target.origin || !page(contents.getURL()) || contents.isCrashed()) {
    origin = target.origin;
    try {
      await window.loadURL(url);
    } catch {
      throw new Error("The local ZERO page could not open.");
    }
  } else {
    // Dispatch an explicit launch and renew the document's pairing in place.
    contents.send("workbench:launch", launch, target.searchParams.get("sign_in"));
  }
  present(window);
  if (context) await paste();
}

function show(launch = null, context = false, firstUrl = null) {
  if (opening) {
    // Coalesce repeated summons, preserving an explicit target or context grab.
    return launch || context ? opening.then(() => show(launch, context)) : opening;
  }
  opening = open(launch, context, firstUrl).catch((error) => {
    dialog.showErrorBox("ZERO", error.message);
    if (!origin || !window || window.isDestroyed() || !page(window.webContents.getURL())) app.quit();
  }).finally(() => { opening = null; });
  return opening;
}

function chooseFolder() {
  openFolder().catch(error => dialog.showErrorBox("Open Project Folder", error.message));
}

async function openFolder() {
  const result = await dialog.showOpenDialog(window, {
    title: "Open Project Folder", properties: ["openDirectory"],
  });
  if (!result.canceled && result.filePaths.length) {
    const workspace = await fs.promises.realpath(result.filePaths[0]);
    await show({ view: "folder", workspace });
  }
}

async function installCommand() {
  try {
    const { command } = await request({ action: "install" });
    await dialog.showMessageBox(window, {
      message: "The zero command is installed",
      detail: `${command}\nOpen a new terminal to use it.`,
    });
    return true;
  } catch (error) {
    dialog.showErrorBox("Could not install the zero command", error.message);
    return false;
  }
}

async function ready() {
  performance.mark("zero-ready");
  // A cold AppKit window and Chromium renderer can each take longer than
  // half a second. Acknowledge the launch in the Dock before either starts.
  if (host.mac) {
    app.dock.setBadge("…");
    performance.mark("zero-dock-preparing");
  }
  const { theme, motion } = host.appearance();
  const dark = theme === "dark" || (theme === "system" && nativeTheme.shouldUseDarkColors);
  window = createWindow(dark);
  const html = preparing.screen(dark ? "dark" : "light",
    artwork(dark ? "favicon-dark-still.svg" : "favicon-light-still.svg"), artwork("comet.css"), motion);
  const prepared = new Promise(resolve => {
    function done() {
      ipcMain.removeListener("workbench:paint", painted);
      clearTimeout(timeout);
      resolve();
    }
    function painted(event) {
      if (window.isDestroyed() || event.sender !== window.webContents || !window.isVisible()) return;
      performance.mark("zero-visible-paint");
      done();
    }
    // A minimized or occluded window can have frame callbacks suspended.
    const timeout = setTimeout(done, 5000).unref();
    ipcMain.on("workbench:paint", painted);
  });
  // Kick off the renderer before the OS orders the window and gives it focus.
  // Show it in the same tick, without waiting for navigation or a frame.
  const pageReady = window.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html));
  window.show();
  performance.mark("zero-first-window");
  // The first page is sandboxed and offline. Start its renderer
  // before configuring media, menu and navigation for the paired page.
  bindWorkbench(window);
  // Launching the interpreter can block the Electron main thread while
  // Windows scans a fresh executable. Give the renderer the first frame.
  await Promise.all([pageReady, prepared]);
  if (quitting) return;
  if (!host.mac) window.setIcon(icon());
  performance.mark("zero-admission");
  const { launch } = config;
  const result = config.shell ? await request({ shell: config.shell, launch }, "--register")
    : await request(launch, "--startup");
  if (host.mac) app.dock.setBadge("");
  if (quitting) return;
  if (!path.isAbsolute(result.profile)) throw new Error("Missing desktop profile.");
  if (!result.url) throw new Error("Missing local workbench address.");
  reportStartup("workbench");
  config.bridge = result.bridge;
  config.profile = result.profile;
  const layout = preferences = host.layout(config.profile, app);
  if (layout.read().bounds) window.setBounds(host.geometry(layout.read().bounds, screen));
  const installing = layout.read().installing;
  if (installing) {
    layout.save("installing", "");
    if (installing !== app.getVersion()) {
      dialog.showErrorBox("Desktop update incomplete",
        `ZERO Desktop ${installing} was not installed. Open Settings → Updates to try again.`);
    }
  }
  const updates = {
    label: "Check for Updates…", click: async () => {
      await show();
      window?.webContents.send("workbench:updates");
    },
  };
  const folder = {
    label: "Open Project Folder…", accelerator: "CommandOrControl+O",
    click: chooseFolder,
  };
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(host.mac ? [{ role: "appMenu" }] : []),
    { label: "File", submenu: [folder, { ...updates },
      ...(app.isPackaged ? [{ label: "Install zero command in PATH", click: installCommand }] : []),
      { type: "separator" }, { role: host.mac ? "close" : "quit" }] },
    { role: "editMenu" }, { role: "windowMenu" },
  ]));
  ipcMain.on("workbench:reload", event => {
    if (trusted(event)) window.webContents.reload();
  });
  ipcMain.handle("workbench:recover", async event => {
    if (quitting || !trusted(event)) throw new Error("Closed desktop window.");
    const { url } = await request({ action: "recover" });
    const code = new URL(url).searchParams.get("sign_in");
    if (!trusted(event) || !page(url) || !code) throw new Error("The desktop address changed.");
    return code;
  });
  ipcMain.handle("workbench:update", event => {
    if (!app.isPackaged || !trusted(event)) throw new Error("Open the installed Desktop to update it.");
    desktopUpdate ||= require("../../operating_system/desktop_update.js").installer(request, layout);
    return desktopUpdate.download(event.senderFrame);
  });
  ipcMain.handle("workbench:finish-update", (event, ticket, approved) => {
    if (!desktopUpdate || !trusted(event)) throw new Error("Open the installed Desktop to update it.");
    return desktopUpdate.finish(event.senderFrame, ticket, approved);
  });
  ipcMain.handle("workbench:install", event => {
    if (app.isPackaged && trusted(event)) return request({ action: "install" });
  });
  ipcMain.handle("workbench:version", event => {
    if (trusted(event)) return app.isPackaged ? app.getVersion() : require("./package.json").version;
  });
  ipcMain.handle("workbench:layout", event => trusted(event) ? layout.read() : {});
  ipcMain.on("workbench:activity", (event, running) => {
    if (trusted(event) && typeof running === "boolean") showActivity(running);
  });
  ipcMain.on("workbench:preference", (event, key, value) => {
    if (trusted(event)) layout.save(key, value);
  });
  ipcMain.handle("workbench:copy", (event, text) => {
    if (!trusted(event) || typeof text !== "string") throw new Error("Invalid clipboard request");
    return clipboard.writeText(text);
  });
  ipcMain.on("workbench:pairing-error", event => {
    if (trusted(event)) dialog.showErrorBox("ZERO", "Pairing expired. Reopen ZERO to reconnect.");
  });
  ipcMain.on("workbench:handoff", (event) => {
    if (trusted(event)) window.minimize();
  });
  ipcMain.handle("workbench:shortcuts", (event) => trusted(event) ? shortcuts : {});
  if (globalShortcut.register(summon, () => show())) shortcuts.summon = summon;
  if (globalShortcut.register(withContext, () => show(null, true))) shortcuts.context = withContext;
  tray = new Tray(icon());
  tray.setToolTip("ZERO");
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: "Show ZERO", click: () => show() },
    { label: folder.label, click: folder.click },
    { label: "Bring clipboard to draft", click: () => show(null, true) },
    { type: "separator" },
    updates,
    { label: "Quit ZERO", click: () => app.quit() },
  ]));
  tray.on("click", () => show());
  await show(launch, false, result.url);
  // Preserve an explicit folder or session opened during registration.
  if (!quitting && config.launch !== launch) await show(config.launch);
}

if (!app.requestSingleInstanceLock(config.launch)) app.quit();
else {
  app.on("second-instance", (_event, _args, _cwd, launch) => {
    const explicit = launch && Object.keys(launch).some(field => field !== "workspace");
    if (preferences) show(explicit ? launch : null);
    else if (explicit) config.launch = launch;
  });
  app.on("activate", () => { if (preferences) show(); });
  app.on("before-quit", () => { quitting = true; });
  app.on("will-quit", () => {
    globalShortcut.unregisterAll();
    clearInterval(chase);
    tray?.destroy();
  });
  app.whenReady().then(ready).catch((error) => {
    if (host.mac) app.dock.setBadge("");
    dialog.showErrorBox("ZERO", error.message);
    app.quit();
  });
}
