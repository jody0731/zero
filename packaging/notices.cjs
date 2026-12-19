// Generate one union of the target locks. Wheels retain their own licenses.
"use strict";
const fs = require("node:fs");
const path = require("node:path");

function notices(modules) {
  const lines = [
    "# Third-party notices", "",
    "## Python runtime", "",
    "This distribution includes Python 3.14.10 from python-build-standalone. The Python license is",
    "in the runtime library’s LICENSE.txt. Each installed package carries its own metadata and",
    "license files under site-packages. The list below combines all target platforms.", "",
    "In the Windows build, ZERO makes the MCP SDK’s pywin32 job manager optional. The SDK",
    "refuses to create a process without that extension. ZERO runs stdio servers through its",
    "own Windows process manager. The modified SDK retains its MIT license.", "",
  ];
  const packages = new Set();
  for (const target of Object.keys(require("./targets.json"))) {
    const lock = fs.readFileSync(path.join(__dirname, "wheels", target + ".lock"), "utf8");
    for (const [, name, version] of lock.matchAll(/^([\w.-]+)==(\S+)/gm)) packages.add(name + " " + version);
  }
  lines.push(...[...packages].sort().map(name => "- " + name), "");
  lines.push("The packaged desktop also contains Chromium’s third-party notices in LICENSES.chromium.html.", "");
  const packagesUsed = ["electron", "@xterm/xterm", "@xterm/addon-fit"].map(name => path.join(modules, name));
  const packager = path.resolve(process.argv[3]);
  const esbuild = require(path.resolve(modules, "esbuild"));
  const bundle = process.argv.indexOf("--bundle");
  const updater = "operating_system/desktop_update.js";
  const result = esbuild.buildSync({
    absWorkingDir: packager, entryPoints: [path.resolve(__dirname, "..", updater)],
    nodePaths: [path.join(packager, "node_modules")], format: "cjs", platform: "node", bundle: true,
    external: ["electron"], metafile: true, write: bundle > 0,
    ...(bundle > 0 && { outfile: path.resolve(process.argv[bundle + 1], updater) }),
  });
  // Only production imports that enter the updater bundle need redistribution notices.
  for (const input of Object.keys(result.metafile.inputs)) {
    if (!input.startsWith("node_modules/")) continue;
    let folder = path.dirname(path.join(packager, input));
    while (folder !== packager && !fs.existsSync(path.join(folder, "package.json"))) {
      folder = path.dirname(folder);
    }
    if (folder === packager) throw new Error("Unidentified updater dependency " + input);
    packagesUsed.push(folder);
  }
  const texts = new Map();
  for (const folder of new Set(packagesUsed)) {
    const item = JSON.parse(fs.readFileSync(path.join(folder, "package.json"), "utf8"));
    const file = fs.readdirSync(folder).find(name => /^license(\.md|\.txt)?$/i.test(name));
    let text;
    if (file) text = fs.readFileSync(path.join(folder, file), "utf8");
    else if (item.name === "lazy-val" && item.license === "MIT") {
      // This npm package carries the author and MIT grant in its manifest.
      const license = fs.readFileSync(path.join(packager, "node_modules/electron-updater/LICENSE"), "utf8");
      text = license.replace(/Copyright[^\n]+/, "Copyright (c) " + item.author);
    } else throw new Error("Review missing license in " + item.name);
    texts.set(item.name + " " + item.version + " (" + item.license + ")",
      text.trim().replace(/\r/g, "").replace(/[ \t]+$/gm, ""));
  }
  for (const key of [...texts.keys()].sort()) lines.push("## " + key, "", texts.get(key), "");
  return lines.join("\n");
}

const file = path.resolve(__dirname, "../THIRD_PARTY_NOTICES.md");
const rendered = notices(process.argv[2]);
if (process.argv.includes("--check")) {
  if (fs.readFileSync(file, "utf8") !== rendered) throw new Error("Regenerate third-party notices.");
} else fs.writeFileSync(file, rendered);
