// Rebuild the browser assets with the locked desktop dependencies in a staging folder.
// node bundle-terminal.cjs /path/to/staged/node_modules
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const modules = path.resolve(process.argv[2]);
const esbuild = require(path.join(modules, "esbuild"));
const out = path.resolve(__dirname, "../apps/web_ui");
const result = esbuild.buildSync({
  stdin: { resolveDir: path.dirname(modules), contents: 'export { Terminal } from "@xterm/xterm"; export { FitAddon } from "@xterm/addon-fit";' },
  nodePaths: [modules], format: "esm", platform: "browser", bundle: true, write: false, minify: true,
});
const notice = "/* @xterm/xterm 6.0.0 + @xterm/addon-fit 0.11.0, MIT. See THIRD_PARTY_NOTICES.md. */\n";
// Only the pinned renderer can mint glyph, theme and scrollbar styles with this
// document's nonce. Avoid changing document.createElement in the main world.
let count = 0;
const code = result.outputFiles[0].text.replace(
  /[\w$.]+\.createElement\("style"\)/g, (creation) => {
    count++;
    return `Object.assign(${creation},{nonce:document.querySelector('link[rel="stylesheet"]').nonce})`;
  });
if (count < 3 || count > 4) throw new Error("Review xterm's style construction before updating.");
function emit(name, contents) {
  const file = path.join(out, name);
  if (process.argv.includes("--check")) {
    if (fs.readFileSync(file, "utf8") !== contents) throw new Error(`Stale terminal asset: ${name}`);
  } else fs.writeFileSync(file, contents);
}
emit("xterm.js", notice + code);
const style = fs.readFileSync(path.join(modules, "@xterm/xterm/css/xterm.css"), "utf8");
emit("xterm.css", notice + esbuild.transformSync(style, {
  loader: "css", minify: true,
}).code);
