#!/usr/bin/env python3
"""Build site/vintages.json: one average vintage score per region and year, across three critics.

Run by hand when a critic publishes a new chart (roughly once a year); the page only reads the
JSON. Needs `pdftotext` from poppler-utils (apt install poppler-utils / brew install poppler).

    python scripts/vintages.py
    python scripts/vintages.py WE=~/Downloads/chart.pdf   # read a critic's chart from a local file

Each source is a public, printable PDF chart on the 100-point scale. Wine Spectator's website is
updated between printed cards, so WS_ONLINE below holds its newer scores, copied by hand. For each region below, a
critic's score is the mean of the rows listed for it (a range such as 92-95 counts as its
midpoint), and the region's score is the mean over the critics that rated that year. Charts are
laid out differently every year, so check the printed table after updating a URL.
"""
from __future__ import annotations

import html
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "site" / "vintages.json"
OLDEST_YEAR = 1990  # the chart runs from the newest widely rated vintage back to this one

SOURCES = {
    "WA": {"name": "Wine Advocate", "edition": "Vintage Chart 1970–2023 (Oct 2024)",
           "url": "https://robert-parker-the-wine-advocate.s3.us-west-2.amazonaws.com/assets/media/vintagechart/VintageChart_print.pdf"},
    "WS": {"name": "Wine Spectator", "edition": "2026 Vintage Chart (Jan 2026), with website scores to Dec 2026",
           "page": "https://www.winespectator.com/vintage-charts",  # what the site links to
           "url": "https://s3.amazonaws.com/assets.mshanken.com/wso/bolt/media/vintagecardweb_011226.pdf"},
    # Wine Enthusiast's own PDF link sits behind a bot wall; this is a copy of the same file.
    "WE": {"name": "Wine Enthusiast", "edition": "Vintage Chart 2025 (Feb 2025)",
           "url": "https://files-scs.pstatic.net/2025/02/13/skHzex59zH/2025_Vintage-Chart_V4.pdf"},
}

# Scores on winespectator.com/vintage-charts that the printed card lacks or has since revised, read
# 2026-12-29. Same row labels as the card; these win over it. Drop the ones a newer card covers.
WS_ONLINE = {
    "FRANCE • Bordeaux / Médoc, Pessac-Léognan": {2023: "90"},
    "FRANCE • Bordeaux / Pomerol, St.-Emilion": {2023: "90"},
    "FRANCE • Burgundy / Côte de Nuits": {2023: "96"},
    "FRANCE • Burgundy / Côte de Beaune": {2023: "94"},
    "FRANCE • Burgundy / White": {2024: "92–95", 2023: "93"},
    "FRANCE • Rhône / Northern": {2023: "93"},
    "FRANCE • Rhône / Southern": {2023: "94"},
    "CALIFORNIA • Cabernet / Napa": {2024: "93–96", 2023: "95"},
    # The website has one Pinot Noir chart for California; its other years match the card's Sonoma row.
    "CALIFORNIA • Pinot Noir / Sonoma": {2024: "92", 2023: "97"},
    "OREGON • Pinot Noir": {2024: "92–95", 2023: "95"},
    "WASHINGTON • Cabernet, Syrah & Merlot": {2024: "90–93", 2023: "93", 2022: "93"},
    "ITALY • Piedmont / Barolo": {2021: "99"},
    "ITALY • Tuscany / Brunello di Montalcino": {2021: "99"},
    "ITALY • Tuscany / Chianti": {2023: "92"},
    "ITALY • Tuscany / Bolgheri & Maremma": {2023: "93"},
    "SPAIN • Rioja": {2023: "88–91", 2022: "92"},
    "SPAIN • Ribera del Duero": {2023: "90–93", 2022: "94"},
    "AUSTRALIA • Barossa & McLaren Vale Shiraz": {2025: "88–91", 2024: "90"},
    "GERMANY • Riesling": {2024: "94", 2023: "96"},
    "AUSTRIA • White": {2020: "92", 2019: "95"},
    "NEW ZEALAND • Pinot Noir": {2025: "91", 2020: "93", 2019: "93"},
    "ARGENTINA • Red": {2023: "92"},
    "CHILE • Red": {2022: "95"},
    "SOUTH AFRICA": {2024: "88", 2023: "93", 2022: "90", 2021: "92", 2020: "93", 2019: "89"},  # not on the card
}

# (country, region, {critic: [row labels as printed on that critic's chart]})
# Shown in muted type before a region's name, where the name alone doesn't say where it is.
AREAS = {"Barolo": "Piemonte", "Brunello": "Toscana", "Chianti Classico": "Toscana", "Bolgheri": "Toscana"}

