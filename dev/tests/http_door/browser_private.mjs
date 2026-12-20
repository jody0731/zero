// Real private-input UI and protocol; the only credential is synthetic.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { launchBrowser } from './browser.mjs';
const entry = JSON.parse(await readFile(process.argv[2], 'utf8'));
const browser = await launchBrowser();
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(entry.url);
  await page.getByRole('button', { name: '+ New session', exact: true }).waitFor();
  // Also follow the link after the initial session listing is fully settled.
  if (!entry.cancel) await page.locator('#new-session:enabled').waitFor();
  const created = await page.evaluate(async workspace => {
    const response = await fetch('/api/request', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: 'session/send', id: 'private-browser-test',
        text: 'Set up my model connection.', workspace, source: 'web',
        mode: 'full' }),
    });
    return response.json();
  }, entry.workspace);
  assert.ok(created.session, JSON.stringify(created));
  await page.goto(new URL(`/#session=${created.session}`, entry.url).href);
  const field = page.locator('#ask input[type=password]');
  await field.waitFor();
  await page.locator('.turn-progress.waiting').getByText('Waiting for you').waitFor();
  const instructions = await page.locator('#ask').innerText();
  assert.ok(instructions.includes(entry.recipient));
  assert.ok(instructions.includes('Copy the full API key'));
  assert.ok(instructions.includes('machine-local 0600 file'));
  assert.ok(!instructions.toLowerCase().includes('credentials'));
  await page.reload();
  await field.waitFor();
  await page.locator('.turn-progress.waiting').getByText('Waiting for you').waitFor();
  if (entry.cancel) {
    await page.locator('#ask').getByRole('button', { name: 'Cancel' }).click();
  } else {
    await field.fill(entry.value);
    await page.locator('#ask').getByRole('button', { name: 'Continue' }).click();
  }
  await page.locator('.turn-replies').getByText(entry.answer, {
    exact: true,
  }).waitFor();
  await page.locator('.turn:has(.turn-progress:not(.active)) .turn-replies').last().waitFor();
  assert.ok(!(await page.locator('body').innerText()).includes(entry.value));
  assert.ok(!(await page.evaluate(() => JSON.stringify(localStorage)))
    .includes(entry.value));
  assert.deepEqual(errors, []);
  console.log('Private input passed: real form, reload, answer and resumed turn.');
} finally {
  await browser.close();
}
