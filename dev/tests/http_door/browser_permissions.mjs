// Independent mode and network controls through the real browser and server.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { launchBrowser } from './browser.mjs';

const entry = JSON.parse(await readFile(process.argv[2], 'utf8'));
const browser = await launchBrowser();
const page = await browser.newPage();
const errors = [];
const refusals = [];
page.on('pageerror', error => errors.push(error.message));
page.on('dialog', async dialog => {
  refusals.push(dialog.message());
  await dialog.accept();
});

const modes = ['readOnly', 'workspace', 'full'];
const networks = ['off', 'on'];
const details = page.locator('#details');
const mode = details.getByLabel('Mode', { exact: true });
const network = page.locator('#settings-dialog [data-session-setting="network"]');
const settings = page.locator('#settings-dialog');
const defaultMode = settings.getByLabel('Mode', { exact: true });
const defaultNetwork = settings.getByLabel('Network', { exact: true });
const text = page.getByRole('textbox', { name: 'Message' });
const send = page.getByRole('button', { name: 'Send', exact: true });

async function request(message, fields = {}) {
  const response = await page.request.post(new URL('/api/request', page.url()).href,
    { data: { message, ...fields } });
  const reply = await response.json();
  assert.ok(reply.ok, reply.error);
  return reply;
}

function options(select) {
  return select.locator('option:not([disabled])').evaluateAll(options =>
    options.map(option => option.value));
}

async function update(session, select, field, value) {
  if (await select.inputValue() === value) return;
  const saved = page.waitForResponse(response => {
    if (!response.url().endsWith('/api/request')) return false;
    const payload = response.request().postDataJSON();
    return payload.message === 'session/set' && payload.session === session
      && payload[field] === value;
  });
  await select.selectOption(value);
  const response = await saved;
  const payload = response.request().postDataJSON();
  assert.equal(Object.hasOwn(payload, field === 'mode' ? 'network' : 'mode'), false);
  assert.deepEqual((await response.json()).set, { [field]: value });
}

async function openSettings(previous = "Current session") {
  assert.equal(await details.locator('[data-session-setting="network"]').count(), 0);
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  const selected = settings.getByRole('button', { name: previous, exact: true });
  assert.equal(await selected.getAttribute("aria-pressed"), "true");
  if (previous === "Defaults") await settings.getByRole('button', { name: 'Current session' }).click();
  await network.waitFor();
}

async function closeSettings(name = 'Back') {
  await settings.getByRole('button', { name, exact: true }).click();
  await settings.waitFor({ state: 'hidden' });
}

async function answered() {
  await page.locator('.turn-replies').getByText('Browser answer.').waitFor();
  return new URLSearchParams(new URL(page.url()).hash.slice(1)).get('session');
}

try {
  await page.goto(entry.url);
  await mode.waitFor();
  assert.deepEqual(await options(mode), modes);
  await openSettings();
  assert.deepEqual(await options(network), networks);
  assert.equal(await network.inputValue(), 'off');
  await settings.getByRole('button', { name: 'Defaults' }).click();
  await defaultMode.waitFor();
  assert.deepEqual(await options(defaultMode), modes);
  assert.deepEqual(await options(defaultNetwork), networks);
  assert.equal(await defaultNetwork.inputValue(), 'off');

  assert.equal(await defaultMode.inputValue(), 'workspace');
  await defaultMode.selectOption('full');
  assert.equal(await defaultNetwork.inputValue(), 'off');
  await defaultNetwork.selectOption('on');
  assert.equal(await defaultMode.inputValue(), 'full');
  await closeSettings('Apply changes');
  const hello = await request('server/hello');
  assert.deepEqual([hello.mode, hello.network], ['full', 'on']);

  await mode.selectOption('readOnly');
  await openSettings("Defaults");
  await network.selectOption('on');
  await closeSettings();
  await text.fill('First message');
  await send.click();
  const session = await answered();
  const runs = async () => (await request('session/read', { session, limit: 0 })).runs_with;
  const initial = await runs();
  assert.deepEqual([initial.mode, initial.network], ['readOnly', 'on']);
  for (const eachMode of modes) {
    await update(session, mode, 'mode', eachMode);
    await openSettings();
    for (const eachNetwork of networks) {
      await update(session, network, 'network', eachNetwork);
      const current = await runs();
      assert.deepEqual([current.mode, current.network], [eachMode, eachNetwork]);
    }
    await closeSettings();
  }

  await text.fill('/network');
  await send.click();
  await network.waitFor();
  assert.equal(await network.evaluate(control => document.activeElement === control), true);
  assert.equal(await network.inputValue(), 'on');
  await closeSettings();

  const off = page.waitForResponse(response => response.url().endsWith('/api/request')
    && response.request().postDataJSON()?.network === 'off');
  await text.fill('/network off');
  await send.click();
  await off;
  await page.reload();
  await mode.waitFor();
  await openSettings();
  assert.deepEqual([await mode.inputValue(), await network.inputValue()], ['full', 'off']);

  const launch = new URL('/#' + new URLSearchParams({ session, network: 'on' }), entry.url);
  await page.goto('about:blank');
  await page.goto(launch.href);
  await mode.waitFor();
  await openSettings();
  assert.deepEqual([await mode.inputValue(), await network.inputValue()], ['full', 'on']);
  assert.equal((await runs()).network, 'on');
  assert.deepEqual(refusals, []);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
