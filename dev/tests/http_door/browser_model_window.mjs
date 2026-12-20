import assert from "node:assert/strict";
import { launchBrowser } from "./browser.mjs";

const browser = await launchBrowser();
const page = await browser.newPage({ viewport: { width: 1280, height: 1050 } });
const windowDialog = page.getByRole("dialog").filter({
  has: page.getByRole("heading", { name: "Context window", exact: true }),
});
const sidebar = page.locator("#details").getByLabel("Model", { exact: true });
const first = process.argv[3] === "first";
const known = first ? "openai/prism" : "openai/prism-small";
const unknown = "mine/unknown";
const requests = [];
page.on("request", request => {
  if (new URL(request.url()).pathname === "/api/request") {
    requests.push(request.postDataJSON().message);
  }
});
page.on("dialog", async dialog => {
  console.error(dialog.message());
  await dialog.dismiss();
});
page.on("pageerror", error => console.error(error.message));

function response(message) {
  return page.waitForResponse(reply => new URL(reply.url()).pathname === "/api/request"
    && reply.request().postDataJSON()?.message === message);
}

async function selectKnown(field) {
  if (first) return field.selectOption(known);
  await field.click();
  const popup = page.locator(".model-popup:popover-open");
  const item = popup.getByRole("option", { name: known, exact: true });
  if (!await item.count()) await popup.getByRole("button", { name: "Show all" }).click();
  await item.click();
  assert.equal(await field.inputValue(), known);
}

async function saved(reply) {
  const result = await (await reply).json();
  assert.equal(result.ok, true, JSON.stringify(result));
}

try {
  await page.goto(process.argv[2]);
  await sidebar.waitFor({ state: "attached" });
  if (!await sidebar.isVisible()) await page.locator("#details-toggle").click();
  await sidebar.focus();
  await sidebar.locator('option[value="openai/prism"]').waitFor({ state: "attached" });
  if (!first) assert.equal(await sidebar.locator('option[value="' + known + '"]').count(), 0);
  await sidebar.locator('option[value="openai/unknown-preview"]')
    .waitFor({ state: "attached" });
  await page.locator("#settings-open").click();
  await page.locator("#settings-tabs").getByRole("button", { name: "General" }).click();
  await page.locator("#settings-body").getByRole("button", { name: "Defaults" }).click();
  const defaultModel = page.locator('#settings-body select[data-setting="model"]');
  await selectKnown(defaultModel);
  const defaults = response("setting/set");
  await page.locator("#settings-close").click();
  await saved(defaults);
  await page.locator("#settings-dialog").waitFor({ state: "hidden" });
  assert.equal(await windowDialog.count(), 0);

  const switched = response("session/set");
  await selectKnown(sidebar);
  await saved(switched);
  assert.equal(await windowDialog.count(), 0);

  const changed = response("session/set");
  await sidebar.selectOption(unknown);
  if (first) {
    await windowDialog.getByLabel("Context window in tokens").fill("65536");
    await windowDialog.getByRole("button", { name: "Save", exact: true }).click();
  }
  await saved(changed);
  assert.equal(requests.filter(message => message === "model/window/set").length,
    first ? 1 : 0);
  assert.equal(await windowDialog.count(), 0);
} finally {
  await browser.close();
}
