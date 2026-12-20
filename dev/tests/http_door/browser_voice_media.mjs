// Unconditional live Playwright browser verification for Wave 5:
// - Pre-session composer Mic dictation (AudioWorklet served from /ui/components/media/mic_worklet.js)
// - Live interim + finalized transcript directly into editable #text textarea (no audio attachment)
// - Per-reply Listen button playing cached/synthesized WAV from /api/attachments/<id> ('self')
// - Auto-speak selector in Settings -> General and Current session + live Auto-speak playback
// - Inline media deliverable cards (generated image + audio) rendered directly in turn replies
import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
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

// Deterministic browser audio stubs: AudioWorklet still loads the real
// /ui/components/media/mic_worklet.js module URL under script-src 'self',
// and Audio.play() records played /api/attachments/<id> URLs cleanly in headless Chromium.
await page.addInitScript(() => {
  window.__zeroPlayedUrls = [];
  window.__zeroWorkletUrls = [];
  const NativeAudio = window.Audio;
  window.Audio = class MockAudio extends NativeAudio {
    constructor(src) {
      super(src);
      this.__src = src;
    }
    pause() {
      if (this === window.currentSound) window.pausedUrl = this.__src;
      super.pause();
    }
    play() {
      window.currentSound = this;
      window.__zeroPlayedUrls.push(this.__src || this.src);
      if (!window.holdAudio) setTimeout(() => this.dispatchEvent(new Event('ended')), 20);
      return Promise.resolve();
    }
  };
  if (!navigator.mediaDevices) {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: {},
      configurable: true,
    });
  }
  const fetch = window.fetch.bind(window);
  window.fetch = async (url, opts) => {
    if (url === '/api/dictation' && !window.allowAudio) {
      await new Promise(resolve => { window.releaseSpeech = resolve; });
    }
    if (/^\/api\/dictation\/[^/]+\/chunk$/.test(url)) {
      window.lastChunk = JSON.parse(opts.body);
    }
    if (window.draftOnly && String(url).endsWith('/stop')) {
      window.allowDraft = JSON.parse(opts.body).allow_draft;
      await fetch(url, opts);
      await new Promise(resolve => { window.releaseDraft = resolve; });
      return Response.json({ ok: true, draft: 'send nothing' });
    }
    if ((window.unconfirmedAudio || window.lateTranscript) && String(url).endsWith('/stop')) {
      await fetch(url, opts);
      return Response.json({
        ok: false, error: 'Final audio was not confirmed. Review the draft.',
        draft: window.lateTranscript ? 'send nothing' : undefined,
      }, { status: 400 });
    }
    if (window.ambiguousStop && String(url).endsWith('/stop')) {
      await fetch(url, opts);
      return Response.json({ ok: true, text: '' });
    }
    return fetch(url, opts);
  };
  window.EventSource = class extends EventSource {
    constructor(url, opts) {
      super(url, opts);
      if (url.startsWith('/api/dictation/')) window.speech = this;
    }
  };
  window.interim = text => window.speech.dispatchEvent(
    new MessageEvent('interim', { data: JSON.stringify({ text }) }));
  window.captures = 0;
  window.framesRecorded = 0;
  navigator.mediaDevices.getUserMedia = async () => {
    window.captures++;
    return { getTracks: () => [{ stop: () => {} }] };
  };
  window.AudioContext = class MockAudioContext {
    constructor() {
      this.sampleRate = 16000;
      this.destination = {};
      this.audioWorklet = {
        addModule: async (url) => {
          const resp = await fetch(url);
          if (!resp.ok) throw new Error(`Failed to fetch worklet ${url}: ${resp.status}`);
          const text = await resp.text();
          if (!text.includes('registerProcessor("zero-mic-pcm"')) {
            throw new Error('Unexpected worklet source');
          }
          window.__zeroWorkletUrls.push(url);
        },
      };
    }
    createMediaStreamSource() {
      return { connect: () => {}, disconnect: () => {} };
    }
    createGain() {
      return { gain: { value: 0 }, connect: () => {}, disconnect: () => {} };
    }
    close() {
      return Promise.resolve();
    }
  };
  window.AudioWorkletNode = class MockAudioWorkletNode {
    constructor() {
      this.port = { onmessage: null, postMessage: () => {
        if (!window.lostFlush) this.port.onmessage({ data: { flushed: true } });
      } };
      setTimeout(() => {
        if (this.port.onmessage) {
          const pcm = new Int16Array(1600);
          window.framesRecorded = (window.framesRecorded || 0) + 1;
          this.port.onmessage({ data: { pcm: pcm.buffer, sampleRate: 16000 } });
        }
      }, 30);
    }
    connect() {}
    disconnect() {}
  };
});

