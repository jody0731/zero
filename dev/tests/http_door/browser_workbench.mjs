// Drive the shipping workbench with a scripted model and a real local door.
import assert from "node:assert/strict";
import { mkdir, readFile, unlink, writeFile } from "node:fs/promises";
import { execFile } from "node:child_process";
import { createRequire } from "node:module";
import { promisify } from "node:util";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const { _electron } = createRequire(import.meta.url)("playwright");
async function launchNative(cold = false) {
  const env = { ...process.env };
  if (cold) {
    // Hold the real admission step until the native window has painted.
    const config = JSON.parse(env.ZERO_DESKTOP_START);
    config.bridge.splice(-1, 0, "-c", [
      "import sys, runpy, time, pathlib",
      "sys.argv.pop(0)",
      "for step in ('copy', 'verify', 'untrusted'):",
      "    print('ZERO/prepare', step, file=sys.stderr, flush=True)",
      "for _ in range(1000):",
      "    if pathlib.Path('start-engine').exists(): break",
      "    time.sleep(.01)",
      "runpy.run_path(sys.argv[0], run_name='__main__')",
    ].join("\n"));
    env.ZERO_DESKTOP_START = JSON.stringify(config);
  }
  return _electron.launch({
    executablePath: entry.electron, args: [entry.main], chromiumSandbox: true, timeout: 18000, env,
  });
}
let native = entry.electron ? await launchNative(true) : null;
const browser = native ? null : await launchBrowser();
const context = browser ? await browser.newContext() : null;
let page;
const failures = [];
const sent = [];
const tab = (name) => page.getByRole("tab", { name, exact: true });
const button = (name, root = page) => root.getByRole("button", { name, exact: true });

async function capture(view, folder = process.env.ZERO_WORKBENCH_SHOTS) {
  if (folder) {
    const host = native ? "app" : "web";
    const path = folder + "/" + host + "-" + view + ".png";
    if (native) {
      // capturePage reads the most recently painted frame. Let this interaction paint first.
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      const png = await native.evaluate(async ({ BrowserWindow }) =>
        (await BrowserWindow.getAllWindows()[0].webContents.capturePage()).toPNG().toString("base64"));
      await writeFile(path, Buffer.from(png, "base64"));
    } else {
      await page.screenshot({ path, animations: "allow" });
    }
  }
}

async function promptStudio(settings, tabs) {
  await button("System Prompts", tabs).click();
  const text = settings.getByLabel("Edit prompt.identity", {exact: true});
  const saved = await text.inputValue();
  assert.ok(saved.includes("{model}"));
  await capture("system-prompts");
  await text.fill("{unknown}");
  await settings.locator(".studio-editor .error").waitFor();
  assert.ok(await button("Save", settings).isDisabled());
  await button("Advanced", tabs).click();
  assert.equal(await text.inputValue(), "{unknown}");
  await text.fill("A careful editor on ");
  await button("{model}", settings).click();
  assert.equal(await text.inputValue(), "A careful editor on {model}");
  await button("Save", settings).click();
  await settings.locator(".studio-badge", {hasText: "Customized"}).waitFor();
  await settings.getByText("Changes from default", {exact: true}).click();
  assert.match(await settings.locator(".studio-diff pre").textContent(), /\+A careful editor/);
  await button("Live Preview", settings).click();
  const system = settings.locator(".studio-preview pre").first();
  assert.match(await system.textContent(), /^A careful editor on /);
  assert.ok((await settings.locator(".studio-preview pre").last().textContent()).includes("system_prompts"));
  await button("System", settings).click();
  await button("Reset to default", settings).click();
  await page.waitForFunction(body => body.querySelector("textarea")?.value.includes("You are Z.E.R.O."),
    await settings.elementHandle());
  assert.equal(await text.inputValue(), saved);
  await button("SOUL.md & ZERO.md", settings).click();
  await settings.getByLabel("Edit instructions.soul").waitFor();
  await button("Tools", settings).click();
  await settings.getByPlaceholder("Find a block").fill("read_file");
  await settings.locator("[data-prompt='files.read_file']").click();
  await settings.getByLabel("Edit files.read_file").waitFor();
  await button("Notices", settings).click();
  await settings.locator(".studio-editor textarea").waitFor();
}

async function checkScale(percent) {
  await page.waitForFunction(value => {
    const frame = document.getElementById("frame").getBoundingClientRect();
    return Math.abs(frame.width - innerWidth) < 2 && Math.abs(frame.height - innerHeight) < 2
      && (window.zeroDesktop || Math.abs(getComputedStyle(document.documentElement).zoom - value / 100) < 0.01);
  }, percent);
  if (native) {
    const zoom = await native.evaluate(({ BrowserWindow }) =>
      BrowserWindow.getAllWindows()[0].webContents.getZoomFactor());
    assert.ok(Math.abs(zoom - percent / 100) < 0.01, "Native zoom " + zoom + " at " + percent);
  }
}

async function scale() {
  const settings = page.locator("#settings-body");
  const reset = settings.locator("#scale-controls [aria-live]");
  assert.equal(await reset.textContent(), "100%");
  await button("Zoom in", settings).click();
  await page.keyboard.press("Control+=");
  await checkScale(125);
  assert.equal(await reset.textContent(), "125%");
  const motion = settings.getByLabel("Logo animation", { exact: true });
  for (const name of ["Off", "System", "On"]) {
    await motion.click();
    await page.locator(".choice-popup:popover-open").getByRole("option", { name, exact: true }).click();
    assert.equal(await page.locator("html").getAttribute("data-logo-motion"), name.toLowerCase());
  }
  const theme = settings.getByLabel("Theme", { exact: true });
  await theme.click();
  const choices = page.locator(".choice-popup:popover-open");
  const popup = await choices.boundingBox();
  const field = await theme.boundingBox();
  assert.ok(Math.abs(popup.x - field.x) < 2 && Math.abs(popup.width - field.width) < 2,
    JSON.stringify({ popup, field }));
  assert.ok(popup.y > field.y + field.height && popup.y < field.y + field.height + 10);
  await capture("scale-menu");
  await page.keyboard.press("Escape");
  await choices.waitFor({ state: "hidden" });
  await capture("scale");
  await page.keyboard.press("Control+-");
  await checkScale(110);
  await button("Zoom out", settings).click();
  await checkScale(100);
  await page.keyboard.press("Meta+-");
  await checkScale(90);
  await reset.click();
  await checkScale(100);
  if (browser) {
    const viewport = page.viewportSize();
    await page.setViewportSize({ width: 900, height: 750 });
    await page.keyboard.press("Control+Shift+=");
    await checkScale(110);
    await page.keyboard.press("Control+=");
    await checkScale(125);
    assert.ok(await page.locator("#settings-dialog").evaluate(dialog =>
      dialog.scrollWidth === dialog.clientWidth && dialog.getBoundingClientRect().left < 2));
    await capture("scale-compact");
    for (let index = 0; index < 6; ++index) await page.keyboard.press("Control+=");
    await checkScale(200);
    assert.ok(await button("Zoom in", settings).isDisabled());
    assert.ok(await settings.evaluate(node => node.scrollWidth <= node.clientWidth));
    await capture("scale-maximum");
    await page.keyboard.press("Control+0");
    await page.setViewportSize(viewport);
  }
}

async function checkComet(selector, theme) {
  const ring = page.locator(selector);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await ring.waitFor();
  const motion = value => page.evaluate(name => document.documentElement.dataset.logoMotion = name, value);
  const count = () => ring.evaluate(svg => svg.getAnimations({ subtree: true }).length);
  assert.equal(await page.locator("html").getAttribute("data-logo-motion"), "on");
  assert.equal(await count(), 16, "Logo motion is independent of window animations by default");
  await motion("system");
  const still = await ring.evaluate(svg => {
    const ctx = document.createElement("canvas").getContext("2d");
    return Array.from(svg.children, dot => {
      ctx.fillStyle = getComputedStyle(dot).fill;
      ctx.fillRect(0, 0, 1, 1);
      return "#" + Array.from(ctx.getImageData(0, 0, 1, 1).data.slice(0, 3),
        channel => channel.toString(16).padStart(2, "0")).join("");
    });
  });
  assert.equal(still.length, 16);
  assert.equal(new Set(still).size, 16);
  assert.equal(still[0], theme === "dark" ? "#ff6157" : "#c92e26");
  assert.equal(await ring.evaluate(svg => svg.getAnimations({ subtree: true }).length), 0);

  await page.emulateMedia({ reducedMotion: "no-preference" });
  assert.equal(await count(), 16);
  await motion("off");
  assert.equal(await count(), 0);
  await motion("on");
  const frames = await ring.evaluate(svg => {
    const moving = svg.getAnimations({ subtree: true });
    const frames = [0, 100, 1600].map(ms => {
      for (const dot of moving) {
        dot.pause();
        dot.currentTime = ms;
      }
      return Array.from(svg.children, node => getComputedStyle(node).fill);
    });
    for (const dot of moving) dot.play();
    return frames;
  });
  const [start, step, wrap] = frames;
  assert.equal(new Set(start).size, 16);
  assert.deepEqual(step, [start.at(-1), ...start.slice(0, -1)]);
  assert.deepEqual(wrap, start);
  await page.waitForFunction(({ selector, start }) => Array.from(
    document.querySelector(selector).children, node => getComputedStyle(node).fill)
    .some((value, i) => value !== start[i]), { selector, start }, { timeout: 1500 });
}

