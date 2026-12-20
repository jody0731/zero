"""The web UI's page (apps/web_ui/): it sends only the protocol's messages,
runs nothing its CSP would block, builds no node from HTML, and its native ES
modules parse Markdown and Protocol 8 entries honestly."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from core import entries
from protocol.messages import MESSAGES
from server import replies
from sessions.log import Log

ROOT = Path(__file__).resolve().parents[3]
WEB_UI = ROOT / "apps" / "web_ui"


def js_files():
    files = sorted(WEB_UI.rglob("*.js"))
    assert len(files) >= 2
    return files


def component_js_files():
    return sorted((ROOT / "components").glob("*/web_ui/*.js"))


def component_ui_modules():
    return sorted((ROOT / "components").glob("*/web_ui/ui.js"))


def all_js_files():
    return [*js_files(), *component_js_files()]


def test_the_page_sends_only_the_protocols_messages():
    combined = "\n".join(path.read_text() for path in all_js_files())
    # Every first argument passed to look(...) or change(...) across all ES modules
    sent = set()
    for match in re.finditer(r'\b(?:look|change)\(\s*([^,)]+)', combined):
        sent |= set(re.findall(r'"([a-z_/]+)"', match.group(1)))
    assert sent and sent <= set(MESSAGES), sent - set(MESSAGES)
    assert "session/unarchive" in sent and "session/archive" in sent
    # It knows no mode, no choice and no model by name: the server says them
    for name in ("bypassPermissions", "auto+", "acceptEdits", "deepseek"):
        assert name not in combined


def test_component_web_ui_uses_js_only_and_zero_cross_tree_imports():
    files = component_js_files()
    ui_files = component_ui_modules()
    assert {path.parents[1].name for path in ui_files} == {
        "attachments", "boards", "computer_use", "context", "credentials", "jobs", "media", "model",
        "permissions", "worktrees",
    }
    assert set(files) == set(ui_files) | {ROOT / "components" / "media" / "web_ui" / "mic_worklet.js"}
    assert not list((ROOT / "components").glob("*/web_ui/*.mjs"))
    import_re = re.compile(r'^\s*(?:import|export)\b[^;]*\bfrom\s+["\']', re.M)
    for path in files:
        text = path.read_text()
        assert not import_re.search(text), path
    for path in ui_files:
        text = path.read_text()
        assert "export function register(" in text, path


def test_nothing_the_pages_policy_would_block():
    page = (WEB_UI / "index.html").read_text()
    # Native ES module entry; no inline handler or style
    assert '<script type="module" src="/ui/app.js"></script>' in page
    for script in re.findall(r"<script\b[^>]*>(.*?)</script>", page, re.S):
        assert script.strip() == ""
    assert not re.search(r"\son[a-z]+=", page)
    assert " style=" not in page
    for name in re.findall(r'(?:src|href)="/ui/([^"]+)"', page):
        assert (WEB_UI / name).is_file(), name


def test_no_node_is_built_from_html():
    for path in all_js_files():
        text = path.read_text()
        assert "innerHTML" not in text and "insertAdjacentHTML" not in text, path.name
        assert "eval(" not in text and "new Function" not in text, path.name


TIMELINE_DOM = r"""
class Node {
  children = [];
  listeners = new Map();
  dataset = {};
  style = { setProperty(key, value) { this[key] = value; } };
  className = '';
  textContent = '';
  scrollHeight = 0;
  scrollTop = 0;
  clientHeight = 0;
  classList = {
    contains: name => this.className.split(' ').includes(name),
    toggle: (name, enabled) => {
      const classes = new Set(this.className.split(' '));
      if (enabled) classes.add(name);
      else classes.delete(name);
      this.className = [...classes].join(' ');
    },
    add: name => this.classList.toggle(name, true),
    remove: (...names) => names.forEach(name => this.classList.toggle(name, false)),
  };
  get firstElementChild() { return this.children[0] ?? null; }
  get lastElementChild() { return this.children.at(-1) ?? null; }
  get previousElementSibling() {
    return this.parentNode?.children[this.parentNode.children.indexOf(this) - 1] ?? null;
  }
  get isConnected() { return !!this.parentNode; }
  get parentElement() { return this.parentNode ?? null; }
  addEventListener(name, listener) { this.listeners.set(name, listener); }
  fire(name) { return this.listeners.get(name)?.(); }
  setAttribute(key, value) { this[key] = String(value); }
  removeAttribute(name) { delete this[name]; }
  scrollIntoView() { this.revealed = true; }
  append(...children) {
    for (const child of children) {
      child.remove();
      this.children.push(child);
      child.parentNode = this;
    }
  }
  replaceChildren(...children) {
    this.children.forEach(child => { child.parentNode = null; });
    this.children = [];
    this.append(...children);
  }
  insertBefore(child, before) {
    child.remove();
    const index = before ? this.children.indexOf(before) : this.children.length;
    this.children.splice(index, 0, child);
    child.parentNode = this;
  }
  replaceWith(child) {
    this.parentNode.insertBefore(child, this);
    this.remove();
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
    this.parentNode = null;
  }
  querySelector(selector) {
    const section = selector.match(/^\[data-section="([^"]+)"\]$/)?.[1];
    for (const child of this.children) {
      if (section && child.dataset.section === section) return child;
      if (selector[0] === '.' && child.classList.contains(selector.slice(1))) return child;
      if (selector[0] === '#' && child.id === selector.slice(1)) return child;
      const descendant = child.querySelector(selector);
      if (descendant) return descendant;
    }
    return null;
  }
}

const timeline = new Node();
const follow = new Node();
const nodes = new Map([['timeline', timeline], ['follow', follow]]);
globalThis.document = {
  createElement: () => new Node(),
  createElementNS: () => new Node(),
  createTextNode: text => Object.assign(new Node(), { textContent: text }),
  getElementById: id => nodes.get(id) || timeline.querySelector('#' + id),
};
"""


def test_desktop_recovery_replays_once_with_the_same_request_and_never_retries_a_refusal():
    run_web_script("""
let restored = 0;
globalThis.window = globalThis;
globalThis.zeroDesktop = { recover: async () => { restored++; } };
const sent = [];
globalThis.fetch = async (url, options) => {
  sent.push(JSON.parse(options.body));
  if (sent.length === 2) return { ok: true, json: async () => ({ ok: true }) };
  if (sent.length === 5) return { ok: false, status: 403, json: async () => ({ error: "denied" }) };
  throw new TypeError("Failed to fetch");
};
await change("session/send", { text: "one draft" });
assert.ok(sent[0].id);
assert.deepEqual(sent[1], sent[0]);
await assert.rejects(change("session/send", { text: "other draft" }), /Failed to fetch/);
assert.deepEqual(sent[3], sent[2]);
assert.notEqual(sent[0].id, sent[2].id);
await assert.rejects(look("server/hello"), /denied/);
assert.equal(sent.length, 5);
assert.equal(restored, 2);
""")


def run_web_script(body):
    root = WEB_UI.resolve().as_uri()
    imports = f"""
import assert from 'node:assert/strict';
import {{ $, state }} from '{root}/dom.js';
import {{ change, look, modelCapabilities }} from '{root}/api.js';
import {{ actionButton, actionForm, inputField }} from '{root}/controls.js';
import {{ drawAsk }} from '{root}/ask.js';
import {{ addComposerAttachment, browserCommands, checkDeliveries, drawCommands,
  getComposerAttachments, initComposer, pendingNewDraft, readComposerDraft,
  restoreComposerDraft, runCommand, send }} from '{root}/composer.js';
import {{ addRecord, applyDraftDelta, drawDraft, finishProgress, initTimeline }}
  from '{root}/timeline.js';
const composerUrl = '{root}/composer.js';
"""
    result = subprocess.run(["node", "--input-type=module", "-e", imports + TIMELINE_DOM + body],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("closed, label", [("unknown", "Outcome unknown"), ("not_started", "Not run")])
def test_web_timeline_finishes_a_parked_call_from_its_terminal_entry(tmp_path, closed, label):
    log = Log(tmp_path / "session.jsonl")
    call = entries.make("tool_call", id="c1", fields={"call_id": "c1", "name": "read_file", "arguments": "{}"})
    assistant = log.append("assistant", step=1, entries=(call,))
    ask = log.append("ask", ask="ask-1", step=1, call="c1", tool="read_file")
    result = entries.make("tool_result", id="result", origin="tool",
                          links=(entries.Link("answers", "c1"),),
                          fields={"ran": False, "closed": closed, "result": "The call was closed."})
    end = log.append("turn_end", outcome="failed", entries=(result,))
    projected = replies.records((assistant, ask, end))
    run_web_script(f"""
const [assistant, ask, end] = {json.dumps(projected)};
addRecord(assistant, false);
const fold = state.calls.get('c1');
assert.equal(fold.querySelector('.body').textContent, 'In progress');
addRecord(ask, false);
assert.equal(state.turn.summary.textContent, 'Waiting for you');
addRecord(end, false);
assert.equal(timeline.querySelector('.call'), fold);
assert.equal(fold.querySelector('.body').textContent, {json.dumps(label)});
assert.equal(fold.children.at(-1).textContent, 'The call was closed.');
assert.equal(state.calls.size, 0);
""")


def test_web_timeline_appends_character_deltas_and_adopts_the_draft_in_place(tmp_path):
    log = Log(tmp_path / "session.jsonl")
    text = entries.make("text", fields={"text": "🐈 Prefix tail"})
    assistant = log.append("assistant", step=1, entries=(text,))
    run_web_script(f"""
drawDraft({{ step: 1, text: '🐈 Prefix', reasoning: 1, calls: [] }});
const node = document.getElementById('draft');
const parent = node.parentNode;
const body = node.querySelector('.reply');
const append = {{ step: 1, offset: 8, delta: ' tail', reasoning: 5, calls: ['read_file'] }};
applyDraftDelta({{ ...append, step: 2 }});
applyDraftDelta({{ ...append, offset: 9 }});
assert.equal(body.sourceText, '🐈 Prefix');
applyDraftDelta(append);
applyDraftDelta(append);
applyDraftDelta({{ ...append, offset: 13, delta: '', reasoning: 6 }});
assert.equal(state.draft.text, '🐈 Prefix tail');
assert.equal(state.draft.reasoning, 6);
assert.deepEqual(state.draft.calls, ['read_file']);
assert.equal(body.sourceText, '🐈 Prefix tail');
assert.equal(document.getElementById('draft'), node);

addRecord({json.dumps(replies.record(assistant))});
assert.equal(document.getElementById('draft'), null);
assert.equal(state.draft, null);
assert.equal(node.parentNode, parent);
assert.equal(parent.firstElementChild, node);
assert.equal(node.querySelector('.reply'), body);
applyDraftDelta({{ step: 2, offset: 0, delta: 'new step', reasoning: 0, calls: [] }});
assert.equal(state.draft.text, 'new step');
""")


COMPOSER_DOM = r"""
for (const id of ['ask', 'commands', 'composer', 'composer-attachments',
                  'draft-status', 'frame', 'send', 'stop', 'text']) {
  nodes.set(id, Object.assign(new Node(), { value: '', hidden: true, disabled: false }));
}
const queuePreference = { name: 'queue_messages', value: false };
state.settings = [queuePreference];
globalThis.window = { addEventListener() {}, setTimeout() {} };
document.querySelectorAll = () => [];
document.createElementNS = () => new Node();
document.body = new Node();
globalThis.getComputedStyle = () => ({ paddingTop: '0', paddingBottom: '0', lineHeight: '1' });
const storage = new Map();
globalThis.localStorage = globalThis.sessionStorage = {
  setItem: (key, value) => storage.set(key, value),
  getItem: key => storage.get(key) ?? null,
  removeItem: key => storage.delete(key),
};
const alerts = [];
document.body.append = node => {
  assert.ok(node.classList.contains('notification'));
  alerts.push(node.firstElementChild.textContent);
};
const requests = [];
const waiting = {
  ok: true, thinking_effort: { values: ['high'], exhaustive: true },
};
function mockFetch(replyFor, catalog = () => ({ ok: true, skills: [] })) {
  globalThis.fetch = async (_, options) => {
    const payload = JSON.parse(options.body);
    if (payload.message === 'skills/list') return Response.json(await catalog(payload));
    requests.push(payload);
    const reply = await replyFor(payload);
    return reply instanceof Response ? reply : Response.json(reply);
  };
}
function type(text) {
  $('text').value = text;
  $('text').fire('input');
}
function attach(id) {
  addComposerAttachment(state.open || '__new__', { attachment_id: id });
}
function attached(session = state.open) {
  return getComposerAttachments(session).map(item => item.attachment_id);
}
const tick = () => new Promise(resolve => setImmediate(resolve));
const pendingSends = () => JSON.parse(sessionStorage.getItem('zero.pendingSends') || '[]');
let reloads = 0;
async function reloadComposer() {
  state.composerDrafts.clear();
  state.composerAttachments.clear();
  state.submissions = new Map(JSON.parse(sessionStorage.getItem('zero.submissions') || '[]'));
  state.open = state.newSession = state.runsWith = state.firstSend = null;
  $('text').value = '';
  $('draft-status').textContent = '';
  const composer = await import(composerUrl + '?reload=' + ++reloads);
  composer.initComposer({});
  return composer;
}
"""


def test_bare_network_command_focuses_the_session_picker_in_general_settings():
    run_web_script(COMPOSER_DOM + r"""
