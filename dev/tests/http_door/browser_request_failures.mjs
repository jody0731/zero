import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage();
const errors = [];
page.on("pageerror", error => errors.push(error.message));
page.on("dialog", async dialog => {
  errors.push(dialog.message());
  await dialog.dismiss();
});

async function checkFailure(action, detail) {
  const card = page.locator(".turn-replies .model-failure");
  await card.getByText("Model request failed · Fixture Server", { exact: true })
    .waitFor({ timeout: 15000 });
  assert.match(await card.innerText(), action);
  const details = card.locator("details");
  assert.equal(await details.evaluate(node => node.open), false);
  assert.doesNotMatch(await card.innerText(), detail);
  await details.locator("summary").click();
  const text = await details.innerText();
  assert.match(text, /Generate reply/);
  assert.match(text, detail);
  return text;
}

try {
  await page.goto(entry.url);
  await page.getByRole("button", { name: "+ New session", exact: true }).click();
  await page.locator("#text").fill("Please answer.");
  const submitted = page.waitForResponse(response => {
    const request = response.request();
    return new URL(request.url()).pathname === "/api/request"
      && request.postDataJSON()?.message === "session/send";
  });
  await page.locator("#send").click();
  const delivered = await submitted;
  const request = delivered.request().postDataJSON();
  assert.ok(!("model" in request));
  assert.ok(!("thinking_effort" in request));
  const receipt = await delivered.json();
  assert.ok(receipt.ok, receipt.error);
  const pending = page.locator(".turn-replies .model-retry");
  await pending.getByText("Retrying Fixture Server…", { exact: true }).waitFor();
  assert.equal(await page.locator(".model-failure").count(), 0);
  assert.doesNotMatch(await pending.innerText(), /HTTP 429/);
  await pending.locator("summary").click();
  assert.match(await pending.innerText(), /Generate reply\s+HTTP 429/);
  await pending.locator("summary").click();
  await writeFile(entry.retry, "");
  const failure = await checkFailure(/Using fallback · spare\/small/, /provider_rejection/);
  assert.ok(failure.includes(`Rejected key ${entry.key}`));
  assert.equal(await page.getByText("Fallback answered.", { exact: true }).count(), 0);
  await writeFile(entry.fallback, "");
  await page.getByText("Fallback answered.", { exact: true }).waitFor();
  assert.equal(await pending.count(), 0);
  await page.locator(".turn-progress").click();
  const retry = page.locator(".process .model-retry");
  assert.equal(await retry.locator("summary").innerText(), "Fixture Server · 1 retry");
  await retry.locator("summary").click();
  assert.match(await retry.innerText(), /Generate reply\s+HTTP 429/);
  await page.reload();
  await page.getByText("Fallback answered.", { exact: true }).waitFor();
  const reopened = page.locator(".turn-replies .model-failure");
  await reopened.locator("details[open]").waitFor();
  assert.equal(await reopened.locator("details").innerText(), failure);
  assert.match(await reopened.innerText(), /Using fallback · spare\/small/);
  assert.equal(await retry.locator("summary").innerText(), "Fixture Server · 1 retry");
  assert.match(await retry.innerText(), /Generate reply\s+HTTP 429/);
  assert.doesNotMatch(await retry.innerText(), /Recovered|Retrying/);
  await reopened.locator("summary").click();
  await checkFailure(/Using fallback · spare\/small/, /provider_rejection/);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
