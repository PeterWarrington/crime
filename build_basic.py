#!/usr/bin/env python3
"""Build a basic, late-1990s edition of the crime map for Internet Explorer 5 on Mac OS 9.

Reads lsoa_data.js (written by build_crime_map.py) and writes a static site to
basic/: a frameset with an A-Z list of councils on the left, and on the right a
pre-drawn GIF map of Great Britain with a clickable image map. Each council has
its own page with a GIF map of its LSOAs (or Scottish wards), hotspots that jump
to a table of every area, and bar charts made from stretched one-pixel GIFs.
There is no JavaScript, CSS or Unicode: just HTML 3.2-era markup that IE5 (and
Netscape 4) render well at 800x600.

Needs Pillow and Shapely:  pip install pillow shapely
"""

import html
import json
import math
import os
import re
from collections import defaultdict

from PIL import Image, ImageDraw
from shapely.geometry import box, shape
from shapely.ops import unary_union
from shapely.strtree import STRtree

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "basic")

# Web-safe palette: low to high crime, then no data, outlines, background
RAMP = ["#FFFFCC", "#FFCC66", "#FF9933", "#FF6600", "#CC3300", "#990000"]
NO_DATA, CONTEXT, CONTEXT_LINE, LINE, SEA = "#CCCCCC", "#EEEEEE", "#CCCCCC", "#666666", "#FFFFFF"
QUANTILES = [0.2, 0.4, 0.6, 0.8, 0.95]  # upper bounds of all classes but the last
FONT = '<font face="Geneva,Verdana,Arial,Helvetica" size="2">'
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def load_data():
    with open(os.path.join(HERE, "lsoa_data.js")) as f:
        pre, rest = f.read().split("window.LSOA_GEOJSON=", 1)
    meta = json.loads(pre[len("window.LSOA_META="):].strip().rstrip(";"))
    return meta, json.loads(rest.strip().rstrip(";"))


def esc(s):
    """HTML-escape, with anything outside Latin-1 as a numeric entity (for ISO-8859-1 pages)."""
    return html.escape(s).replace("&#x27;", "&#39;").encode("latin-1", "xmlcharrefreplace").decode("latin-1")


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def rate(a, p, f):
    """Crimes per 1,000 residents per year, or None without data."""
    return a / p * 1000 * 12 / f if p and f else None


def fmt(n):
    return f"{round(n):,}"


def month_text(months):
    def one(ym):
        y, m = ym.split("-")
        return f"{MONTHS[int(m) - 1]} {y}"
    return one(months[0]) if len(months) == 1 else f"{one(months[0])} - {one(months[-1])}"


def breaks_for(rates):
    rates = sorted(r for r in rates if r is not None)
    return [rates[int(q * len(rates))] for q in QUANTILES]


def colour(r, breaks):
    if r is None:
        return NO_DATA
    return RAMP[sum(r > b for b in breaks)]


class Projection:
    """Equirectangular, scaled by cos(latitude), fitted into max_w x max_h pixels."""

    def __init__(self, bounds, max_w, max_h, pad=6):
        x0, y0, x1, y1 = bounds
        self.k = math.cos(math.radians((y0 + y1) / 2))
        w, h = max((x1 - x0) * self.k, 1e-6), max(y1 - y0, 1e-6)
        self.s = min((max_w - 2 * pad) / w, (max_h - 2 * pad) / h)
        self.w, self.h = round(w * self.s) + 2 * pad, round(h * self.s) + 2 * pad
        self.x0, self.y1, self.pad = x0, y1, pad

    def pt(self, lon, lat):
        return ((lon - self.x0) * self.k * self.s + self.pad, (self.y1 - lat) * self.s + self.pad)

    def ring(self, coords):
        return [self.pt(x, y) for x, y in coords]


def polygons(geom):
    return list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom] if geom.geom_type == "Polygon" else []


def draw_shape(draw, proj, geom, fill, outline):
    for poly in polygons(geom):
        draw.polygon(proj.ring(poly.exterior.coords), fill=fill, outline=outline)
        for hole in poly.interiors:
            draw.polygon(proj.ring(hole.coords), fill=SEA, outline=outline)


