"""Plans (permissions/tool.py) and the permissions memory (permissions/grants.py).

The user can approve a plan's exact calls together and remember permissions
for a session or for future sessions.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.services import Refused
from helpers import ASK_ALL, attach_ask_when, entry_records, tool_results
from test_park import FakeConsent, go, park, records, results
from test_runtime import send

from core import entries
from core.asking import DECLINED_STOP, choices
from core.tools import Result
from components.permissions import grants as remember
from components.permissions.grants import covered, describe, offer
from components.shell.commands import prefixes


def bash(*commands):
    return {"tools": [("run_command", {"command": c}) for c in commands]}


def call(name="run_command", **args):
    return SimpleNamespace(name=name, args=args)


# ------------------------------------------------------------ prefixes


@pytest.mark.parametrize("command, found", [
    ("git push origin main", ["git push"]),
    ("cd ~/x && git push origin HEAD 2>&1 | tail -5", ["cd", "git push", "tail"]),
    ("curl -sSL -o /tmp/a https://x/a", ["curl"]),
    ("agent-reach reddit search q", ["agent-reach"]),
    ("docker compose up -d", ["docker compose up"]),
    ("echo one", ["echo"]),
    ("rm -rf build", ["rm"]),
])
def test_a_grant_is_each_parts_program_and_plain_subcommand(command, found):
    assert prefixes(command) == found


@pytest.mark.parametrize("command", [
    "bash script.sh", "python3 -c 'print(1)'", "sudo apt install x",
    "env A=1 make", "git -C x push", "npm run", "echo `id`",
    "node app.js && ls",
])
def test_shells_interpreters_wrappers_and_wide_prefixes_get_no_grant(command):
    assert prefixes(command) is None
    assert offer(call(command=command)) is None


def test_a_later_command_is_covered_when_every_part_is_granted():
    grants = [{"tool": "run_command", "prefixes": ["git push"]},
              {"tool": "run_command", "prefixes": ["cd", "tail"]}]
    assert covered(grants, call(command="cd x && git push 2>&1 | tail -3"))
    assert not covered(grants, call(command="git push && rm -rf ~"))
    assert not covered(grants, call(command="sudo git push"))


# Seen in eval stories: a loop's keywords were granted as programs, and a split
# that broke on `\(` left fragments
@pytest.mark.parametrize("command, found", [
    ("find . | while read d; do du -sh \"$d\"; done | sort",
     ["du", "find", "read", "sort"]),
    ("if [ -e x ]; then cat x; else echo none; fi", ["[", "cat", "echo"]),
    ("{ ls; df -h; } 2>&1", ["df", "ls"]),
    ("! grep -q x f", ["grep"]),
])
def test_a_loops_keywords_are_not_programs(command, found):
    assert prefixes(command) == found


def test_a_loop_body_isnt_covered_by_a_grant_for_its_keywords():
    grants = [{"tool": "run_command", "prefixes": ["do", "done", "for", "du"]}]
    assert not covered(grants, call(command='for f in *; do rm -rf "$f"; done'))
    assert prefixes('for f in *; do du -sh "$f"; done') is None


@pytest.mark.parametrize("command", [
    "find . \\( -name '*.tmp' -o -name '*~' \\) 2>/dev/null | head",
    "case $x in a) ls;; esac",
    "find ~ -name '*.iso' -delete",
    "find . -name x -exec rm -rf {} +",
    "find . -execdir mv {} y \\;",
    "sed -i 's/a/b/' f",
    "sed --in-place=.bak 's/a/b/' f",
    "awk '{system(\"rm \" $1)}' list",
    'run() { "$@"; }; run rm -rf x',
    "$cmd x",
])
def test_a_command_that_acts_through_its_options_gets_no_grant(command):
    assert prefixes(command) is None


def test_a_find_grant_covers_a_search_but_not_a_delete():
    grants = [{"tool": "run_command", "prefixes": ["find", "sed"]}]
    assert covered(grants, call(command="find ~ -name '*.iso' -size +1G"))
    assert not covered(grants, call(command="find ~ -name '*.iso' -delete"))
    assert covered(grants, call(command="sed -n 1,5p f"))
    assert not covered(grants, call(command="sed -i 1d f"))


def test_fetch_offers_no_grant_and_a_file_tool_offers_its_path():
    assert offer(call("fetch_url", url="http://router.lan/x")) is None
    assert offer(call("fetch_url", url="https://example.org/")) is None
    assert offer(call("write_file", path="a.txt", content="")) == {
        "tool": "write_file", "paths": ["a.txt"]}


def test_grants_read_in_a_few_words():
    assert describe({"tool": "run_command", "prefixes": ["git push"]}) == (
        "`git push` commands")
    assert describe({"tool": "run_command", "prefixes": ["cd", "git push", "tail"]}) == (
        "`cd`, `git push` and `tail` commands")


def test_an_ask_offers_the_grants_only_for_the_calls_own_ask():
    assert choices({"offer": {"tool": "run_command"}}) == ["yes", "session", "saved", "no"]
    assert choices({}) == ["yes", "no"]
    # A cap's ask isn't about the call
    cap = {"action": "ask", "reason": "past the jobs' limit"}
    assert choices({"offer": {"tool": "run_command"}, "limit": cap}) == ["yes", "no"]


def test_bulk_approval_is_not_an_executable_tool():
    from core import tools

    assert tools.entry_of("propose_plan") is None
    assert tools.check("propose_plan", "{}")[1].startswith("Error: unknown tool")


def test_retired_judge_grants_do_not_hold(tmp_path):
    from sessions.log import Log

    log = Log(tmp_path / "s.jsonl")
    log.append("tool", call="c1", tool="run_command", ran=True,
               notes={"judge": {"decision": "session"},
                      "offer": {"tool": "run_command", "prefixes": ["ls"]}})
    log.append("tool", call="c2", tool="propose_plan", ran=True,
               arguments='{"calls":[{"tool":"run_command","arguments":{"command":"ls"}}]}',
               notes={"judge": {"decision": "allow"}})
    log.append("tool", call="c3", tool="propose_plan", ran=True,
               arguments='{"calls":[{"tool":"run_command","arguments":{"command":"ls"}}]}',
               notes={"by": "judge"})
    saved = tmp_path / "permissions.toml"
    saved.write_text('[[allow]]\nby = "judge"\ntool = "run_command"\nprefixes = ["ls"]\n')
    assert remember.listing(log.records(), saved) == []
    assert remember.session_grants(log.records()) == []


def test_listed_grants_exclude_retired_fields_without_changing_their_records(tmp_path):
    from sessions.log import Log

    log = Log(tmp_path / "s.jsonl")
    offer = {"tool": "browser", "hosts": ["localhost"]}
    log.append("ask", ask="permission", notes={"offer": offer})
    ask = log.records()[-1].entry.id
    log.append("answer", ask=ask, yes=True, choice="session", source="cli")
    saved = tmp_path / "permissions.toml"
    saved.write_text(
        '[[allow]]\ntool = "fetch_url"\nhosts = ["localhost"]\n'
        '[[allow]]\ntool = "run_command"\nprefixes = ["ls"]\n'
    )
    before = log.path.read_bytes(), saved.read_bytes()
    project = [{"scope": "project", "grant": offer}]
    held = remember.listing(log.records(), saved, project)
    assert [row["grant"] for row in held] == [{"tool": "run_command", "prefixes": ["ls"]}]
    assert remember.session_grants(log.records())[0]["grant"] == offer
    assert (log.path.read_bytes(), saved.read_bytes()) == before


@pytest.mark.parametrize("source", ["plan", "session", "saved"])
def test_unattended_grants_remain_in_scope_and_leave_caps_intact(tmp_path, source):
    from core.asking import ask_of
    from sessions.log import Log

    log = Log(tmp_path / "s.jsonl")
    log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
    command = "echo fixture"
    grant = {"tool": "run_command", "prefixes": ["echo"]}
    saved = tmp_path / "permissions.toml"
    if source == "saved":
        remember.save(saved, grant)
    if source == "session":
        log.append("ask", ask="permission", notes={"offer": grant})
        ask = log.records()[-1].entry.id
        log.append("answer", ask=ask, yes=True, choice="session", source="cli")
    if source == "plan":
        calls = [{"tool": "run_command", "arguments": {"command": command, **extra}}
                 for extra in ({}, {"outside_sandbox": True})]
        log.append("tool", call="approved", tool="propose_plan", ran=True,
                   arguments=json.dumps({"calls": calls}))
    check = remember.GrantCheck(saved, lambda turn: True)
    for outside in (False, True):
        args = {"command": command, **({"outside_sandbox": True} if outside else {})}
        with_cap = SimpleNamespace(
            name="run_command", args=args, error=None, key=("run_command", json.dumps(args)),
            notes={"rule": {"action": "ask", "crossing": outside, "reason": "permission"},
                   "limit": {"action": "ask", "reason": "hard cap"}},
            turn=SimpleNamespace(session=SimpleNamespace(log=log)),
        )
        check.before_tool(with_cap)
        assert ("granted" in with_cap.notes) is (not outside and source != "plan")
        assert "hard cap" in ask_of(with_cap)["reason"]


@pytest.mark.parametrize("source", ["session", "saved", None, "capped"])
def test_repeat_looks_up_existing_grants_only_when_needed(scripted, tmp_path, monkeypatch, source):
    grant = {"tool": "run_command", "prefixes": ["echo"]}
    saved = tmp_path / "permissions.toml"
    command = {"command": "echo fixture"}
    if source == "capped":
        command["background"] = True
    step = {"tools": [("run_command", command)]}
    asked = []
    session, _ = scripted(
        [step, step, {"content": "Done."}],
        ask=lambda call, why: asked.append(why) or False,
    )
    checking = next(hook for hook in session.hooks.hooks if isinstance(hook, remember.GrantCheck))
    checking.saved = saved
    if source in ("saved", "capped"):
        remember.save(saved, grant)
    if source == "session":
        session.write_header()
        ask = session.write("ask", ask="permission", notes={"offer": grant})
        session.write("answer", ask=ask.entry.id, yes=True, choice="session", source="cli")

    reads = []
    executed = []
    original_open = Path.open

    def open_file(path, *args, **kwargs):
        if path == saved:
            reads.append(path)
        return original_open(path, *args, **kwargs)

    def execute(call):
        call.ran = True
        executed.append(len(reads))
        return Result("fixture ran")

    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.setattr(session, "execute", execute)
    if source == "capped":
        session.tool_context["jobs"] = SimpleNamespace(
            has_room=lambda: not executed, count=lambda: 1, limit=1,
        )
    assert session.run_turn("Repeat a harmless call.") == "answered"
    assert executed[0] == 0 and reads == [saved]
    first, second = tool_results(session)
    assert first == "fixture ran"
    if source in ("saved", "session"):
        assert executed == [0, 1] and second == "fixture ran" and not asked
    elif source is None:
        assert executed == [0] and "same call ran" in second and not asked
    else:
        assert executed == [0] and len(asked) == 1 and "limit is 1" in asked[0]


# ------------------------------------------------------------ the user's grants


@pytest.fixture
def chooser(paths, tmp_path):
    """A runtime whose sessions ask about every call; the reply carries a
    choice. `saved` → the saved permissions' file."""
    from dev.evalkit.scripted import ScriptedModel
    import assembly
    from server.main import build_runtime
    from core.asking import PARK

    saved = tmp_path / "permissions.toml"

    def make(script, consent=None):
        model = ScriptedModel(script)

        def session(sid, info, log=None, ask=PARK):
            built = assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=model, instructions=None,
                workspace=tmp_path / "workspace", workspace_writes=True,
                saved_permissions=saved,
            )
            return attach_ask_when(built, ASK_ALL, confinement=info.get("confinement"))

        consent = consent or FakeConsent()
        return build_runtime(paths, session, model="scripted",
                          make_consent=lambda m: consent,
                          saved_permissions=lambda: saved)

    make.saved = saved
    return make


