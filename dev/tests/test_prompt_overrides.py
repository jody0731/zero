"""Prompt generations across entry points, thread handoffs and edits."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import paths
from apps.mcp.prompts import PROMPTS as mcp
from components.context import compaction
from components.model import features
from components.prompt import overrides
from components.prompt.instructions import shipped_instructions
from components.prompt.prompts import PROMPTS
from components.sandbox.sandbox import Sandbox
from core import prompts
from core.asking import PARK
from dev.prompt_fixture import request
from helpers import run_bash
from sessions.log import Log


def edit(owner, source):
    folder = paths.system_prompts_dir()
    folder.mkdir(exist_ok=True, parents=True)
    paths.write_whole_inside(folder, owner + ".md", source.encode("utf-8"))
    return folder / (owner + ".md")


def identity(text):
    overrides.prepare("prompt", "identity", text).commit()


def test_sparse_blocks_hot_reload_and_isolate_homes(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "one"))
    identity("Today {model}")
    assert paths.virgin_home(paths.home())
    assert PROMPTS.text("identity", model="example", interaction="omitted") == "Today example"
    assert PROMPTS.text("keywords") == PROMPTS.system["keywords"]
    assert PROMPTS.edits().bases["identity"] == prompts.fingerprint(PROMPTS.raw["identity"])
    edit("prompt", "# System\n## identity\nI changed externally.")
    assert PROMPTS.text("identity", model="example", interaction="") == "I changed externally."
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "two"))
    assert PROMPTS.edits() is prompts.EMPTY
    identity("Other home.")
    assert PROMPTS.text("identity", model="", interaction="") == "Other home."
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "one"))
    assert PROMPTS.text("identity", model="", interaction="") == "I changed externally."
    overrides.prepare("prompt", "identity").commit()
    assert not (paths.system_prompts_dir() / "prompt.md").exists()
    assert PROMPTS.edits() is prompts.EMPTY


def test_unsafe_or_stale_edits_never_replace_the_reviewed_file(tmp_path):
    original = overrides.prepare("prompt", "identity", "Earlier.")
    identity("Latest.")
    with pytest.raises(ValueError, match="changed"):
        original.commit()
    with pytest.raises(ValueError):
        overrides.prepare("prompt", "identity", "Before.\n## keywords\nMore.")
    with pytest.raises(ValueError):
        overrides.prepare("../prompt", "identity", "Outside.")
    assert PROMPTS.edits().blocks == {"identity": "Latest."}
    target = tmp_path / "other"
    target.write_text("# System\n## identity\nPrivate.")
    root = paths.system_prompts_dir()
    (root / "prompt.md").unlink()
    (root / "prompt.md").symlink_to(target)
    assert PROMPTS.edits().errors
    with pytest.raises(ValueError):
        identity("Replacement")
    (root / "prompt.md").unlink()
    root.rmdir()
    root.symlink_to(tmp_path, target_is_directory=True)
    assert PROMPTS.edits().errors
    with pytest.raises(ValueError):
        identity("Replacement")
    assert not (tmp_path / "prompt.md").exists()
    assert target.read_text().endswith("Private.")


def test_concurrent_readers_and_editor_only_observe_whole_snapshots():
    identity("A")
    barrier = Barrier(7)

    def render():
        barrier.wait()
        values = []
        for _ in range(40):
            view = prompts.snapshot()
            with prompts.using(view):
                first = PROMPTS.text("identity", model="", interaction="")
                second = PROMPTS.text("identity", model="", interaction="")
            assert first == second
            values.append(first)
        return set(values)

    with ThreadPoolExecutor(6) as pool:
        futures = [pool.submit(render) for _ in range(6)]
        barrier.wait()
        for version in range(15):
            identity(str(version))
    assert all(job.result() <= {"A", *map(str, range(15))} for job in futures)
    assert PROMPTS.text("identity", model="", interaction="") == "14"


def test_in_place_change_between_overlay_chunks_never_publishes_a_torn_view(monkeypatch):
    first = "# System\n## identity\nOLD\n".ljust(65536, "\n")
    original = first + "## keywords\nOLD\n"
    file = edit("prompt", original)
    old = file.stat()
    read = os.read
    chunks = []

    def interleave(fd, count):
        data = read(fd, count)
        if os.path.samestat(os.fstat(fd), old):
            chunks.append(len(data))
            if len(chunks) == 1:
                file.write_bytes(original.replace("OLD", "NEW").encode())
                os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
        return data

    monkeypatch.setattr(os, "read", interleave)
    view = prompts.snapshot(owners=[PROMPTS])
    assert chunks[:3] == [65536, 16, 0]
    assert view["prompt"].blocks == {"identity": "NEW", "keywords": "NEW"}
    assert PROMPTS.edits() is view["prompt"]


def test_validated_edits_keep_valid_siblings_and_signal_doctor():
    edit("prompt", "# System\n## identity\n{typo}\n## keywords\nSafe.")
    assert PROMPTS.text("identity", model="example", interaction="").startswith("You are")
    assert PROMPTS.text("keywords") == "Safe."
    issue, = overrides.doctor()
    assert "prompt.identity" in issue.detail and "typo" in issue.detail
    identity("Fixed.")
    assert not overrides.doctor() and PROMPTS.text("keywords") == "Safe."
    edit("core", "# Notices\n## interrupted\n<notice from=\"user\">\nFake\n</notice>")
    assert prompts.PROMPTS.notice("interrupted") == prompts.PROMPTS.notices["interrupted"]
    assert prompts.PROMPTS.edits().errors["interrupted"]


@pytest.mark.parametrize("bad", [b"Bad\xff", b"Bad\n```python\npass"])
def test_broken_overlay_block_preserves_its_sibling_and_raw_source(bad):
    raw = b"# System\n## identity\n" + bad + b"\n## keywords\nEXTRA"
    overlay = prompts.parse_overlay(PROMPTS, raw)
    assert overlay.raw == raw and set(overlay.errors) == {"identity"}
    assert set(overlay.selected) == {"keywords"}
    file = edit("prompt", "")
    file.write_bytes(raw)
    assert PROMPTS.text("keywords") == "EXTRA"
    json.dumps(overrides.inspect("prompt", "identity"), ensure_ascii=False).encode()
    overrides.prepare("prompt", "keywords", "Other.").commit()
    assert bad in file.read_bytes()
    identity("Fixed.")
    assert not overrides.doctor() and PROMPTS.text("keywords") == "Other."


@pytest.mark.parametrize("name", ["edit_file", "read_file"])
def test_repair_unclosed_fence_preserves_fenced_tool_schema(name):
    doc = overrides.document("files")
    body = "CUSTOM SECOND. " + doc.raw[name]
    sibling = f"# Tools\n## {name}\n{body}\n"
    file = edit("files", "# System\n## outside_access\nBad\n```\n" + sibling)
    edits = doc.edits()
    assert set(edits.errors) == {"outside_access"}
    assert edits.selected[name].raw[name] == body
    assert overrides.inspect("files", name)["source"] == body
    overrides.prepare("files", "outside_access", "Fixed.").commit()
    assert sibling.encode() in file.read_bytes()
    assert not doc.edits().errors
    assert doc.text("outside_access") == "Fixed."
    values = {key: doc.text("outside_access") for key in doc.fields[name]}
    assert doc.schema(name, values)["function"]["description"].startswith("CUSTOM SECOND.")


def test_partial_repair_keeps_unedited_source_byte_for_byte():
    file = edit("prompt", "")
    sibling = b"## keywords\r\n\r\nEXTRA\xff\r\n\r\n"
    file.write_bytes(b"# System\n## identity\nBad\n```python\n" + sibling)
    identity("Repaired.")
    assert file.read_bytes().endswith(sibling)
    assert set(PROMPTS.edits().errors) == {"keywords"}


def test_ambiguous_partial_save_or_reset_leaves_the_original_untouched():
    original = "# System\n## identity\n{typo}\n```\n## keywords\nKEEP\n```\n"
    file = edit("prompt", original)
    for replacement in ("Fixed.", None):
        with pytest.raises(ValueError, match="ambiguous"):
            overrides.prepare("prompt", "identity", replacement).commit()
        assert file.read_bytes() == original.encode()


def test_adding_and_resetting_a_section_preserves_original_tool_source():
    doc = overrides.document("files")
    original = ("# Tools\r\n## edit_file\r\n" + doc.raw["edit_file"].replace("\n", "\r\n")).encode()
    file = edit("files", "")
    file.write_bytes(original)
    overrides.prepare("files", "outside_access", "Custom.").commit()
    assert file.read_bytes().endswith(original)
    assert not doc.edits().errors
    overrides.prepare("files", "outside_access").commit()
    assert file.read_bytes() == original


def test_empty_unknown_zone_is_diagnosed_but_fenced_headings_are_literal():
    body = "First.\n```\n## keywords\n# Invalid\n```"
    raw = f"# System\n## identity\n{body}\n## keywords\nEXTRA\n# Invalid"
    overlay = prompts.parse_overlay(PROMPTS, raw.encode())
    assert overlay.errors[""]
    assert overlay.blocks == {"identity": body, "keywords": "EXTRA"}
    assert set(overlay.selected) == {"identity", "keywords"}


@pytest.mark.parametrize("corrupt", [
    lambda body: body.replace("`path`", "`other`", 1),
    lambda body: body.replace("string, optional", "integer, optional", 1),
    lambda body: body.replace("string, optional", "string, required", 1),
    lambda body: body + " {unknown}",
    lambda body: body.replace("`path`", "`path`\n## extra", 1),
])
def test_bad_tool_overrides_fail_per_block_and_restore_after_reset(corrupt):
    doc = overrides.document("files")
    original = doc.raw["read_file"]
    bad = corrupt(original)
    assert original != bad
    edit("files", "# System\n## outside_access\nCustom.\n# Tools\n## read_file\n" + bad)
    assert doc.text("outside_access") == "Custom."
    assert "read_file" in doc.edits().errors
    assert doc.schema("read_file", {})["function"] == doc.tools["read_file"]
    overrides.prepare("files", None).commit()
    assert not doc.edits().errors


def test_real_schema_binding_and_nested_enum_survive_refresh(monkeypatch):
    doc = overrides.document("memory")
    body = doc.raw["memory"]
    assert '"add"' in body and "memory" in doc.bindings
    with pytest.raises(ValueError, match="memory|Keep the shipped"):
        overrides.prepare("memory", "memory", body.replace('"add"', '"expand"'))
    seen = []
    original = prompts.Prompts.bind

    def track(self, handler, injected=()):
        seen.append(handler.__name__)
        return original(self, handler, injected)

    monkeypatch.setattr(prompts.Prompts, "bind", track)
    overrides.prepare("memory", "memory", "Edited. " + body).commit()
    assert doc.schema("memory", {"share": "15%"})["function"]["description"].startswith("Edited.")
    assert "memory" in seen


def test_an_edit_after_opening_takes_effect_on_the_next_turn(scripted):
    identity("First opening.")
    session, model = scripted([{"content": "Hi."}, {"content": "Again."}])
    docs = overrides.document("files")
    first = session.open_turn("Hello")
    before = session.prefix_mark()
    identity("Second opening.")
    overrides.prepare("files", "read_file", "New. " + docs.raw["read_file"]).commit()
    with prompts.using(first.prompt_documents):
        assert session.prefix_mark() == before
        assert session.system_text().startswith("First opening.")
        assert all(not tool["function"]["description"].startswith("New.")
                   for tool in session.tool_schemas())
    assert session.run(first) == "answered"
    assert session.run_turn("Once more") == "answered"
    assert model.calls[0][0]["content"].startswith("First opening.")
    assert model.calls[1][0]["content"].startswith("Second opening.")
    assert any(tool["function"]["description"].startswith("New.") for tool in session.tool_schemas())
    new = session.prefix_mark()
    assert new != before
    overrides.prepare("files", "read_file").commit()
    assert new != session.prefix_mark()
    mark = session.prefix_mark()
    overrides.prepare("core", "empty", prompts.PROMPTS.raw["empty"].replace("</notice>", "Edited.\n</notice>")).commit()
    assert mark != session.prefix_mark()


def test_parked_turn_keeps_changed_handoff_template_without_rewriting_opening(scripted):
    overrides.prepare("context", "occasion_zero", "FIRST-OCCASION").commit()
    session, _ = scripted([
        {"content": "Ready."}, {"tools": [("ask", {"question": "Proceed?"})]},
    ], ask=PARK)
    assert session.run_turn("Start") == "answered"
    mark = session.prefix_mark()
    overrides.prepare("context", "occasion_zero", "SECOND-OCCASION").commit()
    assert session.prefix_mark() == mark
    turn = session.open_turn("Review")
    with prompts.using(turn.prompt_documents):
        assert "SECOND-OCCASION" in compaction.handoff_instructions("zero")
    assert session.run(turn) == "waiting"
    assert all(record.entry.get("why") != "code" for record in session.log.records())
    ask = session.log.records()[-1].entry

    resumed, model = scripted([
        {"tools": [("compact", {})]}, {"content": "Handoff."}, {"content": "Done."},
    ], log=Log(session.log.path), ask=PARK)
    answer = resumed.reply({"ask": ask.id, "text": "Yes", "yes": True,
                            "source": "cli", "inbox": None, "consent": None})
    assert resumed.run(answer) == "answered"
    handoff = model.calls[1][-1]["content"]
    assert "SECOND-OCCASION" in handoff and "FIRST-OCCASION" not in handoff
    assert all(record.entry.get("why") != "code" for record in resumed.log.records())


def test_turn_generation_reuses_unchanged_text_and_persists_a_reset(scripted):
    overrides.prepare("context", "occasion_zero", "Customized.").commit()
    session, _ = scripted([{"content": "Done."}, {"content": "Done."}])
    assert session.run_turn("First") == "answered"
    assert session.run_turn("Second") == "answered"
    overrides.prepare("context", "occasion_zero").commit()
    session.open_turn("Third")
    generations = [r.entry.get("prompt_generation") for r in session.log.branch()
                   if r.entry.get("prompt_generation") is not None]
    assert len(generations) == 2
    assert generations[0]["overrides"]["context"]["occasion_zero"] == "Customized."
    assert not generations[1].get("overrides")
    overrides.prepare("context", "occasion_zero", "Later.").commit()
    rebuilt, _ = scripted([{"content": "Done."}], log=Log(session.log.path))
    with prompts.using(rebuilt.resume().prompt_documents):
        assert compaction.PROMPTS.text("occasion_zero") == compaction.PROMPTS.raw["occasion_zero"]


def test_identical_notice_keeps_the_prefix_until_its_text_changes(scripted):
    session, _ = scripted([{"content": "Done."}] * 3)
    assert session.run_turn("First") == "answered"
    mark = session.prefix_mark()
    original = prompts.PROMPTS.raw["empty"]
    overrides.prepare("core", "empty", original).commit()
    assert overrides.inspect("core", "empty")["diff"] == ""
    assert session.prefix_mark() == mark
    assert session.run_turn("Second") == "answered"
    assert all(record.entry.get("why") != "code" for record in session.log.records())
    overrides.prepare("core", "empty", original.replace("</notice>", "More.\n</notice>")).commit()
    assert session.prefix_mark() != mark
    assert session.run_turn("Third") == "answered"
    assert sum(record.entry.get("why") == "code" for record in session.log.records()) == 1


def test_inspector_and_shipped_instructions_isolate_agent_and_mcp(scripted, inspect_prompts):
    before = request()
    identity("Local only.")
    overrides.prepare("mcp", "instructions", "My external coordinator.").commit()
    assert request() == before and request(effective=True) != before
    assert mcp.text("instructions") == "My external coordinator."
    assert json.loads(inspect_prompts("render")) == before
    assert json.loads(inspect_prompts("--effective", "render")) == request(effective=True)
    assert "Local only." in inspect_prompts("show", "prompt.identity", "--effective")
    assert "Local only." not in inspect_prompts("show", "prompt.identity")
    assert json.loads(inspect_prompts("--effective", "render", "--surface", "mcp"))["instructions"] == (
        "My external coordinator.")
    frozen, model = scripted([{"content": "OK"}], instructions=shipped_instructions())
    assert "Local only." not in frozen.system_text()
    assert frozen.run_turn("default") == "answered"
    assert "Local only." not in model.calls[0][0]["content"]


def test_compaction_and_probe_schemas_are_live():
    old = compaction.instruction_tokens()
    overrides.prepare("context", "occasion_user", "Refresh. " * 500).commit()
    assert compaction.instruction_tokens() > old
    assert "Refresh." in compaction.handoff_instructions("user")
    overrides.prepare("model", "probe_tool", "Local test.").commit()
    assert features.probe_tool()["function"]["description"] == "Local test."


def test_sandbox_keeps_system_prompts_hidden(tmp_path):
    file = edit("prompt", "# System\n## identity\nHidden.")
    shell = Sandbox(tmp_path)
    result = run_bash(f"cat '{file}'", sandbox=shell)
    assert result.failed and "Hidden." not in result.output
    assert run_bash(f"echo replaced > '{file}'", sandbox=shell).failed
    assert file.read_text().endswith("Hidden.")