state.hello = { commands: { '/network': 'Session network' } };
state.open = 'current';
const events = [];
initComposer({
  async openSettings(view) {
    events.push(view);
    await tick();
    nodes.set('settings-body', {
      querySelector(selector) {
        events.push(selector);
        return { focus() { events.push('focused'); } };
      },
    });
  },
});
$('text').value = '/network';
assert.equal(await runCommand('/network'), true);
assert.deepEqual(events, ['General', '[data-session-setting="network"]', 'focused']);
assert.deepEqual(alerts, []);
assert.equal($('text').value, '');
""")


def test_web_skill_completions_stay_out_of_local_dispatch_and_follow_the_workspace():
    run_web_script(COMPOSER_DOM + r"""
const oldCatalog = Promise.withResolvers();
const catalogRequests = [];
mockFetch(async payload => {
  if (payload.message === 'model/features') return waiting;
  if (payload.message === 'session/send_with_attachments') {
    return { ok: true, admitted: true, session: 'made', handled_as: 'started' };
  }
  if (payload.message === 'session/submit_with_attachments') {
    return { ok: true, admitted: true, session: 'made', handled_as: 'steered' };
  }
  throw new Error(payload.message);
}, async payload => {
  catalogRequests.push(payload);
  if (payload.session === 'old') return oldCatalog.promise;
  return { ok: true, skills: [
    { name: 'manual', description: 'Manual deployment.', user_only: true, collides_with_command: false },
    { name: 'help', description: 'Project help.', user_only: true, collides_with_command: true },
  ] };
});
state.hello = { commands: { '/help': 'Local help', '/quit': 'Quit', '/skill': 'Start a skill' } };
state.open = 'old';
initComposer({ openSession: async session => {
  state.open = session;
  state.newSession = null;
  state.runsWith = { model: 'test/model', thinking_effort: 'high' };
} });
restoreComposerDraft();
state.open = null;
state.newSession = { workspace: '/draft', model: 'test/model', thinking_effort: 'high' };
state.runsWith = state.newSession;
restoreComposerDraft();
type('/skill ');
assert.equal($('commands').hidden, true);
await tick();
const shown = () => $('commands').children.map(button => {
  assert.equal(button.children.length, 2);
  return button.children.map(cell => cell.textContent).join(' · ');
});
assert.deepEqual(shown(), ['/skill manual · Manual deployment.', '/skill help · Project help.']);
assert.equal($('commands').children[0].revealed, true);
oldCatalog.resolve({ ok: true, skills: [{ name: 'old-skill', description: 'Old.', collides_with_command: false }] });
await tick();
assert.equal(catalogRequests[0].session, 'old');
assert.equal(catalogRequests[1].workspace, '/draft');
assert.ok(!shown().some(text => text.includes('old-skill')));
type('/');
assert.ok(shown().includes('/manual · Manual deployment.'));
assert.ok(!shown().includes('/help · Project help.'));
assert.deepEqual(browserCommands().map(([name]) => name), ['/help']);
assert.equal(await runCommand('/manual use the plan'), false);
assert.equal(await runCommand('/skill help use the plan'), false);

attach('plan');
type('/skill help use the plan');
await send();
const started = requests.find(payload => payload.message === 'session/send_with_attachments');
assert.equal(started.workspace, '/draft');
assert.equal(started.text, '/skill help use the plan');
assert.deepEqual(started.attachments, ['plan']);
assert.equal(state.open, 'made');
attach('follow-up');
type('/manual keep going');
await send();
const steered = requests.find(payload => payload.message === 'session/submit_with_attachments');
assert.equal(steered.session, 'made');
assert.equal(steered.text, '/manual keep going');
assert.deepEqual(steered.attachments, ['follow-up']);
""")


@pytest.mark.parametrize("failure", ["effort", "refused", "network"])
def test_web_send_failure_restores_only_its_draft(failure):
    run_web_script(COMPOSER_DOM + f"const failure = {json.dumps(failure)};\n" + r"""
state.open = 'existing';
state.runsWith = { model: 'test/model', thinking_effort: 'high' };
state.hello = { commands: { '/sessions': 'Sessions' } };
let visits = 0;
initComposer({ showSessions: () => { visits += 1; } });
type('/sessions');
attach('a');
await send();
assert.equal(visits, 1);
assert.deepEqual(alerts, []);
assert.deepEqual(attached(), ['a']);
assert.deepEqual(requests, []);

const started = Promise.withResolvers();
const release = Promise.withResolvers();
mockFetch(async ({ message }) => {
  if (message === 'model/features' && failure !== 'effort') return waiting;
  started.resolve();
  await release.promise;
  if (failure === 'network' && message === 'session/deliveries') {
    return { ok: true, deliveries: {} };
  }
  if (failure === 'network') throw new Error('Disconnected');
  if (failure === 'effort') return { ...waiting, thinking_effort: { exhaustive: true } };
  return { ok: false, error: 'Message refused' };
});
type('Original  ');
const sent = send();
assert.equal($('text').value, '');
assert.equal($('send').disabled, false);
assert.deepEqual(attached(), []);
await started.promise;
type('Next text');
attach('next');
attach('a');
release.resolve();
await sent;
if (failure === 'network') {
  const [first, retry] = requests.filter(item => item.message === 'session/submit_with_attachments');
  assert.equal(first.id, retry.id);
  assert.deepEqual(pendingSends().map(item => item.id), [first.id]);
  assert.equal($('text').value, 'Next text');
  assert.deepEqual(attached(), ['next', 'a']);
  assert.match(alerts[0], /Waiting for delivery confirmation/);
  const composer = await import(composerUrl);
  composer.restoreWithdrawn('existing', [first.id]);
}
assert.equal($('text').value, 'Original  \n\nNext text');
assert.equal(readComposerDraft('existing'), $('text').value);
assert.deepEqual(attached(), ['a', 'next']);
assert.deepEqual(pendingSends(), []);
assert.equal($('draft-status').textContent, 'Draft restored');
assert.equal(alerts.length, 1);
assert.match(alerts[0], /unavailable|refused|Waiting for delivery confirmation/);
type('Edited');
assert.equal($('draft-status').textContent, '');
""")


@pytest.mark.parametrize("scenario", [
    "existing", "created", "creation-refused", "already-open",
])
def test_web_rapid_submissions_keep_their_order_and_handoff(scenario):
    run_web_script(COMPOSER_DOM + f"const scenario = {json.dumps(scenario)};\n" + r"""
const isNew = scenario !== 'existing';
const alreadyOpen = scenario === 'already-open';
const refused = scenario === 'creation-refused';
state.open = isNew ? null : 'existing';
const runs = { model: 'test/model', mode: 'workspace', thinking_effort: 'high' };
state.newSession = isNew ? runs : null;
const owner = state.newSession;
state.runsWith = runs;
const read = Promise.withResolvers();
const setting = Promise.withResolvers();
state.sessionRead = read.promise;
state.settingUpdates.add(setting.promise);
setting.promise.then(() => state.settingUpdates.delete(setting.promise));
initComposer({ openSession: session => {
  assert.equal(session, 'created');
  assert.equal(readComposerDraft(session), 'Unsent text');
  assert.deepEqual(attached(session), ['c']);
  state.open = session;
  state.newSession = null;
  restoreComposerDraft();
} });
const first = Promise.withResolvers();
const started = Promise.withResolvers();
const followerStarted = Promise.withResolvers();
const followerRelease = Promise.withResolvers();
const unrelatedStarted = Promise.withResolvers();
const submitted = [];
mockFetch(async (payload) => {
  if (payload.message === 'model/features') return waiting;
  if (payload.message === 'session/deliveries') return { ok: true };
  submitted.push(payload);
  if (payload.text === 'A') {
    started.resolve();
    await first.promise;
    if (refused) return { ok: false, error: 'Creation refused' };
    return { ok: true, session: isNew ? 'created' : 'existing' };
  }
  if (payload.text === 'B' && alreadyOpen) {
    followerStarted.resolve();
    await followerRelease.promise;
  }
  if (payload.text === 'Other session') unrelatedStarted.resolve();
  return { ok: true, handled_as: 'queued' };
});
type('A');
attach('a');
const done = send();
assert.equal($('text').value, '');
assert.deepEqual(attached(), []);
type('B');
attach('b');
queuePreference.value = true;
send();
assert.equal($('text').value, '');
assert.equal(queuePreference.value, true);
queuePreference.value = false;
assert.equal($('send').disabled, false);
assert.deepEqual(attached(), []);
type('Unsent text');
attach('c');
await tick();
assert.deepEqual(requests, []);
read.resolve([]);
await tick();
assert.deepEqual(requests, []);
setting.resolve();
await started.promise;
assert.deepEqual(submitted.map(item => item.text), ['A']);
const open = (session) => {
  state.open = session;
  state.newSession = null;
  restoreComposerDraft();
};
let unrelated;
if (alreadyOpen || refused) {
  open('unrelated');
  type('Other session');
  unrelated = send();
}
if (alreadyOpen) {
  open('created');
  type('C');
  send();
  type('More unsent text');
  attach('d');
} else if (refused) {
  state.open = null;
  state.newSession = runs;
  restoreComposerDraft();
}
if (unrelated) {
  await tick();
  assert.deepEqual(submitted.map(item => item.text), ['A']);
}
first.resolve();
if (refused) await unrelated;
if (alreadyOpen) {
  await followerStarted.promise;
  await unrelatedStarted.promise;
  await unrelated;
  assert.equal($('text').value, 'Unsent text\n\nMore unsent text');
  assert.deepEqual(submitted.filter(item => item.session !== 'unrelated')
    .map(item => item.text), ['A', 'B']);
  assert.deepEqual(pendingSends().map(({ text, session, dispatched }) => [text, session, dispatched]),
    [['B', 'created', true], ['C', 'created', false]]);
  followerRelease.resolve();
}
await done;
assert.deepEqual(submitted[0].attachments, ['a']);
assert.deepEqual(pendingSends(), []);
if (refused) {
  assert.deepEqual(alerts, ['Creation refused']);
  assert.deepEqual(submitted.map(item => item.text), ['A', 'Other session']);
  assert.equal(readComposerDraft(null), 'A\n\nB\n\nUnsent text');
  assert.equal($('text').value, 'A\n\nB\n\nUnsent text');
  assert.deepEqual(attached(), ['a', 'b', 'c']);
} else {
  assert.deepEqual(alerts, []);
  assert.deepEqual(submitted.filter(item => item.session !== 'unrelated')
    .map(item => item.text), alreadyOpen ? ['A', 'B', 'C'] : ['A', 'B']);
  assert.equal(submitted[0].message, isNew ? 'session/send_with_attachments'
    : 'session/submit_with_attachments');
  const second = submitted.find(item => item.text === 'B');
  assert.equal(second.message, 'session/submit_with_attachments');
  assert.equal(second.session, state.open);
  assert.equal(second.when_busy, 'queue');
  assert.deepEqual(second.attachments, ['b']);
  assert.equal($('text').value, alreadyOpen ? 'Unsent text\n\nMore unsent text' : 'Unsent text');
  assert.deepEqual(attached(), alreadyOpen ? ['c', 'd'] : ['c']);
  assert.deepEqual(state.submissions.get(second.id), {
    session: state.open, text: 'B', attachments: [{ attachment_id: 'b' }],
  });
  if (isNew) {
    assert.equal(readComposerDraft(null), '');
    assert.deepEqual(attached(null), []);
    addComposerAttachment(owner, { attachment_id: 'late-upload' });
    assert.equal(attached().at(-1), 'late-upload');
    assert.deepEqual(attached(null), []);
  }
}
""")


def test_web_sender_stays_active_while_opening_the_created_session():
    run_web_script(COMPOSER_DOM + r"""
