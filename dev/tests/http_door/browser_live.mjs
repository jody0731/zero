// The real HTTP door, real server protocol and an isolated browser profile.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { launchBrowser } from './browser.mjs';
const entry = JSON.parse(await readFile(process.argv[2], 'utf8'));
const browser = await launchBrowser();
const context = await browser.newContext();
const page = await context.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.message));
// Hold the request, or just the acknowledgement, independently of the SSE
// stream. Use the real server and wait on visible effects instead of a timer.
async function delay(message, after = false) {
  await page.evaluate(({ message, after }) => {
    const send = window.fetch.bind(window);
    let resume, signal;
    const held = new Promise(r => { resume = r; });
    window[message] = { arrived: new Promise(r => { signal = r; }), resume };
    window.fetch = async (url, opts) => {
      if (url !== '/api/request' || JSON.parse(opts.body).message !== message) return send(url, opts);
      const response = after && await send(url, opts);
      // Releasing a held acknowledgement should leave no network reads pending.
      if (after) {
        const body = await response.json();
        response.json = async () => body;
      }
      signal();
      await held;
      return after ? response : send(url, opts);
    };
  }, { message, after });
  return {
    arrived: page.evaluate(key => window[key].arrived, message),
    release: () => page.evaluate(key => window[key].resume(), message),
  };
}

async function testBrowserBackDuringSessionLookup() {
  const original = page.url();
  const next = await page.evaluate(async workspace => {
    const { change } = await import('/ui/api.js');
    return (await change('session/start', { title: 'Second session', source: 'web', workspace })).session;
  }, entry.workspace);
  const listing = await delay('session/list', true);
  await page.evaluate(session => { location.hash = 'session=' + session; }, next);
  await listing.arrived;
  await page.evaluate(() => new Promise(resolve => {
    window.addEventListener('hashchange', () => resolve(), { once: true });
    history.back();
  }));
  assert.equal(page.url(), original);
  await listing.release();
  await page.evaluate(() => new Promise(requestAnimationFrame));
  assert.equal(page.url(), original);
  assert.equal(await page.locator('#session-title').textContent(), 'Renamed trial');
}

