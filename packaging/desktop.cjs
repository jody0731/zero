// Bundle one platform's shell around the already verified, immutable engine.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { createRequire } = require("node:module");

// An empty CSC_LINK tells electron-builder to import the working directory.
const signed = Boolean(process.env.CSC_LINK);
if (!signed) {
  delete process.env.CSC_LINK;
  delete process.env.CSC_KEY_PASSWORD;
  process.env.CSC_IDENTITY_AUTO_DISCOVERY = "false";
}
const work = path.resolve(process.argv[2]);
const root = path.resolve(__dirname, "..");
const machine = { linux: "x86_64-linux", win32: "x86_64-windows", darwin: "aarch64-macos" }[process.platform];
const pkg = require("../apps/desktop/package.json");
const info = JSON.parse(fs.readFileSync(path.join(work, "engine/release.json"), "utf8"));
if (info.version !== pkg.version || info.machine !== machine) throw new Error("Engine and desktop disagree");

function toolchain(name, source) {
  const dest = path.join(work, name);
  fs.mkdirSync(dest, { recursive: true });
  for (const file of ["package.json", "package-lock.json"]) {
    fs.copyFileSync(path.join(source, file), path.join(dest, file));
  }
  execFileSync(process.platform === "win32" ? "npm.cmd" : "npm",
    ["ci", "--no-audit", "--no-fund", "--ignore-scripts"], {
      cwd: dest, shell: process.platform === "win32", stdio: "inherit", timeout: 240000,
    });
  return createRequire(path.join(dest, "package.json"));
}

const { build } = toolchain("packager", __dirname)("electron-builder");
toolchain("renderer", path.join(root, "apps/desktop"));
const modules = path.join(work, "renderer/node_modules");
execFileSync(process.execPath, [path.join(__dirname, "bundle-terminal.cjs"), modules, "--check"]);

const projectDir = path.join(work, "application");
execFileSync(process.execPath, [path.join(__dirname, "notices.cjs"), modules,
  path.join(work, "packager"), "--check", "--bundle", projectDir]);
function include(relative) {
  const out = path.join(projectDir, relative);
  fs.mkdirSync(path.dirname(out), { recursive: true });
  fs.copyFileSync(path.join(root, relative), out);
}
for (const part of ["apps/desktop/main.js", "apps/desktop/preload.js", "apps/desktop/preparing.js", "apps/desktop/tray.png",
  "apps/web_ui/comet.css", "apps/web_ui/favicon-dark-still.svg",
  "apps/web_ui/favicon-light-still.svg", "operating_system/workbench.js"]) include(part);
const metadata = {
  signed, name: "zero-desktop", desktopName: "zero-desktop.desktop", productName: "ZERO", version: pkg.version, description: pkg.description,
  main: "apps/desktop/main.js", author: "ZERO", license: "MIT", homepage: "https://github.com/jody0731/zero",
};
fs.writeFileSync(path.join(projectDir, "package.json"), JSON.stringify(metadata, null, 2));
const config = {
  electronVersion: pkg.dependencies.electron,
  directories: { output: path.join(work, "desktop"), buildResources: __dirname },
  asar: true, npmRebuild: false, forceCodeSigning: signed,
  publish: { provider: "generic", url: metadata.homepage + "/releases/latest/download/" },
  appId: "local.zero.workbench", productName: metadata.productName,
  artifactName: `zero-${pkg.version}-${machine}.` + "${ext}",
  files: ["apps/**/*", "operating_system/**/*", "package.json"],
  afterPack: async ({ appOutDir }) => {
    // Never run application-file filters or JS bundling over Python wheels.
    const resources = process.platform === "darwin" ? "ZERO.app/Contents/Resources" : "resources";
    fs.cpSync(path.join(work, "engine"), path.join(appOutDir, resources, "engine"), {
      recursive: true, errorOnExist: true, force: false,
    });
  },
  linux: {
    category: "Development", target: ["AppImage", "deb"], icon: path.join(__dirname, "icon.png"),
    executableName: "zero-desktop", syncDesktopName: true, maintainer: "ZERO",
  },
  deb: { depends: ["libgtk-3-0", "libnotify4", "libnss3", "libxss1", "libxtst6", "xdg-utils", "bubblewrap"] },
  win: { target: "nsis", icon: path.join(__dirname, "icon.ico") },
  nsis: {
    oneClick: false, perMachine: false, allowElevation: false, runAfterFinish: true,
    allowToChangeInstallationDirectory: true, include: path.join(__dirname, "installer.nsh"),
    deleteAppDataOnUninstall: false, differentialPackage: false },
  mac: {
    target: signed ? ["dmg", "zip"] : ["dmg"], icon: path.join(__dirname, "icon.icns"),
    ...(!signed && { identity: "-", hardenedRuntime: false }),
    signIgnore: ["/Resources/engine/"],
    extendInfo: {
      NSScreenCaptureUsageDescription: "See the screen you share during desktop sessions.",
      NSAccessibilityUsageDescription: "Type and click during desktop sessions you start.",
      NSAppleEventsUsageDescription: "Interact with the applications you select.",
      NSMicrophoneUsageDescription: "Transcribe the voice messages you record.",
      NSCameraUsageDescription: "Use your camera when you choose to share it.",
    },
  },
};

build({ projectDir, config, publish: "never" }).then(paths => {
  for (const file of paths) console.log("Built", path.basename(file));
}).catch(error => {
  console.error(error);
  process.exit(1);
});
