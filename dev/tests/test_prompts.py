"""The prompt contract from the owner's Markdown through the first wire request."""

import inspect
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

import assembly
from apps.mcp import server
from client.zero_client import ZeroClient
from components.model.apis import chat_completions, google_interactions, responses
from components.prompt import hooks
from components.web import tool as web
from components.prompt.instructions import shipped_instructions
from core import entries, prompts, tools
from dev.evalkit.scripted import ScriptedModel
from dev.prompt_fixture import HOSTS, MODES


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("network", ("on", "off"))
def test_inspector_matches_a_real_session_and_responses_request(tmp_path, monkeypatch, mode, network, inspect_prompts):
    # No optional search service in the inspector's synthetic model directory.
    monkeypatch.setattr(web, "available_services", lambda: {})
    session = assembly.make_session(
        "example", tmp_path / "log", mode=mode, network=network, workspace=tmp_path,
        client=ScriptedModel([]), instructions=shipped_instructions(),
    )
    host, shell, workspace, scratch = HOSTS["linux"]
    session.tool_context.update(
        shell=shell, jobs=object(), on_a_server=True,
        session_boards=SimpleNamespace(attached=lambda: False),
        session_subagents=SimpleNamespace(can_start=lambda: True, max_depth=lambda: 3),
        own_files={"soul": "SOUL.md"}, search=object(),
    )
    from dataclasses import replace
    profile = replace(hooks.operating_system.probe(), os_name=host, shell=shell)
    monkeypatch.setattr(hooks.operating_system, "probe", lambda: profile)
    monkeypatch.setattr(hooks, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 13, 12)))
    box = session.tool_context["sandbox"]
    monkeypatch.setattr(box, "private_tmp", lambda: scratch)
    opening = session.system_text().replace(str(tmp_path), workspace)
    conversation = [
        entries.root("system_prompt", "system", text=opening),
        entries.make("user_message", origin="user", id="fixture", fields={"text": "Hello"}),
    ]
    request = responses.request("example", conversation, tools=session.tool_schemas())
    assert json.loads(inspect_prompts("render", "--mode", mode, "--network", network)) == request


def test_inspector_surfaces_and_tool_locations(inspect_prompts):
    mcp = json.loads(inspect_prompts("render", "--surface", "mcp"))
    assert mcp == {"instructions": server.PROMPTS.text("instructions"), "tools": list(server.PROMPTS.mcp_tools())}
    rows = inspect_prompts("list").splitlines()
    assert len(set(row.split("\t")[0] for row in rows)) == len(rows)
    assert sum(row.endswith("\tTools") for row in rows) == len(tools.TOOLS) + len(server.PROMPTS.mcp_tools())
    assert "components/shell/tool.py:" in inspect_prompts("show", "shell.run_command")
    assert "shell.run_command" in inspect_prompts("grep", "fresh .* shell")
    for os_name, (host, shell, workspace, scratch) in HOSTS.items():
        request = json.loads(inspect_prompts("render", "--os", os_name))
        for key, value in (("os", host), ("workspace", workspace), ("shell", shell), ("$TMPDIR", scratch)):
            assert f"- {key}: {value}" in request["instructions"]


def test_every_show_location_points_to_the_bound_tool_function(inspect_prompts, lab_tools):
    for row in inspect_prompts("list").splitlines():
        identifier, _, _, zone = row.split("\t")
        if zone != "Tools":
            continue
        owner, name = identifier.split(".")
        fn = getattr(ZeroClient, name) if owner == "mcp" else tools.TOOLS[name]["fn"]
        shown = inspect_prompts("show", identifier)
        location = shown.splitlines()[0].split("\t")[2]
        file, line = location.rsplit(":", 1)
        assert (lab_tools / file).resolve() == Path(inspect.getfile(fn)).resolve()
        lines, first = inspect.getsourcelines(fn)
        assert int(line) == first + next(
            i for i, text in enumerate(lines) if text.lstrip().startswith(f"def {name}(")
        )


@pytest.mark.parametrize("change", ("name", "type", "status", "missing", "unused", "extra"))
def test_drift_fails_at_declaration(change):
    line = "- `path` (string, required): The path."
    if change == "name":
        line = line.replace("path", "folder")
    if change == "type":
        line = line.replace("string", "integer")
    if change == "status":
        line = line.replace("required", "optional")
    if change == "missing":
        line = ""
    if change == "extra":
        line += " {extra}"
    with pytest.raises(ValueError):
        document = prompts.Prompts("# Tools\n## open_path\nOpen a file.\n" + line,
                                   open_path=("unused",) if change == "unused" else ())

        @tools.tool(document)
        def open_path(path: str):
            pass


@pytest.mark.parametrize("owner", ["parameters", "output"])
def test_nested_schema_descriptions_cannot_leak_unbound_placeholders(owner):
    spec = {owner: {"items": {"items": {"description": "Item {missing}"}}}}
    document = ("# Tools\n## send\nSend items.\n- `items` (array, required): Objects.\n"
                f"```json\n{json.dumps(spec)}\n```")
    with pytest.raises(ValueError, match="unbound placeholder"):
        prompts.Prompts(document)


