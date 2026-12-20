import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage({ viewport: { width: 1460, height: 900 } });
const errors = [];
const requests = [];
page.on("pageerror", error => errors.push(error.message));
page.on("request", request => {
  if (new URL(request.url()).pathname === "/api/request") {
    requests.push(request.postDataJSON());
  }
});

async function send(text) {
  await page.locator("#text").fill(text);
  const received = page.waitForResponse(response =>
    new URL(response.url()).pathname === "/api/request"
      && ["session/send", "session/submit"]
        .includes(response.request().postDataJSON()?.message));
  await page.locator("#send").click();
  const reply = await (await received).json();
  assert.ok(reply.ok, reply.error);
  return reply.session;
}

async function rejectSavedOff() {
  let releaseRead;
  let releaseFeatures;
  const read = new Promise(resolve => { releaseRead = resolve; });
  const features = new Promise(resolve => { releaseFeatures = resolve; });
  const sent = [];
  const requestName = request => request.postDataJSON()?.message;
  const asked = name => page.waitForRequest(request =>
    new URL(request.url()).pathname === "/api/request"
      && requestName(request) === name);
  await page.route("**/api/request", async route => {
    const name = requestName(route.request());
    if (name === "session/read") await read;
    if (name === "model/features") await features;
    if (["session/send", "session/submit"].includes(name)) sent.push(name);
    await route.continue();
  });
  const reading = asked("session/read");
  await page.goto(entry.url);
  await reading;
  assert.equal(await page.locator("#text").isVisible(), false);
  assert.deepEqual(sent, []);
  const checking = asked("model/features");
  releaseRead();
  await checking;
  const draft = "Do not submit with stale Off.";
  await page.locator("#text").fill(draft);
  await page.locator("#send").click();
  assert.ok(await page.locator("#send").isEnabled());
  assert.equal(await page.locator("#text").inputValue(), "");
  assert.deepEqual(sent, []);
  releaseFeatures();
  const warning = page.getByRole("alert").filter({ hasText: /off is unavailable/ });
  await warning.getByRole("button", { name: "Dismiss" }).click();
  await page.getByText("Draft restored", { exact: true }).waitFor();
  assert.equal(await page.locator("#text").inputValue(), draft);
  assert.deepEqual(sent, []);
}

