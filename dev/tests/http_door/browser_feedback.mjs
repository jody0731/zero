// Browser regressions against the real static app and scripted protocol replies.
import assert from 'node:assert/strict';
import { readdir, readFile, stat } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { launchBrowser } from './browser.mjs';
const browser = await launchBrowser();
const root = process.env.WEB_UI_ROOT
  || fileURLToPath(new URL('../../../apps/web_ui/', import.meta.url));
const componentsRoot = fileURLToPath(new URL('../../../', import.meta.url));
const componentUiDirs = new Map();
for (const parent of [componentsRoot, join(componentsRoot, 'components')]) {
  let entries = [];
  try { entries = await readdir(parent, { withFileTypes: true }); }
  catch { continue; }
  for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
    if (!entry.isDirectory() || entry.name === 'apps' || entry.name === 'dev'
        || entry.name.startsWith('.') || entry.name.startsWith('_')) continue;
    const uiDir = join(parent, entry.name, 'web_ui');
    try {
      if ((await stat(join(uiDir, 'ui.js'))).isFile()) {
        componentUiDirs.set(entry.name, uiDir);
      }
    } catch { /* no web_ui/ui.js */ }
  }
}
const context = await browser.newContext();
const page = await context.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.message));
const requests = [];
let waking;
const row = { id: 'first', title: 'Browser regression', workspace: '/tmp',
  mode: 'workspace', network: 'on', model: 'test/model', state: 'done', jobs: 2,
  updated_at: 1, archived: false, pending: [], ask: null };
const jobs = ['build', 'tests'].map(id => ({ id, command: id, state: 'running',
  state_text: 'Running', exit_code: null, session: row.id }));
const STAMP = '2026-11-22T12:00:00+00:00';
function wireRecord(seq, entryType, fields = {}, opts = {}) {
  const entry = {
    type: entryType,
    id: opts.id || `entry-${seq}`,
    origin: opts.origin || 'system',
    created_at: STAMP,
  };
  if (fields && Object.keys(fields).length) entry.fields = fields;
  if (opts.entries?.length) entry.entries = opts.entries;
  if (opts.links?.length) entry.links = opts.links;
  const record = { seq, time: STAMP, entry };
  for (const hint of ['audience', 'sender_name', 'notice_source', 'call_summaries']) {
    if (opts[hint] !== undefined) record[hint] = opts[hint];
  }
  return record;
}

