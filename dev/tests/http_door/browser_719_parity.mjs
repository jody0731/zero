// Playwright E2E test for Z.E.R.O. 7.19 Browser Web UI parity:
// (1) Projects sidebar (+ Project, + new session in project.root, rename, remove, Unassigned),
// (2) Button-free shared live stdio MCP caller session (via <caller> badge, speaker tags, direct typing, 0 Takeover Mode),
// (3) Unified Settings -> Connections (Model API key + MCP ${VAR} secret, 0 raw secret leaks),
import assert from "node:assert/strict";
import { existsSync, writeFileSync } from "node:fs";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { launchBrowser } from "./browser.mjs";

const url = process.env.ZERO_WEB_URL;
const projectDir = process.env.ZERO_PROJECT_DIR;
const tempProjectDir = process.env.ZERO_TEMP_PROJECT_DIR;
const [command, ...args] = JSON.parse(process.env.ZERO_MCP_COMMAND);
const barrierEnteredFile = process.env.ZERO_BARRIER_ENTERED;
const barrierReleaseFile = process.env.ZERO_BARRIER_RELEASE;
const modelSecret = "fixture-719-model-secret-never-shown";
const mcpSecret = "mcp-synthetic-719-token-never-shown";

assert.ok(url, "ZERO_WEB_URL is required");
assert.ok(projectDir, "ZERO_PROJECT_DIR is required");
assert.ok(tempProjectDir, "ZERO_TEMP_PROJECT_DIR is required");
assert.ok(barrierEnteredFile, "ZERO_BARRIER_ENTERED is required");
assert.ok(barrierReleaseFile, "ZERO_BARRIER_RELEASE is required");

const caller = spawn(command, args, { cwd: projectDir, stdio: ["pipe", "pipe", "inherit"] });
const lines = createInterface({ input: caller.stdout })[Symbol.asyncIterator]();
let nextId = 0;
async function rpc(method, params) {
  const id = ++nextId;
  caller.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
  const line = await lines.next();
  assert.ok(!line.done, "MCP closed early");
  const payload = JSON.parse(line.value);
  assert.equal(payload.id, id);
  assert.ok(!payload.error, `MCP RPC error: ${JSON.stringify(payload.error)}`);
  assert.ok(!payload.result?.isError, `MCP tool error: ${JSON.stringify(payload.result)}`);
  return payload.result;
}

async function callMcpTool(name, args) {
  const result = await rpc("tools/call", { name, arguments: args });
  return result.structuredContent;
}

const browser = await launchBrowser();
const context = await browser.newContext();
const page = await context.newPage();
const errors = [];
const alerts = [];
page.on("pageerror", (error) => errors.push(error.message));
page.on("dialog", async (dialog) => {
  alerts.push(dialog.message());
  await dialog.accept();
});

