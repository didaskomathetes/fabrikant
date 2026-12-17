"""Render the README's animated SVGs into docs/images/.

- ``hero.svg``: the banner; a work item travels the ``develop`` loop (issue → agent → checks → review → gate → PR).
- ``demo.svg``: a terminal session of the quick start (``init`` → ``validate`` → ``run`` → ``serve``).

The animations are SMIL (``<animate>``, ``<animateMotion>``): GitHub and PyPI show an SVG through ``<img>``, which
runs SMIL but no scripts. Colors are the web UI's (``src/fabrikant/web/style.css``). Re-run after a change to the
quick start or the CLI output it shows:

    uv run python scripts/render-readme-art.py
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

OUT_DIR = Path(__file__).resolve().parents[1] / "docs" / "images"

BG = "#0d0f12"
PANEL = "#15181d"
LINE = "#262c35"
TEXT = "#d8dee7"
DIM = "#7d8899"
ACC = "#ffb454"
OK = "#7ec699"
RUN = "#56b6c2"
MONO = "ui-monospace, 'SF Mono', 'Cascadia Code', 'JetBrains Mono', Menlo, Consolas, 'DejaVu Sans Mono', monospace"
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans', Helvetica, Arial, sans-serif"


def _num(value: float) -> str:
    """A number for an SVG attribute, without trailing zeros."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _times(*fractions: float) -> str:
    """``keyTimes`` from fractions of the cycle (clamped to [0, 1])."""
    return ";".join(_num(min(1.0, max(0.0, f))) for f in fractions)


# --------------------------------------------------------------------------------------------------- hero banner


@dataclass(frozen=True)
class Station:
    """One step of the loop in the banner: label in the box, caption below it, dwell time of the work item."""

    label: str
    caption: str
    dwell: float = 0.7


STATIONS = (
    Station("issue", "on_issue trigger"),
    Station("agent", "claude · codex · opencode", 1.0),
    Station("lint · test", "sandboxed"),
    Station("review", "cross-model", 1.0),
    Station("gate", "human_gate", 1.4),
    Station("PR merged", "branch + PR"),
)
HERO_W, HERO_H = 960, 320
BOX_W, BOX_H = 122, 46
ROW_Y = 214  # top of the station boxes
TRAVEL = 0.55  # seconds between two stations
HOLD = 1.6  # seconds the finished state stays before the next cycle


def _hero_schedule() -> tuple[float, list[tuple[float, float]]]:
    """Cycle length and, per station, (arrival, departure) in seconds."""
    t, spans = 0.4, []
    for station in STATIONS:
        spans.append((t, t + station.dwell))
        t += station.dwell + TRAVEL
    return t - TRAVEL + HOLD, spans