try {
  if (entry.stale) await rejectSavedOff();
  else await page.goto(entry.url);
  const details = page.locator("#details");
  const model = details.getByLabel("Model", { exact: true });
  const effort = details.getByLabel(entry.baseline ? "Thinking" : "Thinking effort",
    { exact: true });
  const replies = page.locator(".turn-replies");
  if (entry.live_efforts) {
    await page.getByRole("button", { name: "+ New session", exact: true }).click();
    if (!await model.isVisible()) await page.locator("#details-toggle").click();
    const choices = ["default", ...entry.live_efforts];
    const checkChoices = async (select) => {
      await select.locator(`option[value="${choices.at(-1)}"]`)
        .waitFor({ state: "attached" });
      assert.deepEqual(await select.locator("option").evaluateAll(options =>
        options.map(option => option.value)), choices);
    };
    await checkChoices(effort);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page.locator("#settings-body").getByRole("button", { name: "Defaults" }).click();
    await checkChoices(page.locator("#settings-body").getByLabel("Thinking effort"));
    const reads = requests.filter(request => request.message === "model/features");
    assert.ok(reads.length);
    assert.ok(reads.every(request => !request.test && !request.cached_only));
    assert.ok(!requests.some(request => request.message === "model/list"));
  } else if (entry.draft_effort) {
    const { command, explicit } = entry.draft_effort;
    await model.waitFor({ state: "attached" });
    if (!await model.isVisible()) await page.locator("#details-toggle").click();
    if (command) {
      await model.locator('option[value="fixture/thinking"]').waitFor({ state: "attached" });
      if (explicit) {
        await effort.locator('option[value="low"]').waitFor({ state: "attached" });
        await effort.selectOption("low");
        await details.getByText("Updated", { exact: true }).waitFor();
      }
      await page.locator("#text").fill("/model fixture/plain");
      await page.locator("#send").click();
      await model.locator('option[value="fixture/plain"]:checked').waitFor({ state: "attached" });
      await page.locator("#send:enabled").waitFor({ state: "attached" });
    }
    assert.equal(await model.inputValue(), "fixture/plain");
    if (explicit) {
      const selected = command ? "low" : "high";
      await details.getByText(new RegExp(`${selected} is unavailable on this route`)).waitFor();
      assert.equal(await effort.inputValue(), selected);
      const attempted = "Keep this draft until I choose a supported effort.";
      await page.locator("#text").fill(attempted);
      await page.locator("#send").click();
      const warning = page.getByRole("alert").filter({ hasText: new RegExp(selected + " is unavailable") });
      await warning.getByRole("button", { name: "Dismiss" }).click();
      assert.equal(await page.locator("#text").inputValue(), attempted);
      assert.ok(!requests.some(request => /^session\/(send|submit)$/.test(request.message)));
      await effort.selectOption("default");
    } else {
      await details.getByText("Thinking effort reset from high to Default for fixture/plain.")
        .waitFor();
    }
    await effort.waitFor({ state: "hidden" });
    assert.equal(await effort.inputValue(), "default");
    await send("First message with Default.");
    await replies.getByText("Default accepted.", { exact: true }).waitFor();
    const sent = requests.find(request => request.message === "session/send");
    assert.equal(sent?.model, "fixture/plain");
    assert.equal(sent?.thinking_effort, "default");
    if (command && !explicit) {
      await model.selectOption("fixture/toggle");
      await effort.locator('option[value="off"]').waitFor({ state: "attached" });
      assert.ok(await effort.isVisible());
      assert.deepEqual(await effort.locator("option").allTextContents(), ["Default", "Off"]);
    }
  } else if (entry.stale) {
    await details.getByText(/off is unavailable on this route/).waitFor();
  } else if (entry.reopened) {
    await replies.getByText("Read the marker " + entry.marker).waitFor();
    if (!await model.isVisible()) await page.locator("#details-toggle").click();
    assert.equal(await model.inputValue(), "openai/prism");
    assert.equal(await effort.inputValue(), "high");
    await send("Confirm the previous marker.");
    await replies.getByText("Still " + entry.marker, { exact: true }).waitFor();
    await model.focus();
    await model.locator('option[value="mine/local"]').waitFor({ state: "attached" });
    await model.selectOption("mine/local");
    await details.getByText(/Thinking effort reset from high to Default/).waitFor();
    assert.equal(await effort.inputValue(), "default");
    await send("Test the Chat route.");
    await replies.getByText("Chat route answered.", { exact: true }).waitFor();
    await details.getByText(/Thinking effort reset from high to Default/).waitFor();
    assert.equal(await page.locator("#timeline").getByText(/Thinking effort reset/).count(), 0);
    await page.getByRole("button", { name: "+ New session", exact: true }).click();
    await effort.selectOption("none");
    await model.focus();
    await model.selectOption("openai/prism");
    await details.getByText(/none is unavailable on this route/).waitFor();
    assert.equal(await effort.inputValue(), "none");
  } else {
    await page.getByRole("button", { name: "+ New session", exact: true }).click();
    if (!await model.isVisible()) await page.locator("#details-toggle").click();
    await model.focus();
    await model.selectOption("openai/prism");
    await details.getByText("Updated", { exact: true }).waitFor();
    assert.equal(await details.getByLabel("Mode", { exact: true }).inputValue(),
      "workspace");
    if (!entry.baseline) {
      await effort.locator('option[value="xhigh"]')
        .waitFor({ state: "attached" });
    }
    await effort.selectOption("high");
    const session = await send("oi");
    if (entry.baseline) {
      const failure = replies.locator(".model-failure");
      await failure.getByText("Model request failed · OpenAI").waitFor();
      await failure.locator("summary").click();
      await failure.getByText("HTTP 400", { exact: true }).waitFor();
      await failure.getByText(/Function tools with reasoning_effort/).waitFor();
    } else {
      await replies.getByText("Oi!", { exact: true }).waitFor();
      await send("Read proof.txt and tell me its marker.");
      await replies.getByText("Read the marker " + entry.marker).waitFor();
      console.log(session);
    }
  }
  assert.deepEqual(errors, []);
} catch (error) {
  console.error(await page.locator("#frame").innerText());
  throw error;
} finally {
  await browser.close();
}
