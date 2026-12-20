/* Isolated previews. Only the operating system's own window receives sign-in input. */

export function register(host) {
  const { state, el, rowOf, icon } = host.dom;
  const { change, look } = host.api;
  let observation;
  let view;
  let choice;
  let timer;

  function handoff(session, ask) {
    const area = el("div", "sign-in-handoff");
    const focus = el("button", null, "Go to private window");
    focus.type = "button";
    focus.dataset.native = "handoff";
    const note = el("span", "sub");
    note.setAttribute("role", "status");
    focus.addEventListener("click", async () => {
      focus.disabled = true;
      note.textContent = "";
      try {
        const { focused } = await change("computer/focus_sign_in", { session, ask: ask.id });
        if (!focused) note.textContent = "Switch to the sign-in window on your desktop.";
      } catch (error) {
        note.textContent = error.message;
      } finally {
        focus.disabled = false;
      }
    });
    area.append(focus, note);
    return area;
  }

  function signIn(box, ask) {
    const session = state.open;
    box.append(el("h2", null, ask.about || "Private sign-in"));
    if (ask.why) box.append(el("p", "private-instructions", ask.why));
    box.append(el(
      "p",
      null,
      "Screen capture and automated input are paused while you sign in. "
        + "Nothing typed during this pause is recorded.",
    ), handoff(session, ask));
    const words = el("div", "words");
    const done = el("button", "primary", "Done signing in");
    const cancel = el("button", null, "Cancel");
    done.type = cancel.type = "button";

    async function submit(cancelled) {
      done.disabled = cancel.disabled = true;
      box.querySelector(".error")?.remove();
      try {
        await change("computer/sign_in_done", { session, ask: ask.id, cancel: cancelled });
      } catch (error) {
        box.append(el("div", "error", error.message));
        done.disabled = cancel.disabled = false;
      }
    }
    done.addEventListener("click", () => submit(false));
    cancel.addEventListener("click", () => submit(true));
    words.append(done, cancel);
    box.append(words);
  }

  host.ask("sign_in", signIn);

  function pause() {
    const ask = rowOf(state.open)?.ask;
    return ask?.kind === "sign_in" ? ask : null;
  }

  function suspend() {
    clearTimeout(timer);
    view?.image?.removeAttribute("src");
    view?.root.replaceChildren();
    view = null;
  }

  async function status(target) {
    const { session } = target;
    try {
      const data = await look("computer/status", { session });
      if (observation !== target || state.open !== session || pause()) return;
      const row = data.sessions.find((item) => item.session === session);
      target.surfaces = data.paused.includes(session) ? []
        : ["browser", "virtual"].filter((name) => row?.[name]);
      if (!target.surfaces.includes(choice)) choice = target.surfaces[0];
      host.refreshPanels();
    } catch {
      // A reconnect or the next computer action will request a fresh status.
    }
  }

  function available() {
    const session = state.open;
    const row = rowOf(session);
    if (!row || state.asleep || pause()) {
      observation = null;
      choice = null;
      return Boolean(row && pause());
    }
    // One initial read also finds live surfaces whose tool calls have compacted.
    const last = state.records.at(-1);
    const tools = ["browser", "desktop"];
    const action = last && (tools.includes(host.entries.field(last, "tool"))
      || host.entries.toolCalls(last).some((call) => tools.includes(host.entries.callName(call))));
    const previous = observation?.session === session ? observation : null;
    const seq = action ? last.seq : previous?.seq;
    if (!previous || previous.seq !== seq || previous.state !== row.state) {
      if (!previous) choice = null;
      observation = { session, seq, state: row.state, surfaces: previous?.surfaces || [] };
      status(observation);
    }
    return observation.surfaces.length > 0;
  }

  async function sample(target) {
    const { session, image, surface, label, mode, refresh } = target;
    refresh.disabled = true;
    clearTimeout(timer);
    try {
      const { frame } = await look("computer/preview", {
        session, surface, size: mode === "stage" ? 1600 : 720,
      });
      if (view !== target || session !== state.open || pause()) return;
      if (frame) {
        image.src = "data:image/jpeg;base64," + frame.jpeg;
        image.hidden = false;
        label.textContent = (target.running ? "Live" : "Snapshot") + " · "
          + frame.width + " × " + frame.height;
      } else {
        label.textContent = image.hidden ? "Waiting for a frame…" : "Last frame · worker busy";
        if (!target.running || image.hidden) status(observation);
      }
    } catch (error) {
      if (view !== target) return;
      image.removeAttribute("src");
      image.hidden = true;
      label.textContent = error.message;
    } finally {
      refresh.disabled = false;
      if (target === view && target.running && session === state.open && !pause()) {
        timer = setTimeout(() => sample(target), 650);
      }
    }
  }

  function render(_, mode) {
    const session = state.open;
    const ask = pause();
    const running = rowOf(session)?.state === "running";
    const key = JSON.stringify([session, mode, ask?.id, choice, observation?.surfaces, running]);
    if (view?.key === key) return view.root;
    suspend();
    const root = el("div", "desktop-view");
    view = { root, key, mode, session, running };
    if (ask) {
      const box = el("div", "private-window");
      box.append(icon("desktop", 42));
      if (mode === "stage") signIn(box, ask);
      else box.append(el("h2", null, "Capture paused"),
        el("p", "sub", "Sign in on your desktop, then return to the conversation."),
        handoff(session, ask));
      root.append(box);
      return root;
    }
    const toolbar = el("div", "desktop-toolbar");
    for (const id of observation.surfaces) {
      const button = el("button", "ghost", id === "browser" ? "Browser" : "Virtual desktop");
      button.setAttribute("aria-pressed", String(id === choice));
      button.addEventListener("click", () => { choice = id; host.refreshPanels(); });
      toolbar.append(button);
    }
    const label = el("span", "sub", "Connecting…");
    const refresh = el("button", "ghost");
    refresh.append(icon("refresh", 16));
    refresh.setAttribute("aria-label", "Refresh preview");
    toolbar.append(label, refresh);
    const image = el("img", "desktop-image");
    image.alt = choice === "browser" ? "Isolated browser" : "Virtual desktop";
    image.hidden = true;
    root.append(toolbar, image);
    const target = Object.assign(view, { surface: choice, image, label, refresh });
    refresh.addEventListener("click", () => sample(target));
    sample(target);
    return root;
  }

  host.registerPanel({
    id: "desktop", label: "Desktop", order: 40, supportsStage: true,
    available, badge: () => pause() ? "!" : "●", render, suspend,
  });
}