# Countries are shown in the order they first appear here (France, USA, Italy and Spain lead).
REGIONS = [
    ("France", "Bordeaux Left Bank", {
        "WA": ["BORDEAUX: ST JULIEN/PAUILLAC/ST ESTEPHE", "BORDEAUX: MARGAUX", "BORDEAUX: GRAVES/PESSAC LEOGNAN"],
        "WS": ["FRANCE • Bordeaux / Médoc, Pessac-Léognan"],
        "WE": ["Bordeaux / Médoc", "Bordeaux / Graves (red)"]}),
    ("France", "Bordeaux Right Bank", {
        "WA": ["BORDEAUX: POMEROL", "BORDEAUX: ST EMILION"],
        "WS": ["FRANCE • Bordeaux / Pomerol, St.-Emilion"],
        "WE": ["Bordeaux / Pomerol/Saint-Émilion"]}),
    ("France", "Burgundy Red", {
        "WA": ["BURGUNDY: COTE DE NUITS (RED)", "BURGUNDY: COTE DE BEAUNE (RED)"],
        "WS": ["FRANCE • Burgundy / Côte de Nuits", "FRANCE • Burgundy / Côte de Beaune"],
        "WE": ["Burgundy / Côte de Nuits (red)", "Burgundy / Côte de Beaune (red)"]}),
    ("France", "Burgundy White", {
        "WA": ["BURGUNDY (WHITE)"],
        "WS": ["FRANCE • Burgundy / White"],
        "WE": ["Burgundy / Côte de Beaune (white)"]}),
    ("France", "Champagne", {
        "WA": ["CHAMPAGNE"], "WS": ["FRANCE • Champagne"], "WE": ["Champagne"]}),
    ("France", "Northern Rhône", {
        "WA": ["RHONE: COTE ROTIE/HERMITAGE"], "WS": ["FRANCE • Rhône / Northern"], "WE": ["Northern Rhône / Reds"]}),
    ("France", "Southern Rhône", {
        "WA": ["RHONE: CHATEAUNEUF DU PAPE"], "WS": ["FRANCE • Rhône / Southern"], "WE": ["Southern Rhône / Reds"]}),
    ("France", "Loire", {
        "WA": ["LOIRE VALLEY (WHITE)"],
        "WS": ["FRANCE • Loire / Sauvignon Blanc", "FRANCE • Loire / Chenin Blanc"],
        "WE": ["Loire / Dry Whites"]}),
    ("France", "Alsace", {
        "WA": ["ALSACE"], "WS": ["FRANCE • Alsace"], "WE": ["Alsace"]}),
    ("USA", "Napa Cabernet", {
        "WA": ["NORTH COAST CABERNET SAUVIGNON"], "WS": ["CALIFORNIA • Cabernet / Napa"],
        "WE": ["Napa / Cabernet Sauvignon"]}),
    ("USA", "Sonoma Pinot Noir", {
        "WA": ["NORTH COAST PINOT NOIR"], "WS": ["CALIFORNIA • Pinot Noir / Sonoma"], "WE": ["Sonoma / Pinot Noir"]}),
    ("USA", "Oregon Pinot Noir", {
        "WA": ["WILLAMETTE VALLEY PINOT NOIR AND CHARDONNAY"], "WS": ["OREGON • Pinot Noir"],
        "WE": ["Willamette Valley / Pinot Noir"]}),
    ("USA", "Washington", {
        "WA": ["CABERNET SAUVIGNON / SYRAH"], "WS": ["WASHINGTON • Cabernet, Syrah & Merlot"],
        "WE": ["Columbia Valley / Cabernet, Merlot"]}),
    ("Italy", "Barolo", {
        "WA": ["PIEDMONT: BAROLO"], "WS": ["ITALY • Piedmont / Barolo"], "WE": ["Piedmont / Barolo"]}),
    ("Italy", "Brunello", {
        "WA": ["TUSCANY: BRUNELLO DI MONTALCINO"], "WS": ["ITALY • Tuscany / Brunello di Montalcino"],
        "WE": ["Tuscany / Brunello di Montalcino"]}),
    ("Italy", "Chianti Classico", {
        "WA": ["TUSCANY: CHIANTI CLASSICO"], "WS": ["ITALY • Tuscany / Chianti"], "WE": ["Tuscany / Chianti Classico"]}),
    ("Italy", "Bolgheri", {
        "WA": ["TUSCANY: BOLGHERI SUPERIORE"], "WS": ["ITALY • Tuscany / Bolgheri & Maremma"], "WE": ["Tuscany / Bolgheri"]}),
    ("Spain", "Rioja", {
        "WA": ["RIOJA"], "WS": ["SPAIN • Rioja"], "WE": ["Rioja / Reds"]}),
    ("Spain", "Ribera del Duero", {
        "WA": ["CASTILLA LEÓN: RIBERA DEL DUERO"], "WS": ["SPAIN • Ribera del Duero"], "WE": ["Ribera del Duero / Reds"]}),
    ("Australia", "Barossa Shiraz", {
        "WA": ["SOUTH AUSTRALIA: BAROSSA / MCLAREN VALE"], "WS": ["AUSTRALIA • Barossa & McLaren Vale Shiraz"],
        "WE": ["Barossa/McLaren Vale / Shiraz"]}),
    ("Portugal", "Vintage Port", {
        "WA": ["PORTUGAL (VINTAGE PORT)"], "WS": ["PORTUGAL • Vintage Port"], "WE": ["Port"]}),
    ("Germany", "Mosel Riesling", {
        "WA": ["MOSEL AND NAHE WHITE"], "WS": ["GERMANY • Riesling"], "WE": ["Mosel / Whites"]}),
    ("Austria", "Austria White", {
        "WA": ["AUSTRIA: NIEDERÖSTERREICH / WIEN / BURGENLAND WHITE"], "WS": ["AUSTRIA • White"],
        "WE": ["Danube Regions / Whites"]}),
    ("New Zealand", "New Zealand", {
        "WA": ["NEW ZEALAND"], "WS": ["NEW ZEALAND • Pinot Noir"],
        "WE": ["Marlborough / Sauvignon Blanc", "Central Otago / Pinot Noir"]}),
    ("Argentina", "Mendoza", {
        "WA": ["ARGENTINA"], "WS": ["ARGENTINA • Red"], "WE": ["Argentina/Mendoza / Reds"]}),
    ("Chile", "Chile", {
        "WA": ["CHILE"], "WS": ["CHILE • Red"], "WE": ["Maipo / Reds", "Colchagua / Reds"]}),
    ("South Africa", "South Africa", {
        "WA": ["SOUTH AFRICA"], "WS": ["SOUTH AFRICA"], "WE": ["South Africa / Reds"]}),
]

WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
YEAR = re.compile(r"^(19[5-9]\d|20[0-4]\d)$")
SCORE = re.compile(r"^\d{2}([–-]\d{2})?$")


# ---------- reading the PDFs ----------

def pdf_pages(pdf: Path) -> list[list[dict]]:
    """Words with their boxes, page by page, from `pdftotext -bbox-layout`."""
    out = subprocess.run(["pdftotext", "-bbox-layout", str(pdf), "-"], capture_output=True, text=True, check=True).stdout
    pages = []
    for chunk in out.split("<page ")[1:]:
        words = []
        for m in WORD.finditer(chunk):
            x0, y0, x1, y1 = map(float, m.groups()[:4])
            words.append({"x0": x0, "x1": x1, "xc": (x0 + x1) / 2, "y0": y0, "y1": y1, "yc": (y0 + y1) / 2,
                          "t": html.unescape(m.group(5))})
        pages.append(words)
    return pages


def lines_of(words: list[dict], tol: float = 1.5) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (w["yc"], w["x0"])):
        if rows and abs(rows[-1][0]["yc"] - w["yc"]) <= tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w["x0"]) for r in rows]


def split_gaps(line: list[dict], gap: float) -> list[list[dict]]:
    segs = [[line[0]]]
    for w in line[1:]:
        if w["x0"] - segs[-1][-1]["x1"] > gap:
            segs.append([w])
        else:
            segs[-1].append(w)
    return segs


def score_of(raw: str) -> float | None:
    """'95T' -> 95, '92 - 95T' -> 93.5, 'NT'/'NV'/'NR' -> None."""
    nums = [int(n) for n in re.findall(r"\d{2,3}", raw)]
    if not nums:
        return None
    if len(nums) >= 2 and re.search(r"[-–]", raw):
        return (nums[0] + nums[1]) / 2
    return float(nums[0])


def nearest_year(cols: list[tuple[int, float]], x: float) -> int:
    return min(cols, key=lambda c: abs(c[1] - x))[0]


def year_header(lines: list[list[dict]]) -> list[dict] | None:
    for ln in lines:
        years = [w for w in ln if YEAR.match(w["t"])]
        if len(years) >= 15:
            return years
    return None


