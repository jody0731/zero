// Install the locked native runtime atomically, outside the checkout.
"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { createRequire } = require("node:module");
const host = require("../operating_system/workbench.js");
const desktop = path.join(__dirname, "../apps/desktop");

const cache = host.cache();
const digest = (...files) => {
  const hash = crypto.createHash("sha256").update(host.platformKey);
  for (const file of files) hash.update(fs.readFileSync(path.resolve(desktop, file)));
  return hash.digest("hex").slice(0, 24);
};
const manifests = ["package.json", "package-lock.json"];
const runtime = path.join(cache, digest(...manifests, __filename, "../../operating_system/workbench.js"));
const output = ["ignore", 2, 2];

function install() {
  if (fs.existsSync(runtime)) return;
  fs.mkdirSync(cache, { recursive: true, mode: 0o700 });
  const stage = fs.mkdtempSync(path.join(cache, ".install-"));
  try {
    console.error("Preparing the ZERO desktop runtime…");
    for (const name of manifests) fs.copyFileSync(path.join(desktop, name), path.join(stage, name));
    execFileSync(process.platform === "win32" ? "npm.cmd" : "npm",
      ["ci", "--no-audit", "--no-fund"], {
        cwd: stage, stdio: output, shell: process.platform === "win32", timeout: 160000,
      });
    execFileSync(process.execPath, ["node_modules/electron/install.js"], {
      cwd: stage, stdio: output, timeout: 160000,
    });
    const load = createRequire(path.join(stage, "package.json"));
    fs.accessSync(load("electron"), fs.constants.X_OK);
    load("esbuild");
    try {
      fs.renameSync(stage, runtime);
    } catch (error) {
      if (!fs.existsSync(runtime)) throw error;
    }
  } finally {
    fs.rmSync(stage, { recursive: true, force: true });
  }
}

function prepare() {
  install();
  const load = createRequire(path.join(runtime, "package.json"));
  const preload = path.join(runtime, "preload-" + digest("preload.js") + ".js");
  if (!fs.existsSync(preload)) {
    const temporary = preload + "." + crypto.randomUUID();
    try {
      load("esbuild").buildSync({
        entryPoints: [path.join(desktop, "preload.js")],
        outfile: temporary, bundle: true, platform: "browser", format: "iife",
        nodePaths: [path.join(runtime, "node_modules")],
        external: ["electron"], loader: { ".css": "text" },
      });
      fs.renameSync(temporary, preload);
    } finally {
      fs.rmSync(temporary, { force: true });
    }
  }
  return { runtime, electron: load("electron"), preload };
}

process.stdout.write(JSON.stringify(prepare()) + "\n");