async function signals() {
  if (native) await native.evaluate(({ Tray }) => {
    const update = Tray.prototype.setImage;
    globalThis.trayFrames = [];
    Tray.prototype.setImage = function (image) {
      globalThis.trayFrames.push({ bitmap: image.toDataURL(), scales: image.getScaleFactors() });
      update.call(this, image);
    };
    globalThis.restoreTray = () => {
      Tray.prototype.setImage = update;
      delete globalThis.trayFrames;
      delete globalThis.restoreTray;
    };
  });
  const themes = ["light", "dark"];
  const rows = [
    ["reader", "Review changes", "running", "--green"],
    ["pipeline", "Parallel review", "running", "--green", true],
    ["ready", "Build and review", "completed", "--text-3", true],
    ["settled", "Check release notes", "idle", "--text-3"],
    ["question", "Choose workspace", "waiting", "--amber"],
    ["planned", "Collect findings", "queued", "--amber"],
    ["stopping", "Stop trial", "stopping", "--amber", true],
    ["update", "Review findings", "idle", "--unread", false, true],
    ["reported", "Publish summary", "completed", "--unread", true, true],
    ["failed", "Check branch", "failed", "--red", true, true],
  ];
  for (const theme of themes) {
    const errors = await page.evaluate(async ({ rows, theme }) => {
      const { setThemePreference } = await import("/ui/dom.js");
      const { applyListEvent, drawSessions } = await import("/ui/sessions.js");
      setThemePreference(theme);
      const upsert = rows.map(([id, title, state, color, run, unseen], index) => ({
        id, title, state, unseen, updated_at: Date.now() - index,
      }));
      applyListEvent({ upsert });
      drawSessions();
      return rows.filter(([id, name, state, color, run]) => {
        const row = document.querySelector('#session-list [data-session="' + id + '"]');
        const marker = row.querySelector(".dot");
        const style = getComputedStyle(row);
        return style.getPropertyValue("--signal").trim() !== style.getPropertyValue(color).trim()
          || !marker;
      }).map(row => row[0]);
    }, { rows, theme });
    assert.deepEqual(errors, []);
    await checkComet(".brand .dot-ring", theme);
    if (native && theme === "light") {
      const frames = await native.evaluate(async () => {
        for (let n = 0; n < 25 && trayFrames.length < 3; n++)
          await new Promise(resolve => setTimeout(resolve, 50));
        return trayFrames;
      });
      assert.ok(new Set(frames.map(f => f.bitmap)).size >= 3);
      assert.deepEqual(frames[0].scales, [1, 2, 3, 4]);
      await page.evaluate(async () => (await import("/ui/dom.js")).setLogoMotion("off"));
      await assertTrayStill();
      await page.evaluate(async () => (await import("/ui/dom.js")).setLogoMotion("on"));
    }
    await capture("rail-" + theme);
  }
  await page.evaluate(async remove => {
    const { setThemePreference } = await import("/ui/dom.js");
    const { applyListEvent, drawSessions } = await import("/ui/sessions.js");
    applyListEvent({ remove });
    drawSessions();
    setThemePreference("system");
  }, rows.map(([id]) => id));
  if (native) {
    await assertTrayStill();
    await native.evaluate(() => restoreTray());
  }
}

async function assertTrayStill() {
  await native.evaluate(async () => {
    // Allow the IPC setting change to arrive, then observe two frame intervals.
    await new Promise(resolve => setTimeout(resolve, 100));
    const count = trayFrames.length;
    await new Promise(resolve => setTimeout(resolve, 250));
    if (trayFrames.length !== count) throw new Error("Tray is still moving");
  });
}

async function stage() {
  const control = button("Expand to full window");
  await control.click();
  await page.locator(".frame.in-stage").waitFor();
  assert.equal(await page.locator(".session").isVisible(), false);
  assert.equal(await page.locator("#sessions").isVisible(), false);
}

async function drawer() {
  await page.keyboard.press("Escape");
  await button("Expand to full window").waitFor();
  assert.ok(await page.locator(".session").isVisible());
}

async function send(message) {
  await page.locator("#text").fill(message);
  await page.locator("#send:enabled").click();
}

async function reply(text) {
  await page.locator(".turn-replies").getByText(text, { exact: true }).last().waitFor();
  await page.locator("#session-status[data-state='idle']").waitFor();
}

async function statusHub(settings) {
  const tabs = page.locator("#settings-tabs");
  const status = button("Status", tabs);
  const row = id => settings.locator('[data-row="' + id + '"]');
  const requestCount = () => sent.filter(item => item.message === "server/status").length;
  const before = requestCount();
  if (process.env.ZERO_WORKBENCH_SHOTS) {
    await tabs.evaluate(bar => {
      window.statusTimes = [];
      const body = document.getElementById("settings-body");
      bar.addEventListener("click", event => {
        if (event.target.closest("button")?.textContent !== "Status") return;
        const start = performance.now();
        const watch = new MutationObserver(() => {
          if (!body.querySelector(".status-report [data-row=shell]")) return;
          const end = performance.now();
          watch.disconnect();
          const request = performance.getEntriesByType("resource").findLast(entry =>
            entry.startTime >= start && entry.name.endsWith("/api/request"));
          window.statusTimes.push({
            total: end - start,
            start: request && request.startTime - start,
            wire: request?.duration,
            render: request && end - request.responseEnd,
          });
        });
        watch.observe(body, { childList: true, subtree: true });
      }, { capture: true });
    });
  }
  await status.click();
  await row("shell").waitFor();
  assert.equal(requestCount(), before + 1);
  assert.equal(await settings.locator("input, select, textarea, form").count(), 0);
  assert.equal(await page.locator("#settings-discard").isVisible(), false);
  assert.deepEqual(await settings.locator(".status-section h3").allTextContents(), ["Core", "Extensions"]);
  assert.equal(await settings.locator(".status-header [data-signal]").count(), 0);
  const core = settings.locator(".status-section").first();
  assert.deepEqual(await core.locator(".status-name").allTextContents(), ["Reasoning", "Sandbox & Shell"]);
  assert.equal(await core.locator('[data-signal=live]').count(), 2);
  assert.equal(await row("search").locator("[data-signal=off]").count(), 1);
  const client = settings.locator('[data-row^="pair-"]').first();
  await client.waitFor();
  const order = await settings.locator(".status-row").evaluateAll(rows => rows.map(item => item.dataset.row));
  assert.deepEqual(order.slice(0, 9), ["reasoning", "shell", "search", "stt", "tts", "image", "video",
    "browser", "desktop"]);
  for (const theme of ["light", "dark"]) {
    await page.evaluate(async value => (await import("/ui/dom.js")).setThemePreference(value), theme);
    await capture("status-" + theme);
  }
  if (browser) {
    const viewport = page.viewportSize();
    await page.setViewportSize({ width: 352, height: 696 });
    await capture("status-narrow");
    assert.ok(await settings.evaluate(node => node.scrollWidth === node.clientWidth));
    await page.setViewportSize(viewport);
  }
  await page.evaluate(async () => (await import("/ui/dom.js")).setThemePreference("system"));
  await button("Verify", settings).click();
  assert.ok(await row("reasoning").isVisible());
  await settings.getByText(/^Checked at /).waitFor();
  assert.equal(requestCount(), before + 2);
  assert.equal(sent.filter(item => item.message === "server/status").at(-1).verify, true);
  assert.equal(await core.locator('[data-signal=live]').count(), 2);
  await client.click();
  await settings.locator(".active-client:focus").waitFor();
  await capture("clients");
  await status.click();
  const settingReads = () => sent.filter(item => item.message === "setting/list").length;
  const previous = settingReads();
  await row("browser").click();
  await settings.locator("[data-computer-access][open]").waitFor();
  assert.equal(settingReads(), previous + 1);
  await settings.getByText(/Screen capture · /).waitFor();
  await status.click();
  await row("shell").click();
  await settings.locator('[data-area="sandbox"][open]').waitFor();
  for (const [id, key] of [["reasoning", "model"], ["stt", "stt_service"]]) {
    await status.click();
    await row(id).click();
    await settings.locator(`[data-session-setting="${key}"]:focus`).waitFor();
  }
  await capture("general");
  if (process.env.ZERO_WORKBENCH_SHOTS) {
    const timings = await page.evaluate(() => window.statusTimes);
    assert.equal(timings.length, 5);
    await writeFile(process.env.ZERO_WORKBENCH_SHOTS + "/" + (native ? "app" : "web") +
      "-status-ms.json", JSON.stringify(timings, null, 2) + "\n");
  }
}