def wine_advocate(pdf: Path) -> dict[str, dict[int, str]]:
    """A grid per page: row labels on the left, a header row of years, ranges split over two lines."""
    rows: dict[str, dict[int, str]] = {}
    for words in pdf_pages(pdf):
        lines = lines_of(words, tol=2)
        header = year_header(lines)
        if not header:
            continue
        cols = [(int(w["t"]), w["xc"]) for w in header]
        first_x, top = min(x for _, x in cols), header[0]["y1"]
        footer = [ln for ln in lines if len([w for w in ln if YEAR.match(w["t"])]) >= 15 and ln[0]["yc"] > top + 5]
        bottom = footer[0][0]["y0"] if footer else float("inf")
        body = [w for w in words if top < w["yc"] < bottom]
        cells = [w for w in body if w["x0"] >= first_x - 12]
        # A label may wrap onto a second line; lines less than 14pt apart belong to one label.
        blocks: list[dict] = []
        for ln in lines_of([w for w in body if w["x1"] < first_x - 12], tol=2):
            text = " ".join(w["t"] for w in ln)
            if blocks and ln[0]["yc"] - blocks[-1]["y1"] < 14:
                blocks[-1]["text"] += " " + text
                blocks[-1]["y1"] = ln[0]["yc"]
            else:
                blocks.append({"text": text, "y0": ln[0]["yc"], "y1": ln[0]["yc"]})
        for i, b in enumerate(blocks):
            lo = (blocks[i - 1]["y1"] + b["y0"]) / 2 if i else top
            hi = (b["y1"] + blocks[i + 1]["y0"]) / 2 if i + 1 < len(blocks) else bottom
            by_year = defaultdict(list)
            for w in cells:
                if lo <= w["yc"] < hi:
                    by_year[nearest_year(cols, w["xc"])].append(w)
            row = rows.setdefault(b["text"], {})
            for year, ws in by_year.items():
                row[year] = " ".join(w["t"] for w in sorted(ws, key=lambda w: (w["yc"], w["x0"])))
    return rows


def wine_spectator(pdf: Path) -> dict[str, dict[int, str]]:
    """A folded wallet card: narrow columns of 'COUNTRY • Region' headings over 'year score drinkability'
    lines. Columns are read top to bottom, left to right; a region can continue into the next column."""
    rows: dict[str, dict[int, str]] = {}
    current = None
    for words in pdf_pages(pdf):
        starts = Counter(round(w["x0"]) for w in words if YEAR.match(w["t"]))
        for cx in sorted(x for x, n in starts.items() if n > 10):
            after_heading = False
            for ln in lines_of([w for w in words if cx - 3 <= w["x0"] < cx + 80]):
                t = [w["t"] for w in ln]
                if YEAR.match(t[0]) and len(t) > 1 and SCORE.match(t[1]):
                    if current:
                        rows.setdefault(current, {})[int(t[0])] = t[1]
                    after_heading = False
                elif "•" in t:
                    current, after_heading = " ".join(t), True
                elif after_heading:
                    current += " " + " ".join(t)  # heading wrapped onto a second line
    return rows


def wine_enthusiast(pdf: Path) -> dict[str, dict[int, str]]:
    """One big grid: region names, then a wine-variety column, then a score per year. A region name
    applies to the rows below it until the next one. Rotated country names sit at the far left."""
    words = pdf_pages(pdf)[0]
    lines = lines_of(words)
    header = year_header(lines)
    cols = [(int(w["t"]), w["xc"]) for w in header]
    first_x, last_x, top = min(x for _, x in cols), max(x for _, x in cols), header[0]["y1"]
    labels = [w for w in words if w["yc"] > top and w["x1"] < first_x - 12 and len(w["t"]) > 1]
    # Region names and variety names each start at a fixed x: the two most common starting points.
    starts = Counter(round(w["x0"]) for w in labels)
    groups: list[list[int]] = []  # [first x, words, last x]
    for x in sorted(starts):
        if groups and x - groups[-1][2] <= 3:
            groups[-1][1] += starts[x]
            groups[-1][2] = x
        else:
            groups.append([x, starts[x], x])
    variety_x = max(g[0] for g in sorted(groups, key=lambda g: -g[1])[:2]) - 3
    segs = []
    for ln in lines_of(labels):
        for seg in split_gaps(ln, 12):
            # a region name can run right up to the variety column, so split there too
            cut = next((i for i, w in enumerate(seg) if i and w["x0"] >= variety_x > seg[i - 1]["x0"]), None)
            for part in ([seg[:cut], seg[cut:]] if cut else [seg]):
                tokens = [w["t"] for w in part]
                while len(tokens) > 1 and tokens[0].isupper() and tokens[1][:1].isupper() and not tokens[1].isupper():
                    tokens = tokens[1:]  # drop a fragment of a rotated country name ("CALI Santa Barbara")
                if not all(t.isupper() for t in tokens) and tokens != ["Wine", "Variety"]:
                    segs.append({"x": part[0]["x0"], "y": part[0]["yc"], "t": " ".join(tokens)})
    numbers = [w for w in words if w["yc"] > top and first_x - 12 < w["x0"] and w["xc"] < last_x + 15
               and re.match(r"^(\d{2,3}|NR|NV)$", w["t"])]
    rows: dict[str, dict[int, str]] = {}
    region = None
    events = sorted([("label", s["y"], s) for s in segs] + [("row", ln[0]["yc"], ln) for ln in lines_of(numbers) if len(ln) >= 6],
                    key=lambda e: (e[1], e[0] != "label"))
    for kind, y, item in events:
        if kind == "label":
            continue
        near = [e[2] for e in events if e[0] == "label" and abs(e[1] - y) <= 2.5]
        reg = [s["t"] for s in near if s["x"] < variety_x]
        var = [s["t"] for s in near if s["x"] >= variety_x]
        if reg:
            region = reg[0]
        name = f"{region} / {var[0]}" if var else (reg[0] if reg else None)
        if name and name not in rows:  # the PDF repeats a stray "Franken" label further down; first one wins
            rows[name] = {nearest_year(cols, w["xc"]): w["t"] for w in item}
    return rows


