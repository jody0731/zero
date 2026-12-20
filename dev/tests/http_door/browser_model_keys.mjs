import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage({ viewport: { width: 1280, height: 1050 } });
const errors = [], requests = [];
page.on("pageerror", error => errors.push(error.message));
page.on("request", request => {
  if (new URL(request.url()).pathname === "/api/request") {
    const { key, ...safe } = request.postDataJSON();
    requests.push(safe);
  }
});

const panel = page.locator(".model-server-panel");
const general = page.locator('#settings-body select[data-setting="model"]');
const sidebar = page.locator("#details").getByLabel("Model", { exact: true });
const row = name => page.locator(`button[data-server="${name}"]`);
const qualified = ids => ids.map(id => `openai/${id}`);
const first = qualified(entry.first);
const rotated = qualified(entry.rotated);
const updated = qualified(entry.updated);
const retried = qualified(entry.retried);

async function screenshot(name) {
  if (entry.evidence) await page.screenshot({ path: join(entry.evidence, name) });
}

async function tab(name) {
  if (!await page.locator("#settings-dialog").isVisible()) {
    await page.locator("#settings-open").click();
  }
  await page.locator("#settings-tabs").getByRole("button", { name, exact: true })
    .click();
  if (name === "General") await page.locator("#settings-body").getByRole("button", { name: "Defaults" }).click();
  if (name === "Connections") await row("deepseek").waitFor();
}

async function verifySlot(expected) {
  const registry = JSON.parse(await readFile(entry.registryFile, "utf8"));
  const secrets = JSON.parse(await readFile(entry.keyFile, "utf8"));
  const slot = registry.entries["model:openai"]?.slot_id;
  assert.equal(registry.file_format, 3);
  assert.ok(!Object.hasOwn(secrets, "slots") && !Object.hasOwn(secrets, "file_format"));
  const value = secrets[slot]?.api_key;
  assert.ok(value === expected, "persisted key slot mismatch");
}

async function saveKey(value, firstSave = false) {
  await tab("Connections");
  const action = firstSave ? "Add API key for OpenAI" : "Manage model account for OpenAI";
  assert.equal(await row("openai").getAttribute("aria-label"), action);
  await row("openai").click();
  if (!firstSave) {
    await panel.getByRole("button", { name: "Replace saved key" }).click();
  }
  const field = panel.locator("input");
  await field.waitFor();
  assert.equal(await field.count(), 1);
  assert.equal(await field.getAttribute("type"), "password");
  assert.equal(await field.inputValue(), "");
  await field.fill(value);
  await panel.getByRole("button", { name: "Save key", exact: true }).click();
  const message = value === entry.retry
    ? "Key saved. Couldn’t load OpenAI’s model list." : "Saved key for OpenAI";
  const notice = page.getByRole("status").filter({ hasText: message });
  await notice.waitFor();
  await panel.getByText("Key saved", { exact: true }).waitFor();
  await verifySlot(value);
  return notice;
}

async function choices(included, excluded = [], current = entry.defaultModel) {
  await tab("General");
  await page.waitForFunction(({ include, exclude }) => {
    const controls = [
      document.querySelector('#settings-body select[data-setting="model"]'),
      document.querySelector("#details [data-model-picker]"),
    ];
    return controls.every(select => {
      if (!select) return false;
      const options = [...select.options].map(option => option.value);
      return include.every(value => options.includes(value))
        && exclude.every(value => !options.includes(value));
    });
  }, { include: [...included, entry.existingModel], exclude: excluded });
  assert.equal(await general.inputValue(), entry.defaultModel);
  assert.equal(await sidebar.inputValue(), current);
}

async function delayOldDirectory() {
  let captured, release, delivered, hold = true;
  const started = new Promise(resolve => { captured = resolve; });
  const waiting = new Promise(resolve => { release = resolve; });
  const finished = new Promise(resolve => { delivered = resolve; });
  await page.route("**/api/request", async route => {
    const request = route.request().postDataJSON();
    if (!hold || request.message !== "model/list" || !request.cached) {
      return route.continue();
    }
    hold = false;
    const response = await route.fetch();
    const reply = await response.json();
    const models = reply.servers.find(server => server.server === "openai").models;
    captured(models);
    await waiting;
    await route.fulfill({ response });
    delivered();
  });
  await general.focus();
  assert.deepEqual(await started, first);
  return async () => {
    release();
    await finished;
    await page.evaluate(() => new Promise(requestAnimationFrame));
  };
}

async function removeKey() {
  await tab("Connections");
  assert.equal(await row("openai").getAttribute("aria-label"), "Manage model account for OpenAI");
  await row("openai").click();
  await panel.getByRole("button", { name: "Remove saved key", exact: true })
    .first().click();
  await panel.locator("form").getByRole("button", { name: "Remove saved key" })
    .click();
  await panel.getByText("No key saved", { exact: true }).waitFor();
  await verifySlot(undefined);
}

