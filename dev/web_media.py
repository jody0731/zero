"""Generate ZERO's browser and README wordmark and standalone O."""

from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "apps" / "web_ui"
PREFIX_LETTERS = (
    ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    ("01111", "10000", "10000", "11110", "10000", "10000", "01111"),
    ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
)
# Clockwise from the top centre of the original five-by-seven O.
LOOP = ((2, 0), (3, 0), (4, 1), (4, 2), (4, 3), (4, 4), (4, 5), (3, 6),
        (2, 6), (1, 6), (0, 5), (0, 4), (0, 3), (0, 2), (0, 1), (1, 0))


def trail_colours(red, unlit):
    """From the original red through fourteen shades to one unlit dot."""
    head = bytes.fromhex(red[1:])
    tail = bytes.fromhex(unlit[1:])
    last = len(LOOP) - 1
    return [
        "#" + bytes(round(a + (b - a) * step / last)
                    for a, b in zip(head, tail)).hex()
        for step in range(len(LOOP))
    ]


def draw(icon=False, dark=False, *, stylesheet=None):
    ink, red, unlit = (("#eeeae5", "#ff6157", "#303132") if dark else
                       ("#202020", "#c92e26", "#ecebea"))
    colours = trail_colours(red, unlit)
    if icon:
        columns, rows = range(-2, 7), range(-1, 8)
        view, o_column = "-9 1 90 90", 0
    else:
        columns, rows = range(23), range(7)
        view, o_column = "0 0 252 92", 18
    fills = {}
    if not icon:
        for index, letter in enumerate(PREFIX_LETTERS):
            for y, row in enumerate(letter):
                for x, bit in enumerate(row):
                    if bit == "1":
                        fills[index * 6 + x, y] = ink
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg"',
        f' viewBox="{view}" role="img" aria-label="ZERO">',
    ]

    if stylesheet is not None:
        theme = "dark" if dark else "light"
        lines[1] = lines[1].replace(' role=', f' data-theme="{theme}" role=')
        lines.append(f"<style>{stylesheet}</style>")

    def circle(x, y, colour):
        lines.append(f'<circle cx="{x * 10 + 16}" cy="{y * 10 + 16}" '
                     f'r="4.45" fill="{colour}"/>')

    for y in rows:
        for x in columns:
            if (x - o_column, y) not in LOOP:
                circle(x, y, fills.get((x, y), unlit))
    # The app overlays the ring on its grid. Standalone images carry it
    # directly, with all sixteen dot colours as their static fallback.
    if icon or stylesheet is not None:
        lines.append('<g class="dot-ring">')
        for index, (x, y) in enumerate(LOOP):
            circle(x + o_column, y, colours[-index % len(LOOP)])
        lines.append('</g>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    for dark in (False, True):
        theme = "dark" if dark else "light"
        for asset, icon in (("wordmark-{}-grid.svg", False), ("favicon-{}-still.svg", True)):
            (WEB / asset.format(theme)).write_text(draw(icon, dark), encoding="utf-8")