const runs = { mode: 'workspace', model: 'test/model', thinking_effort: 'high' };
state.newSession = state.runsWith = runs;
const history = Promise.withResolvers();
const opened = Promise.withResolvers();
initComposer({ async openSession(session) {
  state.open = session;
  state.newSession = null;
  state.sessionRead = history.promise;
  restoreComposerDraft();
  opened.resolve();
  await history.promise;
} });
const following = Promise.withResolvers();
const receipt = Promise.withResolvers();
mockFetch(({ message, text, ids }) => {
  if (message === 'model/features') return waiting;
  if (message === 'session/deliveries') return { ok: true, deliveries: { [ids[0]]: 'queued' } };
  if (text === 'A') return { ok: true, session: 'created' };
  assert.equal(text, 'B');
  following.resolve();
  return receipt.promise;
});
type('A');
const first = send();
await opened.promise;
assert.deepEqual(pendingSends(), []);
type('B');
attach('b');
queuePreference.value = true;
const second = send();
assert.equal($('text').value, '');
assert.deepEqual(attached(), []);
assert.deepEqual(requests.filter(item => item.text).map(item => item.text), ['A']);
history.resolve([{ runs_with: runs }]);
await following.promise;
await tick();
receipt.resolve({ ok: true, handled_as: 'queued' });
await Promise.all([first, second]);
await tick();
const sent = requests.filter(item => item.text);
assert.deepEqual(sent.map(item => item.text), ['A', 'B']);
assert.equal(sent[1].session, 'created');
assert.equal(sent[1].when_busy, 'queue');
assert.deepEqual(sent[1].attachments, ['b']);
assert.deepEqual(state.submissions.get(sent[1].id), {
  session: 'created', text: 'B', attachments: [{ attachment_id: 'b' }],
});
assert.deepEqual(pendingSends(), []);
assert.deepEqual(alerts, []);
""")


@pytest.mark.parametrize("delivery", ["delivered", "done", "unknown", "withdrawn",
                                      "queued", "steered"])
def test_web_reload_restores_undispatched_followers_and_reconciles_the_inflight_send(delivery):
    run_web_script(COMPOSER_DOM + f"const delivery = {json.dumps(delivery)};\n" + r"""
const session = 'existing';
const runs = { mode: 'workspace', model: 'test/model', thinking_effort: 'high' };
state.open = session;
state.runsWith = runs;
initComposer({});
const started = Promise.withResolvers();
const response = Promise.withResolvers();
mockFetch(async (payload) => {
  if (payload.message === 'model/features') return waiting;
  started.resolve(payload);
  return response.promise;
});
type('A');
attach('a');
send();
const request = await started.promise;
type('B');
attach('b');
send();
assert.equal($('text').value, '');
assert.deepEqual(attached(), []);
assert.deepEqual(pendingSends().map(({ text, session, isNew, dispatched }) =>
  [text, session, isNew, dispatched]), [
  ['A', session, false, true], ['B', session, false, false],
]);
assert.equal(pendingSends()[0].id, request.id);
type('Next draft');

let status = delivery;
mockFetch(({ message, session, ids }) => {
  assert.equal(message, 'session/deliveries');
  assert.equal(session, 'existing');
  assert.deepEqual(ids, [request.id]);
  return { ok: true, deliveries: status === 'unknown' ? {} : { [request.id]: status } };
});
const reloaded = await reloadComposer();
assert.equal(reloaded.readComposerDraft(session), 'B\n\nNext draft');
assert.deepEqual(attached(session), ['b']);
await reloaded.checkDeliveries(null);
if (delivery === 'unknown') {
  assert.deepEqual(pendingSends().map(item => item.id), [request.id]);
  assert.equal(reloaded.readComposerDraft(session), 'B\n\nNext draft');
  status = 'withdrawn';
  await reloaded.checkDeliveries(session);
}
assert.deepEqual(pendingSends(), []);

state.open = session;
reloaded.restoreComposerDraft();
const returned = ['unknown', 'withdrawn'].includes(delivery);
assert.equal($('text').value, returned ? 'A\n\nB\n\nNext draft' : 'B\n\nNext draft');
assert.deepEqual(attached(), returned ? ['a', 'b'] : ['b']);
assert.equal($('draft-status').textContent, 'Draft restored');
if (['queued', 'steered'].includes(delivery)) {
  assert.deepEqual(state.submissions.get(request.id), {
    session, text: 'A', attachments: [{ attachment_id: 'a' }],
  });
  assert.equal(JSON.parse(sessionStorage.getItem('zero.submissions'))[0][0], request.id);
  status = 'withdrawn';
  await reloaded.checkDeliveries(session);
  await reloaded.checkDeliveries(session);
  assert.equal(state.submissions.has(request.id), false);
  assert.equal($('text').value, 'A\n\nB\n\nNext draft');
  assert.deepEqual(attached(), ['a', 'b']);
} else {
  assert.equal(state.submissions.has(request.id), false);
}
assert.deepEqual(requests.filter(item => item.text).map(item => item.text), ['A']);
""")


@pytest.mark.parametrize(("status", "attempts"), [
    (400, 1), (401, 2), (403, 1), (413, 1), (408, 2), (429, 2), (502, 2),
])
def test_web_change_preserves_http_status_when_the_error_is_not_json(status, attempts):
    run_web_script(COMPOSER_DOM + f"const status = {status}, attempts = {attempts};\n" + r"""
globalThis.location = { hash: '' };
mockFetch(() => new Response('Not JSON', { status }));
const message = status === 401 ? 'This browser is not paired. Run zero web once.' : 'HTTP ' + status;
await assert.rejects(change('session/send', { text: 'A' }), {
  status, message,
});
assert.equal(requests.length, attempts);
assert.ok(requests.every(item => item.id === requests[0].id));
""")


def test_web_change_reports_protocol_refusals_with_model_failure():
    run_web_script(COMPOSER_DOM + r"""
const failure = { kind: 'model_request', reason: 'Effort unavailable' };
mockFetch(() => ({ ok: false, error: 'Message refused', model_failure: failure }));
await assert.rejects(change('session/send', { text: 'A' }), {
  message: 'Message refused', refused: true, modelFailure: failure,
});
assert.equal(requests.length, 1);
""")


@pytest.mark.parametrize("outcome", [
    "network", "gateway", "shutdown", "shutdown-short", "too-large", "folder-refused",
])
def test_web_live_creation_recovers_automatically_after_an_uncertain_send(outcome):
    run_web_script(COMPOSER_DOM + f"const outcome = {json.dumps(outcome)};\n" + r"""
const refusal = {
  'too-large': 'Payload too large',
  'folder-refused': 'no folder /tmp/shutting down',
}[outcome];
const runs = { mode: 'workspace', model: 'test/model', thinking_effort: 'high' };
state.newSession = state.runsWith = runs;
const started = Promise.withResolvers();
const release = Promise.withResolvers();
const replayReceipt = Promise.withResolvers();
const session = 'created';
const sendRequests = () => requests.filter(item => item.text);
const open = (id, draft = null) => {
  state.open = id;
  state.newSession = draft;
  restoreComposerDraft();
};
initComposer({ openSession(id) {
  assert.equal(state.newSession, runs);
  assert.equal($('text').value, '');
  open(id);
} });
mockFetch(async payload => {
  if (payload.message === 'model/features') return waiting;
  const attempt = sendRequests().length;
  if (attempt === 3) return replayReceipt.promise;
  started.resolve(payload);
  await release.promise;
  if (outcome === 'too-large') {
    return Response.json({ ok: false, error: refusal }, { status: 413 });
  }
  if (refusal) return { ok: false, error: refusal };
  if (outcome === 'gateway') return new Response('Unavailable', { status: 503 });
  if (outcome.startsWith('shutdown') && attempt === 2) {
    const shutdown = outcome === 'shutdown-short' ? 'the server is shutting down'
      : "the server is shutting down; send it again once it's back";
    return { ok: false, error: shutdown };
  }
  throw new TypeError('Connection dropped');
});
type('A');
attach('a');
const first = send();
const original = await started.promise;
type('B');
attach('b');
send();
let early;
if (!refusal) {
  open(session);
  type('Early');
  attach('early');
  early = send();
  open(null, pendingNewDraft());
}
release.resolve();
await first;
await early;
if (refusal) {
  assert.deepEqual(sendRequests(), [original]);
  assert.deepEqual(pendingSends(), []);
  assert.equal($('text').value, 'A\n\nB');
  assert.deepEqual(attached(), ['a', 'b']);
  assert.deepEqual(alerts, [refusal]);
} else {
  assert.deepEqual(sendRequests(), [original, original, original]);
  assert.deepEqual(pendingSends().map(({ text, dispatched }) => [text, dispatched]),
    [['A', true], ['B', false], ['Early', false]]);
  const { message, ...fields } = original;
  assert.deepEqual(pendingSends()[0].createRequest, { message, fields });
  assert.equal($('text').value, '');
  assert.deepEqual(attached(), []);
  assert.equal(readComposerDraft(session), '');
  assert.deepEqual(attached(session), []);
  assert.equal(alerts.length, 1);
  assert.ok(pendingNewDraft() === runs);

  type('New follower');
  attach('new-follower');
  await send();
  open(session);
  type('Existing follower');
  attach('existing-follower');
  await send();
  assert.deepEqual(sendRequests(), [original, original, original]);
  assert.deepEqual(pendingSends().map(item => item.text),
    ['A', 'B', 'Early', 'New follower', 'Existing follower']);
  const fromNew = outcome === 'network';
  if (fromNew) {
    open(null, pendingNewDraft());
    type('Unsent text');
    attach('unsent');
  }
  replayReceipt.resolve({ ok: true, admitted: false, session });
  await tick();
  const text = 'B\n\nEarly\n\nNew follower\n\nExisting follower';
  const ids = ['b', 'early', 'new-follower', 'existing-follower'];
  assert.equal(state.open, session);
  assert.equal($('text').value, fromNew ? text + '\n\nUnsent text' : text);
  assert.deepEqual(attached(), fromNew ? [...ids, 'unsent'] : ids);
  assert.equal(readComposerDraft(null), '');
  assert.deepEqual(attached(null), []);
  assert.deepEqual(pendingSends(), []);
  assert.equal(pendingNewDraft(), undefined);
}
""")


@pytest.mark.parametrize("timing", ["deliveries-first", "creation-first", "creation-retry"])
def test_web_recovers_dispatched_and_deferred_sends_in_capture_order(timing):
    run_web_script(COMPOSER_DOM + f"const timing = {json.dumps(timing)};\n" + r"""
const session = 'existing';
const runs = { mode: 'workspace', model: 'test/model', thinking_effort: 'high' };
state.open = session;
state.runsWith = runs;
initComposer({});
const first = Promise.withResolvers();
const creation = Promise.withResolvers();
mockFetch(payload => {
  if (payload.message === 'model/features') return waiting;
  (payload.session ? first : creation).resolve(payload);
  return new Promise(() => {});
});
type('A');
attach('a');
send();
const sent = await first.promise;
type('B');
attach('b');
send();
state.open = null;
state.newSession = runs;
restoreComposerDraft();
type('New session');
send();
const request = await creation.promise;

const reloaded = await reloadComposer();
assert.deepEqual(pendingSends().map(({ text, dispatched }) => [text, dispatched]),
  [['A', true], ['B', false], ['New session', true]]);