@pytest.mark.parametrize("mutation", ["replace", "delete", "add", "duplicate"])
def test_memory_implementation_rejects_a_changed_action_domain(mutation):
    from components.memory import tool

    text = prompts.read(tool.__file__)
    replacement = {"replace": '"invented"', "delete": "", "add": '"add", "invented"',
                   "duplicate": '"add", "add"'}[mutation]
    text = text.replace('"add",', replacement + ("," if replacement else ""))
    document = prompts.Prompts(text, instruction_files=("files",), other_files=("files",),
                               memory=("share",))
    with pytest.raises(ValueError, match="enum|action"):
        document.bind(tool.memory, ("own_files", "notes", "mode", "sandbox"))


def test_language_fences_keep_shell_comments_and_nested_fences_literal():
    body = "````bash\n# comment\n```\n## not_a_prompt\n````"
    document = prompts.Prompts(f"# System\n## example\n{body}\n\n## next\nEnd.")
    assert document.text("example") == body and document.text("next") == "End."
    with pytest.raises(ValueError, match="Unclosed"):
        prompts.Prompts("# System\n## example\n```bash\n# comment")


@pytest.mark.parametrize("name, setting, label", [
    ("generate_image", "image_service", "Image"),
    ("generate_speech", "tts_service", "Text-to-speech"),
    ("generate_video", "video_service", "Video"),
])
def test_rendered_generation_schema_names_the_service_and_its_off_state(name, setting, label):
    def description(limits, context):
        schema = tools.TOOLS[name]["render"](limits, context)
        return schema["function"]["parameters"]["properties"]["service"]["description"]

    assert description({}, {}) == f"{label} service for this call. The default is the session's current choice."
    media = {"media": SimpleNamespace(_session=None)}
    assert description({setting: "off"}, media) == f"{label} service is off in this session's settings."


def test_binding_renders_two_argument_values_without_interpolating_inputs_twice():
    document = prompts.Prompts("# Tools\n## value\n{word} {count}", value=("word", "count"))

    @tools.tool(document, values={"word": lambda limits, context: context.get("word", ""),
                                  "count": lambda limits, context: limits.get("count", 0)})
    def value():
        pass

    assert value.declared["render"]({"count": 2}, {"word": "{count}"})["function"]["description"] == "{count} 2"
    with pytest.raises(ValueError):
        tools.tool(document, values={"word": lambda limits, context: "hello"})(value)


def test_every_notice_is_user_history_on_all_three_wires():
    opening = entries.root("system_prompt", "system", text="Opening")
    for document in assembly.PROMPT_DOCUMENTS.values():
        for name in document.notices:
            notice = document.notice(name, **dict.fromkeys(document.fields[name], "event"))
            assert notice.startswith('<notice from="') and notice.endswith("</notice>")
            passage = entries.root("note", "system", text=notice, loaded_by="declarative")
            history = [opening, passage]
            chat = chat_completions.request("example", history)
            assert chat["messages"] == [{"role": "system", "content": "Opening"},
                                        {"role": "user", "content": notice}]
            response = responses.request("example", history)
            assert response["instructions"] == "Opening"
            assert response["input"] == [{"type": "message", "role": "user", "content": notice}]
            google = google_interactions.request("example", history)
            assert google["system_instruction"] == "Opening"
            assert google["input"] == [{"type": "user_input", "content": [{"type": "text", "text": notice}]}]


def test_an_initial_notice_cannot_be_hoisted_even_if_stored_as_system():
    text = prompts.PROMPTS.notice("empty")
    history = [entries.root("system_prompt", "system", text=text)]
    response = responses.request("example", history)
    assert "instructions" not in response
    assert response["input"] == [{"type": "message", "role": "user", "content": text}]
    chat = chat_completions.request("example", history)
    assert chat["messages"] == [{"role": "user", "content": text}]
    google = google_interactions.request("example", history)
    assert "system_instruction" not in google
    assert google["input"] == [{"type": "user_input", "content": [{"type": "text", "text": text}]}]


def test_responses_keeps_the_workspace_snapshot_and_reports_full_on_resume(tmp_path, monkeypatch, discovered):
    monkeypatch.setattr(hooks, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 13, 12)))
    model = ScriptedModel([{"content": "reply"}] * 2)

    def session(mode, log=None):
        return assembly.make_session(
            "openai/prism", tmp_path / "log", mode=mode, network="off",
            workspace=tmp_path, client=model, log=log,
        )

    first = session("workspace")
    assert first.run_turn("Which mode is in effect?") == "answered"
    mark = first.prefix_mark()
    assert first.tool_context["sandbox"].mount_plan().hidden
    assert not first.tool_context["outside"].mount_plan().hidden
    resumed = session("full", first.log)
    assert not resumed.tool_context["sandbox"].mount_plan().hidden
    assert resumed.run_turn("Which mode is in effect now?") == "answered"
    assert resumed.prefix_mark() == mark
    assert model.apis == ["responses", "responses"]
    before, after = model.calls
    assert before[0]["role"] == "system"
    assert after[0] == before[0]
    instructions = before[0]["content"]
    assert "Environment at session start\n- os:" in instructions
    assert "- mode: workspace —" in instructions and "- network: off —" in instructions
    assert 'Each later <notice from="environment"> updates only the fields it lists.' in instructions
    assert "The latest value for each field is the one in effect." in instructions
    assert after[-1] == {
        "type": "message", "role": "user",
        "content": (
            '<notice from="environment">\nEnvironment updated\n'
            "- mode: full — full filesystem access, subject to configured path limits "
            "(sandbox: off. Commands can access this instance's home, runtime files and credentials.)\n"
            "- $TMPDIR: unset\n</notice>"
        ),
    }


