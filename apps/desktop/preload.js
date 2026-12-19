// Runs in the isolated world. A page gets path references, never Node or raw IPC.
"use strict";

const { contextBridge, ipcRenderer, webFrame, webUtils } = require("electron");

if (process.isMainFrame && location.protocol === "data:") {
  const paint = new PerformanceObserver(records => {
    if (!records.getEntriesByName("first-contentful-paint").length) return;
    paint.disconnect();
    ipcRenderer.send("workbench:paint");
  });
  paint.observe({ type: "paint", buffered: true });
  window.addEventListener("DOMContentLoaded", () => {
    const elapsed = document.querySelector("time");
    const seconds = value => (value / 1000).toFixed(1) + " s";
    const duration = value => value < 1 ? "<1 ms" : value < 100 ? Math.round(value) + " ms" : seconds(value);
    const timer = setInterval(() => { elapsed.textContent = seconds(performance.now()); }, 100);
    window.addEventListener("pagehide", () => clearInterval(timer), { once: true });
    let row = document.getElementById("engine");
    let started = 0;
    let task;
    let taskStart;
    ipcRenderer.on("workbench:preparing", (_, { name, action, install }) => {
      const now = performance.now();
      if (task) {
        task.lastChild.textContent = duration(now - taskStart);
        task = null;
      }
      if (row.id !== name) {
        row.removeAttribute("aria-current");
        row.classList.add("done");
        row.querySelector(".status").textContent = duration(now - started);
        row = document.getElementById(name);
        row.setAttribute("aria-current", "step");
        started = now;
      }
      row.querySelector(".status").textContent = action + "…";
      if (install) {
        if (!row.querySelector("ol")) row.append(document.createElement("ol"));
        task = document.createElement("li");
        task.append(action, document.createElement("span"));
        row.querySelector("ol").append(task);
        taskStart = now;
      }
    });
  }, { once: true });
}

if (process.isMainFrame && location.hostname === "zero.localhost" && location.pathname === "/") {
  ipcRenderer.on("workbench:summon", () => window.dispatchEvent(new Event("workbench-summon")));
  ipcRenderer.on("workbench:visibility", (_, visible) => {
    window.dispatchEvent(new Event(visible ? "workbench-show" : "workbench-hide"));
  });
  // A second CLI invocation can arrive while the first is still getting
  // the session list. Keep its selection until the shared UI is mounted.
  let open;
  let pending;
  let pairing = Promise.resolve();
  let recovering;

  // One operation owns the cookie and saved key at a time. Only the
  // isolated preload receives the one-use sign-in sent over IPC.
  function pair(code) {
    const result = pairing.then(async () => {
      const signIn = await code();
      const response = await fetch("/api/browser", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sign_in: signIn }),
      });
      if (!response.ok) throw new Error("Pairing expired. Reopen ZERO to reconnect.");
      localStorage.setItem("zero.browser", (await response.json()).key);
    });
    pairing = result.catch(() => {});
    return result;
  }

  ipcRenderer.on("workbench:launch", (_, launch, signIn) => {
    pair(() => signIn).then(() => {
      if (open) open(launch);
      else if (launch) pending = launch;
    }).catch(() => ipcRenderer.send("workbench:pairing-error"));
  });
  contextBridge.exposeInMainWorld("zeroDesktop", {
    recover() {
      recovering ??= pair(() => ipcRenderer.invoke("workbench:recover"))
        .finally(() => { recovering = null; });
      return recovering;
    },
    onLaunch(handler) {
      open = handler;
      if (pending) open(pending);
      pending = null;
    },
    onUpdates(handler) {
      ipcRenderer.on("workbench:updates", () => handler());
    },
    reload: () => ipcRenderer.send("workbench:reload"),
    updateDesktop: () => ipcRenderer.invoke("workbench:update"),
    finishDesktopUpdate: (ticket, approved) => ipcRenderer.invoke("workbench:finish-update", ticket, approved),
    installCommand: () => ipcRenderer.invoke("workbench:install"),
    version: () => ipcRenderer.invoke("workbench:version"),
    activity: running => ipcRenderer.send("workbench:activity", running),
    readLayout: () => ipcRenderer.invoke("workbench:layout"),
    saveLayout: (key, value) => ipcRenderer.send("workbench:preference", key, value),
    setScale(factor) {
      if (!Number.isFinite(factor) || factor < 0.7 || factor > 2) return;
      webFrame.setZoomFactor(factor);
    },
    copyText: (text) => ipcRenderer.invoke("workbench:copy", text),
    onContext(handler) {
      ipcRenderer.on("workbench:context", (_, text) => handler(text));
    },
    pathForFile: (file) => webUtils.getPathForFile(file),
    shortcuts: () => ipcRenderer.invoke("workbench:shortcuts"),
  });
  document.addEventListener("click", (event) => {
    if (!event.isTrusted || event.button !== 0) return;
    const button = event.target.closest("button[data-native]");
    if (!button) return;
    if (button.dataset.native === "handoff") ipcRenderer.send("workbench:handoff");
  }, true);
}