def render_hero() -> str:
    """The banner SVG."""
    margin = 48
    gap = (HERO_W - 2 * margin - len(STATIONS) * BOX_W) / (len(STATIONS) - 1)
    xs = [margin + i * (BOX_W + gap) for i in range(len(STATIONS))]
    centers = [x + BOX_W / 2 for x in xs]
    cy = ROW_Y + BOX_H / 2
    cycle, spans = _hero_schedule()

    def f(seconds: float) -> float:
        return seconds / cycle

    # The work item: dwells at every station, travels in between, fades out at the end.
    span = centers[-1] - centers[0]
    points, times = ["0"], ["0"]
    for (arrive, leave), cx in zip(spans, centers, strict=True):
        p = (cx - centers[0]) / span
        points += [_num(p), _num(p)]
        times += [_num(f(arrive)), _num(f(leave))]
    points.append("1")
    times.append("1")
    last_leave = spans[-1][1]
    motion = (
        f'<animateMotion dur="{_num(cycle)}s" repeatCount="indefinite" calcMode="linear" '
        f'keyPoints="{";".join(points)}" keyTimes="{";".join(times)}" '
        f'path="M{_num(centers[0])},{_num(cy)} H{_num(centers[-1])}"/>'
    )
    fade = (
        f'<animate attributeName="opacity" dur="{_num(cycle)}s" repeatCount="indefinite" values="0;1;1;0;0" '
        f'keyTimes="{_times(0, f(spans[0][0]), f(last_leave), f(last_leave + 0.3), 1)}"/>'
    )

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" viewBox="0 0 {HERO_W} {HERO_H}" width="{HERO_W}" '
        f'height="{HERO_H}" role="img" aria-label="fabrikant: an issue travels the develop loop — agent, checks, '
        f'cross-model review, human gate, merged pull request">',
        "<defs>",
        '<pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse">'
        f'<circle cx="1" cy="1" r="1" fill="{LINE}"/></pattern>',
        f'<linearGradient id="fade" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="{BG}" '
        f'stop-opacity="0"/><stop offset="1" stop-color="{BG}"/></linearGradient>',
        '<filter id="glow" x="-200%" y="-200%" width="500%" height="500%"><feGaussianBlur stdDeviation="5"/></filter>',
        "</defs>",
        f'<rect width="{HERO_W}" height="{HERO_H}" rx="16" fill="{BG}"/>',
        f'<rect width="{HERO_W}" height="{HERO_H}" rx="16" fill="url(#dots)"/>',
        f'<rect y="{HERO_H // 2}" width="{HERO_W}" height="{HERO_H // 2}" rx="16" fill="url(#fade)" opacity="0.6"/>',
        f'<rect x="0.5" y="0.5" width="{HERO_W - 1}" height="{HERO_H - 1}" rx="15.5" fill="none" stroke="{LINE}"/>',
        # Wordmark and tagline.
        f'<text x="{margin}" y="86" font-family="{escape(MONO)}" font-size="46" font-weight="700" '
        f'letter-spacing="9" fill="{ACC}">FABRIKANT</text>',
        f'<text x="{margin + 2}" y="122" font-family="{escape(SANS)}" font-size="21" fill="{TEXT}">'
        "The software factory: agentic development loops as YAML.</text>",
        f'<text x="{margin + 2}" y="150" font-family="{escape(SANS)}" font-size="15" fill="{DIM}">'
        "Deterministic conductor · replaceable agents · sandboxed runs · autonomy with gates</text>",
        # The conveyor.
        f'<line x1="{_num(centers[0])}" y1="{_num(cy)}" x2="{_num(centers[-1])}" y2="{_num(cy)}" stroke="{LINE}" '
        'stroke-width="2"/>',
        f'<line x1="{_num(centers[0])}" y1="{_num(cy)}" x2="{_num(centers[-1])}" y2="{_num(cy)}" stroke="{ACC}" '
        'stroke-width="2" stroke-dasharray="4 10" opacity="0.5">'
        '<animate attributeName="stroke-dashoffset" from="28" to="0" dur="1.2s" repeatCount="indefinite"/></line>',
    ]
    # Fix rounds: review sends changes back to the agent.
    a, r = centers[1], centers[3]
    top = ROW_Y - 22
    parts.append(
        f'<path d="M{_num(r)},{ROW_Y} C{_num(r)},{top - 6} {_num(a)},{top - 6} {_num(a)},{ROW_Y - 4}" fill="none" '
        f'stroke="{DIM}" stroke-width="1.4" stroke-dasharray="3 4"/>'
        f'<path d="M{_num(a - 4)},{ROW_Y - 10} L{_num(a)},{ROW_Y - 3} L{_num(a + 4)},{ROW_Y - 10}" fill="none" '
        f'stroke="{DIM}" stroke-width="1.4"/>'
        f'<text x="{_num((a + r) / 2)}" y="{top - 4}" text-anchor="middle" font-family="{escape(MONO)}" '
        f'font-size="11" fill="{DIM}">changes requested → fix round</text>'
    )
    # The work item, drawn below the boxes: it shows between stations, a station lights up while it is inside.
    parts.append(
        f'<g opacity="0"><circle r="9" fill="{ACC}" opacity="0.7" filter="url(#glow)"/>'
        f'<circle r="5" fill="{ACC}"/>{motion}{fade}</g>'
    )
    for i, (station, x, (arrive, leave)) in enumerate(zip(STATIONS, xs, spans, strict=True)):
        final = i == len(STATIONS) - 1
        lit = OK if final else (RUN if station.label == "gate" else ACC)
        off = f(cycle - 0.3) if final else f(leave + 0.15)
        keys = _times(0, f(arrive) - 0.005, f(arrive), off, off + 0.01, 1)
        stroke = f'<animate attributeName="stroke" dur="{_num(cycle)}s" repeatCount="indefinite" ' + (
            f'values="{LINE};{LINE};{lit};{lit};{LINE};{LINE}" keyTimes="{keys}"/>'
        )
        label_color = (
            f'<animate attributeName="fill" dur="{_num(cycle)}s" repeatCount="indefinite" '
            f'values="{TEXT};{TEXT};{lit};{lit};{TEXT};{TEXT}" keyTimes="{keys}"/>'
        )
        parts += [
            f'<rect x="{_num(x)}" y="{ROW_Y}" width="{BOX_W}" height="{BOX_H}" rx="10" fill="{PANEL}" '
            f'stroke="{LINE}" stroke-width="1.6">{stroke}</rect>',
            f'<text x="{_num(x + BOX_W / 2)}" y="{ROW_Y + 29}" text-anchor="middle" font-family="{escape(MONO)}" '
            f'font-size="15" font-weight="600" fill="{TEXT}">{escape(station.label)}{label_color}</text>',
            f'<text x="{_num(x + BOX_W / 2)}" y="{ROW_Y + BOX_H + 22}" text-anchor="middle" '
            f'font-family="{escape(MONO)}" font-size="11" fill="{DIM}">{escape(station.caption)}</text>',
        ]
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