def pick(runtime, sid, choice, text="(picked)"):
    ask = runtime.store.open_ask(sid)
    send(runtime, text, session=sid, reply_to=ask["id"], choice=choice)
    runtime.dispatch()
    assert runtime.wait(timeout=10)


def test_the_ask_record_carries_its_choices_and_offer(chooser, paths):
    runtime = chooser([bash("git push"), {"content": "."}])
    sid = park(runtime)
    ask = records(paths, sid)[-1].entry
    assert ask.get("choices") == ("yes", "session", "saved", "no")
    assert ask.get("notes")["offer_text"] == "`git push` commands"


def test_yes_for_the_session_answers_later_asks_of_its_kind(chooser, paths):
    runtime = chooser([bash("echo one"), bash("echo two"), bash("ls"),
                       {"content": "."}])
    sid = park(runtime)
    pick(runtime, sid, "session")
    # The second echo ran unasked; ls asks
    out = results(paths, sid)
    assert "one" in out[0] and "two" in out[1]
    assert "the user allowed `echo` commands for this session" in out[1]
    assert runtime.store.open_ask(sid)["command"] == "ls"
    assert not chooser.saved.exists()


def test_yes_saved_writes_the_users_file_and_holds_in_a_new_session(
    chooser, paths
):
    runtime = chooser([bash("echo one"), {"content": "."}, bash("echo two"),
                       {"content": "."}])
    sid = park(runtime)
    pick(runtime, sid, "saved")
    text = chooser.saved.read_text()
    assert 'prefixes = ["echo"]' in text and f'session = "{sid}"' in text
    other = send(runtime, "again")["session"]
    go(runtime)
    assert other != sid
    assert "the user saved a permission for `echo` commands" in (
        results(paths, other)[0])
    grant = remember.read_saved(chooser.saved)[0]
    assert remember.forget_saved(chooser.saved, grant["id"])
    assert remember.read_saved(chooser.saved) == []


