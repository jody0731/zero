// Live Playwright browser verification for Wave 4:
// - Attachment-only send, raster preview, and download-only SVG card
// - Soft-cap warning + one-click "Attach anyway" override
// - present_file deliverable card with download link + sandboxed Search Suggestions <iframe>
// - Settings -> General 5-capability dropdowns + Current session live session/set + reload persistence
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { basename } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { launchBrowser } from './browser.mjs';

const entry = JSON.parse(await readFile(process.argv[2], 'utf8'));
const browser = await launchBrowser();
const context = await browser.newContext();
const page = await context.newPage();
const errors = [];
const dialogs = [];
page.on('pageerror', (error) => errors.push(error.message));
page.on('dialog', async (dialog) => {
  dialogs.push(dialog.message());
  await dialog.accept();
});

const CAPABILITIES = [
  'search_service',
  'stt_service',
  'tts_service',
  'image_service',
  'video_service',
];

try {
  await page.goto(entry.url);
  await page.getByRole('button', { name: '+ New session', exact: true }).click();
  await page.locator('#composer-controls .attach-button').waitFor();

  // 1. Settings -> General: all 5 utility capabilities are <select> dropdowns
  await page.locator('#settings-open').click();
  await page.locator('#settings-dialog[open]').waitFor();
  await page.getByRole('button', { name: 'Defaults', exact: true }).click();
  await page.getByText('Services & media', { exact: true }).click();
  for (const cap of CAPABILITIES) {
    const select = page.locator(`#settings-body select[data-setting="${cap}"]`);
    await select.waitFor();
    const rawInputs = await page.locator(`#settings-body input[data-setting="${cap}"]`).count();
    assert.equal(rawInputs, 0, `${cap} must be a select, not raw input`);
  }
  // Wave 5 media capabilities report unavailable cleanly
  await page.waitForFunction(() => {
    const sel = document.querySelector('#settings-body select[data-setting="tts_service"]');
    return sel && Array.from(sel.options).some((o) => o.textContent.includes('unavailable'));
  });
  await page.locator('#settings-body select[data-setting="search_service"]').selectOption('off');
  await page.locator('#settings-close').click();
  await page.waitForFunction(() => !document.querySelector('#settings-dialog').open);

  // The selected scope and expanded group return along with the value.
  await page.locator('#settings-open').click();
  await page.locator('#settings-dialog[open]').waitFor();
  assert.equal(await page.getByRole('button', { name: 'Defaults', exact: true })
    .getAttribute('aria-pressed'), 'true');
  await page.locator('#settings-body details[open] select[data-setting="search_service"]').waitFor();
  assert.equal(
    await page.locator('#settings-body select[data-setting="search_service"]').inputValue(),
    'off',
  );
  await page.locator('#settings-body select[data-setting="search_service"]').selectOption('auto');
  await page.locator('#settings-close').click();
  await page.waitForFunction(() => !document.querySelector('#settings-dialog').open);

  // Seed the saved raster hints written by older versions before admission.
  const svgNames = entry.svg.map((path) => basename(path));
  await page.route(/\/api\/attachments\?/, async (route) => {
    const request = route.request();
    const name = new URL(request.url()).searchParams.get('name');
    if (request.method() !== 'POST' || !svgNames.includes(name)) {
      await route.continue();
      return;
    }
    const response = await route.fetch();
    const payload = await response.json();
    assert.equal(payload.attachment.media_type, 'image/svg+xml');
    const db = new DatabaseSync(entry.database);
    try {
      db.exec('PRAGMA busy_timeout = 2000');
      db.prepare("UPDATE attachments SET media_type = 'image/png' WHERE id = ?")
        .run(payload.attachment.attachment_id);
      db.prepare("UPDATE attachment_blobs SET media_type = 'image/png' WHERE sha256 = ?")
        .run(payload.attachment.sha256);
    } finally {
      db.close();
    }
    payload.attachment.media_type = 'image/png';
    await route.fulfill({ response, json: payload });
  });
  // 2. Send all files through the file picker with the textarea blank.
  await page.locator('.attachment-file-input').setInputFiles([entry.png, ...entry.svg]);
  for (const name of ['sample.png', ...svgNames]) {
    await page.locator('.attachment-chip').getByText(name).waitFor();
  }
  assert.equal(await page.locator('#text').inputValue(), '');
  await page.locator('#send').click();

  await page.locator('.turn-replies').getByText('Got your image.').waitFor();
  const img = page.locator('.entry.you img.attachment-image');
  await img.waitFor();
  await page.waitForFunction(() => {
    const node = document.querySelector('.entry.you img.attachment-image');
    return node && node.complete && node.naturalWidth > 0;
  });
  assert.equal(await page.locator('.attachment-chip').count(), 0);
  for (const name of svgNames) {
    const svg = page.locator('.entry.you .attachment-card').filter({ hasText: name });
    await svg.getByText('image/svg+xml', { exact: false }).waitFor();
    assert.equal(await svg.locator('img, iframe, object').count(), 0);
    const download = svg.getByRole('link', { name: 'Download' });
    assert.equal(await svg.getByRole('link').count(), 1);
    assert.equal(await download.getAttribute('download'), name);
    assert.match(await download.getAttribute('href'), /[?&]download=1/);
  }

  // 3. Soft-cap warning + one-click "Attach anyway" override + deliverable + Search Suggestions
  await page.locator('.attachment-file-input').setInputFiles(entry.over);
  const warn = page.locator('.attachment-warning');
  await warn.waitFor();
  await warn.getByRole('button', { name: 'Attach anyway' }).click();
  await page.locator('.attachment-chip').getByText('oversize.bin').waitFor();
  assert.equal(await page.locator('.attachment-warning').count(), 0);

  await page.locator('#text').fill('Search and present the report');
  await page.locator('#send').click();
  await page.locator('.turn-replies').getByText('Here is your report and search summary.').waitFor();

  // Deliverable card from present_file with direct download link
  const deliverable = page.locator('.entry-attachments[data-tool="present_file"] .attachment-card');
  await deliverable.waitFor();
  assert.ok((await deliverable.textContent()).includes('report.pdf'));
  const dlHref = await deliverable.locator('a.attachment-download[download]').getAttribute('href');
  assert.ok(dlHref && dlHref.includes('/api/attachments/') && dlHref.includes('download=1'));

  // Sandboxed Search Suggestions <iframe> on search_web result
  const iframe = page.locator('iframe.search-suggestions');
  await iframe.waitFor();
  assert.equal(
    await iframe.getAttribute('sandbox'),
    'allow-popups allow-popups-to-escape-sandbox',
  );
  const srcdoc = await iframe.getAttribute('srcdoc');
  assert.ok(srcdoc && srcdoc.includes('Alpha query'));

  // 4. Current session side panel: live per-session 5-capability switching (no popup!)
  const dialogsBefore = dialogs.length;
  await page.locator('#settings-open').click();
  await page.getByRole('button', { name: 'Current session', exact: true }).click();
  await page.getByText('Services & media', { exact: true }).click();
  for (const cap of CAPABILITIES) {
    const select = page.locator(`#settings-body select[data-service-picker="${cap}"]`);
    await select.waitFor();
  }
  await page.locator('#settings-body select[data-service-picker="search_service"]').selectOption('off');
  await page.waitForFunction(() => {
    const el = document.querySelector('#settings-body .save-status');
    return el && el.textContent.includes('Updated');
  });
  await page.locator('#settings-close').click();
  assert.equal(dialogs.length, dialogsBefore, 'capability switch must not open popup dialogs');

  // 5. Reload & resume persistence: timeline media, deliverable, iframe, and session capability
  await page.reload();
  await page.locator('.turn-replies').getByText('Here is your report and search summary.').waitFor();
  await page.locator('.entry.you img.attachment-image').waitFor();
  await page.locator('.entry-attachments[data-tool="present_file"] .attachment-card').waitFor();
  await page.locator('iframe.search-suggestions').waitFor();
  await page.locator('#settings-open').click();
  await page.locator('#settings-body details[open] select[data-service-picker="search_service"]').waitFor();
  assert.equal(
    await page.locator('#settings-body select[data-service-picker="search_service"]').inputValue(),
    'off',
  );

  await page.locator('#settings-close').click();
  // 6. Rewind restores user message's attachments back into composer chips
  await page.waitForFunction(() => document.querySelectorAll('.entry.you .message-action').length >= 2);
  await page.getByRole('button', { name: 'Rewind and edit' }).last().click();
  await page.locator('.confirm-dialog').getByRole('button', { name: 'Rewind and edit' }).click();
  await page.waitForFunction(() => document.querySelector('#text').value === 'Search and present the report');
  await page.locator('.attachment-chip').getByText('oversize.bin').waitFor();

  assert.deepEqual(errors, []);
  console.log('Wave 4 browser attachments, deliverables, suggestions, and 5-capability controls passed.');
} catch (error) {
  console.error('Page errors:', errors);
  console.error('Dialogs:', dialogs);
  console.error('Server state:', await page.locator('#server-state').textContent());
  await page.screenshot({ path: '/tmp/zero-web-attachments-failure.png' });
  throw error;
} finally {
  await browser.close();
}
