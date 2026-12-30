#!/usr/bin/env python3
"""Recolor app-style pages onto design system v4 (stage 3).

    python scripts/ds_retheme.py static/app.html static/settings.html ...

The signed-in app, account and checkout pages keep their own headers (a
logged-in tool should not carry the marketing nav), so they are not
stamped with the shared shell. This script only moves their colors and
fonts onto the v4 palette:

  * legacy blue (links, buttons, spinners, focus rings) -> the orange accent
  * slate surfaces and greys -> v4 near-black surfaces and zinc greys,
    with the dim text greys lifted so they pass WCAG AA on the dark bg
  * DM Sans / DM Serif Display -> Inter
  * orange->amber gradients -> solid orange

It rewrites hex -> hex (never hex -> var()), because the React code builds
some colors by appending alpha to hex strings (e.g. color + '20'), and the
replacement must stay a valid 6-digit hex there. Status colors (green,
amber, red), purple category colors and third-party brand colors (Google,
Facebook, Microsoft, Yahoo) are left alone.

Idempotent: the targets are not themselves sources.
"""
import re
import sys
from pathlib import Path

HEX = {
    # blue -> orange accent
    "3b82f6": "f97316", "2563eb": "ea580c", "1d4ed8": "c2410c",
    "60a5fa": "fb923c", "93c5fd": "fdba74", "bfdbfe": "fed7aa",
    # navy / slate surfaces -> near-black
    "0f172a": "09090b", "0a0e1a": "09090b", "060d1a": "09090b", "020617": "09090b",
    "0f1e35": "111113", "131928": "111113", "161d2e": "17171a",
    "1e293b": "17171a", "162032": "17171a", "1a2744": "1e1e22", "2d3f55": "2a2a2f",
    "334155": "2a2a2f",
    # results-screen navy tokens (app.html .ow-results)
    "0b1220": "09090b", "121a2e": "111113", "0f1729": "111113", "14203a": "17171a",
    "0e1830": "111113", "1f2a44": "27272a", "182238": "1e1e22", "e6edf7": "f4f4f5",
    "5d6b8a": "71717a",
    # slate greys -> zinc greys (dim text lifted for AA contrast)
    "475569": "52525b", "64748b": "8a8a93", "8a99b8": "a1a1aa", "94a3b8": "a1a1aa",
    "c1cce0": "d4d4d8", "cbd5e1": "d4d4d8", "e2e8f0": "e4e4e7", "f1f5f9": "f4f4f5",
    "f8fafc": "fafafa",
}
RGBA = [
    ((59, 130, 246), (249, 115, 22)),   # blue-500 -> accent
    ((96, 165, 250), (251, 146, 60)),   # blue-400 -> accent-2
    ((37, 99, 235), (234, 88, 12)),     # blue-600 -> accent-hover
    ((15, 23, 42), (9, 9, 11)),         # slate-900
    ((30, 41, 59), (23, 23, 26)),       # slate-800
    ((51, 65, 85), (42, 42, 47)),       # slate-700
    ((148, 163, 184), (161, 161, 170)), # slate-400
    ((10, 14, 26), (9, 9, 11)),         # navy
    ((26, 10, 46), (23, 23, 26)),       # purple glass
    ((167, 139, 250), (249, 115, 22)),  # purple glow -> accent glow
]
FONTS = [
    (re.compile(r"'DM Serif Display',\s*Georgia,\s*'Times New Roman',\s*serif"), "'Inter', -apple-system, sans-serif"),
    (re.compile(r"'DM Serif Display',\s*(?:Georgia,\s*)?serif"), "'Inter', -apple-system, sans-serif"),
    (re.compile(r'"DM Serif Display",\s*(?:Georgia,\s*)?serif'), "Inter,-apple-system,sans-serif"),
    (re.compile(r"'DM Sans',\s*"), "'Inter', "),
    (re.compile(r"\"DM Sans\",\s*"), "\"Inter\", "),
    (re.compile(r"family=DM\+Sans[^\"'&]*(?:&family=DM\+(?:Serif\+Display|Mono)[^\"'&]*)*"),
     "family=Inter:wght@400;500;600;700;800"),
]
HEX_RE = re.compile(r"#([0-9a-fA-F]{6})\b")
# v4 has one solid accent: orange->amber gradients become solid orange
# (orange->darker-orange gradients are kept; they read as one color).
GRADIENT_RE = re.compile(r"linear-gradient\(\s*(?:90|135)deg,\s*#f97316,\s*#(?:f59e0b|fbbf24)\s*\)", re.I)


def retheme(txt):
    txt = HEX_RE.sub(lambda m: "#" + HEX.get(m.group(1).lower(), m.group(1)), txt)
    for (r, g, b), (r2, g2, b2) in RGBA:
        txt = re.sub(r"rgba\(\s*%d\s*,\s*%d\s*,\s*%d\s*," % (r, g, b), "rgba(%d,%d,%d," % (r2, g2, b2), txt)
    for rx, rep in FONTS:
        txt = rx.sub(rep, txt)
    txt = GRADIENT_RE.sub("#f97316", txt)
    return txt


def main(paths):
    changed = 0
    for p in paths:
        f = Path(p)
        old = f.read_text(encoding="utf-8")
        new = retheme(old)
        if new != old:
            f.write_text(new, encoding="utf-8")
            changed += 1
    print("rethemed %d file(s)" % changed)


if __name__ == "__main__":
    main(sys.argv[1:])
