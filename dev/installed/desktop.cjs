// Open the actual extracted shell. The test driver is the only program that needs Node.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const { _electron } = createRequire(path.resolve(process.argv[2], "package.json"))("playwright-core");
const [executablePath, command, action] = process.argv.slice(3);

async function idleWake(native, page) {
  await page.keyboard.press("Escape");
  const draft = page.locator("#text");
  await draft.fill("Keep this through an idle exit.");
  // Poll the boolean itself. A pending module import is a truthy Promise.
  const state = await page.evaluateHandle(async () => (await import("/ui/dom.js")).state);
  const before = await page.evaluate(async () => {
    const { change, look } = await import("/ui/api.js");
    const { state } = await import("/ui/dom.js");
    const minutes = state.settings.find(row => row.name === "server_idle_minutes").value;
    const { pid } = await look("server/hello");
    await change("setting/set", { name: "server_idle_minutes", value: 0.05 });
    return { pid, minutes, origin: performance.timeOrigin };
  });
  await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].hide());
  await page.waitForFunction(state => state.asleep, state, { polling: 100, timeout: 30000 });
  const requests = [];
  const observe = request => {
    if (new URL(request.url()).pathname === "/api/request") requests.push(request.postDataJSON().message);
  };
  page.on("request", observe);
  await page.waitForTimeout(1600);
  page.off("request", observe);
  assert.deepEqual(requests, [], "A hidden desktop tried to restart its idle server");
  assert.equal(await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible()), false);
  assert.ok(await page.evaluate(state => state.asleep, state));
  const start = Date.now();
  await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].show());
  await draft.press("End");
  await page.keyboard.type(" Still here.");
  const editing = Date.now() - start;
  await page.waitForFunction(state => !state.asleep && state.events?.readyState === EventSource.OPEN,
    state, { polling: 30, timeout: 30000 });
  const awake = Date.now() - start;
  const after = await page.evaluate(async value => {
    const { change, look } = await import("/ui/api.js");
    await change("setting/set", { name: "server_idle_minutes", value });
    return { pid: (await look("server/hello")).pid, origin: performance.timeOrigin };
  }, before.minutes);
  assert.equal(await draft.inputValue(), "Keep this through an idle exit. Still here.");
  assert.equal(after.origin, before.origin);
  assert.ok(before.pid && after.pid && before.pid !== after.pid);
  await state.dispose();
  console.log("Idle wake with draft preserved, typing complete in", editing, "ms, stream restored in", awake, "ms");
}