async function layout() {
  await tab("Overview").waitFor();
  assert.equal(await page.getByRole("tab").count(), 4);
  assert.equal(await page.locator(".composer :is(select, input[type=checkbox])").count(), 0);
  for (const name of ["Attach file", "Dictate"]) {
    const control = button(name, page.locator("#composer"));
    await control.locator("svg").waitFor();
    assert.equal(await control.textContent(), "");
  }
  assert.deepEqual(await page.locator("#details select[data-session-setting]").evaluateAll(
    fields => fields.map(field => field.dataset.sessionSetting)), ["model", "thinking_effort", "mode"]);
  assert.equal(await page.locator("#details [data-session-setting=network]").count(), 0);
  const quick = page.getByRole("switch", { name: "Auto-speak" });
  assert.equal(await quick.isChecked(), false);
  await quick.check();
  await page.waitForFunction(() => {
    const voice = document.querySelector('#details [data-session-setting=auto_speak]');
    return voice?.checked && !voice.disabled && !voice.getAnimations({ subtree: true }).length;
  });
  assert.equal(await quick.isChecked(), true);
  await capture("auto-speak");
  const mode = page.locator("#details [data-session-setting=mode]");
  const popup = page.locator(".choice-popup:popover-open");
  const originalMode = await mode.inputValue();
  await mode.click();
  await popup.waitFor();
  await mode.click();
  await popup.waitFor({ state: "hidden" });
  await mode.press("Space");
  await popup.waitFor();
  await page.keyboard.press("End");
  assert.equal(await popup.locator(".current span").evaluate(node => node.firstChild.textContent), "full");
  await page.keyboard.press("Escape");
  assert.equal(await mode.inputValue(), originalMode);
  assert.ok(await mode.evaluate(node => node === document.activeElement));
  const rail = await page.locator(".sidebar-top-actions button").evaluateAll(buttons =>
    buttons.map(button => [button.offsetWidth, button.offsetHeight]));
  assert.equal(rail.length, 2);
  assert.deepEqual(rail[0], rail[1]);

  await page.locator("#settings-open").click();
  await page.locator("#build-info").waitFor();
  assert.match(await page.locator("#build-info").textContent(), /^Development build [a-f0-9]{12}$/);
  const settings = page.locator("#settings-body");
  for (const key of ["network", "subagents", "subagent_model", "subagent_effort", "search_service", "auto_speak"]) {
    assert.equal(await settings.locator(`[data-session-setting="${key}"]`).count(), 1);
  }
  const voice = settings.locator('[data-session-setting="auto_speak"]');
  assert.equal(await voice.inputValue(), "on");
  const services = settings.getByText("Services & media", { exact: true });
  await services.click();
  await voice.selectOption("off");
  await services.click();
  await page.waitForFunction(() => !document.querySelector('#details [data-session-setting=auto_speak]')?.checked);
  await scale();
  await statusHub(settings);
  await button("Defaults", settings).click();
  assert.equal(await settings.getByLabel("Queue messages during a turn").isChecked(), false);
  let releaseProbe;
  const hold = new Promise(resolve => { releaseProbe = resolve; });
  let probes = 0;
  const waitForHealth = async route => {
    if (route.request().postDataJSON()?.message === "server/health") {
      probes++;
      await hold;
    }
    await route.continue();
  };
  await page.route("**/api/request", waitForHealth);
  const tabs = page.locator("#settings-tabs");
  await promptStudio(settings, tabs);
  const copy = button("Copy Diagnostics", settings);
  try {
    await button("System Health", tabs).click();
    await settings.getByText("Checking this computer…").waitFor();
    await button("Advanced", tabs).click();
    await button("System Health", tabs).click();
    await settings.getByText("Checking this computer…").waitFor();
    assert.equal(await settings.locator(".error").count(), 0);
  } finally {
    releaseProbe();
  }
  await copy.waitFor();
  await page.unroute("**/api/request", waitForHealth);
  assert.equal(probes, 1);
  const healthAreas = await settings.locator(".health-list summary").allTextContents();
  assert.equal(healthAreas.length, 4);
  for (const title of ["Operating system", "Sandbox", "Python runtime", "ZERO_HOME storage"]) {
    assert.ok(healthAreas.some(text => text.includes(title)));
  }
  await settings.getByText("ZERO_HOME storage", { exact: true }).click();
  await capture("health");
  if (browser) await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await copy.click();
  const safe = native ? await native.evaluate(({ clipboard }) => clipboard.readText())
    : await page.evaluate(() => navigator.clipboard.readText());
  await button("Dismiss", page.locator(".notification")).click();
  assert.ok(!safe.includes("/") && !safe.includes("ZERO_HOME"));
  const records = JSON.parse(safe);
  assert.deepEqual(records.map(row => row.capability_id), ["python", "host", "sandbox", "home"]);
  assert.ok(records.every(row =>
    Object.keys(row).sort().join(",") === "capability_id,measurements,remedy_id,status"));
  await button("Check again", settings).click();
  await button("Updates", page.locator("#settings-tabs")).click();
  await settings.getByText("Development build", { exact: true }).waitFor();
  assert.deepEqual(await settings.locator(".update-track h3").allTextContents(), ["Engine", "Desktop"]);
  assert.equal(await settings.locator(".updates button").count(), 0);
  assert.ok(await page.locator("#updates-open").isHidden());
  if (native) {
    await button("General", page.locator("#settings-tabs")).click();
    await native.evaluate(({ Menu }) => Menu.getApplicationMenu().items.flatMap(e => e.submenu?.items || [])
      .find(item => item.label === "Check for Updates…").click());
    await settings.getByText("Development build", { exact: true }).waitFor();
  }
  await button("About ZERO", page.locator("#settings-tabs")).click();
  const installation = settings.locator(".system-paths");
  await installation.waitFor();
  assert.equal(await installation.getByText("Desktop shell", { exact: true }).count(), native ? 1 : 0);
  assert.match(await installation.innerText(), /0\.8\.0 · [a-f0-9]{12}/);
  assert.equal(await settings.locator(".system-license").count(), 2);
  await capture("about");
  await settings.getByText("Third-party notices", { exact: true }).click();
  assert.ok((await settings.locator(".system-license[open] pre").innerText()).length > 100);
  await button("Connections", page.locator("#settings-tabs")).click();
  await button("MCP servers", settings).click();
  await settings.getByText("Terminal setup", { exact: true }).click();
  const guide = settings.locator(".connection-start code");
  assert.deepEqual(await guide.allTextContents(),
    ["agents/zero/scripts/zero-dev mcp add NAME --url URL",
      "agents/zero/scripts/zero-dev mcp add NAME -- COMMAND"]);
  if (!native) {
    const viewport = page.viewportSize();
    await page.setViewportSize({ width: 380, height: 738 });
    for (const line of await guide.all()) {
      const wrapped = await line.evaluate(node => {
        const selection = window.getSelection();
        selection.selectAllChildren(node);
        const copied = selection.toString();
        selection.removeAllRanges();
        const positions = [...node.querySelectorAll("span")].map(part => {
          const range = new Range();
          range.selectNodeContents(part);
          return [...range.getClientRects()].map(rect => rect.y);
        });
        return { copied, positions };
      });
      assert.equal(wrapped.copied, await line.textContent());
      assert.deepEqual(wrapped.positions.map(rows => rows.length), [1, 1]);
      assert.ok(wrapped.positions[0][0] < wrapped.positions[1][0]);
    }
    await page.setViewportSize(viewport);
  }
  const refreshed = page.waitForResponse(response =>
    response.request().method() === "POST" && response.request().postDataJSON()?.message === "mcp/list");
  await button("Refresh servers", settings).click();
  await refreshed;
  const setup = settings.locator(".connection-start details");
  await settings.locator(".connection-start details[open]").waitFor();
  await setup.locator("summary").click();
  await button("Models", settings).click();
  await button("MCP servers", settings).click();
  await settings.locator(".connection-start details:not([open])").waitFor();
  assert.ok(!sent.some(request => request.message === "mcp/add"));
  await button("Credentials", settings).click();
  await button("Connect a model", settings).click();
  await settings.locator('[data-accounts-owner="model"] [data-server]').first().waitFor();
  await capture("connections");
  await page.locator("#settings-close").click();
  const geometry = () => page.locator("#panel-tabs button:visible").evaluateAll(tabs => tabs.map(tab => {
    const box = tab.getBoundingClientRect();
    const name = tab.querySelector(".tab-label");
    return [box.x, box.y, box.width, box.height, name.offsetWidth > 0];
  }));
  for (const full of [false, true]) {
    if (full) await stage();
    const before = await geometry();
    assert.ok(before.every(rect => rect[2] === before[0][2] && rect[4] === full));
    for (const name of ["Agents", "Tasks", "Files & Diff", "Overview"]) {
      await tab(name).click();
      assert.deepEqual(await geometry(), before);
    }
    if (full) await drawer();
  }
  const handle = page.getByRole("separator", { name: "Resize side panel" });
  const width = async () => (await page.locator("#details").boundingBox()).width;
  const original = await width();
  await handle.press("ArrowLeft");
  assert.equal(await width(), original + 16);
  await handle.press("ArrowRight");
  const toggle = page.locator("#details-toggle");
  const anchor = await toggle.boundingBox();
  assert.equal(await toggle.getAttribute("aria-expanded"), "true");
  await toggle.click();
  assert.deepEqual(await toggle.boundingBox(), anchor);
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator("#details").boundingBox(), null);
  await page.locator("#details-toggle").click();
  await tab("Overview").press("End");
  assert.equal(await tab("Files & Diff").getAttribute("aria-selected"), "true");
  await tab("Overview").click();
  await page.keyboard.press("Control+Shift+Enter");
  await page.locator(".frame.in-stage").waitFor();
  assert.deepEqual(await toggle.boundingBox(), anchor);
  await button("Return to side panel").click();
  assert.equal(await width(), original);
  if (!native) {
    const size = page.viewportSize();
    await toggle.click();
    await page.setViewportSize({ width: 820, height: 720 });
    const sessions = page.locator("#sessions");
    const chat = page.locator("#session");
    // The chat stays beside either the project rail or the active drawer.
    await sessions.waitFor();
    await chat.waitFor();
    const tabletAnchor = await toggle.boundingBox();
    await toggle.click();
    await tab("Overview").waitFor();
    assert.equal(await sessions.isVisible(), false);
    assert.ok(await chat.isVisible());
    assert.deepEqual(await toggle.boundingBox(), tabletAnchor);
    await page.locator("#back").click();
    await sessions.waitFor();
    assert.equal(await toggle.getAttribute("aria-expanded"), "false");
    await toggle.click();
    await page.setViewportSize({ width: 320, height: 720 });
    await stage();
    const phone = await geometry();
    assert.equal(phone.length, 4);
    assert.equal(phone[0][1], phone[1][1]);
    assert.equal(phone[2][1], phone[3][1]);
    assert.ok(phone[2][1] > phone[0][1]);
    const controls = await page.locator("#stage-toggle").boundingBox();
    for (const [x, y, width, height, label] of phone) {
      assert.ok(label && x >= 0 && x + width <= controls.x && y >= 0 && height >= 40);
    }
    await page.setViewportSize(size);
    await drawer();
  }
}

