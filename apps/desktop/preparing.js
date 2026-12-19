// Local, offline and sandboxed. No paths, secrets or user strings enter this page.
"use strict";

const stages = [
  ["engine", "Shared engine", "Selecting", "ZERO checks the installed version and prepares the local runtime if needed."],
  ["profile", "Local profile", "Opening", "ZERO checks the format of your home before opening your desktop profile."],
  ["sessions", "Session server", "Connecting", "ZERO reuses a running server or starts one and restores your sessions."],
  ["connection", "Private connection", "Pairing", "The desktop pairs with the local web interface on this device."],
  ["workbench", "Workbench", "Loading", "ZERO opens your workspace and loads its controls."],
];

const installation = {
  copy: "Copying engine files", verify: "Verifying files", test: "Testing the runtime",
  place: "Installing the engine", register: "Registering Desktop",
};

function progress(step) {
  const install = Object.hasOwn(installation, step);
  const stage = stages.find(([name]) => name === (install ? "engine" : step));
  if (stage) return { name: stage[0], action: install ? installation[step] : stage[2], install };
}

function screen(theme, vector, comet, motion) {
  const rows = stages.map(([name, label, action, explanation], index) =>
    `<details id="${name}" ${index ? "" : 'aria-current="step"'}>
      <summary><span class="signal" aria-hidden="true"></span>${label}<span class="status">${index ? "" : action + "…"}</span></summary>
      <p>${explanation}</p>
    </details>`).join("");
  return `<!doctype html><html lang="en" data-theme="${theme}" data-logo-motion="${motion}"><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-preparing'">
    <title>Preparing ZERO…</title><style nonce="preparing">
    ${comet}
    :root { --bg: #f6f5f1; --text: #252629; --secondary: #626260; --quiet: #767672;
      --line: #dcdbd7; --hover: #edece7; --done: #21734f; color-scheme: light; }
    :root[data-theme="dark"] { --bg: #20201f; --text: #e9e8e6; --secondary: #b6b6b2; --quiet: #a09f9c;
      --line: #393a39; --hover: #2a2b29; --done: #67cb99; color-scheme: dark; }
    body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui; }
    main { width:min(430px, 88vw); padding:max(24px, 50vh - 160px) 0 24px; margin:auto; }
    header { display:flex; align-items:center; gap:15px; margin:0 0 23px; }
    svg { width:48px; }
    h1 { font:600 23px/1.2 system-ui; letter-spacing:-.6px; margin:0; }
    time { margin:0 8px 0 auto; font-size:13px; color:var(--secondary); }
    time, .status, ol { font-variant-numeric:tabular-nums; }
    section { border-block:1px solid var(--line); padding:6px 0; }
    summary { display:flex; align-items:center; cursor:pointer; padding:12px 9px; gap:14px;
      border-radius:7px; color:var(--secondary); list-style:none; }
    summary:is(:hover,:focus-visible) { background:var(--hover); }
    summary::after { content:""; width:10px; height:10px; opacity:.75;
      background:linear-gradient(currentColor,currentColor) center/10px 1px no-repeat,
        linear-gradient(currentColor,currentColor) center/1px 10px no-repeat; }
    [open] summary::after { background-size:10px 1px,0; }
    [aria-current] summary, .done summary { color:var(--text); }
    [aria-current] summary { font-weight:600; }
    .signal { width:8px; height:8px; border-radius:50%; border:1px solid var(--quiet); margin:0 2px; }
    .done .signal { height:5px; width:10px; margin:0 1px 3px; border-radius:0;
      border:solid var(--done); border-width:0 0 2px 2px; transform:rotate(-45deg); }
    [aria-current] .signal { background:var(--ring-head); border-color:var(--ring-head);
      box-shadow:0 0 0 4px color-mix(in srgb, var(--ring-head) 11%, transparent); }
    .status { margin-left:auto; font-size:13px; font-weight:400; color:var(--secondary); }
    p, ol { color:var(--secondary); font-size:13px; margin:0 33px 10px 37px; padding:0; }
    ol { list-style:none; }
    li { display:flex; justify-content:space-between; padding:2px 0; }
    </style><body><main><header>${vector}<h1>Preparing ZERO…</h1><time>0.0 s</time></header>
    <section aria-label="Startup steps" aria-live="polite">${rows}</section>
    </main></body></html>`;
}

module.exports = { screen, progress };
