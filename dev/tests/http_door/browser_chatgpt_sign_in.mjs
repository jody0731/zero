import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { launchBrowser } from "./browser.mjs";

const entry = JSON.parse(await readFile(process.argv[2], "utf8"));
const browser = await launchBrowser();
const page = await browser.newPage();
const errors = [];
const requests = [];
page.on("pageerror", error => errors.push(error.message));
page.on("request", request => {
  if (new URL(request.url()).pathname === "/api/request") {
    requests.push(request.postDataJSON());
  }
});
const settings = page.locator("#settings-dialog");
const tabs = page.locator("#settings-tabs");
const serverRow = page.locator('button[data-server="openai_chatgpt"]');
const panel = page.locator(".model-server-panel");
const signIn = panel.getByRole("button", { name: "Sign in with ChatGPT", exact: true });
const cancel = panel.getByRole("button", { name: "Cancel sign-in", exact: true });
const startOver = panel.getByRole("button", { name: "Start over", exact: true });
const link = panel.getByRole("link", { name: "Open ChatGPT sign-in", exact: true });

async function openManage() {
  if (!await settings.isVisible()) {
    await page.locator("#new-session:enabled").waitFor({ state: "attached" });
    await page.locator("#settings-open").click();
  }
  await tabs.getByRole("button", { name: "Connections", exact: true }).click();
  await serverRow.waitFor();
  assert.equal(await serverRow.getAttribute("aria-label"), "Manage model account for OpenAI (ChatGPT Subscription)");
  await serverRow.click();
}