const unread = id => page.locator("#tab-" + id + " .tab-badge:not([hidden])");

async function boards() {
  assert.equal(await unread("orchestration").count(), 0);
  await send("/help");
  const help = page.locator("dialog[open] .help-commands");
  for (const name of ["/project", "/agents", "/boards", "/accounts", "/orchestration", "/update"]) {
    await help.getByText(name, { exact: true }).waitFor();
  }
  await page.keyboard.press("Escape");
  await send("/agents");
  await page.locator("#tab-orchestration[aria-selected=true]").waitFor();
  await tab("Overview").click();
  await send("/boards");
  await page.locator("#tab-orchestration[aria-selected=true]").waitFor();
  await page.locator(".board-post mark").getByText("@all", { exact: true }).waitFor();
  const picker = page.locator(".board select");
  assert.ok(await picker.isHidden());
  await page.locator(".board-title").getByText("Release · 1 post", { exact: true }).waitFor();
  await page.getByLabel("Board post").fill("Second post @" + entry.session);
  await stage();
  await button("Post").click();
  await page.locator('.board-post[data-seq="2"] mark').waitFor();
  // A separate human client changes the board while the studio is watching.
  const result = await page.evaluate(async board => {
    const response = await fetch("/api/request", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: "board/command", action: "post", board_id: board,
        text: "From another client", id: "another",
      }),
    });
    return response.json();
  }, entry.board);
  assert.ok(result.ok, result.error);
  await page.locator('.board-post[data-seq="3"]').getByText("From another client").waitFor();
  await page.locator(".board-title").getByText("Release · 3 posts", { exact: true }).waitFor();
  assert.equal(await unread("orchestration").count(), 0);
  await tab("Overview").click();
  const extra = await page.evaluate(async session => {
    const { change } = await import("/ui/api.js");
    return change("board/command", { action: "open", name: "Notes", members: [session] });
  }, entry.session);
  await unread("orchestration").waitFor();
  await tab("Agents").click();
  assert.equal(await unread("orchestration").count(), 0);
  await picker.waitFor();
  assert.equal(await picker.inputValue(), entry.board);
  await picker.selectOption(extra.board.board_id);
  await page.locator(".board-feed").getByText("No posts yet.").waitFor();
  await picker.selectOption(entry.board);
  await page.locator('.board-post[data-seq="3"]').getByText("From another client").waitFor();
  await drawer();
}

async function launchAgain(...args) {
  const env = { ...process.env };
  delete env.ZERO_DESKTOP_START;
  assert.ok(env.ZERO_DEV_HOME && env.ZERO_DEV_HOME === env.ZERO_HOME);
  await promisify(execFile)(entry.devCommand, ["app", ...args], { env, timeout: 15000 });
}

function desktopOffer(route) {
  const request = route.request().postDataJSON();
  if (request.message !== "server/update" || request.action !== "status") return route.continue();
  return route.fulfill({ json: {
    ok: true, installed: true, engine: { current: "0.8.0" },
    shell: { installed: true, registered: true, launchable: true, available: true,
      current: "0.8.0", latest: "0.8.1", kind: "nsis", action: "install" },
  } });
}

async function delayedDesktopUpdate(editor, draft) {
  // Pause each native step independently. Use the actual preload bridge,
  // editor and modal, without a real installer or a network download.
  await native.evaluate(({ ipcMain }) => {
    ipcMain.removeHandler("workbench:update");
    ipcMain.removeHandler("workbench:finish-update");
    ipcMain.handle("workbench:update", () => new Promise(resolve => {
      globalThis.downloaded = () => resolve({ ticket: "verified", version: "0.8.1" });
    }));
    ipcMain.handle("workbench:finish-update", (_, ticket, approved) => {
      globalThis.decision = { ticket, approved };
      if (approved) return new Promise((_, reject) => {
        globalThis.failInstaller = () => reject(new Error("Installer unavailable"));
      });
    });
  });
  const before = await editor.inputValue();
  let previous;
  await page.route("**/api/request", desktopOffer);
  try {
    for (const approved of [true, false]) {
      await page.locator("#settings-open").click();
      previous ||= await page.locator("#settings-current").innerText();
      await button("Updates", page.locator("#settings-tabs")).click();
      await button("Update Desktop", page.locator("#settings-body")).click();
      await page.locator("#settings-close").click();
      await page.locator("#settings-body:empty").waitFor({ state: "attached" });
      if (!approved) await editor.fill(draft);
      await native.evaluate(() => globalThis.downloaded());
      if (approved) {
        const guard = page.getByText("Installing ZERO Desktop…", { exact: true });
        await guard.waitFor();
        await page.keyboard.press("Escape");
        await editor.focus();
        await page.keyboard.insertText("prevented");
        assert.ok(await guard.isVisible());
        assert.equal(await editor.inputValue(), before);
        await native.evaluate(() => globalThis.failInstaller());
      }
      const feedback = page.locator("body > .notification");
      assert.match(await feedback.innerText(), approved ? /Installer unavailable/ : /Finish your drafts/);
      await button("Dismiss", feedback).click();
      assert.deepEqual(await native.evaluate(() => globalThis.decision), { ticket: "verified", approved });
      assert.equal(await editor.inputValue(), approved ? before : draft);
    }
  } finally {
    await page.unroute("**/api/request", desktopOffer);
  }
  await page.locator("#settings-open").click();
  await button(previous, page.locator("#settings-tabs")).click();
  await page.locator("#settings-close").click();
}

async function dirtyDesktopUpdate() {
  await page.locator("#settings-open").click();
  const previous = await page.locator("#settings-current").innerText();
  await page.route("**/api/request", desktopOffer);
  try {
    await button("Updates", page.locator("#settings-tabs")).click();
    await button("Update Desktop", page.locator("#settings-body")).click();
    const notice = page.locator("#settings-dialog > .notification");
    await notice.getByText("Finish your drafts before closing Desktop for this update.", { exact: true }).waitFor();
    await button("Dismiss", notice).click();
  } finally {
    await page.unroute("**/api/request", desktopOffer);
  }
  await button("Check for updates", page.locator("#settings-body")).click();
  await page.locator("#settings-body").getByText("Development build", { exact: true }).waitFor();
  await button(previous, page.locator("#settings-tabs")).click();
  await page.locator("#settings-close").click();
}

async function files() {
  await tab("Files & Diff").click();
  const file = page.locator('.file-list [data-path="release notes.txt"]');
  await file.click();
  const editor = page.getByLabel("Edit release notes.txt");
  const before = await editor.inputValue();
  const draft = before.replace("Opening note", "First edit").replace("Closing note", "Last edit");
  if (native) await delayedDesktopUpdate(editor, draft);
  else await editor.fill(draft);
  assert.equal(await page.evaluate(async () => (await import("/ui/dom.js")).state.hasFileEdits()), true);
  await editor.press("Control+f");
  assert.ok(await page.locator("#session-find").isHidden());
  assert.equal(await editor.inputValue(), draft);
  if (native) {
    const boot = await page.evaluate(() => performance.timeOrigin);
    await dirtyDesktopUpdate();
    assert.equal(await editor.inputValue(), draft);
    // A healthy renderer with stale browser credentials must recover in
    // place. The editor still owns the only copy of its unsaved changes.
    await page.evaluate(() => localStorage.setItem("zero.browser", "expired"));
    await native.evaluate(async ({ BrowserWindow }) => {
      await BrowserWindow.getAllWindows()[0].webContents.session.clearStorageData({ storages: ["cookies"] });
    });
    await launchAgain();
    await page.waitForFunction(() => localStorage.getItem("zero.browser") !== "expired");
    assert.equal(await editor.inputValue(), draft);
    await launchAgain(entry.work);
    await page.waitForFunction(() => location.hash === "#view=new");
    await tab("Overview").click();
    await page.locator(".workspace-path").filter({ hasText: entry.work }).waitFor();
    await launchAgain("--cd", entry.directory);
    await page.waitForFunction(id => location.hash === "#session=" + id, entry.session);
    await native.evaluate(({ dialog }, folder) => {
      dialog.showOpenDialog = async (win, options) => {
        if (!options.properties.includes("openDirectory")) throw new Error("Expected a folder picker");
        return { canceled: false, filePaths: [folder] };
      };
    }, entry.work);
    // Use the nested desktop's actual menu accelerator, outside DevTools.
    await writeFile("open-folder", "");
    await page.waitForFunction(() => location.hash === "#view=new");
    await tab("Overview").click();
    await page.locator(".workspace-path").filter({ hasText: entry.work }).waitFor();
    await launchAgain("new", "--cd", entry.directory);
    await page.waitForFunction(() => location.hash === "#view=new");
    await tab("Overview").click();
    await page.locator(".workspace-path").filter({ hasText: entry.directory }).waitFor();
    await launchAgain("-r");
    await page.waitForFunction(() => location.hash === "#view=sessions");
    await launchAgain("--session", entry.session);
    await page.waitForFunction(id => location.hash === "#session=" + id, entry.session);
    assert.equal(await page.evaluate(() => performance.timeOrigin), boot);
    await tab("Files & Diff").click();
    await file.click();
  }
  await stage();
  assert.equal(await editor.inputValue(), draft);
  await editor.press("Control+s");
  const appState = await page.evaluateHandle(async () => (await import("/ui/dom.js")).state);
  await page.waitForFunction(state => !state.hasFileEdits(), appState);
  await appState.dispose();
  await page.getByText("Saved release notes.txt", { exact: true }).waitFor();
  await button("Changes").click();
  await page.locator(".hunk").nth(1).waitFor();
  await button("Stage hunk").first().click();
  await page.waitForFunction(() => document.querySelectorAll(".hunk").length === 1);
  assert.match(await page.locator(".hunk").innerText(), /\+Last edit/);
  const compare = page.getByLabel("Compare changes");
  await compare.selectOption("staged");
  await button("Unstage hunk").waitFor();
  assert.match(await page.locator(".hunk").innerText(), /\+First edit/);
  await button("Unstage hunk").click();
  await page.getByText("No changes in this comparison.").waitFor();
  await compare.selectOption("branch");
  await page.locator(".hunk").nth(1).waitFor();
  assert.equal(await button("Stage hunk").count(), 0);
  await drawer();
  await button("Workspace").click();
  await file.click();
  await editor.fill("Draft from the old revision");
  const expected = await readFile(entry.path);
  const concurrent = "A change on disk";
  await writeFile(entry.path, concurrent);
  await button("Save", page.locator(".file-caption")).click();
  await page.locator(".file-pane .error").waitFor();
  assert.equal(await readFile(entry.path, "utf8"), concurrent);
  assert.equal(await editor.inputValue(), "Draft from the old revision");
  await writeFile(entry.path, expected);
  await button("Reload").click();
  await button("Cancel", page.locator(".confirm-dialog")).click();
  assert.equal(await editor.inputValue(), "Draft from the old revision");
  await button("Reload").click();
  await button("Discard edits").click();
  await page.waitForFunction(text => document.querySelector(".file-editor")?.value === text, draft);
}