async function check() {
  const start = Date.now();
  const native = await _electron.launch({
    executablePath, args: [], env: process.env, chromiumSandbox: true, timeout: 90000,
  });
  try {
    assert.equal(await native.evaluate(({ app }) => app.isPackaged), true);
    const page = await native.firstWindow({ timeout: 30000 });
    assert.ok(await native.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible()));
    const firstWindow = Date.now();
    const [entry, ready, created, opened, painted, admission] = await native.evaluate(async () => {
      for (let i = 0; i < 120 && !performance.getEntriesByName("zero-admission").length; i++)
        await new Promise(resolve => setTimeout(resolve, 50));
      return ["zero-main", "zero-ready", "zero-window-created", "zero-first-window", "zero-visible-paint", "zero-admission"].map(
        name => performance.getEntriesByName(name)[0]?.startTime);
    });
    assert.ok(entry <= ready && ready <= created && created <= opened && opened <= painted && painted <= admission,
      "Missing visible preparing frame before engine admission");
    console.log("Window created", (created-ready).toFixed(1), "ms after Electron ready");
    console.log("Visible preparing paint", (painted-entry).toFixed(1), "ms after entry,",
      (painted-ready).toFixed(1), "ms after Electron ready");
    if (process.platform === "darwin") {
      const indicator = await native.evaluate(() =>
        performance.getEntriesByName("zero-dock-preparing")[0]?.startTime);
      assert.ok(ready <= indicator && indicator <= created && indicator - ready < 500,
        "Dock startup feedback must precede the cold BrowserWindow");
      console.log("Dock startup feedback", (indicator - ready).toFixed(1), "ms after Electron ready");
    }
    if (process.platform === "win32" && ["install", "prepared"].includes(action)) {
      assert.ok(painted - ready < 500, "Windows preparing frame exceeded 500 ms after ready");
    }
    console.log(`Window opened at ${opened.toFixed(1)} ms of application runtime`);
    console.log(`Entry at ${entry.toFixed(1)} ms · window ${(opened-entry).toFixed(1)} ms after entry, ` +
      `${(opened-ready).toFixed(1)} ms after Electron ready`);
    console.log(`First native window in ${firstWindow - start} ms including driver launch`);
    // First install can now continue after the window becomes visible.
    await page.waitForURL(url => url.hostname === "zero.localhost", { timeout: 180000 });
    const steps = await native.evaluate(() => performance.getEntriesByType("mark")
      .filter(item => item.name.startsWith("zero-preparing-"))
      .map(item => [item.name.slice("zero-preparing-".length), Math.round(item.startTime)]));
    console.log("Startup steps, ms since entry", JSON.stringify(
      steps.map(([name, time]) => [name, Math.round(time - entry)])));
    assert.deepEqual(steps.slice(-4).map(([name]) => name), ["profile", "sessions", "connection", "workbench"]);
    if (action === "prepared") assert.equal(steps.length, 4, "Setup already verified the engine");
    if (action === "install") assert.deepEqual(steps.slice(0, -4).map(([name]) => name),
      ["copy", "verify", "test", "place", "register"]);
    if (process.platform === "darwin") {
      assert.equal(await native.evaluate(({ app }) => app.dock.getBadge()), "");
    }
    page.setDefaultTimeout(20000);
    if (action === "connect") {
      const card = page.locator("#welcome");
      await card.waitFor();
      const opened = Date.now();
      await card.getByRole("button", { name: "trial", exact: true }).click();
      const model = card.getByLabel("Model", { exact: true });
      await model.waitFor();
      assert.equal(await model.inputValue(), "small");
      await card.getByRole("button", { name: "Test and start" }).click();
      await card.waitFor({ state: "detached" });
      await page.waitForFunction(() => document.activeElement?.id === "text");
      const elapsed = Date.now() - opened;
      assert.ok(elapsed < 15000, `Local setup took ${elapsed} ms`);
      await page.reload();
      await page.locator("#new-session:enabled").waitFor({ state: "attached" });
      await page.locator("#text:visible").waitFor();
      assert.equal(await card.count(), 0);
      console.log(`Verified Welcome through focused composer in ${elapsed} ms and retained selection on reload`);
    }
    if (action === "attach" || action === "connect") {
      await page.locator("#settings-open:enabled").waitFor();
      await page.locator("#settings-open").click();
      await page.locator("#build-info").waitFor();
      console.log("Attached Desktop to", await page.locator("#build-info").innerText());
      return;
    }
    await page.locator("#welcome").waitFor();
    const elapsed = (Date.now() - start) / 1000;
    console.log(`Opened packaged Welcome in ${elapsed}s`);
    assert.ok(await page.evaluate(() => window.zeroDesktop?.version()));
    await page.locator("#settings-open").click();
    await page.locator("#settings-tabs").getByRole("button", { name: "About ZERO" }).click();
    const about = page.locator("#settings-body");
    await about.getByText("Installed tracks").waitFor();
    assert.match(await about.innerText(), /Desktop/);
    if (action === "install") {
      await about.getByRole("button", { name: "Install zero command in PATH" }).click();
      const installed = about.getByText("Command line · Desktop");
      const problem = about.getByRole("alert").filter({ hasText: /\S/ });
      try {
        await installed.or(problem).first().waitFor();
        assert.equal(await problem.count(), 0, (await problem.allTextContents()).join(' '));
        await installed.waitFor();
      } catch (error) {
        console.error(`PATH install after ${(Date.now() - start) / 1000}s · file=${fs.existsSync(command)}`,
          await about.getByRole("button").allTextContents(), await problem.allTextContents());
        throw error;
      }
      assert.ok(fs.statSync(command).isFile());
      await idleWake(native, page);
    }
    console.log(`Packaged Desktop passed ${action} · welcome in ${elapsed}s`);
  } finally {
    await native.close();
  }
}
check().catch(error => {
  console.error(error.message.split("?sign_in")[0]);
  process.exitCode = 1;
});
