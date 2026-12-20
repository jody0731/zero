"""Check public pages against the loaded source tree, including a clean export."""

import re
import shlex
import struct
import tomllib
from xml.etree import ElementTree

import pytest

from apps.cli.main import parser_for
from components.model.apis import UTILITY_CAPABILITIES
from components.model.providers import local
from dev import readme_media
from protocol.version import PROTOCOL, ROOT, engine_files, release, ships


def test_every_picture_the_readme_shows_is_there():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    shown = set(re.findall(r'(?:src|srcset)="(docs/media/[^"]+)"', readme))
    assert {"docs/media/zero-desktop-dark.png", "docs/media/zero-web-light.png",
            "docs/media/zero-tui-light.svg", "docs/media/zero-tui-dark.svg",
            "docs/media/zero-logo-dark.svg", "docs/media/zero-logo-light.svg"} <= shown
    hero = readme.split("</picture>", 1)[0]
    assert 'srcset="docs/media/zero-logo-dark.svg"' in hero
    assert 'src="docs/media/zero-logo-light.svg" width="210" height="77"' in hero
    assert readme.count("<picture>") == 3
    assert readme.index("## Quickstart") < readme.index("docs/media/zero-desktop-dark.png")
    assert not any(path.parts[:2] == ("docs", "media") for path in engine_files())
    assert [path for path in sorted(shown) if not (ROOT / path).is_file()] == []


def test_readme_principles_match_the_architecture_guide():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guide = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", readme, re.MULTILINE) == [
        "Overview", "Design principles", "Installation", "Quickstart", "Documentation",
    ]
    assert '<a href="#design-principles">Design principles</a>' in readme
    summary = readme.split("## Design principles\n")[1].split("\n## ")[0]
    principles = guide.split("## Design principles\n")[1].split("\n## ")[0]
    headings = re.findall(r"^### (.+)$", principles, re.MULTILINE)
    assert len(headings) == len(set(headings)) == 4
    assert re.findall(r"^- \*\*(.+?)\.\*\* \S", summary, re.MULTILINE) == headings
    assert "](docs/architecture.md#design-principles)" in summary


@pytest.mark.parametrize(("page", "view"), (
    ("docs/users-guide.md", "status"),
    ("docs/users-guide.md", "connections"),
    ("docs/connections.md", "connections"),
    ("docs/system-prompts.md", "system-prompts"),
    ("docs/orchestration.md", "agents"),
))
def test_connection_guides_show_both_color_schemes(page, view):
    text = (ROOT / page).read_text(encoding="utf-8")
    pictures = re.findall(r"<picture>(.*?)</picture>", text, flags=re.DOTALL)
    base = f"media/zero-{view}"
    block, = [picture for picture in pictures if base in picture]
    assert f'<source media="(prefers-color-scheme: dark)" srcset="{base}-dark.png"' in block
    assert re.search(rf'<img src="{re.escape(base)}-light.png" alt="[^"]+"', block)
    captures = set()
    for theme in ("light", "dark"):
        path = (ROOT / page).parent / f"{base}-{theme}.png"
        assert path.is_file() and ships(path.relative_to(ROOT))
        captures.add(path.read_bytes())
    assert len(captures) == 2


def test_workbench_captures_are_high_resolution_and_free_of_metadata():
    sizes = set()
    for path in (ROOT / "docs/media").glob("*.png"):
        data = path.read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        offset = 8
        chunks = []
        while offset < len(data):
            length, kind = struct.unpack_from(">I4s", data, offset)
            chunks.append(kind)
            offset += length + 12
        assert offset == len(data)
        assert chunks[0] == b"IHDR" and chunks[-1] == b"IEND"
        assert set(chunks[1:-1]) == {b"IDAT"}, path.name
        width, height = struct.unpack_from(">II", data, 16)
        assert width >= 2000 and height >= 1200
        sizes.add((width, height))
    assert len(sizes) == 1


def test_the_logo_is_the_one_the_script_draws():
    for theme in readme_media.THEMES:
        saved = (ROOT / "docs" / "media" / f"zero-logo-{theme}.svg").read_text(encoding="utf-8")
        assert saved == readme_media.logo(theme, ROOT)


