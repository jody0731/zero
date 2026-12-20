"""Discovery either completes or reports why the inventory is incomplete."""

import asyncio
from types import SimpleNamespace

import pytest

from apps.cli.commands import mcp_server_text
from components.mcp_servers.connections import inventory, IncompleteInventory


@pytest.mark.parametrize("kind", ["resources", "resource_templates", "prompts", "tools"])
def test_inventory_limits_and_cursor_cycles(kind):
    def pages(end):
        async def fetch(cursor):
            number = int(cursor or "0") + 1
            next_cursor = str(number) if number < end else "1" if end == 3 else None
            return SimpleNamespace(next_cursor=next_cursor, **{kind: [number]})

        return asyncio.run(inventory(fetch, kind, 1))

    assert pages(100) == list(range(1, 101))
    with pytest.raises(IncompleteInventory, match="100 pages"):
        pages(101)
    with pytest.raises(IncompleteInventory, match="repeated cursor"):
        pages(3)


def test_mcp_preview_counts_omitted_characters_in_both_directions():
    server = dict(name="tools", state="ready", tools=2, stderr="first" + "x" * 500,
                  tool_list=[dict(name="one", description="a" * 101),
                             dict(name="two", description="line\nsecond")])
    text = mcp_server_text(server)
    assert "[1 more character]" in text and "line… [7 more characters]" in text
    assert "[5 earlier characters] …" + "x" * 500 in text
    assert "zero mcp get NAME --json" in text
    assert server["stderr"].startswith("first")
