"""The plain commands (apps/cli/commands.py): every message has a command by
its own name, or a stated reason it has none (only a screen needs it); each
command sends its message and no other that acts; `session send` prints one
result object with --json."""

import io
import json
from contextlib import contextmanager

import pytest

from apps.cli import commands
from apps.cli import main as zero
from client import connection as wire
from client.connection import Connection
from protocol import messages

ROW = {"id": "s1-abc", "state": "idle", "mode": "workspace", "model": "m",
       "workspace": "/w", "title": "A session", "updated_at": 0, "ask": None}
SETTLED = {"settled": {"ask": None}}
RUNS_WITH = {"mode": "workspace", "model": "m", "workspace": "/w",
             "thinking_effort": "high"}

# One command for each message that has one: what it is typed as. A message
# with no line here and no reason in NO_COMMAND fails the test below, so a
# new message comes with its command or the reason it has none
SAMPLES = {
    "prompts/list": ["system-prompt", "list"],
    "prompts/render": ["system-prompt", "render"],
    "prompts/show": ["system-prompt", "show", "prompt.identity"],
    "prompts/set": ["system-prompt", "set", "prompt.identity", "--text", "Hi", "--revision", "r"],
    "prompts/reset": ["system-prompt", "reset", "prompt.identity", "--revision", "r"],
    "credentials/status": ["credentials", "status"],
    "credentials/list": ["credentials", "list", "--owner", "model", "--limit", "1"],
    "credentials/answer": ["credentials", "answer", "s1", "--cancel"],
    "computer/status": ["computer", "status", "--session", "s1"],
    "computer/sign_in_done": ["computer", "resume", "s1", "--cancel"],
    "computer/close": ["computer", "close", "s1", "--surface", "virtual"],
    "session/start": ["session", "start", "My session", "--network", "off"],
    "session/send": ["session", "send", "hi", "--no-wait"],
    "session/continue": ["session", "continue", "s1", "--no-wait"],
    "session/stop": ["session", "stop", "s1"],
    "session/list": ["session", "list", "--all"],
    "session/read": ["session", "read", "s1"],
    "session/watch": ["session", "watch", "s1", "--until-settled"],
    "session/wait_sessions": ["session", "wait", "s1:0", "--timeout", "1"],
    "session/cleanup_worktree": ["session", "cleanup-worktree", "s1"],
    "session/rename": ["session", "rename", "s1", "A title"],
    "session/compact": ["session", "compact", "s1"],
    "session/rewind": ["session", "rewind", "s1", "12"],
    "session/fork": ["session", "fork", "s1"],
    "session/archive": ["session", "archive", "s1"],
    "session/unarchive": ["session", "unarchive", "s1"],
    "session/delete": ["session", "delete", "s1"],
    "session/set": ["session", "set", "s1", "--mode", "readOnly"],
    "session/project_set": ["session", "project", "s1", "proj_1"],
    "session/search": ["session", "search", "nginx", "port"],
    "project/list": ["project", "list"],
    "project/add": ["project", "add", "/tmp"],
    "project/remove": ["project", "remove", "proj_1"],
    "project/rename": ["project", "rename", "proj_1", "Renamed"],
    "agent/start": ["agent", "start", "Hello"],
    "agent/send": ["agent", "send", "s1", "Hello"],
    "agent/wait": ["agent", "wait", "s1"],
    "agent/read": ["agent", "read", "s1"],
    "agent/stop": ["agent", "stop", "s1"],
    "agent/list": ["agent", "list"],
    "board/command": ["agent", "board", "open"],
    "attachment/add": ["attachment", "add", "/tmp/sample.txt"],
    "attachment/list": ["attachment", "list"],
    "attachment/get": ["attachment", "get", "att_1"],
    "attachment/prune": ["attachment", "prune"],
    "job/list": ["job", "list"],
    "job/read": ["job", "read", "j1"],
    "job/stop": ["job", "stop", "j1"],
    "grant/list": ["grant", "list", "s1"],
    "grant/forget": ["grant", "forget", "s1", "g1"],
    "model/list": ["model", "list"],
    "model/window": ["model", "window", "deepseek/swift"],
    "model/features": ["model", "features", "deepseek/swift",
                       "--test"],
    "model/utilities": ["model", "utilities"],
    "model/server/list": ["model", "server", "list"],
    "model/server/probe": ["model", "server", "probe", "deepseek"],
    "model/server/connect": ["model", "server", "connect", "mine",
                               "--model", "small", "--url", "http://x/v1"],
    "model/server/disconnect": ["model", "server", "disconnect", "mine"],
    "mcp/list": ["mcp", "list"],
    "mcp/get": ["mcp", "get", "rea"],
    "mcp/add": ["mcp", "add", "rea", "--", "rea", "mcp"],
    "mcp/remove": ["mcp", "remove", "rea"],
    "mcp/logout": ["mcp", "logout", "rea"],
    "mcp/secret/set": ["mcp", "secret", "set", "rea", "TOKEN"],
    "setting/list": ["setting", "list"],
    "setting/set": ["setting", "set", "max_steps", "80"],
    "server/hello": ["server", "hello"],
    "server/stop": ["server", "stop"],
}
# Sent only to find what the command names: a session or a job by the start
# of its id
LOOKUPS = ("session/list", "job/list", "session/read")


