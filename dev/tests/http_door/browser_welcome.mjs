import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage({ viewport: { width: 1240, height: 820 } });
page.setDefaultTimeout(6000);
const errors = [];
page.on("pageerror", error => errors.push(error.message));
const card = page.locator("#welcome");
const button = name => card.getByRole("button", { name });
const capture = async name => {
  if (entry.shots) await page.screenshot({ path: join(entry.shots, name + ".png") });
};

async function choose() {
  await card.waitFor();
  assert.equal(await button("Sign in with ChatGPT").count(), 1);
  assert.equal(await button("Remote server").count(), 1);
  assert.equal(await button("Find models ·").count(), 0);
  assert.match(await card.textContent(), /Detected automatically.*Ollama.*LM Studio.*llama-server/);
  await capture(entry.route);
  if (entry.route === "api_key") {
    // After the finite local detection pass, a sign-in button by itself
    // must not repeatedly fetch accounts or revive an idle server.
    const lists = [];
    const observe = request => {
      if (new URL(request.url()).pathname === "/api/request"
          && request.postDataJSON().message === "model/server/list") lists.push(request);
    };
    page.on("request", observe);
    await page.waitForTimeout(1600);
    page.off("request", observe);
    assert.equal(lists.length, 0, "Idle Welcome polled model accounts");
    for (const [theme, head] of [["dark", "#ff6157"], ["light", "#c92e26"]]) {
      await page.emulateMedia({ colorScheme: theme, reducedMotion: "reduce" });
      await page.waitForFunction(name => document.documentElement.dataset.theme === name, theme);
      for (const mark of [".brand", ".start-mark"]) {
        const logo = page.locator(mark + " .dot-ring");
        assert.ok(await logo.isVisible());
        assert.equal(await logo.evaluate(svg => getComputedStyle(svg).filter), "none");
        assert.equal(await logo.evaluate(svg => getComputedStyle(svg).getPropertyValue("--ring-head").trim()), head);
      }
      await capture("orientation-" + theme);
    }
  }
  if (entry.route === "remote") {
    await button("Remote server").click();
    await card.getByLabel("SSH host or API URL").fill(entry.target);
    await capture("remote-server");
    await button("Find models").click();
    await card.getByLabel("Server name").fill("rig");
  } else if (entry.route === "api_key") {
    await page.setViewportSize({ width: 385, height: 690 });
    await button("Paste an API key").click();
    await card.locator("select").selectOption("openai");
    await capture("key");
    const key = card.locator("input[type=password]");
    await key.fill("synthetic-welcome");
    await button("Find models").click();
  } else {
    await button(/^OpenAI$/).click();
  }
  const model = card.getByLabel("Model", { exact: true });
  await model.waitFor();
  if (entry.route === "unlisted") {
    assert.equal(await model.inputValue(), "");
    await model.click();
    await page.getByRole("option", { name: "prism", exact: true }).click();
  }
  assert.equal(await model.inputValue(), entry.route === "remote" ? "available" : "prism");
  await capture("model-" + entry.route);
  await button(entry.route === "remote" ? "Test and connect" : "Test and start").click();
}

try {
  await page.goto(entry.url);
  await page.locator("#new-session:enabled").waitFor({ state: "attached" });
  if (entry.route !== "local") await choose();
  await card.waitFor({ state: "detached" });
  await page.waitForFunction(() => document.activeElement?.id === "text");
  await page.reload();
  await page.locator("#new-session:enabled").waitFor({ state: "attached" });
  await page.locator("#text:visible").waitFor();
  assert.equal(await card.count(), 0);
  assert.deepEqual(errors, []);
} catch (error) {
  console.error(errors, (await card.textContent({ timeout: 100 }).catch(() => "")));
  throw error;
} finally {
  await browser.close();
}