def test_the_screenshots_draw_their_block_elements_as_rectangles():
    # As text, a stand-in font leaves gaps the cell's colour shows through
    for theme in readme_media.THEMES:
        svg = (ROOT / "docs" / "media" / f"zero-tui-{theme}.svg").read_text(encoding="utf-8")
        rendered = "".join(ElementTree.fromstring(svg).itertext()).replace("\xa0", " ")
        assert "Unknown sender" not in rendered and "✓" in rendered
        assert "@font-face" not in svg and "url(http" not in svg
        texts = re.findall(r"<text[^>]*>([^<]*)</text>", svg)
        assert not [t for t in texts if set(t) & set(readme_media.BLOCKS)]


def test_a_block_element_becomes_its_share_of_the_cell():
    svg = ('.terminal-1-r1 { fill: #2dd4d4 }<text class="terminal-1-r1" '
           'x="12.2" y="20" textLength="12.2">▊</text>')
    drawn = readme_media.crisp_blocks(svg)
    assert "<text" not in drawn
    assert ('<rect fill="#2dd4d4" x="12.20" y="1.50" width="9.15" '
            'height="24.65"') in drawn


@pytest.mark.parametrize(("theme", "head", "ink"), (
    ("dark", "#ff6157", "#eeeae5"), ("light", "#c92e26", "#202020"),
))
def test_the_wordmark_lights_the_name_and_moves_only_the_o(theme, head, ink):
    from dev.web_media import LOOP, PREFIX_LETTERS

    art = ElementTree.fromstring(readme_media.logo(theme, ROOT))
    dots = art.findall("{*}circle")
    assert sum(dot.get("fill") == ink for dot in dots) == sum(
        row.count("1") for letter in PREFIX_LETTERS for row in letter
    )
    ring, = art.findall("{*}g")
    assert ring.get("class") == "dot-ring"
    assert len(ring) == len(LOOP) == len({dot.get("fill") for dot in ring}) == 16
    assert ring[0].get("fill") == head
    assert len({(dot.get("cx"), dot.get("cy")) for dot in [*dots, *ring]}) == 23 * 7
    style = art.find("{*}style").text
    assert "dot-chase" in style and "data-logo-motion" not in art.attrib
    assert ':not([data-logo-motion="on"]) .dot-ring circle { animation: none; }' in (
        style.split("prefers-reduced-motion: reduce")[1])


SHIPPING_DOCS = (
    "README.md", "CHANGELOG.md", "docs/users-guide.md", "docs/connections.md",
    "docs/system-prompts.md", "docs/orchestration.md", "docs/architecture.md",
)
RETIRED = re.compile(
    r"""\b(?:network\s*=\s*['"]?web|12\s+pairings|before\s+0\.7\.5\.3|protocol\s+(?:6|8|10)"""
    r"""|remove\s+zero\s+mcp\s+serve|run_session|wait_sessions|start_rounds|end_round|ZeroTools)\b"""
    r"""|\b(?:workscheme|workschemes|run_workscheme|armory)\b"""
    r"""|/mcp\s+v2\b|\b(?:v?0\.7\.\d+|node-pty|setup\.js)\b""",
    re.IGNORECASE,
)


def test_readme_points_to_the_connection_matrix():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "no GPU" in readme
    assert "[Connections](docs/connections.md)" in readme.split("## Documentation\n")[1]
    assert "| Connection | Reasoning |" not in readme