const records = [
  wireRecord(1, 'chat/user_message', { text: 'Check the project' }, { origin: 'user' }),
  wireRecord(2, 'chat/assistant_reply', {}, {
    origin: 'model',
    entries: [
      { type: 'chat/reasoning', fields: { text: 'First thought' } },
      { type: 'tools/call', id: 'call1',
        fields: { call_id: 'call1', name: 'read_file', arguments: '{}' } },
    ],
  }),
  wireRecord(3, 'tools/result', { call: 'call1', result: 'File contents', ran: true },
    { origin: 'tool', links: [{ relation: 'answers', target_id: 'call1' }] }),
  wireRecord(4, 'sessions/notice', { source: 'job', steer: true, text: 'Build finished' },
    { origin: 'system', notice_source: 'a background job' }),
  wireRecord(5, 'chat/assistant_reply', {}, {
    origin: 'model',
    entries: [
      { type: 'chat/reasoning', fields: { text: 'Second thought' } },
      { type: 'chat/text', fields: { text: 'Checked successfully' } },
    ],
  }),
  wireRecord(6, 'sessions/harness_note', { text: 'Internal context note' },
    { origin: 'system', audience: 'model' }),
  wireRecord(7, 'sessions/switch_note',
    { text: 'Internal mode switch', to: { mode: 'readOnly' } },
    { origin: 'system', audience: 'model' }),
  wireRecord(8, 'sessions/turn_end', { outcome: 'done', seconds: 12 },
    { origin: 'system' }),
];
let delayServers = false;
let directoryRead;
let rejectSend = false;
let delaySend = false;
let stopReturns = [];
let stopResponse = null;
let composerSend = null;
let reloadSend = null;
let creationReload = null;
const deliveries = new Map();
let rejectRewind = false;
let family = [];
let rejectSetting = false;
const directory = ['test/model', 'test/other'];
let paginated = false;
let historyRace;
let overlappingReads = 0;
const settings = [
  { name: 'queue_messages', label: 'Queue messages during a turn', group: 'Default',
    kind: 'boolean', default: false, shown: true, value: false },
  { name: 'model', label: 'Model', group: 'Default', kind: 'model',
    shown: true, value: 'test/model' },
  { name: 'thinking_effort', label: 'Thinking effort', group: 'Default',
    kind: 'effort', default: 'default', shown: true, value: 'high' },
  { name: 'context_tokens', label: 'Context tokens', group: 'Limits', kind: 'int',
    shown: true, value: 1000 },
  { name: 'server_idle_minutes', label: 'Idle minutes', group: 'Server',
    kind: 'number', shown: true, value: 5 },
];
await page.addInitScript(() => {
  window.streams = [];
  window.copied = [];
  Object.defineProperty(navigator, 'clipboard', { value: {
    writeText: async text => { window.copied.push(text); },
  } });
  window.EventSource = class extends EventTarget {
    static CLOSED = 2;
    readyState = 1;
    constructor() { super(); window.streams.push(this); }
    close() { this.readyState = 2; }
  };
});
await page.route('http://127.0.0.1:49199/**', async route => {
  const request = route.request();
  const url = new URL(request.url());
  if (url.pathname === '/api/request') {
    const payload = request.postDataJSON();
    requests.push(payload);
    let reply = { ok: true };
    switch (payload.message) {
      case 'server/hello':
        if (waking) await waking;
        reply = { ...reply, version: 'test',
        modes: [{ name: 'workspace', about: 'Workspace' }],
        commands: { '/quit': 'Leave', '/rename': 'Rename', '/jobs': 'Jobs',
          '/settings': 'Settings',
          ...Object.fromEntries(Array.from({length: 30}, (_, i) =>
            [`/command${i}`, `Command ${i}`])) }
      }; break;
      case 'model/features':
        reply.features = {};
        reply.thinking_effort = {
          status: 'verified_values', values: ['medium', 'high'],
          thinking_toggle: true, tools: payload.tools, source: 'catalog',
          exhaustive: true, evidence: {},
        };
        break;
      case 'setting/list': reply.settings = settings; break;
      case 'setting/set':
        if (rejectSetting) reply = { ok: false, error: 'Try another value' };
        else settings.find(row => row.name === payload.name).value = payload.value;
        break;
      case 'model/list':
        if (directoryRead) {
          directoryRead.arrived.resolve();
          await directoryRead.release.promise;
        }
        reply.servers = [{
        server: 'test', models: directory }]; break;
      case 'workspace/list': reply = { ...reply,
        drives: ['C:\\', 'D:\\'],
        path: payload.path || '/tmp', parent: '/', next_after: null,
        breadcrumbs: payload.path?.endsWith(':\\') ? [{ name: payload.path, path: payload.path }]
          : [{ name: '/', path: '/' }, { name: 'tmp', path: '/tmp' },
          ...(payload.path === '/tmp/project' ? [{ name: 'project', path: payload.path }] : [])],
        folders: payload.path === '/tmp/project' ? []
          : [{ name: 'project', path: '/tmp/project' }] }; break;
      case 'model/server/list': reply.servers = [{ name: 'test',
        models: { model: 1000 } }]; break;
      case 'session/list':
        reply.sessions = [row, ...family];
        if (creationReload?.holdList) {
          reply.sessions = reply.sessions.filter(item => item.id !== 'recovered-session');
          creationReload.listArrived.resolve();
          await creationReload.releaseList.promise;
        }
        break;
      case 'session/user_messages':
        reply.messages = [{ seq: 1, text: 'Check the project' }]; break;
      case 'session/rewind':
        reply = rejectRewind ? { ok: false, error: 'A job is running' }
          : { ok: true, text: 'Check the project' }; break;
      case 'session/stop':
        if (stopResponse) await stopResponse.promise;
        reply.withdrawn = stopReturns;
        break;
      case 'session/deliveries':
        reply.deliveries = Object.fromEntries(
          payload.ids.map(id => [id, deliveries.get(id) || 'queued']));
        break;
      case 'session/submit':
      case 'session/send':
      case 'session/submit_with_attachments':
      case 'session/send_with_attachments':
        if (payload.text === 'Reload A') {
          deliveries.set(payload.id, 'delivered');
          reloadSend.arrived.resolve(payload.id);
          await reloadSend.release.promise;
          return route.abort().catch(() => {});
        }
        if (payload.text === 'Composer A') {
          composerSend.arrived.resolve();
          await composerSend.release.promise;
          reply.session = 'composer-session';
        }
        if (payload.text === 'Recover A') {
          if (!creationReload.original) {
            creationReload.original = payload;
            creationReload.arrived.resolve();
            await creationReload.releaseOriginal.promise;
            return route.abort().catch(() => {});
          }
          creationReload.replayed.resolve(payload);
          await creationReload.releaseReplay.promise;
          reply = { ok: true, admitted: false, session: 'recovered-session', handled_as: 'started' };
        }
        if (!payload.reply_to && payload.when_busy === 'queue') {
          reply.handled_as = 'queued';
        }
        if (delaySend) await new Promise(resolve => setTimeout(resolve, 300));
        if (rejectSend) reply = { ok: false, error: 'Send rejected' };
        break;
      case 'session/read':
        if (historyRace && payload.before) {
          const manual = payload.limit !== null;
          if (manual) {
            historyRace.manual.resolve();
            await historyRace.search.promise;
          } else if (payload.before === 4) {
            historyRace.search.resolve();
            await historyRace.release.promise;
          }
          const start = manual ? 2 : 0;
          reply = { ...reply, records: records.slice(start, payload.before - 1), earlier_count: start };
          break;
        }
        reply = { ...reply,
        records: ['composer-session', 'recovered-session'].includes(payload.session) ? []
          : paginated ? (payload.before ? records.slice(0, 3)
          : records.slice(3)) : records,
        earlier_count: paginated && !payload.before ? 3 : 0,
        runs_with: { thinking_effort: 'high' },
        context: { tokens: 100, line: 1000, cached_share: 0.75 } }; break;
      case 'job/list': reply.jobs = jobs; break;
      case 'job/read': reply = { ...reply,
        job: jobs.find(job => job.id === payload.job), output: 'Job output' }; break;
      case 'job/stop': {
        const job = jobs.find(job => job.id === payload.job);
        job.state = 'stopped'; job.stopped_by = 'user'; job.exit_code = -15;
        reply.stopped = true; break;
      }
      case 'session/rename': row.title = payload.title; break;
      case 'session/set':
        reply.set = Object.fromEntries(Object.entries(payload).filter(([key]) =>
          ['model', 'mode', 'thinking_effort', 'workspace'].includes(key)));
        Object.assign(row, reply.set);
        reply.next_turn = true; break;
    }
    if (payload.message === 'session/read' && overlappingReads) {
      overlappingReads -= 1;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    if (delayServers && payload.message === 'model/server/list') {
      await new Promise(resolve => setTimeout(resolve, 150));
    }
    return route.fulfill({ json: reply });
  }
  if (url.pathname === '/api/attachments') {
    const name = url.searchParams.get('name');
    return route.fulfill({ json: {
      ok: true, attachment: { attachment_id: name, name, size_bytes: 3 },
    } });
  }
  if (url.pathname === '/ui/components.json') {
    const manifest = [];
    for (const [name, uiDir] of componentUiDirs) {
      let hasStyle = false;
      try { hasStyle = (await stat(join(uiDir, 'style.css'))).isFile(); }
      catch { hasStyle = false; }
      manifest.push({
        name,
        module: `/ui/components/${name}/ui.js`,
        style: hasStyle ? `/ui/components/${name}/style.css` : null,
      });
    }
    return route.fulfill({ json: manifest });
  }
  if (url.pathname.startsWith('/ui/components/')) {
    const tail = url.pathname.slice('/ui/components/'.length);
    const slash = tail.indexOf('/');
    const name = slash >= 0 ? tail.slice(0, slash) : '';
    const rel = slash >= 0 ? tail.slice(slash + 1) : '';
    const uiDir = componentUiDirs.get(name);
    if (!uiDir || !rel) return route.fulfill({ status: 404, body: 'not found' });
    const types = { js: 'text/javascript', css: 'text/css', svg: 'image/svg+xml' };
    return route.fulfill({
      body: await readFile(join(uiDir, rel)),
      contentType: types[rel.split('.').at(-1)] || 'application/octet-stream',
    });
  }
  const name = url.pathname === '/' ? 'index.html' : url.pathname.slice(4);
  const types = { html: 'text/html', js: 'text/javascript',
    css: 'text/css', svg: 'image/svg+xml' };
  return route.fulfill({ body: await readFile(root + name),
    contentType: types[name.split('.').at(-1)] });
});
try {
  await page.goto('http://127.0.0.1:49199/#session=first');
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  const legacy = page.locator('.turn-replies');
  assert.equal(await legacy.getByRole('button').count(), 0);
  const structured = { answer: 'Read the file.', why: 'It was available.',
    next: { user: 'Pick a row.', zero: 'I will check it.' } };
  const copyText = [structured.answer, structured.why, structured.next.user,
    structured.next.zero].join('\n\n');
  const emit = event => page.evaluate(data => {
    window.streams.at(-1).dispatchEvent(new MessageEvent('session', {
      data: JSON.stringify(data),
    }));
  }, event);
  const currentTurn = page.locator('.turn').last();
  const progress = currentTurn.locator('.turn-progress');
  const summary = progress.locator('.activity-title');
  const activity = currentTurn.locator('.process');
  const anchored = () => progress.evaluate(button =>
    button.parentElement.classList.contains('who')
      && button.parentElement.nextElementSibling.classList.contains('process'));
  const logo = () => progress.evaluate(box => {
    const dot = box.querySelector('.dot-ring circle');
    return dot ? getComputedStyle(dot).animationName : "none";
  });
  let seq = 8;
  const recordEvent = (entryType, fields = {}, opts = {}) =>
    emit({ record: wireRecord(++seq, entryType, fields, opts) });
  // (a) Verify native ES module entrypoint loaded cleanly.
  assert.equal(await page.locator('script[type="module"][src="/ui/app.js"]').count(), 1);
  const signal = name => page.evaluate(event => {
    window.streams.at(-1).dispatchEvent(new Event(event));
  }, name);
  const initialHello = requests.filter(item => item.message === 'server/hello').length;
  await signal('asleep');
  assert.equal(await page.locator('#server-state').isVisible(), false);
  assert.equal(requests.filter(item => item.message === 'server/hello').length, initialHello);
  // An already focused window gets no focus event when the user opens a panel.
  const hello = () => page.waitForResponse(response => response.url().endsWith('/api/request')
    && response.request().postDataJSON()?.message === 'server/hello');
  // A foreground tab can be asleep without any change in visibility.
  const beforeWake = await page.evaluate(() => window.streams.length);
  let resume;
  waking = new Promise(resolve => { resume = resolve; });
  const composer = page.locator("#text");
  await composer.focus();
  const typedWake = hello();
  await page.keyboard.type("still typing");
  await page.locator('#server-state[data-waking]').waitFor();
  assert.equal(await composer.inputValue(), "still typing");
  assert.equal(requests.filter(item => item.message === 'server/hello').length, initialHello + 1);
  resume();
  waking = null;
  await typedWake;
  await signal('awake');
  assert.equal(await page.evaluate(() => window.streams.length), beforeWake);
  await composer.fill("");
  await signal('asleep');
  const panelWake = hello();
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await panelWake;
  await signal('awake');
  await signal('asleep');
  const focusWake = hello();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await focusWake;
  await signal('awake');
  assert.equal(await page.locator('#server-state').isVisible(), false);
  await recordEvent('chat/user_message', { text: 'Compare the totals' }, { origin: 'user' });
  const connectionLost = {
    operation: 'generate_reply', server: 'google', server_title: 'Google Gemini',
    observation: 'Connection error.', next_action: 'retry',
  };
  await recordEvent('sessions/retry', { step: 1, retry: 1, delay: 1, model_failure: connectionLost });
  const retryNotice = page.locator('.turn-replies .model-retry');
  assert.equal(await retryNotice.innerText(), 'Retrying Google Gemini…');
  assert.equal(await summary.textContent({ timeout: 2500 }), 'Activity');
  assert.ok(await anchored());
  assert.equal(await progress.getAttribute("aria-expanded"), "false");
  assert.ok(await activity.isHidden());
  assert.equal(await logo(), 'dot-chase');
  await emit({ draft: { step: 1, text: '', reasoning: 11, reasoning_text: '**Check 📎**', calls: [] } });
  assert.equal(await summary.textContent(), 'Activity');
  await summary.click();
  const visibleReasoning = activity.locator('.reasoning');
  assert.equal(await visibleReasoning.innerText(), 'Check 📎');
  assert.equal(await visibleReasoning.locator("strong").innerText(), 'Check 📎');
  const update = { step: 1, offset: 0, delta: '', reasoning: 17, reasoning_delta: ' `now`', calls: [] };
  await emit({ draft_delta: update });
  await emit({ draft_delta: update });
  assert.equal(await visibleReasoning.innerText(), 'Check 📎 now');
  assert.equal(await visibleReasoning.locator("code").innerText(), 'now');
  await emit({ draft_delta: { step: 1, offset: 0, delta: 'I found both reports.',
    reasoning: 17, calls: ['run_command'] } });
  await recordEvent('chat/assistant_reply', { step: 1, retries: 1 }, {
    origin: 'model',
    entries: [
      { type: 'chat/reasoning', fields: { text: '**Check 📎** `now`' } },
      { type: 'chat/text', fields: { text: 'I found both reports.' } },
      { type: 'tools/call', id: 'one',
        fields: { call_id: 'one', name: 'run_command', arguments: 'raw-command' } },
    ],
    call_summaries: { one: 'raw-command' },
  });
  await recordEvent('sessions/ask', { call: 'one', kind: 'permission', command: 'raw-command' },
    { links: [{ relation: 'asks_about', target_id: 'one' }] });
  assert.ok(await progress.isVisible());
  assert.deepEqual(await visibleReasoning.allInnerTexts(), ['Check 📎 now']);
  assert.equal(await visibleReasoning.locator("strong").innerText(), 'Check 📎');
  assert.equal(await visibleReasoning.locator("code").innerText(), 'now');
  assert.equal(await activity.locator('details.reasoning').count(), 0);
  assert.equal(await retryNotice.count(), 0);
  const recovered = activity.locator('.model-retry');
  assert.equal(await recovered.innerText(), 'Recovered · Google Gemini · 1 retry');
  await recovered.locator('summary').click();
  assert.match(await recovered.innerText(), /Connection error\./);
  await recovered.locator('summary').click();
  assert.equal(await summary.textContent(), 'Waiting for you');
  assert.equal(await logo(), 'none');
  const resting = await progress.locator("svg.dot-ring").evaluate(node =>
    new Set(Array.from(node.children, dot => getComputedStyle(dot).fill)).size);
  assert.equal(resting, 16);
  await recordEvent('sessions/answer', {
    yes: true, choice: 'yes', text: 'Approve this change',
    question_text: 'Update the note?',
    interaction: { sender: 'web', action: 'approve', target: { session: 's', ask: 'ask-one' } },
  }, { origin: 'user', sender_name: 'You' });
  const receipt = page.locator('.process .receipt').filter({ hasText: 'approved · ask-one' });
  assert.equal(await page.locator('.entry.you').filter({ hasText: 'Approve this change' }).count(), 0);
  assert.ok(await receipt.getByText('Update the note?', { exact: true }).isVisible());
  const choice = receipt.getByText('Approve this change', { exact: true });
  assert.ok(await choice.isVisible());
  assert.equal(await summary.textContent(), 'Activity');
  assert.equal(await logo(), 'dot-chase');
  await recordEvent('tools/result', {
    call: 'one', result: 'raw-output', ran: true, fields: { job_id: 'build' },
  }, { origin: 'tool', links: [{ relation: 'answers', target_id: 'one' }] });
  const work = activity.locator('details.call');
  const command = work.getByText('raw-command', { exact: true });
  assert.equal(await command.isVisible(), false);
  await work.locator('summary').click();
  for (const value of ['run_command', 'raw-command', 'raw-output', 'Finished']) {
    assert.ok(await work.getByText(value, { exact: true }).isVisible());
  }
  await activity.getByRole('button', { name: 'Show job' }).click();
  assert.ok(await page.locator('#details [data-job="build"]').evaluate(job => job.open));
  await recordEvent('sessions/turn_end', { outcome: 'answered', seconds: 10 });
  assert.ok(await anchored());
  assert.equal(await logo(), 'none');
  assert.equal(await summary.textContent(), 'Activity');
  assert.equal(await progress.locator(".activity-metrics").textContent(), "1 call · 10 s");
  assert.equal(await progress.getAttribute("aria-expanded"), "true");
  assert.ok(await activity.isVisible());
  assert.ok(await command.isVisible());
  for (const outcome of ['interrupted', 'failed']) {
    await recordEvent('chat/user_message', { text: 'Inspect another report' }, { origin: 'user' });
    await recordEvent('sessions/turn_end', { outcome });
    assert.equal(await logo(), 'none');
    assert.equal(await summary.textContent(), outcome);
  }
  // Folded reasoning and tool traffic leave both a reader and a following
  // viewer exactly where they were. An answer never swaps places with activity.
  await recordEvent('chat/user_message', { text: 'Read both sources' }, { origin: 'user' });
  await recordEvent('chat/assistant_reply', {}, { origin: 'model', entries: [
    { type: 'chat/text', fields: { text: 'First part of a long answer.\n\n' + 'A line.\n\n'.repeat(40) } },
  ] });
  const position = () => currentTurn.evaluate(turn => {
    const timeline = document.querySelector('#timeline');
    return [timeline.scrollTop, timeline.scrollHeight, document.querySelector('#follow').hidden,
      ...['.turn-progress', '.public-reply'].map(sel => turn.querySelector(sel).getBoundingClientRect().top)];
  });
  const traffic = async id => {
    const before = await position();
    assert.equal(before[2], true);
    for (let index = 0; index < 12; index++) {
      await emit({ draft: { step: 2, text: '', reasoning: index, calls: index < 6 ? [] : ['read_file'] } });
      assert.deepEqual(await position(), before);
    }
    await recordEvent('chat/assistant_reply', {}, { origin: 'model', entries: [
      { type: 'chat/reasoning', fields: { text: 'Checking the sources.\n'.repeat(300) } },
      { type: 'tools/call', id, fields: { call_id: id, name: 'read_file', arguments: '{}' } },
    ] });
    assert.deepEqual(await position(), before);
    await recordEvent('tools/result', { call: id, ran: true, result: 'Result\n'.repeat(300) },
      { origin: 'tool', links: [{ relation: 'answers', target_id: id }] });
    assert.deepEqual(await position(), before);
  };
  const newest = page.locator('#follow');
  if (await newest.isVisible()) await newest.click();
  await traffic('source1');
  await page.locator('#timeline').evaluate(box => { box.scrollTop -= 34; });
  await traffic('source2');
  const beforeEnd = await position();
  await recordEvent('sessions/turn_end', { outcome: 'answered', seconds: 12 });
  assert.deepEqual(await position(), beforeEnd);
  assert.equal(await progress.locator('.activity-metrics').innerText(), '2 calls · 12 s');
  await page.locator('#timeline').evaluate(box => { box.scrollTop = box.scrollHeight; });
  // (b) Block-memoized streaming Markdown + draft adoption preserves selection
  // across 10 Hz draft chunks AND the final chat/assistant_reply transition,
  // and (c) plain "answered" turn with zero work renders 0 visible progress folds.
  await recordEvent('chat/user_message', { text: 'Stream a two-paragraph reply' },
    { origin: 'user' });
  const stop = page.locator('#stop');
  assert.ok(await stop.isVisible());
  stopResponse = Promise.withResolvers();
  await stop.click();
  assert.ok(await stop.isDisabled());
  await stop.evaluate(button => button.click());
  stopResponse.resolve();
  await page.waitForFunction(() => !document.querySelector('#stop').disabled);
  assert.equal(requests.filter(item => item.message === 'session/stop').length, 1);
  stopResponse = null;
  await emit({ draft: { step: 1, text: 'First stable paragraph.\n\nSecond draft', calls: [] } });
  const selectedOk = await page.evaluate(() => {
    const p = document.querySelector('#draft .reply p');
    window.__pinnedFirstP = p;
    const range = document.createRange();
    range.setStart(p.firstChild, 0);
    range.setEnd(p.firstChild, 12);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    return sel.toString();
  });
  assert.equal(selectedOk, 'First stable');
  await emit({ draft_delta: { step: 1, offset: 'First stable paragraph.\n\nSecond draft'.length,
    delta: ' keeps streaming…', reasoning: 0, calls: [] } });
  const afterDraft = await page.evaluate(() => ({
    sameNode: document.querySelector('#draft .reply p') === window.__pinnedFirstP,
    selected: window.getSelection().toString(),
  }));
  assert.equal(afterDraft.sameNode, true);
  assert.equal(afterDraft.selected, 'First stable');
  await recordEvent('chat/assistant_reply', { step: 1 }, {
    origin: 'model',
    entries: [{ type: 'chat/text', fields: {
      text: 'First stable paragraph.\n\nSecond paragraph finished.',
    } }],
  });
  const afterFinal = await page.evaluate(() => {
    const lastTurn = [...document.querySelectorAll('.turn')].at(-1);
    const p = lastTurn.querySelector('.public-reply .reply p');
    return {
      draftLeft: Boolean(document.getElementById('draft')),
      sameNode: p === window.__pinnedFirstP,
      selected: window.getSelection().toString(),
    };
  });
  assert.equal(afterFinal.draftLeft, false);
  assert.equal(afterFinal.sameNode, true);
  assert.equal(afterFinal.selected, 'First stable');
  await recordEvent('sessions/turn_end', { outcome: 'answered', seconds: 1 });
  assert.ok(await stop.isHidden());
  const plainTurn = page.locator('.turn').last();
  assert.equal(await plainTurn.locator('.turn-progress').count(), 0);
  assert.equal(await plainTurn.locator('.process').count(), 0);
  assert.ok((await plainTurn.locator('.turn-replies').innerText()).includes('Second paragraph finished.'));
  // Literal, case-insensitive matches span inline Markdown, stay in the
  // transcript, and follow new text without replacing any selected nodes.
  await recordEvent('chat/user_message', { text: 'Find the [plan]?' }, { origin: 'user' });
  await emit({ draft: { step: 1, text: 'The **trail** [plan]? is here.', calls: [] } });
  const find = page.locator('#find-text');
  const count = page.locator('#find-count');
  const highlighted = () => page.evaluate(() => [...CSS.highlights.get('current-match')][0].toString());
  await page.locator('#text').focus();
  await page.keyboard.press('Control+f');
  await find.fill('trail [PLAN]?');
  assert.equal(await count.innerText(), '1 of 1');
  assert.equal(await highlighted(), 'trail [plan]?');
  await find.fill('[plan]?');
  assert.equal(await count.innerText(), '1 of 2');
  assert.ok(await count.evaluate(node => node.scrollWidth <= node.clientWidth));
  await find.press('Shift+Enter');
  assert.equal(await count.innerText(), '2 of 2');
  await find.press('Enter');
  assert.equal(await count.innerText(), '1 of 2');
  await emit({ draft: { step: 1, text: 'The **trail** [plan]? is here.\n\nOne more [plan]?', calls: [] } });
  await page.getByText('1 of 3', { exact: true }).waitFor();
  await page.locator('#find-next').click();
  assert.equal(await count.innerText(), '2 of 3');
  await page.locator('#find-previous').click();
  assert.equal(await count.innerText(), '1 of 3');
  await find.fill('Browser regression');
  assert.equal(await count.innerText(), 'No matches');
  await find.fill('Internal context note');
  assert.equal(await count.innerText(), 'No matches');
  await find.press('Escape');
  assert.ok(await find.isHidden());
  assert.ok(await page.locator('#text').evaluate(node => node === document.activeElement));
  await recordEvent('sessions/turn_end', { outcome: 'answered', seconds: 1 });
  // An MCP caller can commission, approve (native permission records omit kind),
  // answer a question, steer and follow up, all with the same user-role envelope.
  const caller = { actor: { kind: 'caller', id: 'client', label: 'MCP' }, source: 'mcp' };
  const userRole = { origin: 'user' };
  await recordEvent('chat/user_message', { ...caller, text: 'Caller request' }, userRole);
  await recordEvent('sessions/ask', { tool: 'run_command', ask: 'ask-two', call: 'two' });
  await recordEvent('sessions/answer', { ...caller, ask: 'ask-two', call: 'two', yes: true,
    text: 'Caller approval', choice: 'yes' }, userRole);
  await recordEvent('sessions/answer', { ...caller, kind: 'question', text: 'Caller answer' }, userRole);
  await recordEvent('chat/user_message', { ...caller, text: 'Caller steer', steer: true }, userRole);
  await recordEvent('sessions/harness_note', { text: 'Private mechanics' });
  await recordEvent('sessions/switch_note', { to: { mode: 'workspace' } });
  await recordEvent('sessions/turn_end', { outcome: 'answered', seconds: 1 });
  await recordEvent('chat/user_message', { ...caller, text: 'Caller follow-up' }, userRole);
  await recordEvent('chat/user_message', { actor: { kind: 'agent', label: 'Peer' },
    text: 'Agent queue', interaction: { action: 'queue' } }, userRole);
  for (const text of ['Caller request', 'Caller answer', 'Caller steer', 'Caller follow-up', 'Agent queue']) {
    assert.ok(await page.locator('.external-speaker').getByText(text, { exact: true }).isVisible(), text);
  }
  const audit = page.locator('.process').filter({ hasText: 'Caller approval' });
  assert.equal(await audit.locator('.receipt [data-speaker-kind="caller"]').count(), 1);
  for (const text of ['Caller approval', 'Private mechanics', 'mode workspace']) {
    assert.equal(await audit.getByText(text).count(), 1);
    assert.equal(await page.getByText(text).isVisible(), false);
  }
  assert.equal(await page.locator('.entry.you').filter({ hasText: /Caller|Agent queue/ }).count(), 0);
  await recordEvent('sessions/turn_end', { outcome: 'failed', error: 'Checkout missing', seconds: 1 });
  await emit({ settled: { state: 'failed' } });
  assert.match(await currentTurn.locator('.turn-progress.failed').innerText(), /failed/);
  assert.equal(await currentTurn.locator('.error').innerText(), 'Checkout missing');
  await page.reload();
  await page.getByText('Checked successfully').waitFor();
  await emit({ record: wireRecord(9, 'chat/user_message', { text: 'Read my file.' }, { origin: 'user' }) });
  await emit({ draft: { text: copyText, reply: structured, step: 1, calls: [] } });
  const draft = page.locator('#draft');
  const why = draft.getByRole('button', { name: 'Why', exact: true });
  await draft.getByText(structured.why).click();
  assert.equal(await why.getAttribute('aria-expanded'), 'true');
  await why.focus();
  await why.press('Enter');
  assert.equal(await draft.getByText(structured.why).isVisible(), false);
  await emit({ draft: { text: copyText, reply: structured, step: 1, calls: [] } });
  assert.equal(await why.evaluate(button => button === document.activeElement), true);
  const record = wireRecord(10, 'chat/assistant_reply', { step: 1, reply: structured }, {
    origin: 'model',
    entries: [{ type: 'chat/text', fields: { text: copyText } }],
  });
  await emit({ record });
  const saved = page.locator('.turn').last();
  const whyLabel = saved.getByRole('button', { name: 'Why', exact: true });
  assert.equal(await whyLabel.getAttribute('aria-expanded'), 'false');
  assert.ok((await saved.innerText()).includes('Pick a row.'));
  await saved.getByRole('button', { name: 'Next', exact: true }).click();
  assert.equal(await saved.getByText('Pick a row.').isVisible(), false);
  await whyLabel.click();
  assert.equal(await saved.getByText(structured.why).isVisible(), true);
  await saved.getByRole('button', { name: 'Copy response' }).click();
  assert.equal(await page.evaluate(() => window.copied.pop()), copyText);
  await emit({ record: wireRecord(11, 'chat/assistant_reply', {
    step: 2,
    reply: { answer: 'Just the reason.', why: ' ', next: { user: '', zero: '  ' } },
  }, {
    origin: 'model',
    entries: [{ type: 'chat/text', fields: { text: 'Just the reason.' } }],
  }) });
  const alone = saved.locator('.public-reply').last();
  assert.equal(await alone.innerText(), 'Just the reason.');
  assert.equal(await alone.locator('button').count(), 0);
  await page.reload();
  await page.getByText('Checked successfully').waitFor();
  assert.equal(await page.locator('.turn').count(), 1);
  assert.equal(await page.locator('.turn > .who').count(), 1);
  assert.ok(await activity.isHidden());
  assert.equal(await progress.getAttribute("aria-expanded"), "false");
  assert.equal(await page.getByText('Internal context note').count(), 0);
  assert.equal(await page.getByText('Internal mode switch').count(), 0);
  assert.match(await page.locator('#usage').innerText(), /Cache 75%/);
  await progress.click();
  assert.equal(await page.locator('.process .reasoning').count(), 2);
  assert.match(await page.locator('.process .notice').innerText(), /background job/i);
  assert.doesNotMatch(await page.locator('.process .notice').innerText(), /steer/);
  await page.locator('#text').fill(Array(20).fill('a line').join('\n'));
  const dimensions = await page.locator('#text').evaluate(input => ({
    height: input.clientHeight, scroll: input.scrollHeight,
    resize: getComputedStyle(input).resize,
    line: parseFloat(getComputedStyle(input).lineHeight),
  }));
  assert.equal(dimensions.resize, 'none');
  assert.ok(dimensions.scroll > dimensions.height);
  assert.ok(dimensions.height < dimensions.line * 12);
  await page.getByRole('tab', { name: 'Tasks' }).click();
  const stopsBeforeJobStop = requests.filter(p => p.message === 'session/stop').length;
  await page.locator('#details').getByRole('button', { name: 'Stop all',
    exact: true }).waitFor();
  await page.locator('#details .job').first().getByRole('button', {
    name: 'Stop', exact: true }).click();
  await page.waitForFunction(() => document.querySelector('#details')
    .textContent.includes('Stopped by you'));
  assert.equal(requests.filter(p => p.message === 'job/stop').length, 1);
  assert.equal(requests.filter(p => p.message === 'session/stop').length, stopsBeforeJobStop);
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'Defaults' }).click();
  await page.locator('#settings-body').getByLabel('Thinking effort')
    .locator('option[value="medium"]').waitFor({ state: 'attached' });
  const featureReads = requests.filter(p => p.message === 'model/features');
  assert.ok(featureReads.length);
  assert.ok(featureReads.every(p => p.test !== true && p.cached_only !== true));
  await page.locator('#settings-close').click();
  await page.locator('#text').fill('/ren');
  await page.locator('#text').press('Enter');
  assert.equal(await page.locator('#text').inputValue(), '/rename ');
  await page.locator('#text').fill('/rename Renamed');
  await page.locator('#text').press('Enter');
  await page.waitForFunction(() => !document.querySelector('#text').value);
  assert.ok(requests.some(p => p.message === 'session/rename'
    && p.title === 'Renamed'));
  // Appearance is local, persistent, and independent of system preference.
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'General', exact: true }).click();
  const theme = page.getByLabel('Theme', { exact: true });
  await theme.click();
  const popup = page.getByRole('listbox', { name: 'Theme' });
  await popup.waitFor();
  await page.keyboard.press('End');
  await page.keyboard.press('Escape');
  await popup.waitFor({ state: 'detached' });
  assert.equal(await theme.inputValue(), 'system');
  assert.equal(await page.locator('#settings-dialog').isVisible(), true);
  await theme.press('Space');
  await page.keyboard.press('End');
  await page.keyboard.press('Enter');
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
  await page.locator('#settings-close').click();
  await page.reload();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'General', exact: true }).click();
  await page.getByLabel('Theme', { exact: true }).selectOption('light');
  await page.emulateMedia({ colorScheme: 'dark' });
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
  await page.getByLabel('Theme', { exact: true }).selectOption('system');
  await page.waitForFunction(() => document.documentElement.dataset.theme === 'dark');
  await page.emulateMedia({ colorScheme: 'light' });
  await page.locator('#settings-close').click();
  // Metadata and actions sit below your bubble, with an accessible author.
  const layout = await page.locator('.entry.you').evaluate(node => {
    const box = node.querySelector('.bubble').getBoundingClientRect();
    return node.getAttribute('aria-label') === 'You' && !node.querySelector('.speaker-tag')
      && node.querySelector('.who').getBoundingClientRect().top >= box.bottom
      && node.querySelector('.message-action').getBoundingClientRect().top
        >= box.bottom;
  });
  assert.ok(layout);
  await page.getByRole('button', { name: 'Collapse side panel' }).click();
  assert.equal(await page.locator('#details').isVisible(), false);
  await page.getByRole('button', { name: 'Expand side panel' }).click();
  assert.equal(await page.locator('#details').isVisible(), true);
  const anchor = await page.locator('.session-actions > button').boundingBox();
  const heightBefore = await page.locator('.row').evaluate(node =>
    node.getBoundingClientRect().height);
  await page.locator('.session-actions > button').click();
  assert.equal(await page.locator('.row').evaluate(node =>
    node.getBoundingClientRect().height), heightBefore);
  assert.deepEqual(await page.locator('.session-actions > button').boundingBox(), anchor);
  await page.locator('.session-menu').getByRole('button', {
    name: 'Rename', exact: true }).press('Escape');
  await page.locator(".session-actions > button[aria-expanded=false]").waitFor();
  // Rename must leave editing on both acceptance and cancellation.
  await page.locator('.session-actions > button').click();
  await page.locator('.session-actions').getByRole('button', {
    name: 'Rename', exact: true }).click();
  await page.getByLabel('Session name').fill('Edited title');
  await page.getByLabel('Session name').press('Enter');
  await page.waitForFunction(() => !document.querySelector('.rename'), null,
    { timeout: 2000 });
  assert.equal(await page.locator('.row .title').innerText(), 'Edited title');
  await page.locator('.session-actions > button').click();
  await page.locator('.session-actions').getByRole('button', {
    name: 'Rename', exact: true }).click();
  await page.getByLabel('Session name').fill('Discard this');
  await page.getByLabel('Session name').press('Escape');
  assert.equal(await page.locator('.rename').count(), 0);
  assert.equal(await page.locator('.row .title').innerText(), 'Edited title');
  // Two opens of the same session must not clear one another's records.
  overlappingReads = 2;
  await page.evaluate(() => {
    document.querySelector('[data-session="first"]').click();
    document.querySelector('[data-session="first"]').click();
  });
  await page.waitForTimeout(300);
  assert.equal(await page.locator('.turn').count(), 1);
  assert.equal(await page.getByText('Checked successfully').count(), 1);
  // Prepending history must neither skip records nor split the same turn.
  paginated = true;
  await page.reload();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.equal(await progress.getAttribute("aria-expanded"), "true");
  await progress.click();
  assert.ok(await activity.isHidden());
  await progress.click();
  await page.locator('.earlier').click();
  await page.getByText('Check the project', { exact: true }).waitFor();
  assert.equal(await page.locator('.turn').count(), 1);
  assert.equal(await page.locator('.process .reasoning').count(), 2);
  assert.ok(await activity.isVisible());
  assert.equal(await progress.getAttribute("aria-expanded"), "true");
  // Search can reach the preceding page and reveal just that folded hit.
  await progress.click();
  await page.reload();
  await page.locator('.earlier').waitFor();
  await page.keyboard.press("Meta+f");
  await find.fill('File contents');
  await page.getByText('1 of 1', { exact: true }).waitFor();
  assert.ok(requests.some(call => call.message === 'session/read'
    && call.session === 'first' && call.limit === null && call.before === 4));
  assert.equal(await highlighted(), 'File contents');
  assert.ok(await activity.isVisible());
  assert.ok(await activity.locator('details.call').evaluate(box => box.open));
  assert.equal(await activity.locator('details.reasoning').count(), 0);
  assert.equal(await activity.locator('.reasoning:visible').count(), 2);
  await find.fill('thought');
  assert.equal(await count.innerText(), '1 of 2');
  assert.equal(await activity.locator('details.call[open]').count(), 0);
  assert.equal(await highlighted(), 'thought');
  assert.equal(await activity.locator('.reasoning:visible').count(), 2);
  await page.locator('#find-close').click();
  assert.ok(await activity.isHidden());
  assert.equal(await activity.locator('details[open]').count(), 0);
  assert.equal(await page.evaluate(() => CSS.highlights.size), 0);
  // Earlier returns first, with just one of the three missing records.
  historyRace = { manual: Promise.withResolvers(), search: Promise.withResolvers(),
    release: Promise.withResolvers() };
  await page.reload();
  await page.locator('.earlier').click();
  await historyRace.manual.promise;
  await page.keyboard.press('Control+f');
  await find.fill('Check the project');
  await historyRace.search.promise;
  await page.locator('.earlier').filter({ hasText: 'Earlier · 2' }).waitFor();
  historyRace.release.resolve();
  await page.getByText('1 of 1', { exact: true }).waitFor();
  assert.equal(await highlighted(), 'Check the project');
  assert.equal(await page.locator('.earlier').count(), 0);
  await find.press('Escape');
  historyRace = null;
  paginated = false;
  await page.reload();
  await page.getByText('Checked successfully').waitFor();
  assert.ok(await activity.isHidden());
  // Arrow navigation follows the highlighted command beyond the viewport.
  await page.locator('#text').fill('/');
  for (let i = 0; i < 28; i++) await page.locator('#text').press('ArrowDown');
  const visible = () => page.locator('#commands').evaluate(box => {
    const current = box.querySelector('[aria-selected=true]');
    if (current.id !== document.querySelector('#text').getAttribute('aria-activedescendant')) return false;
    const selected = current.getBoundingClientRect();
    const bounds = box.getBoundingClientRect();
    return selected.top >= bounds.top && selected.bottom <= bounds.bottom + 1;
  });
  assert.ok(await visible());
  for (let i = 0; i < 25; i++) await page.locator('#text').press('ArrowUp');
  assert.ok(await visible());
  await page.locator('#text').fill('');
  await page.getByRole('tab', { name: 'Tasks' }).click();
  await page.locator('.job-group[data-group="Finished"]').waitFor();
  // Stopped jobs move to a folded group; the running group remains separate.
  const finished = page.locator('.job-group[data-group="Finished"]');
  assert.equal(await finished.getAttribute('open'), null);
  await finished.locator(':scope > summary').click();
  assert.equal(await finished.locator('.job').count(), 1);
  assert.equal(await page.locator(
    '.job-group[data-group="Running"] .job').count(), 1);
  await page.getByRole('tab', { name: 'Overview' }).click();
  // Model changes apply immediately, using discovered choices.
  const model = page.locator('#details').getByLabel('Model', { exact: true });
  await model.focus();
  await page.waitForFunction(() => document.querySelector(
    '#details [data-model-picker]').options.length === 2);
  await model.selectOption('test/other');
  await page.waitForFunction(() => !document.querySelector(
    '#details [data-model-picker]').disabled);
  assert.ok(requests.some(p => p.message === 'session/set'
    && p.model === 'test/other'));
  assert.equal(await page.getByRole('button', { name: 'Apply', exact: true })
    .count(), 0);
  // Folder navigation selects the workspace without a text input.
  await page.getByRole('button', { name: 'Choose workspace', exact: true }).click();
  const drives = page.getByRole('navigation', { name: 'Drives' });
  for (const letter of ['D:', 'C:']) {
    await drives.getByRole('button', { name: letter }).click();
    await page.waitForFunction(value => document.querySelector('.folder-drives [aria-current]')?.textContent === value, letter);
    assert.equal(await page.getByRole('button', { name: 'Filesystem root' }).getAttribute('title'), letter + '\\');
  }
  await page.locator('.folder-choice').getByText('project').click();
  await page.locator('.folder-current button:disabled').getByText('project').waitFor();
  assert.equal(await page.getByRole('button', { name: 'Filesystem root' }).getAttribute('title'), '/');
  assert.equal(await page.locator('.folder-current button').nth(1).getAttribute('title'), '/tmp');
  await page.getByRole('button', { name: 'Use this folder' }).click();
  assert.ok(requests.some(p => p.message === 'session/set'
    && p.workspace === '/tmp/project'));
  // Drafts survive tabs, save on Apply, and remain visible after rejection.
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'Defaults' }).click();
  const mainEffort = page.locator('#settings-body').getByLabel('Thinking effort');
  const originalEffort = await mainEffort.inputValue();
  assert.equal(await page.locator('#build-info').innerText(), 'ZERO test');
  await mainEffort.selectOption('off');
  await page.keyboard.press('Escape');
  assert.ok(await page.locator('#settings-dialog').isVisible());
  await page.locator('#settings-discard').click();
  assert.equal(await mainEffort.inputValue(), originalEffort);
  await mainEffort.selectOption('off');
  delayServers = true;
  await page.locator('#settings-tabs').getByText('Connections', { exact: true }).click();
  await page.locator('#settings-tabs').getByText('General').click();
  await page.waitForTimeout(250);
  assert.equal(await mainEffort.count(), 1);
  delayServers = false;
  await page.locator('#settings-tabs').getByText('Advanced').click();
  const limits = page.getByRole('region', { name: 'Limits', exact: true });
  await limits.getByLabel('Context tokens').waitFor();
  assert.deepEqual(await page.locator('#settings-body h3').allTextContents(),
    ['Limits', 'Server']);
  assert.equal(await limits.evaluate(node =>
    getComputedStyle(node).borderTopWidth), '0px');
  await page.screenshot({ path: '/tmp/zero-web-advanced.png' });
  const search = page.getByLabel('Find an advanced setting');
  await search.fill('idle minutes');
  assert.equal(await limits.isVisible(), false);
  assert.ok(await page.getByLabel('Idle minutes').isVisible());
  await search.fill('no-such-setting');
  assert.ok(await page.getByText('No matching settings.').isVisible());
  await search.fill('');
  assert.ok(await limits.isVisible());
  await page.locator('#settings-tabs').getByText('General').click();
  assert.equal(await mainEffort.inputValue(), 'off');
  assert.equal(requests.filter(p => p.message === 'setting/set').length, 0);
  assert.equal(await page.getByRole('button', { name: 'Save', exact: true })
    .count(), 0);
  rejectSetting = true;
  await page.locator('#settings-close').click();
  await page.getByText('Try another value', { exact: true }).waitFor();
  assert.ok(await page.locator('#settings-dialog').isVisible());
  rejectSetting = false;
  await page.locator('#settings-close').click();
  await page.locator('#settings-dialog').waitFor({ state: 'hidden' });
  assert.ok(requests.some(p => p.message === 'setting/set'
    && p.name === 'thinking_effort' && p.value === 'off'));
  // Copy only this ZERO turn's answer; never tools or hidden thinking.
  await page.getByRole('button', { name: 'Copy response', exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.copied),
    ['Checked successfully']);
  assert.equal(await page.locator('.notice .message-action').count(), 0);
  assert.equal(await page.getByRole('button', { name: 'Rewind and edit' })
    .count(), 1);
  // No browser quit command or redundant session search.
  await page.locator('#text').fill('/quit');
  assert.equal(await page.locator('#commands button').count(), 0);
  assert.equal(await page.locator('#search').count(), 0);
  // Draft survives a reload and is retained after a refused send.
  await page.locator('#text').fill('Unfinished draft');
  await page.reload();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.equal(await page.locator('#text').inputValue(), 'Unfinished draft');
  assert.equal(await page.locator('#draft-status').innerText(), '');
  const acceptRewind = () => page.locator('.confirm-dialog').getByRole('button',
    { name: 'Rewind and edit', exact: true }).click();
  rejectSend = true;
  await page.locator('#send').click();
  await page.getByText('Draft restored', { exact: true }).waitFor();
  assert.equal(await page.locator('#text').inputValue(), 'Unfinished draft');
  rejectSend = false;
  delaySend = true;
  const accepted = page.waitForResponse(response =>
    response.request().method() === 'POST'
    && response.request().postDataJSON()?.text === 'Unfinished draft');
  await page.locator('#send').click();
  await page.locator('#text').fill('Written while send is in flight');
  await accepted;
  assert.equal(await page.locator('#text').inputValue(),
    'Written while send is in flight');
  delaySend = false;
  await page.locator('#send').click();
  await page.waitForFunction(() => !document.querySelector('#text').value);
  assert.equal(await page.evaluate(() => localStorage.getItem('zero.draft.first')),
    null);
  // Refused rewind keeps the draft; accepted rewind puts the text back to edit.
  await page.locator('#text').fill('Keep on rejection');
  rejectRewind = true;
  await page.getByRole('button', { name: 'Rewind and edit' }).click();
  await acceptRewind();
  await page.waitForTimeout(50);
  assert.equal(await page.locator('#text').inputValue(), 'Keep on rejection');
  rejectRewind = false;
  await page.getByRole('button', { name: 'Rewind and edit' }).click();
  await acceptRewind();
  await page.waitForFunction(() => document.querySelector('#text').value
    === 'Check the project');
  await page.reload();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.equal(await page.locator('#text').inputValue(), 'Check the project');

  // Reading width, alignment and action gaps are stable on a wide screen.
  await page.setViewportSize({ width: 2000, height: 1000 });
  const reading = await page.locator('#timeline').evaluate(timeline => {
    const user = timeline.querySelector('.entry.you');
    const zero = timeline.querySelector('.turn');
    const bounds = node => node.getBoundingClientRect();
    return {
      width: bounds(zero).width,
      rightAligned: bounds(user).left > bounds(zero).left,
      sameEdge: Math.abs(bounds(user).right - bounds(zero).right) < 1,
      userGap: bounds(user.querySelector('.message-action')).top
        - bounds(user.querySelector('.bubble')).bottom,
      zeroGap: bounds(zero.querySelector('.message-action')).top
        - bounds(zero.querySelector('.turn-replies')).bottom,
    };
  });
  assert.ok(reading.width <= 861);
  assert.ok(reading.rightAligned && reading.sameEdge);
  assert.ok(Math.abs(reading.userGap - reading.zeroGap) < 1);
  assert.equal(await page.locator('#session-sub').count(), 0);
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.locator('#settings-tabs').getByText('General').waitFor();
  assert.deepEqual(await page.locator('#settings-tabs button').allTextContents(),
    ['General', 'Status', 'Connections', 'System Prompts', 'Advanced', 'System Health', 'Updates', 'About ZERO']);
  assert.equal(await page.getByRole('heading', { name: 'Appearance' }).count(), 1);
  assert.equal(await page.getByRole('button', { name: 'Defaults' }).getAttribute('aria-pressed'), 'true');
  await page.getByRole('button', { name: 'Current session' }).click();
  assert.equal(await page.getByRole('button', { name: 'Current session' }).getAttribute('aria-pressed'), 'true');
  await page.getByRole('button', { name: 'Defaults' }).click();
  assert.equal(await page.getByRole('heading', { name: 'New sessions' }).count(), 1);
  await page.locator('#settings-close').click();
  // Family refreshes include new children; folded branches stay folded.
  family = [{ ...row, id: 'child', parent: row.id,
    title: 'A long child session title that wraps in the side panel' }];
  const updateList = () => page.evaluate(sessions => {
    window.streams.at(-1).dispatchEvent(new MessageEvent('list', {
      data: JSON.stringify({ sessions }),
    }));
  }, [row, ...family]);
  await updateList();
  await page.locator('#session-list [data-session="child"] .title').waitFor();
  assert.equal(await page.getByRole('heading', { name: 'Session tree' }).count(), 0);
  // A long, asynchronously fetched list keeps focus and its query across live events.
  directoryRead = { arrived: Promise.withResolvers(), release: Promise.withResolvers() };
  directory.push(...Array.from({ length: 10 }, (_, index) => 'test/model-' + index));
  await model.click();
  const modelFilter = page.getByLabel('Find any model');
  await modelFilter.fill('model-8');
  await updateList();
  assert.equal(await modelFilter.inputValue(), 'model-8');
  assert.ok(await modelFilter.evaluate(node => node === document.activeElement));
  await directoryRead.arrived.promise;
  assert.equal(await page.locator('.field-option').count(), 0);
  await page.keyboard.press('Enter');
  assert.equal(await model.inputValue(), 'test/other');
  directoryRead.release.resolve();
  directoryRead = undefined;
  assert.equal(await page.locator('.field-option').innerText(), 'test/model-8');
  assert.equal(await modelFilter.inputValue(), 'model-8');
  assert.ok(await modelFilter.evaluate(node => node === document.activeElement));
  await page.keyboard.press('Escape');
  assert.equal(await model.inputValue(), 'test/other');
  assert.equal(await page.locator('.session-children [data-session="child"]')
    .count(), 1);
  const filter = page.locator('#session-filter');
  await filter.fill('LONG child');
  assert.equal(await page.locator('#session-list .row').count(), 1);
  assert.ok(await page.locator('#session-list [data-session="child"]').isVisible());
  await filter.fill('');
  const rowHeights = await page.locator('#session-list .row').evaluateAll(rows =>
    rows.map(row => row.getBoundingClientRect().height));
  assert.equal(new Set(rowHeights).size, 1);
  await page.locator('[data-session="child"]').click();
  assert.deepEqual(await page.locator('#session-list .row').evaluateAll(rows =>
    rows.map(row => row.getBoundingClientRect().height)), rowHeights);
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.equal(await page.locator('#text').inputValue(), '');
  await page.locator('#text').fill('Child draft');
  delaySend = true;
  const childSent = page.waitForResponse(response =>
    response.request().method() === 'POST'
    && response.request().postDataJSON()?.text === 'Child draft');
  await page.locator('#send').click();
  await page.locator('[data-session="first"]').click();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  await childSent;
  delaySend = false;
  assert.equal(await page.locator('#text').inputValue(), 'Check the project');
  assert.equal(await page.evaluate(() => localStorage.getItem('zero.draft.child')),
    null);
  // Rewind from another session's History opens its editable conversation.
  const childMenu = page.locator('[data-session="child"] .session-actions');
  await childMenu.locator(':scope > button').click();
  await childMenu.getByRole('button', { name: 'History…', exact: true }).click();
  await page.locator('dialog[open]').getByRole('button', {
    name: 'Rewind and edit', exact: true }).click();
  await acceptRewind();
  await page.waitForFunction(() => location.hash === '#session=child');
  assert.equal(await page.locator('#text').inputValue(), 'Check the project');
  await page.locator('[data-session="first"]').click();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  await page.locator('#session-list .tree-toggle[aria-expanded="true"]').click();
  assert.equal(await page.locator('#session-list .tree-toggle')
    .getAttribute('aria-expanded'), 'false');
  family[0].pinned = true;
  family[0].pin_order = "9";
  await updateList();
  const shortcut = page.locator('.pin-group [data-shortcut="child"]');
  const original = page.locator('.session-children [data-session="child"]');
  await shortcut.waitFor();
  assert.ok(await original.isHidden());
  assert.equal(await page.locator('#session-list .tree-toggle[aria-expanded="false"]').count(), 1);
  assert.equal(await shortcut.locator('.where').innerText(), `2 jobs · ${row.title}`);
  await shortcut.click();
  await page.waitForFunction(() => location.hash === '#session=child');
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  assert.ok(await original.isHidden());
  assert.equal(await shortcut.getAttribute("aria-current"), "true");
  await filter.fill('long child');
  assert.equal(await page.locator('#session-list .row').count(), 1);
  assert.equal(await shortcut.count(), 0);
  await filter.fill('');
  await shortcut.locator('.session-actions > button').click();
  // A streaming or newly opened conversation scrolls independently of its sidebar.
  await page.locator("#timeline").dispatchEvent("scroll");
  assert.ok(await shortcut.locator(".session-menu").isVisible());
  await page.locator("#session-list").dispatchEvent("scroll");
  assert.ok(await shortcut.locator(".session-menu").isHidden());
  await shortcut.locator('.session-actions > button').click();
  await shortcut.getByRole('button', { name: 'Show in sidebar' }).click();
  assert.ok(await original.isVisible());
  assert.ok(await original.evaluate(node => node === document.activeElement));
  assert.equal(await page.locator('#session-list .tree-toggle[aria-expanded="true"]').count(), 1);
  family[0].pinned = false;
  await updateList();
  assert.equal(await page.locator('.pin-group').count(), 0);
  await page.locator('[data-session="first"]').click();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  // (d) Incremental list upsert/remove events update rows while keeping untouched
  // #session-list row DOM node identity (===) intact.
  await page.evaluate(() => {
    window.__pinnedFirstRow = document.querySelector('#session-list [data-session="first"]');
    window.__pinnedChildRow = document.querySelector('#session-list [data-session="child"]');
  });
  const peer = { ...row, id: 'peer-diff', title: 'Peer via upsert', updated_at: 2 };
  await page.evaluate(data => {
    window.streams.at(-1).dispatchEvent(new MessageEvent('list', {
      data: JSON.stringify(data),
    }));
  }, { upsert: [peer] });
  await page.locator('#session-list [data-session="peer-diff"]').waitFor();
  const afterUpsert = await page.evaluate(() => ({
    sameFirst: document.querySelector('#session-list [data-session="first"]') === window.__pinnedFirstRow,
    sameChild: document.querySelector('#session-list [data-session="child"]') === window.__pinnedChildRow,
    peerTitle: document.querySelector('#session-list [data-session="peer-diff"] .title')?.textContent,
  }));
  assert.equal(afterUpsert.sameFirst, true);
  assert.equal(afterUpsert.sameChild, true);
  assert.equal(afterUpsert.peerTitle, 'Peer via upsert');
  await page.evaluate(data => {
    window.streams.at(-1).dispatchEvent(new MessageEvent('list', {
      data: JSON.stringify(data),
    }));
  }, { remove: ['peer-diff'] });
  const afterRemove = await page.evaluate(() => ({
    peerCount: document.querySelectorAll('#session-list [data-session="peer-diff"]').length,
    sameFirst: document.querySelector('#session-list [data-session="first"]') === window.__pinnedFirstRow,
    sameChild: document.querySelector('#session-list [data-session="child"]') === window.__pinnedChildRow,
  }));
  assert.equal(afterRemove.peerCount, 0);
  assert.equal(afterRemove.sameFirst, true);
  assert.equal(afterRemove.sameChild, true);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('#details-toggle').click();
  await page.getByRole('tab', { name: 'Tasks' }).click();
  await page.locator('#background-jobs').waitFor();
  assert.ok(await page.locator('#details').evaluate(panel =>
    panel.scrollWidth <= panel.clientWidth));
  await page.screenshot({ path: '/tmp/zero-web-mobile.png' });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.locator('#background-jobs').waitFor();
  await page.screenshot({ path: '/tmp/zero-web-desktop.png' });
  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
  await page.screenshot({ path: '/tmp/zero-web-dark.png' });
  assert.ok(await page.locator('.row:not(.open)').first().evaluate(node =>
    node.getBoundingClientRect().height <= 40));
  await page.getByRole('tab', { name: 'Overview' }).click();
  assert.equal(await page.locator('#details .session-family, #details .tree-session').count(), 0);
  assert.ok(await page.locator('#session-list .session-children .row').first().evaluate(node =>
    node.getBoundingClientRect().height <= 40));
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'Defaults' }).click();
  await page.locator('#settings-body').getByLabel('Thinking effort').waitFor();
  await page.screenshot({ path: '/tmp/zero-web-settings.png' });
  await page.keyboard.press('Escape');
  row.ask = { id: 'question-colour', kind: 'question', tool: 'ask',
    command: 'Which colour?', choices: ['1', '2'],
    choice_labels: { '1': 'Blue', '2': 'Green' } };
  await updateList();
  await page.locator('#ask h2').getByText('Question', { exact: true }).waitFor();
  await page.locator('#text').fill('Another task');
  await page.getByRole('button', { name: 'Queue message', exact: true }).click();
  await page.waitForFunction(() => JSON.parse(sessionStorage.getItem('zero.submissions') || '[]')
    .some(([, message]) => message.text === 'Another task'));
  const queued = requests.find(r => r.text === 'Another task');
  assert.equal(queued.message, 'session/submit');
  assert.equal(queued.when_busy, 'queue');
  assert.equal(queued.reply_to, undefined);
  await page.locator('#ask input').pressSequentially('2027');
  assert.equal(await page.locator('#ask input').inputValue(), '2027');
  assert.ok(!requests.some(r => r.reply_to === 'question-colour'));
  await page.locator('#ask input').press('Enter');
  await page.waitForFunction(() => document.querySelector('#ask button').disabled);
  assert.ok(requests.some(r => r.reply_to === 'question-colour' && r.text === '2027'));
  await page.locator('#text').fill('New draft');
  row.state = 'running';
  row.pending = ['network', 'mode'];
  const colour = row.ask;
  row.ask = null;
  await updateList();
  stopReturns = [{ id: queued.id, source: 'web', text: queued.text },
    { id: 'some-other-tab', source: 'web', text: 'Foreign draft' }];
  deliveries.set(queued.id, 'withdrawn');
  await page.locator('#stop').click();
  await page.waitForFunction(() => document.querySelector('#text').value
    === 'Another task\n\nNew draft');
  await emit({ withdrawn: stopReturns });
  assert.equal(await page.locator('#text').inputValue(), 'Another task\n\nNew draft');
  await page.locator('#text').fill('Missed event');
  assert.equal(await page.locator('#details .pending-settings').innerText(), 'Next turn: Mode');
  await page.locator('#settings-open').click();
  await page.getByRole('button', { name: 'Current session' }).click();
  const pendingSettings = page.locator('#settings-body .pending-settings');
  assert.equal(await pendingSettings.innerText(), 'Next turn: Session network');
  row.pending = [];
  await updateList();
  await pendingSettings.waitFor({ state: 'hidden' });
  await page.getByRole('button', { name: 'Defaults' }).click();
  await page.getByLabel('Queue messages during a turn').check();
  await page.getByRole('button', { name: 'Apply changes' }).click();
  await page.locator('#settings-dialog').waitFor({ state: 'hidden' });
  assert.equal(settings.find(setting => setting.name === 'queue_messages').value, true);
  await page.locator('#send').click();
  await page.waitForFunction(() => JSON.parse(sessionStorage.getItem('zero.submissions') || '[]')
    .some(([, message]) => message.text === 'Missed event'));
  const missed = requests.find(r => r.text === 'Missed event');
  assert.equal(missed.when_busy, 'queue');
  deliveries.set(missed.id, 'withdrawn');
  await page.reload();
  await page.locator('.turn-replies').getByText('Checked successfully').waitFor();
  await page.evaluate(() => window.streams.at(-1).dispatchEvent(new Event('awake')));
  await page.waitForFunction(() => document.querySelector('#text').value
    === 'Missed event');
  row.ask = colour;
  row.ask = { ...row.ask, id: 'question-name', command: 'What name?',
    choices: [], choice_labels: {} };
  await updateList();
  await page.locator('#ask input').fill('River');
  await page.locator('#ask input').press('Enter');
  await page.waitForFunction(() => document.querySelector('#ask button').disabled);
  assert.ok(requests.some(request => request.message === 'session/submit'
    && request.reply_to === 'question-name' && request.text === 'River'));
  row.ask = { id: 'private-login', kind: 'secret', tool: 'credentials',
    command: 'Save a login', choices: ['password'],
    about: 'Access your account', why: 'This request needs your session cookie.',
    choice_labels: { password: 'Session cookie value\n'
      + 'Open Developer Tools → Application → Storage → Cookies.\n'
      + 'Select the site and copy only the named cookie value.' } };
  await updateList();
  const privateInput = page.locator('#ask input');
  await privateInput.waitFor();
  assert.equal(await privateInput.getAttribute('type'), 'password');
  assert.equal(await privateInput.getAttribute('aria-label'), 'Session cookie value');
  assert.ok((await page.locator('#ask').innerText()).includes('Application'));
  assert.ok(!(await page.locator('#ask').innerText()).toLowerCase().includes('credentials'));
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await privateInput.isVisible());
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth
    <= window.innerWidth));
  if (process.env.VAULT_SCREENSHOT) {
    await page.screenshot({ path: process.env.VAULT_SCREENSHOT, fullPage: true });
  }
  const privateValue = 'synthetic-browser-private-5832';
  await privateInput.fill(privateValue);
  await page.getByRole('button', { name: 'Continue', exact: true }).click();
  await page.waitForFunction(() => document.querySelector('#ask button').disabled);
  assert.ok(requests.some(request => request.message === 'credentials/answer'
    && request.ask === 'private-login' && request.values.password === privateValue));
  assert.ok(!requests.some(request =>
    ['session/send', 'session/submit'].includes(request.message)
    && JSON.stringify(request).includes(privateValue)));
  assert.equal(await privateInput.inputValue(), '');
  assert.ok(!(await page.evaluate(() => JSON.stringify(localStorage)))
    .includes(privateValue));
  assert.ok(!(await page.locator('body').innerText()).includes(privateValue));
  row.ask = { ...row.ask, id: 'private-long', choice_labels: {
    password: 'Session cookie value\n' + 'Detailed instructions.\n'.repeat(60) } };
  await updateList();
  assert.ok(await page.locator('#ask').evaluate(box =>
    box.scrollHeight > box.clientHeight));
  await page.locator('#ask').getByRole('button', { name: 'Cancel' }).click();
  await page.waitForFunction(() => document.querySelector('#ask button').disabled);
  assert.ok(requests.some(request => request.message === 'credentials/answer'
    && request.ask === 'private-long' && request.cancel === true));
  row.ask = { id: 'private-legacy', kind: 'secret', tool: 'credentials',
    choices: ['password'], choice_labels: { password: 'password' } };
  await updateList();
  await page.locator('#ask h2').getByText('Private information', {
    exact: true }).waitFor();
  await page.locator('#ask').getByRole('button', { name: 'Cancel' }).click();
  await page.waitForFunction(() => document.querySelector('#ask button').disabled);

  await page.setViewportSize({ width: 1280, height: 800 });
  await page.locator('#new-session').click();
  await page.waitForFunction(() => location.hash === '#view=new');
  const mark = () => page.locator('.start-mark').evaluate(node => getComputedStyle(node.querySelector('circle')).animationName);
  const motion = value => page.evaluate(async value =>
    (await import('/ui/dom.js')).setLogoMotion(value), value);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  assert.equal(await mark(), 'dot-chase');
  await motion('system');
  assert.equal(await mark(), 'none');
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  assert.equal(await mark(), 'dot-chase');
  await motion('off');
  assert.equal(await mark(), 'none');
  await motion('on');
  assert.equal(await mark(), 'dot-chase');
  const field = page.locator('#text');
  const chips = page.locator('#composer-attachments');
  const stage = async name => {
    await page.locator('input.attachment-file-input').setInputFiles({
      name, mimeType: 'text/plain', buffer: Buffer.from(name),
    });
    await chips.getByText(name, { exact: true }).waitFor();
  };
  // Draft overrides go with creation, even if more messages arrive during the send.
  await page.locator('#settings-open').click();
  await page.getByRole('button', { name: 'Current session', exact: true }).click();
  const draftSubagents = page.locator('#settings-body [data-session-setting=subagents]');
  const draftEffort = page.locator('#settings-body [data-session-setting=subagent_effort]');
  await draftSubagents.uncheck();
  await draftEffort.locator('option[value=high]').waitFor({ state: 'attached' });
  await draftEffort.click();
  const efforts = page.getByRole('listbox', { name: 'Subagent effort' });
  await efforts.getByRole('option', { name: 'high', exact: true }).click();
  assert.equal(await draftEffort.inputValue(), 'high');
  await draftEffort.click();
  await efforts.getByRole('option', { name: 'inherit session effort' }).click();
  await page.locator('#settings-close').click();
  composerSend = { arrived: Promise.withResolvers(), release: Promise.withResolvers() };
  try {
    await stage('a.txt');
    await field.fill('Composer A');
    await field.press('Enter');
    assert.equal(await field.inputValue(), '');
    await composerSend.arrived.promise;
    const creation = requests.find(item => item.text === 'Composer A');
    assert.equal(creation.subagents, false);
    assert.equal(creation.subagent_effort, null);
    assert.ok(!('subagent_model' in creation));
    await stage('b.txt');
    await field.fill('Composer B');
    await page.locator('#send').click();
    assert.equal(await field.inputValue(), '');
    await stage('c.txt');
    await field.fill('Composer C');
    assert.deepEqual(requests.filter(item => /^Composer [AB]$/.test(item.text))
      .map(item => item.text), ['Composer A']);
    const second = page.waitForResponse(response =>
      response.request().method() === 'POST'
      && response.request().postDataJSON()?.text === 'Composer B');
    composerSend.release.resolve();
    const delivered = (await second).request().postDataJSON();
    assert.equal(delivered.message, 'session/submit_with_attachments');
    assert.equal(delivered.session, 'composer-session');
    assert.ok(!('subagents' in delivered || 'subagent_effort' in delivered));
    assert.deepEqual(delivered.attachments, ['b.txt']);
    await page.waitForFunction(() => location.hash === '#session=composer-session');
    assert.equal(await field.inputValue(), 'Composer C');
    assert.deepEqual(await chips.locator('.attachment-chip-name').allTextContents(), ['c.txt']);
  } finally {
    composerSend.release.resolve();
  }

  family.push({ ...row, id: 'composer-session', title: 'Composer session',
    state: 'done', ask: null });
  reloadSend = { arrived: Promise.withResolvers(), release: Promise.withResolvers() };
  try {
    await field.fill('Reload A');
    await field.press('Enter');
    const deliveredId = await reloadSend.arrived.promise;
    await stage('reload-b.txt');
    await field.fill('Reload B');
    await field.press('Enter');
    assert.equal(await field.inputValue(), '');
    assert.deepEqual(await page.evaluate(() => JSON.parse(sessionStorage.getItem('zero.pendingSends'))
      .map(({ text, dispatched }) => [text, dispatched])),
    [['Reload A', true], ['Reload B', false]]);
    await field.fill('Newer draft');

    await page.evaluate(() => history.replaceState(null, '', '#view=sessions'));
    const target = page.locator('#session-list [data-session="composer-session"]');
    const readsBefore = requests.filter(item =>
      item.message === 'session/read' && item.session === 'composer-session').length;
    for (let reload = 0; reload < 2; reload += 1) {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await page.waitForFunction(() => !document.querySelector('#new-session').disabled
        && !sessionStorage.getItem('zero.pendingSends'));
      assert.equal(await page.evaluate(() => location.hash), '#view=sessions');
      assert.equal(await target.getAttribute('aria-current'), null);
    }
    assert.equal(requests.filter(item =>
      item.message === 'session/read' && item.session === 'composer-session').length, readsBefore);
    await target.click();
    await chips.getByText('reload-b.txt', { exact: true }).waitFor();
    assert.equal(await field.inputValue(), 'Reload B\n\nNewer draft');
    assert.deepEqual(await chips.locator('.attachment-chip-name').allTextContents(), ['reload-b.txt']);
    assert.ok(requests.some(item => item.message === 'session/deliveries'
      && item.session === 'composer-session' && item.ids.includes(deliveredId)));
    assert.deepEqual(requests.filter(item => /^Reload [AB]\b/.test(item.text))
      .map(item => item.text), ['Reload A']);

    const submitted = page.waitForResponse(response =>
      response.request().method() === 'POST'
      && response.request().postDataJSON()?.text === 'Reload B\n\nNewer draft');
    await field.press('Enter');
    const payload = (await submitted).request().postDataJSON();
    assert.equal(payload.session, 'composer-session');
    assert.equal(payload.message, 'session/submit_with_attachments');
    assert.deepEqual(payload.attachments, ['reload-b.txt']);
    assert.equal(await field.inputValue(), '');
    assert.equal(await chips.locator('.attachment-chip').count(), 0);
  } finally {
    reloadSend.release.resolve();
  }

  creationReload = {
    arrived: Promise.withResolvers(), replayed: Promise.withResolvers(),
    releaseOriginal: Promise.withResolvers(), releaseReplay: Promise.withResolvers(),
    listArrived: Promise.withResolvers(), releaseList: Promise.withResolvers(),
  };
  try {
    await page.locator('#new-session').click();
    await page.waitForFunction(() => location.hash === '#view=new');
    await stage('recover-a.txt');
    await field.fill('Recover A');
    await field.press('Enter');
    await creationReload.arrived.promise;

    family.push({ ...row, id: 'recovered-session', title: 'Recovered session',
      state: 'done', ask: null });
    await updateList();
    const early = page.locator('#session-list [data-session="recovered-session"]');
    await early.click();
    await page.waitForFunction(() => location.hash === '#session=recovered-session');
    await stage('recover-b.txt');
    await field.fill('Recover B');
    await field.press('Enter');
    await page.locator('#new-session').click();
    await page.waitForFunction(() => location.hash === '#view=new');
    await stage('recover-c.txt');
    await field.fill('Recover C');
    await field.press('Enter');
    await stage('recover-unsent.txt');
    await field.fill('Unsent text');
    creationReload.holdList = true;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await creationReload.listArrived.promise;
    assert.deepEqual(await creationReload.replayed.promise, creationReload.original);
    assert.equal(await page.evaluate(() => location.hash), '#view=new');
    assert.equal(await field.inputValue(), '');
    assert.equal(await chips.locator('.attachment-chip').count(), 0);
    assert.deepEqual(await page.evaluate(() => JSON.parse(sessionStorage.getItem('zero.pendingSends'))
      .map(({ text, dispatched }) => [text, dispatched])),
    [['Recover A', true], ['Recover B', false], ['Recover C', false]]);

    const text = 'Recover B\n\nRecover C\n\nUnsent text';
    const attachments = ['recover-b.txt', 'recover-c.txt', 'recover-unsent.txt'];
    creationReload.releaseReplay.resolve();
    await page.waitForFunction(draft => localStorage.getItem('zero.draft.recovered-session') === draft
      && !sessionStorage.getItem('zero.pendingSends'), text);
    assert.equal(await page.evaluate(() => location.hash), '#view=new');
    creationReload.holdList = false;
    creationReload.releaseList.resolve();
    await page.waitForFunction(() => location.hash === '#session=recovered-session');
    await page.getByText('Draft restored', { exact: true }).waitFor();
    assert.equal(await field.inputValue(), text);
    assert.deepEqual(await chips.locator('.attachment-chip-name').allTextContents(), attachments);
    assert.deepEqual(await page.evaluate(() =>
      ['zero.draft.__new__', 'zero.draftAttachments.__new__'].map(key => localStorage.getItem(key))),
    [null, null]);
    assert.deepEqual(requests.filter(item => /^Recover [ABC]$/.test(item.text)),
      [creationReload.original, creationReload.original]);

    const submitted = page.waitForResponse(response =>
      response.request().method() === 'POST' && response.request().postDataJSON()?.text === text);
    await field.press('Enter');
    const payload = (await submitted).request().postDataJSON();
    assert.equal(payload.session, 'recovered-session');
    assert.equal(payload.message, 'session/submit_with_attachments');
    assert.deepEqual(payload.attachments, attachments);
  } finally {
    creationReload.holdList = false;
    creationReload.releaseOriginal.resolve();
    creationReload.releaseReplay.resolve();
    creationReload.releaseList.resolve();
  }
  assert.deepEqual(errors, []);
  console.log('Browser passed: turns, notices, jobs, composer, settings, commands.');
} finally {
  await browser.close();
}