def test_no_at_the_box_declines_and_ends_the_turn(chooser, paths):
    runtime = chooser([bash("echo one", "echo two"), {"content": "never"}])
    sid = park(runtime)
    pick(runtime, sid, "no", text="No")
    log = records(paths, sid)
    assert results(paths, sid)[0] == DECLINED_STOP
    end = [r for r in log if entries.has(r.entry, "turn_end")][-1]
    assert end.entry.get("outcome") == "declined"
    assert runtime.store.session(sid)["state"] == "idle"


def test_a_choice_the_ask_doesnt_offer_is_refused_with_its_choices(chooser,
                                                                  paths):
    # The server names an ask's choices, and checks the one picked
    consent = FakeConsent([True])
    runtime = chooser([bash("bash x.sh"), {"content": "."}], consent)
    sid = park(runtime)
    assert records(paths, sid)[-1].entry.get("choices") == ("yes", "no")
    with pytest.raises(Refused, match="choices are yes, no, not 'session'"):
        pick(runtime, sid, "session", text="yes")
    assert not consent.seen
    assert not [r for r in records(paths, sid) if entries.has(r.entry, "answer")]


def test_words_that_ask_for_the_session_grant_it(chooser, paths):
    class Words(FakeConsent):
        def decide(self, asked, reply):
            self.seen.append((asked, reply))
            return {"yes": True, "choice": "session", "reason": "always"}

    consent = Words()
    runtime = chooser([bash("echo one"), bash("echo two"), {"content": "."}],
                      consent)
    sid = park(runtime)
    pick(runtime, sid, None, text="yes, and don't ask again")
    asked = consent.seen[0][0]
    assert asked["choices"]["session"].startswith(
        "yes, and `echo` commands run without asking")
    assert "two" in results(paths, sid)[1]


