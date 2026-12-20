"""Render ZERO’s logo and the TUI screenshots.

    python dev/readme_media.py           # both, into docs/media/
    python dev/readme_media.py --logo    # the logo alone

The standalone wordmark uses the Workbench grid, comet and motion settings.
Textual draws both terminal views from a synthetic session. Capture the
Desktop and browser windows separately with their native renderers.
"""

import argparse
import asyncio
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
MEDIA = HERE / "docs" / "media"
THEMES = ("light", "dark")


def logo(theme, root=HERE):
    with patch.object(sys, "path", [str(HERE), *sys.path]):
        from dev.web_media import draw
    css = (root / "apps/web_ui/comet.css").read_text(encoding="utf-8")
    return draw(dark=theme == "dark", stylesheet=css)


def write_logo():
    MEDIA.mkdir(parents=True, exist_ok=True)
    for theme in THEMES:
        (MEDIA / f"zero-logo-{theme}.svg").write_text(logo(theme), encoding="utf-8")


# A follow-up to the Workbench example, with a synthetic workspace.
WORKSPACE = "/demo/harbor"


def session_log():
    call = {"id": "c1", "function": {"name": "run_command", "arguments": json.dumps(
        {"command": "python3 -B checks.py"})}}
    header = "Exit code: 0\nWall time: 0.1 s\nOutput:\n"
    return [
        {"seq": 1, "type": "session"},
        {"seq": 2, "type": "user", "source": "cli",
         "interaction": {"sender": "cli", "action": "send", "target": {"session": "a"}},
         "text": "Run the timetable checks once more before I stage the fix."},
        {"seq": 3, "type": "assistant", "message": {"tool_calls": [call]}},
        {"seq": 4, "type": "tool", "call": "c1",
         "ran": True, "fields": {"exit_code": 0, "wall_seconds": 0.1},
         "result": header + "3 checks passed", "output_at": len(header)},
        {"seq": 5, "type": "assistant", "message": {"content": (
            "**All three checks passed.** The ferry board now wraps at midnight.\n\n"
            "- **23:55 → 00:10** crosses midnight. The wait is 15 minutes.\n"
            "- **00:10 → 00:10** catches the ferry at departure. The wait is zero.\n"
            "- **08:20 → 08:45** still gives a 25-minute wait.\n\n"
            "The change in `schedule.py` is still unstaged."
        )}},
        {"seq": 6, "type": "turn_end", "outcome": "answered", "seconds": 2},
    ]


# The block elements Textual draws as text: (left, right, top, bottom) as
# shares of a cell. Shown as an image, the SVG lacks Textual's font, and a
# stand-in font's block falls short of the cell, so the colour behind it shows
# through beside it
BLOCKS = {
    "█": (0, 1, 0, 1), "▊": (0, 0.75, 0, 1), "▌": (0, 0.5, 0, 1),
    "▎": (0, 0.25, 0, 1), "▏": (0, 0.125, 0, 1), "▐": (0.5, 1, 0, 1),
    "▕": (0.875, 1, 0, 1), "▀": (0, 1, 0, 0.5), "▄": (0, 1, 0.5, 1),
    "▔": (0, 1, 0, 0.125), "▁": (0, 1, 0.875, 1),
}
# Textual's cell, and where a row's text sits below the row's top
CELL_WIDTH, CELL_HEIGHT, BASELINE = 12.2, 24.65, 18.5
TEXT = re.compile(
    r'<text class="([^"]*)" x="([\d.]+)" y="([\d.]+)"[^>]*>([^<]*)</text>')


def crisp_blocks(svg):
    """The screenshot with its block elements drawn as rectangles."""
    fills = dict(re.findall(r"\.(terminal-[\w-]+) \{ fill: (#[0-9a-fA-F]+)", svg))

    def redraw(match):
        name, x, y, text = match.groups()
        chars = html.unescape(text)
        if not chars or any(c not in BLOCKS for c in chars):
            return match.group(0)
        left, top = float(x), float(y) - BASELINE
        rects = ""
        for i, char in enumerate(chars):
            x0, x1, y0, y1 = BLOCKS[char]
            rects += (
                f'<rect fill="{fills[name]}" x="{left + (i + x0) * CELL_WIDTH:.2f}" '
                f'y="{top + y0 * CELL_HEIGHT:.2f}" '
                f'width="{(x1 - x0) * CELL_WIDTH:.2f}" '
                f'height="{(y1 - y0) * CELL_HEIGHT:.2f}" '
                'shape-rendering="crispEdges"/>'
            )
        return rects

    return TEXT.sub(redraw, svg)


def write_screens(folder=MEDIA):
    """The TUI on the TUI tests' fake server, saved by Textual as SVG."""
    tests = HERE / "dev" / "tests"
    # As the tests' conftest does: each test folder importable by name
    imports = [str(HERE), str(tests)] + [
        str(p) for p in tests.iterdir()
        if p.is_dir() and p.name != "__pycache__"
    ]
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(os.environ, ZERO_HOME=home),
        patch.object(sys, "path", imports + sys.path),
    ):
        import test_tui as t
        from apps.tui import app as tui

        async def shoot(theme):
            server = t.FakeZeroServer([
                t.row("a", "The midnight ferry", workspace=WORKSPACE, updated_at=9,
                      pinned=True, model="ollama/swift"),
                t.row("b", "Route colors", workspace=WORKSPACE, updated_at=5),
                t.row("c", "Timetable import", workspace=WORKSPACE, updated_at=3),
            ], {"a": session_log()})
            screen = tui.ZeroApp(server, WORKSPACE, session="a")
            async with screen.run_test(size=(120, 24)) as pilot:
                await t.until(pilot, lambda: screen.lists.sessions)
                screen.theme = f"zero-{theme}"
                await pilot.pause(0.6)
                svg = screen.export_screenshot(title="ZERO")
                # Keep the render self-contained when viewed offline.
                svg = re.sub(r"\s*@font-face\s*\{[^}]+\}", "", svg)
                svg = "\n".join(line.rstrip() for line in svg.splitlines()) + "\n"
                path = folder / f"zero-tui-{theme}.svg"
                path.write_text(crisp_blocks(svg), encoding="utf-8")
                await pilot.press("ctrl+d")

        with patch.object(tui, "desktop_theme", return_value="zero-dark"):
            for theme in THEMES:
                asyncio.run(shoot(theme))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logo", action="store_true", help="the logo alone")
    args = parser.parse_args(argv)
    write_logo()
    if not args.logo:
        write_screens()
    print(f"written to {MEDIA}")


if __name__ == "__main__":
    main()
