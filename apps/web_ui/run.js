/* A Python run has a durable event log, a result and sometimes a question.
 * The child session links open the actual conversations. */

import { actionButton, notify } from "./controls.js";
import { clock, copyText, el, rowOf, seconds, sessionTitle, stateWord } from "./dom.js";
import { entryType, fieldsOf, workschemeResult } from "./entries.js";
import { icon } from "./icons.js";
import { bindFold } from "./layout.js";

const labels = {
  parallel: "Parallel", branch: "Branch", step: "Python step", agent: "Start agent",
  run: "Continue agent", answer: "Answer agent", send: "Message", stop: "Stop agent",
  open: "Open board", read: "Read board", post: "Post to board", wait_post: "Wait for a post",
  observe: "Wait for agents", ask: "Ask a question",
};
const scopes = { user: "Global", project: "Project", builtin: "Built-in", inline: "Inline" };
const ended = new Set(["completed", "failed", "stopped"]);

function control(label, symbol, run) {
  const button = actionButton(label, async () => {
    button.disabled = true;
    try { await run(); }
    catch (error) { notify(error.message); }
    finally { button.disabled = false; }
  });
  button.prepend(icon(symbol, 15));
  return button;
}

function elapsed(start, end) {
  const duration = (Date.parse(end) - Date.parse(start)) / 1000;
  if (!Number.isFinite(duration) || duration < 0) return "";
  return duration < .1 ? "< 0.1 s" : seconds(duration);
}