def test_a_forget_record_takes_a_session_grant_back(tmp_path):
    from sessions.log import Log

    log = Log(tmp_path / "s.jsonl")
    log.append("ask", ask="ask-1", notes={"offer": {"tool": "run_command",
                                                    "prefixes": ["ls"]}})
    log.append("answer", ask="ask-1", yes=True, choice="session")
    assert [g["id"] for g in remember.session_grants(log.records())] == ["ask-1"]
    log.append("forget", grant="ask-1")
    assert remember.session_grants(log.records()) == []


def test_an_unreadable_saved_file_grants_nothing(tmp_path):
    path = tmp_path / "permissions.toml"
    path.write_text("[[allow]\nbroken")
    assert remember.read_saved(path) == []
    assert json.loads(json.dumps(remember.read_saved(None))) == []


# ------------------------------------------------------------ the CLI's side


def test_the_box_labels_its_choices_as_the_server_names_them():
    from apps.tui import controller
    from server import replies

    [record] = entry_records([{
        "type": "ask", "choices": ["yes", "session", "saved", "no"],
        "notes": {"offer_text": "`git push` commands"},
    }])
    # The record as the server sends it carries each choice's words
    assert controller.choices(replies.record(record)) == [
        ("yes", "Yes"),
        ("session", "Yes, and don't ask again this session for `git push` commands"),
        ("saved", "Yes, and don't ask again for `git push` commands, in any session"),
        ("no", "No"),
    ]
    # An older ask has Yes and No
    [older] = entry_records([{"type": "ask"}])
    assert [c for c, _ in controller.choices(replies.record(older))] == ["yes", "no"]