# ------------------------------------------------------------------------------------------------ terminal demo


@dataclass(frozen=True)
class Line:
    """One terminal line: a typed command (``$`` prompt) or output, with the pause after it in seconds."""

    text: str
    command: bool = False
    color: str = TEXT
    pause: float = 0.12


CHAR_W = 9.1  # px per character at FONT_SIZE in a common monospace font, generous so typing reveals it all
FONT_SIZE = 15
LINE_H = 23
TYPE_SPEED = 0.055  # seconds per typed character
DEMO_HOLD = 4.5

DEMO = (
    Line("pip install fabrikant", command=True, pause=0.5),
    Line("fabrikant init", command=True, pause=0.3),
    Line("created projects/hello.fabrikant.yaml", color=DIM, pause=0.06),
    Line("created fabrikant.env", color=DIM, pause=0.06),
    Line("created plugins/pyproject.toml", color=DIM, pause=0.06),
    Line("created plugins/my_steps.py", color=DIM, pause=0.5),
    Line("fabrikant validate", command=True, pause=0.3),
    Line("✔ hello (1 loops)", color=OK, pause=0.6),
    Line("fabrikant run hello greet", command=True, pause=0.6),
    Line("PASS  hello/greet  (20261217T184913Z-67724ecb…-greet)", color=OK, pause=0.1),
    Line("  ✔ say-hello [shell] hello from fabrikant", pause=0.7),
    Line("fabrikant serve", command=True, pause=0.3),
    Line("# engine · scheduler · web UI → http://127.0.0.1:8321", color=RUN),
)