try {
  await page.goto(entry.url);
  await page.getByRole('button', { name: '+ New session', exact: true }).click();

  const quick = page.locator('#details input[data-session-setting=auto_speak]');
  if (!await page.locator('#details').isVisible()) await page.locator('#details-toggle').click();
  await quick.waitFor();
  assert.equal(await quick.isChecked(), false);
  await quick.check();
  await page.locator('#details .save-status', { hasText: 'Updated' }).waitFor();
  // Changing a draft must not change the defaults.
  // 1. Settings -> General shows Auto-speak choice selector ("off" / "on")
  await page.locator('#settings-open').click();
  await page.locator('#settings-dialog[open]').waitFor();
  assert.equal(await page.locator('#settings-body [data-session-setting=auto_speak]').inputValue(), 'on');
  await page.getByRole('button', { name: 'Defaults', exact: true }).click();
  await page.getByText('Services & media', { exact: true }).click();
  const autoSpeakDefault = page.locator('#settings-body select[data-setting="auto_speak"]');
  await autoSpeakDefault.waitFor();
  assert.equal(await autoSpeakDefault.inputValue(), 'off');
  await page.locator('#settings-close').click();
  await page.waitForFunction(() => !document.querySelector('#settings-dialog').open);

  await quick.uncheck();
  // 2. Pre-session Mic button in composer dictates directly into editable #text (zero audio attachment)
  const mic = page.locator('#composer-controls .mic-button');
  await mic.waitFor();
  await page.waitForFunction(() => {
    const btn = document.querySelector('#composer-controls .mic-button');
    return btn && !btn.disabled;
  });
  const input = page.locator('#text');
  await input.fill("Please do this.");
  await input.evaluate(field => field.setSelectionRange(6, 6));
  const elapsed = await mic.evaluate(button => {
    const began = performance.now();
    button.click();
    if (!window.captures || !button.classList.contains('recording')) throw Error('Delayed capture');
    return performance.now() - began;
  });
  assert(elapsed < 50, `Mic took ${elapsed} ms`);
  await page.waitForFunction(() => {
    const btn = document.querySelector('#composer-controls .mic-button');
    return btn?.getAttribute("aria-pressed") === "true" && btn.title === "Stop dictation"
      && btn.querySelector("svg") !== null;
  });
  await page.waitForFunction(() => {
    const urls = window.__zeroWorkletUrls || [];
    return urls.includes('/ui/components/media/mic_worklet.js');
  });
  await page.waitForFunction(() => window.framesRecorded && window.releaseSpeech);
  assert.equal(await page.evaluate(() => window.lastChunk), undefined);
  await page.evaluate(() => { window.allowAudio = true; window.releaseSpeech(); });
  await page.waitForFunction(() => window.lastChunk && window.speech);
  assert.deepEqual(await page.evaluate(() => [lastChunk.seq, atob(lastChunk.data).length]), [0, 3200]);
  await page.evaluate(() => window.interim('create'));
  assert.equal(await input.inputValue(), 'Please create do this.');
  await input.focus();
  await page.keyboard.press('End');
  await page.keyboard.insertText(' Later.');
  await page.keyboard.press('Home');
  await page.keyboard.insertText('Now ');
  await page.evaluate(() => window.interim('create a'));
  assert.equal(await input.inputValue(), 'Now Please create a do this. Later.');
  assert.equal(await input.evaluate(field => field.selectionStart), 4);
  await input.evaluate(field => field.setSelectionRange(20, 27, 'backward'));
  await page.evaluate(() => window.interim('create a small'));
  assert.deepEqual(await input.evaluate(field => [field.selectionStart, field.selectionEnd,
    field.selectionDirection]), [26, 33, 'backward']);
  await input.evaluate(field => field.setSelectionRange(10, 10));
  await page.keyboard.insertText(' kindly');
  await mic.click();
  await page.waitForFunction(() => {
    const val = document.querySelector('#text')?.value || '';
    return val.includes('Create a minimal monochrome badge');
  });
  assert.equal(await page.locator('.attachment-chip').count(), 0, 'dictation must not attach audio');
  assert.equal(await input.inputValue(), 'Now Please kindly Create a minimal monochrome badge do this. Later.');
  await input.fill('');
  await mic.click();
  await page.waitForFunction(() => window.framesRecorded === 2 && window.speech.readyState !== 2);
  await page.evaluate(() => window.interim('editable'));
  await input.focus();
  await input.evaluate(field => field.setSelectionRange(0, 4));
  await page.keyboard.insertText('wri');
  await page.waitForFunction(() => !document.querySelector('.mic-button').disabled);
  assert.equal(await input.inputValue(), 'wriable');
  // An orderly close without a final audio offset is a usable draft.
  // Even a Send racing a manual Stop cannot submit those words.
  for (const sendDuringStop of [false, true]) {
    await input.fill('');
    const previous = await page.evaluate(() => {
      window.draftOnly = true;
      window.releaseDraft = null;
      return window.framesRecorded;
    });
    await mic.click();
    await page.waitForFunction(count => window.framesRecorded > count && window.speech.readyState !== 2, previous);
    await page.evaluate(() => window.interim('send'));
    await mic.click();
    await page.waitForFunction(() => !!window.releaseDraft);
    assert.equal(await page.evaluate(() => window.allowDraft), true);
    if (sendDuringStop) await page.locator('#send').click();
    await page.evaluate(() => { window.draftOnly = false; window.releaseDraft(); });
    await page.waitForFunction(() => !document.querySelector('.mic-button').disabled);
    assert.equal(await input.inputValue(), 'send nothing');
    assert.equal(await page.locator('.entry.you').count(), 0);
    const notice = page.locator('.notification');
    if (sendDuringStop) {
      assert.match(await notice.innerText(), /last words/);
      await notice.getByRole('button', { name: 'Dismiss' }).click();
    } else {
      assert.equal(await notice.count(), 0);
    }
  }
  for (const fault of ['ambiguousStop', 'lostFlush', 'unconfirmedAudio', 'lateTranscript']) {
    await input.fill('');
    const previous = await page.evaluate(flag => {
      window[flag] = true;
      return window.framesRecorded;
    }, fault);
    await mic.click();
    await page.waitForFunction(count => window.framesRecorded > count && window.speech.readyState !== 2, previous);
    await page.evaluate(() => window.interim('send'));
    await page.locator('#send').click();
    await page.waitForFunction(() => !document.querySelector('.mic-button').disabled);
    assert.equal(await input.inputValue(), fault === 'lateTranscript' ? 'send nothing' : 'send');
    assert.equal(await page.locator('.entry.you').count(), 0);
    await page.evaluate(flag => { window[flag] = false; }, fault);
  }
  await input.fill('');
  await mic.click();
  await page.waitForFunction(() => window.framesRecorded === 9 && window.speech.readyState !== 2);
  await page.evaluate(() => window.interim('interim only'));

  // 3. Send the dictated text -> receives assistant reply + inline generated image deliverable card
  await page.locator('#send').click();
  await page.locator('.turn-replies').getByText('Created your badge.').waitFor();
  assert.equal(await page.locator('.entry.you').getByText('Create a minimal monochrome badge').count(), 1);
  assert.equal(await page.locator('#timeline').getByText('interim only').count(), 0);
  const genImg = page.locator('.turn-replies img.attachment-image');
  await genImg.waitFor();
  await page.waitForFunction(() => {
    const node = document.querySelector('.turn-replies img.attachment-image');
    return node && node.complete && node.naturalWidth > 0;
  });

  // 4. Click Listen on assistant reply -> synthesizes & plays /api/attachments/<id>
  const listenBtn = page.locator('.turn-actions .listen-button').last();
  await listenBtn.waitFor();
  await listenBtn.click();
  await page.waitForFunction(() => (window.__zeroPlayedUrls || []).length >= 1);
  const firstPlayed = await page.evaluate(() => window.__zeroPlayedUrls[0]);
  assert.ok(firstPlayed.startsWith('/api/attachments/'), `unexpected audio url: ${firstPlayed}`);

  // 5. Enable Auto-speak in Current session and send turn 2 -> auto-plays without clicking Listen
  await page.locator('#settings-open').click();
  await page.getByRole('button', { name: 'Current session', exact: true }).click();
  await page.getByText('Services & media', { exact: true }).click();
  const detailsAutoSpeak = page.locator('#settings-body select[aria-label="Auto-speak"]');
  await detailsAutoSpeak.waitFor();
  await detailsAutoSpeak.selectOption('on');
  await page.waitForFunction(() => {
    const el = document.querySelector('#settings-body .save-status');
    return el && el.textContent.includes('Updated');
  });
  await page.locator('#settings-close').click();
  assert.equal(await quick.isChecked(), true);
  const countBeforeAuto = await page.evaluate(() => window.__zeroPlayedUrls.length);
  await page.locator('#text').fill('Say goodbye');
  await page.locator('#send').click();
  await page.locator('.turn-replies').getByText('Goodbye from ZERO.').waitFor();
  await page.waitForFunction((prev) => (window.__zeroPlayedUrls || []).length > prev, countBeforeAuto);
  const secondPlayed = await page.evaluate(
    () => window.__zeroPlayedUrls[window.__zeroPlayedUrls.length - 1],
  );
  assert.ok(secondPlayed.startsWith('/api/attachments/'));
  assert.notEqual(secondPlayed, firstPlayed, 'Turn 2 must have its own cached speech attachment');

  // 6. Click Turn 1's Listen button AFTER Turn 2 completes -> plays Turn 1's cached URL (not Turn 2's)
  const countBeforeReplay1 = await page.evaluate(() => window.__zeroPlayedUrls.length);
  await page.locator('.turn-actions .listen-button').first().click();
  await page.waitForFunction((prev) => (window.__zeroPlayedUrls || []).length > prev, countBeforeReplay1);
  const replayedTurn1 = await page.evaluate(
    () => window.__zeroPlayedUrls[window.__zeroPlayedUrls.length - 1],
  );
  assert.equal(replayedTurn1, firstPlayed, 'Turn 1 Listen must play Turn 1 cached audio, not Turn 2');

  // 7. Hold audio until the browser releases it. Only one section plays at once.
  await page.evaluate(() => { window.holdAudio = true; });
  const speaking = page.locator('#speech-stop', { hasText: 'Speaking' });
  async function playAnswer(message) {
    const previous = await page.evaluate(() => window.__zeroPlayedUrls.length);
    await input.fill(message);
    await page.locator('#send').click();
    await page.waitForFunction(n => window.__zeroPlayedUrls.length > n, previous);
    await speaking.waitFor();
    return page.evaluate(() => window.currentSound.__src);
  }
  async function paused(url) {
    await page.waitForFunction(expected => window.pausedUrl === expected, url);
    assert.equal(await page.locator('#speech-stop').isVisible(), false);
  }
  const lead = await playAnswer('Two parts');
  await page.evaluate(() => window.currentSound.dispatchEvent(new Event('ended')));
  await page.waitForFunction(first => window.currentSound.__src !== first, lead);
  const rest = await page.evaluate(() => window.currentSound.__src);
  await speaking.click();
  await paused(rest);
  await input.fill('Cancel in flight');
  await page.locator('#send').click();
  const preparing = page.locator('#speech-stop', { hasText: 'Synthesizing' });
  await preparing.waitFor();
  const stopReply = page.waitForResponse(response =>
    response.url().endsWith('/api/request') && response.request().postDataJSON().message === 'speech/stop');
  await preparing.click();
  assert.equal(await preparing.isVisible(), false);
  const stopped = await (await stopReply).json();
  assert.deepEqual([stopped.ok, stopped.stopped], [true, true], JSON.stringify(stopped));
  await writeFile(entry.resume, '');
  const beforeToggle = await playAnswer('Toggle');
  await quick.uncheck();
  await paused(beforeToggle);
  await page.waitForFunction(() => !document.querySelector('#details input[data-session-setting=auto_speak]').disabled);
  await page.locator('#settings-open').click();
  await page.locator('#settings-dialog[open]').waitFor();
  assert.equal(await detailsAutoSpeak.inputValue(), 'off');
  await page.locator('#settings-close').click();
  await quick.check();
  const beforeSend = await playAnswer('Send');
  const beforeMic = await playAnswer('Another');
  assert.equal(await page.evaluate(() => window.pausedUrl), beforeSend);
  await mic.click();
  await paused(beforeMic);
  await mic.click();
  await page.waitForFunction(() => !document.querySelector('.mic-button').disabled);
  const beforeSwitch = await playAnswer('Leave');
  await page.getByRole('button', { name: '+ New session', exact: true }).click();
  await paused(beforeSwitch);

  // A fast first answer can beat the new session's first subscription.
  await quick.check();
  await input.fill('New draft');
  await page.locator('#send').click();
  await page.getByText('New draft reply.', { exact: true }).waitFor();
  await speaking.waitFor({ timeout: 3500 });
  await speaking.click();
  assert.deepEqual(errors, []);
  assert.deepEqual(dialogs, []);
  console.log('Wave 5 browser voice dictation, Listen, Auto-speak, and media deliverables passed.');
} catch (error) {
  console.error('Page errors:', errors);
  console.error('Dialogs:', dialogs);
  await page.screenshot({ path: '/tmp/zero-web-voice-failure.png' });
  throw error;
} finally {
  await browser.close();
}
