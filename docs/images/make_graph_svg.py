"""Generate docs/images/knowledge-graph.svg (illustrative example graph)."""

from pathlib import Path

DY = 50
ORANGE, TEAL, INDIGO = "#F97316", "#2DD4BF", "#818CF8"

# id: (x, y, radius, color, label)
NODES = {
    "a1": (250, 330, 30, ORANGE, "agent-memory"),
    "a2": (130, 250, 18, ORANGE, "mcp-setup"),
    "a3": (340, 230, 18, ORANGE, "skills"),
    "a4": (120, 430, 18, ORANGE, "harnesses"),
    "a5": (290, 470, 18, ORANGE, "recall-rules"),
    "b1": (720, 260, 28, TEAL, "lakebase-archive"),
    "b2": (870, 350, 18, TEAL, "weekly-curation"),
    "b3": (640, 400, 18, TEAL, "vector-search"),
    "b4": (830, 480, 18, TEAL, "job-failures"),
    "c1": (480, 660, 26, INDIGO, "sqlite-fts5"),
    "c2": (300, 690, 18, INDIGO, "backup"),
    "c3": (350, 750, 18, INDIGO, "backup-restore"),
    "c4": (650, 760, 18, INDIGO, "vacuum"),
    "c5": (640, 620, 18, INDIGO, "outbox"),
    "x": (490, 330, 22, "#FACC15", "curation"),
}
SOLID = [
    ("a1", "a2"), ("a1", "a3"), ("a1", "a4"), ("a1", "a5"),
    ("b1", "b2"), ("b1", "b3"), ("b2", "b4"),
    ("c1", "c2"), ("c1", "c5"), ("c1", "c4"),
    ("a1", "x"), ("x", "b1"), ("x", "c1"),
]
DASHED = [("a2", "a3"), ("b3", "b4"), ("c5", "c4")]
DOTTED = [("a5", "c1")]
CONTRADICT = ("b3", "c1")
HALOS = [
    (230, 350, 195, 175, ORANGE, "COMMUNITY: AGENTS AND CLIENTS", 40),
    (750, 350, 195, 175, TEAL, "COMMUNITY: REMOTE ARCHIVE", 560),
    (490, 705, 280, 120, INDIGO, "COMMUNITY: LOCAL STORAGE", 120),
]


def pos(i):
    x, y, *_ = NODES[i]
    return x, y + DY


def line(a, b, extra=""):
    (x1, y1), (x2, y2) = pos(a), pos(b)
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" {extra}/>'


out = []
add = out.append
add('<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900" '
    'viewBox="0 0 1600 900" font-family="Helvetica, Arial, sans-serif">')
add("<title>WikiBricks knowledge graph: communities, hubs, bridges, near-duplicates, contradictions</title>")
add('<rect width="1600" height="900" fill="#0F172A"/>')
add('<text x="60" y="88" font-size="60" font-weight="700" fill="#F8FAFC">Knowledge '
    '<tspan fill="#F97316">graph</tspan></text>')
add('<text x="60" y="132" font-size="24" fill="#94A3B8">Every wiki page links to others. '
    "WikiBricks reads those links and shows how your memory is structured.</text>")

for cx, cy, rx, ry, col, label, lx in HALOS:
    add(f'<ellipse cx="{cx}" cy="{cy + DY}" rx="{rx}" ry="{ry}" fill="{col}" fill-opacity="0.08" '
        f'stroke="{col}" stroke-opacity="0.5" stroke-width="2" stroke-dasharray="6 6"/>')
    add(f'<text x="{lx}" y="{cy + DY - ry - 10}" font-size="15" fill="{col}" letter-spacing="2">{label}</text>')

for a, b in SOLID:
    add(line(a, b, 'stroke="#CBD5E1" stroke-width="3"'))
for a, b in DASHED:
    add(line(a, b, 'stroke="#CBD5E1" stroke-width="3" stroke-dasharray="10 7"'))
for a, b in DOTTED:
    add(line(a, b, 'stroke="#CBD5E1" stroke-width="3" stroke-dasharray="2 8" stroke-linecap="round"'))
add(line(*CONTRADICT, 'stroke="#EF4444" stroke-width="4" stroke-dasharray="14 6"'))
(mx1, my1), (mx2, my2) = pos(CONTRADICT[0]), pos(CONTRADICT[1])
mx, my = (mx1 + mx2) // 2, (my1 + my2) // 2
add(f'<rect x="{mx + 14}" y="{my - 16}" width="116" height="30" rx="15" fill="#EF4444"/>')
add(f'<text x="{mx + 72}" y="{my + 5}" font-size="16" font-weight="700" fill="#FFFFFF" text-anchor="middle">contradicts</text>')

# near-duplicate marker around backup / backup-restore
(x1, y1), (x2, y2) = pos("c2"), pos("c3")
add(f'<rect x="{min(x1, x2) - 36}" y="{y1 - 30}" width="{abs(x2 - x1) + 72}" height="{y2 - y1 + 60}" '
    'rx="30" fill="none" stroke="#FB7185" stroke-width="3" stroke-dasharray="5 5"/>')