@pytest.mark.parametrize("page", ("docs/users-guide.md", "docs/connections.md"))
def test_wiring_matrix_tracks_direct_utility_adapters(page):
    text = (ROOT / page).read_text(encoding="utf-8")
    assert "No GPU required" in text
    assert "Settings → Status" in text and "`zero status`" in text
    header = "| Connection | Reasoning | Web search | STT | TTS | Image | Video |"
    assert text.count(header) == 1
    rows = text.partition(header)[2].partition("\n\n")[0].splitlines()[2:]
    cells = [[field.strip() for field in row.strip("|").split("|")] for row in rows]
    matrix = {name: values for name, *values in cells}
    catalog = tomllib.loads((ROOT / "components/model/catalog.toml").read_text(encoding="utf-8"))
    fields = [UTILITY_CAPABILITIES[key] for key in ("search", "stt", "tts", "image", "video")]
    methods = local.utilities(dict.fromkeys(local.ENDPOINTS, "example"))
    advertised = ["Yes"] + ["Listed" if field in methods else "—" for field, *_ in fields]

    # Consume a distinct row for every real connection, including each local server.
    assert len(rows) == len(matrix) == len(catalog) + 2 == 15
    assert matrix.pop("Remote · SSH or LAN / Tailscale") == advertised
    assert matrix.pop("Custom OpenAI-compatible endpoint") == ["Yes"] + ["—"] * len(fields)
    for entry in catalog.values():
        title = entry["title"].partition(" (")[0]
        if entry.get("local_discovery"):
            assert matrix.pop("Local · " + title) == advertised
            continue
        if entry.get("auth") == "openai_siwc":
            title = "ChatGPT Sign-In (SIWC)"
        row, = (name for name in matrix if name.partition(" / ")[0].removesuffix(" API") == title)
        assert matrix.pop(row) == ["Yes"] + [
            "Yes" if entry.get(field) in adapters else "—"
            for field, _, adapters, _ in fields
        ]
    assert not matrix
    assert catalog["kimi"]["search_api"] == "moonshot_search"
    assert [api.NAME for *_, keyless in fields for api in keyless] == ["tavily", "local_whisper"]
    assert "Tavily" in text and "LocalWhisper" in text


def test_every_feature_guide_is_checked_and_ships_outside_the_engine():
    guides = {str(path.relative_to(ROOT).as_posix()) for path in (ROOT / "docs").glob("*.md")}
    assert guides == set(SHIPPING_DOCS) - {"README.md", "CHANGELOG.md"}
    assert guides.isdisjoint(path.as_posix() for path in engine_files())


def retired_terms(text):
    return RETIRED.findall(text.replace("`", ""))


@pytest.mark.parametrize("old", (
    'network="web"', "`network = 'web'`", "12 pairings", "before 0.7.5.3",
    "Protocol 6", "PROTOCOL `8`", "Protocol 10", "remove `zero mcp serve`",
    "v0.7.10.6", "0.7.1", "node-pty", "setup.js",
    "workscheme", "workschemes", "run_workscheme", "armory",
    "run_session()", "wait_sessions", "start_rounds", "end_round", "ZeroTools", "/mcp v2",
))
def test_retired_language_is_detected(old):
    assert retired_terms(old)


@pytest.mark.parametrize("name", SHIPPING_DOCS)
def test_shipping_guide_links_and_terms(name):
    page = ROOT / name
    text = page.read_text(encoding="utf-8")
    assert ships(name)
    assert not retired_terms(text)
    if name == "README.md":
        assert f"v{release()}" in text
        assert "](docs/users-guide.md)" in text
    elif name == "docs/users-guide.md":
        assert f"[Protocol {PROTOCOL}](../protocol/schema.json)" in text
    elif name == "CHANGELOG.md":
        assert re.findall(r"^## (\S+)", text, re.MULTILINE)[0] == release()
    for href in re.findall(r'\]\(([^)]+)\)|(?:src|srcset|href)="([^"]+)"', text):
        link = href[0] or href[1]
        if link.startswith("https://"):
            continue
        relative, _, anchor = link.partition("#")
        target = (page.parent / relative).resolve() if relative else page
        assert target.is_file() and ships(target.relative_to(ROOT)), link
        if anchor:
            headings = re.findall(r"^#+ (.*)$", target.read_text(encoding="utf-8"), flags=re.MULTILINE)
            assert anchor in {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}


@pytest.mark.parametrize("name", SHIPPING_DOCS)
def test_examples_use_current_commands(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    for language, body in re.findall(r"```(sh|python)\n(.*?)```", text, re.DOTALL):
        if language == "python":
            compile(body, name, "exec")
        else:
            for line in body.replace("\\\n", " ").splitlines():
                if line.startswith("zero "):
                    parser_for(shlex.split(line.split("<<")[0])[1:])