def test_every_message_has_its_command_by_its_name_or_a_reason_it_has_none():
    assert set(SAMPLES) | set(commands.NO_COMMAND) == set(messages.MESSAGES)
    assert not set(SAMPLES) & set(commands.NO_COMMAND)
    assert all(commands.NO_COMMAND.values())
    command_names = {
        **{"prompts/" + action: ["system-prompt", action]
           for action in ("list", "render", "show", "set", "reset")},
        "board/command": ["agent", "board"],
        "computer/sign_in_done": ["computer", "resume"],
        "session/project_set": ["session", "project"],
        "session/wait_sessions": ["session", "wait"],
        "session/cleanup_worktree": ["session", "cleanup-worktree"],
    }
    for name, argv in SAMPLES.items():
        parts = command_names.get(name, name.split("/"))
        assert argv[:len(parts)] == parts, name


def test_a_message_with_no_command_is_not_typed():
    for name in commands.NO_COMMAND:
        with pytest.raises(SystemExit):
            commands.parser().parse_args(name.split("/") + ["s1", "3"])


def test_each_family_command_parses_and_the_server_ones_are_mains():
    for name, argv in SAMPLES.items():
        if name.startswith("server/"):
            _, args = zero.parser_for(argv)
            assert args.command == "server" and args.action == argv[1]
        else:
            _, args = zero.parser_for(argv)
            assert args.command == "family" and callable(args.handler)