function stepView(id, fields, hooks) {
  const key = fields.step_key;
  const item = el("li", "run-step");
  const fold = bindFold(el("details"), `step:${id}:${key}`);
  const line = el("summary");
  const label = el("span", "step-label");
  const stamp = el("span", "step-status");
  const details = el("div", "step-receipt");
  const time = el("span", "sub");
  const title = labels[fields.kind] || fields.kind;
  const branch = key.match(/\/branch(\d+)\//);
  if (branch) item.classList.add("in-parallel");
  line.append(label, stamp);
  details.append(time);
  fold.append(line, details);
  item.append(fold);
  let started;
  let finished;
  let agent;
  const child = fields.child_session_id;
  if (child) {
    agent = actionButton("", () => hooks.openSession(child), "ghost step-agent");
    agent.addEventListener("click", event => event.preventDefault());
    stamp.before(agent);
  }

  function update(record) {
    const data = fieldsOf(record);
    if (entryType(record) === "workschemes/step_started") {
      started = record;
      label.textContent = data.label ? `${title} · ${data.label}` : title;
    } else {
      finished = record;
      if (!started) label.textContent = title;
      const output = data.error ?? data.result;
      if (output != null) details.append(el("pre", data.error ? "error" : "", workschemeResult(output)));
    }
    if (branch) label.title = "Branch " + (Number(branch[1]) + 1);
    time.textContent = [started && clock(started.time), finished && clock(finished.time),
      "Step " + key].filter(Boolean).join(" · ");
  }

  function refresh(status) {
    const state = finished ? (fieldsOf(finished).error ? "failed" : "completed")
      : ended.has(status) ? "interrupted" : status === "waiting" && fields.kind === "ask"
        ? "waiting" : "running";
    if (item.dataset.state !== state) {
      item.dataset.state = state;
      stamp.textContent = state === "completed" ? elapsed(started?.time, finished.time) || "done" : state;
    }
    if (!agent) return;
    const row = rowOf(child);
    const title = row ? sessionTitle(row) : "Agent";
    agent.hidden = !row;
    if (agent.title !== title) {
      agent.title = title;
      agent.setAttribute("aria-label", "Open " + title);
      agent.replaceChildren(icon("chat", 15), el("span", null, title));
    }
  }
  return { item, update, refresh };
}

export function createRun(row, hooks) {
  const id = row.id;
  const root = el("article", "run-view");
  const header = el("header", "run-header");
  const summary = el("div", "run-summary");
  const status = el("span", "run-status");
  const kind = el("div", "run-kind");
  kind.append(icon("orchestration", 18), "Python run", status);
  summary.append(kind);
  const actions = el("div", "run-actions");
  header.append(summary, actions);
  const from = row.started_by === "zero" && rowOf(row.parent);
  if (from) {
    const owner = actionButton("From " + sessionTitle(from), () => hooks.openSession(from.id), "ghost run-owner");
    owner.prepend(icon("back", 14));
    summary.append(owner);
  }
  const meta = bindFold(el("details", "run-inputs"), "inputs:" + id);
  const description = el("summary");
  meta.append(description);
  const result = el("div", "run-result");
  result.hidden = true;
  const log = el("section", "run-log");
  const count = el("h3");
  const steps = el("ol");
  log.append(count, steps);
  root.append(header, result, log, meta);
  let end;
  let output;
  let archive;
  let current;
  let stepCount = 0;
  const rows = new Map();

  function refresh(next) {
    const data = next.workscheme;
    const word = end?.outcome || stateWord(next);
    if (word !== current || archive !== next.archived) {
      current = word;
      archive = next.archived;
      header.dataset.state = word;
      status.textContent = word;
      const action = ended.has(word)
        ? control(archive ? "Restore branch" : "Archive branch", "archive", () => hooks.archiveBranch(next))
        : control("Stop run", "stop", () => hooks.stopSession(id));
      action.disabled = word === "stopping";
      actions.replaceChildren(action);
    }
    const receipt = end || data;
    const text = [scopes[data.scope] || data.scope, "Run details", seconds(receipt.elapsed_seconds)]
      .filter(Boolean).join(" · ");
    if (description.textContent !== text) description.textContent = text;
    if (ended.has(word) && !output && (receipt.error || receipt.result != null)) {
      const value = workschemeResult(receipt.error || receipt.result);
      const title = el("h3", null, receipt.error ? "Error" : "Result");
      const copy = control("Copy", "copy", async () => {
        await copyText(value);
        notify("Copied");
      });
      copy.setAttribute("aria-label", "Copy result");
      title.append(copy);
      output = el("pre", "workscheme-output", value);
      output.tabIndex = 0;
      result.append(title, output);
      result.hidden = false;
    }
    for (const step of rows.values()) step.refresh(word);
  }

  function append(record) {
    const type = entryType(record);
    const fields = fieldsOf(record);
    switch (type) {
      case "workschemes/started":
        meta.append(el("pre", null, workschemeResult(fields.args || {})),
          el("code", null, "SHA-256 " + fields.sha256));
        break;
      case "workschemes/step_started":
      case "workschemes/step_completed": {
        // Branch bookkeeping surrounds the meaningful work in each lane.
        if (fields.kind === "branch" && !fields.error) return;
        if (!rows.has(fields.step_key)) {
          const step = stepView(id, fields, hooks);
          rows.set(fields.step_key, step);
          step.item.dataset.seq = record.seq;
          steps.append(step.item);
          stepCount++;
        }
        const step = rows.get(fields.step_key);
        step.update(record);
        step.refresh(current);
        break;
      }
      case "sessions/answer":
        if (fields.kind === "question") {
          const answer = el("li", "run-answer");
          answer.append(el("strong", null, fields.question_text), el("p", null, fields.text || fields.choice));
          steps.append(answer);
        }
        break;
      case "workschemes/restarted":
        steps.append(el("li", "run-note", "Restart " + fields.generation));
        break;
      case "workschemes/stopping":
        steps.append(el("li", "run-note", "Stop requested"));
        break;
      case "workschemes/ended":
        end = fields;
        refresh(rowOf(id) || row);
        break;
      default: return;
    }
    log.hidden = !steps.childElementCount;
    count.textContent = "Run log" + (stepCount ? " · " + stepCount : "");
  }
  root.refresh = refresh;
  root.record = append;
  log.hidden = true;
  refresh(row);
  return root;
}
