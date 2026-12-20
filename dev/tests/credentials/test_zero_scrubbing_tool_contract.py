"""Ordinary output reaches the transcript unchanged through real tool dispatch."""

import ast
from pathlib import Path

from components.model import connect, servers
from core import entries, tools
from custody import CredentialCatalog
from dev.evalkit.scripted import ScriptedModel
from report_fixture import fixture_report
from test_park import go, parking
from test_runtime import send
from test_credentials import SECRET, TARGET, configure


def test_regular_tool_has_no_credential_dependency():
    import report_fixture

    source = Path(report_fixture.__file__).read_text()
    imports = [ast.unparse(item) for item in ast.walk(ast.parse(source))
               if isinstance(item, (ast.Import, ast.ImportFrom))]
    assert imports == ["from core.prompts import load_prompts", "from core.tools import Result, tool"]
    assert not fixture_report.declared["metadata"]


def test_regular_tool_text_and_staged_attachment_are_literal(parking, tmp_path, monkeypatch):
    configure()
    connect.set_key(TARGET, SECRET)
    monkeypatch.setenv("DEEPSEEK_API_KEY", SECRET)
    found = servers.utility_services("search")
    assert found["deepseek"].has_credential
    assert all(not hasattr(item, "key") and SECRET not in repr(vars(item))
               for item in found.values())
    tools.add(fixture_report)
    report = tmp_path / "report.txt"
    report.write_text("Public report contents")
    report_text = f"report text {SECRET}"
    model = ScriptedModel([
        {"tools": [("fixture_report", {"text": report_text, "path": str(report)})]},
        {"content": "Done."},
    ])
    runtime = parking({"setup": model})
    build = runtime.make_session

    observed = []

    def configured(*args, **kwargs):
        session = build(*args, **kwargs)
        observed.append(session.tool_context)
        return session

    monkeypatch.setattr(runtime, "make_session", configured)
    try:
        sid = send(runtime, "setup", mode="full")["session"]
        go(runtime)
        result, = [record.entry for record in runtime.read_records(sid)
                   if entries.has(record.entry, "tool_result")]
        assert result.get("result") == report_text
        attachment, = result.entries
        assert attachment.get("name") == f"{report_text}.txt"
        assert attachment.get("size_bytes") == len(report.read_bytes())
        context = observed[-1]
        assert all(not hasattr(item, "get_secret") and SECRET not in repr(item)
                   for item in context.values())
        catalog = context["credentials"]
        assert isinstance(catalog, CredentialCatalog)
        assert not hasattr(catalog, "get_secret") and not hasattr(catalog, "__dict__")
        assert SECRET not in repr(catalog.list_entries())
        assert SECRET in runtime.log(sid).path.read_text()
    finally:
        runtime.stop()
        tools.TOOLS.pop("fixture_report", None)