class Recorder:
    """A Connection whose requests and streams are kept, not sent."""

    def __init__(self, monkeypatch, paths, private=False, sign_in=False):
        self.sent = []

        def fake_request(path, payload, timeout=30):
            self.sent.append(payload)
            if payload["message"].startswith("prompts/"):
                return {"ok": True, "blocks": [], "item": {"source": "Hi"},
                        "preview": {"model": "example", "system": "Hi", "tools": [],
                                    "count_method": "estimated", "tool_tokens": 0, "system_tokens": 1}}
            if payload["message"] == "credentials/status":
                return {"ok": True, "status": "Credential store is empty."}
            if payload["message"] == "credentials/list":
                return {"ok": True, "entries": [], "has_more": False}
            if payload["message"] == "credentials/answer":
                return {"ok": True, "saved": False}
            if payload["message"] == "computer/status":
                return {"ok": True, "backends": {}, "sessions": [], "paused": []}
            if payload["message"] == "computer/sign_in_done":
                return {"ok": True, "completed": False}
            if payload["message"] == "computer/close":
                return {"ok": True, "closed": ["s1-abc"]}
            if payload["message"] == "session/fork":
                return {"ok": True, "session": ROW, "text": "first"}
            if payload["message"] == "session/wait_sessions":
                return {"ok": True, "timed_out": False, "ready": [{
                    "session_id": "s1-abc", "status": "answered", "seq": 2,
                    "last_actor": None, "reply": None, "pending_ask": None,
                    "git_state": None, "usage": None, "events": [],
                }]}
            if payload["message"] == "session/cleanup_worktree":
                return {
                    "ok": True, "session": "s1-abc", "cleaned": True,
                    "path": "/tmp/wt", "branch": "zero/s1",
                    "branch_kept": False, "commits_ahead": 0,
                }
            if payload["message"] == "board/command":
                return {"ok": True, "board": {"board_id": "one"}}
            if payload["message"] == "agent/list":
                return {"ok": True, "agents": []}
            if payload["message"] == "agent/wait":
                return {"ok": True, "receipts": [], "timed_out": True}
            if payload["message"].startswith("agent/"):
                return {"ok": True, "receipt": {
                    "kind": "agent",
                    "agent_id": "s1-abc", "state": "idle", "seq": 3, "from_user": [],
                    "reply": {"answer": "Ready.", "data": None},
                }}
            return {
                "ok": True, "sessions": [{**ROW, "ask": {
                    "id": "private-ask", "kind": "sign_in" if sign_in else "secret", "choices": [],
                }} if private or sign_in else ROW], "records": [], "earlier_count": 0,
                "runs_with": RUNS_WITH,
                "admitted": True, "session": "s1-abc", "handled_as": "started",
                "stopped": True, "withdrawn": [], "jobs": [],
                "grants": [], "output": "job output",
                "forgot": "g1", "servers": [], "notes": [],
                "server": {"name": "rea", "state": "ready", "tools": 0,
                           "command": "rea", "args": ["mcp"]},
                "default": None, "not_ready_reason": None, "url": "u", "models": [],
                "context_window": 128000, "source": "catalog",
                "automatic_window": 128000,
                "model": "mine/small", "removed": "mine",
                "default_unset": False, "settings": [], "error": None,
                "set": {"max_jobs": 80}, "next_turn": False, "trash": "t",
                "compacting": "now", "rewind": {"seq": 13}, "text": "first",
                "api": "responses", "measured_at": "2026-11-07T00:00:00",
                "features": {"strict_json": True, "json_mode": None, "prefill_progress": None},
                "thinking_effort": {"values": ["none", "low", "high", "max"],
                                    "thinking_toggle": False, "exhaustive": True},
                "attachment": {
                    "attachment_id": "att_1", "sha256": "0" * 64,
                    "name": "sample.txt", "media_type": "text/plain",
                    "size_bytes": 12, "state": "staged",
                },
                "attachments": [],
                "expired_staged": 0, "removed_blobs": 0,
                "freed_bytes": 0, "trashed_pruned": 0,
                "active_server": None, "capabilities": {},
                "revocation": "revoked", "ref_id": "mcp:rea", "parts": ["TOKEN"],
                "name": "rea", "var": "TOKEN",
                "projects": [],
                "project": {"project_id": "proj_1", "name": "Demo", "root": "/tmp", "created_at": 1.0},
                "project_id": "proj_1",
            }

        @contextmanager
        def fake_stream(connection, payload):
            self.sent.append(payload)
            yield iter([SETTLED, {"bye": "stopped"}])

        monkeypatch.setattr(wire, "request", fake_request)
        monkeypatch.setattr(Connection, "stream", fake_stream)
        self.connection = Connection(paths, source="test")


