/* A single output stream serves every checkout in this document. Keys and
 * resize events use the same authenticated request path as the rest of the UI. */
import { change, newId } from "./api.js";
import { el } from "./dom.js";

const page = newId();
const terminals = new Map();
const active = () => [...terminals.values()].filter(view => view.epoch && !view.ended);
const windowBytes = 256 * 1024;
let subscription;

function command(view, action, fields = {}) {
  return change(action, {
    document: page, terminal: view.id, epoch: view.epoch, ...fields,
  });
}

function subscribe() {
  subscription?.abort();
  subscription = null;
  if (active().length) {
    subscription = new AbortController();
    listen(subscription);
  }
}

async function retire(view) {
  const id = newId();
  for (const delay of [0, 200, 800]) {
    if (delay) await new Promise(resolve => setTimeout(resolve, delay));
    try {
      await command(view, "terminal/close", { id });
      return;
    } catch {
      // Even if the connection is gone, the removed subscription expires.
    }
  }
}

function close(view) {
  if (view.ended) return;
  view.ended = true;
  if (view.epoch) {
    subscribe();
    retire(view);
  }
}

function release(session) {
  const view = terminals.get(session);
  if (!view) return;
  terminals.delete(session);
  close(view);
  view.observer.disconnect();
  view.terminal.dispose();
  view.frame.remove();
}

function end(view, message) {
  if (view.ended) return;
  close(view);
  view.frame.dataset.exited = "true";
  view.terminal.options.disableStdin = true;
  view.terminal.writeln("\r\n" + message);
  view.observer.disconnect();
  const history = [...terminals.values()].filter(item => item.ended && item !== view);
  for (const old of history.slice(0, Math.max(0, history.length - 7))) release(old.session);
}

// Coalesce acknowledgements, rapid resizes and adjacent keystrokes. A
// slow shell has a finite input budget even if a user pastes a large file.
async function flush(view) {
  if (view.sending || !view.epoch || view.ended) return;
  view.sending = true;
  try {
    while (!view.ended) {
      if (view.rendered > view.ack) {
        const offset = view.rendered;
        await command(view, "terminal/ack", { offset });
        view.ack = offset;
      } else if (view.resize) {
        const size = view.resize;
        view.resize = null;
        await command(view, "terminal/resize", size);
      } else if (view.input.length) {
        const bytes = view.input.slice(0, 16384);
        view.input = view.input.slice(bytes.length);
        await command(view, "terminal/input", { data: btoa(String.fromCharCode(...bytes)) });
      } else break;
    }
  } catch (error) {
    end(view, error.message);
  } finally {
    view.sending = false;
  }
}

function enqueue(view, bytes) {
  if (bytes.length + view.input.length > windowBytes) {
    view.terminal.writeln("\r\nInput exceeds 256 KiB. Paste a smaller selection.");
    return;
  }
  const combined = new Uint8Array(view.input.length + bytes.length);
  combined.set(view.input);
  combined.set(bytes, view.input.length);
  view.input = combined;
  flush(view);
}

function receive(frame) {
  if (frame.kind === "ping") return;
  const view = active().find(item => item.id === frame.terminal);
  if (!view || view.epoch !== frame.epoch) return;
  if (frame.kind === "expired") return end(view, "The server restarted. Open a new shell.");
  if (frame.seq <= view.seq) return;
  if (frame.seq !== view.seq + 1) return end(view, "Output interrupted. Reopen this terminal.");
  view.seq = frame.seq;
  if (frame.kind === "exit") return end(view, frame.error || `Process exited (${frame.code}).`);
  const bytes = Uint8Array.from(atob(frame.data), char => char.charCodeAt(0));
  view.terminal.write(bytes, () => {
    view.rendered = frame.offset;
    flush(view);
  });
}