PARSERS = {"WA": wine_advocate, "WS": wine_spectator, "WE": wine_enthusiast}


# ---------- averaging ----------

def build(charts: dict[str, dict[str, dict[int, str]]]) -> dict:
    missing = [(org, label) for _, _, picks in REGIONS for org, labels in picks.items()
               for label in labels if label not in charts[org]]
    if missing:
        raise SystemExit("Rows not found in the charts (layout changed?):\n" + "\n".join(f"  {o}: {l}" for o, l in missing))

    regions = []
    for country, name, picks in REGIONS:
        years: dict[int, dict] = {}
        for org, labels in picks.items():
            for year in {y for label in labels for y in charts[org][label]}:
                raws = [charts[org][label].get(year) for label in labels]
                scores = [s for s in (score_of(r) for r in raws if r) if s is not None]
                if scores:
                    years.setdefault(year, {})[org] = round(sum(scores) / len(scores), 1)
        regions.append({"country": country, "region": name, "years": years})

    # Show every vintage from the newest one that a third of regions have a score for back to OLDEST_YEAR.
    coverage = Counter(y for r in regions for y in r["years"])
    last = max(y for y, n in coverage.items() if n >= len(regions) / 3)
    shown = list(range(last, OLDEST_YEAR - 1, -1))

    countries: list[dict] = []
    for r in regions:
        scores = {}
        for y in shown:
            by = r["years"].get(y)
            if by:
                scores[str(y)] = {"avg": int(sum(by.values()) / len(by) + 0.5), "by": by}
        if not countries or countries[-1]["name"] != r["country"]:
            countries.append({"name": r["country"], "regions": []})
        area = {"area": AREAS[r["region"]]} if r["region"] in AREAS else {}
        countries[-1]["regions"].append({"name": r["region"], **area, "scores": scores})
    return {
        "built": date.today().isoformat(),
        "years": shown,
        "sources": [{"code": k, "name": v["name"], "edition": v["edition"], "url": v.get("page", v["url"])}
                    for k, v in SOURCES.items()],
        "countries": countries,
    }


def print_table(data: dict) -> None:
    years = data["years"]
    print(f"{'':22}" + "".join(f"{y:>5}" for y in years))
    for c in data["countries"]:
        for r in c["regions"]:
            cells = []
            for y in years:
                s = r["scores"].get(str(y))
                cells.append(f"{s['avg']:>5}" if s else "    -")
            print(f"{r['name'][:21]:22}" + "".join(cells))


def main() -> int:
    local = dict(arg.split("=", 1) for arg in sys.argv[1:])
    with tempfile.TemporaryDirectory() as tmp:
        charts = {}
        for org, src in SOURCES.items():
            if org in local:
                pdf = Path(local[org]).expanduser()
            else:
                pdf = Path(tmp) / f"{org}.pdf"
                req = urllib.request.Request(src["url"], headers={"User-Agent": "Mozilla/5.0 (lb-catalog vintage chart)"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    pdf.write_bytes(resp.read())
            charts[org] = PARSERS[org](pdf)
            print(f"{src['name']}: {len(charts[org])} rows")
    for label, scores in WS_ONLINE.items():
        charts["WS"].setdefault(label, {}).update(scores)
    data = build(charts)
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print_table(data)
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