state.open = session;
reloaded.restoreComposerDraft();
let creationReceipt = Promise.withResolvers();
const deliveryReceipt = Promise.withResolvers();
const deliveryStarted = Promise.withResolvers();
mockFetch(payload => {
  if (payload.message === 'session/deliveries') {
    deliveryStarted.resolve({
      payload, text: $('text').value, attachments: attached(),
    });
    return deliveryReceipt.promise;
  }
  return creationReceipt.promise;
});

const requestsBefore = requests.length;
const status = { ok: true, deliveries: timing === 'creation-first' ? {} : { [sent.id]: 'withdrawn' } };
let recovered = reloaded.checkDeliveries(session);
if (timing !== 'creation-first') deliveryReceipt.resolve(status);
await tick();
assert.deepEqual(requests.slice(requestsBefore), [request]);
assert.equal($('text').value, '');
assert.deepEqual(attached(), []);

if (timing === 'creation-retry') {
  creationReceipt.resolve({ ok: false, error: 'the server is shutting down' });
  await recovered;
  assert.deepEqual(requests.slice(requestsBefore), [request]);
  assert.deepEqual(pendingSends().map(item => item.text), ['A', 'B', 'New session']);
  assert.equal($('text').value, '');
  assert.deepEqual(attached(), []);
  creationReceipt = Promise.withResolvers();
  recovered = reloaded.checkDeliveries(session);
  assert.deepEqual(requests.slice(requestsBefore), [request, request]);
}

creationReceipt.resolve({ ok: true, admitted: false, session: 'created' });
const delivery = await deliveryStarted.promise;
assert.equal(delivery.payload.session, session);
assert.deepEqual(delivery.payload.ids, [sent.id]);
assert.equal(delivery.text, 'B');
assert.deepEqual(delivery.attachments, ['b']);
deliveryReceipt.resolve(status);
await recovered;
if (timing === 'creation-first') {
  assert.deepEqual(pendingSends().map(item => item.id), [sent.id]);
  assert.equal($('text').value, 'B');
  reloaded.restoreWithdrawn(session, [sent.id]);
}
assert.equal($('text').value, 'A\n\nB');
assert.deepEqual(attached(), ['a', 'b']);
assert.deepEqual(pendingSends(), []);
""")


@pytest.mark.parametrize("trigger", ["awake", "send"])
def test_web_retries_a_failed_replay_when_recovery_is_requested_during_it(trigger):
    run_web_script(COMPOSER_DOM + f"const trigger = {json.dumps(trigger)};\n" + r"""
const fields = { id: 'creation', source: 'web', text: 'A' };
const request = { message: 'session/send', ...fields };
const session = 'created';
sessionStorage.setItem('zero.pendingSends', JSON.stringify([
  { id: fields.id, session: null, isNew: true, dispatched: true, text: 'A', attachments: [],
    createRequest: { message: request.message, fields } },
  { id: 'follower', session: null, isNew: true, dispatched: false, text: 'B',
    attachments: [{ attachment_id: 'b' }] },
]));
const reloaded = await reloadComposer();
const first = Promise.withResolvers();
const retry = Promise.withResolvers();
mockFetch(() => requests.length === 1 ? first.promise : retry.promise);
const recovering = reloaded.checkDeliveries(null);
let awake;
if (trigger === 'awake') {
  awake = reloaded.checkDeliveries(session);
} else {
  state.open = session;
  reloaded.restoreComposerDraft();
  type('C');
  attach('c');
  reloaded.send();
}
assert.deepEqual(requests, [request]);
first.resolve({ ok: false, error: 'the server is shutting down' });
await tick();
assert.deepEqual(requests, [request, request]);
assert.deepEqual(pendingSends().map(item => item.text),
  trigger === 'awake' ? ['A', 'B'] : ['A', 'B', 'C']);
retry.resolve({ ok: true, admitted: false, session });
await Promise.all([recovering, awake]);
assert.equal(reloaded.readComposerDraft(session), trigger === 'awake' ? 'B' : 'B\n\nC');
assert.deepEqual(attached(session), trigger === 'awake' ? ['b'] : ['b', 'c']);
assert.deepEqual(pendingSends(), []);
""")


@pytest.mark.parametrize("outcome", [
    "accepted", "queued", "refused", "too-large", "asleep", "offline", "shutdown",
])
def test_web_reload_recovers_the_original_creation_before_restoring_followers(outcome):
    run_web_script(COMPOSER_DOM + f"const outcome = {json.dumps(outcome)};\n" + r"""
const refused = ['refused', 'too-large'].includes(outcome);
const runs = { mode: 'workspace', model: 'test/model', thinking_effort: 'high' };
state.newSession = state.runsWith = runs;
initComposer({});
const started = Promise.withResolvers();
const session = 'created-1';
const open = (id, draft = null) => {
  state.open = id;
  state.newSession = draft;
  restoreComposerDraft();
};
const creations = new Map();
const creationFor = id => {
  if (!creations.has(id)) creations.set(id, 'created-' + (creations.size + 1));
  return creations.get(id);
};
mockFetch(payload => {
  if (payload.message === 'model/features') return waiting;
  if (!refused) creationFor(payload.id);
  started.resolve({ payload, journaled: pendingSends()[0] });
  return new Promise(() => {});
});
type('A');
attach('a');
send();
const { payload: request, journaled } = await started.promise;
const { message, ...fields } = request;
assert.equal(message, 'session/send_with_attachments');
assert.equal(journaled.dispatched, true);
assert.deepEqual(journaled.createRequest, { message, fields });
open(session);
type('B');
attach('b');
send();
type('Session draft');
attach('session');
open('unrelated');
type('Other session');
attach('other');
send();
open(null, pendingNewDraft());
type('C');
attach('c');
send();
type('New draft');
attach('new');

const reloaded = await reloadComposer();
const held = pendingSends();
assert.deepEqual(held.map(({ text, dispatched, session }) => [text, dispatched, session]), [
  ['A', true, null], ['B', false, session], ['Other session', false, 'unrelated'], ['C', false, null],
]);
assert.equal(reloaded.readComposerDraft(null), 'New draft');
assert.deepEqual(attached(null), ['new']);
assert.equal(reloaded.readComposerDraft(session), 'Session draft');
assert.deepEqual(attached(session), ['session']);
assert.equal(reloaded.readComposerDraft('unrelated'), '');
assert.deepEqual(attached('unrelated'), []);
const listReceipt = outcome === 'accepted' ? Promise.withResolvers() : null;
let listed = false;
let outcomeNow = outcome;
mockFetch(payload => {
  if (payload.message === 'session/list') return listReceipt.promise;
  if (payload.message === 'session/deliveries') {
    assert.equal(payload.session, session);
    assert.deepEqual(payload.ids, [request.id]);
    return { ok: true, deliveries: { [request.id]: 'queued' } };
  }
  assert.deepEqual(payload, request);
  if (outcomeNow === 'asleep') {
    return { ok: false, error: "ZERO's server isn't running (no server at /tmp/zero.sock)" };
  }
  if (outcomeNow === 'offline') throw new TypeError('Failed to fetch');
  if (outcomeNow === 'shutdown') return { ok: false, error: 'the server is shutting down' };
  if (outcomeNow === 'too-large') {
    return Response.json({ ok: false, error: 'Payload too large' }, { status: 413 });
  }
  if (refused) return { ok: false, error: 'Creation refused' };
  return { ok: true, admitted: false, session: creationFor(payload.id),
    handled_as: outcomeNow === 'queued' ? 'queued' : 'started' };
});
const recovering = reloaded.checkDeliveries(null);
const sessionList = listReceipt && look('session/list', { archived: null }).then(() => { listed = true; });
await recovering;
if (['asleep', 'offline', 'shutdown'].includes(outcome)) {
  assert.deepEqual(pendingSends(), held);
  assert.equal(reloaded.readComposerDraft(session), 'Session draft');
  assert.deepEqual(attached(session), ['session']);
  assert.equal(reloaded.readComposerDraft(null), 'New draft');
  assert.deepEqual(attached(null), ['new']);
  assert.equal(reloaded.readComposerDraft('unrelated'), '');
  outcomeNow = 'accepted';
  await reloaded.checkDeliveries('unrelated');
}
assert.deepEqual(pendingSends(), []);
assert.equal(requests.filter(item => item.message === message).length,
  outcome === 'offline' ? 4 : ['asleep', 'shutdown'].includes(outcome) ? 3 : 2);
assert.equal(reloaded.readComposerDraft('unrelated'), 'Other session');
assert.deepEqual(attached('unrelated'), ['other']);
if (refused) {
  state.newSession = runs;
  reloaded.restoreComposerDraft();
  assert.equal(creations.size, 0);
  assert.equal($('text').value, 'A\n\nC\n\nNew draft');
  assert.deepEqual(attached(), ['a', 'c', 'new']);
  assert.equal($('draft-status').textContent, 'Draft restored');
  assert.equal(reloaded.readComposerDraft(session), 'B\n\nSession draft');
  assert.deepEqual(attached(session), ['b', 'session']);
} else {
  assert.deepEqual([...creations], [[request.id, session]]);
  assert.equal(reloaded.readComposerDraft(null), '');
  assert.deepEqual(attached(null), []);
  assert.equal(reloaded.readComposerDraft(session), 'B\n\nC\n\nNew draft\n\nSession draft');
  assert.deepEqual(attached(session), ['b', 'c', 'new', 'session']);
  if (outcome === 'queued') {
    assert.deepEqual(state.submissions.get(request.id), {
      session, text: 'A', attachments: [{ attachment_id: 'a' }],
    });
  }
}
if (outcome === 'accepted') {
  // Recovery can finish during boot before the initial session list returns.
  assert.equal(listed, false);
  assert.equal(state.open, null);
  listReceipt.resolve({ ok: true, sessions: [] });
  await sessionList;
  assert.equal(reloaded.takeRecoveredNewSession(), session);
  assert.equal(reloaded.takeRecoveredNewSession(), null);

  // The recovered session was never opened in the first replacement document.
  const reloadedAgain = await reloadComposer();
  await reloadedAgain.checkDeliveries(null);
  state.open = session;
  state.runsWith = runs;
  reloadedAgain.restoreComposerDraft();
  const draftText = 'B\n\nC\n\nNew draft\n\nSession draft';
  const draftChips = ['b', 'c', 'new', 'session'];
  assert.equal($('text').value, draftText);
  assert.deepEqual($('composer-attachments').children.map(chip => chip.dataset.attachmentId), draftChips);
  mockFetch(payload => {
    if (payload.message === 'model/features') return waiting;
    assert.equal(payload.message, 'session/submit_with_attachments');
    assert.equal(payload.session, session);
    assert.equal(payload.text, draftText);
    assert.deepEqual(payload.attachments, draftChips);
    return { ok: true };
  });
  await reloadedAgain.send();
  assert.equal($('text').value, '');
  assert.deepEqual(attached(), []);
  assert.equal(localStorage.getItem('zero.draftAttachments.' + session), null);
}
""")


@pytest.mark.parametrize("failed_key", ["draftAttachments", "draft"])
def test_web_keeps_a_restored_send_until_its_text_and_chips_are_saved(failed_key):
    run_web_script(COMPOSER_DOM + f"const failedKey = {json.dumps(failed_key)};\n" + r"""
sessionStorage.setItem('zero.pendingSends', JSON.stringify([{
  id: 'b', session: 'existing', text: 'B', attachments: [{ attachment_id: 'b' }],
  isNew: false, dispatched: false,
}]));
localStorage.setItem('zero.draft.existing', 'Next draft');
const write = localStorage.setItem;
localStorage.setItem = (key, value) => {
  if (key === 'zero.' + failedKey + '.existing') throw new Error('Storage full');
  write(key, value);
};
const reloaded = await reloadComposer();
state.open = 'existing';
reloaded.restoreComposerDraft();
assert.equal($('text').value, 'B\n\nNext draft');
assert.deepEqual(attached(), ['b']);
assert.equal(localStorage.getItem('zero.draft.existing'), 'Next draft');
assert.deepEqual(pendingSends().map(item => item.id), ['b']);

