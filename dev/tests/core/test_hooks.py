"""The hook rules: hooks join without touching core/,
any Deny wins, crashing gates fail closed, watchers only warn, the human comes last.
"""

import pytest
from helpers import ASK_ALL, saved_turn, tool_results

from core.hooks import Deny, HookRunner, Hook, Retry, Stop


def touch(path):
    return {"tools": [("run_command", {"command": f"touch {path}"})]}


class Broken(Hook):
    """Crashes at the hooks it's given, to test what a crash counts as."""

    def __init__(self, *hooks):
        for name in hooks:
            setattr(self, name, self._crash)

    def _crash(self, *args):
        raise ValueError("oops")


# ------------------------------------------------- hooks without core/


class ThirdCallDenied(Hook):
    """The design's toy hook: counts in after_tool, denies in before_tool."""

    def __init__(self):
        self.ran = 0

    def before_tool(self, call):
        if self.ran >= 2:
            return Deny("Not run: two calls are enough.")

    def after_tool(self, call):
        self.ran += 1


def test_a_toy_hook_works_without_changing_core(scripted):
    echo = [{"tools": [("run_command", {"command": f"echo {i}"})]} for i in range(3)]
    session, _ = scripted([*echo, {"content": "done"}], hooks=[ThirdCallDenied()])
    assert session.run_turn("q") == "answered"
    results = tool_results(session)
    assert "Exit code: 0" in results[0]
    assert "Exit code: 0" in results[1]
    assert results[2] == "Not run: two calls are enough."


class Replies(Hook):
    def __init__(self):
        self.seen = []

    def after_model(self, step):
        self.seen.append(step.reply.content)


def test_after_model_sees_every_reply(scripted):
    recorder = Replies()
    session, _ = scripted(
        [{"content": "a", "tools": [("run_command", {"command": "true"})]}, {"content": "b"}],
        hooks=[recorder],
    )
    session.run_turn("q")
    assert recorder.seen == ["a", "b"]


def test_a_misspelt_hook_is_caught_at_load():
    class Typo(Hook):
        def before_tools(self, call):
            pass

    with pytest.raises(TypeError, match="before_tools"):
        HookRunner([Typo()])


# ---------------------------------------------------------- any Deny wins


class Says(Hook):
    def __init__(self, answer):
        self._answer = answer
        self.asked = 0

    def before_tool(self, call):
        self.asked += 1
        return self._answer


def test_every_decider_is_asked_even_after_a_deny():
    deny, quiet = Says(Deny("no")), Says(None)
    decision = HookRunner([deny, quiet]).decide("before_tool", None)
    assert isinstance(decision, Deny)
    # No stopping at the first answer: a later guard still sees the call
    assert quiet.asked == 1


def test_stop_beats_retry_whatever_the_order():
    class Many(Hook):
        def __init__(self, answer):
            self._answer = answer

        def model_error(self, failure):
            return self._answer

    for answers in ([Retry(1), Stop("x", "y")], [Stop("x", "y"), Retry(1)]):
        hooks = HookRunner([Many(a) for a in answers])
        assert isinstance(hooks.decide("model_error", None), Stop)
    # Several retries: the longest delay
    hooks = HookRunner([Many(Retry(1)), Many(None), Many(Retry(5))])
    assert hooks.decide("model_error", None).delay == 5


def test_approve_is_never_asked_about_a_denied_call(scripted):
    asked = []

    def yes(call, why):
        asked.append(call.arguments)
        return True

    date = {"tools": [("run_command", {"command": "date"})]}
    session, _ = scripted(
        [date, date, {"content": "ok"}], mode="workspace", ask_when=ASK_ALL, ask=yes
    )
    assert session.run_turn("q") == "answered"
    # The repeat was denied by RepeatGuard, so the user was asked once
    assert len(asked) == 1


# ------------------------------------------------------------ crashes


def test_a_crashing_check_blocks_its_call(scripted, tmp_path):
    marker = tmp_path / "workspace" / "should-not-exist"
    session, _ = scripted(
        [touch(marker), {"content": "ok"}], hooks=[Broken("before_tool")]
    )
    assert session.run_turn("q") == "answered"
    assert not marker.exists()
    assert "Broken.before_tool crashed (ValueError: oops)" in tool_results(session)[0]
    step = saved_turn(session)["steps"][0]
    assert "ValueError: oops" in step["hook_errors"][0]["error"]


def test_a_crashing_approval_blocks_its_call(scripted, tmp_path):
    def broken(call, why):
        raise ValueError("no terminal")

    marker = tmp_path / "workspace" / "should-not-exist"
    session, _ = scripted(
        [touch(marker), {"content": "ok"}], mode="workspace", ask_when=ASK_ALL, ask=broken
    )
    assert session.run_turn("q") == "answered"
    assert not marker.exists()


def test_a_crashing_watcher_only_warns(scripted, tmp_path, capsys):
    marker = tmp_path / "workspace" / "made"
    session, _ = scripted(
        [touch(marker), {"content": "ok"}], hooks=[Broken("after_tool")]
    )
    assert session.run_turn("q") == "answered"
    assert marker.exists()
    assert "warning: Broken.after_tool crashed" in capsys.readouterr().out


def test_a_crashing_step_end_stops_the_turn(scripted):
    session, model = scripted(
        [{"tools": [("run_command", {"command": "true"})]}, {"content": "never reached"}],
        hooks=[Broken("step_end")],
    )
    assert session.run_turn("q") == "hook_error"
    assert len(model.calls) == 1
