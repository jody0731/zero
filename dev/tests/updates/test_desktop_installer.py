"""Run the native updater against a local package with an inert installer."""

from pathlib import Path
import subprocess

import pytest


def test_interactive_installer_confirms_per_user_destination_and_launch():
    packaging = Path(__file__).resolve().parents[3] / "packaging"
    builder = (packaging / "desktop.cjs").read_text(encoding="utf-8")
    settings = builder.split("nsis: {", 1)[1].split("}", 1)[0]
    for option in ("oneClick: false", "perMachine: false", "allowElevation: false",
                   "runAfterFinish: true", "allowToChangeInstallationDirectory: true",
                   'include: path.join(__dirname, "installer.nsh")'):
        assert option in settings
    wizard = (packaging / "installer.nsh").read_text(encoding="utf-8")
    assert "!insertmacro MUI_PAGE_WELCOME" in wizard
    assert 'StrCpy $isForceCurrentInstall "1"' in wizard
    assert '!define MUI_FINISHPAGE_RUN_TEXT "Launch Z.E.R.O."' in wizard
    assert "nsExec::ExecToLog" in wizard and '--prepare-install "$appExe"' in wizard


@pytest.mark.parametrize("kind", ["nsis", "dmg"])
def test_silent_installer_needs_verified_bytes_and_fresh_renderer_agreement(tmp_path, kind):
    script = Path(__file__).resolve().parents[3] / "operating_system/desktop_update.js"
    body = r"""
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const vm = require("node:vm");
const [file, kind] = process.argv.slice(2);
const offer = { action: "install", kind, version: "0.8.1", size: 4,
  sha256: createHash("sha256").update("good").digest("hex") };
const calls = [];
let current;
class Updater extends EventEmitter {
  constructor() { super(); current = this; }
  checkForUpdates() { return { isUpdateAvailable: true }; }
  downloadUpdate() {
    assert.equal(this.autoInstallOnAppQuit, false);
    assert.equal(this.autoDownload, false);
    return ["package"];
  }
  install(silent, restart) { calls.push(["nsis", silent, restart]); return true; }
  quitAndInstall() { calls.push(["dmg"]); }
  closeServerIfExists() { this.closed = true; }
}
const modules = {
  electron: { app: { getVersion: () => "0.8.0", quit: () => calls.push("quit") } },
  "electron-updater": { Provider: class {}, NsisUpdater: Updater, MacUpdater: Updater },
};
const unit = {};
vm.compileFunction(fs.readFileSync(file, "utf8"), ["require", "module"])(
  name => modules[name] || require(name), unit);
const service = unit.exports.installer(() => offer, { save: () => {} });
const renderer = {};
async function run() {
  fs.writeFileSync("package", "oops");
  await assert.rejects(service.download(renderer), /differs/);
  assert.ok(current.closed);
  fs.writeFileSync("package", "good");
  const first = await service.download(renderer);
  await assert.rejects(service.finish({}, first.ticket, true), /expired/);
  await service.finish(renderer, first.ticket, false);
  assert.ok(current.closed);
  const second = await service.download(renderer);
  await assert.rejects(service.finish(renderer, first.ticket, true), /expired/);
  assert.deepEqual(calls, []);
  const installing = service.finish(renderer, second.ticket, true);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, kind === "nsis" ? [["nsis", true, false], "quit"] : [["dmg"]]);
  await assert.rejects(service.finish(renderer, second.ticket, true), /expired/);
  await assert.rejects(service.download(renderer), /in progress/);
  current.emit("error", new Error("installer unavailable"));
  await assert.rejects(installing, /installer unavailable/);
  assert.ok(current.closed);
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(["node", "-", script, kind], input=body, text=True, cwd=tmp_path, timeout=10, check=True)