def area_tags(proj, items):
    """<area> tags for (geometry, href, label) items. Smaller shapes go first, since the
    first matching hotspot wins and image maps cannot have holes."""
    tags = []
    for geom, href, text in items:
        label = esc(text)
        for poly in polygons(geom):
            pts = proj.ring(poly.exterior.coords)
            px = shape({"type": "Polygon", "coordinates": [pts]}).simplify(1.8)
            if px.is_empty or px.area < 3 or px.geom_type != "Polygon":
                continue
            coords = ",".join(f"{round(x)},{round(y)}" for x, y in px.exterior.coords[:-1])
            tags.append((px.area, f'<area shape="poly" coords="{coords}" href="{href}" alt="{label}" title="{label}"{status(text)}>'))
    return "\n".join(t for _, t in sorted(tags))


def js(s):
    """A JavaScript string literal body, safe inside a double-quoted HTML attribute."""
    return esc(s.replace("\\", "\\\\").replace("'", "\\'"))


def status(text):
    """IE's classic status-bar message on hover (also works in IE5 Mac and Netscape 4)."""
    return (f' onmouseover="window.status=\'{js(text)}\';return true"'
            ' onmouseout="window.status=\'\';return true"')


def save_gif(img, path):
    img.convert("P", palette=Image.ADAPTIVE, colors=16).save(path, optimize=True)


def page(title, body, base="", bg="#FFFFFF"):
    return (
        '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">\n'
        "<html><head>\n"
        '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">\n'
        f"<title>{title}</title>\n"
        f'<link rel="shortcut icon" href="{base}favicon.ico">\n'
        # Conditional comments, page transitions and coloured scrollbars are IE for
        # Windows only; IE5 Mac (and every other browser) treats this as a comment
        # CSS1 for table text, which <font> does not reach in IE5 Mac or Netscape 4
        '<style type="text/css"><!--\n'
        "td { font-family: Geneva, Verdana, Arial, Helvetica, sans-serif; font-size: 12px }\n"
        "small { font-size: 10px }\n"
        "--></style>\n"
        "<!--[if IE]>\n"
        '<meta http-equiv="Page-Enter" content="blendTrans(Duration=0.4)">\n'
        '<style type="text/css">body { scrollbar-face-color: #C0C0C0; scrollbar-track-color: #E8E8E8; '
        "scrollbar-arrow-color: #003366; scrollbar-highlight-color: #FFFFFF; scrollbar-shadow-color: #808080; "
        "scrollbar-3dlight-color: #E8E8E8; scrollbar-darkshadow-color: #404040 }</style>\n"
        "<![endif]-->\n"
        '<script language="JavaScript"><!--\n'
        "// Row highlighting for IE4+ (document.all), Mac and Windows; other browsers skip it\n"
        "function hi(r, on) { if (document.all) { if (on) { r.oldBg = r.style.backgroundColor; "
        "r.style.backgroundColor = '#FFFF99'; } else { r.style.backgroundColor = r.oldBg; } } }\n"
        "function fav() {\n"
        "  if (window.external && typeof window.external.AddFavorite != 'undefined') "
        "window.external.AddFavorite(top.location.href, 'UK Crime per capita Map');\n"
        "  else alert(navigator.platform.indexOf('Mac') == 0 ? 'Press Command-D to add this page to your Favorites.' "
        ": 'Press Ctrl-D to bookmark this page.');\n"
        "  return false;\n"
        "}\n"
        "//--></script>\n"
        f'</head>\n<body bgcolor="{bg}" text="#000000" link="#0000CC" vlink="#660099" alink="#FF0000" '
        'marginwidth="8" marginheight="8" leftmargin="8" topmargin="8">\n'
        f'<a name="top"></a>{FONT}\n{body}\n</font>\n</body></html>\n'
    )