try {
  await page.goto(entry.url);
  await sidebar.waitFor({ state: "attached" });
  if (!await sidebar.isVisible()) await page.locator("#details-toggle").click();
  await sidebar.focus();
  await page.waitForFunction(model => [...document.querySelector(
    "#details [data-model-picker]").options].some(option => option.value === model),
  entry.existingModel);
  await choices([], first);
  await tab("Connections");
  for (const [id, name, status, action] of [
    ["deepseek", "DeepSeek", "Key saved", "Manage model account"],
    ["openai", "OpenAI", "No key saved", "Add API key"],
    ["ollama", "Ollama (on this computer)", "No key needed", "Manage model account"],
    ["local", "local", "No key needed", "Manage model account"],
    ["private", "private", "No key saved", "Add API key"],
    ["google", "Google Gemini", "From environment", "Manage model account"],
  ]) {
    assert.deepEqual(await row(id).locator(".connection-info > *").allTextContents(), [name, status]);
    assert.equal(await row(id).getAttribute("aria-label"), action + " for " + name);
  }
  const actions = await page.locator(".connection-row").evaluateAll(rows =>
    rows.map(row => row.getAttribute("aria-label").split(" for ")[0]));
  assert.deepEqual([...new Set(actions)].sort(), ["Add API key", "Manage model account"]);
  const table = await page.locator("#settings-body").innerText();
  assert.equal(table.includes("New sessions use"), entry.baseline);
  assert.equal(table.includes("Choose a default model for new sessions"), false);
  await screenshot(entry.baseline ? "browser-7.8.png" : "browser-7.8.1.png");

  await saveKey(entry.key, true);
  if (entry.baseline) {
    await choices([], first);
    console.log("7.8 saved the key and left both already-primed model lists stale.");
  } else {
    await choices(first, rotated);
    await screenshot("browser-default.png");
    const releaseOld = await delayOldDirectory();
    await saveKey(entry.replacement);
    await choices(rotated, first);
    await releaseOld();
    await choices(rotated, first);
    assert.ok(!requests.some(request =>
      request.message === "setting/set" || request.message === "session/set"));

    await tab("Connections");
    await row("openai").click();
    await panel.getByRole("button", { name: "Manage models", exact: true }).click();
    await panel.getByText(entry.updated[0], { exact: true }).waitFor();
    const defaultChoice = panel.getByRole("button", {
      name: "Choose " + entry.updated[0] + " as default", exact: true,
    });
    await defaultChoice.click();
    assert.equal(await general.inputValue(), updated[0]);
    assert.equal(await sidebar.inputValue(), entry.defaultModel);
    assert.ok(!requests.some(request =>
      request.message === "setting/set" || request.message === "session/set"));
    await page.locator("#settings-discard").click();
    await choices(updated, rotated);

    const failed = await saveKey(entry.retry);
    const details = failed.locator("details");
    assert.equal(await details.evaluate(node => node.open), false);
    assert.match(await failed.innerText(), /Manage models to retry/);
    assert.doesNotMatch(await failed.innerText(), /HTTP 503/);
    assert.ok(!(await failed.innerText()).includes(entry.retry));
    await details.locator("summary").click();
    assert.match(await details.innerText(), /HTTP 503.*directory_unavailable/s);
    assert.ok((await details.innerText()).includes(`Try again for ${entry.retry}`));
    assert.ok(await sidebar.evaluate((select, names) =>
      names.every(name => ![...select.options].some(option => option.value === name)),
    updated));
    await panel.getByRole("button", { name: "Manage models", exact: true }).click();
    await panel.getByText(entry.retried[0], { exact: true }).waitFor();
    assert.equal(await failed.count(), 0);
    await verifySlot(entry.retry);
    await choices(retried, updated);

    await page.locator("#settings-close").click();
    await screenshot("browser-session.png");
    await sidebar.selectOption(retried[0]);
    await page.locator("#details").getByText(/Updated|Applies next turn/).waitFor();
    assert.ok(requests.some(request => request.message === "session/set"
      && request.model === retried[0]));

    const empty = await saveKey(entry.empty);
    assert.match(await empty.textContent(), /No models listed/);
    await choices([], [retried[1]], retried[0]);
    await saveKey(entry.replacement);
    await choices(updated, [], retried[0]);
    await removeKey();
    await choices([], updated, retried[0]);
    assert.equal(requests.filter(request => request.message === "session/set")
      .length, 1);
    assert.ok(!requests.some(request => request.message === "setting/set"
      || request.message === "model/server/connect"
      || request.message === "model/server/test"
      || request.message === "model/features" && request.test === true));
    console.log("Both pickers updated on save, rotation, retry, empty and removal.");
    console.log("An old response stayed stale; a fresh read updated an unchanged key.");
    console.log("The explicit sidebar selection sent the qualified provider ID.");
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