def test_permissions_lists_and_forgets_a_sessions_grants(chooser, paths):
    from apps.tui import controller
    from client import render

    runtime = chooser([bash("echo one"), {"content": "."}])
    sid = park(runtime)
    pick(runtime, sid, "session")
    grants = runtime.services["permissions"].grants(sid)
    assert [(g["by"], g["scope"], g["description"]) for g in grants] == [
        ("user", "session", "`echo` commands")]
    assert "1. `echo` commands: allowed by you, in this session" in (
        render.grants_text(grants))
    runtime.services["permissions"].forget_grant(sid, grants[0]["id"])
    assert runtime.services["permissions"].grants(sid) == []
    assert remember.is_revocation(records(paths, sid)[-1].entry)


def test_a_saved_grant_is_listed_once_and_forgotten_from_the_file(chooser):
    runtime = chooser([bash("echo one"), {"content": "."}])
    sid = park(runtime)
    pick(runtime, sid, "saved")
    grants = runtime.services["permissions"].grants(sid)
    assert [(g["scope"], g["id"][:2]) for g in grants] == [("saved", "p-")]
    runtime.services["permissions"].forget_grant(sid, grants[0]["id"])
    assert runtime.services["permissions"].grants(sid) == []


def test_the_consent_check_keeps_only_an_offered_grant():
    # "yes, always" where nothing is offered can come back "saved"
    from components.model.servers import Model
    from components.permissions.consent import Consent
    from dev.evalkit.scripted import ScriptedModel

    said = '{"yes": true, "choice": "saved", "reason": "always"}'
    asked = {"tool": "run_command", "command": "rm x", "why": "y"}
    model = ScriptedModel([{"content": said}, {"content": said}])
    consent = Consent(Model("scripted", model, timeout=5))
    assert consent.decide(asked, "yes, always")["choice"] == "yes"
    offered = {**asked, "choices": {"saved": "yes, and `rm` commands run…"}}
    assert consent.decide(offered, "yes, always")["choice"] == "saved"