localStorage.setItem = write;
const reloadedAgain = await reloadComposer();
state.open = 'existing';
reloadedAgain.restoreComposerDraft();
assert.equal($('text').value, 'B\n\nNext draft');
assert.deepEqual(attached(), ['b']);
assert.deepEqual(pendingSends(), []);
""")


def test_web_keeps_the_draft_if_it_cannot_store_the_pending_send():
    run_web_script(COMPOSER_DOM + r"""
state.open = 'existing';
initComposer({});
type('Text');
attach('file');
const write = sessionStorage.setItem;
sessionStorage.setItem = (key, value) => {
  if (key === 'zero.pendingSends') throw new Error('Storage full');
  write(key, value);
};
send();
assert.equal($('text').value, 'Text');
assert.equal(readComposerDraft('existing'), 'Text');
assert.deepEqual(attached(), ['file']);
assert.match($('draft-status').textContent, /Draft kept/);
assert.deepEqual(requests, []);
""")


def test_web_deliveries_restore_withdrawn_chips_and_keep_the_next_draft():
    run_web_script(COMPOSER_DOM + r"""
state.open = 'existing';
initComposer({});
const returned = { text: 'Queued text', attachments: [{ attachment_id: 'a' }] };
state.submissions.set('mine', { ...returned, session: state.open });
state.submissions.set('other', { ...returned, session: 'other-session' });
type('Next text');
attach('a');
attach('b');
mockFetch(({ ids }) => {
  assert.deepEqual(ids, ['mine']);
  return { ok: true, deliveries: { mine: 'withdrawn' } };
});
await checkDeliveries(state.open);
assert.equal($('text').value, 'Queued text\n\nNext text');
assert.deepEqual(attached(), ['a', 'b']);
assert.deepEqual([...state.submissions.keys()], ['other']);
assert.deepEqual(JSON.parse(sessionStorage.getItem('zero.submissions')),
  [...state.submissions]);
""")


def test_web_stop_follows_live_turns_and_only_sends_once():
    run_web_script(COMPOSER_DOM + r"""
state.open = 'existing';
initComposer({});
initTimeline({ drawAsk });
drawAsk();
assert.equal($('composer').hidden, true);
assert.equal($('stop').hidden, true);
drawDraft({ step: 1, text: 'Streaming', reasoning: 0, calls: [] });
assert.equal($('composer').hidden, false);
assert.equal($('stop').hidden, false);
const receipt = Promise.withResolvers();
mockFetch(() => receipt.promise);
const stopped = $('stop').fire('click');
assert.equal($('stop').disabled, true);
await $('stop').fire('click');
assert.equal(requests.length, 1);
assert.equal(requests[0].message, 'session/stop');
finishProgress(state.turn, { outcome: 'stopped' });
assert.equal($('stop').hidden, true);
receipt.resolve({ ok: true });
await stopped;
assert.equal($('stop').disabled, false);
""")


@pytest.mark.skipif(not shutil.which("node"), reason="node required for JS unit tests")
def test_markdown_and_entries_es_modules():
    markdown_url = (WEB_UI / "markdown.js").resolve().as_uri()
    entries_url = (WEB_UI / "entries.js").resolve().as_uri()
    context_ui_url = (
        ROOT / "components" / "context" / "web_ui" / "ui.js"
    ).resolve().as_uri()
    attachments_ui_url = (
        ROOT / "components" / "attachments" / "web_ui" / "ui.js"
    ).resolve().as_uri()
    script = f"""
import assert from 'node:assert/strict';
import {{ blocks, splitBlockChunks }} from {json.dumps(markdown_url)};
import * as entries from {json.dumps(entries_url)};
import {{ compactionSummary }} from {json.dumps(context_ui_url)};
import {{ register as registerAttachments }} from {json.dumps(attachments_ui_url)};

// Fence-closing bug fix: 4-backtick block containing inner ```js must not close early.
const nested = [
  'Intro paragraph.',
  '',
  '````markdown',
  '```js',
  'const x = 1;',
  '```',
  '````',
  '',
  'Outro paragraph.',
].join('\\n');
const parsed = blocks(nested);
assert.equal(parsed.length, 3);
assert.equal(parsed[0].type, 'paragraph');
assert.equal(parsed[1].type, 'code');
assert.equal(parsed[1].lang, 'markdown');
assert.equal(parsed[1].text, '```js\\nconst x = 1;\\n```');
assert.equal(parsed[2].type, 'paragraph');

// Streaming prefix chunk stability across appended tokens & inner fence lines.
const chunks1 = splitBlockChunks('Alpha.\\n\\n```py\\ndef f():\\n\\n  return 1');
const chunks2 = splitBlockChunks('Alpha.\\n\\n```py\\ndef f():\\n\\n  return 1\\n```');
assert.equal(chunks1.length, 2);
assert.equal(chunks2.length, 2);
assert.equal(chunks1[0], chunks2[0]);

// Trap A: /continue vs background notice.
const cont = {{ seq: 1, entry: {{ type: 'sessions/notice', origin: 'system',
  fields: {{ text: '[go on]', continue: true, source: 'web' }} }} }};
assert.equal(entries.isContinue(cont), true);
assert.equal(entries.isNotice(cont), false);
assert.equal(entries.isTurnStart(cont), true);

// Trap B: background notice full body in child tool chat/text.
const jobNotice = {{ seq: 2, notice_source: 'a background job', entry: {{
  type: 'sessions/notice', origin: 'system',
  fields: {{ text: 'Job finished', summary: 'Job finished', source: 'job' }},
  entries: [{{ type: 'chat/text', origin: 'tool',
               fields: {{ text: 'Job finished. Last output: ready' }} }}],
}} }};
assert.equal(entries.isNotice(jobNotice), true);
assert.equal(entries.messageText(jobNotice), 'Job finished. Last output: ready');

// Trap C: compaction summary in child model chat/text.
const handoff = {{ seq: 3, entry: {{
  type: 'context/compaction_handoff', origin: 'system', fields: {{ reason: 'line' }},
  entries: [{{
    type: 'chat/text', origin: 'model', fields: {{ text: 'Kept summary' }},
  }}],
}} }};
assert.equal(compactionSummary(handoff), 'Kept summary');

// Link-carried ask & call IDs.
const ask = {{ seq: 4, entry: {{ type: 'sessions/ask', id: 'ask-9',
  links: [{{ relation: 'asks_about', target_id: 'call-9' }}], fields: {{}} }} }};
const ans = {{ seq: 5, entry: {{ type: 'sessions/answer', id: 'ans-9',
  links: [{{ relation: 'answers', target_id: 'ask-9' }}], fields: {{}} }} }};
const res = {{ seq: 6, entry: {{ type: 'tools/result', id: 'res-9',
  links: [{{ relation: 'answers', target_id: 'call-9' }}], fields: {{}} }} }};
assert.equal(entries.askId(ask), 'ask-9');
assert.equal(entries.toolCallId(ask), 'call-9');
assert.equal(entries.askId(ans), 'ask-9');
assert.equal(entries.toolCallId(res), 'call-9');

// Path-only reference deliverables (present_file with attachment_id="")
const refRecord = {{ seq: 7, entry: {{ type: 'tools/result', origin: 'tool',
  fields: {{ tool: 'present_file', ran: true, result: 'Presented big.pdf' }},
  entries: [
    {{ type: 'attachments/file', origin: 'tool', fields: {{
      attachment_id: '', name: 'big.pdf', media_type: 'application/pdf',
      size_bytes: 2048, delivery: 'reference', path: 'exports/big.pdf',
    }} }},
    {{ type: 'attachments/file', origin: 'tool', fields: {{
      attachment_id: '', name: 'big.pdf', media_type: 'application/pdf',
      size_bytes: 2048, delivery: 'reference', path: 'exports/big.pdf',
    }} }},
  ] }} }};
const refItems = entries.attachmentsOf(refRecord);
assert.equal(refItems.length, 1);
assert.equal(refItems[0].attachment_id, '');
assert.equal(refItems[0].path, 'exports/big.pdf');

// Attachments UI renders reference card without /api/attachments/ links
function fakeEl(tag, cls, text) {{
  const node = {{
    tag, className: cls || '', textContent: text ?? '', dataset: {{}},
    children: [], append(...kids) {{ this.children.push(...kids); }},
    replaceWith(node) {{ this.replacement = node; }},
  }};
  return node;
}}
let entryRenderer = null;
registerAttachments({{
  dom: {{ el: fakeEl, formatBytes: (n) => `${{n}} B`, state: {{ open: 's1' }} }},
  api: {{}},
  entry(kind, fn) {{ if (kind === 'attachments/file') entryRenderer = fn; }},
  composer() {{}},
  command() {{}},
}});
const refCard = entryRenderer(refItems[0], {{ session: 's1' }});
assert.ok(refCard);
assert.equal(refCard.className, 'attachment-card');
assert.equal(refCard.dataset.attachmentPath, 'exports/big.pdf');
const flat = [];
(function walk(n) {{
  flat.push(n);
  for (const c of n.children || []) walk(c);
}})(refCard);
assert.ok(flat.some((n) => n.textContent.includes('exports/big.pdf')));
assert.ok(!flat.some((n) => n.tag === 'a'));

const requests = [];
globalThis.fetch = async (url, options) => {{
  requests.push({{ url, method: options.method }});
  const raster = url.includes('/raster?');
  return new Response(null, {{ headers: {{
    'Content-Type': raster ? 'image/png' : 'image/svg+xml',
    'Content-Disposition': raster ? 'inline; filename="sample.png"'
      : 'attachment; filename="vector.png"',
  }} }});
}};
const legacy = (id, name) => entryRenderer({{
  attachment_id: id, name, media_type: 'image/png', size_bytes: 512,
}}, {{ session: 's1' }});
const byName = legacy('named', 'drawing.SVG');
const byRoot = legacy('svg-root', 'drawing-license-5000.png');
const byProlog = legacy('svg-prolog', 'drawing-license-66000.png');
const byWhitespace = legacy('svg-whitespace', 'drawing.png');
const raster = legacy('raster', 'sample.png');
assert.equal(byProlog.className, 'attachment-card');
await new Promise((resolve) => setImmediate(resolve));
assert.deepEqual(requests, [
  {{url: '/api/attachments/svg-root?session=s1', method: 'HEAD'}},
  {{url: '/api/attachments/svg-prolog?session=s1', method: 'HEAD'}},
  {{url: '/api/attachments/svg-whitespace?session=s1', method: 'HEAD'}},
  {{url: '/api/attachments/raster?session=s1', method: 'HEAD'}},
]);
for (const card of [byName, byRoot, byProlog, byWhitespace]) {{
  assert.equal(card.className, 'attachment-card');
  assert.deepEqual(card.children.map((child) => child.tag), ['div', 'a']);
  assert.ok(card.children[0].children[1].textContent.includes('image/svg+xml'));
  assert.match(card.children[1].href, /download=1/);
  assert.equal(card.replacement, undefined);
}}
assert.equal(raster.replacement.children[0].tag, 'img');
"""
    ran = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_components_host_registry_and_loader_es_module():
    assert shutil.which("node"), "node is required for JS unit tests"
    components_url = (WEB_UI / "components.js").resolve().as_uri()
    script = f"""
import assert from 'node:assert/strict';
import {{
  SLOTS, createHost, createRegistry, loadComponents,
}} from {json.dumps(components_url)};

assert.deepEqual(SLOTS, [
  'ask', 'entry', 'toolAction', 'panel', 'settings', 'account', 'sessionBadge',
  'command', 'composer',
]);

const reg = createRegistry();
const host = createHost({{ tag: 'test-host' }}, reg);
const attached = [];

const result = await loadComponents(host, {{
  fetch: async (url) => ({{
    ok: url === '/ui/components.json',
    json: async () => ([
      {{
        name: 'demo',
        module: '/ui/components/demo/ui.js',
        style: '/ui/components/demo/style.css',
      }},
      {{
        name: 'broken',
        module: '/ui/components/broken/ui.js',
        style: null,
      }},
    ]),
  }}),
  attachStyle: (href) => attached.push(href),
  importModule: async (url) => {{
    if (url.includes('broken')) throw new Error('syntax boom');
    return {{
      async register(h) {{
        assert.equal(h.tag, 'test-host');
        h.ask('demo_ask', () => 'ask-ui');
        h.entry('demo/item', () => 'entry-ui');
        h.toolAction(() => 'action-ui');
        h.registerPanel({{ id: "files", label: "Files", supportsStage: true,
          render: (state, mode) => state.id + "-" + mode }});
        h.settings('Demo', () => 'settings-ui');
        h.sessionBadge(() => 'badge');
        h.command('/demo', () => true);
      }},
    }};
  }},
}});

