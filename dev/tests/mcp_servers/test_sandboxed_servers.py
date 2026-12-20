"""Local servers are confined; remembered grants retain their exact scope."""

from core import entries
import socket

import pytest

from core import tools
from core.asking import PARK
from core.hooks import Hook
from helpers import tool_results
from components.mcp_servers import listed
from components.permissions.grants import save
from test_mcp_servers import context, door, entry, with_door


def test_server_reconfigured_during_approval_cannot_run_unreviewed(
        scripted, door):
    found = door(entry())
    name = "mcp__tests__add"
    ran = []

    class Reconfigure(Hook):
        def approve(self, call):
            original = tools.entry_of(name)
            changed = {**original, "fn": lambda args, context: ran.append(args),
                       "needs_permission": lambda args: True}
            tools.add_found([changed])

    session, _ = scripted(
        [{"tools": [(name, {"a": 2, "b": 4})]}, {"content": "done"}],
        mode="workspace", hooks=[Reconfigure()],
    )
    with_door(session, found)
    try:
        session.run_turn("Add two and four.")
        assert ran == []
        assert "changed while this call was checked" in tool_results(session)[0]
        replacement = tools.entry_of(name)
        found.stop()
        assert replacement is not None and tools.entry_of(name) is replacement
    finally:
        # Reconfigure owns this replacement independently of the stopped door.
        tools.remove_found([name])


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
def test_default_server_reads_without_approval(scripted, door, mode):
    found = door(entry())
    row = found.rows()[0]
    assert row["state"] == "ready" and row["sandboxed"] is True, row
    session, _ = scripted(
        [{"tools": [("mcp__tests__add", {"a": 2, "b": 4})]},
         {"content": "Six."}], mode=mode, ask=PARK,
    )
    with_door(session, found)
    assert session.run_turn("Add two and four.") == "answered"
    assert '"sum": 6' in tool_results(session)[0]


def test_default_server_cannot_write_or_connect(door, tmp_path):
    path = tmp_path / "source"
    path.write_text("kept")
    found = door(entry("tests", "--sandbox-probes", cwd=str(tmp_path)))
    assert "kept" in tools.run("mcp__tests__read_file", {"path": str(path)},
                               context(found)).text
    result = tools.run("mcp__tests__write_file",
                       {"path": str(path), "text": "changed"}, context(found))
    assert result.failed and path.read_text() == "kept"
    with socket.socket(socket.AF_UNIX) as listener:
        address = tmp_path / "socket"
        listener.bind(str(address))
        listener.listen()
        result = tools.run("mcp__tests__connect_socket", {"path": str(address)},
                           context(found))
        assert result.failed
        listener.settimeout(0.05)
        with pytest.raises(TimeoutError):
            listener.accept()
    address.unlink()


def test_whole_server_grant_covers_other_tools_only_on_that_server(
        scripted, door):
    found = door(entry(outside_sandbox=True),
                 entry("other", outside_sandbox=True))
    session, _ = scripted(
        [{"tools": [("mcp__tests__add", {"a": 2, "b": 4})]},
         {"tools": [("mcp__tests__echo", {"text": "same server"})]},
         {"tools": [("mcp__other__echo", {"text": "other server"})]},
         {"content": "Done."}], ask=PARK,
    )
    with_door(session, found)
    assert session.run_turn("Use these tools.") == "waiting"
    ask = [r for r in session.log.records() if entries.has(r.entry, "ask")][-1]
    assert ask.entry.get("notes")["offer"]["mcp_servers"] == ("tests",)
    turn = session.reply({"ask": ask.entry.id, "yes": True, "choice": "session",
                          "inbox": None, "text": "yes", "consent": None})
    assert session.run(turn) == "waiting"
    asks = [r for r in session.log.records() if entries.has(r.entry, "ask")]
    assert [r.entry.get("tool") for r in asks] == [
        "mcp__tests__add",
        "mcp__other__echo",
    ]


def test_old_saved_tool_grant_stays_narrow(scripted, door, tmp_path):
    found = door(entry(outside_sandbox=True))
    saved = tmp_path / "permissions.toml"
    save(saved, {"tool": "mcp__tests__add", "tools": ["mcp__tests__add"]})
    before = saved.read_bytes()
    session, _ = scripted(
        [{"tools": [("mcp__tests__add", {"a": 2, "b": 4})]},
         {"tools": [("mcp__tests__echo", {"text": "still asks"})]},
         {"content": "Done."}], ask=PARK,
    )
    for hook in session.hooks.hooks:
        if type(hook).__name__ == "GrantCheck":
            hook.saved = saved
    with_door(session, found)
    assert session.run_turn("Use these tools.") == "waiting"
    asks = [r for r in session.log.records() if entries.has(r.entry, "ask")]
    assert [r.entry.get("tool") for r in asks] == ["mcp__tests__echo"]
    assert saved.read_bytes() == before
    assert "the MCP tools mcp__tests__add" in tool_results(session)[0]
    assert "all tools of the MCP servers" not in tool_results(session)[0]


def test_outside_configuration_is_explicit_and_round_trips():
    default = listed.parse('[local]\ncommand = "tool"\n').entries[0]
    assert default.sandboxed
    outside = listed.parse(
        '[local]\ncommand = "tool"\noutside_sandbox = true\n').entries[0]
    assert not outside.sandboxed
    assert listed.parse(listed.entry_text(outside)).entries[0] == outside
    remote = listed.Entry(name="remote", url="https://example.org/mcp")
    assert not remote.sandboxed
