// The engine authenticates the release and selects a file. Only the native
// process can choose the updater or replace the currently running shell.
"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { app } = require("electron");
const { AppImageUpdater, MacUpdater, NsisUpdater, Provider } = require("electron-updater");

class Release extends Provider {
  constructor({ offer }, updater, runtime) {
    super(runtime);
    this.offer = offer;
  }

  async getLatestVersion() {
    const { version, url, sha512, size } = this.offer;
    return { version, files: [{ url, sha512, size }], path: url, sha512 };
  }

  resolveFiles(info) {
    return info.files.map(file => ({ url: new URL(file.url), info: file }));
  }
}

async function verify(file, offer) {
  const hash = crypto.createHash("sha256");
  const stat = await fs.promises.lstat(file);
  if (!stat.isFile() || stat.size !== offer.size) throw new Error("Incomplete Desktop package.");
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  if (hash.digest("hex") !== offer.sha256) throw new Error("Desktop package differs from the signed release.");
}

async function replaceImage(file, offer) {
  // Preserve custom names and keep the previous file launchable until commit,
  // even if the download cache and the installation use different volumes.
  const destination = process.env.APPIMAGE;
  if (!destination || !path.isAbsolute(destination) || !(await fs.promises.lstat(destination)).isFile()) {
    throw new Error("Reopen the installed AppImage to update it.");
  }
  const next = destination + "." + crypto.randomUUID();
  try {
    await fs.promises.copyFile(file, next, fs.constants.COPYFILE_EXCL);
    await verify(next, offer);
    const handle = await fs.promises.open(next, "r+");
    try {
      await handle.chmod(0o755);
      await handle.sync();
    } finally {
      await handle.close();
    }
    await fs.promises.rename(next, destination);
    const directory = await fs.promises.open(path.dirname(destination), "r");
    try { await directory.sync(); } finally { await directory.close(); }
  } finally {
    await fs.promises.rm(next, { force: true });
  }
}

async function prepare(request, preferences) {
  const offer = await request({ action: "update_desktop", version: app.getVersion() });
  if (offer.action !== "install") {
    return { path: offer.path, command: offer.command, version: offer.version };
  }
  const Updater = { nsis: NsisUpdater, appimage: AppImageUpdater, dmg: MacUpdater }[offer.kind];
  if (!Updater) throw new Error("This distribution requires its package installer.");
  const updater = new Updater({ provider: "custom", updateProvider: Release, offer });
  updater.autoDownload = false;
  updater.autoInstallOnAppQuit = false;
  updater.disableDifferentialDownload = true;
  updater.disableWebInstaller = true;
  updater.logger = null;
  const result = await updater.checkForUpdates();
  if (!result?.isUpdateAvailable) throw new Error("No newer Desktop is available for this installation.");
  const cancel = () => updater.closeServerIfExists?.();
  try {
    const [file] = await updater.downloadUpdate();
    await verify(file, offer);
    return {
      version: offer.version, cancel,
      async install() {
        if (offer.kind === "appimage") return replaceImage(file, offer);
        // A successful silent installer exits this process. Keep the renderer
        // interlock until exit, or release it on a native failure.
        return new Promise((_, reject) => {
          updater.once("error", reject);
          if (offer.kind === "dmg") {
            updater.quitAndInstall();
            return;
          }
          updater.installDirectory = path.dirname(process.execPath);
          preferences.save("installing", offer.version);
          if (!updater.install(true, false)) {
            preferences.save("installing", "");
            throw new Error("The per-user installer could not start.");
          }
          setImmediate(() => app.quit());
        });
      },
    };
  } catch (error) {
    cancel();
    throw error;
  }
}

// A ticket names a verified package held only in this process. A fresh
// renderer can discard an abandoned offer, but cannot approve its install.
function installer(request, preferences) {
  let active = false;
  let pending;
  return {
    async download(owner) {
      if (active) throw new Error("A Desktop update is in progress.");
      active = true;
      try {
        pending?.prepared.cancel();
        pending = null;
        const prepared = await prepare(request, preferences);
        if (!prepared.install) return prepared;
        const ticket = crypto.randomUUID();
        pending = { owner, ticket, prepared };
        return { version: prepared.version, ticket };
      } finally {
        active = false;
      }
    },
    async finish(owner, ticket, approved) {
      if (!pending || pending.owner !== owner || pending.ticket !== ticket) {
        throw new Error("The Desktop download expired. Check for updates again.");
      }
      const { prepared } = pending;
      pending = null;
      active = true;
      try {
        if (approved === true) await prepared.install();
      } finally {
        active = false;
        prepared.cancel();
      }
    },
  };
}

module.exports = { installer };