assert.deepEqual(attached, ['/ui/components/demo/style.css']);
assert.deepEqual(result.loaded, ['demo']);
assert.equal(result.failed.length, 1);
assert.equal(result.failed[0].name, 'broken');
assert.equal(reg.getAsk('demo_ask')(), 'ask-ui');
assert.equal(reg.getEntry('demo/item')(), 'entry-ui');
assert.equal(reg.toolActions().length, 1);
assert.equal(reg.panels().length, 1);
assert.equal(reg.panels()[0].render({{ id: 'a' }}, 'stage'), 'a-stage');
assert.throws(() => host.registerPanel(reg.panels()[0]), /Duplicate panel/);
assert.throws(() => host.registerPanel({{ id: 'b' }}), /needs/);
reg.registerPanel({{ id: 'first', label: 'First', order: 0, supportsStage: false, render() {{}} }});
assert.deepEqual(reg.panels().map(p => p.id), ['first', 'files']);
assert.deepEqual(reg.settingsTabs(), ['Demo']);
assert.equal(reg.getSettingsTab('Demo')(), 'settings-ui');
assert.equal(reg.sessionBadges().length, 1);
assert.equal(reg.getCommand('/demo')(), true);

const imports = [];
const order = [];
const items = ['first', 'second', 'last'].map(name => ({{ name, module: name }}));
const deferred = Promise.withResolvers();
const loaded = await loadComponents(host, {{
  fetch: async () => ({{ ok: true, json: async () => items }}),
  importModule: async name => {{
    imports.push(name);
    if (name === 'first') await deferred.promise;
    if (name === 'second') throw new Error('offline');
    if (name === 'last') deferred.resolve();
    return {{ register: async () => order.push(name) }};
  }},
}});
assert.deepEqual(imports, ['first', 'second', 'last']);
assert.deepEqual(order, ['first', 'last']);
assert.deepEqual(loaded.loaded, order);
assert.deepEqual(loaded.failed, [{{ name: 'second', error: 'offline' }}]);
"""
    ran = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_all_component_web_ui_modules_register_cleanly_in_node():
    assert shutil.which("node"), "node is required for JS unit tests"
    components_url = (WEB_UI / "components.js").resolve().as_uri()
    entries_url = (WEB_UI / "entries.js").resolve().as_uri()
    module_urls = [path.resolve().as_uri() for path in component_ui_modules()]
    script = f"""
import assert from 'node:assert/strict';
import {{ createHost, createRegistry }} from {json.dumps(components_url)};
import * as entries from {json.dumps(entries_url)};

const reg = createRegistry();
const host = createHost({{
  api: {{ look: async () => ({{}}), change: async () => ({{}}) }},
  dom: {{
    $: () => null,
    el: (tag, cls, text) => ({{
      tag, cls, text, children: [],
      append(...nodes) {{ this.children.push(...nodes); }},
    }}),
    rowOf: () => null,
    showPanel: () => {{}},
    state: {{
      jobs: new Map(), stoppingJobs: new Set(),
      expandedJobs: new Map(), modelDirectories: new Map(),
    }},
    actionDialog: () => ({{ append() {{}} }}),
    tokens: (n) => String(n),
    failureDetails: () => ({{}}),
    modelFailureView: () => ({{}}),
  }},
  entries,
  models: {{
    acceptModelDirectory: () => true,
    clearModelFeatures: () => {{}},
    editModelWindow: async () => false,
    nextModelVersion: () => 1,
  }},
  drawDetails: () => {{}},
}}, reg);

for (const url of {json.dumps(module_urls)}) {{
  const mod = await import(url);
  assert.equal(typeof mod.register, 'function', url);
  await mod.register(host);
}}

assert.equal(typeof reg.getAsk('secret'), 'function');
assert.equal(typeof reg.getAsk('sign_in'), 'function');
assert.equal(typeof reg.getEntry('context/compaction_handoff'), 'function');
assert.equal(typeof reg.getEntry('context/compaction_failed'), 'function');
assert.equal(typeof reg.getEntry('context/nothing_to_compact'), 'function');
assert.equal(reg.toolActions().length, 1);
assert.deepEqual(reg.panels().map(p => p.id), ['orchestration', 'tasks', 'files', 'desktop']);
assert.deepEqual(reg.settingsTabs(), []);
assert.equal(typeof reg.getAccount("model").panel, "function");
assert.equal(reg.sessionBadges().length, 1);
assert.equal(reg.getCommand('/rounds'), null);
assert.equal(typeof reg.getCommand('/compact'), 'function');
assert.equal(typeof reg.getCommand('/jobs'), 'function');
assert.equal(typeof reg.getCommand('/permissions'), 'function');
assert.equal(typeof reg.getCommand('/attach'), 'function');
assert.equal(typeof reg.getEntry('attachments/file'), 'function');
assert.equal(reg.composers().length, 2);
"""
    ran = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_web_feature_reads_follow_external_account_changes():
    run_web_script(COMPOSER_DOM + r"""
let registrationId = 'first';
mockFetch(() => ({ ok: true, registration_id: registrationId }));
assert.equal((await modelCapabilities('fixture/model', true)).registration_id, 'first');
registrationId = 'second';
assert.equal((await modelCapabilities('fixture/model', true)).registration_id, 'second');
assert.equal(requests.length, 2);
""")


def test_web_model_sign_in_dispatches_both_flows_and_exact_account_actions():
    module = (ROOT / "components/model/web_ui/ui.js").as_uri()
    run_web_script(f"const {{ register }} = await import({json.dumps(module)});\n" + r"""
const body = new Node();
Object.defineProperty(Node.prototype, 'isConnected', {
  get() { return this === body || Boolean(this.parentNode?.isConnected); },
});
Node.prototype.focus = function () {};
Node.prototype.before = function (node) { this.parentNode.insertBefore(node, this); };
globalThis.setTimeout = () => 0;

document.createElement = tag => Object.assign(new Node(), { tag });

function find(predicate, node = body) {
  if (predicate(node)) return node;
  for (const child of node.children) {
    const match = find(predicate, child);
    if (match) return match;
  }
}
const button = text => find(node => node.tag === 'button' && node.textContent === text);
const device = { name: 'device', title: 'Device server', auth: 'device_fixture',
  auth_title: 'Fixture Device', auth_flow: 'device_code', accounts: [] };
const browser = { name: 'browser', title: 'Browser server', auth: 'browser_fixture',
  auth_title: 'Fixture Browser', auth_flow: 'pkce_loopback',
  account: { registration_id: 'active', account_label: 'Current',
    agent_name_hint: 'ZERO (workstation)', signed_in: true, active: true },
  accounts: [
    { registration_id: 'active', account_label: 'Current',
      agent_name_hint: 'ZERO (workstation)', signed_in: true, active: true },
    { registration_id: 'pending', account_label: 'Other', agent_name_hint: null, disconnect_pending: true },
  ], pending_login: {
    login_id: 'browser-login', auth_url: 'https://login.example.test/authorize',
    supports_manual_callback: true,
  } };
let panel;
const sent = [];
const dialog = { open: true };
let selected = device;
function display() {
  body.replaceChildren();
  panel(selected, body, new Node(), new Node(), display, () => {});
}
register({
  api: {
    look: async () => ({ servers: [device, browser] }),
    async change(message, fields) {
      sent.push({ message, ...fields });
      if (message === 'model/server/login_start' && fields.name === device.name) {
        device.pending_login = { login_id: 'device-login', user_code: 'PUBLIC-42',
          verification_uri: 'https://login.example.test/verify' };
        return device.pending_login;
      }
      if (message === 'model/server/login_complete') {
        delete browser.pending_login;
        return { status: 'completed' };
      }
      if (message === 'model/server/logout') {
        if (fields.force_local) browser.accounts.pop();
        return { revocation: fields.force_local ? 'local_only_forced' : 'pending_remote_confirmation' };
      }
      assert.fail(message);
    },
  },
  dom: { state, actionButton, actionForm, inputField, $: () => dialog, el: (tag, cls, text) => Object.assign(new Node(), {
    tag, className: cls || '', textContent: text || '',
  }) },
  models: { acceptModelDirectory: () => true, nextModelVersion: () => 1 },
  account: (owner, provider) => {
    assert.equal(owner, "model");
    assert.equal(typeof provider.panel, "function");
    assert.equal(typeof provider.connection, "function");
    panel = provider.panel;
  },
});
display();
await button('Sign in with Fixture Device').fire('click');
assert.deepEqual(sent[0], { message: 'model/server/login_start', name: 'device' });
assert.ok(find(node => node.textContent === 'Enter code PUBLIC-42 at https://login.example.test/verify'));
assert.equal(button('Finish sign-in'), undefined);

selected = browser;
display();
const form = find(node => node.tag === 'form');
const input = find(node => node.tag === 'input');
assert.equal(input.type, 'password');
const callback = 'http://127.0.0.1:1457/auth/callback?code=fixture';
input.value = callback;
form.listeners.get('submit')({ preventDefault() {} });
assert.equal(input.value, '');
assert.deepEqual(sent[1], { message: 'model/server/login_complete', name: 'browser',
  login_id: 'browser-login', callback_url: callback });
await new Promise(resolve => setImmediate(resolve));
assert.ok(find(node => node.textContent === 'Other · Disconnect pending'));
await button('Retry disconnect').fire('click');
await button('Clear locally').fire('click');
assert.deepEqual(sent.slice(2), [false, true].map(force_local => ({
  message: 'model/server/logout', name: 'browser', registration_id: 'pending', force_local,
})));
assert.ok(find(node => node.textContent === 'Current · ZERO (workstation) · Active'));
assert.ok(find(node => node.textContent === 'Current · ZERO (workstation)'));
""")


def test_logo_assets_match_the_generator_and_keep_motion_inline():
    from dev.web_media import draw

    for dark in (False, True):
        theme = "dark" if dark else "light"
        for name in ("favicon", "wordmark"):
            icon = name == "favicon"
            layer = "still" if icon else "grid"
            mark = (WEB_UI / f"{name}-{theme}-{layer}.svg").read_text(encoding="utf-8")
            assert mark == draw(icon=icon, dark=dark)
            root = ElementTree.fromstring(mark)
            assert root.findall(".//{*}animate") == []
            if icon:
                assert len(root.findall(".//{*}circle")) == 81
                assert len(root.findall(".//{*}g[@class='dot-ring']/{*}circle")) == 16
            else:
                from dev.web_media import LOOP
                dots = {(int(node.get("cx")), int(node.get("cy"))) for node in root.findall(".//{*}circle")}
                assert len(dots) == 23 * 7 - 16
                assert dots.isdisjoint((196 + x * 10, 16 + y * 10) for x, y in LOOP)
            assert "<style" not in mark and " style=" not in mark
            assert not (WEB_UI / f"{name}-{theme}.svg").exists()


def test_the_clockwise_trail_advances_one_dot_per_step():
    from dev.web_media import LOOP, trail_colours

    css = (WEB_UI / "comet.css").read_text(encoding="utf-8")
    for head, tail in (("#ff6157", "#303132"), ("#c92e26", "#ecebea")):
        assert f"--ring-head: {head}" in css and f"--ring-tail: {tail}" in css
        colours = trail_colours(head, tail)
        assert len(set(colours)) == len(LOOP) == 16
        assert colours[0] == head and colours[-1] == tail
    assert "0%, 100% { fill: var(--ring-head); }" in css
    assert "93.75% { fill: var(--ring-tail); }" in css
    assert "animation: dot-chase 1.6s linear infinite" in css
    assert "animation-delay: calc(var(--age) * -100ms)" in css
    for index in range(16):
        assert f"nth-child({index + 1}) {{ --age: {-index % 16}; }}" in css
    assert '[data-logo-motion="off"] .dot-ring circle { animation: none; }' in css
    reduced = css.split("prefers-reduced-motion: reduce")[1]
    assert ':not([data-logo-motion="on"]) .dot-ring circle { animation: none; }' in reduced
    expected = [[x * 10 + 16, y * 10 + 16] for x, y in LOOP]
    run_web_script(f"""
