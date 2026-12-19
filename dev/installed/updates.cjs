// Exercise the shipped clients under the same restrictions as an end user.
// Node runs only this external driver. Browser and app profiles are disposable.
"use strict";
const { createRequire } = require("node:module");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const [tools, target, action, contract] = process.argv.slice(2);
const { chromium, _electron } = createRequire(path.resolve(tools, "package.json"))("playwright-core");
const { current, next, note, session, checkout, download } = JSON.parse(contract);
const timeout = 240000;

function button(area, name) {
  return area.getByRole("button", { name, exact: true });
}

async function change(page, message, fields = {}) {
  return page.evaluate(async args => {
    const result = await fetch("/api/request", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...args, id: crypto.randomUUID() }),
    });
    const response = await result.json();
    if (!response.ok) throw new Error(response.error);
    return response;
  }, { message, ...fields });
}

async function render(page) {
  page.setDefaultTimeout(45000);
  await page.locator("#settings-open:enabled").waitFor();
  assert.equal(await page.evaluate(() => Boolean(window.zeroDesktop)), !action.startsWith("web"));
}

async function preview(page) {
  const body = page.locator("#settings-body");
  const release = body.locator(".update-notes");
  await release.waitFor();
  assert.ok((await release.innerText()).includes(note));
  assert.match(await body.locator(".update-track").first().innerText(), new RegExp(current));
  await button(body, "Update & Restart").waitFor();
  return body;
}

async function apply(page, body) {
  const result = body.getByText(`Engine ${next} is running.`, { exact: true });
  const failed = body.locator(".update-result[role=alert]");
  await button(body, "Update & Restart").click();
  await result.or(failed).first().waitFor({ timeout });
  assert.ok(await result.isVisible(), await body.innerText());
  assert.equal(await page.locator("#build-info").innerText(), `ZERO ${next}`);
  assert.equal(await button(body, "Update & Restart").count(), 0);
  console.log("Verified", action, "engine restart and workbench reload", current, "→", next);
}

function observed(page) {
  return page.waitForResponse(r => r.status() === 200 && new URL(r.url()).pathname === "/api/events", { timeout });
}

async function web() {
  const browser = await chromium.launch({ channel: "chrome", chromiumSandbox: true, headless: true });
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    const link = new URL(fs.readFileSync(target, "utf8"));
    assert.equal(link.hostname, "zero.localhost");
    assert.ok(link.searchParams.get("sign_in"));
    await page.goto(link.href, { waitUntil: "domcontentloaded" });
    await render(page);
    if (action === "web-welcome") {
      await page.locator("#welcome").waitFor();
      console.log("Verified virgin zero web with no Desktop bridge");
      return;
    }
    const observers = await Promise.all([1, 2].map(async () => {
      const tab = await context.newPage();
      await Promise.all([observed(tab), tab.goto(link.origin, { waitUntil: "domcontentloaded" })]);
      await render(tab);
      return tab;
    }));
    await page.bringToFront();
    await page.locator("#updates-open").click();
    const body = await preview(page);
    assert.equal(await button(body, "Update Desktop").count(), 0);
    const daily = body.getByRole("checkbox");
    assert.equal(await daily.isChecked(), false);
    for (const wanted of [true, false]) {
      await daily.click();
      await page.waitForFunction(value => {
        const input = document.querySelector(".updates input");
        return input && !input.disabled && input.checked === value;
      }, wanted);
    }
    const lease = { document: crypto.randomUUID(), terminal: crypto.randomUUID() };
    const opened = await change(page, "terminal/open", {
      ...lease, session, directory: checkout, cols: 80, rows: 24,
    });
    try {
      await button(body, "Update & Restart").click();
      const refusal = body.locator(".update-result[role=alert]");
      await refusal.waitFor();
      assert.match(await refusal.innerText(), /1 terminal is running/);
      console.log("Verified host terminal prevents an update");
    } finally {
      await change(page, "terminal/close", { ...lease, epoch: opened.epoch });
    }
    await button(body, "Check for updates").click();
    await preview(page);
    const watching = observers.map(observed);
    await Promise.all([apply(page, body), ...watching]);
    // An actual new list record must paint in both tabs. A TCP reconnect
    // by itself would miss an ended or unauthorized event stream.
    const title = "On the next generation";
    await change(page, "session/start", { title, workspace: checkout, mode: "full", network: "on" });
    for (const tab of observers) await tab.getByText(title, { exact: true }).first().waitFor();
    console.log("Verified two independent live session lists after simultaneous SSE reconnect");
  } finally {
    await browser.close();
  }
}

async function desktop() {
  const native = await _electron.launch({
    executablePath: target, args: [], env: process.env, chromiumSandbox: true, timeout: 90000,
  });
  let exited = false;
  try {
    assert.equal(await native.evaluate(({ app }) => app.isPackaged), true);
    const page = await native.firstWindow({ timeout: 60000 });
    await render(page);
    const about = page.locator("#settings-body");
    await native.evaluate(({ Menu }) => Menu.getApplicationMenu().items.flatMap(e => e.submenu?.items || [])
      .find(item => item.label === "Check for Updates…").click());
    if (action === "desktop") {
      await apply(page, await preview(page));
      assert.equal(await native.evaluate(({ app }) => app.getVersion()), current);
      return;
    }
    if (action === "reopen") {
      await about.getByText("Up to date", { exact: true }).waitFor();
      assert.equal(await native.evaluate(({ app }) => app.getVersion()), next);
      return;
    }
    const label = { dmg: "Download .dmg", deb: "Get package" }[action] || "Update Desktop";
    const pressed = button(about, label);
    await pressed.waitFor();
    if (action === "nsis") {
      const stopped = native.waitForEvent("close", { timeout });
      await pressed.click();
      await Promise.race([stopped, about.locator("[role=alert]").innerText({ timeout })
        .then(message => { throw new Error(message); }, () => stopped)]);
      exited = true;
      return;
    }
    await pressed.click();
    const status = about.locator(".update-result");
    await status.waitFor({ timeout });
    assert.equal(await status.getAttribute("role"), "status", await status.innerText());
    const message = await status.locator("p").innerText();
    if (action === "deb" || action === "dmg") {
      const disk = action === "dmg";
      assert.equal(message, disk
        ? "Verified disk image downloaded. Open it and move ZERO into Applications."
        : "Verified package downloaded. Run this command in a terminal to install it.");
      const detail = status.locator("code");
      assert.ok(await detail.isVisible());
      assert.equal(await detail.innerText(), disk ? download.path : download.command);
      assert.ok(path.isAbsolute(download.path) && fs.statSync(download.path).isFile());
      const copy = button(status, disk ? "Copy path" : "Copy command");
      assert.ok(await copy.isVisible() && await copy.isEnabled());
    } else assert.ok(message.includes(`Desktop ${next} is ready`));
  } finally {
    if (!exited) await native.close();
  }
}

(action.startsWith("web") ? web() : desktop()).catch(error => {
  console.error(error.message.split(/[?#](?:sign_in|pair)=/)[0]);
  process.exitCode = 1;
});
