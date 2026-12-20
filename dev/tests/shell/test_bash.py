"""The bash tool on its own: output whole, bounded only by memory (its ends
kept with its size past that), the timeout, and characters split across
reads. bash really runs."""

from core import entries
import os
import subprocess
import time

import pytest
from helpers import run_bash

import settings
import components.shell.tool as bash_tool
from components.shell import output as shell_output
from components.jobs import process
from components.sandbox.sandbox import Sandbox, Unsandboxed


# A small memory bound, so the tests stay quick
KEPT = 30_000


def test_long_output_comes_back_whole(tmp_path):
    # Its share of the context's room is the context component's to judge
    # (context/test_context.py)
    result = run_bash("seq 1 50000", sandbox=Sandbox(tmp_path))
    assert "Total output" not in result.text and "characters cut" not in result.text
    shown = result.text.split("Output:\n", 1)[1]
    assert shown == "".join(f"{n}\n" for n in range(1, 50_001))


def test_timeout_reports_and_kills(monkeypatch, tmp_path):
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", 1)
    result = run_bash("echo started; sleep 30", sandbox=Sandbox(tmp_path))
    assert result.text.startswith("Timed out after 1 s")
    assert "started" in result.text


def test_large_output_keeps_its_ends_and_a_bounded_buffer(monkeypatch, tmp_path):
    monkeypatch.setitem(settings.DEFAULTS, "command_output_kept_chars", KEPT)
    most = calls = 0
    add = bash_tool.OutputBuffer.add

    def measured_add(self, data, final=False):
        nonlocal most, calls
        add(self, data, final=final)
        half = KEPT // 2
        assert len(self.head) <= half
        assert len(self.tail) <= half
        most = max(most, len(self.head) + len(self.tail))
        calls += 1

    monkeypatch.setattr(bash_tool.OutputBuffer, "add", measured_add)
    size = 32 * 1024 * 1024
    result = run_bash(
        f"printf 'start\\n'; head -c {size} /dev/zero; printf '\\nfinish\\n'",
        sandbox=Unsandboxed(tmp_path),
    )
    characters = size + len("start\n\nfinish\n")
    assert result.text.startswith("Exit code: 0\n")
    assert f"Total output: 3 lines, {characters} characters " in result.text
    cut = characters - KEPT
    assert f"[... {cut} characters cut ...]" in result.text
    shown = result.text.split("Output:\n", 1)[1]
    assert shown.startswith("start\n")
    assert shown.endswith("\nfinish\n")
    assert most == KEPT
    assert calls > 1


@pytest.mark.parametrize("chunk_size", [1, 7, 65536])
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"line\nlast",
        b"x" * (KEPT - 1),
        b"x" * KEPT,
        b"x" * (KEPT + 1),
        (
            "é" * (KEPT // 2 - 1)
            + "🙂xyé"
            + "z" * (KEPT // 2 - 1)
        ).encode("utf-8"),
        b"first\r\nsecond\rlast\r",
        b"valid\n\xff\xc3(\xf0\x9f",
    ],
    ids=[
        "empty", "short", "under", "at", "over", "multibyte", "newlines", "invalid"
    ],
)
def test_streamed_output_matches_full_text_format(data, chunk_size):
    output = bash_tool.OutputBuffer(KEPT)
    for start in range(0, len(data), chunk_size):
        output.add(data[start : start + chunk_size])
    output.add(b"", final=True)
    text = data.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    limit = KEPT
    assert shell_output.format_output("Exit code: 0", 1.25, output) == (
        shell_output.format_output("Exit code: 0", 1.25, text, limit)
    )


def test_bash_decodes_characters_split_across_reads(monkeypatch, tmp_path):
    read = os.read

    def one_byte(fd, size):
        return read(fd, min(size, 1))

    monkeypatch.setattr(os, "read", one_byte)
    result = run_bash(
        "printf 'caf\\303\\251\\360\\237\\231\\202\\r\\nlast\\rbroken\\377\\342'",
        sandbox=Unsandboxed(tmp_path),
    )
    assert result.text.startswith("Exit code: 0\n")
    assert result.text.split("Output:\n", 1)[1] == "café🙂\nlast\nbroken��"