async function approvalsAndDelivery() {
  await tab("Overview").click();
  await send("Record the review plan.");
  const diff = page.locator('#ask[data-tool="memory"] .diff-block');
  await diff.waitFor();
  assert.ok((await diff.textContent()).includes("\n+" + entry.memory.replaceAll("\n", "\n+")));
  const additions = await diff.locator(".addition").all();
  assert.ok(additions.length >= 2);
  for (const addition of additions) assert.ok(await addition.isVisible());
  const question = await page.locator("#ask").getAttribute("data-ask");
  const order = () => page.locator("#session-list [data-session]").evaluateAll(els =>
    els.map(el => el.dataset.session));
  const before = await order();
  await page.locator("#new-session").click();
  await page.locator("#ask").waitFor({ state: "hidden" });
  await page.locator("#text").press("Alt+ArrowDown");
  await diff.waitFor();
  assert.equal(await page.locator("#ask").getAttribute("data-ask"), question);
  assert.deepEqual(await order(), before);
  await button("Yes", page.locator("#ask")).click();
  await reply("Plan recorded.");
  assert.equal(sent.filter(item => item.message === "session/submit" && item.reply_to === question).length, 1);
  const mode = page.locator("#details").getByLabel("Mode", { exact: true });
  await mode.click();
  const options = page.getByRole("listbox", { name: "Mode", exact: true });
  await options.getByRole("option").filter({ hasText: /^full/ }).click();
  await page.waitForFunction(() => document.querySelector("[data-session-setting=mode]").value === "full"
    && !document.querySelector("[data-session-setting=mode]").disabled);
  await send("Write and present the report.");
  const activity = page.locator(".turn").last();
  await activity.locator(".turn-progress.active").click();
  await activity.locator(".reasoning:visible").filter({ hasText: "The file is ready" }).waitFor();
  await activity.locator(".reasoning strong").filter({ hasText: "The file is ready." }).waitFor();
  const progress = activity.locator(".turn-progress .dot-ring");
  assert.ok(await progress.isVisible());
  const phase = () => progress.evaluate(svg =>
    Array.from(svg.children, node => getComputedStyle(node).fill));
  const start = await phase();
  await capture("activity-live");
  await page.waitForFunction(({ initial, start }) => performance.now() - initial >= 160 &&
    Array.from(document.querySelectorAll(".turn-progress.active .dot-ring circle"))
      .some((circle, i) => getComputedStyle(circle).fill !== start[i % start.length]),
    { initial: await page.evaluate(() => performance.now()), start }, { timeout: 1300 });
  assert.notDeepEqual(await phase(), start);
  await capture("activity-next");
  await reply("File delivered.");
  assert.equal(await activity.locator("details.reasoning").count(), 0);
  assert.equal(await activity.locator(".reasoning:visible").count(), 2);
  assert.equal(await activity.locator(".reasoning code").innerText(), "report.txt");
  await unread("files").waitFor();
  await capture("activity");
  await page.locator(".pinned-files button").first().click();
  assert.equal(await unread("files").count(), 0);
  await page.locator(".attachment-preview").getByText("Delivered copy").waitFor();
  await stage();
  await button("Changes").click();
  await page.getByLabel("Compare changes").selectOption("turn");
  const details = page.locator(".turn-edits details");
  await details.getByText("write_file · report.txt").click();
  assert.equal(await details.locator("pre").textContent(), "Delivered copy\n");
  await page.getByLabel("Compare changes").selectOption("unstaged");
  await details.waitFor({ state: "detached" });
  await page.getByLabel("Compare changes").selectOption("turn");
  await details.locator("pre").waitFor();
  await drawer();
}

async function desktopFeatures() {
  const shell = page.locator(".native-terminal");
  const draft = page.locator("#text");
  await tab("Tasks").click();
  assert.equal(await button("Open terminal").count(), 1);
  if (!native) {
    assert.equal(await page.evaluate(() => typeof window.zeroDesktop), "undefined");
  } else {
    assert.equal(await page.evaluate(() => typeof window.require), "undefined");
    const shortcuts = await page.evaluate(() => window.zeroDesktop.shortcuts());
    assert.equal(shortcuts.summon, "CommandOrControl+Shift+Space");
    assert.equal(shortcuts.context, "CommandOrControl+Shift+Alt+Space");
    assert.equal(await button("Insert clipboard").count(), 0);
    const row = page.locator('#session-list [data-session="' + entry.session + '"]');
    await row.hover();
    await row.locator(".session-actions > button").click();
    await button("Copy link").click();
    const link = new URL(page.url()).origin + "/#session=" + encodeURIComponent(entry.session);
    assert.equal(await native.evaluate(({ clipboard }) => clipboard.readText()), link);
    await page.evaluate(() => window.zeroDesktop.copyText("Nested clipboard"));
    assert.equal(await native.evaluate(({ clipboard }) => clipboard.readText()), "Nested clipboard");
    assert.equal(await draft.inputValue(), "");

    // Use a real OS-backed File, as opposed to in-memory File or Blob data.
    const requests = [];
    page.on("request", request => {
      if (request.method() === "POST" && new URL(request.url()).pathname.startsWith("/api/attachments")) {
        requests.push(request.method());
      }
    });
    const input = await page.evaluateHandle(() => {
      const field = document.createElement("input");
      field.type = "file";
      document.body.append(field);
      return field;
    });
    await input.asElement().setInputFiles(entry.path);
    await input.evaluate(field => {
      const dataTransfer = new DataTransfer();
      dataTransfer.items.add(field.files[0]);
      const drop = new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer });
      document.querySelector("#composer").dispatchEvent(drop);
      field.remove();
    });
    assert.equal((await draft.inputValue()).trim(), JSON.stringify(entry.path));
    assert.deepEqual(requests, []);
    await draft.fill("");
  }
  await button("Open terminal").click();
  await shell.locator(".xterm-rows").waitFor();
  await shell.locator("textarea:focus").waitFor({ state: "attached" });
  await page.keyboard.press("Control+f");
  assert.equal(await page.locator("#session-find").isVisible(), false);
  assert.equal(await shell.locator("textarea:focus").count(), 1);
  await page.keyboard.type("PS1='work $ '; clear; printf 'TERM-%s\\n' $((21*2)); pwd; stty size");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelector(".xterm-rows")?.innerText.includes("TERM-42"));
  await page.keyboard.type("zero server status >/dev/null && printf 'IN-DRAWER-%s\\n' $((3*7))");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelector(".xterm-rows")?.innerText.includes("IN-DRAWER-21"));
  const output = await shell.innerText();
  assert.ok(output.replaceAll("\n", "").includes(entry.directory), output);
  const size = await shell.boundingBox();
  await stage();
  await page.waitForFunction(width => document.querySelector(".xterm-rows").clientWidth > width,
    size.width);
  await shell.click();
  await shell.locator("textarea:focus").waitFor({ state: "attached" });
  const originalColumns = await shell.locator(".xterm-rows").evaluate(node => node.clientWidth);
  await page.keyboard.press("Control+=");
  await checkScale(110);
  await page.waitForFunction(width => document.querySelector(".xterm-rows").clientWidth < width,
    originalColumns);
  assert.ok(await shell.locator("textarea:focus").count());
  if (process.env.ZERO_WORKBENCH_SHOTS) {
    await page.keyboard.type("PS1='work $ '; clear; printf 'TERM-%s\\n' $((21*2)); stty size");
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => {
      const screen = document.querySelector(".xterm-rows").innerText;
      return screen.trimStart().startsWith("TERM-42") && screen.includes("work $");
    });
    await capture("terminal-zoom");
  }
  await page.keyboard.press("Control+0");
  await checkScale(100);
  await page.waitForFunction(width => document.querySelector(".xterm-rows").clientWidth === width,
    originalColumns);
  const area = await shell.boundingBox();
  const usage = await page.locator("#usage").boundingBox();
  assert.ok(area.y + area.height <= usage.y, "The last terminal row stays above session usage");
  await shell.click();
  await page.keyboard.type("printf 'STAGE-%s\\n' $((23*2))");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelector(".xterm-rows")?.innerText.includes("STAGE-46"));
  await page.keyboard.press("Escape");
  assert.ok(await page.locator(".frame.in-stage").isVisible(), "The PTY receives Escape in full window");
  await button("Return to side panel").click();
  await tab("Files & Diff").click();
  await tab("Tasks").click();
  assert.ok((await shell.innerText()).includes("TERM-42"));
  await button("Close terminal").click();
  await shell.waitFor({ state: "detached" });
}

