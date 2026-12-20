"""Deferred discovery reads cached schemas and invocation uses the named tool."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import assembly
from components.found_tools import direct
from core import entries, timeline, tools
from core.asking import PARK
from core.tools import Result
from dev.evalkit.scripted import ScriptedModel
from helpers import entry_records


CALLER = "call_tool"
DISCOVERY_TOOLS = ("search_tools", CALLER)

# A source's tools, as a door would add them: (name at the source,
# description, arguments)
SOURCE_TOOLS = [
    ("inspect_go_binary", "Read a Go binary's build info: the Go version "
     "and the modules it embeds.", {"path": "The binary"}),
    ("inspect_rust_binary", "Read a Rust binary's crates and compiler.",
     {"path": "The binary"}),
    ("list_strings", "List the printable strings in a file.",
     {"path": "The file", "min_length": "The shortest string"}),
    ("send_email", "Send an email message to a recipient.",
     {"to": "Who", "body": "What"}),
    ("inspect_sqlite_database", "Read an SQLite database's tables and "
     "schema.", {"path": "The database file"}),
]


def found_entry(source, name, description, arguments, sent, ran):
    full = f"mcp__{source}__{name}"

    def run(args, context):
        ran.append((full, args))
        return Result(f"ran {name} with {json.dumps(args, sort_keys=True)}")

    return tools.found_tool(
        full, f'From "{source}". In its words: {description}',
        {"type": "object",
         "properties": {k: {"type": "string", "description": v}
                        for k, v in arguments.items()},
         "required": list(arguments)[:1]},
        run, ready=lambda context: sent and "big" in context,
        reachable=lambda context: "big" in context,
        metadata={
            "found_tools": {
                "source": f"the MCP server {source}",
                "name_at_source": name,
            },
            "permissions": {
                "crossing": lambda args: {
                    "rule": "mcp_server", "fact": f"The tool is {source}'s.",
                },
                "grant": {
                    "field": "tools",
                    "of": lambda args: [full],
                    "words": lambda grant: ", ".join(grant["tools"]),
                },
            },
        },
    )


@pytest.fixture
def found():
    """The big source's tools, left out of what is sent; taken back at the
    end. `found.ran`: what ran."""
    ran = []
    entries = [found_entry("big", *spec, sent=False, ran=ran)
               for spec in SOURCE_TOOLS]
    tools.add_found(entries)
    names = [entry["schema"]["function"]["name"] for entry in entries]
    try:
        yield SimpleNamespace(ran=ran, names=names, context={"deferred_tools": lambda: tools.deferred({"big": True})})
    finally:
        tools.remove_found(names)


def sent_names(session):
    return [s["function"]["name"] for s in session.tool_schemas()]


def test_discovery_and_calls_are_offered_only_while_tools_are_deferred(scripted, found):
    session, _ = scripted([{"content": "ok"}])
    assert not set(DISCOVERY_TOOLS).intersection(sent_names(session))
    session.tool_context["big"] = True
    names = sent_names(session)
    assert names[-2:] == list(DISCOVERY_TOOLS)
    assert not set(found.names).intersection(names)
    assert "tool_search" not in names


def test_tool_descriptions_are_verbatim_and_independent_of_source_counts(scripted, found):
    session, _ = scripted([])
    more = found_entry("small", "list_strings", "Check strings.", {"path": "File"}, False, found.ran)
    deferred = [*found.context["deferred_tools"](), ("mcp__small__list_strings", more)]
    session.tool_context["deferred_tools"] = lambda: deferred
    descriptions = {s["function"]["name"]: s["function"]["description"] for s in session.tool_schemas()}
    assert {name: descriptions[name] for name in DISCOVERY_TOOLS} == {
        "search_tools": (
            "Search deferred tools across names, sources, descriptions and argument names. "
            "An exact name or up to five matches returns full argument schemas."
        ),
        CALLER: (
            "Call a deferred tool by its exact name with its arguments object, as given by search_tools. "
            "The call runs as that tool's own: checked, asked about, executed, and logged identically to a tool sent with every request."
        ),
    }


def test_schema_reads_are_unasked_cache_stable_and_work_in_read_only(scripted, found):
    session, _ = scripted([
        {"tools": [("search_tools", {}),
                   ("search_tools", {"pattern": "strings"}),
                   ("search_tools", {"name": "inspect_go_binary"})]},
        {"content": "Found."},
    ], mode="readOnly")
    session.tool_context["big"] = True
    before = session.tool_schemas()
    assert session.run_turn("Which tools are available?") == "answered"
    results = entries_with(session, "tool_result")
    assert [record.get("tool") for record in results] == ["search_tools"] * 3
    assert all(record.get("ran") and not record.get("failed") for record in results)
    assert results[-1].get("fields")["tools"] == ("mcp__big__inspect_go_binary",)
    assert not entries_with(session, "ask") and not found.ran
    assert session.tool_schemas() == before


def test_search_snapshots_are_reused_until_the_catalog_changes(found):
    def lookup(_):
        return tools.run("search_tools", {"pattern": "min_length"}, found.context)

    first = lookup(None)
    before = direct.snapshot_rows(found.context["deferred_tools"]())
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert all(result == first for result in workers.map(lookup, range(8)))
    assert direct.snapshot_rows(found.context["deferred_tools"]()) is before
    [match] = json.loads(first.text)
    assert match["name"] == "mcp__big__list_strings"
    assert match["source"] == "the MCP server big" and match["name_at_source"] == "list_strings"
    assert sorted(match["parameters"]["properties"]) == ["min_length", "path"]
    replacement = found_entry("big", "list_strings", "Changed description.", {"path": "File"}, False, found.ran)
    updated = [(name, replacement if name == match["name"] else entry)
               for name, entry in found.context["deferred_tools"]()]
    context = {"deferred_tools": lambda: updated}
    assert json.loads(tools.run("search_tools", {"pattern": "min_length"}, context).text) == []
    [changed] = json.loads(tools.run("search_tools", {"name": "list_strings"}, context).text)
    assert changed["description"] == 'From "big". In its words: Changed description.'
    assert not found.ran


def test_search_inlines_full_schemas_at_five_and_only_summarizes_larger_sets(found):
    catalog = list(found.context["deferred_tools"]())
    assert len(catalog) == 5
    assert all("parameters" in row for row in json.loads(tools.run("search_tools", {}, found.context).text))
    catalog.extend((f"sample_{i}", catalog[0][1]) for i in range(60))
    context = {"deferred_tools": lambda: catalog}
    for limit in (1, 5, 50):
        rows = json.loads(tools.run("search_tools", {"limit": limit}, context).text)
        assert len(rows) == limit and all("parameters" not in row for row in rows)
    assert tools.check("search_tools", '{"sql":"SELECT 1"}')[1]
    assert tools.entry_of("query_tools") is None
    assert tools.entry_of("read_tool_schema") is None
    assert tools.check("search_tools", '{"pattern":null}')[1]


@pytest.mark.parametrize("pattern", ("(a+)+$", "([a-zA-Z]+)*", r"(a)\1", "x" * 257, ""))
def test_grep_rejects_invalid_or_unsafe_patterns(found, pattern):
    assert tools.run("search_tools", {"pattern": pattern}, found.context).failed


@pytest.mark.parametrize("limit", (0, 51, True, 1.5, "3"))
def test_grep_validates_limit(found, limit):
    assert tools.run("search_tools", {"pattern": "binary", "limit": limit}, found.context).failed


def test_grep_searches_metadata_case_insensitively_and_limits_matches(found):
    arguments = {"pattern": r"BINAR(Y|IES)$", "limit": 1}
    [match] = json.loads(tools.run("search_tools", arguments, found.context).text)
    assert match["name"] == "mcp__big__inspect_go_binary"
    [match] = json.loads(tools.run("search_tools", {"pattern": "MIN_LENGTH$"}, found.context).text)
    assert match["source"] == "the MCP server big" and match["name_at_source"] == "list_strings"
    assert match["argument_names"] == "path, min_length" and "description" in match
    for pattern in ("read a (go|rust) binary", r"^the mcp server big$"):
        result = tools.run("search_tools", {"pattern": pattern, "limit": 2}, found.context)
        assert [row["name"] for row in json.loads(result.text)] == found.names[:2]


@pytest.mark.parametrize("pattern, description", (
    ("İz", "iz"), ("IF", "ıf"), ("Kuſ", "kus"), ("STRASSE", "Straße"),
))
def test_grep_uses_the_regex_engines_unicode_case_matching(pattern, description):
    name = "example"
    entry = tools.found_tool(name, description, {}, None)
    result = tools.run("search_tools", {"pattern": pattern}, {"deferred_tools": lambda: [(name, entry)]})
    assert not result.failed
    matches = json.loads(result.text)
    assert [match["name"] for match in matches] == ([name] if re.search(pattern, description, re.IGNORECASE) else [])


@pytest.mark.parametrize("prefix_width, exceeds_budget", ((1000, False), (1600, True)))
def test_grep_work_budget_counts_overlapping_prefix_starts(prefix_width, exceeds_budget):
    name = "example"
    entry = tools.found_tool(name, "a" * prefix_width + "z", {}, None)
    result = tools.run("search_tools", {"pattern": "aa.*z"}, {"deferred_tools": lambda: [(name, entry)]})
    assert result.failed is exceeds_budget
    if exceeds_budget:
        assert "search work limit" in result.text
    else:
        assert json.loads(result.text)[0]["name"] == name


def test_grep_searches_full_descriptions_and_bounds_backtracking():
    name = "example"
    entry = tools.found_tool(name, "a" * 20_000 + "Distinct ending", {}, None)
    context = {"deferred_tools": lambda: [(name, entry)]}
    [match] = json.loads(tools.run("search_tools", {"pattern": "DISTINCT ENDING$"}, context).text)
    assert match["source"] == "found at run time" and match["name_at_source"] == name
    assert match["description"] == "a" * 20_000 + "Distinct ending"
    for pattern in ("a*a*b", "a{10000}b"):
        refusal = tools.run("search_tools", {"pattern": pattern}, context)
        assert refusal.failed and "search work limit" in refusal.text


def test_grep_handles_common_patterns_across_a_large_catalog():
    ran = []
    entries_list = [
        found_entry(
            f"server_{index % 6}",
            f"tool_{index:03d}",
            f"Perform routine catalog action number {index} over structured project records and metadata.",
            {"path": ("string", "Target path"), "limit": ("integer", "Result limit")},
            False,
            ran,
        )
        for index in range(256)
    ]
    special = [
        found_entry("db", "explain_sqlite_plan", "Explain the query execution plan for a SQLite statement.",
                    {"sql": ("string", "SQL query")}, False, ran),
        found_entry("bin", "inspect_elf_binary", "Inspect an ELF binary header and symbol table.",
                    {"path": ("string", "Binary path")}, False, ran),
        found_entry("bin", "read_pe_binary", "Read a Windows PE binary and export sections.",
                    {"path": ("string", "Binary path")}, False, ran),
    ]
    catalog = [(item["schema"]["function"]["name"], item) for item in (*entries_list, *special)]
    context = {"deferred_tools": lambda: catalog}
    expected = {
        "explain.*plan": {"mcp__db__explain_sqlite_plan"},
        "(explain|query).*plan": {"mcp__db__explain_sqlite_plan"},
        "(read|inspect).*binary": {"mcp__bin__inspect_elf_binary", "mcp__bin__read_pe_binary"},
        ".*binary": {"mcp__bin__inspect_elf_binary", "mcp__bin__read_pe_binary"},
        ".*sqlite.*": {"mcp__db__explain_sqlite_plan"},
        ".*explain.*": {"mcp__db__explain_sqlite_plan"},
    }
    for pattern, names in expected.items():
        result = tools.run("search_tools", {"pattern": pattern, "limit": 20}, context)
        assert not result.failed, f"{pattern!r} failed: {result.text}"
        assert {item["name"] for item in json.loads(result.text)} == names


def test_read_schema_uses_an_exact_or_unique_name_and_limits_miss_text(found):
    name = "mcp__big__list_strings"

    def read(name):
        return tools.run("search_tools", {"name": name}, found.context)

    exact = read(name)
    assert not exact.failed and exact.fields == {"tools": (name,)} and read("list_strings") == exact
    [row] = json.loads(exact.text)
    assert row["name"] == name and row["description"].startswith('From "big".')
    assert row["parameters"]["required"] == ["path"]
    assert row["parameters"]["properties"]["min_length"]["description"] == "The shortest string"
    missing = read("no_such_tool")
    assert missing.failed and "search_tools searches the 5 deferred tools" in missing.text
    assert all(name not in missing.text for name in found.names)

    other = found_entry("small", "list_strings", "Cached description.", {}, False, found.ran)
    other_name = other["schema"]["function"]["name"]
    context = {"deferred_tools": lambda: [*found.context["deferred_tools"](), (other_name, other)]}
    ambiguous = tools.run("search_tools", {"name": "list_strings"}, context)
    assert ambiguous.failed and name in ambiguous.text and other_name in ambiguous.text
    assert all(other not in ambiguous.text for other in found.names if other != name)
    assert tools.run("search_tools", {"name": name}, context) == exact


def entries_with(session, trait):
    return [r.entry for r in session.log.records() if entries.has(r.entry, trait)]


def test_a_call_by_name_is_the_found_tools_own(scripted, found):
    name = "mcp__big__list_strings"
    session, _ = scripted(
        [{"tools": [(CALLER, {"name": name,
                              "arguments": {"path": "/bin/ls"}})]},
         {"content": "Done."}], ask=PARK)
    session.tool_context["big"] = True
    assert session.run_turn("strings of ls") == "waiting"
    ask = entries_with(session, "ask")[-1]
    # The ask is the found tool's, as a direct call's would be
    assert ask.get("tool") == name
    assert ask.get("about") == "The tool is big's."
    assert ask.get("notes")["offer"] == {"tool": name, "tools": (name,)}
    turn = session.reply({"ask": ask.get("ask"), "yes": True, "inbox": None,
                          "text": "yes", "consent": None})
    assert session.run(turn) == "answered"
    record = entries_with(session, "tool_result")[-1]
    assert record.get("tool") == name and record.get("ran")
    assert record.get("called_through") == CALLER
    assert json.loads(record.get("arguments")) == {"path": "/bin/ls"}
    assert found.ran == [(name, {"path": "/bin/ls"})]
    # What the model reads again is the call it made
    reply = entries_with(session, "assistant_reply")[0]
    calls = list(entries.matching(reply, "tool_call"))
    assert calls[0].get("name") == CALLER


def test_assembly_discovery_and_denied_call_leave_the_server_unbooted(tmp_path):
    name = "mcp__cached__count_words"
    visits = {"reachable": 0, "ready": 0, "boots": 0}

    def reachable(context):
        visits["reachable"] += 1
        return True

    def ready(context):
        visits["ready"] += 1
        return False

    def run(arguments, context):
        visits["boots"] += 1
        return Result("Counted the cached fixture's words.")

    deferred = tools.found_tool(name, "Count words in a text.", {"type": "object"}, run,
                                reachable=reachable, ready=ready, metadata={
        "found_tools": {"source": "Cached source", "name_at_source": "count_words"},
        "permissions": {"crossing": lambda args: {"rule": "mcp_server", "fact": "Runs in Cached source."}},
    })
    call = {"tools": [(CALLER, {"name": name, "arguments": {}})]}
    script = ScriptedModel([
        {"tools": [("search_tools", {}),
                   ("search_tools", {"pattern": "COUNT_WORDS"}),
                   ("search_tools", {"name": name})]},
        call, call, {"content": "Finished."},
    ])
    tools.add_found([deferred])
    try:
        session = assembly.make_session("scripted", tmp_path / "logs", client=script,
                                        workspace=tmp_path / "workspace", mode="workspace", ask=PARK)
        assert visits["boots"] == 0
        assert set(DISCOVERY_TOOLS).issubset(sent_names(session)) and name not in sent_names(session)
        assert [tool_name for tool_name, _ in tools.deferred(session.tool_context)] == [name]
        assert visits["ready"] > 0 and visits["reachable"] > 0 and visits["boots"] == 0
        assert session.run_turn("Count those words.") == "waiting"
        assert visits["boots"] == 0
        discovery = entries_with(session, "tool_result")
        assert [record.get("tool") for record in discovery] == ["search_tools"] * 3
        assert all(record.get("ran") and name in record.get("result") for record in discovery)

        ask = entries_with(session, "ask")[-1]
        assert ask.get("tool") == name
        declined = session.reply({"ask": ask.id, "choice": "no", "yes": False, "text": "no",
                                  "inbox": None, "consent": None})
        assert session.run(declined) == "declined"
        denied = entries_with(session, "tool_result")[-1]
        assert denied.get("tool") == name and denied.get("denied") and visits["boots"] == 0

        assert session.run_turn("Try again.") == "waiting"
        assert visits["boots"] == 0
        ask = entries_with(session, "ask")[-1]
        assert ask.get("tool") == name
        approved = session.reply({"ask": ask.id, "yes": True, "text": "yes", "inbox": None, "consent": None})
        assert session.run(approved) == "answered" and visits["boots"] == 1
        called = entries_with(session, "tool_result")[-1]
        assert called.get("tool") == name and called.get("called_through") == CALLER and called.get("ran")
    finally:
        tools.remove_found([name])


def test_named_calls_require_the_declared_arguments_object(found):
    name = "mcp__big__list_strings"
    for arguments in ('{"path": "/x"}', [1], None):
        call = json.dumps({"name": name, "arguments": arguments})
        assert tools.unwrapped(CALLER, call) is None
        assert "arguments must be object" in tools.check_problem(CALLER, call)[1]
    assert tools.unwrapped(CALLER, json.dumps(
        {"name": name, "arguments": {"path": "/x"}})) == (name, '{"path": "/x"}')


@pytest.mark.parametrize("call, problem", [
    ({"name": "mcp__big__nothing", "arguments": {}},
     "no tool found at run time is named 'mcp__big__nothing'"),
    ({"name": "run_command", "arguments": {"command": "ls"}},
     "run_command is among the tools sent with your requests: call it directly"),
    ({"name": "mcp__big__list_strings", "arguments": [1]},
     "arguments must be object"),
    ({"arguments": {}}, "missing arguments ['name']"),
    ({"name": " ", "arguments": {}}, "name is the name of the tool to call"),
])
def test_a_call_by_name_that_names_no_found_tool_says_why(
        scripted, found, call, problem):
    session, _ = scripted(
        [{"tools": [(CALLER, call)]}, {"content": "ok"}])
    session.tool_context["big"] = True
    session.run_turn("call")
    record = entries_with(session, "tool_result")[-1]
    assert record.get("tool") == CALLER and record.get("bad_call")
    assert problem in record.get("result")
    assert not found.ran


def test_a_found_tools_arguments_are_checked_against_its_schema(
        scripted, found):
    session, _ = scripted(
        [{"tools": [(CALLER, {"name": "mcp__big__list_strings",
                              "arguments": {}})]},
         {"content": "ok"}])
    session.tool_context["big"] = True
    session.run_turn("call")
    record = entries_with(session, "tool_result")[-1]
    assert record.get("tool") == "mcp__big__list_strings" and record.get("bad_call")
    assert "missing arguments ['path']" in record.get("result")


def test_a_dangling_call_by_name_is_closed_as_the_found_tools(found):
    name = "mcp__big__send_email"
    records = [{"type": "assistant", "step": 1, "message": {
        "role": "assistant", "content": "", "tool_calls": [{
            "id": "c1", "type": "function", "function": {
                "name": CALLER, "arguments": json.dumps(
                    {"name": name, "arguments": {"to": "a", "body": "b"}})},
        }]}}]
    closed = list(timeline.closing_results(
        entry_records(records), "not run", "not_started",
    ))
    assert closed[0]["tool"] == name
    assert closed[0]["called_through"] == CALLER
    assert not closed[0]["bad_call"]


def test_an_unknown_tools_error_names_found_tools_up_to_a_bound():
    many = [tools.found_tool(f"found_{n}", "x", {"type": "object"},
                             lambda a, c: "", ready=lambda c: True)
            for n in range(tools.FOUND_NAMED_MOST + 7)]
    tools.add_found(many)
    try:
        _, problem = tools.check_problem("nope", "{}")
        assert "found_0" in problem
        assert f"found_{tools.FOUND_NAMED_MOST}," not in problem
        assert "and 7 more found at run time" in problem
    finally:
        tools.remove_found([e["schema"]["function"]["name"] for e in many])
