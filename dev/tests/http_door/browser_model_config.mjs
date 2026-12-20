import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage({ viewport: { width: 1400, height: 960 } });
const errors = [];
const requests = [];
page.on("pageerror", error => errors.push(error.message));
page.on("request", request => {
  if (new URL(request.url()).pathname === "/api/request") {
    requests.push(request.postDataJSON());
  }
});

const details = page.locator("#details");
const modelSelect = details.getByLabel("Model", { exact: true });
const effortSelect = details.getByLabel("Thinking effort", { exact: true });
const current = page.locator("#settings-body");
const windowEdit = current.getByRole("button", { name: "Edit context window" });
const windowDialog = page.getByRole("dialog").filter({
  has: page.getByRole("heading", { name: "Context window", exact: true }),
});
const panel = page.locator(".model-server-panel");
const serverRow = name => page.locator(`button[data-server="${name}"]`);

async function openTab(name) {
  if (!await page.locator("#settings-dialog").isVisible()) {
    await page.locator("#settings-open").click();
  }
  await page.locator("#settings-tabs")
    .getByRole("button", { name, exact: true }).click();
}

const limits = current.locator("details.settings-fold").filter({
  has: page.getByText("Limits & context", { exact: true }),
});

try {
  await page.goto(entry.url);
  await modelSelect.waitFor({ state: "attached" });
  if (!await modelSelect.isVisible()) await page.locator("#details-toggle").click();

  await openTab("General");
  assert.equal(await limits.evaluate(box => box.open), false);
  await limits.locator("summary").click();
  await windowEdit.waitFor();
  // 1. Native Google Interactions in Current session: 1,048,576 · automatic
  //    and verified thinking efforts with zero (unverified).
  await page.waitForFunction(() => document.querySelector(
    "#settings-body .context-window-value")?.textContent === "1,048,576 · automatic");
  await effortSelect.locator('option[value="xhigh"]')
    .waitFor({ state: "attached" });
  const googleEfforts = await effortSelect.locator("option").allTextContents();
  assert.ok(googleEfforts.every(label => !label.includes("(unverified)")),
    `Unexpected unverified effort: ${JSON.stringify(googleEfforts)}`);
  assert.deepEqual(googleEfforts, ["Default", "low", "medium", "high", "xhigh"]);

  // 2. Session details Context window Edit + conditional Reset to automatic.
  await windowEdit.click();
  await windowDialog.getByText("Automatic: 1,048,576 tokens").waitFor();
  assert.equal(
    await windowDialog.getByRole("button", { name: "Reset to automatic" }).count(),
    0,
  );
  await windowDialog.getByLabel("Context window in tokens").fill("256000");
  await windowDialog.getByRole("button", { name: "Save", exact: true }).click();
  await windowDialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => document.querySelector(
    "#settings-body .context-window-value")?.textContent === "256,000 · custom");

  await windowEdit.click();
  const resetBtn = windowDialog.getByRole("button", {
    name: "Reset to automatic", exact: true,
  });
  await resetBtn.waitFor();
  await resetBtn.click();
  await windowDialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => document.querySelector(
    "#settings-body .context-window-value")?.textContent === "1,048,576 · automatic");

  await page.locator("#settings-close").click();
  // 3. Cancel-rollback race: switching to mine/unknown and cancelling must
  //    restore both effort labels and Context window display to google/aurora.
  await modelSelect.focus();
  await modelSelect.locator('option[value="mine/unknown"]')
    .waitFor({ state: "attached" });
  await modelSelect.selectOption("mine/unknown");
  await windowDialog.waitFor();
  await windowDialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await windowDialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => {
    const picker = document.querySelector("#details [data-model-picker]");
    return picker && !picker.disabled && picker.value === "google/aurora";
  });
  assert.equal(await modelSelect.inputValue(), "google/aurora");
  // The same fold stays open when returning from a cancelled model change.
  await openTab("General");
  assert.equal(await limits.evaluate(box => box.open), true);
  await windowEdit.waitFor();
  await page.waitForFunction(() => document.querySelector(
    "#settings-body .context-window-value")?.textContent === "1,048,576 · automatic");
  await effortSelect.locator('option[value="xhigh"]')
    .waitFor({ state: "attached" });
  const restoredEfforts = await effortSelect.locator("option").allTextContents();
  assert.ok(restoredEfforts.every(label => !label.includes("(unverified)")),
    `Stale efforts after cancel rollback: ${JSON.stringify(restoredEfforts)}`);

  // 4. Settings -> General shows effort availability for the tool route.
  await openTab("General");
  await current.getByRole("button", { name: "Defaults" }).click();
  const generalModel = page.locator('#settings-body select[data-setting="model"]');
  const generalEffort = page.locator(
    '#settings-body select[data-setting="thinking_effort"]');
  await generalModel.focus();
  await generalModel.locator('option[value="openai/prism-standard"]')
    .waitFor({ state: "attached" });
  await generalModel.selectOption("openai/prism-standard");
  await generalEffort.locator('option[value="high"]:disabled')
    .waitFor({ state: "attached" });
  await page.waitForFunction(() => document.querySelector(
    "#settings-body .setting-row:has([data-setting=thinking_effort]) .setting-note")?.textContent.includes("high is unavailable"));

  await generalModel.selectOption("google/aurora");
  await generalEffort.locator('option[value="xhigh"]')
    .waitFor({ state: "attached" });

  // 5. Settings -> Connections: api_title, clean model IDs, Context window edit &
  //    conditional reset, Check features (test: true) + cache invalidation.
  await openTab("Connections");
  await serverRow("google").waitFor();
  assert.equal(await serverRow("google").getAttribute("aria-label"), "Manage model account for Google Gemini");
  await serverRow("google").click();
  await panel.locator(".model-server-url").getByText(
    `the Google Interactions API · ${entry.googleUrl}`,
  ).waitFor();

  await panel.getByRole("button", { name: "Manage models", exact: true }).click();
  await panel.locator(".model-names").getByText("aurora", { exact: true })
    .waitFor();
  assert.equal(await panel.locator(".model-names").getByText(/^models\//).count(), 0);

  // The exact ID dismisses suggestions before the next action.
  await panel.getByRole("button", { name: "Context window", exact: true }).click();
  await panel.getByLabel("Model name").fill("aur");
  await page.locator(".field-option").filter({ hasText: "aurora" }).first().waitFor();
  await panel.getByLabel("Model name").fill("aurora");
  await page.locator(".choice-popup").waitFor({ state: "hidden" });
  await panel.getByRole("button", { name: "Edit window", exact: true }).click();
  await windowDialog.getByLabel("Context window in tokens").fill("512000");
  await windowDialog.getByRole("button", { name: "Save", exact: true }).click();
  await windowDialog.waitFor({ state: "hidden" });
  await page.getByRole("status").filter({
    hasText: "Updated context window for google/aurora.",
  }).waitFor();

  await panel.getByRole("button", { name: "Context window", exact: true }).click();
  await panel.getByLabel("Model name").fill("aurora");
  await panel.getByRole("button", { name: "Edit window", exact: true }).click();
  await windowDialog.getByRole("button", {
    name: "Reset to automatic", exact: true,
  }).click();
  await windowDialog.waitFor({ state: "hidden" });
  await panel.locator("form").waitFor({ state: "detached" });

  // Check features sends test: true and renders measured summary.
  await panel.getByRole("button", { name: "Check features", exact: true }).click();
  await panel.getByText("The provider may charge for the check.").waitFor();
  await panel.getByLabel("Model name").fill("aurora");
  await panel.locator("form").getByRole("button", {
    name: "Check features", exact: true,
  }).click();
  await panel.locator(".feature-summary").getByText(
    "google/aurora · google_interactions",
  ).waitFor();
  assert.ok(requests.some(
    req => req.message === "model/features"
      && req.model === "google/aurora"
      && req.test === true,
  ));

  // Verify a saved-only model with no automatic_window hides Reset to automatic.
  await page.locator(".connection-back").click();
  assert.equal(await serverRow("mine").getAttribute("aria-label"), "Manage model account for mine");
  await serverRow("mine").click();
  await panel.getByRole("button", { name: "Context window", exact: true }).click();
  await panel.getByLabel("Model name").fill("unknown");
  await panel.getByRole("button", { name: "Edit window", exact: true }).click();
  await windowDialog.getByLabel("Context window in tokens").fill("65536");
  await windowDialog.getByRole("button", { name: "Save", exact: true }).click();
  await windowDialog.waitFor({ state: "hidden" });
  await panel.locator("form").waitFor({ state: "detached" });

  await panel.getByRole("button", { name: "Context window", exact: true }).click();
  await panel.getByLabel("Model name").fill("unknown");
  await panel.getByRole("button", { name: "Edit window", exact: true }).click();
  assert.equal(
    await windowDialog.getByRole("button", { name: "Reset to automatic" }).count(),
    0,
  );
  await windowDialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await windowDialog.waitFor({ state: "hidden" });

  assert.deepEqual(errors, []);
} catch (error) {
  console.error(await page.locator("body").innerText());
  throw error;
} finally {
  await browser.close();
}