def legend(breaks, base):
    lo = [0] + breaks
    cells = []
    for i, c in enumerate(RAMP):
        label = f"{fmt(lo[i])}+" if i == len(RAMP) - 1 else f"{fmt(lo[i])}-{fmt(breaks[i])}"
        cells.append(f'<td bgcolor="{c}" width="14"><img src="{base}px/clear.gif" width="14" height="10"></td>'
                     f'<td>{FONT}<font size="1">&nbsp;{label}&nbsp;</font></font></td>')
    cells.append(f'<td bgcolor="{NO_DATA}" width="14"><img src="{base}px/clear.gif" width="14" height="10"></td>'
                 f'<td>{FONT}<font size="1">&nbsp;no data</font></font></td>')
    return ('<table border="0" cellpadding="1" cellspacing="0"><tr>' + "".join(cells) + "</tr></table>"
            f'{FONT}<font size="1">Crimes per 1,000 residents per year</font></font>')


def bar(value, top, base, width=120, colour="red"):
    w = max(1, round(value / top * width)) if top else 1
    return f'<img src="{base}px/{colour}.gif" width="{w}" height="9" alt="">'


def write(path, text):
    with open(path, "w", encoding="latin-1") as f:
        f.write(text)


def main():
    meta, gj = load_data()
    scot = meta.get("scotland") or {}
    os.makedirs(os.path.join(OUT, "la"), exist_ok=True)
    os.makedirs(os.path.join(OUT, "px"), exist_ok=True)
    clear = Image.new("P", (1, 1), 0)
    clear.putpalette([255, 255, 255])
    clear.save(os.path.join(OUT, "px", "clear.gif"), transparency=0)
    for name, c in [("red", "#CC3300"), ("blue", "#003399")]:
        Image.new("RGB", (1, 1), c).save(os.path.join(OUT, "px", f"{name}.gif"))

    # Areas, grouped by council
    areas, councils = [], defaultdict(list)
    for feat in gj["features"]:
        p = feat["properties"]
        if p["n"].endswith(" (council total)"):  # every ward carries the council's total
            council = p["n"][:-len(" (council total)")]
            if any(a["council"] == council for a in councils[council]):
                councils[council][0]["geom"] = councils[council][0]["geom"].union(shape(feat["geometry"]).buffer(0))
                continue
            label, sub = "Whole council (no ward figures)", ""
        elif p.get("s"):  # Scottish ward: "Ward, Council"
            ward, council = p["n"].rsplit(", ", 1)
            label, sub = ward, ""
        else:  # "Leeds 111B (Headingley & Hyde Park)"
            m = re.match(r"(.*?) \((.*)\)$", p["n"])
            label, sub = (m.group(1), m.group(2)) if m else (p["n"], "")
            council = label.rsplit(" ", 1)[0]
        a = dict(p, geom=shape(feat["geometry"]).buffer(0), label=label, ward=sub, council=council,
                 rate=rate(p["a"], p["p"], p["f"]))
        areas.append(a)
        councils[council].append(a)
    breaks = breaks_for(a["rate"] for a in areas if not a.get("s"))
    tree = STRtree([a["geom"] for a in areas])

    # Council totals
    la = {}
    for name, members in councils.items():
        with_data = [a for a in members if a["rate"] is not None]
        pop = sum(a["p"] for a in with_data)
        yearly = sum(a["a"] * 12 / a["f"] for a in with_data)
        la[name] = {
            "name": name, "slug": slug(name), "members": members, "scot": bool(members[0].get("s")),
            "rate": yearly / pop * 1000 if pop else None, "pop": sum(a["p"] for a in members),
            "geom": unary_union([a["geom"] for a in members]),
        }
    la_breaks = breaks_for(v["rate"] for v in la.values())
    ranked = sorted((v for v in la.values() if v["rate"] is not None), key=lambda v: -v["rate"])
    for i, v in enumerate(ranked, 1):
        v["rank"] = i

    period = f"England &amp; Wales: {month_text(meta['months'])}"
    if scot:
        period += f"<br>Scotland: {month_text(scot['months'])}"

    ticker = " &nbsp;&middot;&nbsp; ".join(f"{i}. {esc(v['name'])} {fmt(v['rate'])}" for i, v in enumerate(ranked[:10], 1))

    # Favicon: a tiny map pin in the ramp's darkest red
    ico = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(ico)
    d.ellipse((3, 1, 12, 10), fill=RAMP[-1])
    d.polygon([(4, 7), (11, 7), (7.5, 15)], fill=RAMP[-1])
    d.ellipse((6, 4, 9, 7), fill="#FFFFCC")
    ico.save(os.path.join(OUT, "favicon.ico"), sizes=[(16, 16)])

    # National map
    proj = Projection(unary_union([v["geom"] for v in la.values()]).bounds, 440, 700)
    img = Image.new("RGB", (proj.w, proj.h), SEA)
    draw = ImageDraw.Draw(img)
    for v in la.values():
        draw_shape(draw, proj, v["geom"], colour(v["rate"], la_breaks), LINE)
    save_gif(img, os.path.join(OUT, "uk.gif"))
    hotspots = area_tags(proj, [(v["geom"].simplify(0.002), f"la/{v['slug']}.html",
                                 f"{v['name']}: {fmt(v['rate']) + ' crimes per 1,000 a year' if v['rate'] else 'no data'}")
                                for v in la.values()])
    write(os.path.join(OUT, "uk.html"), page("UK Crime per capita Map", f"""
<center>
<table border="0" cellpadding="0" cellspacing="0" width="460"><tr><td>{FONT}
<font size="5" face="Charcoal,Chicago,Arial"><b>UK Crime per capita Map</b></font><br>
<font size="1">{period}</font>
<p>Click a council on the map, or pick one from the list on the left.</p>
</font></td></tr></table>
<table border="1" cellpadding="2" cellspacing="0" width="460" bgcolor="#000000"><tr><td>
<marquee scrollamount="3" scrolldelay="60" bgcolor="#000000">{FONT}<font color="#FFCC00"><b>HIGHEST RATES:</b></font>
<font color="#FFFFFF">{ticker}</font></font></marquee></td></tr></table><br>
<map name="uk">
{hotspots}
</map>
<img src="uk.gif" width="{proj.w}" height="{proj.h}" border="0" usemap="#uk" alt="Map of the UK">
<p>{legend(la_breaks, "")}</p>
<p><a href="top.html">Top 50 areas</a> | <a href="about.html">About this map</a> |
<a href="#" onclick="return fav()">Add to Favorites</a></p>
<hr size="1" noshade width="300">
<font size="1">Last updated {meta['generated']}.</font>
</center>"""))

    # A-Z list
    rows, letter = [], None
    for v in sorted(la.values(), key=lambda v: v["name"].lower()):
        first = v["name"][0].upper()
        if first != letter:
            letter = first
            rows.append(f'<tr><td colspan="2" bgcolor="#003366">{FONT}<font color="#FFFFFF"><b>{first}</b></font></font></td></tr>')
        swatch = colour(v["rate"], la_breaks)
        rows.append(f'<tr><td bgcolor="{swatch}" width="8"><img src="px/clear.gif" width="8" height="8"></td>'
                    f'<td>{FONT}<font size="1"><a href="la/{v["slug"]}.html" target="main"{status(v["name"] + ": " + (fmt(v["rate"]) + " crimes per 1,000 a year" if v["rate"] else "no data"))}>{esc(v["name"])}</a>'
                    "</font></font></td></tr>")
    write(os.path.join(OUT, "list.html"), page("Councils", f"""
<a href="uk.html" target="main"><b>UK map</b></a><br>
<a href="top.html" target="main">Top 50 areas</a><br>
<a href="about.html" target="main">About</a>
<p><b>Councils A-Z</b></p>
<table border="0" cellpadding="1" cellspacing="1" width="100%">
{"".join(rows)}
</table>""", bg="#E8E8E8"))

    # Frameset
    write(os.path.join(OUT, "index.html"), f"""<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Frameset//EN">
<html><head>
<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">
<title>UK Crime per capita Map</title>
<link rel="shortcut icon" href="favicon.ico">
</head>
<frameset cols="200,*" border="1" frameborder="1" framespacing="0">
<frame src="list.html" name="list" scrolling="auto">
<frame src="uk.html" name="main" scrolling="auto">
<noframes><body><a href="uk.html">UK Crime per capita Map</a></body></noframes>
</frameset>
</html>
""")

    # Top 50 areas
    top = sorted((a for a in areas if a["rate"] is not None and a["p"] >= 500), key=lambda a: -a["rate"])[:50]
    trs = "".join(
        f'<tr bgcolor="{"#FFFFFF" if i % 2 else "#EEEEEE"}" onmouseover="hi(this,1)" onmouseout="hi(this,0)"><td align="right">{i}</td>'
        f'<td><a href="la/{la[a["council"]]["slug"]}.html#{a["c"]}">{esc(a["label"])}</a>'
        f'{"<br><small>" + esc(a["ward"]) + "</small>" if a["ward"] else ""}</td>'
        f'<td>{esc(a["council"])}</td>'
        f'<td align="right"><b>{fmt(a["rate"])}</b></td></tr>'
        for i, a in enumerate(top, 1))
    write(os.path.join(OUT, "top.html"), page("Top 50 areas", f"""
<font size="4" face="Charcoal,Chicago,Arial"><b>Top 50 areas</b></font><br>
<font size="1">Highest crime rates, areas with at least 500 residents. City centres top the list because
few people live there, compared with how many visit.</font>
<p><table border="0" cellpadding="3" cellspacing="0">
<tr bgcolor="#003366"><td>{FONT}<font color="#FFFFFF">#</font></font></td>
<td>{FONT}<font color="#FFFFFF"><b>Area</b></font></font></td>
<td>{FONT}<font color="#FFFFFF"><b>Council</b></font></font></td>
<td>{FONT}<font color="#FFFFFF"><b>Per 1,000/yr</b></font></font></td></tr>
{trs}
</table>"""))

    # About
    fb = "".join(f"<li>{esc(f.replace('-', ' ').title())}: data from {month_text(m)} (no recent data published)"
                 for f, m in meta.get("forces_fallback", {}).items())
    write(os.path.join(OUT, "about.html"), page("About", f"""
<font size="4" face="Charcoal,Chicago,Arial"><b>About this map</b></font>
<p>Recorded crime per 1,000 residents per year. England and Wales are mapped by LSOA (a small area of
about 1,600 people), from street-level crime published at police.uk; Scotland by council ward, from
Police Scotland's ward figures. Populations are ONS and NRS mid-year estimates.</p>
<p>{period}</p>
<ul>{fb}</ul>
<p>Areas with few residents but many visitors, such as city centres and shopping parks, have high rates.</p>
<p>Contains public sector information licensed under the Open Government Licence v3.0. Contains OS data
&copy; Crown copyright and database right.</p>
<p><a href="../index.html" target="_top">Modern version of this map</a></p>"""))

    # Council pages
    types = meta["types"]
    for n, v in enumerate(la.values(), 1):
        if n % 50 == 0:
            print(f"  {n}/{len(la)} councils", flush=True)
        base = "../"
        members = v["members"]
        g = v["geom"]
        proj = Projection(g.bounds, 520, 460)
        img = Image.new("RGB", (proj.w, proj.h), SEA)
        draw = ImageDraw.Draw(img)
        view = box(proj.x0 - proj.pad / (proj.k * proj.s), proj.y1 - (proj.h - proj.pad) / proj.s,
                   proj.x0 + (proj.w - proj.pad) / (proj.k * proj.s), proj.y1 + proj.pad / proj.s)
        for i in tree.query(view):
            a = areas[i]
            if a["council"] != v["name"]:
                draw_shape(draw, proj, a["geom"], CONTEXT, CONTEXT_LINE)
        for a in members:
            draw_shape(draw, proj, a["geom"], colour(a["rate"], breaks), LINE)
        save_gif(img, os.path.join(OUT, "la", f"{v['slug']}.gif"))
        hotspots = area_tags(proj, [(a["geom"], f"#{a['c']}",
                                     f"{a['label']}{' (' + a['ward'] + ')' if a['ward'] else ''}: "
                                     f"{fmt(a['rate']) + ' crimes per 1,000 a year' if a['rate'] is not None else 'no data'}")
                                    for a in members])

        # Crime types
        if v["scot"]:
            names, prefix = scot.get("groups", []), "g"
        else:
            names, prefix = types, "t"
        totals = sorted(((n, sum(a.get(f"{prefix}{i}", 0) for a in members)) for i, n in enumerate(names)),
                        key=lambda t: -t[1])
        tmax = totals[0][1] if totals else 0
        type_rows = "".join(
            f'<tr><td><small>{esc(n)}</small></td>'
            f'<td>{bar(c, tmax, base, 140, "blue")}</td>'
            f'<td align="right"><small>{fmt(c)}</small></td></tr>'
            for n, c in totals if c)

        # Area table
        rmax = max((a["rate"] or 0) for a in members)
        trs = []
        for i, a in enumerate(sorted(members, key=lambda a: -(a["rate"] or -1)), 1):
            r = a["rate"]
            trs.append(
                f'<tr bgcolor="{"#FFFFFF" if i % 2 else "#EEEEEE"}" onmouseover="hi(this,1)" onmouseout="hi(this,0)">'
                f'<td><a name="{a["c"]}"><b>{esc(a["label"])}</b></a>'
                f'{"<br><small>" + esc(a["ward"]) + "</small>" if a["ward"] else ""}</td>'
                f'<td nowrap>{bar(r, rmax, base) if r else ""}&nbsp;<b>{fmt(r) if r is not None else "n/a"}</b></td>'
                f'<td align="right">{fmt(a["a"])}</td>'
                f'<td align="right">{fmt(a["p"])}</td></tr>')
        unit = "ward" if v["scot"] else "LSOA"
        rank = f"Ranked {v['rank']} of {len(ranked)} councils." if v.get("rank") else ""
        months = scot["months"] if v["scot"] else meta["months"]
        write(os.path.join(OUT, "la", f"{v['slug']}.html"), page(esc(v["name"]) + " - UK Crime per capita Map", f"""
<table border="0" cellpadding="0" cellspacing="0" width="520"><tr><td>{FONT}
<font size="1"><a href="../uk.html">UK</a> &gt; {esc(v["name"])}</font><br>
<font size="5" face="Charcoal,Chicago,Arial"><b>{esc(v["name"])}</b></font><br>
<b>{fmt(v["rate"]) if v["rate"] is not None else "n/a"}</b> crimes per 1,000 residents per year.
{rank} Population {fmt(v["pop"])}, {len(members)} {unit}s. {month_text(months)}.
</font></td></tr></table>
<map name="m">
{hotspots}
</map>
<p><img src="{v["slug"]}.gif" width="{proj.w}" height="{proj.h}" border="1" usemap="#m" alt="Map of {esc(v["name"])}"><br>
{legend(breaks, base)}</p>
<p><b>Crimes by type</b></p>
<table border="0" cellpadding="1" cellspacing="0">{type_rows}</table>
<p><b>All {unit}s</b> <font size="1">(click the map to jump to an area)</font></p>
<table border="0" cellpadding="3" cellspacing="0" width="520">
<tr bgcolor="#003366"><td>{FONT}<font color="#FFFFFF"><b>Area</b></font></font></td>
<td>{FONT}<font color="#FFFFFF"><b>Per 1,000/yr</b></font></font></td>
<td align="right">{FONT}<font color="#FFFFFF"><b>Crimes</b></font></font></td>
<td align="right">{FONT}<font color="#FFFFFF"><b>People</b></font></font></td></tr>
{"".join(trs)}
</table>
<p><font size="1"><a href="#top">Back to top</a> | <a href="../uk.html">UK map</a></font></p>""",
                                                                       base))
    print(f"Wrote {OUT}: {len(la)} councils, {len(areas):,} areas")


if __name__ == "__main__":
    main()
