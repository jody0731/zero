/* Only live replies drive automatic playback. Listen owns its own audio. */

import { change } from "./api.js";
import { notify } from "./controls.js";
import { $, state } from "./dom.js";

let active = null;
let interruptedThrough = 0;

function paint() {
  const stop = $("speech-stop");
  stop.hidden = !active;
  if (active) stop.textContent = active.speaking ? "Speaking · Stop" : "Synthesizing · Stop";
}

function clear() {
  if (!active) return;
  const audio = active.audio;
  active = null;
  if (audio) {
    audio.pause();
    audio.removeAttribute("src");
  }
  paint();
}

function cancel(session, reply) {
  change("speech/stop", { session, reply_entry_id: reply }).catch(error => {
    if (state.open === session) notify("Playback stopped. " + error.message);
  });
}

export function stopAutoSpeak() {
  // A new submission or the mic may beat the old turn's preparing event.
  interruptedThrough = Math.max(interruptedThrough, state.lastSeq || 0, active?.turn || 0);
  if (active && !active.done) cancel(active.session, active.reply);
  clear();
}

export function leaveSpeechSession() {
  // Leaving closes this page's watch even before preparing arrives.
  // Only an explicit Stop should cancel another page's playback.
  clear();
  interruptedThrough = 0;
}

function next() {
  if (active.audio) return;
  const id = active.queue.shift();
  if (!id) {
    if (active.done) clear();
    else paint();
    return;
  }
  const url = "/api/attachments/" + encodeURIComponent(id)
    + "?session=" + encodeURIComponent(active.session);
  const audio = active.audio = new Audio(url);
  const failed = () => {
    if (active?.audio !== audio) return;
    stopAutoSpeak();
    notify("Couldn’t play this answer automatically. Use Listen to try again.");
  };
  audio.addEventListener("error", failed);
  audio.addEventListener("ended", () => {
    if (active?.audio !== audio) return;
    active.audio = null;
    active.speaking = false;
    next();
  });
  audio.play().then(() => {
    if (active?.audio === audio) {
      active.speaking = true;
      paint();
    }
  }, failed);
}

export function speechEvent({ phase, turn_seq: turn, reply_entry_id: reply, attachment_id: id, error }) {
  if (phase === "preparing") {
    if (turn <= interruptedThrough || state.runsWith?.auto_speak !== "on"
        || document.querySelector(".mic-button.recording")) {
      cancel(state.open, reply);
      return;
    }
    clear();
    active = { session: state.open, reply, turn, queue: [] };
    paint();
    return;
  }
  if (!active || reply !== active.reply) return;
  if (phase === "stopped" || phase === "failed") {
    clear();
    if (error) notify(error);
    return;
  }
  if (phase === "audio") active.queue.push(id);
  if (phase === "finished") active.done = true;
  next();
}

export function initSpeech() {
  $("speech-stop").addEventListener("click", stopAutoSpeak);
  document.addEventListener("click", event => {
    if (event.target.closest(".mic-button, .listen-button")) stopAutoSpeak();
  }, true);
}