add(f'<rect x="{min(x1, x2) - 168}" y="{(y1 + y2) // 2 - 15}" width="124" height="30" rx="15" fill="#FB7185"/>')
add(f'<text x="{min(x1, x2) - 106}" y="{(y1 + y2) // 2 + 5}" font-size="15" font-weight="700" fill="#0F172A" text-anchor="middle">near-duplicate</text>')

for key, (x, y, r, col, label) in NODES.items():
    y += DY
    if key == "x":
        add(f'<circle cx="{x}" cy="{y}" r="{r + 9}" fill="none" stroke="{col}" stroke-width="3" stroke-opacity="0.6"/>')
    if key in ("a1", "b1", "c1"):
        add(f'<circle cx="{x}" cy="{y}" r="{r + 8}" fill="{col}" fill-opacity="0.2"/>')
    add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{col}" stroke="#0F172A" stroke-width="3"/>')
    if key == "a5":
        add(f'<text x="{x - r - 8}" y="{y + 6}" font-size="17" fill="#F8FAFC" text-anchor="end">{label}</text>')
        continue
    add(f'<text x="{x}" y="{y + r + 24}" font-size="17" fill="#F8FAFC" text-anchor="middle" '
        f'font-weight="{600 if r > 20 else 400}">{label}</text>')

# role badges
def badge(x, y, w, text, col, fg="#0F172A"):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="28" rx="14" fill="{col}"/>')
    add(f'<text x="{x + w / 2}" y="{y + 19}" font-size="15" font-weight="700" fill="{fg}" text-anchor="middle">{text}</text>')

badge(223, 330 + DY - 82, 54, "hub", ORANGE)
badge(693, 260 + DY - 84, 54, "hub", TEAL)
badge(520, 330 + DY - 62, 68, "bridge", "#FACC15")

# right panel
px = 1060
add(f'<rect x="{px}" y="170" width="500" height="690" rx="22" fill="#1E293B" stroke="#334155" stroke-width="2"/>')
add(f'<text x="{px + 30}" y="215" font-size="16" fill="#94A3B8" letter-spacing="2">WHAT /graph SHOWS</text>')
rows = [
    (ORANGE, "Communities", "clusters of related pages"),
    ("#F8FAFC", "Hubs", "the most connected pages"),
    ("#FACC15", "Bridges", "pages that connect clusters"),
    ("#FB7185", "Near-duplicates", "pages worth merging"),
    ("#EF4444", "Contradictions", "conflicting claims, flagged"),
]
y = 255
for col, head, sub in rows:
    add(f'<circle cx="{px + 40}" cy="{y - 6}" r="9" fill="{col}"/>')
    add(f'<text x="{px + 66}" y="{y}" font-size="22" font-weight="700" fill="#F8FAFC">{head}</text>')
    add(f'<text x="{px + 66}" y="{y + 26}" font-size="18" fill="#94A3B8">{sub}</text>')
    y += 62

add(f'<line x1="{px + 30}" y1="580" x2="{px + 470}" y2="580" stroke="#334155" stroke-width="2"/>')
add(f'<text x="{px + 30}" y="618" font-size="16" fill="#94A3B8" letter-spacing="2">EDGE CONFIDENCE</text>')
legend = [
    ("", "Explicit link", "1.0"),
    ('stroke-dasharray="10 7"', "Page mentioned in text", "0.65"),
    ('stroke-dasharray="2 8" stroke-linecap="round"', "Unclear relation", "&lt; 0.5"),
]
y = 654
for dash, text, val in legend:
    add(f'<line x1="{px + 30}" y1="{y - 6}" x2="{px + 100}" y2="{y - 6}" stroke="#CBD5E1" stroke-width="3" {dash}/>')
    add(f'<text x="{px + 118}" y="{y}" font-size="19" fill="#F8FAFC">{text}</text>')
    add(f'<text x="{px + 470}" y="{y}" font-size="19" fill="#F97316" font-weight="700" text-anchor="end">{val}</text>')
    y += 36

add(f'<line x1="{px + 30}" y1="770" x2="{px + 470}" y2="770" stroke="#334155" stroke-width="2"/>')
add(f'<text x="{px + 30}" y="805" font-size="16" fill="#94A3B8" letter-spacing="2">TRUST FADES WITH AGE</text>')
add(f'<text x="{px + 30}" y="838" font-size="19" fill="#F8FAFC" font-family="Menlo, Consolas, monospace">'
    "confidence &#215; 2^(-age / half-life)</text>")

add('<text x="60" y="886" font-size="16" fill="#64748B">Illustrative example. '
    "Run `wikibricks browse` and open /graph for your own memory. Inspired by Graphify.</text>")
add("</svg>")

Path(__file__).with_name("knowledge-graph.svg").write_text("\n".join(out) + "\n")