async function summon() {
  const hidden = await native.evaluate(async ({ BrowserWindow, clipboard }) => {
    const win = BrowserWindow.getAllWindows()[0];
    await clipboard.writeText("Check the running task.");
    win.close();
    return !win.isVisible() && !win.isDestroyed();
  });
  assert.ok(hidden);
  // The driver sends a real global keyboard chord on the isolated display.
  await writeFile("summon", "");
  await page.waitForFunction(() => document.visibilityState === "visible");
  await native.evaluate(async ({ BrowserWindow }) => {
    const win = BrowserWindow.getAllWindows()[0];
    if (!win.isVisible()) await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("Summon did not restore the workbench.")), 5000);
      win.once("show", () => { clearTimeout(timeout); resolve(); });
    });
  });
  assert.equal(await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1);
  assert.ok(await native.evaluate(async ({clipboard}) =>
    (await clipboard.readText()) === "Check the running task."));
  assert.equal(await page.locator("#text").inputValue(), "");
  await writeFile("context", "");
  await page.waitForFunction(() => document.querySelector("#text").value === "Check the running task.");
  await page.locator("#text").fill("");
}

async function computer() {
  await send("Open the local preview.");
  await reply("Preview open.");
  await tab("Desktop").click();
  const image = page.locator(".desktop-image");
  await page.waitForFunction(() => document.querySelector(".desktop-image")?.naturalWidth > 0);
  const small = await image.evaluate(img => img.naturalWidth);
  assert.ok(small <= 720);
  await stage();
  await page.waitForFunction(small => document.querySelector(".desktop-image")?.naturalWidth > small, small);
  assert.ok(sent.some(item => item.message === "computer/preview" && item.size === 1600));
  await drawer();
  await send("Switch to the private window.");
  await page.locator('#ask[data-kind="sign_in"]').waitFor();
  await stage();
  const panel = page.locator("#panel-desktop");
  assert.equal(await panel.locator("img,input,textarea").count(), 0);
  await panel.getByText("View the private test window.", { exact: false }).waitFor();
  if (!native) {
    const size = page.viewportSize();
    await page.setViewportSize({ width: 320, height: 720 });
    const desktop = await tab("Desktop").boundingBox();
    const controls = await page.locator("#stage-toggle").boundingBox();
    const files = await tab("Files & Diff").boundingBox();
    assert.equal(desktop.y, files.y);
    assert.ok(files.x + files.width <= desktop.x && desktop.x + desktop.width <= 320);
    assert.ok(desktop.y >= controls.y + controls.height);
    await page.setViewportSize(size);
  }
  const count = () => sent.filter(item => item.message === "computer/preview").length;
  const paused = count();
  const handoff = button("Go to private window", panel);
  if (native) {
    // This is a plain local page in a fresh profile on the nested display.
    const focused = page.waitForResponse(response =>
      new URL(response.url()).pathname === "/api/request"
      && response.request().postDataJSON().message === "computer/focus_sign_in");
    await handoff.click();
    const result = await (await focused).json();
    assert.ok(result.ok, result.error);
    assert.equal(result.focused, true, "Private sign-in window received focus");
    await native.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows()[0];
      win.restore();
      win.focus();
    });
  } else {
    assert.ok(await handoff.isVisible());
  }
  assert.equal(count(), paused);
  await button("Done signing in", panel).click();
  await page.locator("#ask").waitFor({ state: "hidden" });
  await page.keyboard.press("Escape");
  await reply("Control returned.");
  assert.equal(await page.locator(".private-window").count(), 0);
}

async function jobs() {
  await tab("Overview").click();
  await send("Stream output to a background job.");
  await reply("Job running.");
  await unread("tasks").waitFor();
  await capture("task-unread");
  await tab("Tasks").click();
  assert.equal(await unread("tasks").count(), 0);
  if (native) await summon();
  const job = page.locator('.job-group[data-group="Running"] .job');
  await job.locator("summary").waitFor();
  const box = await job.boundingBox();
  assert.ok(box.height <= 34);
  assert.equal(await job.evaluate(node => node.scrollWidth <= node.clientWidth), true);
  const clock = job.locator("summary time");
  const first = await clock.innerText();
  const reads = sent.filter(item => item.message === "job/read").length;
  await page.waitForFunction(initial => {
    const time = document.querySelector(".job[data-state=running] summary time");
    return time && time.textContent !== initial;
  }, first);
  assert.deepEqual(await job.boundingBox(), box);
  assert.equal(sent.filter(item => item.message === "job/read").length, reads);
  await job.locator("summary").click();
  await job.locator("pre").filter({ hasText: "phase one" }).waitFor();
  assert.ok(!(await job.locator("pre").textContent()).includes("phase two"));
  const signal = entry.directory + "/.release-output";
  await writeFile(signal, "");
  await job.locator("pre").filter({ hasText: "phase two" }).waitFor();
  await unlink(signal);
  assert.ok((await job.locator("time").textContent()).endsWith("s"));
  assert.ok(sent.filter(item => item.message === "job/read").length >= 2);
  await button("Stop", job).click();
  await job.waitFor({ state: "detached" });
  const finished = page.locator('.job-group[data-group="Finished"]');
  await finished.locator("summary").first().click();
  await finished.getByText("Stopped by you").waitFor();
  assert.equal(await unread("tasks").count(), 0);
}

async function roster() {
  await tab("Agents").click();
  await send("Ask the reader to review the evidence.");
  const child = page.locator(".flow-node").filter({ hasText: "Reader" });
  await child.locator(".flow-open").waitFor();
  assert.equal(await child.locator(".flow-profile").count(), 0);
  assert.ok((await child.boundingBox()).height <= 42);
  // A direct message to an agent steers once, even with global queueing enabled.
  const settings = page.locator("#settings-body");
  const queue = settings.getByLabel("Queue messages during a turn");
  await page.locator("#settings-open").click();
  assert.equal(await page.locator("#settings-current").innerText(), "Connections");
  await button("General", page.locator("#settings-tabs")).click();
  assert.equal(await button("Defaults", settings).getAttribute("aria-pressed"), "true");
  await queue.check();
  await button("Apply changes").click();
  await page.locator("#settings-dialog").waitFor({ state: "hidden" });
  await page.locator("#settings-open").click();
  await button("Defaults", settings).click();
  assert.ok(await queue.isChecked());
  await page.locator("#settings-close").click();
  await stage();
  await child.getByText("Subagent", { exact: true }).waitFor();
  await child.locator(".flow-info").click();
  await child.getByText(entry.role, { exact: true }).waitFor();
  await button("Message", child).waitFor();
  await button("Message", child).click();
  await page.locator("#text:focus").waitFor();
  assert.equal(await page.locator("#session-title").textContent(), "Reader");
  assert.equal(await page.locator("#queue").count(), 0);
  const steer = page.waitForRequest(request =>
    request.url().endsWith("/api/request") && request.postDataJSON()?.message === "session/submit");
  await send("Keep this review short.");
  assert.equal((await steer).postDataJSON().when_busy, "steer");
  await page.locator("#session-status[data-state='idle']").waitFor();
  const next = page.waitForRequest(request =>
    request.url().endsWith("/api/request") && request.postDataJSON()?.message === "session/submit");
  await send("And include the source.");
  assert.equal((await next).postDataJSON().when_busy, "queue");
  await page.locator('.flow-node[data-agent="' + entry.session + '"] .flow-open').click();
  await page.locator("#session-title").filter({ hasText: "Check the launch" }).waitFor();
  const reader = await child.getAttribute("data-agent");
  const original = page.locator(`#session-list [data-session="${reader}"]`);
  const parent = page.locator(`#session-list [data-session="${entry.session}"]`);
  const shortcut = page.locator(`#session-list [data-shortcut="${reader}"]`);
  await original.locator(".session-actions > button").click();
  await button("Pin", original).click();
  await shortcut.locator(".where").filter({ hasText: "Check the launch" }).waitFor();
  await parent.locator(".tree-toggle").click();
  await shortcut.click();
  await page.locator("#session-title").filter({ hasText: "Reader" }).waitFor();
  await shortcut.locator(".state.idle").waitFor({ state: "attached" });
  assert.ok(await original.isHidden());
  await tab("Overview").click();
  assert.equal(await tab("Overview").getAttribute("aria-selected"), "true");
  await page.locator("#details [data-session-setting=model]").waitFor();
  assert.equal(await page.locator("#details .session-family, #details .tree-session").count(), 0);
  await tab("Overview").evaluate(node => Promise.allSettled(
    node.getAnimations().map(animation => animation.finished)));
  await capture("pinned-child");
  await shortcut.locator(".session-actions > button").click();
  await button("Show in sidebar", shortcut).click();
  await original.waitFor();
  await original.locator(".session-actions > button").click();
  await button("Unpin", original).click();
  await shortcut.waitFor({ state: "detached" });
  await parent.click();
  await page.locator("#session-title").filter({ hasText: "Check the launch" }).waitFor();
}