def render_demo() -> str:
    """The terminal SVG."""
    width, pad, top = 960, 28, 64
    height = top + len(DEMO) * LINE_H + 30
    # Schedule: (start, end of typing) per line.
    t, schedule = 0.6, []
    for line in DEMO:
        typing = len(line.text) * TYPE_SPEED if line.command else 0.0
        schedule.append((t, t + typing))
        t += typing + line.pause
    cycle = t + DEMO_HOLD

    def f(seconds: float) -> float:
        return seconds / cycle

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        'role="img" aria-label="Terminal: pip install fabrikant, fabrikant init, validate, run hello greet, serve">',
        f'<rect width="{width}" height="{height}" rx="12" fill="{BG}"/>',
        f'<rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="11.5" fill="none" stroke="{LINE}"/>',
        f'<path d="M0.5,40 H{width - 0.5}" stroke="{LINE}"/>',
        f'<rect x="1" y="1" width="{width - 2}" height="39" rx="11" fill="{PANEL}"/>',
        f'<rect x="1" y="28" width="{width - 2}" height="12" fill="{PANEL}"/>',
        '<circle cx="24" cy="20" r="6" fill="#e06c75"/><circle cx="44" cy="20" r="6" fill="#d9a441"/>'
        f'<circle cx="64" cy="20" r="6" fill="{OK}"/>',
        f'<text x="{width / 2}" y="25" text-anchor="middle" font-family="{escape(MONO)}" font-size="13" '
        f'fill="{DIM}">~/my-factory — fabrikant</text>',
        "<defs>",
    ]
    body = []
    for i, (line, (start, typed)) in enumerate(zip(DEMO, schedule, strict=True)):
        y = top + i * LINE_H
        show = _times(0, f(start) - 0.0005, f(start), 1)
        if line.command:
            full = (len(line.text) + 3) * CHAR_W
            parts.append(
                f'<clipPath id="c{i}"><rect x="{pad + 2 * CHAR_W}" y="{y - FONT_SIZE}" height="{LINE_H}" width="0">'
                f'<animate attributeName="width" dur="{_num(cycle)}s" repeatCount="indefinite" '
                f'values="0;0;{_num(full)};{_num(full)}" keyTimes="{_times(0, f(start), f(typed), 1)}"/>'
                "</rect></clipPath>"
            )
            body.append(
                f'<g opacity="0"><animate attributeName="opacity" dur="{_num(cycle)}s" repeatCount="indefinite" '
                f'values="0;0;1;1" keyTimes="{show}"/>'
                f'<text x="{pad}" y="{y}" font-family="{escape(MONO)}" font-size="{FONT_SIZE}" fill="{ACC}">$</text>'
                f'<text x="{_num(pad + 2 * CHAR_W)}" y="{y}" font-family="{escape(MONO)}" font-size="{FONT_SIZE}" '
                f'fill="{TEXT}" clip-path="url(#c{i})">{escape(line.text)}</text></g>'
            )
        else:
            body.append(
                f'<text x="{pad}" y="{y}" font-family="{escape(MONO)}" font-size="{FONT_SIZE}" fill="{line.color}" '
                f'opacity="0"><animate attributeName="opacity" dur="{_num(cycle)}s" repeatCount="indefinite" '
                f'values="0;0;1;1" keyTimes="{show}"/>{escape(line.text)}</text>'
            )
    parts.append("</defs>")
    parts += body
    # Blinking cursor after the last line.
    last_y = top + (len(DEMO) - 1) * LINE_H
    end = schedule[-1][1] + DEMO[-1].pause
    parts += [
        f'<g opacity="0"><animate attributeName="opacity" dur="{_num(cycle)}s" repeatCount="indefinite" '
        f'values="0;0;1;1" keyTimes="{_times(0, f(end) - 0.0005, f(end), 1)}"/>'
        f'<text x="{pad}" y="{last_y + LINE_H}" font-family="{escape(MONO)}" font-size="{FONT_SIZE}" fill="{ACC}">$</text>'
        f'<rect x="{_num(pad + 2 * CHAR_W)}" y="{last_y + LINE_H - FONT_SIZE + 2}" width="9" height="{FONT_SIZE + 2}" fill="{ACC}">'
        '<animate attributeName="opacity" values="1;1;0;0" keyTimes="0;0.5;0.5;1" dur="1s" '
        'repeatCount="indefinite"/></rect></g>',
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def main() -> None:
    """Write both SVGs."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, svg in (("hero.svg", render_hero()), ("demo.svg", render_demo())):
        (OUT_DIR / name).write_text(svg, encoding="utf-8")
        print(f"wrote {OUT_DIR / name}")


if __name__ == "__main__":
    main()