def test_session_compact_sends_the_words_after_the_session(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    argv = ["session", "compact", "s1", "keep", "the ports"]
    assert commands.run(argv, recorder.connection, out=[].append) == 0
    [sent] = [p for p in recorder.sent if p["message"] == "session/compact"]
    assert sent["instructions"] == "keep the ports"
    recorder = Recorder(monkeypatch, paths)
    commands.run(["session", "compact", "s1"], recorder.connection,
                 out=[].append)
    [sent] = [p for p in recorder.sent if p["message"] == "session/compact"]
    assert "instructions" not in sent


def test_each_command_sends_its_message_and_nothing_else_that_acts(
    monkeypatch, paths
):
    for name, argv in SAMPLES.items():
        if name.startswith("server/"):
            continue
        recorder = Recorder(monkeypatch, paths, private=name == "credentials/answer",
                            sign_in=name == "computer/sign_in_done")
        out = []
        stdin = io.StringIO("fixture-secret\n") if name == "mcp/secret/set" else None
        code = commands.run(argv, recorder.connection, out=out.append, stdin=stdin)
        assert code == 0, (name, out)
        sent = [p["message"] for p in recorder.sent]
        assert sent.count(name) == 1, (name, sent)
        assert set(sent) <= {name, *LOOKUPS}, (name, sent)
        for payload in recorder.sent:
            # Each request is one the protocol has, with its fields
            messages.request(payload["message"], **{
                k: v for k, v in payload.items() if k != "message"
            })


def test_json_prints_the_servers_reply_as_one_object(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    out = []
    assert commands.run(["job", "stop", "j1", "--json"], recorder.connection,
                        out=out.append) == 0
    assert len(out) == 1 and json.loads(out[0])["stopped"] is True


@pytest.mark.parametrize("replace", [False, True])
def test_model_login_starts_and_cancels_its_own_attempt(paths, monkeypatch, replace):
    sent = []

    def request(path, payload, timeout):
        sent.append(payload)
        if payload["message"] == "model/server/list":
            return {"ok": True, "servers": [{"name": "sign_in_server", "auth": "example",
                                             "auth_title": "Example", "auth_flow": "pkce_loopback"}]}
        if payload["message"] == "model/server/login_start":
            return {"ok": True, "login_id": "login-fixture",
                    "auth_url": "https://example.test/authorize", "flow": "pkce_loopback"}
        if payload["message"] == "model/server/login_status":
            raise KeyboardInterrupt()
        assert payload["message"] == "model/server/login_cancel"
        return {"ok": True, "status": "cancelled"}

    monkeypatch.setattr(wire, "request", request)
    args = ["model", "login", "sign_in_server", "--no-browser", "--account", "saved"]
    if replace:
        args.append("--replace")
    output = []
    assert commands.run(args, Connection(paths), out=output.append) == 1
    _, start, status, cancel = sent
    assert start["name"] == "sign_in_server" and start["registration_id"] == "saved"
    assert start.get("replace", False) is replace
    assert status["login_id"] == cancel["login_id"] == "login-fixture"
    assert status["name"] == cancel["name"] == start["name"]
    assert output[-1] == "Sign-in cancelled."


def test_model_accounts_displays_saved_agent_name_hint_when_present(paths, monkeypatch):
    accounts = [
        {
            "server": "sign_in_server", "registration_id": "a" * 64,
            "account_label": "user@example.test (aaaaaaaa)", "active": True,
            "signed_in": True, "disconnect_pending": False,
            "agent_name_hint": "ZERO (workstation)",
        },
        {
            "server": "device_server", "registration_id": "b" * 64,
            "account_label": "device@example.test (bbbbbbbb)", "active": False,
            "signed_in": True, "disconnect_pending": False,
            "agent_name_hint": None,
        },
    ]

    def request(path, payload, timeout):
        assert payload["message"] == "model/server/account/list"
        return {"ok": True, "accounts": accounts}

    monkeypatch.setattr(wire, "request", request)
    output = []
    assert commands.run(["model", "accounts"], Connection(paths), out=output.append) == 0
    lines = output[0].splitlines()
    assert lines[0] == (
        f"sign_in_server  {'a' * 64}  user@example.test (aaaaaaaa)  ZERO (workstation)  Active"
    )
    assert lines[1] == (
        f"device_server  {'b' * 64}  device@example.test (bbbbbbbb)  Signed in"
    )


def test_an_error_is_one_json_object_with_json_and_exit_1(
    monkeypatch, paths, capsys
):
    recorder = Recorder(monkeypatch, paths)
    out = []
    code = commands.run(["session", "stop", "zz", "--json"], recorder.connection,
                        out=out.append)
    assert code == 1
    assert json.loads(out[0]) == {"ok": False,
                                  "error": "no session matching 'zz'"}
    assert "no session matching" in capsys.readouterr().err


def test_a_key_comes_only_from_stdin(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    argv = ["model", "server", "connect", "deepseek", "--model",
            "swift", "--key-stdin"]
    assert commands.run(argv, recorder.connection, out=lambda _: None,
                        stdin=io.StringIO("sk-typed-123\n")) == 0
    assert recorder.sent[-1]["key"] == "sk-typed-123"
    # No flag takes a key as an argument
    with pytest.raises(SystemExit):
        commands.parser().parse_args(argv[:-1] + ["--key", "sk-x"])


def test_without_key_stdin_no_key_is_sent(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    argv = SAMPLES["model/server/connect"]
    assert commands.run(argv, recorder.connection, out=lambda _: None) == 0
    assert "key" not in recorder.sent[-1]


def test_a_dash_reads_the_message_from_stdin(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    monkeypatch.setattr("sys.stdin", io.StringIO("a long\nmessage\n"))
    assert commands.run(["session", "send", "-", "--no-wait"],
                        recorder.connection, out=lambda _: None) == 0
    assert recorder.sent[-1]["text"] == "a long\nmessage\n"


def test_send_takes_the_workspace_when_busy_and_a_choice(monkeypatch, paths,
                                                         tmp_path):
    recorder = Recorder(monkeypatch, paths)
    argv = ["session", "send", "yes", "--session", "s1", "--cd",
            str(tmp_path), "--when-busy", "queue", "--choice", "session",
            "--no-wait"]
    out = []
    assert commands.run(argv, recorder.connection, out=out.append) == 0
    sent = recorder.sent[-1]
    assert sent["message"] == "session/submit" and sent["session"] == "s1-abc"
    assert sent["workspace"] == str(tmp_path)
    assert sent["when_busy"] == "queue" and sent["choice"] == "session"
    assert out == ["s1-abc"]


def test_a_new_sessions_effort_goes_with_its_first_message(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    argv = ["session", "send", "hi", "--effort", "low", "--no-wait"]
    assert commands.run(argv, recorder.connection, out=[].append) == 0
    sent = recorder.sent[-1]
    assert sent["message"] == "session/send" and sent["thinking_effort"] == "low"
    # zero -p takes send's flags
    _, args = zero.parser_for(["-p", "hi", "--effort", "off"])
    assert args.thinking_effort == "off"


def test_session_read_says_what_its_next_turn_runs_with(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    out = []
    commands.run(["session", "read", "s1", "--json"], recorder.connection,
                 out=out.append)
    assert json.loads(out[0])["runs_with"] == RUNS_WITH
    out.clear()
    commands.run(["session", "read", "s1"], recorder.connection, out=out.append)
    assert ("thinking high"
            in out[0].splitlines())


def test_setting_set_reads_json_or_a_word(monkeypatch, paths):
    recorder = Recorder(monkeypatch, paths)
    commands.run(["setting", "set", "max_steps", "80"], recorder.connection,
                 out=lambda _: None)
    assert recorder.sent[-1]["value"] == 80
    commands.run(["setting", "set", "theme", "zero-light"], recorder.connection,
                 out=lambda _: None)
    assert recorder.sent[-1]["value"] == "zero-light"


# ------------------------------------------------- the result object


class Following:
    """A connection for send and follow: a new session, then its events."""

    def __init__(self, events, rows=()):
        self.events = events
        self.rows = list(rows)
        self.sent = []

    def sessions(self):
        return self.rows

    def history(self, sid, limit=None):
        return [{"seq": 4}], 0

    def send(self, text, **options):
        self.sent.append((text, options))
        return {"ok": True, "session": options["session"] or "new"}

    @contextmanager
    def watch(self, sid, after=0):
        yield iter(self.events)


def wire_record(kind, fields=None, *, seq=1):
    return {"record": {"seq": seq, "time": "",
                       "entry": {"type": kind, "fields": dict(fields or {})}}}


def assistant(prompt, cached, completion):
    return wire_record("chat/assistant_reply", {
        "prompt_tokens": prompt, "cached_tokens": cached,
        "completion_tokens": completion,
    })


def test_send_json_prints_one_result_object_with_tokens_and_seconds():
    events = [
        wire_record("chat/user_message", {"text": "q"}),
        assistant(100, 60, 10),
        assistant(150, 100, 20),
        wire_record("sessions/turn_end",
                    {"outcome": "answered", "answer": "42", "seconds": 3.25}),
        {"settled": {"ask": None, "jobs": []}},
    ]
    out = []
    _, args = zero.parser_for(["-p", "q", "--json"])
    assert commands.print_turn(Following(events), args, "/w", out.append) == 0
    assert [json.loads(line) for line in out] == [{
        "ok": True, "session": "new", "session_id": "new", "project_id": None,
        "outcome": "answered", "status": "answered", "answer": "42",
        "ask": None, "pending_ask": None, "seq": 1, "effective_pins": None,
        "git_state": None, "usage": None,
        "events": [ev["record"] for ev in events if "record" in ev],
        "reply": {"answer": "42", "why": "", "next": ""},
        "still_running": {},
        "tokens": {"prompt": 250, "cached": 160, "completion": 30},
        "seconds": 3.2,
    }]


def test_what_still_runs_once_settled_is_said_under_the_answer():
    # A turn's end with work still going: a job and a subagent
    events = [
        wire_record("sessions/turn_end", {"outcome": "answered", "answer": "ok"}),
        {"settled": {"ask": None, "jobs": ["j1"],
                     "subagents": ["s2"]}},
    ]
    out = []
    _, args = zero.parser_for(["-p", "q"])
    assert commands.print_turn(Following(events), args, "/w", out.append) == 0
    assert out[-1] == "Still running: 1 job (j1); 1 subagent (s2)"
    out = []
    _, args = zero.parser_for(["-p", "q", "--json"])
    commands.print_turn(Following(events), args, "/w", out.append)
    assert json.loads(out[0])["still_running"] == {"jobs": ["j1"],
                                                   "subagents": ["s2"]}


def test_send_json_with_a_waiting_question_says_so_and_exits_2():
    ask = {"id": "a", "tool": "run_command", "command": "touch x", "why": "rule"}
    events = [assistant(10, 0, 1), {"settled": {"ask": ask, "jobs": []}}]
    out = []
    _, args = zero.parser_for(["session", "send", "make x", "--json"])
    assert commands.print_turn(Following(events), args, "/w", out.append) == 2
    result = json.loads(out[0])
    assert result["outcome"] == "waiting" and result["ask"] == ask
    assert result["answer"] is None


def test_send_events_prints_every_event_as_it_comes():
    events = [wire_record("chat/user_message", {"text": "q"}, seq=1),
              wire_record("sessions/turn_end", {"outcome": "failed"}, seq=2),
              {"settled": {"ask": None, "jobs": []}}]
    out = []
    _, args = zero.parser_for(["-p", "q", "--events"])
    assert commands.print_turn(Following(events), args, "/w", out.append) == 1
    assert [json.loads(line) for line in out] == events


def test_json_and_events_are_one_or_the_other():
    with pytest.raises(SystemExit):
        zero.parser_for(["-p", "q", "--json", "--events"])


def test_plain_question_reports_waiting_for_an_answer():
    ask = {"id": "a", "kind": "question", "tool": "ask",
           "command": "Which colour?", "choices": ["1", "2"],
           "choice_labels": {"1": "Blue", "2": "Green"}}
    events = [{"settled": {"ask": ask}}]
    out = []
    _, args = zero.parser_for(["-p", "q"])
    assert commands.print_turn(Following(events), args, "/w", out.append) == 2
    assert "waiting for an answer" in "\n".join(out)
    assert "Which colour?" in "\n".join(out)


def test_send_returns_the_answer_to_its_own_message():
    class Submitted(Following):
        def send(self, text, **options):
            return {"session": "s", "id": "my-message", "handled_as": "started"}

    events = [
        wire_record("chat/user_message", {"inbox": "my-message"}),
        assistant(10, 2, 1),
        wire_record("sessions/turn_end", {
            "inbox": "my-message", "answer": "first", "outcome": "answered",
        }),
        wire_record("chat/user_message", {"inbox": "other-message"}),
        assistant(100, 0, 10),
        wire_record("sessions/turn_end", {
            "inbox": "other-message", "answer": "second", "outcome": "answered",
        }),
        SETTLED,
    ]
    out = []
    _, args = zero.parser_for(["-p", "first", "--json"])
    assert commands.print_turn(Submitted(events), args, "/w", out.append) == 0
    result = json.loads(out[0])
    assert result["answer"] == "first" and result["tokens"]["prompt"] == 10


def test_cli_recovers_a_withdrawal_before_its_watch_opened():
    class Withdrawn(Following):
        def send(self, text, **options):
            return {"session": "s", "id": "mine", "handled_as": "queued"}

        def deliveries(self, sid, ids):
            assert (sid, ids) == ("s", ["mine"])
            return {"mine": "withdrawn"}

    _, args = zero.parser_for(["-p", "follow-up", "--json"])
    out = []
    assert commands.print_turn(Withdrawn([SETTLED]), args, "/w", out.append) == 1
    assert json.loads(out[0])["outcome"] == "withdrawn"


def test_model_window_read_set_reset_and_validation(monkeypatch, paths, capsys):
    recorder = Recorder(monkeypatch, paths)
    out = []
    assert commands.run(
        ["model", "window", "deepseek/swift"],
        recorder.connection, out=out.append,
    ) == 0
    assert [p["message"] for p in recorder.sent] == ["model/window"]
    assert out == ["deepseek/swift: 128,000 tokens (catalog)"]

    # --json returns raw server reply.
    out.clear()
    assert commands.run(
        ["model", "window", "deepseek/swift", "--json"],
        recorder.connection, out=out.append,
    ) == 0
    assert json.loads(out[0])["source"] == "catalog"
    assert json.loads(out[0])["automatic_window"] == 128000

    # Set resolves url via model/window when --url is omitted.
    recorder.sent.clear()
    out.clear()
    assert commands.run(
        ["model", "window", "deepseek/swift", "256000"],
        recorder.connection, out=out.append,
    ) == 0
    assert [p["message"] for p in recorder.sent] == [
        "model/window", "model/window/set",
    ]
    assert recorder.sent[-1]["context_window"] == 256000
    assert recorder.sent[-1]["url"] == "u"
    assert "256,000 tokens" in out[0]

    # Set with explicit --url sends only model/window/set.
    recorder.sent.clear()
    out.clear()
    assert commands.run(
        ["model", "window", "deepseek/swift", "64000",
         "--url", "https://example.invalid/v1"],
        recorder.connection, out=out.append,
    ) == 0
    assert [p["message"] for p in recorder.sent] == ["model/window/set"]
    assert recorder.sent[0]["url"] == "https://example.invalid/v1"
    assert recorder.sent[0]["context_window"] == 64000

    # --reset sends context_window=None through set_model_window.
    recorder.sent.clear()
    out.clear()
    assert commands.run(
        ["model", "window", "deepseek/swift", "--reset"],
        recorder.connection, out=out.append,
    ) == 0
    assert [p["message"] for p in recorder.sent] == [
        "model/window", "model/window/set",
    ]
    assert recorder.sent[-1]["context_window"] is None
    assert "reset" in out[0].lower()

    # Non-positive tokens are rejected with exit 1.
    recorder.sent.clear()
    assert commands.run(
        ["model", "window", "deepseek/swift", "0"],
        recorder.connection, out=[].append,
    ) == 1
    assert not recorder.sent
    assert "positive" in capsys.readouterr().err.lower()

    # TOKENS and --reset are mutually exclusive.
    with pytest.raises(SystemExit):
        commands.parser().parse_args(
            ["model", "window", "deepseek/swift", "64000", "--reset"]
        )


def test_model_window_read_shows_automatic_when_saved_and_unknown(
    monkeypatch, paths,
):
    sent = []

    def fake_request(path, payload, timeout=30):
        sent.append(payload)
        if payload["model"] == "mine/custom":
            return {
                "ok": True, "url": "http://localhost:8080/v1",
                "context_window": 256000, "source": "saved",
                "automatic_window": 1048576,
            }
        return {
            "ok": True, "url": "http://localhost:8080/v1",
            "context_window": None, "source": "unknown",
            "automatic_window": None,
        }

    monkeypatch.setattr(wire, "request", fake_request)
    connection = Connection(paths, source="test")

    out = []
    assert commands.run(["model", "window", "mine/custom"], connection,
                        out=out.append) == 0
    assert out == ["mine/custom: 256,000 tokens (saved) (automatic: 1,048,576)"]

    out.clear()
    assert commands.run(["model", "window", "mine/unknown"], connection,
                        out=out.append) == 0
    assert out == ["mine/unknown: unknown (http://localhost:8080/v1)"]


def test_server_list_shows_api_when_present(monkeypatch, paths):
    def fake_request(path, payload, timeout=30):
        return {
            "ok": True,
            "servers": [{
                "name": "google", "key_state": "there",
                "api": "google_interactions",
                "url": "https://generativelanguage.googleapis.com/v1beta",
            }],
            "default": "google/aurora",
            "not_ready_reason": None,
        }

    monkeypatch.setattr(wire, "request", fake_request)
    connection = Connection(paths, source="test")
    out = []
    assert commands.run(["model", "server", "list"], connection,
                        out=out.append) == 0
    assert "google_interactions" in out[0]


def test_ending_handles_answered_record_without_answer_field():
    record = {
        "entry": {
            "type": "sessions/turn_end",
            "fields": {"outcome": "answered", "seconds": 1.2},
        },
    }
    text = commands.ending(record)
    assert "(1.2 s)" in text
