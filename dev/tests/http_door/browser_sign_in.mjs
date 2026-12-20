// Real private sign-in card and SSE, with no input fields in the card.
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
  const ask = page.locator('#ask');
  const done = ask.getByRole('button', { name: 'Done signing in', exact: true });
  const cancel = ask.getByRole('button', { name: 'Cancel', exact: true });

  async function checkAsk() {
    await ask.getByRole('heading', { name: entry.title, exact: true }).waitFor();
    await page.locator('.turn-progress.waiting').getByText('Waiting for you').waitFor();
    assert.ok((await ask.locator('.private-instructions').innerText()).includes(entry.instructions));
    await ask.getByText(entry.privacy, { exact: true }).waitFor();
    await done.waitFor();
    await cancel.waitFor();
    assert.equal(await ask.locator('input').count(), 0);
  }

  await checkAsk();
  const askId = await ask.getAttribute('data-ask');
  assert.ok(askId);
  const [stream] = await Promise.all([
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === '/api/events' && url.searchParams.get('session') === entry.session;
    }),
    page.reload(),
  ]);
  assert.ok(stream.ok());
  assert.equal(await stream.headerValue('content-type'), 'text/event-stream');
  await checkAsk();
  assert.equal(await ask.getAttribute('data-ask'), askId);

  const isSignInReply = request => request.method() === 'POST'
    && new URL(request.url()).pathname === '/api/request'
    && request.postDataJSON().message === 'computer/sign_in_done';

  if (!entry.cancel) {
    // Address a stale ask once so the real server refuses it and the user can retry.
    let release;
    const held = new Promise(resolve => { release = resolve; });
    const refuseOnce = async route => {
      const request = route.request();
      if (!isSignInReply(request)) return route.continue();
      await held;
      await route.continue({ postData: { ...request.postDataJSON(), ask: 'stale-ask' } });
    };
    await page.route('**/api/request', refuseOnce);
    try {
      await done.click();
      assert.ok(await done.isDisabled());
      assert.ok(await cancel.isDisabled());
    } finally {
      release();
    }
    const error = ask.locator('.error');
    await error.waitFor();
    assert.equal(await error.textContent(), 'That private sign-in prompt no longer waits.');
    assert.ok(await done.isEnabled());
    assert.ok(await cancel.isEnabled());
    await page.unroute('**/api/request', refuseOnce);
  }

  const [request] = await Promise.all([
    page.waitForRequest(isSignInReply),
    (entry.cancel ? cancel : done).click(),
  ]);
  const payload = request.postDataJSON();
  assert.equal(payload.session, entry.session);
  assert.equal(payload.ask, askId);
  assert.equal(payload.cancel, entry.cancel);
  await page.locator('.process .receipt').getByText(entry.outcome, { exact: true })
    .waitFor({ state: 'attached' });
  assert.equal(await page.locator('.entry.you').getByText(entry.outcome, { exact: true }).count(), 0);
  await page.locator('.turn-replies').getByText(entry.answer, { exact: true }).waitFor();
  await ask.waitFor({ state: 'hidden' });
  await page.locator('.turn-progress.active').waitFor({ state: 'hidden' });
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