def test_timeout_while_printing_returns_output_and_ends_the_group(
    monkeypatch, tmp_path
):
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", 1)
    monkeypatch.setitem(settings.DEFAULTS, "command_output_kept_chars", KEPT)
    started = time.monotonic()
    result = run_bash(
        "echo $$ > group.pid; while :; do echo still-printing; done",
        sandbox=Unsandboxed(tmp_path),
    )
    assert time.monotonic() - started < 1 + process.process_tree.KILL_GRACE_SECONDS + 2
    assert result.text.startswith("Timed out after 1 s and was killed.")
    assert "still-printing" in result.text
    assert "Total output:" in result.text
    pid = int((tmp_path / "group.pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)




def test_a_commands_answer_carries_its_fields_beside_its_text(scripted):
    # Design rule 4: what a command came to is data its record carries (the
    # fields bash declares), and where its output starts in the text, so no
    # reader takes it from bash's words
    session, _ = scripted([
        {"tools": [("run_command", {"command": "printf 'a\\nb'"})]},
        {"tools": [("run_command", {"command": "exit 3"})]},
        {"content": "done"},
    ])
    session.run_turn("q")
    ran, failed = [
        r for r in session.log.records() if entries.has(r.entry, "tool_result")
    ]
    assert ran.entry.get("fields")["exit_code"] == 0
    assert isinstance(ran.entry.get("fields")["wall_seconds"], float)
    assert "failed" not in (ran.entry.fields or {})
    assert ran.entry.get("result")[ran.entry.get("output_at"):] == "a\nb"
    assert (
        failed.entry.get("fields")["exit_code"] == 3
        and failed.entry.get("failed") is True
    )
    # Nothing printed: the output part is empty
    assert failed.entry.get("result")[failed.entry.get("output_at"):] == ""
    from core import tools

    declared = tools.TOOLS["run_command"]["output_schema"]["properties"]
    assert set(ran.entry.get("fields")) <= set(declared)


def test_a_tool_that_gives_fields_it_doesnt_declare_fails(monkeypatch):
    from core import tools

    entry = tools.TOOLS["run_command"]
    monkeypatch.setitem(entry, "fn", lambda command, **_: tools.Result(
        "x", fields={"surprise": 1}))
    answer = tools.run("run_command", {"command": "true"})
    assert answer.failed and "surprise" in answer.text

@pytest.mark.parametrize("background", [True, False])
def test_failed_job_transfer_leaves_no_shell_or_pipe(tmp_path, monkeypatch, background):
    children = []

    class Jobs:
        spawn = staticmethod(lambda start, spec: start(spec))

        @staticmethod
        def has_room():
            return True

        @staticmethod
        def start(proc, command, ran=0.0):
            children.append(proc)
            raise OSError(28, "No space left on device")

    box = Sandbox(tmp_path)
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", 0.1)
    try:
        with pytest.raises(OSError, match="No space"):
            run_bash("exec sleep 30", sandbox=box, jobs=Jobs(), background=background)
        proc, = children
        assert proc.returncode is not None and proc.stdout.closed
        assert proc.stderr is None or proc.stderr.closed
        assert not process.process_tree.group_alive(proc.pid)
    finally:
        for proc in children:
            process.stop_and_close(proc)


def test_command_scope_is_per_call_and_cwd_never_grants_writes(tmp_path):
    root = tmp_path / "work"
    (root / "src").mkdir(parents=True)
    outside = tmp_path / "sibling"
    outside.mkdir()
    box = Unsandboxed(root)
    result = run_bash("pwd && touch sample", cwd="src", sandbox=box, mode="workspace")
    assert not result.failed and str(root / "src") in result.text
    assert (root / "src" / "sample").is_file()
    assert run_bash("touch bad", sandbox=box, cwd=str(outside), mode="workspace").failed
    assert run_bash("touch bad", sandbox=box, mode="readOnly", network="off").failed
    assert not (root / "bad").exists() and not (outside / "bad").exists()
    assert box.allow_network and not box.sandboxed
    assert not run_bash("touch ok", sandbox=box, cwd=str(outside)).failed
    assert (outside / "ok").is_file()
    assert box.for_command("readOnly", "off").mount_plan().network == "off"


def test_command_narrowing_cannot_raise_any_ceiling(tmp_path):
    box = Sandbox(tmp_path, read_only=True)
    for change in (dict(network="on"), dict(mode="workspace"), dict(mode="full"),
                   dict(mode="readOnly", outside_sandbox=True)):
        with pytest.raises(bash_tool.SandboxError):
            run_bash("true", sandbox=box, **change)
    for seconds in (0, True, settings.DEFAULTS["command_foreground_seconds"] + 1):
        with pytest.raises(ValueError):
            run_bash("true", sandbox=box, timeout_seconds=seconds)
    result = run_bash("sleep 10", sandbox=box, timeout_seconds=1)
    assert result.fields["timed_out"] and "after 1 s" in result.text