async function openWindow(url = entry.url) {
  page = native ? await native.firstWindow({ timeout: 16000 }) : await context.newPage();
  page.setDefaultTimeout(9500);
  page.on("pageerror", (error) => failures.push(error.message));
  page.on("request", request => {
    if (new URL(request.url()).pathname === "/api/request") {
      const { message, session, reply_to, surface, size, verify } = request.postDataJSON();
      sent.push({ message, session, reply_to, surface, size, verify });
    }
  });
  if (browser) await page.goto(url);
  await page.locator("#new-session:enabled").waitFor();
}

async function modelPickers() {
  const shot = view => capture(view, process.env.ZERO_MODEL_PICKER_SHOTS || "");
  const settings = page.locator("#settings-body");
  const tabs = page.locator("#settings-tabs");
  const picker = page.locator("#details [data-session-setting=model]");
  const popup = page.locator(".model-popup:popover-open");
  const manager = settings.locator(".model-manager");
  const box = name => manager.getByRole("checkbox", { name, exact: true });
  const counts = manager.locator(".model-summary strong");
  const rows = manager.locator("li:visible");
  const directory = settings.locator('[data-server="openai"]');
  const general = settings.locator('[data-setting=model]');
  const extras = "openai/prism-standard";
  const theme = value => page.evaluate(async name => {
    const { setThemePreference } = await import("/ui/dom.js");
    setThemePreference(name);
  }, value);
  async function manage() {
    await button("Connections", tabs).click();
    await directory.click();
    await button("Manage models", settings).click();
    await manager.waitFor();
  }
  await theme("light");
  await tab("Overview").click();
  await picker.click();
  const original = await picker.inputValue();
  const options = popup.getByRole("option");
  await popup.getByRole("option", { name: "openai/prism-flex" }).waitFor();
  assert.equal(await options.getByText(/^openai\//).count(), 3);
  assert.equal(await options.getByText(extras, { exact: true }).count(), 0);
  assert.equal(await options.getByText("openai/prism-small", { exact: true }).count(), 0);
  assert.equal(await options.getByText("openai/prism-flash", { exact: true }).count(), 1);
  await popup.getByRole("option", { name: "local/reviewer", exact: true }).waitFor();
  await shot("picker");
  const searchBox = await popup.getByRole("combobox").boundingBox();
  await page.keyboard.press("Tab");
  assert.ok(await button("Show all", popup).evaluate(node => document.activeElement === node));
  await page.keyboard.press("Enter");
  assert.deepEqual(await popup.getByRole("combobox").boundingBox(), searchBox);
  assert.equal(await options.getByText(/^openai\//).count(), 73);
  await shot("show-all");
  await button("Shortlist", popup).click();
  const find = popup.getByRole("combobox");
  await find.fill("snapshot-2019");
  assert.equal(await options.count(), 1);
  await shot("search");
  await find.fill("my-server/private-model");
  await options.getByText("Use this model ID").waitFor();
  await page.keyboard.press("Escape");
  assert.equal(await picker.inputValue(), original);

  await page.locator("#settings-open").click();
  await manage();
  await counts.filter({ hasText: "3 enabled · Automatic" }).waitFor();
  assert.equal(await rows.count(), 73);
  await shot("manager");
  await button("Reasoning", manager).click();
  assert.equal(await rows.count(), 5);
  assert.ok(!await box("prism-small").isChecked());
  await box("prism-standard").check();
  await counts.filter({ hasText: "4 enabled · Custom" }).waitFor();
  await box("prism-flash").uncheck();
  await counts.filter({ hasText: "3 enabled · Custom" }).waitFor();
  await shot("reasoning");
  await button("Enabled", manager).click();
  assert.equal(await rows.count(), 3);
  assert.ok(await box("prism-standard").isChecked());
  await theme("dark");
  // Labels and their backgrounds must change palette in the same frame.
  assert.deepEqual(await manager.evaluate(node => node.getAnimations({ subtree: true })
    .filter(effect => effect instanceof CSSTransition && effect.transitionProperty.endsWith("color"))
    .map(effect => effect.transitionProperty)), []);
  await shot("enabled");
  await button("All", manager).click();
  await manager.getByRole("searchbox").fill("classic");
  assert.equal(await rows.count(), 2);
  await shot("filtered");
  if (!native) {
    const before = page.viewportSize();
    await page.setViewportSize({ width: 360, height: 740 });
    assert.ok(await manager.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await shot("narrow");
    await manager.getByRole("searchbox").fill("community/");
    assert.equal(await rows.count(), 2);
    assert.ok(await manager.locator("ul").evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await shot("variants");
    await page.setViewportSize(before);
  }
  await button("General", tabs).click();
  await button("Defaults", settings).click();
  const subagent = settings.locator('[data-setting=subagent_model]');
  assert.deepEqual(await subagent.evaluate(node => [...node.options].map(o => o.value)
    .filter(name => name.startsWith("openai/"))), ["openai/prism-flex", "openai/prism", extras]);
  await general.click();
  await popup.getByRole("option", { name: extras, exact: true }).waitFor();
  await find.fill("prism-small");
  await find.press("Enter");
  assert.equal(await general.inputValue(), "openai/prism-small");
  await page.locator("#settings-discard").click();
  await general.waitFor();
  await page.locator("#settings-close").click();
  await page.reload();
  await page.locator("#new-session:enabled").waitFor();
  await picker.click();
  await popup.getByRole("option", { name: extras, exact: true }).waitFor();
  assert.equal(await popup.getByRole("option", { name: "openai/prism-small" }).count(), 0);
  assert.equal(await picker.inputValue(), original);
  await popup.getByRole("option", { name: "local/reviewer", exact: true }).waitFor();
  await shot("custom");
  await page.keyboard.press("Escape");
  await page.locator("#new-session").click();
  await page.waitForURL("**/#view=new");
  await picker.click();
  await popup.getByRole("option", { name: extras, exact: true }).waitFor();
  assert.equal(await popup.getByRole("option", { name: "openai/prism-small" }).count(), 0);
  await page.keyboard.press("Escape");
  await page.locator("#settings-open").click();
  await manage();
  assert.ok(await box("prism-standard").isChecked());
  assert.ok(!await box("prism-small").isChecked());
  assert.ok(!await box("prism-flash").isChecked());
  await button("Use suggestions", manager).click();
  await counts.filter({ hasText: "3 enabled · Automatic" }).waitFor();
  assert.ok(!await box("prism-standard").isChecked());
  assert.ok(!await box("prism-small").isChecked());
  assert.ok(await box("prism-flash").isChecked());
  // Two taps in one event loop turn must both survive the earlier write.
  await manager.evaluate(root => {
    root.querySelector('input[aria-label="prism-standard"]').click();
    root.querySelector('input[aria-label="prism-flash"]').click();
  });
  await counts.filter({ hasText: "3 enabled · Custom" }).waitFor();
  await button("Manage models", settings).click();
  await button("Manage models", settings).click();
  await counts.filter({ hasText: "3 enabled · Custom" }).waitFor();
  assert.ok(await box("prism-standard").isChecked());
  assert.ok(!await box("prism-small").isChecked());
  assert.ok(!await box("prism-flash").isChecked());
  await button("Use suggestions", manager).click();
  await counts.filter({ hasText: "3 enabled · Automatic" }).waitFor();
  await page.locator("#settings-close").click();
  await theme("system");
}

async function reorderSidebar() {
  for (const name of ["notes", "design"]) await mkdir(name);
  const [notes, design, earlier, later, other] = await page.evaluate(async work => {
    const { change } = await import("/ui/api.js");
    const { refreshProjects } = await import("/ui/sessions.js");
    const add = async name => (await change("project/add", { root: work + "/../" + name, name })).project;
    const notes = await add("notes");
    const design = await add("design");
    await refreshProjects();
    const create = async (title, project) => (await change("session/start", {
      title, source: "web", project_id: project.project_id, workspace: project.root,
    })).session;
    return [notes.project_id, design.project_id, await create("Plan outline", notes),
      await create("Draft appendix", notes), await create("Interface", design)];
  }, entry.work);
  const header = id => page.locator('.project-header[data-project="' + id + '"]');
  const item = id => page.locator('#session-list .row[data-session="' + id + '"]');
  const before = { targetPosition: { x: 44, y: 5 } };
  const ordered = (first, second) => page.waitForFunction(([a, b]) => {
    const ids = [...document.querySelectorAll("#session-list .row[data-session]")].map(row => row.dataset.session);
    return ids.includes(a) && ids.includes(b) && ids.indexOf(a) < ids.indexOf(b);
  }, [first, second]);
  await ordered(later, earlier);
  await item(other).waitFor();
  await header(design).dragTo(header(notes), before);
  await page.waitForFunction(id => document.querySelector(".project-header").dataset.project === id, design);
  await item(earlier).dragTo(item(later), before);
  await ordered(earlier, later);
  const start = sent.length;
  await item(later).dragTo(item(other), before);
  assert.equal(sent.slice(start).filter(req => req.message === "session/reorder").length, 0);
  assert.equal(await item(later).evaluate(row => row.closest("li.project-group").dataset.projectGroup), notes);
  const pin = async (id, action) => {
    await item(id).locator(".session-actions > button").click();
    await button(action, item(id)).click();
  };
  const shortcut = id => page.locator('#session-list .row[data-shortcut="' + id + '"]');
  const firstPin = id => page.waitForFunction(id =>
    document.querySelector("#session-list .row[data-shortcut]")?.dataset.shortcut === id, id);
  await pin(later, "Pin");
  await shortcut(later).waitFor();
  await ordered(earlier, later);
  assert.ok(await item(later).locator(".session-signals svg").isVisible());
  await pin(other, "Pin");
  await firstPin(other);
  const crossSection = sent.length;
  await shortcut(later).dragTo(item(other), before);
  assert.equal(sent.slice(crossSection).filter(req => req.message === "session/reorder").length, 0);
  await shortcut(later).dragTo(shortcut(other), before);
  await firstPin(later);
  await ordered(earlier, later);
  await header(notes).locator(".project-toggle").click();
  await shortcut(later).click();
  await page.waitForFunction(id => location.hash === "#session=" + id, later);
  assert.ok(await item(later).isHidden());
  await page.reload();
  await firstPin(later);
  await shortcut(later).locator(".session-actions > button").click();
  await button("Show in sidebar", shortcut(later)).click();
  await item(later).locator(".session-signals svg").waitFor();
  await ordered(earlier, later);
  assert.equal(await page.locator(".project-header").first().getAttribute("data-project"), design);
  await capture("pinned");
  await pin(later, "Unpin");
  await shortcut(later).waitFor({ state: "detached" });
  await shortcut(other).locator(".session-actions > button").click();
  await button("Unpin", shortcut(other)).click();
  await page.locator(".pin-group").waitFor({ state: "detached" });
  await ordered(earlier, later);
}

async function idleResume() {
  const draft = "Keep the unsent draft through a long pause.";
  const input = page.locator("#text");
  await input.fill(draft);
  const appState = await page.evaluateHandle(async () => (await import("/ui/dom.js")).state);
  await page.waitForFunction(state => state.events?.readyState === EventSource.OPEN, appState);
  if (!native) await page.clock.install();
  const time = await page.evaluate(async () => {
    const { state } = await import("/ui/dom.js");
    window.addEventListener("workbench-hide", () => { window.inTray = true; }, { once: true });
    window.initialStream = state.events;
    return performance.timeOrigin;
  });
  if (native) {
    await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].hide());
    assert.ok(!await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible()));
    await page.waitForFunction(() => window.inTray, undefined, { polling: 50 });
  } else {
    // Advance a background tab through the old minute-long disconnect timer.
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, value: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await page.clock.fastForward(61 * 60000);
  }
  assert.equal(await page.evaluate(() => window.initialStream.readyState), 1);
  if (native) {
    await writeFile("retire-door", "");
    for (let i = 0; i < 100; i++) {
      if (await readFile("retired").then(() => true, () => false)) break;
      await new Promise(done => setTimeout(done, 50));
    }
    await readFile("retired");
    await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].show());
    // Exercise the request path while EventSource is also trying to reconnect.
    assert.ok(await page.evaluate(async () => (await import("/ui/api.js")).look("server/hello").then(r => r.ok)));
    await page.waitForFunction(state =>
      state.events !== window.initialStream && state.events?.readyState === EventSource.OPEN, appState);
  } else {
    await page.evaluate(() => {
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    });
  }
  await page.locator("#settings-open").click();
  await page.locator("#settings-body").waitFor();
  await page.locator("#settings-close").click();
  assert.equal(await page.evaluate(() => performance.timeOrigin), time);
  assert.equal(await input.inputValue(), draft);
  assert.equal(await page.locator("#server-state").textContent(), "");
  await appState.dispose();
}

async function reopen() {
  const branch = () => page.locator('#session-list [data-tree-toggle="' + entry.session + '"]');
  await branch().click();
  assert.equal(await branch().getAttribute("aria-expanded"), "false");
  await tab("Tasks").click();
  const finished = () => page.locator('.job-group[data-group="Finished"][open]');
  await finished().waitFor();
  await finished().locator(".job[open] pre").waitFor();
  const call = () => page.locator("details.call").filter({ hasText: "write_file" }).first();
  const turn = () => page.locator(".turn").filter({ has: call() });
  const toggle = turn().locator(".turn-progress");
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  if (await call().getAttribute("open") === null) await call().locator("summary").click();
  assert.ok(await call().locator("pre").first().isVisible());
  await page.locator("#details-toggle").click();
  await page.keyboard.press("Control+-");
  await checkScale(90);
  assert.equal(await page.locator(".scale-indicator").textContent(), "Scale 90%");
  const link = page.url();
  if (native) {
    await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setBounds({
      x: 30, y: 45, width: 1290, height: 850,
    }));
    await page.waitForTimeout(300);
    const geometry = await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].getNormalBounds());
    await native.close();
    native = await launchNative();
    await (await native.firstWindow()).locator("#new-session:enabled").waitFor();
    const restored = await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].getNormalBounds());
    assert.deepEqual(restored, geometry, "Desktop geometry survives an app exit");
  } else {
    await page.close();
  }
  await openWindow(link);
  await checkScale(90);
  await page.keyboard.press("Control+0");
  await checkScale(100);
  await call().locator("pre").first().waitFor();
  assert.equal(await turn().locator(".turn-progress").getAttribute("aria-expanded"), "true");
  assert.equal(await branch().getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator("#details-toggle").getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator("#tab-tasks").getAttribute("aria-selected"), "true");
  await page.locator("#details-toggle").click();
  await finished().locator(".job[open] pre").waitFor();
  await stage();
  await page.reload();
  await page.locator("#new-session:enabled").waitFor({ state: "attached" });
  await page.locator(".frame.in-stage").waitFor();
  await finished().locator(".job[open] pre").waitFor();
  await drawer();
  for (const id of ["files", "orchestration", "tasks"]) assert.equal(await unread(id).count(), 0);
  await branch().click();
  assert.equal(await branch().getAttribute("aria-expanded"), "true");
}