function request(message, fields = {}) {
  return page.evaluate(async (payload) => {
    const response = await fetch("/api/request", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return response.json();
  }, { message, ...fields });
}

async function pendingLogin() {
  const reply = await request("model/server/list");
  assert.equal(reply.ok, true);
  return reply.servers.find(row => row.name === "openai_chatgpt").pending_login;
}

async function pendingControls() {
  await cancel.waitFor();
  await startOver.waitFor();
  assert.equal(await signIn.count(), 0);
}

function callbackUrl(authUrl) {
  const consent = new URL(authUrl);
  const callback = new URL(consent.searchParams.get("redirect_uri"));
  assert.equal(callback.hostname, "127.0.0.1");
  callback.searchParams.set("state", consent.searchParams.get("state"));
  callback.searchParams.set("client_id", entry.clientId);
  callback.searchParams.set("code", "fixture-code");
  return callback;
}

try {
  await page.goto(entry.url);
  await openManage();
  await signIn.click();
  await link.waitFor();
  const first = await pendingLogin();
  assert.equal(first.flow, "pkce_loopback");
  assert.equal(first.supports_manual_callback, true);
  assert.equal(first.auth_url, await link.getAttribute("href"));
  const firstCallback = callbackUrl(await link.getAttribute("href"));

  // Give a suspended poll time to wake after Settings closes.
  await page.locator("#settings-close").click();
  await settings.waitFor({ state: "hidden" });
  await page.waitForTimeout(850);
  assert.deepEqual(await pendingLogin(), first);
  await openManage();
  await pendingControls();

  // Switching Settings tabs also unmounts the server panel.
  await tabs.getByRole("button", { name: "General", exact: true }).click();
  await panel.waitFor({ state: "detached" });
  await page.waitForTimeout(850);
  assert.deepEqual(await pendingLogin(), first);
  await page.reload();
  assert.deepEqual(await pendingLogin(), first);
  await openManage();
  await pendingControls();
  assert.equal(await link.getAttribute("href"), first.auth_url);

  const [replacementResponse] = await Promise.all([
    page.waitForResponse(response => {
      const request = response.request();
      if (request.method() !== "POST" || new URL(request.url()).pathname !== "/api/request") return false;
      const fields = request.postDataJSON();
      return fields.message === "model/server/login_start"
        && fields.name === "openai_chatgpt" && fields.replace === true;
    }),
    startOver.click(),
  ]);
  assert.equal(replacementResponse.ok(), true);
  const replacement = await replacementResponse.json();
  assert.equal(replacement.ok, true);
  assert.notEqual(replacement.login_id, first.login_id);
  assert.notEqual(replacement.auth_url, first.auth_url);
  await link.and(page.locator(`a[href=${JSON.stringify(replacement.auth_url)}]`)).waitFor();
  const updatedHref = await link.getAttribute("href");
  assert.equal(updatedHref, replacement.auth_url);
  assert.equal((await pendingLogin()).login_id, replacement.login_id);
  assert.notEqual(callbackUrl(updatedHref).port, firstCallback.port);
  assert.equal((await request("model/server/login_status", {
    login_id: first.login_id,
  })).status, "cancelled");

  await cancel.click();
  await signIn.waitFor();
  assert.equal(await pendingLogin(), undefined);
  assert.deepEqual(
    requests.filter(row => row.message === "model/server/login_cancel").map(row => row.login_id),
    [replacement.login_id],
  );

  // An external client starts while the panel still shows Sign in.
  await page.evaluate(() => window.dispatchEvent(new Event("workbench-hide")));
  const hidden = requests.length;
  await page.waitForTimeout(1500);
  assert.equal(requests.slice(hidden).filter(r => r.message === "model/server/list").length, 0);
  const external = await request("model/server/login_start", { id: "external-client", name: "openai_chatgpt" });
  assert.equal(external.ok, true);
  await page.evaluate(() => window.dispatchEvent(new Event("workbench-show")));
  await pendingControls();
  assert.equal((await pendingLogin()).login_id, external.login_id);
  const callback = callbackUrl(external.auth_url).href;
  const field = panel.getByLabel("Paste callback URL");
  await field.fill(callback);
  await panel.getByRole("button", { name: "Finish sign-in" }).click();
  await panel.locator(".connection-state").getByText(/^agent@example\.test/).waitFor();
  assert.equal(await field.count(), 0);
  assert.ok(requests.some(row => row.message === "model/server/login_complete"
    && row.login_id === external.login_id && row.callback_url === callback));
  assert.equal(await page.evaluate(value => (
    Object.values(localStorage).concat(Object.values(sessionStorage)).some(item => item.includes(value))
  ), "fixture-code"), false);
  await panel.getByRole("button", { name: "Sign out", exact: true }).waitFor();
  assert.equal(await pendingLogin(), undefined);
  assert.equal(await cancel.count(), 0);
  assert.equal(await startOver.count(), 0);

  const accounts = await request("model/server/account/list", { name: "openai_chatgpt" });
  const {
    registration_id: registrationId,
    account_label: accountLabel,
    agent_name_hint: agentNameHint,
  } = accounts.accounts[0];
  assert.ok(agentNameHint);
  const displayLabel = `${accountLabel} · ${agentNameHint}`;
  await panel.getByText(displayLabel, { exact: true }).waitFor();
  const disconnected = await request("model/server/logout", {
    id: "external-disconnect", name: "openai_chatgpt", registration_id: registrationId,
  });
  assert.equal(disconnected.revocation, "pending_remote_confirmation");
  await panel.getByText(`${displayLabel} · Disconnect pending`).waitFor();
  for (const [label, forceLocal] of [["Retry disconnect", false], ["Clear locally", true]]) {
    const sent = page.waitForRequest(raw => new URL(raw.url()).pathname === "/api/request"
      && raw.postDataJSON().message === "model/server/logout");
    await panel.getByRole("button", { name: label, exact: true }).click();
    const fields = (await sent).postDataJSON();
    assert.equal(fields.registration_id, registrationId);
    assert.equal(fields.force_local, forceLocal);
    if (!forceLocal) await settings.getByText("Disconnect pending remote confirmation.", { exact: true }).waitFor();
  }
  await panel.getByText(`${displayLabel} · Signed out`).waitFor();

  const device = page.locator('button[data-server="fixture_device_server"]');
  await page.locator(".connection-back").click();
  assert.match(await device.getAttribute("aria-label"), /^Manage/);
  await device.click();
  await panel.getByRole("button", { name: "Sign in with Fixture Device", exact: true }).click();
  await panel.getByText("Enter code PUBLIC-20 at https://device.example.test/verify").waitFor();
  assert.equal(await panel.getByLabel("Paste callback URL").count(), 0);
  assert.equal(await panel.getByRole("link", { name: "Open verification page" }).getAttribute("href"),
    "https://device.example.test/verify");
  assert.ok(requests.some(row => row.message === "model/server/login_start" && row.name === "fixture_device_server"));
  await cancel.click();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
