// Test the installed desktop. test_terminal.py exercises the shared native PTY.
"use strict";

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const setup = path.resolve(__dirname, "../desktop.cjs");
function prepare() {
  return JSON.parse(execFileSync(process.execPath, [setup], {
    stdio: ["ignore", "pipe", "inherit"], encoding: "utf8", timeout: 360000,
  }));
}

const installed = prepare();
assert.deepEqual(prepare(), installed, "A second launch reuses the prepared runtime");
fs.accessSync(installed.electron, fs.constants.X_OK);
assert.ok(fs.statSync(installed.preload).size > 0);
console.log("Verified Electron installation, locked runtime reuse and preload.");