try {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await page.locator("#new-session:enabled").waitFor({ state: "attached", timeout: 15000 });
  await page.locator("#add-project:enabled").waitFor({ state: "attached", timeout: 15000 });

  // Confirm 0 Takeover Mode controls exist anywhere in the UI.
  assert.equal(
    await page.getByText(/takeover mode/i).count(),
    0,
    "Web UI must never render Takeover Mode controls",
  );

  // 1. Projects sidebar: add project, start session via +, rename, add & remove temp project, Unassigned.
  await page.locator("#add-project").click();
  const addDialog = page.locator("dialog[open]");
  await addDialog.getByLabel("Project folder").fill(projectDir);
  await addDialog.getByLabel("Project name").fill("Alpha Repo");
  await addDialog.getByRole("button", { name: "Add project", exact: true }).click();

  const alphaGroup = page.locator(".project-group").filter({ hasText: "Alpha Repo" });
  await alphaGroup.waitFor({ timeout: 15000 });

  // Unassigned session seeded by Python harness should sit inside Unassigned group.
  const unassignedGroup = page.locator('.project-group[data-project-group="__unassigned__"]');
  await unassignedGroup.waitFor({ timeout: 15000 });
  assert.ok(
    (await unassignedGroup.locator(".row").count()) >= 1,
    "Unassigned group should contain the unassigned session",
  );

  // Click + on Alpha Repo to start a session pre-filled with project.root & project_id.
  await alphaGroup.locator(".project-new-session").click();
  await page.locator("#text").fill("Hello from Alpha project");
  await page.locator("#send").click();
  await page.locator(".turn-replies").getByText("Fake reply").first().waitFor({ timeout: 15000 });
  await page.waitForFunction(
    () => document.querySelectorAll('.project-group:not([data-project-group="__unassigned__"]) .row').length >= 1,
    { timeout: 15000 },
  );

  const toggle = alphaGroup.locator(".project-toggle");
  const current = alphaGroup.locator(".row").first();
  const rowAnchor = await current.boundingBox();
  const toggleAnchor = await toggle.boundingBox();
  await toggle.click();
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await current.isVisible(), false);
  assert.deepEqual(await toggle.boundingBox(), toggleAnchor);
  await page.reload();
  await page.locator("#new-session:enabled").waitFor();
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await current.isVisible(), false);
  assert.deepEqual(await toggle.boundingBox(), toggleAnchor);
  await toggle.click();
  assert.deepEqual(await current.boundingBox(), rowAnchor);
  assert.ok(!(await current.locator(".where").innerText()).includes(projectDir.split("/").at(-1)));

  // Rename Alpha Repo -> Alpha Renamed.
  const projectActions = alphaGroup.locator(".project-header .session-actions > button");
  const projectAnchor = await projectActions.boundingBox();
  await projectActions.click();
  assert.deepEqual(await projectActions.boundingBox(), projectAnchor);
  await alphaGroup.locator(".project-header").getByRole("button", { name: "Rename", exact: true }).click();
  await alphaGroup.getByLabel("Project name").fill("Alpha Renamed");
  await alphaGroup.getByRole("button", { name: "Save", exact: true }).click();
  const renamedGroup = page.locator(".project-group").filter({ hasText: "Alpha Renamed" });
  await renamedGroup.waitFor({ timeout: 15000 });

  // Add a temporary project and remove it cleanly.
  await page.locator("#add-project").click();
  const tempDialog = page.locator("dialog[open]");
  await tempDialog.getByLabel("Project folder").fill(tempProjectDir);
  await tempDialog.getByLabel("Project name").fill("Temp Project");
  await tempDialog.getByRole("button", { name: "Add project", exact: true }).click();
  const tempGroup = page.locator(".project-group").filter({ hasText: "Temp Project" });
  await tempGroup.waitFor({ timeout: 15000 });
  await tempGroup.locator(".project-header .session-actions > button").click();
  await tempGroup.getByRole("button", { name: "Remove project", exact: true }).click();
  await page.locator(".confirm-dialog").getByText(/project permissions/).waitFor();
  await page.locator(".confirm-dialog").getByRole("button", { name: "Remove project" }).click();
  await tempGroup.waitFor({ state: "detached", timeout: 15000 });

  // 2. Live stdio MCP caller-started session: start with wait=false while the model barrier
  // holds the caller turn actively running, type human input mid-turn, release barrier,
  // and verify human entry + continued stdio MCP caller access with 0 Takeover Mode lockout.
  const hello = await rpc("initialize", { clientInfo: { name: "Browser fixture caller" } });
  assert.equal(hello.serverInfo.name, "zero");
  const callerStart = await callMcpTool("start_agent", {
    message: "Caller active turn for 7.19",
    workspace: projectDir,
    wait_seconds: 0,
  });
  const callerSid = callerStart.agent_id;
  assert.ok(callerSid, `start_agent did not return agent_id: ${JSON.stringify(callerStart)}`);

  // Wait until the fixture model confirms the caller turn is actively parked mid-flight.
  const enteredDeadline = Date.now() + 15000;
  while (!existsSync(barrierEnteredFile)) {
    assert.ok(Date.now() < enteredDeadline, "Caller turn did not reach model barrier in time");
    await new Promise((r) => setTimeout(r, 30));
  }

  const callerRow = page.locator(`#session-list [data-session="${callerSid}"]`);
  await callerRow.waitFor({ timeout: 15000 });
  const viaCaller = await callerRow.getAttribute("data-via-caller");
  assert.ok(viaCaller, "Caller session row must expose data-via-caller");
  const callerWhere = await callerRow.locator(".where").textContent();
  assert.ok(
    callerWhere.includes(`via ${viaCaller}`),
    `Expected via ${viaCaller} badge in: ${callerWhere}`,
  );
  await callerRow.locator(".state.running").waitFor({ timeout: 15000 });

  // Open the actively running caller-started session and verify caller speaker tag + 0 Takeover Mode.
  await callerRow.click();
  await page.locator("#timeline").getByText("Caller active turn for 7.19").waitFor({ timeout: 15000 });
  assert.ok(
    (await page.locator('#timeline .external-speaker .speaker-tag[data-speaker-kind="caller"]').count()) >= 1,
    "Caller entry must render a caller speaker tag",
  );
  assert.equal(await page.getByText(/takeover mode/i).count(), 0);

  // Submit human input from the visible composer WHILE the caller's turn is actively in flight!
  const humanSubmit = page.waitForResponse(
    (resp) => resp.url().endsWith("/api/request")
      && resp.request().postDataJSON()?.message === "session/submit"
      && resp.request().postDataJSON()?.text === "Human mid-turn browser input",
    { timeout: 15000 },
  );
  await page.locator("#text").fill("Human mid-turn browser input");
  await page.locator("#send").click();
  const submitResp = await humanSubmit;
  assert.equal(submitResp.status(), 200);
  const submitBody = await submitResp.json();
  assert.equal(submitBody.ok, true, `Human mid-turn submit refused: ${JSON.stringify(submitBody)}`);
  assert.ok(
    ["steered", "queued"].includes(submitBody.handled_as),
    `Expected busy mid-turn receipt (steered/queued), got: ${JSON.stringify(submitBody)}`,
  );

  // Release the model barrier ONLY AFTER human input was submitted mid-turn!
  writeFileSync(barrierReleaseFile, "go\n", "utf-8");

  await page.locator("#timeline").getByText("Human mid-turn browser input").waitFor({ timeout: 15000 });
  await page.waitForFunction(
    () => document.querySelectorAll('#timeline .entry.you[data-speaker-kind="user"]').length >= 1
      && document.querySelectorAll('#timeline .speaker-tag[data-speaker-kind="zero"]').length >= 1
      && document.querySelectorAll("#timeline .turn-replies").length >= 1,
    { timeout: 15000 },
  );

  // Confirm stdio MCP caller retains full read + continue access AND human event has actor.kind === "user"!
  const readAfter = await callMcpTool("agents", { action: "read", agent_id: callerSid });
  const humanEvent = (readAfter.events || []).find(
    (ev) => ev?.entry?.fields?.text === "Human mid-turn browser input",
  );
  assert.ok(humanEvent, `Caller agents(read) missing human input event: ${JSON.stringify(readAfter)}`);
  assert.equal(
    humanEvent.entry?.fields?.actor?.kind,
    "user",
    `Expected actor.kind === "user" on human event, got: ${JSON.stringify(humanEvent)}`,
  );
  const callerFollowUp = await callMcpTool("message", {
    agent_id: callerSid,
    message: "Caller follow-up after human mid-turn input",
  });
  assert.equal(callerFollowUp.agent_id, callerSid);
  assert.deepEqual(callerFollowUp.from_user, []);
  assert.deepEqual(readAfter.from_user.map(row => row.message), ["Human mid-turn browser input"]);
  await page.locator("#timeline").getByText("Caller follow-up after human mid-turn input").waitFor({ timeout: 15000 });

  // 3. Unified Settings -> Connections tab: manage BOTH Model API key & MCP ${VAR} secret.
  await page.locator("#settings-open").click();
  await page.locator("#settings-tabs").getByRole("button", { name: "Connections", exact: true }).click();
  await page.locator('[data-accounts-owner="model"]').waitFor({ timeout: 15000 });
  assert.equal(await page.locator('[data-accounts-owner="mcp"]').count(), 0);

  // Set OpenAI API key via Connections tab.
  const openaiRow = page.locator('[data-server="openai"]');
  await openaiRow.waitFor({ timeout: 15000 });
  await openaiRow.click();
  const modelPanel = page.locator('[data-account-editor="model:openai"]');
  await modelPanel.waitFor({ timeout: 15000 });
  const modelKeyInput = modelPanel.locator('[data-account-secret-input="model"]');
  assert.equal(await modelKeyInput.getAttribute("type"), "password");
  await modelKeyInput.fill(modelSecret);
  await modelPanel.getByRole("button", { name: "Save key", exact: true }).click();
  await modelPanel.getByText("Key saved", { exact: true }).waitFor({ timeout: 15000 });
  await page.locator(".connection-back").click();
  await openaiRow.getByText("Key saved", { exact: true }).waitFor({ timeout: 15000 });

  // Set MCP ${DEMO_MCP_SECRET} via Connections tab.
  await page.locator("#settings-body").getByRole("button", { name: "MCP servers" }).click();
  await page.locator('[data-accounts-owner="mcp"]').waitFor({ timeout: 15000 });
  const mcpRow = page.locator('[data-server="demo_mcp"]');
  await mcpRow.waitFor({ timeout: 15000 });
  await mcpRow.click();
  const mcpPanel = page.locator('[data-account-editor="mcp:demo_mcp"]');
  await mcpPanel.waitFor({ timeout: 15000 });
  await mcpPanel.getByRole("button", { name: "Set secret", exact: true }).click();
  const varInput = mcpPanel.locator('[data-account-var-input="mcp"]');
  const secretInput = mcpPanel.locator('[data-account-secret-input="mcp"]');
  assert.equal(await secretInput.getAttribute("type"), "password");
  await varInput.fill("DEMO_MCP_SECRET");
  await secretInput.fill(mcpSecret);
  await mcpPanel.getByRole("button", { name: "Save secret", exact: true }).click();
  await mcpPanel.locator(".model-status").filter({ hasText: "Saved secret" }).waitFor();
  await page.locator(".connection-back").click();
  await page.locator("#settings-body").getByRole("button", { name: "Credentials" }).click();
  await page.locator('[data-credential-ref="mcp:demo_mcp"]').waitFor({ timeout: 15000 });
  await page.locator('[data-credential-ref="model:openai"]').waitFor({ timeout: 15000 });

  // Credential metadata opens the right editor and returns to the same directory.
  for (const ref of ["mcp:demo_mcp", "model:openai"]) {
    const row = page.locator('button[data-credential-ref="' + ref + '"]');
    await row.click();
    await page.locator('[data-account-editor="' + ref + '"]').waitFor();
    assert.equal(await page.locator('#settings-body input[type=password]').evaluateAll(
      fields => fields.some(input => input.value)), false);
    await page.locator(".connection-back").filter({ hasText: "Credentials" }).click();
    await row.waitFor();
  }

  // Verify 0 raw secret values exist anywhere in DOM text or HTML.
  const leaked = await page.evaluate(
    ([s1, s2]) => document.documentElement.innerHTML.includes(s1)
      || document.documentElement.innerHTML.includes(s2),
    [modelSecret, mcpSecret],
  );
  assert.equal(leaked, false, "Raw secret values must never appear in DOM");
  await page.locator("#settings-close").click();

  assert.equal(await page.locator("#composer").isVisible(), true);
  const previous = page.url();
  await page.locator("#orchestration-open").click();
  const library = page.getByRole("dialog", { name: "Orchestration" });
  const skills = library.getByRole("navigation", { name: "Orchestration skills" });
  await skills.getByRole("button", { name: /\/council\s*Built in/ }).click();
  await library.locator("button[aria-pressed=true]").filter({ hasText: "/council" }).waitFor();
  await library.getByText("Edit or fork").click();
  await library.locator("[name=name]").fill("product-review");
  await library.locator("[name=scope]").selectOption("user");
  await library.getByRole("button", { name: "Save skill", exact: true }).click();
  await skills.getByRole("button", { name: /\/product-review\s*My skills/, pressed: true }).waitFor();
  await library.locator("[name=goal]").fill("Compare two options");
  await library.getByText("Start session", { exact: true }).click();
  await page.waitForFunction(previous => location.hash.startsWith("#session=") && location.href !== previous, previous);
  await page.locator(".turn-replies").getByText("Fake reply").first().waitFor();
  await page.locator("#text").fill("Narrow the question");
  await page.locator("#send").click();
  await page.locator(".turn-replies").getByText("Fake reply").nth(1).waitFor();
  assert.deepEqual(errors, [], `Unexpected page errors: ${errors.join("; ")}`);
  assert.deepEqual(alerts, [], `Unexpected browser alerts: ${alerts.join("; ")}`);
} catch (err) {
  if (alerts.length) console.error("ALERTS:", alerts);
  if (errors.length) console.error("PAGEERRORS:", errors);
  try {
    const diag = await page.evaluate(() => ({
      hash: location.hash,
      timeline: document.querySelector("#timeline")?.innerText?.slice(0, 600),
      draftStatus: document.querySelector("#draft-status")?.textContent,
      ask: document.querySelector("#ask")?.innerText?.slice(0, 300),
      sessions: [...document.querySelectorAll("#session-list .row")].map((r) => r.textContent),
    }));
    console.error("DIAG:", JSON.stringify(diag, null, 2));
  } catch { /* ignore */ }
  throw err;
} finally {
  caller.stdin.end();
  await browser.close();
}