try {
  if (native) {
    page = await native.firstWindow();
    await page.getByText("Preparing ZERO…").waitFor({ timeout: 5000 });
    const [ready, created, opened] = await native.evaluate(() =>
      ["zero-ready", "zero-window-created", "zero-first-window"].map(
        name => performance.getEntriesByName(name)[0].startTime));
    assert.ok(ready <= created && created <= opened, "Window creation precedes visibility");
    const [painted, admission] = await native.evaluate(async () => {
      for (let i = 0; i < 40 && !performance.getEntriesByName("zero-admission").length; i++)
        await new Promise(resolve => setTimeout(resolve, 50));
      return ["zero-visible-paint", "zero-admission"].map(name => performance.getEntriesByName(name)[0]?.startTime);
    });
    assert.ok(painted >= opened && painted <= admission, "Preparing must paint before home admission");
    const preparingTheme = await native.evaluate(({ nativeTheme }) => nativeTheme.shouldUseDarkColors ? "dark" : "light");
    assert.equal(await page.locator("svg").evaluate(svg => getComputedStyle(svg).filter), "none");
    await checkComet("svg .dot-ring", preparingTheme);
    console.log("After ready (ms)", { created: created-ready, visible: opened-ready, painted: painted-ready });
    assert.ok(opened < 500, `Window opened at ${opened}ms`);
    assert.ok(await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible()));
    assert.equal(await page.evaluate(() => Boolean(window.zeroDesktop)), false);
    await page.locator("#engine[aria-current=step] .status").filter({ hasText: "Verifying files…" }).waitFor();
    assert.equal(await page.locator("details").count(), 5);
    assert.equal(await page.locator("details.done").count(), 0);
    await capture("preparing");
    await page.locator("#engine summary").click();
    assert.equal(await page.locator("#engine li").count(), 2);
    assert.match(await page.locator("#engine li").first().innerText(), /Copying engine files.*(ms|s)/s);
    await capture("preparing-details");
    await writeFile("start-engine", "");
  }
  await openWindow();
  if (native) {
    const stages = await native.evaluate(() => performance.getEntriesByType("mark")
      .map(entry => entry.name).filter(name => name.startsWith("zero-preparing-")));
    assert.deepEqual(stages, ["copy", "verify", "profile", "sessions", "connection", "workbench"]
      .map(step => "zero-preparing-" + step));
  }
  await page.locator("#text").waitFor();
  await signals();
  await layout();
  await boards();
  await desktopFeatures();
  await files();
  await approvalsAndDelivery();
  await computer();
  await jobs();
  await roster();
  await reopen();
  await modelPickers();
  await reorderSidebar();
  await idleResume();
  assert.deepEqual(failures, []);
  console.log("Workbench verified");
} catch (error) {
  if (page && !page.isClosed()) console.error((await page.locator("body").innerText()).slice(-1600));
  console.error(failures, error);
  if (native) {
    // A failed assertion can leave this disposable editor dirty. Dismiss
    // only its exit confirmation so the original error reaches pytest.
    await native.evaluate(({ dialog }) => { dialog.showMessageBoxSync = () => 1; }).catch(() => {});
  }
  throw error;
} finally {
  if (native) await native.close();
  else await browser.close();
}
