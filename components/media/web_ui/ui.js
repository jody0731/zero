/* Media component web UI: live composer Mic dictation and Listen playback. */

function encodeBase64(bytes) {
  let binary = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    binary += String.fromCharCode(...bytes.subarray(i, i + step));
  }
  return btoa(binary);
}

async function fetchJson(url, opts = {}) {
  const response = await fetch(url, {
    credentials: "same-origin",
    ...opts,
  });
  let body = {};
  try {
    body = await response.json();
  } catch {
    // Non-JSON error body.
  }
  if (!response.ok || body.ok === false) {
    const error = new Error(body.error || `HTTP ${response.status}`);
    error.draft = body.draft;
    throw error;
  }
  return body;
}

export function register(host) {
  const { el, state } = host.dom;
  const modelUtilities = host.api?.modelUtilities;

  let activeDictation = null;
  let micButton = null;
  let composerTextarea = null;
  let drafts;
  let checkVersion = 0;

  async function refreshMicAvailability() {
    const version = ++checkVersion;
    if (!micButton || activeDictation) return;
    if (!modelUtilities) return;
    const draft = state.newSession;
    const runs = state.runsWith || {};
    const model = draft?.model || runs.model || state.hello?.model || null;
    const sttSetting = draft?.stt_service || runs.stt_service || "auto";
    if (sttSetting === "off") {
      micButton.disabled = true;
      micButton.title = "Speech to text is off";
      return;
    }
    const reply = await modelUtilities(model);
    if (!reply || activeDictation || version !== checkVersion) return;
    const cap = reply.capabilities?.stt_service;
    if (!cap) return;
    const usable = sttSetting === "auto"
      ? Boolean(cap.auto_service)
      : (cap.services || []).some((svc) => svc.name === sttSetting && svc.available);
    micButton.disabled = !usable;
    micButton.title = usable ? "Dictate" : "Speech to text unavailable";
  }

  // A transcript owns exactly one range. Outside edits move the range. Editing
  // the words inside it takes them over and ends live replacement immediately.
  function rebase(dict, value = composerTextarea.value) {
    const previous = dict.previous;
    if (previous === value) return true;
    const limit = dict.editStart ?? Math.min(previous.length, value.length);
    let first = 0;
    while (first < limit && first < value.length && previous[first] === value[first]) first++;
    let last = previous.length;
    const shift = value.length - previous.length;
    while (last > first && last + shift > first && previous[last - 1] === value[last + shift - 1]) last--;
    dict.previous = value;
    dict.changed++;
    if (last <= dict.start && (first < dict.start || dict.start < dict.end)) {
      dict.start += shift;
      dict.end += shift;
    } else if (first < dict.end || (first < dict.start && last > dict.start)) {
      void stopDictation(true);
      return false;
    }
    return true;
  }

  function isOriginActive(dict) {
    return dict.draft ? state.newSession === dict.draft : !state.newSession && state.open === dict.session;
  }

  function applyDictationText(dict, transcript) {
    if (dict.cancelled) return;
    if (dict.composing) {
      dict.deferred = transcript;
      return;
    }
    const clean = transcript.trim();
    const visible = isOriginActive(dict);
    const field = composerTextarea;
    const value = visible ? field.value : drafts.readDraft(dict.session, dict.draft);
    if (!clean || !rebase(dict, value)) return;
    const { start, end } = dict;
    const before = value.slice(0, start);
    const after = value.slice(end);
    const text = (before && !/\s$/.test(before) ? " " : "") + clean
      + (after && !/^[\s.,!?:;)]/.test(after) ? " " : "");
    if (value.slice(start, end) === text) return;
    dict.end = start + text.length;
    dict.previous = before + text + after;
    if (!visible) {
      drafts.writeDraft(dict.session, dict.previous, dict.draft);
      return;
    }
    const { selectionStart, selectionEnd, selectionDirection, scrollTop } = field;
    const shift = text.length - (end - start);
    const map = index => index >= end ? index + shift : Math.min(index, start + text.length);
    field.setRangeText(text, start, end, "preserve");
    field.setSelectionRange(map(selectionStart), map(selectionEnd), selectionDirection);
    if (selectionEnd !== field.value.length) field.scrollTop = scrollTop;
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function updateButton(listening) {
    micButton.replaceChildren(host.dom.icon(listening ? "stop" : "mic", listening ? 18 : 19));
    micButton.title = listening ? "Stop dictation" : "Dictate";
    micButton.classList.toggle("recording", listening);
    micButton.setAttribute("aria-pressed", String(listening));
  }

  function fail(dict, error) {
    if (dict.cancelled) return;
    host.dom.notify(error.message || "Dictation stopped.");
    if (activeDictation === dict) void stopDictation(true);
  }

  function chunk(dict, message) {
    if (dict.cancelled || !message.pcm) return;
    const bytes = new Uint8Array(message.pcm);
    // Keep opening audio while the server connects, with a bounded queue
    // even if an upstream stops accepting data.
    if (dict.pendingBytes + bytes.length > 4 * 1024 * 1024) {
      fail(dict, new Error("Dictation stopped because the speech service fell behind."));
      return;
    }
    dict.pendingBytes += bytes.length;
    const seq = dict.seq++;
    const rate = Math.round(message.sampleRate || dict.audio.sampleRate);
    dict.sent = dict.sent.then(async () => {
      await dict.ready;
      if (dict.cancelled) return;
      await fetchJson(`/api/dictation/${dict.id}/chunk`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ seq, data: encodeBase64(bytes), sample_rate: rate }),
      });
    }).catch(error => fail(dict, error)).finally(() => { dict.pendingBytes -= bytes.length; });
  }

  async function capture(dict) {
    if (!navigator.mediaDevices?.getUserMedia || typeof AudioContext === "undefined") {
      throw new Error("Microphone capture is unavailable in this window.");
    }
    const audio = dict.audio = new AudioContext();
    const stream = navigator.mediaDevices.getUserMedia({ audio: true }).then(value => {
      if (dict.closing) value.getTracks().forEach(track => track.stop());
      else dict.stream = value;
    });
    await Promise.all([stream, audio.audioWorklet.addModule("/ui/components/media/mic_worklet.js")]);
    if (dict.closing) return;
    const source = dict.source = audio.createMediaStreamSource(dict.stream);
    const worklet = dict.worklet = new AudioWorkletNode(audio, "zero-mic-pcm");
    worklet.port.onmessage = ({ data }) => {
      if (data.flushed) dict.flushed?.();
      else chunk(dict, data);
    };
    source.connect(worklet);
    const gain = audio.createGain();
    gain.gain.value = 0;
    worklet.connect(gain);
    gain.connect(audio.destination);
  }

  async function connect(dict, payload) {
    const started = await fetchJson("/api/dictation", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    dict.id = encodeURIComponent(started.dictation_id);
    if (dict.closing) return;
    const events = dict.events = new EventSource(`/api/dictation/${dict.id}/events`);
    let finalized = "";
    // A new subscription replays finalized segments from the start.
    events.onopen = () => { finalized = ""; };
    const delta = final => event => {
      if (dict.closing) return;
      const segment = JSON.parse(event.data).text.trim();
      const text = [finalized, segment].filter(Boolean).join(" ");
      if (final) finalized = text;
      applyDictationText(dict, text);
    };
    events.addEventListener("interim", delta(false));
    events.addEventListener("final", delta(true));
    events.addEventListener("error", event => {
      if (!dict.closing && event.data) {
        const { error } = JSON.parse(event.data);
        if (error) fail(dict, new Error(error));
      }
    });
  }

  async function finish(dict) {
    try {
      dict.events?.close();
      dict.source?.disconnect();
      dict.stream?.getTracks().forEach(track => track.stop());
      const port = dict.worklet?.port;
      if (port?.postMessage && !dict.cancelled) {
        await new Promise(resolve => {
          const timer = setTimeout(() => {
            fail(dict, new Error("Microphone flush timed out. Review the draft."));
            resolve();
          }, 1000);
          dict.flushed = () => { clearTimeout(timer); resolve(); };
          port.postMessage("flush");
        });
      }
      if (port) port.onmessage = null;
      dict.worklet?.disconnect();
      await dict.audio?.close().catch(() => {});
      await dict.ready;
      await dict.sent;
      const action = dict.cancelled || !dict.seq ? "cancel" : "stop";
      const options = { method: "POST" };
      if (action === "stop") {
        options.headers = { "Content-Type": "application/json" };
        options.body = JSON.stringify({ allow_draft: !dict.sending });
      }
      const reply = await fetchJson(`/api/dictation/${dict.id}/${action}`, options);
      if (dict.cancelled) return false;
      // Send can join a Stop already in flight. A draft never commits it.
      if (reply.draft?.trim()) {
        applyDictationText(dict, reply.draft);
        if (dict.sending) host.dom.notify("Check the last words, then send again.");
        return false;
      }
      if (action !== "stop" || !reply.text?.trim() || dict.composing) {
        host.dom.notify("Dictation could not confirm the final text. Review the draft.");
        return false;
      }
      applyDictationText(dict, reply.text);
      return !dict.cancelled && isOriginActive(dict);
    } catch (error) {
      if (!dict.cancelled) {
        if (error.draft) applyDictationText(dict, error.draft);
        host.dom.notify(error.message);
      }
      return false;
    } finally {
      if (activeDictation === dict) {
        activeDictation = null;
        micButton.disabled = false;
        refreshMicAvailability();
      }
    }
  }

  function stopDictation(cancel = false) {
    const dict = activeDictation;
    if (!dict) return;
    if (cancel) dict.cancelled = true;
    if (!dict.closing) {
      dict.closing = true;
      micButton.disabled = true;
      updateButton(false);
      dict.done = finish(dict);
    }
    return dict.done;
  }

  function startDictation() {
    if (!composerTextarea || !micButton || micButton.disabled) return;
    if (activeDictation) return stopDictation();
    const draft = state.newSession;
    const runs = state.runsWith || {};
    const dict = activeDictation = {
      draft, session: state.open,
      previous: composerTextarea.value, changed: 0,
      start: composerTextarea.selectionEnd, end: composerTextarea.selectionEnd,
      sent: Promise.resolve(), pendingBytes: 0, seq: 0,
    };
    updateButton(true);
    const payload = dict.session && !draft ? { session: dict.session } : {
      model: draft?.model || runs.model, stt_service: draft?.stt_service || runs.stt_service,
    };
    const recording = capture(dict);
    dict.ready = connect(dict, payload);
    Promise.all([recording, dict.ready]).catch(error => fail(dict, error));
  }

  host.composer(ctx => {
    const { textarea, controls, beforeSend } = ctx;
    if (!controls || !textarea) return;
    drafts = ctx;
    composerTextarea = textarea;
    const button = micButton = el("button", "ghost mic-button");
    button.type = "button";
    button.setAttribute("aria-label", "Dictate");
    updateButton(false);
    button.addEventListener("click", startDictation);
    controls.append(button);
    textarea.addEventListener("beforeinput", () => {
      if (activeDictation) activeDictation.editStart = textarea.selectionStart;
    });
    textarea.addEventListener("input", () => {
      const dict = activeDictation;
      if (!dict || !isOriginActive(dict)) return;
      rebase(dict);
      dict.editStart = null;
    });
    textarea.addEventListener("compositionstart", () => {
      if (activeDictation) activeDictation.composing = true;
    });
    textarea.addEventListener("compositionend", () => {
      const dict = activeDictation;
      if (!dict) return;
      dict.composing = false;
      if (dict.deferred) applyDictationText(dict, dict.deferred);
      dict.deferred = null;
    });
    beforeSend(() => {
      const dict = activeDictation;
      if (!dict || !isOriginActive(dict)) return;
      dict.sending = true;
      const edits = dict.changed;
      return stopDictation().then(ok => {
        if (ok && edits !== dict.changed) host.dom.notify("Draft changed while transcribing. Review and send.");
        return ok && edits === dict.changed;
      });
    });
    refreshMicAvailability();
    window.addEventListener("zero:session-changed", () => {
      if (activeDictation && !isOriginActive(activeDictation)) void stopDictation();
      refreshMicAvailability();
    });
    window.addEventListener("pagehide", () => stopDictation(true));
  });

  host.command("/dictate", () => {
    startDictation();
    return true;
  });
}
