/* Prompt box for permissions and questions (#ask). */

import { stopAutoSpeak } from "./auto_speak.js";
import { change } from "./api.js";
import { registry } from "./components.js";
import { $, el, diffBlock, queueDuringTurn, rowOf, state } from "./dom.js";
import { icon } from "./icons.js";
import { showProgress } from "./timeline.js";

export function drawAsk() {
  const box = $("ask");
  const row = rowOf(state.open);
  const ask = row && row.ask;
  const waiting = Boolean(ask) || row?.state === "waiting";
  if (state.turn && (waiting || !box.hidden)) {
    showProgress(state.turn, waiting);
  }
  // A session restore needs its saved route before composing. A streamed
  // turn also owns a Stop control here, even if the route read failed.
  $("composer").hidden = !state.newSession && (!state.open || Boolean(row?.workscheme)
    || (!state.runsWith && !state.turn));
  $("stop").hidden = waiting || (row?.state !== "running" && !state.turn);
  $("text").placeholder = waiting ? "Queue a separate message" : "Message";
  $("text").setAttribute("aria-label", $("text").placeholder);
  const busy = row?.state === "running" || Boolean(state.turn);
  const label = waiting || busy && queueDuringTurn(row) ? "Queue message" : "Send";
  $("send").title = busy && label === "Send" ? "Steer this turn" : label;
  if (!$("send").firstElementChild || $("send").textContent !== label) {
    $("send").replaceChildren(icon("send", 16), document.createTextNode(label));
  }
  if (!ask) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  if (box.dataset.ask === ask.id && !box.hidden) return;
  box.dataset.ask = ask.id;
  box.dataset.kind = ask.kind;
  box.dataset.tool = ask.tool || "";
  box.hidden = false;
  box.replaceChildren();
  const customAsk = registry.getAsk(ask.kind);
  if (customAsk) {
    customAsk(box, ask, { change, answer, state, el });
    return;
  }
  const trust = ask.kind === "workscheme_trust";
  const memory = ask.tool === "memory" && ask.about;
  const save = ask.tool === "workschemes" && ask.about;
  box.append(el("h2", null, trust ? "Review project orchestration" : memory ? "Review memory change"
    : save ? "Save orchestration" : ask.kind === "question" ? "Question" : "Permission"));
  if (!memory && !save) box.append(el("pre", "ask-action", ask.command || ask.tool || ""));
  if (ask.reason) box.append(el("div", trust ? "version-hash" : "ask-reason", ask.reason));
  if (ask.about && ask.about !== ask.reason) {
    box.append(memory ? diffBlock(ask.about) : el("pre", "ask-review", ask.about));
  }
  const choices = el("div", "choices");
  for (const choice of ask.choices || []) {
    const label = (ask.choice_labels || {})[choice] || choice;
    const button = el(
      "button",
      choice === (ask.choices || [])[0] ? "primary" : "",
      ask.kind === "question" ? `${choice}. ${label}` : label,
    );
    button.type = "button";
    button.addEventListener("click", () => answer(ask, { choice }));
    choices.append(button);
  }
  box.append(choices);
  if (trust) return;
  const words = el("form", "words");
  const input = el("input");
  input.placeholder = "Answer";
  input.setAttribute("aria-label", "Answer");
  const send = el("button", null, "Send");
  send.type = "submit";
  words.append(input, send);
  words.addEventListener("submit", (event) => {
    event.preventDefault();
    if (input.value.trim()) answer(ask, { text: input.value.trim() });
  });
  box.append(words);
}

export async function answer(ask, given) {
  const box = $("ask");
  for (const button of box.querySelectorAll("button")) button.disabled = true;
  try {
    stopAutoSpeak();
    await change("session/submit", {
      session: state.open,
      source: "web",
      reply_to: ask.id,
      text: given.text || given.choice,
      choice: given.choice,
    });
  } catch (error) {
    box.append(el("div", "error", error.message));
    for (const button of box.querySelectorAll("button")) button.disabled = false;
  }
}