try {
  await page.goto(entry.url);
  await page.getByRole('button', { name: '+ New session', exact: true }).click();
  const title = page.locator('#session-title');
  const editor = page.getByRole('textbox', { name: 'Session name' });
  assert.equal(await title.textContent(), 'New session');
  assert.equal(await page.locator('dialog[open]').count(), 0);
  await page.getByRole('button', { name: 'Choose workspace' }).click();
  await page.getByRole('button', { name: 'Use this folder' }).click();
  assert.equal(await page.locator('.workspace-path').textContent(), entry.workspace);
  const mode = page.locator('#details').getByLabel('Mode', { exact: true });
  assert.equal(await mode.inputValue(), 'workspace');
  await mode.selectOption('readOnly');
  await title.click();
  await editor.fill('My browser trial');
  await editor.press('Enter');
  const sessions = async () => (await (await page.request.post(
    new URL('/api/request', page.url()).href,
    { data: { message: 'session/list' } })).json()).sessions;
  assert.equal((await sessions()).length, 0);
  await page.locator('#text').fill('A browser trial');
  const features = await delay('model/features');
  const sending = await delay('session/send');
  const loading = await delay('session/read');
  await page.evaluate(async () => (await import('/ui/api.js')).clearModelFeatures());
  assert.equal(await page.evaluate(() => {
    document.querySelector('#send').click();
    return document.querySelector('[data-outgoing] .bubble')?.textContent;
  }), 'A browser trial');
  await Promise.all([features.arrived, sending.arrived]);
  assert.equal((await sessions()).length, 0);
  await features.release();
  await sending.release();
  await loading.arrived;
  assert.equal(await page.locator('[data-outgoing] .bubble').textContent(), 'A browser trial');
  await loading.release();
  await page.locator('.turn-replies').getByText(
    'Scripted browser answer').waitFor();
  assert.equal(await page.locator('.turn').count(), 1);
  assert.equal(await page.locator('.entry.you').count(), 1);
  assert.equal(await page.locator('[data-outgoing]').count(), 0);
  assert.ok(!page.url().includes('pair='));
  assert.equal((await sessions())[0].title, 'My browser trial');
  assert.equal((await sessions())[0].mode, 'readOnly');
  assert.equal((await sessions())[0].workspace, entry.workspace);
  await title.click();
  await editor.fill('Renamed trial');
  await editor.press('Enter');
  await page.getByText('Renamed trial', { exact: true }).first().waitFor();
  const before = page.url();
  await page.locator('#new-session').click();
  assert.equal(await title.textContent(), 'New session');
  await page.locator('#text').fill('Unsent draft');
  await page.locator('#session-list .row').first().click();
  await page.locator('.turn-replies').getByText('Scripted browser answer').waitFor();
  assert.equal((await sessions()).length, 1);
  assert.equal(await page.locator('#text').inputValue(), '');
  await context.clearCookies();
  await page.reload();
  await page.locator('.turn-replies').getByText(
    'Scripted browser answer').waitFor();
  assert.equal(page.url(), before);
  assert.equal(await title.textContent(), 'Renamed trial');
  assert.ok((await context.cookies()).some(cookie => cookie.httpOnly));
  await page.locator('#text').fill('A second turn');
  const reply = await delay('session/submit', true);
  await page.locator('#send').click();
  await reply.arrived;
  await page.waitForFunction(() => document.querySelectorAll('.turn').length === 2);
  assert.equal(await page.locator('[data-outgoing]').count(), 0);
  assert.equal(await page.locator('.entry.you').count(), 2);
  await reply.release();
  await page.locator('.turn-progress.active').waitFor({ state: "hidden" });
  // The real server grants the new turn a rewind point after settling.
  await page.waitForFunction(() => Array.from(document.querySelectorAll(
    '.entry.you .message-action')).filter(button => button.textContent
      === 'Rewind and edit').length === 2);
  const rewind = await delay('session/rewind');
  await page.getByRole('button', { name: 'Rewind and edit' }).last().click();
  await page.locator('.confirm-dialog').getByRole('button', { name: 'Rewind and edit' }).click();
  await rewind.arrived;
  assert.equal(await page.locator('.turn:visible').count(), 1);
  assert.equal(await page.locator('.rewinding').innerText(), 'A second turn');
  await rewind.release();
  await page.waitForFunction(() => document.querySelector('#text').value
    === 'A second turn');
  await page.waitForFunction(() => document.querySelectorAll('.turn').length === 1);
  await page.reload();
  await page.locator('.turn-replies').getByText('Scripted browser answer').waitFor();
  assert.equal(await page.locator('#text').inputValue(), 'A second turn');
  // Another tab must abandon the old branch without losing its own draft.
  const other = await context.newPage();
  other.on("pageerror", error => errors.push(error.message));
  await other.goto(page.url());
  await other.locator(".turn-replies").getByText("Scripted browser answer").waitFor();
  await other.locator("#text").fill("Keep my second-tab draft");
  await page.locator("#text").fill("Will be left behind");
  await page.locator("#send").click();
  await other.getByText("Third answer to rewind").waitFor();
  const button = page.getByRole("button", { name: "Rewind and edit" });
  await button.nth(1).waitFor();
  const waiting = await delay("session/rewind");
  await button.nth(1).click();
  await page.locator(".confirm-dialog").getByRole("button", { name: "Rewind and edit" }).click();
  await waiting.arrived;
  await page.locator("#text").fill("Written after confirmation");
  await page.evaluate(async () => {
    const { addComposerAttachment } = await import("/ui/composer.js");
    const { state } = await import("/ui/dom.js");
    addComposerAttachment(state.open, { attachment_id: "local", name: "recent.txt" });
  });
  await waiting.release();
  for (const tab of [other, page]) {
    // Playwright polls the predicate's truthiness. Resolve imports before polling.
    const history = await tab.evaluateHandle(async () => {
      const { state } = await import("/ui/dom.js");
      const { entryType } = await import("/ui/entries.js");
      return { state, entryType };
    });
    await tab.waitForFunction(({ state, entryType }) =>
      document.querySelectorAll(".turn").length === 1
      && state.records.filter(item => entryType(item) === "sessions/rewind_note").length === 2, history);
    await history.dispose();
    assert.equal(await tab.getByText("Will be left behind").count(), 0);
  }
  assert.equal(await other.locator("#text").inputValue(), "Keep my second-tab draft");
  await other.close();
  await page.getByText("Rewound. Your newer draft was kept.").waitFor();
  assert.equal(await page.locator("#text").inputValue(), "Written after confirmation");
  await page.getByRole("button", { name: "Remove recent.txt" }).click();
  await testBrowserBackDuringSessionLookup();

  const logo = page.locator('.brand img');
  assert.ok(await logo.evaluate(img => img.complete && img.naturalWidth > 0));
  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
  await page.waitForFunction(() => document.querySelector('.brand img')
    .currentSrc.endsWith('wordmark-dark-grid.svg'));
  const icon = new URL('/ui/favicon-dark-still.svg', page.url()).href;
  assert.equal(await page.locator('link[rel="icon"]').first().getAttribute('href'),
    '/ui/favicon-dark-still.svg');
  assert.equal((await page.request.get(icon)).status(), 200);
  await mode.selectOption('workspace');
  await page.locator('#text').fill('Save a long preference');
  await page.locator('#send').click();
  const diff = page.locator('#ask pre').filter({ hasText: '--- ' });
  await diff.waitFor({ state: 'visible', timeout: 10000 });
  assert.ok((await diff.innerText()).includes('\n+' + 'x'.repeat(2000) + '<TAIL>'));
  assert.equal(await diff.locator('tail').count(), 0);
  assert.deepEqual(errors, []);
  console.log('Live browser passed: sessions, streaming, cookie recovery, turns.');
} catch (error) {
  console.error('Page errors:', errors);
  console.error('App status:', await page.locator('#server-state').textContent());
  await page.screenshot({ path: '/tmp/zero-web-live-failure.png' });
  throw error;
} finally {
  await browser.close();
}
