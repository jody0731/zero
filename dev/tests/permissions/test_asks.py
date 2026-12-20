"""The asks and permission modes."""

import pytest
from helpers import AskWhen, asks_for, saved_turn, tool_results

from components.permissions.approval import AskApproval, Refuse, UserApproval
from components.permissions.asks import Asks
from components.permissions.grants import GrantCheck
from components.permissions.modes import MODES
from components.shell.commands import split


def bash(command):
    return {"tools": [("run_command", {"command": command})]}


# ------------------------------------------------------- splitting commands


@pytest.mark.parametrize(
    "command, parts",
    [
        ("ls; git push", [["ls"], ["git", "push"]]),
        ("a && b || c | d & e", [["a"], ["b"], ["c"], ["d"], ["e"]]),
        ("a\nb", [["a"], ["b"]]),
        ("(cd x && git commit)", [["cd", "x"], ["git", "commit"]]),
        # A quoted ; is text, not a separator
        ('printf "a;b" | wc', [["printf", "a;b"], ["wc"]]),
        # A redirect's target is a file, not a command
        ("echo hi > rm", [["echo", "hi"]]),
        # A program keeps its path: a grant for `git` is not one for any
        # file named git
        ("/usr/bin/git push", [["/usr/bin/git", "push"]]),
        ("bash -c 'git push origin'", [["git", "push", "origin"]]),
        ("X=1 bash -lc 'rm -r y'", [["rm", "-r", "y"]]),
        ("echo $(git push)", [["echo", "$"], ["git", "push"]]),
    ],
)
def test_split(command, parts):
    assert split(command) == parts


def test_wrappers_are_looked_past_whatever_their_options():
    assert ["git", "push"] in split("env A=1 sudo -u x git push")
    assert ["rm", "-rf", "y"] in split("nice -n 5 rm -rf y")



def test_modes_are_one_table_least_to_most_permissive():
    assert list(MODES) == [
        "readOnly", "workspace", "full",
    ]
    assert MODES["full"].sandbox is None
    assert MODES["readOnly"].sandbox == "read-only"


@pytest.mark.parametrize(("mode", "following"), [
    ("workspace", GrantCheck), ("readOnly", Refuse), ("full", AskApproval),
])
def test_scripted_asks_follow_tool_crossings_and_precede_the_decider(scripted, mode, following):
    session, _ = scripted([], mode=mode, ask_when=lambda call: True)
    hooks = session.hooks.hooks
    crossing = next(index for index, hook in enumerate(hooks) if isinstance(hook, Asks))
    if mode == "full":
        assert all(not isinstance(hook, AskWhen) for hook in hooks)
        assert isinstance(hooks[crossing + 1], following)
    else:
        assert isinstance(hooks[crossing + 1], AskWhen)
        assert isinstance(hooks[crossing + 2], following)


@pytest.mark.parametrize("mode", ["yolo", "auto", "auto+"])
def test_an_unknown_mode_stops_at_startup(scripted, mode):
    with pytest.raises(ValueError, match="unknown mode"):
        scripted([], mode=mode)


def test_default_with_nobody_to_ask_refuses_every_ask(scripted):
    # What the old dontAsk mode was: the evals' yardstick
    session, _ = scripted([], mode="workspace", ask=None)
    approval = next(p for p in session.hooks.hooks
                    if isinstance(p, AskApproval))
    assert isinstance(approval.user, Refuse)
    assert not any(isinstance(p, UserApproval) for p in session.hooks.hooks)


TOUCH = asks_for("touch")


def test_nobody_there_refuses_asks_and_runs_the_rest(scripted, tmp_path):
    workspace = tmp_path / "workspace"
    session, _ = scripted(
        [bash("touch asked"), bash("echo ok > ran"), {"content": "."}],
        mode="workspace",
        ask_when=TOUCH,
    )
    assert session.run_turn("q") == "answered"
    results = tool_results(session)
    assert "nobody is here to answer" in results[0]
    assert not (workspace / "asked").exists()
    assert (workspace / "ran").exists()


def test_default_asks_the_user_only_about_asks(scripted, tmp_path):
    workspace = tmp_path / "workspace"
    asked = []

    def user(call, why):
        asked.append(call.args["command"])
        return True

    session, _ = scripted(
        [bash("touch yes"), bash("echo ok > ran"), {"content": "."}],
        mode="workspace",
        ask_when=TOUCH,
        ask=user,
    )
    session.run_turn("q")
    # A command that doesn't ask just runs
    assert asked == ["touch yes"]
    assert (workspace / "yes").exists()
    assert (workspace / "ran").exists()


def test_a_forced_delete_no_longer_asks(scripted, tmp_path):
    # The shipped rule went with the rules file
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "x").write_text("")
    asked = []
    session, _ = scripted(
        [bash("rm -f x"), {"content": "."}],
        mode="workspace",
        ask=lambda call, why: asked.append(why) or False,
    )
    session.run_turn("q")
    assert asked == []
    assert not (workspace / "x").exists()


def test_default_no_means_not_run(scripted, tmp_path):
    session, _ = scripted(
        [bash("touch no"), {"content": "."}],
        mode="workspace",
        ask_when=TOUCH,
        ask=lambda call, why: False,
    )
    session.run_turn("q")
    assert tool_results(session)[0].startswith("Declined")
    assert not (tmp_path / "workspace" / "no").exists()


def test_the_ask_is_in_the_trajectory(scripted):
    session, _ = scripted([bash("touch f"), {"content": "."}], ask_when=TOUCH)
    session.run_turn("q")
    call = saved_turn(session)["steps"][0]["tool_calls"][0]
    assert call["rule"] == {"rule": "ask_when", "action": "ask",
                            "reason": "the call asks first",
                            "about": "It asks first."}


def test_bypass_asks_nothing_and_has_no_sandbox(scripted, tmp_path):
    outside = tmp_path / "outside-the-workspace"
    asked = []
    session, _ = scripted(
        [bash(f"touch {outside}"), {"content": "."}],
        mode="full",
        ask_when=TOUCH,
        ask=lambda call, why: asked.append(call) or False,
    )
    session.run_turn("q")
    assert outside.exists()
    assert not asked
    assert "sandbox: off" in session.entries[0].get("text")


def test_sandboxed_modes_say_so_in_the_system_prompt(scripted):
    session, _ = scripted([], mode="workspace", ask=lambda call, why: False)
    assert "sandbox: on" in session.entries[0].get("text")