import {{ dotRing }} from '{WEB_UI.resolve().as_uri()}/icons.js';
for (const wordmark of [true, false]) {{
  const dots = dotRing(wordmark).children;
  assert.equal(dots.length, 16);
  assert.deepEqual(dots.map(dot => [+dot.cx - (wordmark ? 180 : 0), +dot.cy]),
    {json.dumps(expected)});
}}
""")


def test_web_settings_renders_subagent_controls_and_round_trips_false():
    """Current session settings render subagents, subagent_model, and subagent_effort controls,
    sends session/set with boolean false and null resets, and preserves false on redraw."""
    root = WEB_UI.resolve().as_uri()
    script = f"""
import assert from 'node:assert/strict';
import {{ $, state }} from '{root}/dom.js';
import {{ drawDetails, initDetails }} from '{root}/details.js';
import {{ openSettings }} from '{root}/settings.js';
""" + TIMELINE_DOM + r"""
class DomNode extends Node {
  constructor(tag = 'div') {
    super();
    this.tag = tag;
    this.tagName = tag.toUpperCase();
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
  }
  setAttribute(key, value) { this[key] = value; }
  getAttribute(key) { return this[key] ?? null; }
  contains() { return false; }
  closest() { return null; }
  querySelectorAll() { return []; }
  querySelector(selector) {
    const setting = selector.match(/^\[data-session-setting="([^"]+)"\]$/)?.[1];
    if (setting) {
      for (const child of this.children) {
        if (child.dataset.sessionSetting === setting) return child;
        const found = child.querySelector(selector);
        if (found) return found;
      }
      return null;
    }
    return super.querySelector(selector);
  }
}

const details = new DomNode('aside');
const usage = new DomNode('div');
const frame = new DomNode('div');
nodes.set('details', details);
nodes.set('usage', usage);
nodes.set('frame', frame);
globalThis.document = {
  createElement: tag => new DomNode(tag),
  createElementNS: (namespace, tag) => new DomNode(tag),
  createTextNode: text => Object.assign(new DomNode('#text'), { textContent: text }),
  getElementById: id => nodes.get(id) || details.querySelector('#' + id),
  querySelectorAll: () => [],
  activeElement: null,
};
globalThis.window = {
  addEventListener() {},
  dispatchEvent() {},
};
globalThis.CustomEvent = class { constructor(type) { this.type = type; } };

const sent = [];
let rejectNextSet = false;
globalThis.fetch = async (_, options) => {
  const payload = JSON.parse(options.body);
  sent.push(payload);
  if (payload.message === 'model/features') {
    if (payload.model === 'alt/sub-model') {
      return Response.json({ ok: true, thinking_effort: { values: ['default', 'medium', 'max'], exhaustive: true } });
    }
    return Response.json({ ok: true, thinking_effort: { values: ['default', 'low', 'high'], exhaustive: true } });
  }
  if (payload.message === 'model/utilities') {
    return Response.json({ ok: true, capabilities: {} });
  }
  if (payload.message === 'model/window') {
    return Response.json({ ok: true, context_window: 128000, source: 'catalog' });
  }
  if (payload.message === 'session/set') {
    if (rejectNextSet) {
      rejectNextSet = false;
      return Response.json({ ok: false, error: 'Refused by server' });
    }
    const { message, session, id, ...rest } = payload;
    return Response.json({ ok: true, set: rest, next_turn: false });
  }
  return Response.json({ ok: true });
};

state.hello = {
  modes: [{ name: 'workspace', about: 'Workspace' }],
  networks: [{ name: 'off', about: 'Off' }, { name: 'on', about: 'On' }],
};
state.modelDirectories.set('default', { models: ['test/model', 'alt/sub-model'] });
state.settings = [
  { name: 'network', label: 'Network', kind: 'choice', group: 'Default', shown: true, value: 'on' },
  { name: 'subagents', label: 'Subagents', kind: 'boolean', default: true, value: true },
  { name: 'subagent_model', label: 'Subagent model', kind: 'model', unset_means: 'session model', empty_means_none: true, value: null },
  { name: 'subagent_effort', label: 'Subagent effort', kind: 'effort', unset_means: 'inherit session effort', empty_means_none: true, value: null },
];
const row = {
  id: 'sess-1', title: 'Test', workspace: '/tmp', mode: 'workspace',
  network: 'on', model: 'test/model', state: 'idle', pending: [],
};
state.sessions = [row];
state.sessionMap = new Map([[row.id, row]]);
state.open = row.id;
state.runsWith = {
  mode: 'workspace', network: 'on', model: 'test/model',
  thinking_effort: 'default', subagents: true,
  subagent_model: null, subagent_effort: null,
};

initDetails({ root: details });
await drawDetails();
assert.equal(details.querySelector('[data-session-setting="subagents"]'), null);
assert.ok(details.querySelector('[data-session-setting="model"]'));
const body = new DomNode();
nodes.set('settings-body', body);
nodes.set('settings-dialog', Object.assign(new DomNode(), { open: true }));
nodes.set('settings-current', new DomNode());
nodes.set('settings-close', new DomNode());
nodes.set('settings-discard', new DomNode());
nodes.set('build-info', new DomNode());
nodes.set('settings-tabs', new DomNode());
await openSettings();
const subagentsInput = body.querySelector('[data-session-setting="subagents"]');
const subModelInput = body.querySelector('[data-session-setting="subagent_model"]');
const subEffortInput = body.querySelector('[data-session-setting="subagent_effort"]');
assert.ok(subagentsInput, 'subagents control missing');
assert.ok(subModelInput, 'subagent_model control missing');
assert.ok(subEffortInput, 'subagent_effort control missing');
assert.equal(subagentsInput.type, 'checkbox');
assert.equal(subagentsInput.checked, true);
assert.equal(subModelInput.value, '');
assert.equal(subEffortInput.value, '');

const tick = () => new Promise(resolve => setImmediate(resolve));
const optionValues = select => select.children.filter(c => c.tagName === 'OPTION').map(c => c.value);

// Wait for initial subagentCapabilities() fetch to populate subagent_effort from test/model.
await tick();
await tick();
assert.deepEqual(optionValues(subEffortInput), ['', 'default', 'low', 'high']);

// Toggle subagents -> false and verify session/set payload and state update.
subagentsInput.checked = false;
subagentsInput.fire('change');
await Promise.all([...state.settingUpdates]);
await tick();
const setSubagents = sent.find(item => item.message === 'session/set' && 'subagents' in item);
assert.equal(setSubagents.subagents, false);
assert.equal(state.runsWith.subagents, false);

// Reopen the settings for this session. The saved false still overrides default true.
await drawDetails();
await openSettings();
await tick();
await tick();
const subagentsRedrawn = body.querySelector('[data-session-setting="subagents"]');
assert.equal(subagentsRedrawn.checked, false);

// Verify supported effort 'high' exists as a rendered <option> BEFORE selecting it.
const redrawnEffort = body.querySelector('[data-session-setting="subagent_effort"]');
assert.ok(optionValues(redrawnEffort).includes('high'), 'high option missing before selection');
redrawnEffort.value = 'high';
redrawnEffort.fire('change');
await Promise.all([...state.settingUpdates]);
assert.equal(state.runsWith.subagent_effort, 'high');

// Switching subagent_model refreshes subagent_effort's options from the new model's capabilities.
const redrawnModel = body.querySelector('[data-session-setting="subagent_model"]');
redrawnModel.value = 'alt/sub-model';
redrawnModel.fire('change');
await Promise.all([...state.settingUpdates]);
await tick();
await tick();
assert.equal(state.runsWith.subagent_model, 'alt/sub-model');
assert.ok(optionValues(redrawnEffort).includes('max'), 'max option missing after model switch');
assert.ok(optionValues(redrawnEffort).includes('medium'), 'medium option missing after model switch');
redrawnEffort.value = 'max';
redrawnEffort.fire('change');
await Promise.all([...state.settingUpdates]);
assert.equal(state.runsWith.subagent_effort, 'max');

// Reset both back to unset (null) and verify options refresh back to session model.
redrawnEffort.value = '';
redrawnEffort.fire('change');
await Promise.all([...state.settingUpdates]);
redrawnModel.value = '';
redrawnModel.fire('change');
await Promise.all([...state.settingUpdates]);
await tick();
await tick();
assert.equal(state.runsWith.subagent_model, null);
assert.equal(state.runsWith.subagent_effort, null);
assert.deepEqual(optionValues(redrawnEffort), ['', 'default', 'low', 'high']);

// Error rollback on checkbox restores previous false value.
rejectNextSet = true;
subagentsRedrawn.checked = true;
subagentsRedrawn.fire('change');
await Promise.allSettled([...state.settingUpdates]);
assert.equal(subagentsRedrawn.checked, false);

assert.equal(details.querySelector('[data-session-setting="network"]'), null);
const network = body.querySelector('[data-session-setting="network"]');
assert.equal(network.isConnected, true);
const alerts = [];
document.body = new DomNode();
document.body.append = node => {
  assert.ok(node.classList.contains('notification'));
  alerts.push(node.firstElementChild.textContent);
};
window.setTimeout = () => {};
assert.deepEqual(optionValues(network), ['off', 'on']);
assert.equal(network.value, 'on');
network.value = 'off';
network.fire('change');
assert.equal(state.settingUpdates.size, 1);
await Promise.all(state.settingUpdates);
assert.equal(state.settingUpdates.size, 0);
assert.equal(row.network, 'off');
assert.equal(state.runsWith.network, 'off');
assert.equal(state.settings.find(s => s.name === 'network').value, 'on');
assert.equal(state.settingsDraft.size, 0);
rejectNextSet = true;
network.value = 'on';
network.fire('change');
const [failure] = await Promise.allSettled(state.settingUpdates);
assert.equal(failure.status, 'rejected');
assert.equal(state.settingUpdates.size, 0);
assert.equal(network.value, 'off');
assert.equal(row.network, 'off');
assert.deepEqual(alerts, []);
rejectNextSet = true;
network.value = 'on';
network.fire('change');
nodes.get('settings-dialog').open = false;
const [closedFailure] = await Promise.allSettled(state.settingUpdates);
assert.equal(closedFailure.status, 'rejected');
assert.equal(row.network, 'off');
assert.equal(alerts.length, 1);
assert.match(alerts[0], /Session network.*Refused by server/);

// A new draft follows saved defaults without pinning them. An explicit reset wins on redraw.
nodes.get('settings-dialog').open = true;
state.open = null;
state.newSession = { model: 'test/model', network: 'on' };
state.runsWith = state.newSession;
state.settings.find(s => s.name === 'subagents').value = false;
state.settings.find(s => s.name === 'subagent_model').value = 'alt/sub-model';
state.settings.find(s => s.name === 'subagent_effort').value = 'max';
const editsBefore = sent.filter(item => item.message === 'session/set').length;
const draftControl = name => body.querySelector('[data-session-setting="' + name + '"]');
await openSettings();
await tick();
await tick();
assert.equal(draftControl('subagents').checked, false);
assert.equal(draftControl('subagent_model').value, 'alt/sub-model');
assert.equal(draftControl('subagent_effort').value, 'max');
assert.ok(optionValues(draftControl('subagent_effort')).includes('max'));
assert.deepEqual(state.newSession, { model: 'test/model', network: 'on' });
for (const name of ['subagent_effort', 'subagent_model']) {
  const control = draftControl(name);
  control.value = '';
  control.fire('change');
  await Promise.all(state.settingUpdates);
}
await openSettings();
await tick();
await tick();
assert.equal(draftControl('subagent_model').value, '');
assert.equal(draftControl('subagent_effort').value, '');
assert.deepEqual(optionValues(draftControl('subagent_effort')), ['', 'default', 'low', 'high']);
assert.deepEqual(state.newSession, {
  model: 'test/model', network: 'on', subagent_effort: null, subagent_model: null,
});
assert.equal(sent.filter(item => item.message === 'session/set').length, editsBefore);
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_archive_session_and_initialize_a_draft_through_the_same_send_lane():
    run_web_script(COMPOSER_DOM + r"""
state.hello = { commands: { '/archive': 'Archive', '/init': 'Initialize' },
  init_request: 'Discover instructions.' };
const pinned = { workspace: '/project', project_id: 'p', network: 'off', mode: 'readOnly',
  model: 'test/model', thinking_effort: 'high' };
state.newSession = { ...pinned, _explicitModel: true, _explicitEffort: true };
state.runsWith = state.newSession;
mockFetch(async payload => {
  if (payload.message === 'model/features') return waiting;
  return { ok: true, session: 'made', admitted: true, handled_as: 'started' };
});
initComposer({ openSession(session) { state.open = session; state.newSession = null; } });
type('/init include the build steps');
await send();
const start = requests.find(payload => payload.message === 'session/send');
for (const [name, value] of Object.entries(pinned)) assert.equal(start[name], value);
assert.equal(start.text, 'Discover instructions.\n\ninclude the build steps');
state.sessionMap.set('made', { id: 'made' });
await runCommand('/archive');
assert.equal(requests.find(r => r.message === 'session/archive').branch, undefined);
state.sessionMap.get('made').archived = true;
await runCommand('/archive');
assert.equal(requests.find(r => r.message === 'session/unarchive').branch, undefined);
""")