async function listen(controller) {
  let disconnected;
  while (!controller.signal.aborted) {
    try {
      const positions = Object.fromEntries(active().map(view => [view.id, { epoch: view.epoch, seq: view.seq }]));
      const response = await fetch("/api/terminals", {
        method: "POST", headers: { "Content-Type": "application/json" },
        credentials: "same-origin", signal: controller.signal,
        body: JSON.stringify({ document: page, positions }),
      });
      if (!response.ok) throw new Error("Terminal unavailable.");
      let buffer = "";
      for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
        buffer += chunk;
        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) !== -1) {
          const packet = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          const data = packet.split("\n").find(line => line.startsWith("data: "));
          if (packet.startsWith("event: error")) throw new Error("Terminal unavailable.");
          if (controller !== subscription) return;
          if (data) {
            disconnected = null;
            receive(JSON.parse(data.slice(6)));
          }
        }
      }
    } catch {
      if (controller.signal.aborted) break;
    }
    if (controller.signal.aborted) break;
    disconnected ??= Date.now();
    if (Date.now() - disconnected > 12000) {
      active().forEach(view => end(view, "Terminal disconnected. Reopen to start a shell."));
      break;
    }
    await new Promise(resolve => setTimeout(resolve, 300));
  }
}

function fit(view) {
  if (view.frame.isConnected && view.frame.clientWidth >= 50 && view.frame.clientHeight >= 40) {
    view.sizer.fit();
  }
}

async function open(button, slot) {
  const { session, directory } = slot.dataset;
  if (!session || !directory || button.disabled) return;
  button.disabled = true;
  release(session);
  try {
    const { Terminal, FitAddon } = await import("./xterm.js");
    if (!slot.isConnected) return;
    const frame = el("div", "native-terminal");
    const terminal = new Terminal({
      cursorBlink: true, scrollback: 4000, fontSize: 13,
      fontFamily: '"DM Mono", "SFMono-Regular", Consolas, monospace',
      theme: { background: "#191b20", foreground: "#f1ede4", cursor: "#ff7a58" },
    });
    terminal.attachCustomKeyEventHandler(event =>
      !((event.ctrlKey || event.metaKey) && event.shiftKey && event.key === "Enter"));
    const sizer = new FitAddon();
    terminal.loadAddon(sizer);
    const view = { id: newId(), session, directory, frame, terminal, sizer,
      seq: 0, rendered: 0, ack: 0, input: new Uint8Array() };
    view.observer = new ResizeObserver(() => fit(view));
    terminals.set(session, view);
    slot.replaceChildren(frame);
    terminal.open(frame);
    fit(view);
    terminal.onData(data => enqueue(view, new TextEncoder().encode(data)));
    terminal.onBinary(data => enqueue(view, Uint8Array.from(data, char => char.charCodeAt(0))));
    terminal.onResize(({ cols, rows }) => {
      view.resize = { cols, rows };
      flush(view);
    });
    view.observer.observe(frame);
    terminal.focus();
    const result = await command(view, "terminal/open", {
      session, directory, cols: terminal.cols, rows: terminal.rows,
    });
    view.epoch = result.epoch;
    if (terminals.get(session) !== view) {
      retire(view);
      return;
    }
    subscribe();
    flush(view);
  } catch (error) {
    if (terminals.get(session)?.frame.parentNode === slot) end(terminals.get(session), error.message);
    else slot.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

export function terminalPane(session, directory) {
  const box = el("section", "terminal-section");
  const heading = el("h2", null, "Host terminal");
  const create = el("button", "", "Open terminal");
  create.type = "button";
  create.dataset.native = "terminal";
  const end = el("button", "", "Close terminal");
  end.dataset.native = "end-terminal";
  end.type = "button";
  heading.append(create, end);
  const slot = el("div");
  slot.id = "terminal-slot";
  slot.dataset.session = session;
  slot.dataset.directory = directory;
  const detail = el("div", "terminal-path sub", directory);
  detail.append(el("span", null, "Your shell uses your filesystem and network access, independently of the agent."));
  box.append(heading, detail, slot);
  create.addEventListener("click", event => { if (event.isTrusted) open(create, slot); });
  end.addEventListener("click", () => release(session));
  const view = terminals.get(session);
  if (view && view.directory !== directory) release(session);
  else if (view) slot.replaceChildren(view.frame);
  return box;
}

window.addEventListener("scalechange", () => requestAnimationFrame(() => terminals.forEach(fit)));
window.addEventListener("pagehide", () => Array.from(terminals.keys()).forEach(release));