# What a grant covers can't hide a command: each line here runs `rm` (or
# writes, or runs a script) behind a program a user may have granted
@pytest.mark.parametrize("command", [
    # A '#' inside a word isn't a comment in bash
    "echo a#b; rm -rf x",
    # Process substitution runs its contents
    "cat <(rm -rf x)",
    "diff <(ls) >(rm -rf x)",
    # A substitution inside double quotes runs too
    'echo "$(rm -rf x)"',
    'cat <<< "$(rm -rf x)"',
    # Programs that run their arguments as a command
    'eval "rm x"', "source ./setup.sh", ". ./setup.sh", "watch rm x",
    "setsid rm x", "su -c 'rm x'", "ssh host rm x", "flock /tmp/l rm x",
    "script -c 'rm x'", "unshare rm x", "chroot / rm x",
    "parallel rm ::: x", "systemd-run rm x", "strace rm x",
    # sed's own commands that run or write
    'sed -e "s/a/b/e" f', "sed 's/a/b/w out' f", "sed '1e rm x' f",
    "sed -n 'w out' f", "sed -f script.sed f", "sed --file=script.sed f",
    # A comment line
    "# just a note",
])
def test_no_grant_hides_a_command_behind_another(command):
    found = prefixes(command)
    assert found is None or "rm" in found


@pytest.mark.parametrize("command, found", [
    # A program by its path is that program, not any program of its name
    ("./ls", ["./ls"]),
    ("/tmp/x/make build", ["/tmp/x/make build"]),
    ("sed -n 's/a/b/p' f", ["sed"]),
    ("sed -E 's/(a|b)/c/g; s/x/y/' f", ["sed"]),
    ("grep -c '#' f", ["grep"]),
])
def test_a_grant_names_the_program_as_written(command, found):
    assert prefixes(command) == found


def test_a_grant_for_a_name_doesnt_cover_a_script_of_that_name():
    grants = [{"tool": "run_command", "prefixes": ["ls", "make"]}]
    assert covered(grants, call(command="ls -la"))
    assert not covered(grants, call(command="./ls"))
    assert not covered(grants, call(command="/tmp/x/make build"))


def test_a_wide_program_by_its_path_is_still_wide():
    assert prefixes("/usr/bin/git -C x push") is None


def test_powershell_permission_round_trip_and_disjoint_dialects(tmp_path, monkeypatch):
    import operating_system
    from components.shell import commands

    command = call(command="git status --porcelain")
    bash_grant = offer(command)
    assert bash_grant == {"tool": "run_command", "prefixes": ["git status"]}
    with monkeypatch.context() as scoped:
        scoped.setattr(operating_system, "probe", lambda: SimpleNamespace(dialect="powershell"))
        scoped.setattr(commands, "bash_prefixes", lambda _: pytest.fail("PowerShell used Bash syntax"))
        grant = offer(command)
        assert grant == {**bash_grant, "dialect": "powershell"}
        assert not covered([bash_grant], command) and covered([grant], command)
        assert offer(call(command="Get-ChildItem C:\\data"))["prefixes"] == ["get-childitem"]
        assert "PowerShell" in describe(grant)
        for compound in ("git status; echo next", "Get-ChildItem | Invoke-Expression",
                         "Get-Content $(Read-Host)", "git status\nWrite-Output ok", "git -C D:\\repo push"):
            assert offer(call(command=compound)) is None
        saved = tmp_path / "permissions.toml"
        remember.save(saved, bash_grant)
        token = remember.save(saved, grant)
        restored = remember.read_saved(saved)
        assert restored[1]["grant"] == grant
        assert [row["id"] for row in remember._used_entries(restored, grant)] == [token]
    assert not covered([grant], command)
    assert covered([bash_grant], command)