@pytest.mark.parametrize("evidence", ["journal", "receipt", "reconnect", "late-journal", "retry"])
def test_accepted_submit_survives_two_lost_acknowledgements(evidence):
    run_web_script(COMPOSER_DOM + f"const evidence = {json.dumps(evidence)};\n" + r"""
const composer = await import(composerUrl);
state.open = 'existing';
state.runsWith = { model: 'test/model', thinking_effort: 'high' };
initComposer({});
const ids = [];
let offline = evidence === 'reconnect';
mockFetch(async payload => {
  if (payload.message === 'model/features') return waiting;
  if (payload.message === 'session/deliveries') {
    if (offline) throw new Error('Offline');
    assert.deepEqual(payload.ids, [ids[0]]);
    if (evidence === 'late-journal' || evidence === 'retry') return { ok: true, deliveries: {} };
    return { ok: true, deliveries: { [ids[0]]: 'done' } };
  }
  ids.push(payload.id);
  if (evidence === 'journal') composer.deliveryRecorded(payload.id);
  if (evidence === 'retry' && ids.length > 2) return { ok: true, handled_as: 'started' };
  throw new Error('Lost HTTP acknowledgement');
});
type('accepted');
attach('one');
const inflight = send();
type('newer text');
attach('two');
await inflight;
assert.equal(ids.length, 2);
assert.equal(ids[0], ids[1]);
if (['late-journal', 'retry'].includes(evidence)) {
  assert.deepEqual(pendingSends().map(item => item.id), [ids[0]]);
  assert.equal($('text').value, 'newer text');
  assert.deepEqual(attached(), ['two']);
  if (evidence === 'late-journal') composer.deliveryRecorded(ids[0]);
  else {
    const button = $('composer-attachments').children.find(item => item.textContent.startsWith('Retry delivery'));
    assert.ok(button);
    await button.fire('click');
    const sends = requests.filter(item => item.id === ids[0]);
    assert.equal(sends.length, 3);
    assert.deepEqual(sends[2], sends[0]);
  }
}
if (offline) {
  assert.deepEqual(pendingSends().map(item => item.id), [ids[0]]);
  offline = false;
  await composer.checkDeliveries(state.open);
}
assert.deepEqual(pendingSends(), []);
assert.equal($('text').value, 'newer text');
assert.deepEqual(attached(), ['two']);
""")


def test_files_tab_counts_a_seen_write_and_its_git_snapshot_once():
    root = WEB_UI.resolve().as_uri()
    files = (ROOT / "components" / "worktrees" / "web_ui" / "ui.js").resolve().as_uri()
    run_web_script(f"""
import {{ PanelHost }} from '{root}/panels.js';
import * as entries from '{root}/entries.js';
import {{ register }} from '{files}';
""" + r"""
const host = new PanelHost();
const tab = {button: new Node(), badge: new Node()};
register({api: {}, dom: {state}, entries, registerPanel: panel => tab.panel = panel});
host.tabs.set("files", tab);
Object.assign(state, {open: "test", openVersion: 1, git: {head_sha: "base", changed_files: []}});
host.beginSession();
function check(viewed, expected, record) {
  host.signal(tab, viewed, record);
  assert.equal(tab.button.title, "Files & Diff" + (expected ? " · New activity" : ""));
  assert.equal(tab.badge.hidden, !expected);
}
const tool = (seq, name) => ({seq, type: "tools/result", fields: {tool: name, ran: true},
  entries: name === "run_command" ? [] : [
    {type: "worktrees/file_revision", fields: {path: "file", revision: seq === 10 ? "first" : "third"}},
  ],
});
check(true, false, tool(10, "write_file"));
check(false, false);
// An older read must not consume the acknowledgment.
state.gitThrough = 9;
state.git = {...state.git};
check(false, false);
state.gitThrough = 10;
state.git = {head_sha: "base", changed_files: ["file"], change_revision: "first", path_revisions: {file: "first"}};
check(false, false);
check(false, false, tool(11, "run_command"));
state.gitThrough = 11;
state.git = {...state.git, change_revision: "second", path_revisions: {file: "second"}};
check(false, true);
check(true, false);
state.git = {...state.git};
check(false, false);
check(false, true, tool(12, "edit_file"));
check(true, false);
state.gitThrough = 12;
state.git = {...state.git, change_revision: "third", path_revisions: {file: "third"}};
check(false, false);
""")


@pytest.mark.parametrize("change", ["other_path", "head", "dirty_again", "unrelated_path", "only_writes"])
def test_files_tab_only_acknowledges_the_viewed_write_in_a_settled_snapshot(change):
    root = WEB_UI.resolve().as_uri()
    files = (ROOT / "components" / "worktrees" / "web_ui" / "ui.js").resolve().as_uri()
    run_web_script(f"""
import {{ PanelHost }} from '{root}/panels.js';
import * as entries from '{root}/entries.js';
import {{ register }} from '{files}';
const scenario = {json.dumps(change)};
""" + r"""
const host = new PanelHost();
const tab = {button: new Node(), badge: new Node()};
register({api: {}, dom: {state}, entries, registerPanel: panel => tab.panel = panel});
host.tabs.set("files", tab);
const dirty = scenario === "dirty_again";
Object.assign(state, {open: "test", openVersion: 1, gitThrough: 9, git: {
  head_sha: "base", changed_files: dirty ? ["foo", "bar"] : [], change_revision: "initial",
  path_revisions: dirty ? {foo: "initial", bar: "initial"} : {},
}});
host.beginSession();
function result(seq, tool, args) {
  return {seq, entry: {type: "tools/result", fields: {tool, ran: true, arguments: JSON.stringify(args)},
    entries: args.path ? [{type: "worktrees/file_revision", fields: {path: args.path, revision: "settled"}}] : [],
  }};
}
host.signal(tab, true, result(10, "write_file", {path: "foo"}));
host.signal(tab, false);
assert.equal(tab.badge.hidden, true);
const onlyWrites = scenario === "only_writes";
if (onlyWrites) host.signal(tab, true, result(11, "edit_file", {path: "bar"}));
else host.signal(tab, false, result(11, "run_command", {
  command: scenario === "head" ? "git commit -am edit" : "echo edit >> bar",
}));
assert.equal(tab.badge.hidden, true);
state.gitThrough = 12;
state.git = {
  head_sha: scenario === "head" ? "next" : "base",
  changed_files: scenario === "head" ? ["foo"] : scenario === "unrelated_path" ? ["bar"] : ["foo", "bar"],
  change_revision: "settled",
};
state.git.path_revisions = Object.fromEntries(state.git.changed_files.map(path => [path, "settled"]));
host.signal(tab, false);
assert.equal(tab.button.title, onlyWrites ? "Files & Diff" : "Files & Diff · New activity");
assert.equal(tab.badge.hidden, onlyWrites);
host.signal(tab, true);
host.signal(tab, false);
assert.equal(tab.badge.hidden, true);
""")


@pytest.mark.parametrize("original, dirty, command, unread", [
    pytest.param(None, ["bar"], "echo edit >> bar", True, id="other-dirty-file"),
    pytest.param(None, ["foo"], "cat foo", False, id="read-only"),
    pytest.param(None, ["foo"], "echo edit >> foo", True, id="same-file-again"),
    pytest.param(None, ["foo"], "git commit --allow-empty -m next", True, id="head-only"),
    pytest.param("base", ["foo", "bar"], "git add bar", True, id="stage-other-dirty-file"),
    pytest.param("base", ["foo"], "git restore -- foo", True, id="restore-after-write"),
    pytest.param("viewed", ["foo"], "cat foo", False, id="write-restores-head"),
    pytest.param("base", [], "git restore -- foo", True, id="restore-to-initially-clean"),
])
def test_files_tab_matches_the_actual_write_revision_before_settlement(
    tmp_path, scripted, original, dirty, command, unread,
):
    from components.worktrees.git_state import collect_git_state

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=workspace, capture_output=True, check=True).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    if original is not None:
        for name in ("foo", "bar"):
            (workspace / name).write_text(original)
        git("add", "foo", "bar")
    git("commit", "--allow-empty", "-m", "base")
    for name in dirty:
        (workspace / name).write_text("dirty")
    before = collect_git_state(workspace)
    assert set(before["changed_files"]) == set(dirty)
    session, _ = scripted([
        {"tools": [("read_file", {"path": "foo"})]},
        {"tools": [("write_file", {"path": "foo", "content": "viewed"})]},
        {"tools": [("run_command", {"command": command})]},
        {"content": "done"},
    ])
    session.run_turn("Update foo and run the command.")
    after = collect_git_state(workspace)
    restored = command == "git restore -- foo"
    assert (workspace / "foo").read_text().startswith("base" if restored else "viewed")
    if command.startswith("echo"):
        assert (workspace / dirty[0]).read_text().endswith("edit\n")
    if command == "git add bar":
        assert git("diff", "--cached", "--name-only") == b"bar\n"
    if restored or original == "viewed":
        assert not after["dirty"]
    assert (before["head_sha"] != after["head_sha"]) == command.startswith("git commit")
    write, shell = [r for r in replies.records(session.log.records())
                    if r["entry"]["type"] == "tools/result"
                    and r["entry"]["fields"]["tool"] in ("write_file", "run_command")]
    assert shell["entry"]["fields"]["fields"]["exit_code"] == 0
    stamp, = [e["fields"] for e in write["entry"]["entries"] if e["type"] == "worktrees/file_revision"]
    assert stamp["path"] == "foo"
    settled = after.get("path_revisions", {}).get("foo", "clean")
    assert (stamp["revision"] != settled) == (restored or command == "echo edit >> foo")
    root = WEB_UI.resolve().as_uri()
    files = (ROOT / "components" / "worktrees" / "web_ui" / "ui.js").resolve().as_uri()
    run_web_script(f"""
import {{ PanelHost }} from '{root}/panels.js';
import * as entries from '{root}/entries.js';
import {{ register }} from '{files}';
const [before, write, shell, after, unread] = {json.dumps([before, write, shell, after, unread])};
""" + r"""
const host = new PanelHost();
const tab = {button: new Node(), badge: new Node()};
register({api: {}, dom: {state}, entries, registerPanel: panel => tab.panel = panel});
host.tabs.set("files", tab);
Object.assign(state, {open: "test", openVersion: 1, gitThrough: write.seq - 1, git: before});
host.beginSession();
host.signal(tab, true, write);
host.signal(tab, false);
assert.equal(tab.badge.hidden, true);
host.signal(tab, false, shell);
assert.equal(tab.badge.hidden, true);
state.gitThrough = shell.seq + 1;
state.git = after;
host.signal(tab, false);
assert.equal(tab.badge.hidden, !unread);
assert.equal(tab.button.title, unread ? "Files & Diff · New activity" : "Files & Diff");
host.signal(tab, true);
host.signal(tab, false);
assert.equal(tab.badge.hidden, true);
""")