def test_overnight_date_and_workspace_deltas_are_emitted_once(scripted, monkeypatch, tmp_path):
    session, model = scripted([{"content": "reply"}] * 3)
    session.run_turn("first")
    tomorrow = datetime.now() + timedelta(days=1)
    monkeypatch.setattr(hooks, "datetime", SimpleNamespace(now=lambda: tomorrow))
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(session.tool_context["sandbox"], "workspace", other)
    session.run_turn("second")
    session.run_turn("third")
    assert model.calls[0][0] == model.calls[2][0]
    notices = [item["content"] for item in model.calls[2]
               if item.get("content", "").startswith('<notice from="environment">')]
    assert notices == [
        f'<notice from="environment">\nEnvironment updated\n- workspace: {other}\n- date: {tomorrow.date()}\n</notice>'
    ]


def test_prefix_depends_only_on_active_templates_and_opening_values(scripted, monkeypatch):
    session, _ = scripted([{"content": "done"}])
    session.run_turn("go")
    mark = session.prefix_mark()
    doc = hooks.PROMPTS
    monkeypatch.setitem(doc.notices, "fork", "changed notice")
    monkeypatch.setitem(doc.notices, "environment_delta", "changed environment notice")
    monkeypatch.setitem(doc.system, "narrowed", "inactive")
    monkeypatch.setattr(assembly, "__file__", "/no/such/source.py")
    monkeypatch.setitem(session.tool_context, "deferred_tools", lambda: [object()])
    assert session.prefix_mark() == mark
    with monkeypatch.context() as changes:
        changes.setitem(doc.system, "identity", "changed identity")
        assert session.prefix_mark() != mark
    with monkeypatch.context() as changes:
        changes.setitem(tools.TOOLS["read_file"]["prompts"].templates, "read_file", "changed")
        assert session.prefix_mark() != mark
    for owner, block in (("permissions", "user"), ("shell", "outside_access")):
        with monkeypatch.context() as changes:
            changes.setitem(assembly.PROMPT_DOCUMENTS["components/" + owner].system, block, "changed")
            assert session.prefix_mark() != mark
    session.opening_text += "\nchanged value"
    assert session.prefix_mark() != mark


def test_replacement_during_validation_never_reaches_decision_or_execution(scripted):
    from helpers import tool_results

    name = "fixture_replaced"
    ran = []

    def declaration(kind, validate=None):
        return tools.found_tool(
            name, "Test", {"type": "object", "properties": {"item": {"type": kind}}},
            lambda args, context: ran.append(args), validate=validate,
        )

    def replace(args):
        tools.add_found([declaration("integer")])

    tools.add_found([declaration("string", replace)])
    try:
        session, _ = scripted([{"tools": [(name, {"item": "word"})]}, {"content": "done"}])
        assert session.run_turn("q") == "answered"
        assert not ran
        assert tools.TOOL_CHANGED in tool_results(session)[0]
        assert tools.check_problem(name, '{"item":"word"}')[1]
    finally:
        tools.remove_found([name])


def test_found_generations_and_nested_json_validation():
    names = [f"fixture_{i}" for i in range(12)]
    barrier = Barrier(len(names), timeout=10)
    schema = {"type": "object", "properties": {"values": {
        "type": "array", "items": {"type": "object", "required": ["kind"],
                                   "properties": {"kind": {"type": "integer", "enum": [1, 2]}}},
    }}}

    def publish(name):
        barrier.wait()
        tools.add_found([tools.found_tool(name, "test", schema, lambda args, context: None)])
        tools.entries()
        tools.available_tools()
        assert tools.entry_of(name)
        barrier.wait()
        assert set(names) <= tools.found_snapshot().keys()
        for value in ("true", '"1"', "null", "3", "1.5"):
            _, problem = tools.check_problem(name, '{"values":[{"kind":' + value + '}]}')
            assert "values[0].kind" in problem
        assert tools.check_problem(name, '{"values":[{"kind":1}]}')[1] is None
        barrier.wait()
        tools.remove_found([name])

    try:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            list(pool.map(publish, names))
        assert not set(names).intersection(tools.found_snapshot())
    finally:
        tools.remove_found(names)
